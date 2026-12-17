"""Operator adjudication for an unresolved dev deploy after evaluation fixture retirement."""
import hashlib
import json
import os
import re
from copy import deepcopy
from datetime import datetime, timezone

from sqlalchemy import or_, select, text

from . import db, evalguard, evalrun, evaluation_application, unified
from .application.storage import Event, Incident as ApplicationIncident, Job
from .change_models import RunnerJob
from .config import get_settings
from .evaluation_settings import evaluation_idle
from .k8s import Kube, parse_ts
from .models import (Action, AuditLog, CodeActionLink, Incident, OperatorCommand, OperatorQuestion,
                     RemediationPlan, Setting, WorkflowRun)
from .redact import has_credential_material, redact
from .write_reconciliation import ReconciliationError, _lock_incident_for_review, reconciled_incidents, require_no_reservations

EVENT = "evaluation_retired_deploy_reconciled"
CLUSTER_PIN = "evaluation_installation_cluster"
PIN_EVENT = "evaluation_installation_cluster_enrolled"
NAMESPACE_TIMEOUT = (3, 5)


def _valid_operator(operator):
    return (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}", operator)
            and not has_credential_material(operator) and redact(operator) == operator)


def enroll_retired_deploy_cluster(incident_id, application_id, operator, host_uid):
    if not _valid_operator(operator):
        raise ReconciliationError("invalid_job_or_operator")
    installation = os.getenv("LIVEPROBE_INSTALLATION_ID")
    if not installation or not get_settings().kube_in_cluster:
        raise ReconciliationError("installation_pod_required")
    pod_uid = Kube(in_cluster=True).get_namespace_uid("kube-system", timeout=NAMESPACE_TIMEOUT)
    if not isinstance(pod_uid, str) or not pod_uid.strip() or pod_uid != host_uid:
        raise ReconciliationError("installation_cluster_mismatch")

    control = evaluation_application.control_from_env()
    try:
        with db.session() as core:
            evalrun.require_revision(core)
            evalguard.lock_incident_fingerprint(core, CLUSTER_PIN)
            root = core.get(Incident, incident_id)
            link = core.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == incident_id).with_for_update())
            if (not root or not root.evaluation_run_id or root.namespace != "dev" or not link
                    or link.state != "linked" or link.application_id != application_id):
                raise ReconciliationError("linked_evaluation_required")
            identity = dict(installation_id=installation, incident_id=incident_id, action_id=link.action_id)
            child = control.detail(application_id)
            if (unified.sha(identity) != application_id or child.get("environment") != "dev"
                    or child["data"].get("evaluation_origin") is not True
                    or child["data"].get("unified_origin") != {**identity, "request_sha256": link.request_sha256}):
                raise ReconciliationError("installation_link_mismatch")

            detail = dict(installation_id=installation, application_id=application_id, action_id=link.action_id,
                          request_sha256=link.request_sha256, host_kube_system_uid=host_uid, pod_kube_system_uid=pod_uid)
            pin = core.get(Setting, CLUSTER_PIN)
            prior = core.scalars(select(AuditLog).where(AuditLog.event == PIN_EVENT)).one_or_none()
            value = dict(installation_id=installation, kube_system_uid=pod_uid)
            if prior is None and pin is None:
                prior = db.audit(core, operator, PIN_EVENT, incident_id, **detail)
                core.add(Setting(key=CLUSTER_PIN, value={**value, "audit_id": prior.id}))
            elif (prior is None or pin is None or prior.actor != operator or prior.incident_id != incident_id
                    or prior.detail != detail or pin.value != {**value, "audit_id": prior.id}):
                raise ReconciliationError("installation_cluster_pin_conflict")
            return {**detail, "operator": operator, "incident_id": incident_id, "audit_id": prior.id}
    finally:
        if control.store.engine is not None:
            control.store.engine.dispose()


