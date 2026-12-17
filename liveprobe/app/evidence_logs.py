"""Additional log-like sources for incident analysis."""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import httpx

from .evidence_depth import INJECTOR_LINE, KUBELET_READ_ERROR, LEADING_TS
from .evidence_relations import MAX_RESTARTS, Namespace, Relations, metadata, related_databases, valid_name
from .k8s import parse_ts
from .observation_sources import adapter_url
from .redact import redact, redact_log_record, redact_obj

SOURCE_REFS = {
    "related_logs": "E13_related_logs",
    "retained_events": "E14_retained_events",
    "previous_container_logs": "E15_previous_container_logs",
    "node_logs": "E16_node_logs",
    "k3s_logs": "E17_k3s_logs",
    "alert_history": "E18_alert_history",
    "hubble_flows": "E19_hubble_flows",
    # Follow-up investigations already use the E21 sequence.
    "database_activity": "E30_database_activity",
    "workload_relations": "E31_workload_relations",
}
LINE_CHARS = 400
SOURCE_BYTES = 6000
ROW_LIMIT = 18
LOG_FETCH_LIMIT = 120
# Closing-76: the newest severity lines read from the Pods of callers known from their configuration.
CALLER_LOG_FETCH_LIMIT = 40
CONTEXT_LINES = 2
CONTEXT_GROUPS = 4
CONTEXT_CHARS = 160
CONTEXT_NS = 5_000_000_000
SEVERITY = r"(?i)(warn|error|exception|fail|refused|unavailable|timeout|timed out|fatal|panic|denied|reject|traceback|oom|segfault|killed process|flag provided but not defined:)"
ALERT_IDENTITIES = ("app", "deployment", "statefulset", "daemonset", "service", "endpoint", "pod", "job_name",
                    "cronjob", "uid", "pod_uid", "container", "container_id")


def _quote(text):
    return json.dumps(text, ensure_ascii=False)


def _literal(name):
    # DNS names use only a dot as a regex metacharacter. LogQL quotes escape the backslash.
    return name.replace(".", r"\.")


def _rx(values):
    return "|".join(_literal(name) for name in sorted(set(values)))


def _pod_rx(scope):
    return "|".join(filter(None, (_rx(scope.pods), *sorted(scope.pod_patterns))))


def _selector(**labels):
    return "{" + ", ".join(f"{key}={_quote(value)}" for key, value in labels.items()) + "}"


def workload_query(namespace, scope):
    clauses = []
    if scope.apps:
        clauses.append(f"app=~{_quote(_rx(scope.apps))}")
    if pods := _pod_rx(scope):
        clauses.append(f"pod=~{_quote(pods)}")
    return _selector(namespace=namespace) + " | " + " or ".join(clauses) + " |~ " + _quote(SEVERITY)


def _ns(stamp):
    seconds = int(stamp.timestamp())
    return seconds * 1_000_000_000 + stamp.microsecond * 1000


def evidence_window(since, end):
    return min(end, max(end - timedelta(hours=48), since or end - timedelta(minutes=5))), end


def _timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return min(4, remaining)


def _query(settings, query, start, end, deadline, limit=LOG_FETCH_LIMIT, *, direction="backward"):
    if end < start:
        return []
    # Retention collectors write to the deployment Loki even if an alternate Pod log reader is selected.
    base = settings.loki_url.rstrip("/") if query.startswith('{source=') else adapter_url(settings, "loki")
    response = httpx.get(f"{base}/loki/api/v1/query_range", timeout=_timeout(deadline),
                         params={"query": query, "start": str(start), "end": str(end),
                                 "limit": limit, "direction": direction})
    response.raise_for_status()
    rows = []
    for stream in response.json()["data"]["result"]:
        for stamp, body in stream["values"]:
            stamp = int(stamp)
            if start <= stamp <= end:
                rows.append((stamp, stream["stream"], body))
    return sorted(rows, key=lambda row: (row[0], row[1].get("pod", ""), row[1].get("container", "")),
                  reverse=direction == "backward")[:limit]


