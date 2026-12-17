"""Router: deterministic rules first, optional LLM classifier second (can only raise the level)."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .config import AppConfig
from .evidence import Bundle
from .evidence_workload import OWNER_SOURCE
from .incidents import PROXY_LDS_REJECTED
from .k8s import parse_ts
from .remediation import remediation_hint  # public deterministic fallback
from .route_latency import METRIC as ROUTE_LATENCY_METRIC

LEVEL_ORDER = {"SIMPLE": 0, "NORMAL": 1, "COMPLEX": 2, "HIGH_RISK": 3}
WORKFLOW = {"SIMPLE": "simple_group", "NORMAL": "normal_group", "COMPLEX": "complex_group", "HIGH_RISK": "high_risk_group"}
PULL_REASONS = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName"}
CRASH_REASONS = {"CrashLoopBackOff"}
# Mean-latency threshold shared with the TargetHighLatency alert (avg > 0.5s).
LATENCY_SIGNAL_MS = 500.0
# Keys evidence.py always writes (often empty or healthy); only their observed values may raise the signal.
_STANDARD_LATENCY_KEYS = {"mean_latency_ms_1m", "usual_latency_ms_24h", "db_pool_active", "db_pool_max",
                          "db_pool_pending_threads", "db_pool_acquire_timeouts_5m"}
# Closing-88: a service reported as slow is only normal again near its own usual level. The alert threshold alone calls a
# service healthy that answers many times slower than it usually does.
USUAL_LATENCY_FACTOR = 3.0
USUAL_LATENCY_MARGIN_MS = 50.0
# 2026-11-14: routing-critical Kubernetes reads vs optional context. An optional gap (Loki 503, code_refs timeout)
# is recorded but never turns an incident into "insufficient → operator" by itself.
CRITICAL_SOURCES = frozenset({"deployment", "pod_status", "service", "endpoints"})
OPTIONAL_SOURCES = frozenset({"loki", "code_refs", "configmap", "node", "prometheus", "k8s_event"})
# Warning events on the workload's own pods that show the symptom is (recently) active even when the pod is ready now.
_INSTABILITY_EVENTS = {"Unhealthy", "BackOff", "Failed", "FailedMount", "FailedScheduling", "Evicted", "OOMKilling",
                       "FailedCreatePodSandBox", "ProbeWarning"}
# Router-failure reason codes that a fresh read-only collection can plausibly fix (bounded recovery, not authority).
RECOLLECTABLE_CODES = frozenset({"critical_evidence_unavailable", "workload_evidence_missing", "no_routing_evidence",
                                 "feature_extraction_failed"})


def critical_sources(bundle: Bundle) -> frozenset[str]:
    kind = bundle.workload_kind
    if kind == "Deployment":
        return CRITICAL_SOURCES | {item.source for item in bundle.items if item.source == "replicaset"}
    sources = {"pod_status"}
    if kind in OWNER_SOURCE:
        sources.add(OWNER_SOURCE[kind])
    if kind == "CronJob":
        sources.add("job")
    elif kind == "Job":
        sources.update(item.source for item in bundle.items if item.source == "cronjob")
    return frozenset(sources)


def has_workload_evidence(bundle: Bundle) -> bool:
    if not bundle.pods:
        return False
    if bundle.workload_kind == "Deployment":
        return bundle.deployment is not None
    if bundle.workload_kind == "Pod":
        return True
    source = OWNER_SOURCE.get(bundle.workload_kind)
    return any(item.source == source and item.payload and not item.error for item in bundle.items)


class ClassifierRecoveryExhausted(RuntimeError):
    """The engine already consumed the shared provider/validation retry budget."""


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None   # NaN and Inf are unobserved, not zero


def latency_above_usual(metrics: dict, workload: str) -> dict | None:
    """Current mean latency against the workload's own usual level of the last 24 h. None: near the usual level, or no history to compare."""
    current = _num(((metrics or {}).get("mean_latency_ms_1m") or {}).get(workload))
    usual = _num(((metrics or {}).get("usual_latency_ms_24h") or {}).get(workload))
    if current is None or usual is None or usual < 0:
        return None
    if current <= max(usual * USUAL_LATENCY_FACTOR, usual + USUAL_LATENCY_MARGIN_MS):
        return None
    return {"mean_latency_ms_1m": current, "usual_latency_ms_24h": usual}


