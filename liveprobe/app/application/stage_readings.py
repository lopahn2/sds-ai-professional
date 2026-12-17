"""Shape operator readings without transferring source snapshots, raw logs or patch bodies."""
import re

from .display_readings import current_digest, digest_evidence, latest_evidence_refs
from .evidence_inquiry import _LOG_TIME, event_body, fault_observation, log_source, provably_after, source_timestamp
from .safety import safe_source_path, scrub, text_sha


def file_excerpt(diff, path):
    from ..redact import redact
    lines = diff.splitlines()
    headers = [i for i in range(len(lines)-1) if lines[i].startswith(('--- a/', '--- /dev/null'))
               and lines[i+1].startswith(('+++ b/', '+++ /dev/null'))]
    for offset, start in enumerate(headers):
        if lines[start:start+2] not in (['--- a/'+path, '+++ b/'+path], ['--- /dev/null', '+++ b/'+path],
                                       ['--- a/'+path, '+++ /dev/null']):
            continue
        end = headers[offset+1] if offset+1 < len(headers) else len(lines)
        while end > start+2 and lines[end-1].startswith(('index ', 'diff --git ')):
            end -= 1
        value = redact(scrub('\n'.join(lines[start:end])))
        return {'file': path, 'diff': value[:16000], 'truncated': len(value) > 16000}
    return {'file': path, 'diff': None, 'truncated': False}


def select(data, *keys):
    return {key: data[key] for key in keys if isinstance(data, dict) and key in data}


def routing_view(routing):
    routing = routing if isinstance(routing, dict) else {}
    return {**select(routing, 'model_level', 'effective_level', 'team_error'),
            'team': select(routing.get('team'), 'template', 'why_ko', 'roles', 'enforced_ko', 'proposed_by')}

_FAULT_LEVELS = {"ERROR", "FATAL", "SEVERE"}
_LEADING_FAULT_LEVEL = re.compile(r"^\[?(?:ERROR|FATAL|SEVERE)\]?(?=\s|:|$)")
_EXCEPTION_LINE = re.compile(
    r'^(?:Traceback \(most recent call last\):|Exception in thread "[^"]+"|panic:|'
    r'(?:Caused by: |Suppressed: )?(?:[\w$]+\.)*[\w$]*(?:Exception|Error)(?=:|$)|'
    r'at [\w.$<>]+\([^)]*\)|File "[^"]+", line \d+)'
)
_LOG_POD = re.compile(r"^Log source: pod=([\w.-]+) container=([\w.-]+) attempt=[0-9a-f]{64}\n")


def _fault_log_lines(row):
    scope, body = log_source(row["text"])
    lines = body.splitlines()
    if row.get("quality") == "truncated" and not body.endswith(("\n", "\r")):
        lines = lines[:-1]
    for line in lines:
        timestamp = _LOG_TIME.match(line)
        message = line[timestamp.end():] if timestamp else line
        content = message.strip()
        app_timestamp = _LOG_TIME.match(content)
        if app_timestamp:
            content = content[app_timestamp.end():]
        if content.startswith("{"):
            fields = event_body(content)
            fault = any(isinstance(fields.get(key), str) and fields[key].upper() in _FAULT_LEVELS
                        for key in ("level", "levelname", "severity", "log.level"))
        else:
            fault = bool(_LEADING_FAULT_LEVEL.match(content) or _EXCEPTION_LINE.match(content))
        if fault:
            stamp = source_timestamp(timestamp[1]) if timestamp else None
            if stamp:
                stamp = stamp[0], stamp[1].rstrip("0")
            yield scope, stamp, message