def _require_idle(core, app, job):
    require_no_reservations(core)
    if not evaluation_idle(core):
        raise ReconciliationError("evaluation_work_active")

    def unresolved(model):
        return (model.status == "indeterminate") & model.incident_id.not_in(reconciled_incidents())

    live = (
        select(RunnerJob.id).where(RunnerJob.status.not_in(("done", "failed"))),
        select(RemediationPlan.id).where(RemediationPlan.status.in_(evalrun.ACTIVE_PLANS)),
        select(OperatorCommand.id).where(or_(unresolved(OperatorCommand), OperatorCommand.status.in_(
            ("planning", "awaiting_confirmation", "awaiting_secret", "executing", "rolling_back")))),
        select(Action.id).where(or_(unresolved(Action), Action.status.in_(
            ("proposed", "pending_approval", "approved", "executing", "verifying", "rolling_back")))),
        select(WorkflowRun.id).where(WorkflowRun.status.in_(("running", "resume_pending", "waiting_quota", "paused"))),
        select(OperatorQuestion.id).where(or_(OperatorQuestion.status == "reinvestigating",
                                               OperatorQuestion.retry_state.in_(("scheduled", "claimed")))),
        select(CodeActionLink.action_id).where(CodeActionLink.state == "requested"),
    )
    if any(core.scalar(query.limit(1)) is not None for query in live):
        raise ReconciliationError("core_work_active")
    if (app.scalar(select(Job.id).where(Job.id != job.id, Job.status.in_(
            (*evalguard.APPLICATION_LIVE_JOBS, "claimed"))).limit(1)) is not None
            or app.scalar(select(ApplicationIncident.id).where(
                ApplicationIncident.state.not_in(evalguard.APPLICATION_FINAL_STATES)).limit(1)) is not None):
        raise ReconciliationError("application_work_active")


def _fixture_pins(core, root, job, settled, installation_id):
    handoff = root.handoff or {}
    # run_one only stamps this when setup bound fixture UIDs to an absent baseline.
    created = parse_ts(handoff.get("evaluation_fixture_created_at"))
    if created is None or created.tzinfo is None or created > root.created_at.replace(tzinfo=timezone.utc):
        raise ReconciliationError("evaluation_fixture_required")
    resources = handoff.get("evaluation_reservation")
    fields = evalrun._resources(resources)
    baseline = evalrun._resources(settled.detail["baseline"])
    if fields.keys() != baseline.keys() or any(set(fields[k]) != set(baseline[k]) for k in fields):
        raise ReconciliationError("reservation_scope_changed")
    pins = evalrun._resource_uids(resources)
    targets = job.payload.get("targets")
    if not isinstance(targets, list) or not targets:
        raise ReconciliationError("missing_deploy_targets")
    pinned = []
    names = set()
    row = core.get(Setting, CLUSTER_PIN)
    pin = row.value if row is not None else {}
    cluster_uid = pin.get("kube_system_uid")
    audit = core.get(AuditLog, pin["audit_id"]) if pin.get("audit_id") else None
    if (not installation_id or pin.get("installation_id") != installation_id
            or not isinstance(cluster_uid, str) or not cluster_uid.strip()
            or not audit or audit.event != PIN_EVENT or audit.detail.get("installation_id") != installation_id
            or audit.detail.get("pod_kube_system_uid") != cluster_uid or audit.detail.get("host_kube_system_uid") != cluster_uid):
        raise ReconciliationError("installation_cluster_pin_required")
    for target in targets:
        if not isinstance(target, dict):
            raise ReconciliationError("unbound_fixture_target")
        ns, name, uid = (target.get(k) for k in ("environment", "service", "uid"))
        if ns != "dev" or not uid or pins.get(("Deployment", ns, name)) != uid or name in names:
            raise ReconciliationError("unbound_fixture_target")
        names.add(name)
        pinned.append(dict(namespace=ns, name=name, uid=uid))
    return cluster_uid, pinned


def _observe_retirement(cluster_uid, pinned):
    kube = Kube(in_cluster=get_settings().kube_in_cluster)
    if kube.get_namespace_uid("kube-system", timeout=NAMESPACE_TIMEOUT) != cluster_uid:
        raise ReconciliationError("installation_cluster_mismatch")
    checked = []
    for target in pinned:
        ns, name, uid = target["namespace"], target["name"], target["uid"]
        doc = kube.get_deployment(ns, name)
        observed_uid = None
        if doc is not None:
            meta = doc.get("metadata") or {}
            observed_uid = meta.get("uid")
            if ((meta.get("namespace"), meta.get("name")) != (ns, name)
                    or not isinstance(observed_uid, str) or not observed_uid):
                raise ReconciliationError("unverifiable_target_read")
            if observed_uid == uid:
                raise ReconciliationError("fixture_still_present")
        checked.append({**target, "observed_uid": observed_uid})
    return checked


