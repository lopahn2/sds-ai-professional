"""Guarded incident state changes and durable workflow attempts."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from .models import INCIDENT_CLOSED_STATES, Incident, WorkflowRun

TRANSITIONS = {
    "open": {"analyzing", "failed", "handed_off", "awaiting_operator"},
    "analyzing": {"recovery_review", "action_pending", "acting", "resolved", "handed_off", "failed", "awaiting_operator"},
    # An operator may close an approval nobody will act on (e.g. an action that already finished elsewhere).
    "action_pending": {"acting", "handed_off", "failed", "closed", "resolved", "recovery_review", "awaiting_operator"},
    "recovery_review": {"resolved"},
    "acting": {"recovery_review", "resolved", "handed_off", "failed", "awaiting_operator", "analyzing"},
    # 2026-11-28: the AI waits for one plan approval or one answer, then continues itself (no handed-off end state).
    "awaiting_operator": {"analyzing", "acting", "resolved", "recovery_review", "closed", "failed", "awaiting_operator", "handed_off"},
    "resolved": set(),
    # The AI stopped and a person owns the final decision.
    "handed_off": {"closed"},
    "failed": set(),
    "closed": set(),
}


def transition(inc: Incident, status: str) -> None:
    if status not in TRANSITIONS.get(inc.status, set()):
        from .hpa_metrics import RECOVERY_SCOPE
        from .incidents import HPA_METRICS_BLOCKED

        proof = (inc.handoff or {}).get("observed_recovery") or {}
        if (inc.status != "handed_off" or status != "recovery_review"
                or inc.signal_reasons != [HPA_METRICS_BLOCKED]
                or proof.get("scope") != RECOVERY_SCOPE or len(proof.get("observations", ())) != 2):
            raise ValueError(f"invalid incident transition {inc.status} -> {status}")
        inc.closed_at = None
    inc.status = status
    if status in INCIDENT_CLOSED_STATES and status != "recovery_review":
        inc.closed_at = datetime.now(timezone.utc)


def deadline_passed(incident: Incident) -> bool:
    deadline = incident.evaluation_deadline
    if deadline is None:
        return bool(incident.evaluation_run_id)
    return datetime.now(timezone.utc) >= deadline.replace(tzinfo=deadline.tzinfo or timezone.utc)


def write_block(session, incident: Incident) -> str | None:
    """Check the durable control and evaluation deadline immediately before a write."""
    from .models import RunControl

    control = session.get(RunControl, incident.id, populate_existing=True)
    if deadline_passed(incident):
        return "skipped_after_deadline"
    if control is not None and control.state != "running":
        return f"run_{control.state}"
    return None


def update_run(s: Session, incident_id: int, status: str, phase: str, reason: str | None = None) -> None:
    # One active attempt per incident in the single-worker deployment.
    from sqlalchemy import select
    run = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == incident_id,
                                              WorkflowRun.status == "running").order_by(WorkflowRun.id.desc()))
    if run is None and status == "running":
        s.add(WorkflowRun(incident_id=incident_id, status=status, phase=phase, snapshot={}, reason=reason))
    elif run is not None:
        run.status, run.phase, run.reason = status, phase, reason