def _metric_latency_signal(metrics: dict) -> bool:
    """Observed slowness or pool pressure. The keys are present for every incident, so key presence alone is not a signal."""
    m = metrics or {}
    if any((_num(v) or 0) > LATENCY_SIGNAL_MS for v in (m.get("mean_latency_ms_1m") or {}).values()):
        return True
    if any(isinstance(v, dict) and (_num(v.get("slow_requests")) or 0) >= 3
           for v in (m.get(ROUTE_LATENCY_METRIC) or {}).values()):
        return True
    if any((_num(v) or 0) > 0 for k in ("db_pool_pending_threads", "db_pool_acquire_timeouts_5m")
           for v in (m.get(k) or {}).values()):
        return True
    active, mx = m.get("db_pool_active") or {}, m.get("db_pool_max") or {}
    for a, v in active.items():
        cap = _num(mx.get(a))
        if cap and cap > 0 and (_num(v) or 0) >= cap:
            return True
    # Legacy/other bundles that key latency or pool facts directly keep their previous meaning.
    return any(("latency" in str(k).lower() or "pool" in str(k).lower()) and k not in _STANDARD_LATENCY_KEYS and v
               for k, v in m.items())


def _recent_instability(b: Bundle, recent_minutes: int, now: datetime) -> list[str]:
    """Abnormal container exits and own-pod Warning events inside the recent window (observed, not inferred)."""
    window = recent_minutes * 60
    own = {p.get("name") for p in b.pods if p.get("name")}
    prefix = f"Pod/{b.workload}-"
    out: set[str] = set()

    def recent(ts) -> bool:
        t = parse_ts(ts)
        return t is not None and 0 <= (now - t).total_seconds() <= window

    for p in b.pods:
        for c in p.get("containers") or []:
            abnormal = (c.get("last_terminated_reason") not in (None, "Completed")
                        or c.get("last_exit_code") not in (None, 0))
            if abnormal and recent(c.get("last_terminated_at")):
                out.add(f"restart:{c.get('last_terminated_reason') or 'exit'}")
    for e in b.events:
        obj = str(e.get("object") or "")
        if not (obj in {f"Pod/{n}" for n in own} or obj.startswith(prefix)):
            continue
        reason = str(e.get("reason") or "")
        failing_kill = reason == "Killing" and "fail" in str(e.get("message") or "").lower()
        if ((e.get("type") == "Warning" and reason in _INSTABILITY_EVENTS) or failing_kill) and recent(e.get("last")):
            out.add(f"event:{reason}")
    return sorted(out)


@dataclass
class Decision:
    level: str
    workflow: str
    features: dict[str, Any]
    rationale: str
    confidence: float | None
    decided_by: str
    llm: dict | None = None
    policy: dict | None = None