def evidence_assessment(document, readings):
    """Build an operator checklist from source-backed observations without exposing their raw text."""
    data = document.get("data") or {}
    collection = data.get("collection") or {}
    evidence = digest_evidence(document)
    known = {row["id"] for row in evidence}
    inquiry = data.get("evidence_inquiry") or {}
    followup_at = collection.get("followup_observed_at")
    current = latest_evidence_refs(data, evidence) & known
    added = [ref for ref in inquiry.get("evidence_refs") or [] if ref in current]
    has_followup = followup_at is not None or "followup_evidence_refs" in collection or bool(added)
    latest = [row for row in evidence if row["id"] in current]
    rows, failures = [], set()

    def add(kind, label, detail, refs, severity="info"):
        rows.append({"kind": kind, "label_ko": label, "detail_ko": detail, "refs": refs, "severity": severity})

    signal = data.get("signal") or {}
    if isinstance(signal.get("sample"), str) and signal.get("sha256") == text_sha(signal["sample"]):
        signal_reading = (readings.get("signal/reason") or {}).get("ko")
        add("signal", "최초 장애 신호", signal_reading or "장애 감지 당시의 관측입니다.", ["original:signal"], "warn")

    def target_row(row):
        return (row.get("service") == document.get("service")
                and row.get("environment", document.get("environment")) == document.get("environment"))

    def log_key(row, stamp, message):
        return row.get("environment", document.get("environment")), row.get("service"), stamp, message

    latest_rollout = next((row for row in reversed(latest) if row.get("source") == "rollout" and target_row(row)), None)
    ready_at = None
    desired = None
    if latest_rollout and latest_rollout.get("quality") in (None, "observed"):
        status = event_body(latest_rollout["text"])
        generation, observed = status.get("generation"), status.get("observedGeneration")
        desired, ready = status.get("desiredReplicas"), status.get("readyReplicas")
        current_generation = type(generation) is type(observed) is int and generation > 0 and observed == generation
        counts = [status.get(key) for key in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")]
        unavailable = status.get("unavailableReplicas", 0)
        ready_now = (current_generation and type(desired) is int and desired > 0
                     and type(unavailable) is int and unavailable == 0
                     and all(type(count) is int and count == desired for count in counts))
        if ready_now:
            ready_at = source_timestamp(latest_rollout.get("observed_at") or followup_at or collection.get("observed_at"))
        detail = (f"준비된 복제본 {ready}/{desired}" if current_generation and type(desired) is type(ready) is int
                  else "최신 배포 세대의 준비 상태를 확인하지 못했습니다.")
        add("rollout", "배포 준비 상태", detail, [latest_rollout["id"]], "info" if ready_now else "warn")

    # Unchanged rows keep their original IDs. Match complete source lines at full timestamp
    # precision, including legacy rows where the Pod and container attempt were not recorded.
    earlier = [row for row in evidence if row["id"] not in current or
               (has_followup and not row["id"].startswith("followup:"))]
    for history in data.get("collection_history") or []:
        earlier.extend(history.get("evidence") or [])
    prior_faults = {}
    for row in earlier:
        if (row.get("source") != "pod_log" or not isinstance(row.get("text"), str)
                or provably_after(source_timestamp(row.get("observed_at")), ready_at)):
            continue
        for scope, stamp, message in _fault_log_lines(row):
            if stamp:
                prior_faults.setdefault(log_key(row, stamp, message), set()).add(scope)

    pods_with_logs = set()
    events_observed = False
    uncertain = False
    for row in latest:
        source, ref = row.get("source"), row["id"]
        if source not in ("pod_log", "k8s_event"):
            continue
        quality = row.get("quality")
        complete = quality in (None, "observed")
        read_at = source_timestamp(row.get("observed_at"))
        if source == "k8s_event":
            event = event_body(row["text"])
            complete = complete and (event.get("type") in ("Normal", "Warning") or event == {"observed_empty": True})
            events_observed |= complete and target_row(row)
            _, stamps = fault_observation(row) if complete else (False, [])
            signals = [(stamp, False) for stamp in stamps]
        else:
            pod = _LOG_POD.match(row["text"])
            if pod and pod[2] == document.get("service") and target_row(row) and quality in (None, "observed", "truncated"):
                pods_with_logs.add(pod[1])
            signals = []
            if quality in (None, "observed", "truncated"):
                for scope, stamp, message in _fault_log_lines(row):
                    seen = prior_faults.get(log_key(row, stamp, message), ())
                    repeated = bool(seen) and (scope is None or None in seen or scope in seen)
                    signals.append((stamp, repeated))

        active = any(not repeated and provably_after(stamp, ready_at) and not provably_after(stamp, read_at)
                     for stamp, repeated in signals)
        timing_unknown = any(stamp is None or ready_at is None or provably_after(stamp, ready_at)
                             or not provably_after(ready_at, stamp) for stamp, _ in signals) and not active
        uncertain |= timing_unknown
        if active:
            failures.add(ref)
            detail = "배포가 준비된 뒤 실패 신호가 기록되었습니다."
        elif timing_unknown:
            detail = "실패 신호의 발생 시각을 배포 준비 시각과 대조할 수 없습니다."
        elif signals:
            detail = "배포 준비 전 시각의 실패 신호가 포함되어 있습니다."
        elif not complete:
            detail = "이 출처의 수집 결과를 모두 확인할 수 없습니다."
        else:
            detail = "수집한 관측에서 새 실패 신호가 확인되지 않았습니다."
        add(source, "애플리케이션 로그" if source == "pod_log" else "리소스 이벤트",
            detail, [ref], "warn" if signals or not complete else "info")

    if added or inquiry.get("state") == "exhausted":
        detail = "새 근거를 수집했습니다." if added else "원인 후보를 구별할 새 근거를 확보하지 못했습니다."
        refs = list(dict.fromkeys([*added, *(row["id"] for row in latest if row["id"] in failures)]))
        add("evidence_inquiry", "추가 조사 결과", detail, refs, "warn" if failures or not current else "info")
    represented = {ref for entry in rows for ref in entry["refs"]}
    other = [row["id"] for row in latest if row["id"] not in represented]
    if other:
        add("collection", "수집한 상태 자료", f"출처가 확인된 상태 자료 {len(other)}건", other)
    previous = [row["id"] for row in evidence if row["id"] not in current]
    if previous:
        add("previous_observation", "이전 관측", f"이전 수집 자료 {len(previous)}건", previous)

    if failures:
        verdict = {"state": "fault_observed", "label_ko": "장애 관측 중",
                   "detail_ko": "배포가 준비된 뒤 발생한 실패 신호가 최신 수집에서 확인되었습니다."}
    else:
        if uncertain:
            reason = "실패 신호의 발생 시각을 배포 준비 시각과 대조할 수 없습니다."
        elif type(desired) is int and len(pods_with_logs) < desired:
            reason = f"예상 복제본 {desired}개 중 Pod {len(pods_with_logs)}개의 로그만 확인했습니다."
        elif ready_at is None or not events_observed or not pods_with_logs or len(pods_with_logs) != desired:
            reason = "배포 준비 시각, 대상 Pod 로그 또는 리소스 이벤트를 확인할 수 없습니다."
        else:
            reason = "최신 수집에서 배포 준비 이후의 새 실패 신호가 확인되지 않았습니다."
        verdict = {"state": "not_determined", "label_ko": "판단 보류", "detail_ko": reason}
    return {"verdict": verdict, "findings": rows}


def stage_document(document):
    data = document.get('data') or {}
    collection = data.get('collection') or {}
    current = latest_evidence_refs(data, digest_evidence(document))
    items = []
    for row in collection.get('evidence') or []:
        items.append({**select(row, 'id', 'service', 'environment', 'source', 'observed_at', 'quality'),
                      'has_original': bool(row.get('text'))})
    patch = data.get('patch') or {}
    paths = [line[6:] for line in str(patch.get('diff') or '').splitlines()
             if line.startswith('+++ b/') or line.startswith('--- a/')]
    patch_view = select(patch, 'summary_ko', 'risk_ko', 'tests_added', 'diff_sha256')
    patch_view['changed_files'] = list(dict.fromkeys(path for path in paths if safe_source_path(path)))
    routes = data.get('analysis_routing') or {}
    display = data.get('display_readings') or {}
    projected = select(data, 'round', 'release', 'test_build', 'unified_origin', 'merge_review', 'qa_history',
                       'claim_checks', 'pr_question')
    projected.update(
        supplements=[select(row, 'status') for row in data.get('supplements') or []],
        current_version_checks=[select(row, 'status', 'observed_at', 'image', 'operation', 'release_id',
                                       'promotion_unnecessary', 'reason_ko') for row in data.get('current_version_checks') or []],
        patch=patch_view, analysis_routing=routing_view(routes),
        collection={'evidence': items, 'observed_at': collection.get('observed_at'),
                    'current_evidence_refs': [row['id'] for row in items if row.get('id') in current],
                    **select(collection, 'log_window')},
        display_readings={key: value for key, value in display.items()
                          if key.startswith(('evidence/', 'patch/', 'signal/'))},
        # 2026-11-28 근거 수집: the situation summary (public lines with evidence ids) and the exception locations.
        evidence_digest=select(current_digest(document), 'state', 'lines'),
        evidence_assessment=evidence_assessment(document, display),
        exception_frames=[{'type': str(row[0])[:120], 'frame': str(row[1])[:160]}
                          for row in (routes.get('observed_exception_frames') or [])[:8]
                          if isinstance(row, (list, tuple)) and len(row) == 2],
        rounds=[{**select(row, 'round', 'closed_at', 'patch_summary_ko', 'release', 'test_build', 'merge_review',
                          'qa_history', 'claim_checks', 'pr_question', 'error'),
                 'analysis_routing': routing_view(row.get('analysis_routing'))}
                for row in data.get('rounds') or []])
    return {**select(document, 'id', 'state', 'created_at', 'environment', 'service', 'system',
                     'handoff_classification', 'error'),
            'reason': (display.get('signal/reason') or {}).get('ko') or '', 'data': projected}