def _stamp(stamp):
    return datetime.fromtimestamp(stamp / 1e9, timezone.utc).isoformat()


def _clip(line, length=LINE_CHARS):
    return (redact(line) or "")[:length]


def _group_groups(entries):
    """Group repetitions within their own container or node file, then sample across streams."""
    streams = defaultdict(dict)
    for stamp, labels, body in sorted(entries, key=lambda row: row[0], reverse=True):
        identity = tuple((k, labels[k]) for k in ("namespace", "pod", "container", "app", "node", "file")
                         if labels.get(k))
        body = LEADING_TS.sub("", body, count=1)
        stream = streams[identity]
        if body in stream:
            stream[body]["count"] += 1
        else:
            stream[body] = {"at": _stamp(stamp), **dict(identity), "line": _clip(body), "count": 1,
                            "_stamp": stamp, "_body": body}
    buckets = [list(rows.values()) for rows in streams.values()]
    return [rows[i] for i in range(ROW_LIMIT) for rows in buckets if i < len(rows)][:ROW_LIMIT]


def _payload(rows, errors=(), **meta):
    payload = {**meta, "rows": []}
    if errors:
        payload["partial_errors"] = list(dict.fromkeys(errors))[:6]
    payload = redact_obj(payload)
    contexts = []
    for row in redact_obj(rows[:ROW_LIMIT]):
        contexts.append(row.pop("context", None))
        payload["rows"].append(row)
        if len(json.dumps(payload, ensure_ascii=False).encode()) > SOURCE_BYTES - 60:
            payload["rows"].pop()
            payload["truncated"] = True
            break
    if len(rows) > ROW_LIMIT:
        payload["truncated"] = True
    # Preserve base observations across workloads before spending room on surrounding lines.
    for row, context in zip(payload["rows"], contexts):
        if context:
            row["context"] = context
            if len(json.dumps(payload, ensure_ascii=False).encode()) > SOURCE_BYTES:
                del row["context"]
    return payload, (", ".join(payload["partial_errors"]) if errors else None)


def _read_query(settings, query, start, end, deadline, errors, scope, **kwargs):
    try:
        return [(stamp, labels, safe) for stamp, labels, body in
                _query(settings, query, start, end, deadline, **kwargs) if (safe := redact_log_record(body))]
    except Exception as exc:
        errors.append(f"{scope}: {type(exc).__name__}")
        return []


def not_injector():
    """For evaluations, in the query itself: the fetch and row limits then count only lines that can be shown."""
    return " !~ " + _quote(INJECTOR_LINE.pattern)


def _with_context(settings, entries, start, end, deadline, errors, exclude=""):
    rows = _group_groups(entries)
    for row in [r for r in rows if all(r.get(key) for key in ("namespace", "pod", "container"))][:CONTEXT_GROUPS]:
        selector = _selector(namespace=row["namespace"], pod=row["pod"], container=row["container"]) + exclude
        stamp = row["_stamp"]
        before = _read_query(settings, selector, max(start, stamp - CONTEXT_NS), stamp - 1, deadline, errors,
                             "context", limit=CONTEXT_LINES)
        after = _read_query(settings, selector, stamp + 1, min(end, stamp + CONTEXT_NS), deadline, errors,
                            "context", direction="forward", limit=CONTEXT_LINES)
        if before or after:
            row["context"] = {"before": [_clip(line, CONTEXT_CHARS) for _, _, line in reversed(before)],
                              "after": [_clip(line, CONTEXT_CHARS) for _, _, line in after]}
    for row in rows:
        del row["_stamp"]
        del row["_body"]
    return rows


