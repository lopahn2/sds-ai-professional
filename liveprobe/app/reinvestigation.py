"""Durable read-only investigation claims and the evidence presented to the planner."""
from __future__ import annotations

import json
import logging
import math
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from sqlalchemy import event, select
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

from .evidence import Bundle, EvidenceItem, compact_summary
from .handoff_classes import AUTHORITY_BOUNDARY
from .models import (Action, AuditLog, Incident, OperatorCommand, OperatorMessage, OperatorQuestion, RemediationPlan,
                     RunControl, WorkflowRun)
from .router import critical_sources

FRESH_SECONDS = 300
MAX_AUTO_RUNS = 3
QUOTA = {"quota", "quota_wait", "account_limited"}
EVIDENCE_ITEM_CHARS = 800
REVISION_CONTEXT_CHARS = 800
EVIDENCE_KEY_ORDER = {key: index for index, key in enumerate((
    "namespace", "name", "reserved_values", "reserved_values_error", "uid", "kind", "target", "selector", "labels",
    "ports", "status", "phase", "reason",
    "ready_endpoints", "matching_pods", "replicas", "ready_replicas", "available_replicas", "containers",
))}
# Label maps are matched key by key against selectors: a missing key reads as an absent label (2026-11-30 #1807, where
# the planner refused a correct selector fix because lifecycle/managed labels had been cut). They get room up to this
# size, and any key that still cannot fit is counted under OMITTED_KEYS instead of disappearing.
LABEL_MAP_KEYS = frozenset({"labels", "selector", "matchLabels"})
LABEL_MAP_CHARS = 400
LABEL_ITEM_CHARS = 1600  # all label maps of one evidence item together (the bounded overrun of an item)
OMITTED_KEYS = "_omitted_keys"
CHAT_REINVESTIGATE = frozenset({"다시 조사", "재조사", "다시 분석", "investigate again", "re-run"})
CHAT_STOP = frozenset({"중단", "멈춰", "그만", "stop", "재조사 중단", "조사 중단"})
CHAT_CASE_FORMS = {"재조사를 중단": "재조사 중단", "조사를 중단": "조사 중단"}
CHAT_POLITE_ENDING = re.compile(r"\s*(?:(?:해\s*)?(?:주세요|주십시오|줘)|하세요|부탁합니다|부탁드립니다)$|\s+please$")
CHAT_BOUNDARY = " \t\r\n.!?,;:…。，！？\"'“”‘’()[]"
FINDING_SOURCES = {
    "cpu_limit_binding": {"pod_status", "deployment", "prometheus", "usage_history"},
    "cpu_limit_from_admission": {"pod_status", "deployment", "prometheus", "usage_history"},
    "namespace_default_limits": {"pod_status", "deployment", "limitrange"},
    "recent_restart": {"pod_status", "k8s_event", "deployment"},
    "db_pool_state": {"prometheus", "pool_trend"},
    "latency_above_usual": {"prometheus"},
    "dependency_without_ready_endpoints": {"dependency"},
    "caller_retry_amplification": {"caller_load"},
    "source_connection_leak": {"source", "deployment"},
    "caller_retry_without_backoff": {"source", "caller_load"},
    "dependency_access_config": {"source", "dependency"},
}
OBSERVATION_RESOURCE = re.compile(
    r"(?a:\b(?:pods?|deployments?|services?|endpoints?|nodes?|replicas?|logs?|metrics?|events?)\b)"
    r"|파드|포드|복제본|엔드포인트|로그|메트릭|서비스|노드|배포|클러스터|준비된\s*인스턴스|재시작\s*횟수",
    re.I,
)
OBSERVATION_STATE = re.compile(
    r"\b(?:status|state|health|ready|readiness|running|pending|count|selector|restart count)\b"
    r"|상태|준비|정상|개수|몇\s*개|셀렉터|선택자|재시작\s*횟수|오류\s*율", re.I,
)
OBSERVATION_READ = re.compile(
    r"\b(?:check|inspect|show|list|observe|report|current|what|how many)\b|현재|조회|확인|알려|보여|수집|\?", re.I,
)
OBSERVATION_DATA = re.compile(r"\b(?:logs?|metrics?|events?)\b|로그|메트릭|이벤트|지표", re.I)
OPERATOR_FACT = re.compile(
    r"\b(?:approv\w*|authoriz\w*|permission|schedule\w*|plan(?:ned|s)?|tonight|tomorrow)\b"
    r"|승인|허가|동의|예정|일정|오늘\s*밤|내일", re.I,
)
CODE_ACTION_CONFLICTS = frozenset({"code_action_target_busy", "code_action_owns_target"})
# Trusted codes emitted by the server. Unmapped codes may represent new authority boundaries.
INCIDENT_BUDGET_EXHAUSTED = "incident_budget_exhausted"
REOPENABLE = frozenset({
    INCIDENT_BUDGET_EXHAUSTED,
    "no_confident_plan", "planner_failed", "planner_quota", "plan_outside_limits",
    "kubernetes_plan_rejected", "dependency_step_rejected", "plan_rejected",
    "dependency_still_unavailable", "suspected_code_defect", "code_action_refused",
    "same_cause_repeated", "loop_cap_reached", "loop_disabled",
    "observation_failed", "observation_needed", "analysis_quota", "analysis_incomplete", "failure_analysis_unavailable",
    "reinvestigation_write_changed", "policy_changed",
}) | CODE_ACTION_CONFLICTS
EVALUATION_CONTINUATION_STATUSES = {"awaiting_operator", "recovery_review", "resolved", "handed_off", "failed"}