def _write_outcome(app, job, stage):
    # An accepted runner report has its own immutable hash and receipt. Its projected
    # target rows contain any acknowledged partial writes, including on unknown reports.
    if (stage.get("deployed") is not False or stage.get("verified") is not False or stage.get("targets") != []
            or stage.get("write_outcome") not in ("unknown", "not_written")
            or (job.receipt or {}).get("targets") or (job.receipt or {}).get("write_outcome") is not None):
        raise ReconciliationError("possible_send_recorded")
    refusal = None
    events = app.scalars(select(Event).where(Event.incident_id == job.incident_id,
        Event.document["job_id"].as_string() == job.id).order_by(Event.id))
    for event in events:
        record = event.document
        if (event.kind in ("runner_write_authorized", "runner_safe_mode_in_flight_renewed")
                or record.get("claimed_write_outcome") == "written" or record.get("write_outcome") == "written"):
            raise ReconciliationError("possible_send_recorded")
        if event.kind == "runner_safe_mode_renewal_refused" and record.get("attempt") == job.fence == 1:
            refusal = {"event_id": event.id, "kind": event.kind}
    if (stage["write_outcome"] == "not_written" and stage.get("error_code") == "evaluation_write_refused"
            and job.fence == 1):
        refusal = {"stage": "dev", "error_code": stage["error_code"], "deploy_job_id": job.id}
    return ("not_written" if refusal else "retired_target_unverifiable"), refusal


def _settled_origin(core, child, job):
    link = core.scalar(select(CodeActionLink).where(CodeActionLink.application_id == job.incident_id))
    if child is None or link is None or link.state != "linked":
        raise ReconciliationError("linked_evaluation_required")
    root = _lock_incident_for_review(core, link.incident_id)
    # RunnerJob links to ChangeRequest, so it is outside the incident table lock set.
    if core.get_bind().dialect.name == "postgresql":
        core.execute(text("LOCK TABLE runner_jobs IN SHARE ROW EXCLUSIVE MODE NOWAIT"))
    core.refresh(link)
    data = child.document["data"]
    origin = data.get("unified_origin") or {}
    if (not root or root.namespace != "dev" or not root.evaluation_run_id or child.document.get("environment") != "dev"
            or data.get("evaluation_origin") is not True or data.get("evaluation_remedy")
            or job.payload.get("stage") != "dev" or job.payload.get("authorization_kind") != "auto_dev"
            or link.state != "linked" or link.application_id != child.id or link.incident_id != root.id
            or origin.get("incident_id") != root.id or origin.get("action_id") != link.action_id
            or origin.get("request_sha256") != link.request_sha256
            or ((link.request or {}).get("service") or root.workload) != child.document.get("service")
            or unified.sha({k: origin.get(k) for k in ("installation_id", "incident_id", "action_id")}) != child.id):
        raise ReconciliationError("linked_evaluation_required")
    settled = core.scalar(select(AuditLog).where(AuditLog.incident_id == root.id, AuditLog.event == evalrun.SETTLEMENT_EVENT,
        AuditLog.detail["reservation"].as_string() == root.evaluation_run_id).order_by(AuditLog.id.desc()).limit(1))
    if (not settled or not evalrun.operator_settlement_confirmed(core, root.id, audit_id=settled.id)
            or not evalrun._settled(core, root.id) or not evalrun._lock_driver(core.connection(), root.id)
            or not evalrun._lock_reservation(core.connection(), root.evaluation_run_id)):
        raise ReconciliationError("settled_evaluation_required")
    return root, settled


def _job_and_receipt(app, job_id, operator, digest):
    job = app.get(Job, job_id)
    if job is None or job.kind != "deploy" or job.status not in ("reconciliation_required", "reconciled"):
        raise ReconciliationError("unresolved_deploy_required")
    prior = app.scalars(select(Event).where(Event.incident_id == job.incident_id, Event.kind == EVENT,
        Event.document["job_id"].as_string() == job.id)).one_or_none()
    if prior is not None:
        receipt = prior.document
        if (job.status != "reconciled" or receipt["application_id"] != job.incident_id
                or receipt["operator"] != operator or receipt["evidence_sha256"] != digest):
            raise ReconciliationError("adjudication_conflict")
        return job, receipt
    return job, None


def _prepare_adjudication(core, app, job):
    if job.status != "reconciliation_required":
        raise ReconciliationError("unresolved_deploy_required")
    child = app.get(ApplicationIncident, job.incident_id)
    root, settled = _settled_origin(core, child, job)
    _require_idle(core, app, job)
    data = child.document["data"]
    release = deepcopy(data.get("release") or {})
    stage = (release.get("stage_results") or {}).get("dev") or {}
    if (child.state != "handoff" or stage.get("deploy_job_id") != job.id
            or any(row.get("deploy_job_id") == job.id for row in release.get("deploy_history") or [])
            or release.get("release_id") != job.payload.get("release_id")
            or (release.get("targets") or {}).get("dev") != job.payload.get("targets")):
        raise ReconciliationError("deploy_stage_mismatch")
    if (child.document.get("error") or {}).get("code") != "write_outcome_unresolved":
        raise ReconciliationError("unresolved_deploy_required")
    outcome, refusal = _write_outcome(app, job, stage)
    cluster_uid, pins = _fixture_pins(core, root, job, settled, data["unified_origin"]["installation_id"])
    facts = dict(job_id=job.id, application_id=child.id, core_incident_id=root.id, settlement_id=settled.id,
                 kube_system_uid=cluster_uid, targets=pins, write_outcome=outcome, pre_send_refusal=refusal)
    return release, facts