def related_logs(settings, relations, start, end, deadline):
    entries, errors = [], []
    exclude = not_injector() if relations.run else ""
    for ns, scope in relations.namespaces.items():
        # Closing-76: a caller known from its configuration is read with its own bounded query. A retry storm in the
        # caller's log then cannot push the target's or a dependency's lines out of the query below.
        if scope.caller_pods:
            query = _selector(namespace=ns) + f" | pod=~{_quote(_rx(scope.caller_pods))} |~ {_quote(SEVERITY)}{exclude}"
            entries += [entry for entry in _read_query(settings, query, start, end, deadline, errors, ns,
                                                       limit=CALLER_LOG_FETCH_LIMIT)
                        if entry[1].get("pod") in scope.caller_pods]
        if relations.run:
            if not scope.pods:
                continue
            query = _selector(namespace=ns) + f" | pod=~{_quote(_rx(scope.pods))} |~ {_quote(SEVERITY)}{exclude}"
            entries += [entry for entry in _read_query(settings, query, start, end, deadline, errors, ns)
                        if entry[1].get("pod") in scope.pods]
            continue
        if scope.apps or scope.pods or scope.pod_patterns:
            entries += _read_query(settings, workload_query(ns, scope), start, end, deadline, errors, ns)
    return _payload(_with_context(settings, entries, start, end, deadline, errors, exclude), errors)


def event_time(event):
    return parse_ts((event.get("series") or {}).get("lastObservedTime") or event.get("lastTimestamp")
                    or event.get("eventTime") or event.get("firstTimestamp")
                    or (event.get("metadata") or {}).get("creationTimestamp"))


def archive_events(url, events):
    streams = defaultdict(list)
    for event in events:
        ref = event.get("involvedObject") or {}
        stamp = event_time(event)
        uid, name, namespace = ref.get("uid"), ref.get("name"), ref.get("namespace") or ""
        if stamp is None or not uid or not valid_name(name) or (namespace and not valid_name(namespace)):
            continue
        row = {"uid": uid, "name": name, "kind": ref.get("kind"), "reason": event.get("reason"),
               "type": event.get("type"), "count": (event.get("series") or {}).get("count") or event.get("count") or 1,
               "msg": redact_log_record(event.get("message") or "")[:4000]}
        streams[namespace].append([str(_ns(stamp)), _quote(redact_obj(row))])
    if streams:
        result = httpx.post(url, timeout=3, json={"streams": [
            {"stream": {"source": "k8s_event", "namespace": ns}, "values": sorted(values)}
            for ns, values in streams.items()]})
        result.raise_for_status()


def retained_events(settings, relations, start, end, deadline):
    entries, errors = [], []
    scopes = {ns: scope.uids for ns, scope in relations.namespaces.items()}
    scopes[""] = relations.node_uids
    for ns, uids in scopes.items():
        if uids:
            query = _selector(source="k8s_event", namespace=ns) + f" | json | uid=~{_quote(_rx(uids))}"
            entries += _read_query(settings, query, start, end, deadline, errors, ns or "nodes", limit=40 if ns else 8)
    events = {}
    for stamp, labels, body in sorted(entries, key=lambda row: row[0], reverse=True):
        try:
            event = json.loads(body)
            name, message = event["name"], event.get("msg", "")
        except (ValueError, KeyError, AttributeError, TypeError):
            errors.append("event: invalid record")
            continue
        namespace = labels.get("namespace", "")
        if event.get("uid") not in scopes.get(namespace, ()):
            continue
        key = (namespace, event.get("kind"), name, event.get("reason"), str(message), event["uid"])
        if key not in events:
            events[key] = {"at": _stamp(stamp), "namespace": key[0], "kind": key[1], "name": name,
                           "reason": key[3], "type": event.get("type"), "message": _clip(str(message)),
                           "count": event.get("count", 1), "uid": key[5]}
    return _payload(list(events.values()), errors)


