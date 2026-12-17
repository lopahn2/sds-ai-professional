"""Retire incidents from the UI while preserving their records and detail pages.

    python -m app.visibility hide --through-id 1802 --batch d1-20261128 --reason "..." [--apply | --dry-run]
    python -m app.visibility adopt-legacy --batch d1-20261128 --legacy-targets FILE [--legacy-application-store ID] [--apply | --dry-run]
    python -m app.visibility unhide --batch d1-20261128 [--apply | --dry-run]

Commands default to reporting. Dry-run adoption with the independent operations record before applying.
Retry an interrupted visibility change with the same batch and arguments.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from fastapi import HTTPException
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from . import db
from .application import visibility as app_visibility
from .change_models import ChangeRequest, RunnerJob
from .models import (INCIDENT_OPEN_STATES, Action, AuditLog, CodeActionLink, Incident, OperatorCommand,
                     OperatorQuestion, RemediationPlan, Setting, WorkflowRun)
from .redact import redact

BATCH = re.compile(r"[a-z0-9][a-z0-9-]{2,63}")
JOURNAL_PREFIX = "incident_visibility:"
PENDING_STATES = ("prepared", "application_committed", "core_committed")
TERMINAL_CHANGES = ("completed", "prd_verified", "cancelled", "error", "patch_failed", "tests_failed",
                    "build_failed", "dev_failed", "stg_failed", "prd_failed")
_process_visibility_lock = Lock()


def visible():
    """Filter retired incidents from UI lists and counts."""
    return Incident.hidden_at.is_(None)


def pending_hide_for_incident(session, incident_id: int) -> bool:
    """Check frozen targets under the incident row lock or the visibility write lock."""
    journals = select(Setting.key).where(Setting.key.startswith(f"{JOURNAL_PREFIX}h:", autoescape=True))
    if session.get_bind().dialect.name == "sqlite":
        return any(isinstance(value, dict) and value.get("state") in PENDING_STATES
                   and incident_id in (value.get("core_ids") or [])
                   for value in session.scalars(journals.with_only_columns(Setting.value)))
    return session.scalar(journals.where(
        Setting.value["state"].astext.in_(PENDING_STATES),
        Setting.value["core_ids"].contains([incident_id])).limit(1)) is not None


def visibility_blocker(session, incident: Incident) -> str | None:
    if incident.hidden_at is not None:
        return "incident_hidden"
    if pending_hide_for_incident(session, incident.id):
        return "incident_hide_incomplete"
    return None


def require_visible_for_reassess(session, incident: Incident) -> None:
    """Refuse reassessment while the incident is hidden or its hide is unresolved."""
    if reason := visibility_blocker(session, incident):
        raise HTTPException(409, reason)


@contextmanager
def visibility_write_lock(sessions=None):
    """Serialize visibility applies and automatic intake across their separate transactions."""
    # Queue local callers before they take a connection. The holder also needs
    # pool capacity for the independent transactions inside the advisory lock.
    with _process_visibility_lock, (sessions or db.session)() as s:
        if s.get_bind().dialect.name == "postgresql":
            s.execute(text("SELECT pg_advisory_xact_lock(hashtext('liveprobe:incident-visibility'))"))
        from .application_io import budget
        with budget():
            yield


def _count(s, model, *filters):
    return s.scalar(select(func.count()).select_from(model).where(*filters)) or 0


def core_blockers(s, through_id: int, *, ids: list[int] | None = None) -> dict:
    """Find open or unsettled work, including a link whose Application child is not created yet."""
    from .changes import STAGES
    from .remediation_plans import OPEN_PLAN_STATES

    targets = select(Incident.id).where(Incident.id <= through_id) if ids is None else ids
    changes = select(ChangeRequest.id).where(ChangeRequest.incident_id.in_(targets))
    return {
        "open_incidents": _count(s, Incident, Incident.id.in_(targets), Incident.status.in_(INCIDENT_OPEN_STATES)),
        "active_links": _count(s, CodeActionLink, CodeActionLink.incident_id.in_(targets),
                               CodeActionLink.state != "intake_rejected", or_(
            CodeActionLink.state != "linked", CodeActionLink.observation != "observed",
            CodeActionLink.projected_status.in_((*INCIDENT_OPEN_STATES, "recovery_review")))),
        "running_workflows": _count(s, WorkflowRun, WorkflowRun.incident_id.in_(targets),
                                    WorkflowRun.status.in_(("running", "resume_pending"))),
        "live_actions": _count(s, Action, Action.incident_id.in_(targets), or_(
            Action.status.in_(("proposed", "pending_approval", "approved", "executing", "indeterminate")),
            (Action.status == "failed") & Action.reason.contains("indeterminate"))),
        "live_commands": _count(s, OperatorCommand, OperatorCommand.incident_id.in_(targets), or_(
            OperatorCommand.status.in_(("planning", "awaiting_confirmation", "awaiting_secret", "executing", "rolling_back")),
            OperatorCommand.result["inflight"].astext.is_not(None),
            OperatorCommand.rollback["inflight"].astext.is_not(None),
            OperatorCommand.error == "process_restarted_outcome_requires_inspection")),
        "live_plans": _count(s, RemediationPlan, RemediationPlan.incident_id.in_(targets),
                             RemediationPlan.status.in_(OPEN_PLAN_STATES)),
        "live_questions": _count(s, OperatorQuestion, OperatorQuestion.incident_id.in_(targets),
                                 OperatorQuestion.status.in_(("open", "reinvestigating"))),
        "live_changes": _count(s, ChangeRequest, ChangeRequest.incident_id.in_(targets), or_(
            ChangeRequest.status.not_in(TERMINAL_CHANGES), ChangeRequest.error.contains("결과 불명"),
            *(ChangeRequest.stages[stage]["rollback"]["ok"].astext == "false" for stage in STAGES))),
        "live_runner_jobs": _count(s, RunnerJob, RunnerJob.change_id.in_(changes),
                                   RunnerJob.status.in_(("queued", "claimed"))),
    }


def _app_store():
    from .application.settings import ApplicationSettings
    from .application.storage import Store

    settings = ApplicationSettings.from_env()
    if not any((settings.database_url is not None, settings.database_url_file is not None,
                settings.isolated_database, settings.unified_mode, settings.worker_enabled,
                settings.external_model_worker)):
        return None
    store = Store(settings, core_process=True)
    if not store.ready():
        raise RuntimeError("application_unavailable")
    return store


def _linked_ids(s, ids: list[int], *, lock: bool = False) -> list[str]:
    query = select(CodeActionLink.application_id).where(
        CodeActionLink.incident_id.in_(ids), CodeActionLink.state != "intake_rejected").order_by(CodeActionLink.incident_id)
    if lock:
        query = query.with_for_update()
    return list(s.scalars(query))


def _journal_key(operation: str, batch: str) -> str:
    digest = hashlib.sha256(batch.encode()).hexdigest()
    return f"{JOURNAL_PREFIX}{operation[0]}:{digest[:40]}"


def _refuse(report: dict, code: str) -> dict:
    return {**report, "refused": True, "error": code}


def _same_app_store(progress: dict, identity: str | None) -> bool:
    return progress["app_configured"] == (identity is not None) and progress.get("app_store") == identity


def _core_hidden_in_batch(s, batch: str) -> list[int]:
    return list(s.scalars(select(Incident.id).where(Incident.hidden_batch == batch).order_by(Incident.id)))


def _legacy_hide_audit(s, batch: str) -> dict | None:
    """Read the pre-journal CLI receipt. A batch with multiple receipts has no single verified scope."""
    receipts = list(s.scalars(select(AuditLog.detail).where(
        AuditLog.event == "incidents_hidden", AuditLog.actor == "operator", AuditLog.incident_id.is_(None),
        AuditLog.detail["batch"].astext == batch).limit(2)))
    if len(receipts) != 1 or not isinstance(receipts[0], dict):
        return None
    detail = receipts[0]
    if (any(type(detail.get(key)) is not int or detail[key] < 0 for key in ("count", "application"))
            or type(detail.get("through_id")) is not int or not isinstance(detail.get("reason"), str)):
        return None
    return detail


def _legacy_core_matches(detail: dict, ids: list[int]) -> bool:
    return detail["count"] == len(ids) and (not ids or ids[-1] <= detail["through_id"])


def _legacy_application_error(detail: dict, ids: list[str], rows: dict) -> str | None:
    # The audit writer redacted the reason, while the original Application markers used the raw truncated reason.
    if detail["application"] != len(ids) or any(redact(row.reason) != detail["reason"] for row in rows.values()):
        return "application_visibility_batch_changed"
    return None


def _core_targets_match(s, batch: str, ids: list[int], *, hidden: bool, lock: bool) -> bool:
    targets = select(Incident.id, Incident.hidden_batch, Incident.hidden_at).where(
        Incident.id.in_(ids)).order_by(Incident.id)
    rows = s.execute(targets.with_for_update() if lock else targets).all()
    return ([row.id for row in rows] == ids
            and all(row.hidden_batch == (batch if hidden else None) and (row.hidden_at is not None) == hidden
                    for row in rows)
            and _core_hidden_in_batch(s, batch) == (ids if hidden else []))


def _adopt_legacy(batch: str, store, identity: str | None, targets: object, *, apply: bool) -> dict:
    report = {"batch": batch, "applied": False, "refused": False,
              "application_status": "available" if store else "disabled"}
    identity = identity or None
    if not isinstance(targets, dict) or targets.get("batch") != batch:
        return _refuse(report, "legacy_target_record_invalid")
    core_ids, expected_app_ids = targets.get("core_ids"), targets.get("app_ids")
    if (not isinstance(core_ids, list) or any(type(i) is not int or i <= 0 for i in core_ids)
            or not isinstance(expected_app_ids, list) or any(not isinstance(i, str) or not i for i in expected_app_ids)
            or len(set(core_ids)) != len(core_ids) or len(set(expected_app_ids)) != len(expected_app_ids)):
        return _refuse(report, "legacy_target_record_invalid")
    core_ids = sorted(core_ids)
    if store is None and (identity or expected_app_ids):
        return _refuse({**report, "application_status": "unavailable"}, "application_unavailable")
    if store is not None and not identity:
        return _refuse(report, "legacy_application_store_required")

    key = _journal_key("hide", batch)
    phase = "core_write_failed"
    try:
        with visibility_write_lock() if apply else nullcontext(), db.session() as s:
            if s.get(Setting, key) is not None or s.get(Setting, _journal_key("unhide", batch)) is not None:
                return _refuse(report, "legacy_batch_already_journaled")
            detail = _legacy_hide_audit(s, batch)
            if detail is None:
                return _refuse(report, "hide_batch_not_complete")
            if not _legacy_core_matches(detail, core_ids):
                return _refuse(report, "visibility_targets_changed")
            if store is None and detail["application"]:
                return _refuse({**report, "application_status": "unavailable"}, "application_unavailable")
            phase = "application_unavailable"
            application = (store.transaction() if apply else store.read()) if store is not None else nullcontext()
            with application as app:
                if app_visibility.store_identity(store, app) != identity:
                    return _refuse(report, "application_visibility_store_changed")
                phase = "core_write_failed"
                if not _core_targets_match(s, batch, core_ids, hidden=True, lock=apply):
                    return _refuse(report, "visibility_targets_changed")
                links = _linked_ids(s, core_ids, lock=apply)
                phase = "application_unavailable"
                if app is None and links:
                    return _refuse({**report, "application_status": "unavailable"}, "application_unavailable")
                app_ids = []
                if app is not None:
                    app_ids = app_visibility.hidden_in_batch(app, batch)
                    if (set(app_ids) != set(expected_app_ids)
                            or not app_visibility.targets_exist(app, [*app_ids, *links])
                            or _legacy_application_error(detail, app_ids, app_visibility.hidden_rows(app, app_ids))):
                        return _refuse(report, "application_visibility_batch_changed")
                report.update(core=len(core_ids), application=len(app_ids))
                if apply:
                    adopted_at = datetime.now(timezone.utc).isoformat()
                    hide_report = {**report, "applied": True, "core_hidden": len(core_ids),
                                   "application_hidden": len(app_ids), "adopted_at": adopted_at}
                    inputs = {"operation": "hide", "batch": batch, "through_id": detail["through_id"],
                              "reason": detail["reason"]}
                    s.add(Setting(key=key, value={"inputs": inputs, "state": "complete", "core_ids": core_ids,
                                                  "app_ids": app_ids, "linked_ids": links, "app_configured": store is not None,
                                                  "app_store": identity, "core_count": len(core_ids),
                                                  "adopted_at": adopted_at, "report": hide_report}))
            phase = "core_write_failed"
    except Exception:
        if phase == "application_unavailable":
            report["application_status"] = "unavailable"
        return _refuse(report, phase)
    return {**report, "applied": True, "adopted_at": adopted_at} if apply else report


def _preview(operation: str, batch: str, through_id: int | None, store,
             identity: str | None) -> tuple[dict, list[int], list[str], list[str]]:
    report = {"batch": batch, "application_status": "available" if store else "disabled",
              "applied": False, "refused": False}
    hiding = operation == "hide"
    legacy = None
    with db.session() as s:
        if hiding:
            cutoff = s.scalar(select(func.max(Incident.created_at)).where(Incident.id <= through_id))
            ids = list(s.scalars(select(Incident.id).where(Incident.id <= through_id, visible()).order_by(Incident.id)))
            report.update(through_id=through_id, cutoff=cutoff.isoformat() if cutoff else None, core_to_hide=len(ids),
                          core_blockers=core_blockers(s, through_id, ids=ids), core_waiting_review=_count(
                              s, Incident, Incident.id.in_(ids), Incident.status == "recovery_review"))
        else:
            row = s.get(Setting, _journal_key("hide", batch))
            prior_hide = row.value if row else None
            if prior_hide is not None and prior_hide["state"] != "complete":
                return _refuse(report, "hide_batch_not_complete"), [], [], []
            ids = _core_hidden_in_batch(s, batch)
            if prior_hide is None:
                legacy = _legacy_hide_audit(s, batch)
                if legacy is None:
                    return _refuse(report, "hide_batch_not_complete"), [], [], []
                if (not _legacy_core_matches(legacy, ids)
                        or _count(s, Incident, Incident.hidden_batch == batch, Incident.hidden_at.is_(None))):
                    return _refuse(report, "visibility_targets_changed"), [], [], []
            elif ids != prior_hide["core_ids"]:
                return _refuse(report, "visibility_targets_changed"), [], [], []
            report["core"] = len(ids)
        linked_ids = _linked_ids(s, ids)
    app_ids = []
    already_hidden = 0
    app_blockers = {"open_incidents": 0, "active_jobs": 0}
    if store is None and (linked_ids or (legacy is not None and legacy["application"])):
        report["application_status"] = "unavailable"
        return _refuse(report, "application_unavailable"), ids, app_ids, linked_ids
    if legacy is not None:
        report["application_message"] = "Adopt the batch with adopt-legacy before restoring incidents."
        return _refuse(report, "legacy_adoption_required"), ids, app_ids, linked_ids
    if store is not None:
        try:
            with store.read() as s:
                if app_visibility.store_identity(store, s) != identity:
                    return _refuse(report, "application_visibility_store_changed"), ids, app_ids, linked_ids
                if hiding:
                    app_ids, already_hidden = app_visibility.hide_targets(s, cutoff.timestamp() if cutoff else 0.0,
                                                                        linked_ids)
                    app_blockers = app_visibility.blockers(s, app_ids)
                else:
                    app_ids = app_visibility.hidden_in_batch(s, batch)
        except Exception:
            report["application_status"] = "unavailable"
            return _refuse(report, "application_unavailable"), ids, app_ids, linked_ids
    if hiding:
        report.update(application_to_hide=len(app_ids), application_already_hidden=already_hidden,
                      application_blockers=app_blockers)
        if any(report["core_blockers"].values()) or any(app_blockers.values()):
            report = _refuse(report, "incident_work_active")
    else:
        if prior_hide is not None and app_ids != prior_hide["app_ids"]:
            return _refuse(report, "application_visibility_batch_changed"), ids, app_ids, linked_ids
        report["application"] = len(app_ids)
    return report, ids, app_ids, linked_ids


def _write_core(s, operation: str, batch: str, ids: list[int]):
    now = datetime.now(timezone.utc)
    stmt = update(Incident).where(Incident.id.in_(ids))
    if operation == "hide":
        stmt = stmt.where(visible()).values(hidden_at=now, hidden_batch=batch, updated_at=Incident.updated_at)
    else:
        stmt = stmt.where(Incident.hidden_batch == batch).values(
            hidden_at=None, hidden_batch=None, updated_at=Incident.updated_at)
    return s.execute(stmt.execution_options(synchronize_session=False)).rowcount


def _operate(operation: str, batch: str, through_id: int | None, reason: str, store, *, apply: bool) -> dict:
    key = _journal_key(operation, batch)
    hiding = operation == "hide"
    with visibility_write_lock() if apply else nullcontext():
        with db.session() as s:
            row = s.get(Setting, key)
            progress = row.value if row else None
            pending = s.scalar(select(Setting.key).where(
                Setting.key.startswith(JOURNAL_PREFIX, autoescape=True),
                Setting.value["state"].astext.in_(PENDING_STATES), Setting.key != key).limit(1))
            other = s.get(Setting, _journal_key("unhide" if hiding else "hide", batch))
            previous = other.value if other else None
        report = {"batch": batch, "applied": False, "application_status": "available" if store else "disabled"}
        if pending:
            return _refuse(report, "another_batch_incomplete")
        inputs = {"operation": operation, "batch": batch, "through_id": through_id, "reason": reason}
        if progress is not None and progress["inputs"] != inputs:
            return _refuse(report, "batch_scope_mismatch")
        try:
            identity = app_visibility.store_identity(store)
        except Exception:
            return _refuse({**report, "application_status": "unavailable"}, "application_unavailable")
        if ((progress is not None and not _same_app_store(progress, identity))
                or (not hiding and previous is not None and not _same_app_store(previous, identity))):
            report["application_status"] = "unavailable"
            return _refuse(report, "application_unavailable")
        if hiding and previous is not None:
            return _refuse(report, "batch_already_restored")
        if progress is not None and progress["state"] == "complete":
            if apply:
                return progress["report"]
            counts = {"core_to_hide": 0, "application_to_hide": 0} if hiding else {"core": 0, "application": 0}
            return {**report, **counts, "refused": False}

        if progress is None:
            report, core_ids, app_ids, links = _preview(operation, batch, through_id, store, identity)
            # Restore previews also validate the frozen targets below, using read-only queries.
            if report["refused"] or (hiding and not apply):
                return report
        else:
            report, core_ids, app_ids = progress["report"], progress["core_ids"], progress["app_ids"]
            links = progress.get("linked_ids")
        if not hiding and previous is None:
            return _refuse(report, "legacy_adoption_required")
        if not hiding and (previous["state"] != "complete"
                or core_ids != previous["core_ids"] or app_ids != previous["app_ids"]):
            return _refuse(report, "visibility_targets_changed")

        # Older journals can already have the Core visibility change committed.
        core_committed = progress is not None and progress["state"] == "core_committed"
        application_committed = progress is not None and progress["state"] == "application_committed"
        phase = "core_write_failed"
        try:
            with db.session() as s:
                application = (store.transaction() if apply else store.read()) if store else nullcontext()
                phase = "application_unavailable"
                with application as app_session:
                    phase = "core_write_failed"
                    target_hidden = hiding == core_committed
                    if not _core_targets_match(s, batch, core_ids, hidden=target_hidden, lock=apply):
                        return _refuse(report, "visibility_targets_changed")
                    current_links = _linked_ids(s, core_ids, lock=apply)
                    if links is not None and current_links != links:
                        return _refuse(report, "visibility_targets_changed")
                    if hiding:
                        blockers = core_blockers(s, through_id, ids=core_ids)
                        report = {**report, "core_blockers": blockers}
                        if any(blockers.values()):
                            return _refuse(report, "incident_work_active")

                    phase = "application_unavailable"
                    if current_links and app_session is None:
                        return _refuse({**report, "application_status": "unavailable"}, "application_unavailable")
                    hidden = {}
                    if app_session is not None:
                        if app_visibility.store_identity(store, app_session) != identity:
                            return _refuse(report, "application_visibility_store_changed")
                        if not app_visibility.targets_exist(app_session, [*app_ids, *current_links]):
                            return _refuse({**report, "application_status": "unavailable"}, "application_targets_missing")
                        hidden = app_visibility.hidden_rows(app_session, app_ids)
                        batch_ids = app_visibility.hidden_in_batch(app_session, batch)
                        # The Application transaction changes the entire frozen set at once.
                        before, after = ([], app_ids) if hiding else (app_ids, [])
                        expected_app_sets = [after] if application_committed else [before]
                        if progress is not None and not application_committed:
                            expected_app_sets.append(after)
                        if batch_ids not in expected_app_sets or any(row.batch != batch for row in hidden.values()):
                            return _refuse(report, "application_visibility_batch_changed")
                        if hiding:
                            blockers = app_visibility.blockers(app_session, app_ids)
                            report = {**report, "application_blockers": blockers}
                            if any(blockers.values()):
                                return _refuse(report, "incident_work_active")

                    if not apply:
                        return report if progress is None else {**report, "retry_required": True}
                    if progress is None:
                        phase = "core_write_failed"
                        prepared = {"inputs": inputs, "state": "prepared", "core_ids": core_ids, "app_ids": app_ids,
                                    "linked_ids": current_links, "app_configured": store is not None,
                                    "app_store": identity, "report": report}
                        # Keep the frozen set durable if either store's commit fails or its response is lost.
                        with db.session() as journal:
                            journal.add(Setting(key=key, value=prepared))
                        progress = prepared
                    phase = "application_write_failed"
                    app_count = (app_visibility.apply_locked(app_session, operation, batch, app_ids, reason, hidden)
                                 if app_session is not None else 0)
                # The incident row locks span the Application commit and the Core visibility write.
                phase = "completion_record_failed"
                if app_session is not None and not (application_committed or core_committed):
                    partial = {**progress, "state": "application_committed"}
                    with db.session() as journal:
                        journal.get(Setting, key).value = partial
                    progress = partial
                core_count = progress["core_count"] if core_committed else _write_core(s, operation, batch, core_ids)
                report = {**report, "applied": True, "refused": False}
                if hiding:
                    report.update(core_hidden=core_count, application_hidden=app_count)
                else:
                    report.update(core=core_count, application=app_count)
                s.get(Setting, key).value = {**progress, "state": "complete", "core_count": core_count,
                                             "report": report}
                detail = {"through_id": through_id, "reason": reason} if hiding else {}
                db.audit(s, "operator", "incidents_hidden" if hiding else "incidents_unhidden", None, batch=batch,
                         count=core_count, application=app_count, **detail)
        except Exception:
            report = {**report, "applied": False}
            if phase in ("application_unavailable", "application_write_failed"):
                report["application_status"] = "unavailable"
            if progress is not None:
                report["retry_required"] = True
            if core_committed:
                report["core_committed"] = progress["core_count"]
            return _refuse(report, phase)
        return report


def _run(operation: str, batch: str, *, apply: bool, through_id: int | None = None, reason: str = "",
         legacy_application_store: str | None = None, legacy_targets: dict | None = None) -> dict:
    if not BATCH.fullmatch(batch):
        raise SystemExit("batch must be 3-64 lowercase letters, digits or hyphens")
    try:
        store = _app_store()
    except Exception:
        return _refuse({"batch": batch, "applied": False, "application_status": "unavailable"},
                       "application_unavailable")
    try:
        if operation == "adopt-legacy":
            return _adopt_legacy(batch, store, legacy_application_store, legacy_targets, apply=apply)
        return _operate(operation, batch, through_id, redact(reason)[:200], store, apply=apply)
    except SQLAlchemyError:
        return _refuse({"batch": batch, "applied": False}, "core_unavailable")


def hide(through_id: int, batch: str, reason: str, *, apply: bool) -> dict:
    return _run("hide", batch, apply=apply, through_id=through_id, reason=reason)


def unhide(batch: str, *, apply: bool) -> dict:
    return _run("unhide", batch, apply=apply)


def adopt_legacy(batch: str, *, apply: bool, legacy_application_store: str | None = None, legacy_targets: dict) -> dict:
    return _run("adopt-legacy", batch, apply=apply, legacy_application_store=legacy_application_store,
                legacy_targets=legacy_targets)


def main() -> None:
    from .config import get_settings

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    h = sub.add_parser("hide", allow_abbrev=False)
    h.add_argument("--through-id", type=int, required=True)
    h.add_argument("--reason", required=True)
    u = sub.add_parser("unhide", allow_abbrev=False)
    a = sub.add_parser("adopt-legacy", allow_abbrev=False)
    a.add_argument("--legacy-application-store", metavar="IDENTITY",
                   help="Original Application store identity, required if Application is configured")
    a.add_argument("--legacy-targets", metavar="FILE", type=Path, required=True,
                   help="Independent operations record with batch, core_ids and app_ids")
    for command in (h, u, a):
        command.add_argument("--batch", required=True)
        mode = command.add_mutually_exclusive_group()
        mode.add_argument("--apply", action="store_true")
        mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    db.init_db(get_settings().sqlalchemy_url())
    if args.command == "adopt-legacy":
        try:
            targets = json.loads(args.legacy_targets.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            a.error("could not read legacy target record as JSON")
        out = adopt_legacy(args.batch, apply=args.apply, legacy_application_store=args.legacy_application_store,
                           legacy_targets=targets)
    elif args.command == "hide":
        out = hide(args.through_id, args.batch, args.reason, apply=args.apply)
    else:
        out = unhide(args.batch, apply=args.apply)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if (args.apply and not out["applied"]) or out.get("application_status") == "unavailable":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