def _adjudicate(core, control, job_id, operator, digest):
    store = control.store
    with store.read(bounded=True) as app:
        job, prior = _job_and_receipt(app, job_id, operator, digest)
        if prior is not None:
            return prior
        release_before, facts_before = _prepare_adjudication(core, app, job)

    # Retired UIDs cannot reappear. Keep the Core review locks, but finish the
    # Application read transaction before waiting for the cluster.
    observed = _observe_retirement(facts_before["kube_system_uid"], facts_before["targets"])
    with store.transaction(bounded=True) as app:
        job, prior = _job_and_receipt(app, job_id, operator, digest)
        if prior is not None:
            return prior
        release, facts = _prepare_adjudication(core, app, job)
        if facts != facts_before or release != release_before:
            raise ReconciliationError("adjudication_changed")
        child = app.get(ApplicationIncident, job.incident_id)
        release["stage_results"]["dev"].update(write_outcome=facts["write_outcome"], error_code="evaluation_write_reconciled")
        control.data(child, "release", release)
        control.stop(app, child, "evaluation_write_reconciled")
        if unified.unknown_write(child.document):
            raise ReconciliationError("other_unresolved_write")
        job.status = "reconciled"
        receipt = {**facts, "targets": observed, "operator": operator, "evidence_sha256": digest,
                   "handoff_at": child.document["stages"][-1]["occurred_at"], "status": job.status}
        control.event(app, child, EVENT, receipt)
        return receipt


def _project_receipt(core, store, receipt):
    # The Application event is durable even if the following Core commit fails.
    iid = receipt["core_incident_id"]
    link = core.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid).with_for_update())
    if link is None or link.application_id != receipt["application_id"] or link.state != "linked":
        raise ReconciliationError("adjudication_conflict")
    audit = core.scalars(select(AuditLog).where(AuditLog.incident_id == iid, AuditLog.event == EVENT,
        AuditLog.detail["job_id"].as_string() == receipt["job_id"])).one_or_none()
    if audit is not None:
        if audit.detail != receipt:
            raise ReconciliationError("adjudication_conflict")
        return {**receipt, "audit_id": audit.id}

    # Re-read after the Application commit. A resumed child can already have a
    # different state, including a later handoff. Serialize the conditional
    # projection with its writers through the Core commit.
    with store.transaction(bounded=True) as app:
        child = app.get(ApplicationIncident, receipt["application_id"])
        last = (child.document.get("stages") or [{}])[-1] if child else {}
        if (child and child.state == last.get("state") == "handoff"
                and last.get("occurred_at") == receipt.get("handoff_at")
                and (last.get("details") or {}).get("code") == "evaluation_write_reconciled"
                and not app.scalar(select(Job.id).where(Job.incident_id == child.id,
                    Job.status.in_((*evalguard.APPLICATION_LIVE_JOBS, "claimed"))).limit(1))):
            link.application_state, link.projected_status = "handoff", unified.projected_status("handoff")
            link.observation = "observed"
            link.observed_at = datetime.now(timezone.utc)
            link.state_changed_at = datetime.fromtimestamp(last["occurred_at"], timezone.utc)
        audit = db.audit(core, receipt["operator"], EVENT, iid, **receipt)
        core.commit()
    return {**receipt, "audit_id": audit.id}


def reconcile_retired_deploy(job_id, operator, evidence):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not _valid_operator(operator):
        raise ReconciliationError("invalid_job_or_operator")
    diagnosis = json.loads(evidence)
    if not isinstance(diagnosis, dict) or not diagnosis:
        raise ReconciliationError("diagnosis_required")
    digest = hashlib.sha256(evidence).hexdigest()
    control = evaluation_application.control_from_env()
    try:
        with db.session() as core:
            evalrun.require_revision(core)
            evalguard.lock_incident_fingerprint(core, evalrun.QUARANTINE_PREFIX)
            receipt = _adjudicate(core, control, job_id, operator, digest)
            return _project_receipt(core, control.store, receipt)
    finally:
        if control.store.engine is not None:
            control.store.engine.dispose()