def claim_evaluation_continuation(plans, iid, qid, request_id, message, actor):
    """Attach an evaluation operator's hint to a guarded reinvestigation claim."""
    from . import db
    from .evalrun import _settled, active_evaluation_reservation
    from .redact import redact
    from .remediation_plans import PlanError, question_text, settled_driver_reason

    hint = redact(message.strip())
    if not hint:
        raise PlanError("continuation_message_required", 422)
    with db.session() as s:
        inc = plans.lock_question_incident(s, iid, wait=False)
        if reason := settled_driver_reason(inc):
            raise PlanError(reason)
        if not active_evaluation_reservation(s, inc):
            raise PlanError("evaluation_continuation_unavailable")
        for run in reinvestigation_runs(s, iid):
            snapshot = run.snapshot or {}
            if snapshot.get("request_id") == request_id and snapshot.get("trigger") == "operator":
                if snapshot.get("operator_hint") != hint or (qid and snapshot["question_id"] != qid):
                    raise PlanError("reinvestigation_request_mismatch")
                return {"question_id": snapshot["question_id"], "run_id": run.id,
                        "status": run.status, "claimed": False}

        if (inc.status not in EVALUATION_CONTINUATION_STATUSES or inc.hidden_at is not None
                or not _settled(s, iid) or not running_control(s, iid)):
            raise PlanError("evaluation_continuation_unavailable")
        if qid is None:
            question = s.scalar(select(OperatorQuestion).where(
                OperatorQuestion.incident_id == iid, OperatorQuestion.status == "open")
                .order_by(OperatorQuestion.id).limit(1))
            if question is None:
                reason = "analysis_incomplete"
                question = OperatorQuestion(incident_id=iid, reason_code=reason, status="open",
                                            question_ko=question_text(reason))
                s.add(question)
                s.flush()
            qid = question.id
        if inc.status != "awaiting_operator":
            inc.status, inc.closed_at = "awaiting_operator", None
            handoff = dict(inc.handoff or {})
            handoff.pop("observed_recovery", None)
            if handoff.get("workflow_status") == "verified":
                handoff["workflow_status"] = "unverified"
            inc.handoff = handoff
        claim = plans._claim_reinvestigation_locked(s, inc, qid, request_id, actor, "operator")
        run = s.get(WorkflowRun, claim["run_id"])
        run.snapshot = {**run.snapshot, "operator_hint": hint}
        question = s.get(OperatorQuestion, qid)
        question.answer, question.answered_by, question.answered_at = hint, actor, utcnow()
        return claim


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else None


def action_allowed(inc: Incident, question: OperatorQuestion) -> bool:
    boundary = (inc.handoff or {}).get("handoff_classification") or {}
    return (question.reason_code in REOPENABLE and boundary.get("class") != AUTHORITY_BOUNDARY
            and not boundary.get("unknown_write"))


def _chat_command(text: str) -> str:
    command = " ".join(text.casefold().split()).strip(CHAT_BOUNDARY)
    command = CHAT_POLITE_ENDING.sub("", command).rstrip(CHAT_BOUNDARY)
    return CHAT_CASE_FORMS.get(command, command)