def infrastructure_logs(settings, source, relations, start, end, deadline):
    query, errors = _selector(source=source), []
    if source == "node" and (nodes := relations.nodes()):
        query = '{source="node", node=~' + _quote(_rx(nodes)) + "}"
    if relations.run:
        query = query[:-1] + ', original_time_parsed="true"}'
        start = max(start, _ns(relations.run.created_at))
    pods = [(ns, name, pod) for ns, scope in relations.namespaces.items() for name, pod in scope.pods.items()
            if pod["uid"]]
    identities = {identity for _, name, pod in pods for identity in (name, pod["uid"], *pod["container_ids"])}
    if not identities:
        return _payload([])
    pattern = _identity_pattern(identities)
    if relations.run:
        # A cgroup component prefixes the UID with "pod" and may use underscores.
        uid_pattern = _rx(pod["uid"] for _, _, pod in pods).replace("-", "[-_]")
        cgroup = rf"[-/]pod(?:{uid_pattern})(?:[/.\s]|$)"
        pattern += rf"|(?is:probe.*{cgroup}|{cgroup}.*probe)"
    query += " |~ " + _quote(pattern)

    def eligible(entry):
        return (start <= entry[0] <= end
                and _infrastructure_match(pods, *entry, require_timestamp=bool(relations.run)))

    entries = _read_query(settings, query + " |~ " + _quote(SEVERITY), start, end, deadline, errors, source, limit=40)
    entries = [entry for entry in entries if eligible(entry)]
    if not entries and not errors:
        entries = [entry for entry in _read_query(settings, query, start, end, deadline, errors, source, limit=12)
                   if eligible(entry)]
    rows = _group_groups(entries)
    for row in rows:
        del row["_stamp"]
        del row["_body"]
    return _payload(rows, errors)


def _identity_pattern(identities):
    return r"(?:^|[^A-Za-z0-9.-])(?:" + _rx(identities) + r")(?:$|[^A-Za-z0-9.-])"


_LOG_POD_UID = re.compile(
    r'''(?i)(?:(?:\b(?:pod[_.-]?uid|uid)["']?\s*[:=]\s*["']?|/pods/)([A-Za-z0-9-]{1,128})(?=[\s/"',;.:_-]|$))''')
_CGROUP_POD_UID = re.compile(r"(?:[/\-])pod([0-9a-f]{8}(?:[-_][0-9a-f]{4}){3}[-_][0-9a-f]{12})(?=[/.\s]|$)", re.I)
# Klog may end the physical record inside a quoted value or an output=< block.
_PROBE_OUTPUT = re.compile(
    r'(?:(?<!\S)output=|"output"\s*:\s*)(?:"(?:\\.|[^"\\])*(?:"|\\?\Z)|<.*)', re.S)
_PROBE_POD = re.compile(r'(?:(?<!\S)pod=|"pod"\s*:\s*)"([^"]*)"')


def _infrastructure_match(pods, stamp, labels, body, *, require_timestamp):
    if require_timestamp and labels.get("original_time_parsed") != "true":
        return False
    probe = require_timestamp and "probe" in body.casefold()
    identity_body = _PROBE_OUTPUT.sub(" ", body) if probe else body
    pod_refs = set(_PROBE_POD.findall(identity_body)) if probe else set()
    uids = set(_LOG_POD_UID.findall(identity_body))
    uids.update(uid.replace("_", "-") for uid in _CGROUP_POD_UID.findall(identity_body))
    uids.update(labels[key] for key in ("pod_uid", "uid") if labels.get(key))
    if probe and not uids:
        return False
    matches = 0
    for ns, name, pod in pods:
        if ((labels.get("namespace") and labels["namespace"] != ns) or
                (labels.get("node") and labels["node"] != pod["node"]) or
                (pod["created"] and stamp < _ns(pod["created"])) or
                (require_timestamp and not pod["created"]) or
                (pod_refs and pod_refs != {f"{ns}/{name}"})):
            continue
        if uids:
            if uids == {pod["uid"]}:
                return True
        elif labels.get("pod") == name or re.search(
                _identity_pattern({name, pod["uid"], *pod["container_ids"]}), body):
            matches += 1
    return matches == 1 if require_timestamp else matches > 0