def extract_features(b: Bundle, recent_minutes: int = 15, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    reasons = sorted({c["waiting_reason"] for p in b.pods for c in p["containers"] if c.get("waiting_reason")})
    event_reasons = sorted({str(e.get("reason")) for e in b.events if e.get("reason")})
    evidence_sources = sorted({i.source for i in b.items if not i.error and i.payload is not None})
    dep = b.deployment or {}
    svc = b.service
    created = parse_ts(dep.get("recent_rollout_at") or dep.get("current_revision_created"))
    age_min = (now - created).total_seconds() / 60 if created else None
    revs = dep.get("revisions") or []
    cur = dep.get("current_revision")
    cur_images = dep.get("images") or []
    prev_diff = [r for r in revs if r["revision"] != cur and r["images"] != cur_images]
    selector_mismatch = bool(
        svc and svc.get("selector") and not svc.get("matching_pods") and svc.get("pods_labeled_app_eq_service"))
    from .service_health import service_state
    backend = service_state(svc)
    no_endpoints = backend == "missing" if backend in ("missing", "ready") else None
    callers_failing = [c["name"] for c in b.callers if (c.get("http_5xx_rate_per_s") or 0) > 0]
    caller_errors_in_logs = [c["name"] for c in b.callers if any(l.startswith(f"[{c['name']}]") for l in b.logs)]
    ready_pods = [p["name"] for p in b.pods if all(c.get("ready") for c in p["containers"]) and p["containers"]]
    return {
        "waiting_reasons": reasons,
        "image_pull_failing": bool(set(reasons) & PULL_REASONS),
        "crashloop": bool(set(reasons) & CRASH_REASONS),
        # Error logs can outlive a transient startup 5xx; count current
        # metrics-based caller failures for the SIMPLE blast-radius rule.
        "affected_workload_count": 1 + len(set(callers_failing)),
        "recent_rollout": age_min is not None and age_min <= recent_minutes,
        "current_revision_age_min": round(age_min, 1) if age_min is not None else None,
        "current_revision": cur,
        "has_previous_revision": bool(prev_diff),
        "service_selector_matches_zero_pods": selector_mismatch,
        "service_has_no_endpoints": no_endpoints,
        "service_backend_state": backend,
        "http_5xx_rate_per_s": (b.metrics.get("http_5xx_rate_per_s") or {}).get(b.workload),
        # Zero endpoints because the workload's own pods are not ready (crash, OOM, pull failure, restarting) is a workload
        # problem, not a routing change. A routing fault is: selector matches nothing although labelled pods exist.
        "endpoints_empty_because_workload_down": bool(
            no_endpoints and not selector_mismatch and (not ready_pods)
            and (set(reasons) & (CRASH_REASONS | PULL_REASONS | {"OOMKilled", "ContainerCreating", "CreateContainerConfigError"})
                 or any(c.get("last_terminated_reason") == "OOMKilled" or (c.get("restart_count") or 0) > 0
                        for p in b.pods for c in p["containers"]))),
        "ready_pods": len(ready_pods),
        "replica_account_failure": dep.get("replica_account_failure"),
        **({"rollout_readiness_failure": dep["rollout_readiness_failure"]} if dep.get("rollout_readiness_failure") else {}),
        **({"csi_registration_failure": dep["csi_registration_failure"]} if dep.get("csi_registration_failure") else {}),
        "dependent_callers_failing": sorted(set(callers_failing) | set(caller_errors_in_logs)),
        "evidence_errors": sorted({i.source for i in b.items if i.error}),
        "evidence_sources": evidence_sources,
        "evidence_source_count": len(evidence_sources),
        "event_reasons": event_reasons,
        "network_drop_signal": "NetworkDrop" in event_reasons,
        "oom_killed": "OOMKilled" in reasons or "OOMKilling" in event_reasons or "OOMKilled" in event_reasons,
        "latency_signal": bool({"HighLatency", "SlowResponse", "PoolExhausted", "PoolHold"} & set(event_reasons))
            or _metric_latency_signal(b.metrics),
        "protected_resource": any(i.target and any(
                                      f"/{kind}/" in i.target and
                                      not (kind == "Node" and i.source == "node" and i.supporting)
                                      for kind in ("Node", "Secret", "Namespace"))
                                  for i in b.items),
        "recent_instability": _recent_instability(b, recent_minutes, now),
        "optional_evidence_gaps": sorted({i.source for i in b.items if i.error} & OPTIONAL_SOURCES),
    }


def rules_decide(f: dict[str, Any]) -> tuple[str, str]:
    if f.get("network_drop_signal") or "NetworkDrop" in f.get("signal_reasons", []):
        return "HIGH_RISK", ("NetworkDrop: observed dropped/error traffic on a workload path; "
                             "operator handoff, no automatic action (non-overridable).")
    routing_fault = f["service_has_no_endpoints"] and f["dependent_callers_failing"] and not f.get("endpoints_empty_because_workload_down")
    if f["protected_resource"] or f["service_selector_matches_zero_pods"] or routing_fault:
        why = []
        if f["protected_resource"]:
            why.append("protected resource implicated")
        if f["service_selector_matches_zero_pods"]:
            why.append("Service selector matches 0 pods while pods for the workload exist")
        if routing_fault:
            why.append("Service has 0 ready endpoints while its pods are not the cause")
        if f["dependent_callers_failing"]:
            why.append(f"dependent callers failing: {', '.join(f['dependent_callers_failing'])}")
        return "HIGH_RISK", "; ".join(why) + " -> traffic-routing change with cross-service blast radius (non-overridable)."
    if PROXY_LDS_REJECTED in f.get("signal_reasons", ()):
        return "COMPLEX", "Envoy 리스너 설정 거부가 관측되어 프록시 버전과 변경 이력, 영향 경로를 조사합니다."
    if (f["image_pull_failing"] or f["crashloop"]) and f["recent_rollout"] and (
        f["affected_workload_count"] == 1 or (f["ready_pods"] > 0 and not f["service_has_no_endpoints"])
    ):
        return "SIMPLE", (f"Deployment with {', '.join(f['waiting_reasons'])} after a rollout "
                          f"{f['current_revision_age_min']} min ago (revision {f['current_revision']}).")
    if f["oom_killed"] or f["latency_signal"]:
        return "NORMAL", "bounded OOM/latency signal; requires multi-source analysis without automatic action."
    return "COMPLEX", "no deterministic SIMPLE/NORMAL/HIGH_RISK pattern matched."


ROUTER_PROMPT = """Classify the incident severity for automated remediation routing.
Levels: SIMPLE (single workload, clear recent change), NORMAL (bounded OOM/latency),
COMPLEX (unclear/multi-cause), HIGH_RISK (traffic routing / protected resource / irreversible risk).
Rule engine features:
{features}
Evidence summary:
{evidence}
Rule engine proposal: {rule_level} ({rule_why})
Write rationale in English and rationale_ko as the same reasoning in natural Korean (한국어) for the on-call operator;
keep identifiers (service, Pod, alert names) as written.
In evidence_refs, list only the exact top-level evidence IDs from Evidence summary that support your rationale.
Return an empty list if you did not rely on any evidence IDs.
"""


class NoEligibleModel(ValueError):
    """The selected vendor has no priced model meeting the requested quality floor."""


def score_models(level: str, cfg: AppConfig, *, anthropic: bool | None = None) -> dict[str, Any]:
    """Hard safety gate, then relative quality/cost/throughput; never guess missing prices.

    `anthropic` picks the vendor explicitly (the Application provider can differ from the incident provider)."""
    p = cfg.router
    if anthropic is None:
        anthropic = cfg.llm.provider in ("claude_cli", "anthropic_api")
    candidates = []
    for model in sorted(p.model_quality):
        if model.startswith("claude") != anthropic:
            continue
        price = cfg.llm.prices.get(model)
        quality, throughput = p.model_quality[model], p.model_throughput.get(model)
        if not price or throughput is None or "input" not in price or "output" not in price:
            candidates.append({"model": model, "eligible": False, "reason": "unknown price or throughput"})
            continue
        if quality < p.min_quality[level]:
            candidates.append({"model": model, "eligible": False, "reason": "below quality floor"})
            continue
        # Comparable estimate: 1000 input + 500 output tokens; not an actual bill.
        cost = (price["input"] * 1000 + price["output"] * 500) / 1e6
        candidates.append({"model": model, "eligible": True, "quality": quality,
                           "throughput": throughput, "estimated_cost_usd": round(cost, 6)})
    eligible = [c for c in candidates if c["eligible"]]
    if not eligible:
        raise NoEligibleModel("no eligible priced model for level")
    max_cost = max(c["estimated_cost_usd"] for c in eligible)
    min_cost = min(c["estimated_cost_usd"] for c in eligible)
    # v2: the cost term is on a log scale between the cheapest and the dearest eligible model. On a linear scale one
    # very expensive candidate (gpt-6-astra is 5x gpt-6.1-sol) made every other model look free, so a simple incident
    # picked the mid tier over the low tier. For the previous OpenAI lineup every v1 selection is unchanged; for the
    # Claude map SIMPLE moves sonnet -> haiku (the low tier, as the plan intends for simple incidents).
    span = math.log(max_cost / min_cost) if min_cost > 0 and max_cost > min_cost else 0.0
    for c in eligible:
        cost_term = 1 - math.log(c["estimated_cost_usd"] / min_cost) / span if span else 1.0
        c["score"] = round(p.quality_weight * c["quality"] +
                           p.cost_weight * cost_term +
                           p.throughput_weight * c["throughput"], 6)
    selected = sorted(eligible, key=lambda c: (-c["score"], c["model"]))[0]
    return {"version": p.version, "weights": {"quality": p.quality_weight, "cost": p.cost_weight,
            "throughput": p.throughput_weight}, "price_version": cfg.llm.prices_version,
            "candidate_scores": candidates, "selected_model": selected["model"],
            "selected_reason": "highest eligible weighted score; lexical tie-break",
            "workflow": WORKFLOW[level], "price_basis_tokens": {"input": 1000, "output": 500}}


def _handoff(f: dict, reason: str, cfg: AppConfig) -> Decision:
    return Decision("HIGH_RISK", WORKFLOW["HIGH_RISK"], f, reason, None, "router_failure",
                    policy={"version": cfg.router.version, "handoff_only": True, "selected_reason": reason})


def decide(b: Bundle, recent_minutes: int, llm_classify: Callable[[str], dict] | None = None,
           cfg: AppConfig | None = None, signal_reasons: list[str] | None = None, *,
           allow_authority_shortcut: bool = True) -> Decision:
    cfg = cfg or AppConfig()
    required = critical_sources(b)
    try:
        f = extract_features(b, recent_minutes)
        if b.workload_kind != "Deployment":
            f["workload_kind"] = b.workload_kind
        observed_oom, observed_latency = f['oom_killed'], f['latency_signal']
        f["signal_reasons"] = sorted(set(signal_reasons or []))
        f["network_drop_signal"] = f.get("network_drop_signal", False) or "NetworkDrop" in f["signal_reasons"]
        f["oom_killed"] |= any("oom" in s.lower() for s in f["signal_reasons"])
        f["latency_signal"] |= any("latency" in s.lower() or "slow" in s.lower() or "pool" in s.lower()
                                   for s in f["signal_reasons"])
        if any("latency" in s.lower() or "slow" in s.lower() for s in f["signal_reasons"]):
            slower = latency_above_usual(b.metrics, b.workload)
            if slower:
                f["latency_above_usual"], observed_latency = slower, True
        level, why = rules_decide(f)
        error_logs = any(any(word in line.lower() for word in ('error', 'exception', 'traceback', 'failed'))
                         for line in b.logs)
        direct_failure = bool((f.get('http_5xx_rate_per_s') or 0) > 0 or f['waiting_reasons'] or observed_oom or observed_latency
                              or f.get('replica_account_failure') or f.get('rollout_readiness_failure')
                              or f.get('csi_registration_failure')
                              or f['service_has_no_endpoints'] or f['dependent_callers_failing']
                              or PROXY_LDS_REJECTED in f['signal_reasons']
                              or error_logs)
        complete = bool(b.deployment and b.pods and b.service is not None
                        and f.get('service_backend_state') == 'ready'
                        and not (set(f['evidence_errors']) & required))
        f['evidence_state'] = ('fault_observed' if direct_failure else 'currently_healthy'
                               if complete and f['ready_pods'] == len(b.pods) and not f['service_has_no_endpoints']
                               else 'insufficient')
    except Exception as e:  # malformed evidence must not become an automatic action
        return _handoff({"evidence_error": type(e).__name__, "reason_code": "feature_extraction_failed"},
                        "feature extraction failed; operator handoff", cfg)
    # Collection failures cannot erase an already proven deterministic safety boundary.
    if level != 'HIGH_RISK' and b.items and (set(f["evidence_errors"]) & required):
        return _handoff({**f, 'reason_code': 'critical_evidence_unavailable'}, "critical evidence unavailable; operator handoff", cfg)
    if level != 'HIGH_RISK' and b.items and not has_workload_evidence(b):
        missing = "deployment/pod" if b.workload_kind == "Deployment" else "target workload"
        return _handoff({**f, 'reason_code': 'workload_evidence_missing'}, f"{missing} evidence missing; operator handoff", cfg)
    if level != 'HIGH_RISK' and not b.items and b.deployment is None and not b.pods and b.service is None:
        return _handoff({**f, 'reason_code': 'no_routing_evidence'}, "no routing evidence; operator handoff", cfg)
    if (allow_authority_shortcut and level != 'HIGH_RISK' and f['signal_reasons'] == ['ReplicaCreationFailed']
            and (f.get('replica_account_failure') or {}).get('reason') == 'service_account_missing'
            and f['ready_pods'] >= (b.deployment or {}).get('replicas', 1)
            and not (f['waiting_reasons'] or f['recent_instability'] or f['oom_killed'] or f['latency_signal']
                     or f['dependent_callers_failing'] or (f.get('http_5xx_rate_per_s') or 0) > 0 or error_logs)
            and (b.service is None or f['service_backend_state'] == 'ready')):
        reason = ('현재 배포의 새 복제본은 참조한 서비스 계정이 없어 생성되지 않았습니다. '
                  '기존 복제본은 준비 상태이며 서비스 계정 참조 변경은 운영자 조치가 필요합니다.')
        return Decision('SIMPLE', WORKFLOW['SIMPLE'], {**f, 'reason_code': 'service_account_authority'},
                        reason, None, 'rules_authority_boundary', policy={'handoff_only': True, 'selected_reason': reason})
    if allow_authority_shortcut and level != 'HIGH_RISK' and f['signal_reasons'] == ['ProgressDeadlineExceeded']:
        from .rollout_readiness import READINESS_PATH_AUTHORITY
        proof = f.get('rollout_readiness_failure') or {}
        observed = parse_ts(proof.get('observed_at'))
        if (proof.get('reason') == READINESS_PATH_AUTHORITY and observed and observed.tzinfo
                and 0 <= (datetime.now(timezone.utc) - observed).total_seconds() <= 120
                and not (f['waiting_reasons'] or set(f['recent_instability']) - {'event:Unhealthy'}
                         or f['oom_killed'] or f['latency_signal'] or f['dependent_callers_failing']
                         or (f.get('http_5xx_rate_per_s') or 0) > 0 or error_logs
                         or 'k8s_event' in f['evidence_errors'])
                and (b.service is None or f['service_backend_state'] == 'ready')):
            reason = ('이미지가 같은 새 리비전에서 준비 상태 확인 경로만 달라졌고 새 Pod는 HTTP 404를 반환합니다. '
                      '이전 리비전은 준비 상태이며 경로 수정에는 운영자 확인이 필요합니다.')
            return Decision('SIMPLE', WORKFLOW['SIMPLE'], {**f, 'reason_code': READINESS_PATH_AUTHORITY},
                            reason, None, 'rules_authority_boundary',
                            policy={'handoff_only': True, 'selected_reason': reason})
    if allow_authority_shortcut and level != 'HIGH_RISK' and f['signal_reasons'] == ['FailedMount']:
        from .workload_signals import CSI_REGISTRATION_AUTHORITY

        proof = f.get('csi_registration_failure') or {}
        observed = parse_ts(proof.get('observed_at'))
        if (proof.get('reason') == CSI_REGISTRATION_AUTHORITY and observed
                and 0 <= (datetime.now(timezone.utc) - observed).total_seconds() <= 120
                and [p.get('uid') for p in b.pods] == [proof.get('pod_uid')] and f['ready_pods'] == 0
                and not (set(f['recent_instability']) - {'event:FailedMount'} or f['oom_killed']
                         or f['latency_signal'] or f['dependent_callers_failing'] or error_logs
                         or (f.get('http_5xx_rate_per_s') or 0) > 0 or 'k8s_event' in f['evidence_errors'])
                and (b.service is None or (f['service_has_no_endpoints']
                     and b.service.get('matching_pods') == [proof.get('pod')]))):
            reason = (f"{proof['node']} 노드의 kubelet이 CSI 드라이버 {proof['driver']}의 미등록을 기록했습니다. "
                      f"볼륨 {proof['persistent_volume']}을 마운트할 수 없어 새 Pod가 시작되지 않습니다. "
                      "노드의 스토리지 드라이버 등록은 운영자 조치가 필요합니다.")
            return Decision('SIMPLE', WORKFLOW['SIMPLE'], {**f, 'reason_code': CSI_REGISTRATION_AUTHORITY},
                            reason, None, 'rules_authority_boundary',
                            policy={'handoff_only': True, 'selected_reason': reason})
    if level != 'HIGH_RISK' and f['evidence_state'] in ('currently_healthy', 'insufficient'):
        reason = ('현재 건강 상태와 최초 증상 해소를 새 관측으로 다시 확인합니다.'
                  if f['evidence_state'] == 'currently_healthy' else '직접 근거가 부족하여 새 관측 후 진단을 계속합니다.')
        return Decision(level, WORKFLOW[level], f, reason, None, 'evidence_state',
                        policy={**score_models(level, cfg), 'recheck_required': True, 'selected_reason': reason})
    out = None
    # The classifier cannot change a deterministic safety boundary. The high-risk
    # workflow still prepares the operator briefing and verifies its evidence.
    if llm_classify is not None and level != "HIGH_RISK":
        from .flowgraph import router_dispatch_summary
        prompt = ROUTER_PROMPT.format(features=json.dumps(f, default=str),
                                      evidence=router_dispatch_summary(b),
                                      rule_level=level, rule_why=why)
        classifier_attempts = []
        for attempt in range(1 + cfg.recovery.transient_model_retries):
            try:
                out = llm_classify(prompt + (f'\nBounded classifier retry {attempt}: re-evaluate confidence.' if attempt else ''))
                if not isinstance(out, dict) or out.get('level') not in LEVEL_ORDER or not isinstance(out.get('rationale'), str) \
                        or not out['rationale'].strip() or isinstance(out.get('confidence'), bool) \
                        or not isinstance(out.get('confidence'), (int, float)) or not 0 <= out['confidence'] <= 1:
                    raise ValueError('invalid classifier result')
                if out['confidence'] >= cfg.min_confidence:
                    break
                classifier_attempts.append({'attempt': attempt + 1, 'outcome': 'low_confidence'})
                out = None
            except Exception as e:
                from .runlog import RunStopped
                if isinstance(e, RunStopped):
                    raise
                classifier_attempts.append({'attempt': attempt + 1, 'outcome': type(e).__name__})
                out = None
                if isinstance(e, ClassifierRecoveryExhausted):
                    break
        if classifier_attempts:
            f['classifier_attempts'] = classifier_attempts
        if out is None:
            level = max((level, 'NORMAL'), key=lambda value: LEVEL_ORDER[value])
            return Decision(level, WORKFLOW[level], f, why + ' Classifier recovery exhausted; rules floor retained.',
                            None, 'rules_fallback', policy={**score_models(level, cfg), 'classifier_attempts': classifier_attempts})
        if out["level"] == "HIGH_RISK":
            # Policy C: only the deterministic rules may declare HIGH_RISK (protected resources, routing faults). The LLM may
            # still raise up to COMPLEX for deeper analysis, but it cannot take away automatic handling by itself.
            if level != "COMPLEX":
                why += f" LLM raised level {level}->COMPLEX (HIGH_RISK is reserved for the rules): {out['rationale'][:300]}"
                level = "COMPLEX"
            else:
                why += f" LLM suggested HIGH_RISK; rules keep COMPLEX: {out['rationale'][:300]}"
        elif LEVEL_ORDER[out["level"]] > LEVEL_ORDER[level]:
            why += f" LLM raised level {level}->{out['level']}: {out['rationale'][:300]}"
            level = out["level"]
        elif LEVEL_ORDER[out["level"]] < LEVEL_ORDER[level]:
            why += f" LLM suggested lower level {out['level']}; conservative rule level kept."
        else:
            why += f" LLM agrees: {out['rationale'][:300]}"
    try:
        policy = score_models(level, cfg)
    except (ValueError, KeyError, TypeError) as e:
        return _handoff(f, f"model policy unavailable ({type(e).__name__}); operator handoff", cfg)
    if level == "HIGH_RISK":
        return Decision(level, WORKFLOW[level], f, why, None, "rules",
                        policy={**policy, "classifier_skipped": "deterministic_high_risk"})
    return Decision(level, WORKFLOW[level], f, why, out["confidence"] if out else 1.0,
                    "rules+llm" if out else "rules", llm=out, policy=policy)