def chat_trigger(text: str) -> bool:
    return _chat_command(text) in CHAT_REINVESTIGATE


def chat_stop(text: str) -> bool:
    return _chat_command(text) in CHAT_STOP


DEFERRED_STEERING = ("escalate", "reroute")
_deferred_steering_iid: ContextVar[int | None] = ContextVar("deferred_steering_iid", default=None)
_recovery_baseline: ContextVar[tuple[int, datetime] | None] = ContextVar("recovery_baseline", default=None)


class RecoveryWriteConflict(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@contextmanager
def defer_steering(iid: int):
    """Leave model and group directives queued for an ordinary analysis."""
    token = _deferred_steering_iid.set(iid)
    try:
        yield
    finally:
        _deferred_steering_iid.reset(token)


@contextmanager
def recovery_verification(iid: int, started: datetime):
    """Use the shared verifier with the re-investigation baseline and pending directives."""
    token = _recovery_baseline.set((iid, started))
    try:
        with defer_steering(iid):
            yield
    finally:
        _recovery_baseline.reset(token)


@event.listens_for(Session, "do_orm_execute")
def _scope_reinvestigation_checks(execution: ORMExecuteState) -> None:
    if not execution.is_select:
        return
    iid = _deferred_steering_iid.get()
    if execution.bind_mapper is OperatorMessage.__mapper__ and iid is not None:
        pending_this_round = ((OperatorMessage.incident_id != iid) | OperatorMessage.intent.is_(None)
                              | OperatorMessage.intent.not_in(DEFERRED_STEERING))
        execution.statement = execution.statement.options(with_loader_criteria(OperatorMessage, pending_this_round))
    elif execution.bind_mapper is Action.__mapper__ and (baseline := _recovery_baseline.get()) is not None:
        columns = execution.statement.column_descriptions
        if len(columns) != 1 or columns[0]["expr"] is not Action.id:
            return
        # This lookup runs under the shared verifier's incident lock, just before it commits recovery.
        iid, started = baseline
        token = _recovery_baseline.set(None)
        try:
            settled = check_write_history(execution.session, iid, started)
        finally:
            _recovery_baseline.reset(token)
        execution.statement = execution.statement.options(with_loader_criteria(Action, Action.id.not_in(settled)))


def settled_actions_before(s, iid: int, started: datetime) -> tuple[list[int], bool]:
    from .unified import unknown_write

    # Use table columns so this inspection does not recurse through the verifier's ORM scope.
    action = Action.__table__.c
    changed = (action.created_at >= started) | (action.updated_at >= started)
    history = s.execute(select(action.id, action.status, action.reason, action.params, action.after_state,
                               action.executed, changed.label("changed"))
        .where(action.incident_id == iid).order_by(action.id).with_for_update()).all()
    settled = []
    audits = None
    for row in history:
        if row.status in {"executing", "indeterminate"} or unknown_write([row.params, row.after_state]):
            raise RecoveryWriteConflict("reinvestigation_write_unsettled")
        if row.status in {"failed", "denied"}:
            # Legacy rollout_undo could transmit a change and still record failed with executed=False.
            marker = (row.after_state or {}).get("write_outcome")
            if marker not in ("not_sent", "verified") or "indeterminate" in (row.reason or "").casefold():
                if audits is None:
                    audits = _refusal_audits(s, iid)
                if not _denied_before_execution(row, *audits):
                    raise RecoveryWriteConflict("reinvestigation_write_unsettled")
        if not row.changed and row.status in {"succeeded", "rolled_back", "failed", "denied", "rejected", "cancelled"}:
            settled.append(row.id)
    return settled, any(row.changed for row in history)


PRE_REQUEST_DENIAL_STAGES = frozenset({"proposal", "pre_execution"})


def _refusal_audits(s, iid: int) -> tuple[set[int], set[int]]:
    """(ids that entered execution, ids denied at a pre-request stage), read by table columns outside the ORM scope."""
    audit = AuditLog.__table__.c
    entered, denied = set(), set()
    rows = s.execute(select(audit.event, audit.detail).where(
        audit.incident_id == iid, audit.event.in_(("action_executing", "action_denied"))))
    for event_name, detail in rows:
        detail = detail or {}
        value = detail.get("action_id")
        if not (isinstance(value, int) or (isinstance(value, str) and value.isdigit())):
            continue
        if event_name == "action_executing":
            entered.add(int(value))
        elif detail.get("stage") in PRE_REQUEST_DENIAL_STAGES:
            denied.add(int(value))
    return entered, denied


def _denied_before_execution(row, entered: set[int], denied: set[int]) -> bool:
    """Positive evidence that a refusal happened before any write request (2026-12-11 incident 2025).

    The typed executor audits `action_denied` with stage `proposal` or `pre_execution` before it can enter execution, and
    both executors commit the executing transition together with its `action_executing` audit. An unmarked refusal counts
    as settled only with that pre-request audit, no executing audit and `executed` false. Legacy rows without the
    pre-request audit, such as a lost rollout-undo controller response, stay unsettled."""
    return (row.status == "denied" and not row.executed and row.id in denied and row.id not in entered
            and "indeterminate" not in (row.reason or "").casefold())


def command_or_plan_changed(s, iid: int, started: datetime) -> bool:
    from .runlog import CleanupResult, cleanup_blocker_locked
    from .unified import unknown_write

    if cleanup_blocker_locked(s, iid) is CleanupResult.INSPECTION_REQUIRED:
        raise RecoveryWriteConflict("reinvestigation_write_unsettled")
    commands = s.execute(select(OperatorCommand.status, OperatorCommand.result, OperatorCommand.verification, OperatorCommand.rollback,
                                ((OperatorCommand.created_at >= started) | (OperatorCommand.updated_at >= started))
                                .label("changed"))
                         .where(OperatorCommand.incident_id == iid)).all()
    if any(row.status in {"executing", "rolling_back"} or unknown_write([row.result, row.verification, row.rollback])
           for row in commands):
        raise RecoveryWriteConflict("reinvestigation_write_unsettled")
    if s.scalar(select(RemediationPlan.id).where(RemediationPlan.incident_id == iid,
              RemediationPlan.status.in_(("executing", "verifying", "rollback_incomplete"))).limit(1)) is not None:
        raise RecoveryWriteConflict("reinvestigation_write_unsettled")
    # Plan execution and compensation update the parent when persisting their step intents and receipts.
    changed_plan = select(RemediationPlan.id).where(
        RemediationPlan.incident_id == iid, RemediationPlan.status != "diagnosed",
        (RemediationPlan.created_at >= started) | (RemediationPlan.updated_at >= started)
        | (RemediationPlan.approved_at >= started)).limit(1)
    return any(row.changed for row in commands) or s.scalar(changed_plan) is not None


def check_write_history(s, iid: int, started: datetime) -> list[int]:
    """Run under the incident lock before settling recovery or queuing a new plan."""
    settled, action_changed = settled_actions_before(s, iid, started)
    if command_or_plan_changed(s, iid, started) or action_changed:
        raise RecoveryWriteConflict("reinvestigation_write_changed")
    return settled


def observation_request(output: dict) -> bool:
    def observable(need):
        if isinstance(need, dict) and need.get("kind") == "observation":
            return True
        text = str(need.get("text_ko") or "") if isinstance(need, dict) else str(need or "")
        return (not OPERATOR_FACT.search(text) and OBSERVATION_RESOURCE.search(text)
                and OBSERVATION_READ.search(text) and (OBSERVATION_STATE.search(text) or OBSERVATION_DATA.search(text)))

    question = output.get("question_ko")
    needs = [question, *(output.get("missing_ko") or [])]
    return output.get("question_kind") == "observation" or any(observable(need) for need in needs)


@dataclass(frozen=True)
class Collection:
    bundle: Bundle
    collected_at: datetime
    ref: str

    @property
    def unobserved(self) -> list[str]:
        required = critical_sources(self.bundle)
        successes = {item.source for item in self.bundle.items if not item.error and (not item.supporting or item.source not in required)}
        failed = {item.source for item in self.bundle.items if item.error}
        return sorted((failed | required) - successes)

    @property
    def failed(self) -> bool:
        return critical_sources(self.bundle).issubset(self.unobserved)

    def fresh(self, now: datetime) -> bool:
        return 0 <= (now - self.collected_at).total_seconds() <= FRESH_SECONDS

    def _log_source(self, unavailable):
        # The collector falls back to kubelet logs when Loki fails or has no matching lines.
        loki = next((item for item in self.bundle.items if item.source == "loki" and not item.error), None)
        if loki is not None and (loki.payload or {}).get("lines") != []:
            return "loki"
        return "pod_log" if "pod_log" not in unavailable and self.bundle.pod_logs else None

    def observed_bundle(self) -> Bundle:
        unavailable = set(self.unobserved)
        bundle = self.bundle
        log_source = self._log_source(unavailable)
        service = None if "service" in unavailable else bundle.service
        if service is not None:
            unobserved_fields = set()
            if "pod_status" in unavailable:
                unobserved_fields.update(("matching_pods", "pods_labeled_app_eq_service"))
            if "endpoints" in unavailable:
                unobserved_fields.update(("ready_endpoints", "backend_state"))
            service = {key: value for key, value in service.items() if key not in unobserved_fields}
        return replace(bundle, service=service,
                       deployment=None if "deployment" in unavailable else bundle.deployment,
                       pods=[] if "pod_status" in unavailable else bundle.pods,
                       events=[] if "k8s_event" in unavailable else bundle.events,
                       metrics={} if "prometheus" in unavailable else bundle.metrics,
                       callers=[] if "prometheus" in unavailable else bundle.callers,
                       logs=bundle.pod_logs if log_source == "pod_log" else bundle.logs if log_source else [],
                       code_refs={} if "code_refs" in unavailable else bundle.code_refs,
                       configs=[] if "configmap" in unavailable else bundle.configs,
                       nodes=[] if "node" in unavailable else bundle.nodes,
                       dependencies=[] if "dependency" in unavailable else bundle.dependencies,
                       source_view=None if "source" in unavailable else bundle.source_view,
                       findings=[finding for finding in bundle.findings if not unavailable or (
                           finding.get("kind") in FINDING_SOURCES
                           and unavailable.isdisjoint(FINDING_SOURCES[finding["kind"]]))])

    def context(self, *, past: bool = False) -> dict:
        summary = compact_summary(self.observed_bundle())
        unavailable = set(self.unobserved)
        log_source = self._log_source(unavailable)
        required = {
            "E1_deployment": {"deployment"}, "E2_pods": {"pod_status"}, "E3_service": {"service"},
            "E4_callers": {"prometheus"}, "E5_recent_events": {"k8s_event"}, "E6_metrics": {"prometheus"},
            "E8_node": {"node"}, "E9_config": {"configmap"},
            "E8_code_refs": {"code_refs"},
        }
        items = []
        if not self.failed:
            for label, content in summary.items():
                if not re.match(r"^E\d+_", label) or content in (None, [], {}, "") or required.get(label, set()) & unavailable:
                    continue
                source = log_source if label == "E7_error_logs" else label.split("_", 1)[1]
                items.append({"ref": label, "source": source, "content": evidence_text(content)})
        return {"bundle_ref": self.ref, "collected_at": self.collected_at.isoformat(),
                "provenance": "past" if past else "current", "items": items[:25], "unobserved": self.unobserved}

    def facts(self) -> tuple[list[str], list[str], list[str]]:
        if self.failed:
            return [], [], ["핵심 Kubernetes 조회에 모두 실패했습니다."]
        bundle = self.observed_bundle()
        missing = [f"미관측 출처: {name}" for name in self.unobserved[:6]]
        known = []
        if "deployment" not in self.unobserved and bundle.deployment:
            desired = bundle.deployment.get("replicas")
            ready = bundle.deployment.get("ready_replicas")
            if type(desired) is int and type(ready) is int:
                known.append(f"Deployment 준비 복제본 {ready}/{desired}개")
        if "pod_status" not in self.unobserved:
            known.append(f"Pod {len(bundle.pods)}개 관측")
        if "service" not in self.unobserved and "endpoints" not in self.unobserved and bundle.service:
            matches = bundle.service.get("matching_pods")
            if isinstance(matches, list):
                known.append(f"Service 선택자에 일치한 Pod {len(matches)}개")
        return [f"{self.collected_at.isoformat()} · {len(self.context()['items'])}개 근거"], known, missing

    def router_features(self, recent_minutes: int = 15) -> dict:
        from .router import extract_features

        features = extract_features(self.observed_bundle(), recent_minutes)
        if "pod_status" in self.unobserved:
            for key in ("ready_pods", "service_selector_matches_zero_pods", "endpoints_empty_because_workload_down"):
                features[key] = None
        return features


def stored_collections(s, inc: Incident) -> list[Collection]:
    """Read whole checkpoints only. Older checkpoint formats time a bundle by its first read."""
    collections = []
    for run in s.scalars(select(WorkflowRun).where(WorkflowRun.incident_id == inc.id).order_by(WorkflowRun.id)):
        snapshot = run.snapshot or {}
        observations = [{"collection": snapshot.get("collection"), "bundle_ref": f"run:{run.id}:collection"},
                        *(snapshot.get("observations") or [])]
        for index, entry in enumerate(observations):
            frozen = entry.get("collection") or {}
            if frozen.get("namespace") != inc.namespace or frozen.get("workload") != inc.workload:
                continue
            items = []
            for item in frozen.get("items") or []:
                stamp = timestamp(item.get("collected_at"))
                if stamp:
                    items.append(EvidenceItem(**{**item, "collected_at": stamp}))
            stamp = timestamp(entry.get("collected_at")) or min((item.collected_at for item in items), default=None)
            if stamp is not None:
                bundle = Bundle(**{**frozen, "items": items})
                ref = entry.get("bundle_ref") or f"run:{run.id}:observation:{index - 1}"
                collections.append(Collection(bundle, stamp, ref))
    return sorted(collections, key=lambda item: item.collected_at, reverse=True)


def question_collection(s, inc: Incident) -> tuple[Collection | None, datetime]:
    """Select current evidence and check its age under the question writer's incident lock."""
    latest = next(iter(stored_collections(s, inc)), None)
    now = utcnow()
    return (latest if latest is not None and latest.fresh(now) else None), now


def _json_chars(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


def evidence_text(content) -> str:
    revision = content.get("revision_context") if isinstance(content, dict) else None
    if not isinstance(revision, dict):
        return json.dumps(_bound_evidence(content, EVIDENCE_ITEM_CHARS, _label_allowance()), ensure_ascii=False)
    # The revision before the last rollout is what a rollback plan is written from (closing-88, F1-01 on 26.50: all six
    # of its fields were cut, so the planner asked for the previous image instead of proposing the rollback). It is
    # small and has its own room, next to the item's budget.
    rest = {key: value for key, value in content.items() if key != "revision_context"}
    bounded = _bound_evidence(rest, EVIDENCE_ITEM_CHARS, _label_allowance())
    return json.dumps({"revision_context": _bound_evidence(revision, REVISION_CONTEXT_CHARS), **bounded},
                      ensure_ascii=False)


def _label_allowance():
    return {"left": LABEL_ITEM_CHARS, "exempt": set()}


def _exempt_chars(value, exempt) -> int:
    """Characters of the label maps that were paid from the item's label allowance."""
    if isinstance(value, dict):
        return sum(_json_chars(v) if id(v) in exempt else _exempt_chars(v, exempt) for v in value.values())
    if isinstance(value, list):
        return sum(_exempt_chars(v, exempt) for v in value)
    return 0


def _charged(value, labels) -> int:
    """What a bounded value costs its parent: label maps paid from the allowance are not charged twice."""
    return _json_chars(value) - _exempt_chars(value, labels["exempt"])


def _omitted_marker(keys):
    """A count key that does not collide with an input key."""
    marker = OMITTED_KEYS
    while marker in keys:
        marker += "_"
    return marker


def _bound_label_map(value, limit):
    """Whole key=value pairs only, never a cut value; pairs that do not fit are counted."""
    marker = _omitted_marker(value)
    # Room for `, "<marker>": <count>` with the count's real width.
    room = _json_chars(marker) + 4 + len(str(len(value)))
    whole = _json_chars(value) <= limit
    out, used, omitted = {}, 2, 0
    for key in sorted(value, key=str):
        pair = _json_chars(str(key)) + 2 + _json_chars(value[key]) + (2 if out else 0)
        if used + pair + (0 if whole else room) <= limit:
            out[str(key)] = value[key]
            used += pair
        else:
            omitted += 1
    if omitted:
        out[marker] = omitted
    return out


def _bound_evidence(value, limit, labels=None):
    """Fit valid JSON into an item, keeping identifying fields ahead of long optional values.

    Label maps (`LABEL_MAP_KEYS`) are bounded on their own (`LABEL_MAP_CHARS`) and do not use the parent's budget, so a
    Pod in a long list still shows the labels a selector is matched against. Any key that cannot fit is counted."""
    if labels is None:
        labels = _label_allowance()
    if isinstance(value, dict):
        keys = sorted(value, key=lambda key: (EVIDENCE_KEY_ORDER.get(key, len(EVIDENCE_KEY_ORDER)), str(key)))
        identifying = sum(key in EVIDENCE_KEY_ORDER for key in keys)
        fits = _json_chars(value) <= limit
        field_limit = limit if fits else max(32, limit // max(3, identifying))
        marker = _omitted_marker(value)
        bounded = {}
        omitted = 0
        # Leave room to say that keys were cut, so a reader never takes a cut key for an absent one.
        remaining = limit - 2 - (0 if fits else _json_chars(marker) + 8)
        for key in keys:
            overhead = _json_chars(str(key)) + 2 + (2 if bounded else 0)
            label_map = key in LABEL_MAP_KEYS and isinstance(value[key], dict)
            if label_map and labels["left"] > 0:
                # Paid from the item's label allowance, outside this dict's budget.
                item = _bound_label_map(value[key], min(LABEL_MAP_CHARS, labels["left"]))
                labels["left"] -= _json_chars(item)
                labels["exempt"].add(id(item))
                bounded[str(key)] = item
                continue
            space = remaining - overhead
            if label_map:  # allowance spent: whole pairs within this dict's budget, the rest counted
                budget = min(field_limit, space)
                if budget < _json_chars(OMITTED_KEYS) + 8:
                    omitted += 1
                    continue
                item = _bound_label_map(value[key], budget)
                bounded[str(key)] = item
                remaining -= overhead + _json_chars(item)
                continue
            size, budget = _json_chars(value[key]), min(field_limit, remaining - overhead)
            if size <= space and size <= max(budget, 4):
                item = _bound_evidence(value[key], size, labels)  # a short value that fits is kept whole
            elif budget >= 4:
                item = _bound_evidence(value[key], budget, labels)
            else:
                omitted += 1
                continue
            bounded[str(key)] = item
            remaining -= overhead + _charged(item, labels)
        if omitted:
            bounded[marker] = omitted
        return bounded
    if isinstance(value, (tuple, list)):
        bounded = []
        remaining = limit - 2
        item_limit = limit if _json_chars(value) <= limit else max(32, limit // 2)
        for item in value:
            separator = 2 if bounded else 0
            budget = min(item_limit, remaining - separator)
            if budget < 4:
                break
            bounded.append(_bound_evidence(item, budget, labels))
            remaining -= separator + _charged(bounded[-1], labels)
        return bounded
    if not isinstance(value, (str, int, float, bool, type(None))):
        value = str(value)
    if _json_chars(value) <= limit:
        return value
    value = str(value)[:limit - 3]
    while (excess := _json_chars(value + "…") - limit) > 0:
        value = value[:-excess]
    return value + "…"


def notify_update(iid: int, status: str | None = None) -> None:
    from .sse import broker

    try:
        broker.publish(iid, "updated", status)
    except Exception as exc:  # The committed claim remains dispatchable without the notification.
        logging.getLogger(__name__).warning("incident %s update notification failed (%s)", iid, type(exc).__name__)


def retry_reason(snapshot: dict) -> str | None:
    records = snapshot.get("role_attempts") or []
    required = {record["role"]: record for record in records if record.get("required", True)}
    failed = [record for record in required.values() if record.get("final_kind")]
    if not failed and not snapshot.get("analysis_errors"):
        return None
    if (failed and all(record["final_kind"] in QUOTA for record in failed)
            and not snapshot.get("analysis_errors")
            and all(error["kind"] in QUOTA for record in records for error in record["attempt_errors"])):
        return "analysis_quota"
    return "analysis_incomplete"


def only_cause_unproven(snapshot: dict) -> bool:
    """Every required role answered; the analysis only failed to prove its cause (a rejected quote or a second round)."""
    records = [record for record in snapshot.get("role_attempts") or [] if record.get("required", True)]
    latest = {record["role"]: record for record in records}
    return (bool(latest) and not any(record.get("final_kind") for record in latest.values())
            and set(snapshot.get("analysis_errors") or []) == {"evidence_failure"})


def next_retry(provider, now: datetime, snapshot: dict) -> datetime:
    resets = [stamp for record in snapshot.get("role_attempts", [])
              for error in record["attempt_errors"]
              if (stamp := timestamp(error.get("reset_at"))) is not None and stamp > now]
    if resets:
        return min(resets)
    remaining = getattr(provider, "next_available_in", lambda: 0)()
    return now + timedelta(seconds=remaining if isinstance(remaining, (int, float))
                           and math.isfinite(remaining) and remaining > 0 else 1800)


def reinvestigation_runs(s, iid: int) -> list[WorkflowRun]:
    return list(s.scalars(select(WorkflowRun).where(
        WorkflowRun.incident_id == iid, WorkflowRun.snapshot["reinvestigation"].as_boolean().is_(True)
    ).order_by(WorkflowRun.id)))


def cancel_retry(question: OperatorQuestion) -> None:
    if getattr(question, "retry_state", None) in {"scheduled", "claimed"}:
        question.retry_state = "cancelled"


def withdraw_for_stop(question: OperatorQuestion) -> None:
    question.status, question.reason_code = "withdrawn", "stop"
    cancel_retry(question)


def interrupt_round_locked(s, inc, run, *, stopping=False):
    from .lifecycle import transition
    from .db import audit
    from .remediation_plans import question_text

    q = s.get(OperatorQuestion, (run.snapshot or {}).get("question_id"), with_for_update=True)
    run.status, run.phase = "interrupted", "reinvestigation_interrupted"
    run.reason = "재조사가 중단되었습니다."
    if inc.status == "analyzing" and q is not None and q.incident_id == inc.id and q.status == "reinvestigating":
        if stopping:
            withdraw_for_stop(q)
        else:
            q.status = "open"
            if getattr(q, "retry_state", None) == "claimed":
                q.retry_state = "done"
            transition(inc, "awaiting_operator")
            inc.status_reason = question_text(q.reason_code)
        audit(s, "liveprobe", "reinvestigation_interrupted", inc.id, run_id=run.id, question_id=q.id)


def interrupt_unstarted_for_stop(s, inc: Incident) -> None:
    # Start and stop take the same incident lock. Only a claim that never collected can be settled here.
    for run in s.scalars(select(WorkflowRun).where(
            WorkflowRun.incident_id == inc.id, WorkflowRun.phase == "reinvestigation_claimed",
            WorkflowRun.status == "running", WorkflowRun.snapshot["reinvestigation"].as_boolean().is_(True))
            .with_for_update()):
        interrupt_round_locked(s, inc, run, stopping=True)


def request_stop_locked(s, iid: int) -> bool:
    """Record stop, interrupt unstarted claims and withdraw questions under the incident lock."""
    from .evaluation_application import request_evaluation_stop

    inc = s.get(Incident, iid)
    request_evaluation_stop(s, inc)
    control = s.get(RunControl, iid)
    if control is None:
        control = RunControl(incident_id=iid)
        s.add(control)
    changed = control.state != "stopping"
    control.state, control.updated_at = "stopping", utcnow()
    interrupt_unstarted_for_stop(s, inc)
    for question in s.scalars(select(OperatorQuestion).where(
            OperatorQuestion.incident_id == iid, OperatorQuestion.status == "open").with_for_update()):
        withdraw_for_stop(question)
    return changed


def running_control(s, iid: int) -> bool:
    control = s.get(RunControl, iid)
    return control is None or control.state == "running"


def analysis_failure_facts(snapshot: dict) -> list[str]:
    from .analysis_acceptance import MULTIPLE_CANDIDATES

    labels = {"quota": "모델 사용 한도", "quota_wait": "모델 사용 한도 대기 시간",
              "budget": "분석 예산", "auth": "모델 인증", "account_auth_failed": "모델 인증",
              "invalid_output": "모델 출력 검증", "evidence_failure": "근거 검증",
              "group_stop": "역할 실행 한도", "config": "모델 구성",
              MULTIPLE_CANDIDATES: "복수의 원인 후보가 근거로 뒷받침됩니다."}
    facts = []
    for record in snapshot.get("role_attempts") or []:
        kinds = {error["kind"] for error in record["attempt_errors"]}
        if record.get("final_kind"):
            kinds.add(record["final_kind"])
        names = sorted({labels.get(kind, "모델 호출") for kind in kinds})
        if names:
            facts.append(f"{record['role']}: {', '.join(names)}")
    facts.extend(labels.get(kind, "분석 실행 중단") for kind in snapshot.get("analysis_errors") or [])
    return facts