def previous_logs(kube, relations, start, end, deadline):
    from .evidence_depth import _strip, read_pod_log

    candidates = [(ns, pod, meta["uid"], c) for ns, scope in relations.namespaces.items() for pod, meta in scope.pods.items()
                  for c in meta["previous"]]
    rows, errors = [], []
    for ns, pod, uid, container in candidates[:MAX_RESTARTS]:
        try:
            logs = read_pod_log(kube, ns, pod, uid, deadline, container=container, previous=True, timestamps=True,
                                tail_lines=100, limit_bytes=64_000)
            if KUBELET_READ_ERROR.search(logs[:400]):
                raise ValueError("previous log unavailable")
            lines = []
            for line in logs.splitlines():
                stamp = parse_ts(line.partition(" ")[0])
                if relations.run and INJECTOR_LINE.search(line):
                    continue
                if stamp is not None and start <= _ns(stamp) <= end:
                    lines.append((_ns(stamp), _strip(line)))
            labels = {"namespace": ns, "pod": pod, "container": container}
            selected = [i for i, (_, line) in enumerate(lines) if re.search(SEVERITY, line)]
            if not selected and lines:
                selected = [len(lines) - 1]
            groups = _group_groups([(lines[i][0], labels, lines[i][1]) for i in selected])
            index = {(stamp, LEADING_TS.sub("", line, count=1)): i for i, (stamp, line) in enumerate(lines)}
            for row in groups[:3]:
                i = index[row.pop("_stamp"), row.pop("_body")]
                row["context"] = {
                    "before": [_clip(line, CONTEXT_CHARS) for _, line in lines[max(0, i - CONTEXT_LINES):i]],
                    "after": [_clip(line, CONTEXT_CHARS) for _, line in lines[i+1:i+1+CONTEXT_LINES]],
                }
                rows.append(row)
        except Exception as exc:
            errors.append(f"{ns}/{pod}/{container}: {type(exc).__name__}")
    return _payload(rows, errors, targets_truncated=len(candidates) > MAX_RESTARTS)


def alert_history(settings, relations, start, end, deadline):
    entries, errors = [], []
    if relations.run:
        start = max(start, _ns(relations.run.created_at))
    for ns, scope in relations.namespaces.items():
        selectors = {"pod": {name for name, pod in scope.pods.items() if pod["uid"]},
                     "uid": scope.uids, "pod_uid": scope.uids, "app": scope.alert_apps,
                     "endpoint": scope.alert_services, "service": scope.alert_services}
        clauses = [f"{label}=~{_quote(_rx(names))}" for label, names in selectors.items() if names]
        if clauses:
            query = _selector(source="alertmanager", namespace=ns) + " | json | " + " or ".join(clauses)
            entries += _read_query(settings, query, start, end, deadline, errors, ns, limit=40)
    rows = {}
    for stamp, labels, line in sorted(entries, key=lambda row: row[0], reverse=True):
        try:
            alert = json.loads(line)
            namespace = labels.get("namespace")
            scope = relations.namespaces.get(namespace)
            started = parse_ts(alert.get("startsAt"))
            if (started is None or started.tzinfo is None or not start <= _ns(started) <= end
                    or not start <= stamp <= end or scope is None):
                continue
            if not _alert_matches(scope, alert, started, strict=bool(relations.run)):
                continue
            key = (namespace, line)
            rows.setdefault(key, {"at": _stamp(stamp), "namespace": key[0], **alert})
        except (ValueError, TypeError):
            errors.append("alert: invalid record")
    return _payload(list(rows.values()), errors)


def _alert_matches(scope, alert, started, *, strict):
    uid = alert.get("pod_uid") or alert.get("uid")
    if uid and uid not in scope.uids:
        return False
    if alert.get("pod_uid") and alert.get("uid") and alert["pod_uid"] != alert["uid"]:
        return False
    if name := alert.get("pod"):
        pod = scope.pods.get(name)
        if (not pod or not pod["uid"] or strict and not pod["created"]
                or pod["created"] and started < pod["created"] or uid and uid != pod["uid"]
                or alert.get("container") and alert["container"] not in pod["containers"]
                or alert.get("container_id") and alert["container_id"].rsplit("://", 1)[-1] not in pod["container_ids"]):
            return False
        return True
    if alert.get("pod_uid"):
        return any(pod["uid"] == uid and (pod["created"] <= started if pod["created"] else not strict)
                   for pod in scope.pods.values())
    matched = False
    for label, identities in (("app", scope.alert_apps), ("endpoint", scope.alert_services),
                              ("service", scope.alert_services)):
        if name := alert.get(label):
            if not any((not uid or uid == current) and (created <= started if created else not strict)
                       for current, created in identities.get(name, {}).items()):
                return False
            matched = True
    return matched or bool(uid)


def audit_alert_matches(alert, namespace, current_pod):
    """Revalidate the Pod identity recorded at webhook intake against live inventory."""
    if alert.get("namespace") != namespace:
        return False
    name = alert.get("pod")
    if not name:
        # Pod alerts accepted at intake always carry the Pod name.
        return not alert.get("pod_uid")
    started = parse_ts(alert.get("startsAt"))
    if not valid_name(name) or started is None or started.tzinfo is None:
        return False
    pod = current_pod(name)
    md = metadata(pod or {})
    if md.get("name") != name or md.get("namespace", namespace) != namespace or md.get("deletionTimestamp"):
        return False
    scope = Namespace()
    Relations({namespace: scope}).add_pod(scope, name, pod)
    created = scope.pods[name]["created"]
    return created is not None and created.tzinfo is not None and _alert_matches(scope, alert, started, strict=True)


def alert_history_row(alert):
    labels = alert.get("labels") or {}
    fields = ("alertname", "severity", *ALERT_IDENTITIES)
    row = {name: labels[name] for name in fields if isinstance(labels.get(name), str)}
    row.update({name: alert[name] for name in ("status", "startsAt", "endsAt", "fingerprint")
                if isinstance(alert.get(name), str)})
    row = json.loads(redact_log_record(_quote(row)) or "{}")
    summary = (alert.get("annotations") or {}).get("summary")
    if isinstance(summary, str):
        row["summary"] = redact_log_record(summary)
    return {name: _clip(value) for name, value in row.items()}


def archive_alerts(settings, alerts, *, received=None):
    """Store a bounded projection of delivered Alertmanager transitions in Loki."""
    streams = defaultdict(list)
    received = time.time_ns() if received is None else received
    for i, alert in enumerate(alerts):
        labels = alert.get("labels") or {}
        if not valid_name(namespace := labels.get("namespace")) or alert.get("status") not in {"firing", "resolved"}:
            continue
        if row := alert_history_row(alert):
            streams[namespace].append([str(received + i), _quote(row)])
    for ns, values in streams.items():
        for start in range(0, len(values), 100):
            response = httpx.post(f"{settings.loki_url.rstrip('/')}/loki/api/v1/push", timeout=3, json={
                "streams": [{"stream": {"source": "alertmanager", "namespace": ns},
                             "values": values[start:start + 100]}]})
            response.raise_for_status()


def hubble_flows(relations, available):
    edges = defaultdict(Counter)
    latest = {}
    for flow in relations.flows:
        key = (flow.src, flow.dst, flow.dst_service, flow.proto, flow.dport)
        edges[key][flow.verdict] += 1
        if flow.drop_reason:
            edges[key][flow.drop_reason] += 1
        latest[key] = max(flow.ts, latest.get(key, 0))
    keys = sorted(edges, key=lambda key: (bool(edges[key]["DROPPED"] or edges[key]["ERROR"]), latest[key]), reverse=True)
    return _payload([{"at": _stamp(int(latest[key] * 1e9)), "source": key[0], "destination": key[1],
                      "service": key[2], "protocol": key[3], "port": key[4], "observations": dict(edges[key])}
                     for key in keys], [] if available else ["Hubble unavailable"])


ACTIVITY_READS = {
    "client_sessions": "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE backend_type = 'client backend'",
    "database_counters": ("SELECT datname, numbackends, xact_rollback, deadlocks "
                          "FROM pg_catalog.pg_stat_database WHERE datname IS NOT NULL "
                          "ORDER BY numbackends DESC LIMIT 12"),
    "recent_activity": ("SELECT state, wait_event_type, wait_event, xact_start "
                        "FROM pg_catalog.pg_stat_activity WHERE backend_type = 'client backend' "
                        "AND xact_start IS NOT NULL ORDER BY xact_start ASC LIMIT 12"),
}


def database_activity(cfg, ns, workload, relations, executor_for, deadline):
    rows, errors = [], []
    registrations = [service for service in related_databases(cfg, relations, ns, workload)
                     if "sql_read" in service.operations and service.pod_name and service.read_user]
    for service in registrations[:3]:
        scope = relations.namespaces.get(service.namespace)
        pod = scope.pods.get(service.pod_name) if scope else None
        if not pod or not pod["uid"]:
            continue
        try:
            _timeout(deadline)
            executor = executor_for(service.name) if executor_for else None
            if executor is None:
                errors.append(f"{service.name}: dependency executor unavailable")
                continue
        except Exception as exc:
            errors.append(f"{service.name}: {type(exc).__name__}")
            continue
        views = ACTIVITY_READS
        if service.activity_view:
            views = {**ACTIVITY_READS, "client_sessions": "SELECT count(*) FROM activity_sessions",
                     "recent_activity": ("SELECT state, wait_event_type, wait_event, xact_start "
                                         "FROM activity_sessions WHERE xact_start IS NOT NULL "
                                         "ORDER BY xact_start ASC LIMIT 12")}
        if relations.run:
            if not service.activity_view or not pod["created"]:
                errors.append(f"{service.name}: scoped activity view or pod creation time unavailable")
                continue
            since = max(relations.run.created_at, pod["created"]).isoformat()
            bound = f" AND backend_start >= '{since}'"
            views = {
                "client_sessions": views["client_sessions"] + f" WHERE backend_start >= '{since}'",
                "recent_activity": views["recent_activity"].replace(
                    " ORDER BY", bound + f" AND xact_start >= '{since}' ORDER BY"),
            }
        for view, sql in views.items():
            try:
                _timeout(deadline)
                step = executor.prepare({"type": "sql_read", "service": service.name, "sql": sql})
                if (step.get("identity") or {}).get("uid") != pod["uid"]:
                    errors.append(f"{service.name}/{view}: pod identity changed")
                    continue
                _timeout(deadline)
                receipt = executor.execute(step)
                if receipt.get("error") == "diagnostic_read_disabled":
                    errors.append(f"{service.name}/{view}: diagnostic read disabled")
                    break
                if receipt.get("outcome") == "applied" and receipt.get("diagnostic_read") is True:
                    rows.append({"namespace": service.namespace, "service": service.name, "pod": service.pod_name,
                                 "view": view, "output": redact_log_record(receipt.get("output") or "")[:800],
                                 "truncated": receipt.get("truncated", False) or len(receipt.get("output") or "") > 800})
                else:
                    errors.append(f"{service.name}/{view}: diagnostic read unverified")
            except Exception as exc:
                errors.append(f"{service.name}/{view}: {type(exc).__name__}")
    return _payload(rows, errors, targets_truncated=len(registrations) > 3)
