"""Operator attestation of UID absence after a confirmed evaluation settlement."""
import hashlib
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import and_, func, literal_column, or_, select, text
from sqlalchemy.exc import DBAPIError

from . import application_io, db, evalguard, evalrun
from .change_models import ChangeRequest
from .models import (Action, AuditLog, Base, CodeActionLink, Incident, IncidentEvent, OperatorCommand, OperatorQuestion,
                     RemediationPlan, RunEvent, Setting, WorkflowRun)

EVENT = "write_reconciled"
SCOPE = "evaluation_incident_absence_v4"
IDENTITY = ("kind", "namespace", "name", "uid")
WRITE_RECORDS = (RemediationPlan, Action, WorkflowRun, ChangeRequest, OperatorCommand)


CONTROLLERS = {"Deployment", "ReplicaSet", "StatefulSet", "DaemonSet", "Job", "CronJob"}
DESCENDANTS = {"ReplicaSet", "Pod", "Job", "ControllerRevision"}
WRITE_FOLLOWUPS = {"Service": "endpointslices_absent", "ConfigMap": "consumers_checked", "Secret": "consumers_checked"}
POD_REFERENCES = ("env", "envFrom", "projected", "volumes")


class ReconciliationError(ValueError):
    """Safe refusal reason for the operator CLI."""


def _current_review():
    return and_(AuditLog.event == EVENT, AuditLog.detail["scope"].as_string() == SCOPE,
                AuditLog.detail["inventory_revision"].as_integer() == 1)


def reconciled_incidents():
    # A reopened incident or a later write record invalidates the whole attestation.
    query = select(Incident.id).join(AuditLog, AuditLog.incident_id == Incident.id).where(
        _current_review(),
        AuditLog.detail["reservation"].as_string() == Incident.evaluation_run_id,
        Incident.namespace == "dev", Incident.status.in_(evalrun.FINAL_INCIDENTS), Incident.updated_at < AuditLog.ts)
    for model in (*WRITE_RECORDS, CodeActionLink):
        newer = select(model.incident_id).where(model.incident_id == Incident.id, model.updated_at >= AuditLog.ts)
        query = query.where(~newer.correlate(Incident, AuditLog).exists())
    return query.correlate(None)


def _utc(stamp):
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _superseded_reviews(s, settled, replay):
    # Match durable bindings, never just the event name. Missing or malformed bindings still block.
    query = select(AuditLog.id, AuditLog.detail).where(
        AuditLog.incident_id == settled.incident_id, AuditLog.ts > settled.ts, AuditLog.event == EVENT,
        AuditLog.detail["scope"].as_string().in_(("evaluation_incident_absence_v3", SCOPE)))
    if replay is not None:
        query = query.where(AuditLog.id.in_(replay.detail.get("supersedes", [])))
    return [aid for aid, detail in s.execute(query.order_by(AuditLog.id))
            if detail.get("reservation") == settled.detail["reservation"]
            and type(detail.get("settlement_id")) is int and detail["settlement_id"] == settled.id
            and (detail["scope"] == "evaluation_incident_absence_v3" or "inventory_revision" not in detail)]


def _require_settlement_order(s, settled, *, replay=None):
    # A write must strictly predate settlement, including writes in its own transaction.
    writes = [select(model.incident_id).where(model.incident_id == settled.incident_id,
                                              model.updated_at >= settled.ts).exists() for model in WRITE_RECORDS]
    if s.scalar(select(or_(*writes))):
        raise ReconciliationError("settlement_predates_records")

    postgres = s.get_bind().dialect.name == "postgresql"
    if postgres:
        settlement_xmin = (select(literal_column("audit_log.xmin")).select_from(AuditLog)
                           .where(AuditLog.id == settled.id).correlate(None).scalar_subquery())
    superseded = _superseded_reviews(s, settled, replay)
    reviewed_audits = superseded if replay is None else [*superseded, replay.id]
    activity = []
    for model, stamp in ((AuditLog, AuditLog.ts), (IncidentEvent, IncidentEvent.created_at),
                         (RunEvent, RunEvent.created_at)):
        query = select(model.incident_id).where(model.incident_id == settled.incident_id, stamp > settled.ts)
        if model is AuditLog and reviewed_audits:
            query = query.where(AuditLog.id.not_in(reviewed_audits))
        if postgres:
            query = query.where(literal_column(f"{model.__tablename__}.xmin") != settlement_xmin)
        activity.append(query.exists())
    if s.scalar(select(or_(*activity))):
        raise ReconciliationError("post_settlement_activity")
    return superseded


def _database_now(s):
    if s.get_bind().dialect.name == "postgresql":
        return _utc(s.scalar(select(func.clock_timestamp())))
    return _utc(datetime.fromisoformat(s.scalar(select(func.strftime("%Y-%m-%d %H:%M:%f", "now")))))


def require_no_reservations(s):
    now = _database_now(s)
    for key, value in s.execute(select(Setting.key, Setting.value).where(or_(
            Setting.key.startswith(evalrun.QUARANTINE_PREFIX), Setting.key.startswith("evalq:"),
            Setting.key == evalguard.KEY, Setting.value["owner"].as_string().is_not(None)))):
        if (key.startswith((evalrun.QUARANTINE_PREFIX, "evalq:")) or
                (key == evalguard.KEY or key == evalguard._lease_key(value.get("namespace"), value.get("workload")))
                and evalguard._unexpired(value, now)):
            raise ReconciliationError("evaluation_reservation_active")


@application_io.budget()
def _idle(s, iid):
    from .evaluation_application import ACTIVE_JOBS, control_from_env
    from .application.storage import Job
    from .unified import application_blocks_target

    require_no_reservations(s)
    dev = select(Incident.id).where(Incident.namespace == "dev")
    for model, active in (
            (RemediationPlan, RemediationPlan.status.in_(evalrun.ACTIVE_PLANS)),
            (WorkflowRun, WorkflowRun.status.in_(("running", "resume_pending", "paused", "waiting_quota"))),
            (OperatorQuestion, or_(OperatorQuestion.status == "reinvestigating",
                                   OperatorQuestion.retry_state.in_(("scheduled", "claimed"))))):
        if s.scalar(select(model.incident_id).where(model.incident_id.in_(dev), active).limit(1)):
            raise ReconciliationError("dev_work_active")
    # The historical incident's own indeterminate rows are fenced by the ordered operator settlement.
    # Unknown work elsewhere cannot borrow that fence.
    if s.scalar(select(Action.id).where(or_(Action.incident_id.in_(dev), Action.lock_key.startswith("dev/"),
                                            Action.target.startswith("dev/")),
            or_(Action.status.in_(("proposed", "pending_approval", "approved", "executing")),
                (Action.status == "indeterminate") & (Action.incident_id != iid)
                & Action.incident_id.not_in(reconciled_incidents()))).limit(1)):
        raise ReconciliationError("dev_work_active")
    active_commands = or_(
        OperatorCommand.status.in_(("planning", "awaiting_confirmation", "awaiting_secret", "executing", "rolling_back")),
        (OperatorCommand.status == "indeterminate") & (OperatorCommand.incident_id != iid)
        & OperatorCommand.incident_id.not_in(reconciled_incidents()))
    for cmd, ns in s.execute(select(OperatorCommand, Incident.namespace).join(Incident).where(active_commands)):
        if ns == "dev" or any(op.get("namespace") == "dev" for op in (cmd.plan or {}).get("operations", [])):
            raise ReconciliationError("dev_work_active")
    for link in s.scalars(select(CodeActionLink).where(
            CodeActionLink.state != "intake_rejected")):
        if link.state != "linked":
            raise ReconciliationError("dev_work_active")
        control = control_from_env()
        try:
            if not control.store.ready() or application_blocks_target(control, link.application_id):
                raise ReconciliationError("dev_work_active")
            with control.store.read() as app:
                if app.scalar(select(Job.id).where(Job.incident_id == link.application_id,
                                                    Job.status.in_(ACTIVE_JOBS)).limit(1)):
                    raise ReconciliationError("dev_work_active")
        finally:
            if control.store.engine is not None:
                control.store.engine.dispose()


def _target(value):
    if isinstance(value, str):
        parts = value.split("/")
        if len(parts) == 3:
            namespace, kind, name = parts
            value = dict(kind=kind, namespace=namespace, name=name)
    if isinstance(value, dict) and "kind" not in value and value.get("target"):
        return _target(value["target"])
    if not isinstance(value, dict) or not all(isinstance(value.get(k), str) and value[k] for k in IDENTITY[:3]):
        raise ReconciliationError("unbound_kubernetes_target")
    return tuple(value[k] for k in IDENTITY[:3])


def _receipt_uids(record, target):
    """Read identity fields only. Arbitrary patch values, diffs and application data are not identities."""
    uids = set()
    if not isinstance(record, dict):
        raise ReconciliationError("invalid_write_receipt")
    for field, value in zip(IDENTITY, target):
        if field in record and record[field] != value:
            raise ReconciliationError("conflicting_write_target")
    for key in ("uid", "target_uid", "before_uid", "after_uid"):
        if record.get(key) is not None:
            uid = record[key]
            if not isinstance(uid, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", uid):
                raise ReconciliationError("invalid_write_uid")
            uids.add(uid)
    for key in ("before_identity", "after_identity", "identity", "metadata", "preconditions", "target"):
        nested = record.get(key)
        if nested is None:
            continue
        if key == "target" and isinstance(nested, str):
            if _target(nested) != target:
                raise ReconciliationError("conflicting_write_target")
        elif key == "preconditions" and isinstance(nested, list):
            for condition in nested:
                uids.update(_receipt_uids(condition, target))
        else:
            uids.update(_receipt_uids(nested, target))
    for nested in record.get("targets") or []:
        uids.update(_receipt_uids({"target": nested}, target))
    if record.get("op") == "test" and record.get("path") == "/metadata/uid":
        if not record.get("value"):
            raise ReconciliationError("invalid_write_uid")
        uids.update(_receipt_uids({"uid": record["value"]}, target))
    for test in record.get("patch", []) if isinstance(record.get("patch"), list) else ():
        if test.get("op") == "test" and test.get("path") == "/metadata/uid":
            uids.update(_receipt_uids(test, target))
    return uids


def _indexed_receipts(section, field, count):
    """Keep the source of each indexed receipt, including failures and in-flight markers."""
    entries = [(field, row) for row in section.get(field) or []]
    if section.get("failure"):
        entries.append(("failure", section["failure"]))
    if section.get("inflight") is not None:
        entries.append(("inflight", {"op_index": section["inflight"]}))
    if any(k in section for k in ("uid", "target_uid", "before_uid", "after_uid", "identity", "before_identity", "after_identity", "preconditions",
                                  "target", "targets", "outcome", "op_index")):
        entries.append(("summary", {**section, "op_index": section.get("op_index", 0 if count == 1 else None)}))
    for source, row in entries:
        if not isinstance(row, dict):
            raise ReconciliationError("invalid_write_receipt")
        i = row.get("op_index")
        if type(i) != int or not 0 <= i < count:
            raise ReconciliationError("unbound_operation_index")
        yield i, row, source


def _command_objects(command, plans):
    ops = (command.plan or {}).get("operations") or []
    targets = [_target(op) for op in ops]
    from .commands import OPS
    if any(op.get("op") not in OPS for op in ops):
        raise ReconciliationError("unbound_kubernetes_target")
    # The dry-run preimage is also the command's UID precondition for writes on existing objects.
    undo = {}
    rollback, result = command.rollback or {}, command.result or {}
    written = set()

    def collect(i, row):
        uids = _receipt_uids(row, targets[i])
        written.update((*targets[i], uid) for uid in uids)
        return uids

    for i, row, _ in _indexed_receipts({"operations": rollback.get("operations")}, "operations", len(ops)):
        if i in undo:
            raise ReconciliationError("ambiguous_operation_index")
        undo[i] = row
        collect(i, row)

    # Preparation and verification can add identities, but a later GET cannot prove what a lost send targeted.
    acknowledged = set()
    if ops:
        dry = command.dry_run or []
        preparations = {"operations": dry} if isinstance(dry, list) else dry
        for verifying, section in ((False, preparations), (True, command.verification or {})):
            for i, row, _ in _indexed_receipts(section, "operations", len(ops)):
                collect(i, row)
                if verifying and (row.get("ok") or row.get("verified")):
                    acknowledged.add((False, i))

    # Pair a plan's copy of a receipt with its command by both incident and operation index.
    sections = [(False, result, "operations"), (True, rollback, "results")]
    named = {f"{ns}/{kind}/{name}" for kind, ns, name in targets}
    for plan in plans:
        if not set((plan.envelope or {}).get("targets", [])).issubset(named):
            raise ReconciliationError("unbound_kubernetes_target")
        for phase in ("execution", "rollback", "reconciliation"):
            section = ((plan.result or {}).get(phase) or {}).get("kubernetes")
            if not section:
                continue
            if phase == "reconciliation":
                for i, row, _ in _indexed_receipts({"operations": section}, "operations", len(ops)):
                    collect(i, row)  # A later GET can add a UID, but cannot establish a send-time precondition.
            else:
                sections.append((phase == "rollback", section, "operations"))

    # A command claims each direction/index once. The plan can copy its receipt at another checkpoint.
    response_uids = defaultdict(set)
    receipt_pins = defaultdict(set)
    no_send = set()
    attempts = set()
    rollback_verified = command.status == "rolled_back" or rollback.get("verified")
    for inverse, section, field in sections:
        for i, row, source in _indexed_receipts(section, field, len(ops)):
            key = (inverse, i)
            pins = collect(i, row)
            response = _receipt_uids({k: row[k] for k in ("after_identity", "after_uid") if k in row}, targets[i])
            if source in (field, "summary"):
                response_uids[key].update(response)
            # A delete can be acknowledged with a null postimage.
            if (response or source == field and "after_identity" in row
                    or row.get("uid") or row.get("identity") or row.get("ok") or row.get("verified") or row.get("recreated")
                    or row.get("outcome") == "applied" or row.get("status") in ("succeeded", "rolled_back")):
                acknowledged.add(key)
            if row.get("outcome") == "not_sent":
                if source != "failure":
                    raise ReconciliationError("conflicting_write_receipts")
                no_send.add(key)
            else:
                attempts.add(key)
                receipt_pins[key].update(pins)
        if inverse and section.get("status") == "rolled_back":
            rollback_verified = True
        if section.get("status") == "succeeded" and not inverse:
            acknowledged.update((False, i) for i in range(len(ops)))

    if command.status == "succeeded" or (command.verification or {}).get("ok"):
        acknowledged.update((False, i) for i in range(len(ops)))
    if rollback_verified:
        acknowledged.update({(True, i) for inverse, i in acknowledged if not inverse})
    if no_send & acknowledged:
        raise ReconciliationError("conflicting_write_receipts")

    rejected = command.status == "rejected" and not result and not rollback.get("claimed") and not attempts
    if rejected and any(section for inverse, section, field in sections[2:]):
        raise ReconciliationError("conflicting_write_receipts")
    if not ops and not rejected:
        raise ReconciliationError("unbound_kubernetes_target")
    inverse_possible = (rollback.get("claimed") or rollback.get("results") or rollback.get("failure")
                        or rollback.get("inflight") is not None or command.status in ("rolling_back", "rolled_back", "rollback_failed")
                        or any(inverse and section and section.get("status") != "nothing_written"
                               for inverse, section, field in sections[2:]))
    for i, op in enumerate(ops):
        collect(i, op)
        for inverse in (False, True) if inverse_possible else (False,):
            if not rejected and (inverse, i) not in no_send:
                attempts.add((inverse, i))
    effects = set()
    for inverse, i in attempts:
        before = undo.get(i, {})
        creates = before.get("deleted") if inverse else before.get("created")
        if (creates or (inverse and ops[i]["op"] == "delete")
                or (not inverse and ops[i]["op"] == "apply" and not before.get("before_identity"))):
            pins = response_uids[inverse, i]
            if not pins:
                raise ReconciliationError("created_uid_unrecorded")
        else:
            pins = receipt_pins[inverse, i].copy()
            if inverse:
                pins.update(response_uids[False, i])
            else:
                pins.update(_receipt_uids(ops[i], targets[i]))
                pins.update(_receipt_uids(before, targets[i]))
            if not pins:
                raise ReconciliationError("write_uid_unrecorded")
        if targets[i][0] in WRITE_FOLLOWUPS:
            effects.update((*targets[i], uid) for uid in pins)
    return written, effects


def _action_objects(action):
    params, before, after = action.params or {}, action.before_snapshot or {}, action.after_state or {}
    target = _target(action.target)
    parts = [(target, before, params.get("proposal_snapshot") or {})]
    if action.type == "configmap_restore":
        consumer = ("Deployment", target[1], params.get("workload"))
        if not consumer[2]:
            raise ReconciliationError("unbound_kubernetes_target")
        proposal = params.get("proposal_snapshot") or {}
        parts = [(target, before.get("configmap", {}), proposal.get("configmap", {})),
                 (consumer, before.get("deployment", {}), proposal.get("deployment", {}))]
    elif action.type == "pod_delete":
        parts = [(target, before.get("pod", before), (params.get("proposal_snapshot") or {}).get("pod", {}))]
    no_send = (not action.executed and not params.get("applied") and not after.get("applied")
               and after.get("write_outcome") == "not_sent")
    written = set()
    progress = (before, params, after, params.get("applied") or {}, after.get("applied") or {})
    inverse = (params.get("compensation") or {}, after.get("rollback") or {})
    fingerprint = params.get("proposal_fingerprint") or {}
    may_have_compensated = (action.type not in ("pod_delete", "pvc_reference_restore") and not no_send and (
        action.status in ("rolled_back", "rolling_back", "rollback_failed", "failed", "indeterminate") or any(inverse)))

    def receipt_pins(records, key):
        uids = set()
        for record in records:
            if key == target:
                uids.update(_receipt_uids(record, key))
                if action.type == "pod_delete" and record.get("deleted_pod_uid"):
                    uids.update(_receipt_uids({"uid": record["deleted_pod_uid"]}, key))
            elif record.get("consumer_uid"):
                uids.update(_receipt_uids({"uid": record["consumer_uid"]}, key))
            if component := record.get(key[0].lower()):
                uids.update(_receipt_uids(component, key))
        return uids

    effects = set()
    for key, snapshot, proposed in parts:
        pins = _receipt_uids(snapshot, key) | receipt_pins(progress, key)
        if not pins and not no_send:
            raise ReconciliationError("write_uid_unrecorded")
        inverse_pins = receipt_pins(inverse, key)
        if may_have_compensated and not inverse_pins:
            # Historical compensation could test only a field value. A forward UID cannot identify its target.
            raise ReconciliationError("rollback_uid_unrecorded")
        evidence = _receipt_uids(proposed, key)
        field = "consumer_uid" if key != target else "pod_uid" if action.type == "pod_delete" else "uid"
        if fingerprint.get(field):
            evidence.update(_receipt_uids({"uid": fingerprint[field]}, key))
        written.update((*key, uid) for uid in pins | inverse_pins | evidence)
        if key[0] in WRITE_FOLLOWUPS:
            possible_uids = inverse_pins if no_send else pins | inverse_pins
            effects.update((*key, uid) for uid in possible_uids)
    return written, effects


def _dependency_location(record):
    """Read the storage identity, rejecting conflicting aliases in the same checkpoint."""
    identity = record.get("identity", {})
    if not isinstance(identity, dict):
        raise ReconciliationError("dependency_identity_unavailable")
    location = {}
    for source in (record, identity):
        for field in ("namespace", "pod", "pod_name", "uid", "pod_uid", "container", "path"):
            if field not in source:
                continue
            key = {"pod_name": "pod", "pod_uid": "uid"}.get(field, field)
            value = source[field]
            if not isinstance(value, str) or not value or location.get(key, value) != value:
                raise ReconciliationError("dependency_identity_unavailable")
            location[key] = value
    return location


def _check_dependency_receipt(receipt, steps):
    from .remediation_plans import _backup_reference

    index = receipt.get("index") if isinstance(receipt, dict) else None
    if type(index) != int or not 0 <= index < len(steps):
        raise ReconciliationError("dependency_identity_unavailable")
    step = steps[index]
    binding = {"index": index, "step": step["type"], "target": step["service"]}
    if any(receipt.get(k) != value for k, value in binding.items()):
        raise ReconciliationError("dependency_identity_unavailable")
    planned = _dependency_location(step)
    checkpoints = [receipt]
    if "restore" in receipt:
        checkpoints.append(receipt["restore"])
    for checkpoint in checkpoints:
        if not isinstance(checkpoint, dict) or any(checkpoint.get(k, v) != v for k, v in binding.items()):
            raise ReconciliationError("dependency_identity_unavailable")
        location = _dependency_location(checkpoint)
        if (checkpoint.get("identity", {}).get("service", step["service"]) != step["service"]
                or any(planned.get(k) != v for k, v in location.items())
                or "planned_backup" in checkpoint and checkpoint["planned_backup"] != _backup_reference(step)):
            raise ReconciliationError("dependency_identity_unavailable")
        # Completed receipts replace the intent and retain their step binding. A surviving intent must
        # identify its own write, including the backup consumed by an HBA restore.
        if checkpoint.get("state") == "intent":
            if location != planned or (checkpoint is not receipt and not checkpoint.get("planned_backup")):
                raise ReconciliationError("dependency_identity_unavailable")


def _scope(s, inc, resources):
    from .actions import ALL_ACTIONS
    from .eval_remedy import PREFIX
    from .plan_limits import envelope

    if (inc.fingerprint.startswith("evaluation-rehearsal/") or
            s.scalar(select(Setting.key).where(Setting.key.startswith(PREFIX), or_(
                Setting.value["incident_id"].as_integer() == inc.id,
                Setting.value["prepared"]["run_id"].as_string() == inc.evaluation_run_id)).limit(1)) or
            any(s.scalar(select(model.incident_id).where(model.incident_id == inc.id).limit(1))
                for model in (ChangeRequest, CodeActionLink)) or
            s.scalar(select(Action.id).where(Action.incident_id == inc.id, Action.type.not_in(ALL_ACTIONS)).limit(1))):
        raise ReconciliationError("unconfined_write_path")
    objects = {tuple(row[k] for k in IDENTITY) for row in resources}
    commands = {c.id: c for c in s.scalars(select(OperatorCommand).where(OperatorCommand.incident_id == inc.id))}
    plans = list(s.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == inc.id)))
    effect_targets = set()
    for command in commands.values():
        refs, effects = _command_objects(command, [p for p in plans if p.command_id == command.id])
        objects.update(refs)
        effect_targets.update(effects)
    for action in s.scalars(select(Action).where(Action.incident_id == inc.id)):
        refs, effects = _action_objects(action)
        objects.update(refs)
        effect_targets.update(effects)
    expected = {(*obj, None, None, "absent") for obj in objects}
    expected.update((*obj, None, None, "descendants_absent") for obj in objects if obj[0] in CONTROLLERS)
    expected.update((*obj, None, None, WRITE_FOLLOWUPS[obj[0]]) for obj in effect_targets)
    for plan in plans:
        if plan.command_id not in commands and (plan.command_id is not None or (plan.envelope or {}).get("targets")
                or any(((plan.result or {}).get(phase) or {}).get("kubernetes")
                       for phase in ("execution", "rollback", "reconciliation"))):
            raise ReconciliationError("unbound_kubernetes_target")
        steps = plan.steps or {}
        private = steps.get("private", steps.get("dependency", []))
        public = steps.get("dependency", private)
        if (len(private) != len(public) or any(a.get(k) != b.get(k) for a, b in zip(private, public)
                for k in ("type", "service", "identity")) or not set((plan.envelope or {}).get("dependencies", [])
                ).issubset(envelope([], private, None)["dependencies"])):
            raise ReconciliationError("dependency_identity_unavailable")
        for index, step in enumerate(private):
            identity = _dependency_location(step)
            if identity != _dependency_location(public[index]):
                raise ReconciliationError("dependency_identity_unavailable")
            pod = ("Pod", identity.get("namespace"), identity.get("pod"), identity.get("uid"))
            if step.get("type") not in ("sql_read", "hba_rule") or not all(pod) or not identity.get("container"):
                raise ReconciliationError("dependency_identity_unavailable")
            if step["type"] == "hba_rule":
                if not identity.get("path"):
                    raise ReconciliationError("dependency_identity_unavailable")
                if not evalguard.hba_reservation_allows(resources, identity):
                    raise ReconciliationError("dependency_outside_reservation")
                expected.add((*pod, None, None, "runtime_absent"))
            expected.add((*pod, plan.id, index, "absent"))
        for phase in ("execution", "rollback", "reconciliation"):
            for receipt in ((plan.result or {}).get(phase) or {}).get("dependency", []):
                _check_dependency_receipt(receipt, private)
    return expected


def _valid_node(node):
    return (isinstance(node, str) and len(node) <= 253 and
            all(re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", label) for label in node.split(".")))


def _observation(row, after, now):
    try:
        observed = datetime.fromisoformat(row["observed_at"])
        if observed.tzinfo is None or not after < observed <= now:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ReconciliationError("invalid_observation_time") from None
    ref = row.get("evidence")
    if not isinstance(ref, str) or not ref.strip() or len(ref) > 1024:
        raise ReconciliationError("evidence_reference_required")
    if not re.fullmatch(r"(?:sha256:[0-9a-f]{64}|(?:artifact|ticket):[A-Za-z0-9][A-Za-z0-9./_#-]{0,240})", ref):
        ref = "sha256:" + hashlib.sha256(ref.encode()).hexdigest()
    return {**row, "observed_at": observed.astimezone(timezone.utc).isoformat(), "evidence": ref}, observed


def _node_inventories(rows, after, now, latest_absence):
    census = None
    inventories = {}
    common = {"state", "evidence", "observed_at"}
    for row in rows:
        normalized, observed = _observation(row, after, now)
        if row["state"] == "nodes":
            nodes = row.get("nodes")
            if (census is not None or set(row) != common | {"nodes", "complete"} or row["complete"] is not True
                    or not isinstance(nodes, list) or not nodes or not all(_valid_node(n) for n in nodes)
                    or len(set(nodes)) != len(nodes)):
                raise ReconciliationError("invalid_node_list")
            census = {**normalized, "nodes": sorted(nodes)}
            latest_absence = max(latest_absence, observed)
        else:
            node = row.get("node")
            if (set(row) != common | {"node", "runtime_subset_of_api"} or not _valid_node(node)
                    or node in inventories or row["runtime_subset_of_api"] is not True):
                raise ReconciliationError("invalid_node_inventory")
            inventories[node] = normalized, observed

    if census is None or set(inventories) != set(census["nodes"]):
        raise ReconciliationError("node_inventory_coverage_required")
    if any(observed < latest_absence for _, observed in inventories.values()):
        raise ReconciliationError("node_inventory_predates_observation")
    return [census, *(inventories[node][0] for node in census["nodes"])]


def _rows(expected, evidence, after, now):
    if not isinstance(evidence, dict) or set(evidence) != {"rows"} or not isinstance(evidence["rows"], list):
        raise ReconciliationError("invalid_evidence")
    cluster_rows = []
    latest_absence = after
    remaining = expected.copy()
    rows = []
    last_absence = {}
    followups = []
    controller_absences = []
    inventories = []
    for row in evidence["rows"]:
        if not isinstance(row, dict):
            raise ReconciliationError("invalid_evidence")
        if row.get("state") in ("nodes", "node_runtime_inventory"):
            cluster_rows.append(row)
            continue
        keys = {*IDENTITY, "state", "observed_at", "evidence"}
        if "storage" in row:
            keys.update(("storage", "plan_id", "step"))
            if (row["storage"] not in ("container", "emptyDir") or type(row.get("step")) != int
                    or type(row.get("plan_id")) != int):
                raise ReconciliationError("invalid_dependency_storage")
        state = row.get("state")
        if state == "descendants_absent":
            keys.add("owner_chain_absent")
            kinds = row.get("owner_chain_absent")
            if not isinstance(kinds, list) or sorted(kinds) != sorted(DESCENDANTS):
                raise ReconciliationError("descendant_coverage_required")
            row = {**row, "owner_chain_absent": sorted(kinds)}
        elif state == "endpointslices_absent":
            keys.update(("old_owner_absent", "label_without_current_owner_absent"))
            if row.get("old_owner_absent") is not True or row.get("label_without_current_owner_absent") is not True:
                raise ReconciliationError("endpointslice_coverage_required")
        elif state == "runtime_absent":
            keys.update(("node", "sandboxes_absent", "containers_absent"))
            node = row.get("node")
            if (not _valid_node(node) or row.get("sandboxes_absent") is not True or row.get("containers_absent") is not True):
                raise ReconciliationError("runtime_coverage_required")
        elif state == "consumers_checked":
            keys.update(("pods_examined", "references_absent"))
            paths = row.get("references_absent")
            if (type(row.get("pods_examined")) is not int or row["pods_examined"] < 0
                    or not isinstance(paths, list) or len(paths) != len(POD_REFERENCES)
                    or not all(path in paths for path in POD_REFERENCES)):
                raise ReconciliationError("consumer_coverage_required")
            row = {**row, "references_absent": list(POD_REFERENCES)}
        elif state != "absent":
            raise ReconciliationError("absence_required")
        if set(row) != keys or not all(isinstance(row[k], str) for k in IDENTITY):
            raise ReconciliationError("absence_required")
        key = tuple(row[k] for k in IDENTITY) + (row.get("plan_id"), row.get("step"), state)
        if key not in remaining:
            raise ReconciliationError("unexpected_object")
        remaining.remove(key)
        normalized, observed = _observation(row, after, now)
        latest_absence = max(latest_absence, observed)
        if state == "absent":
            obj = key[:4]
            last_absence[obj] = max(last_absence.get(obj, observed), observed)
        elif state in ("endpointslices_absent", "runtime_absent", "consumers_checked"):
            followups.append((key[:4], observed))
        if row["kind"] in CONTROLLERS:
            (inventories if state == "descendants_absent" else controller_absences).append(observed)
        rows.append(normalized)
    if remaining:
        raise ReconciliationError("incomplete_object_coverage")
    if any(observed < last_absence[obj] for obj, observed in followups):
        raise ReconciliationError("observation_predates_object_absence")
    # The evidence has no owner graph. Finish all controller UID checks before any transitive inventory.
    if inventories and min(inventories) < max(controller_absences):
        raise ReconciliationError("descendant_inventory_predates_controller")
    rows.sort(key=lambda r: (*(r[k] for k in IDENTITY), r.get("plan_id", -1), r.get("step", -1), r["state"]))
    return rows + _node_inventories(cluster_rows, after, now, latest_absence)


def _lock_incident_for_review(s, iid):
    # runlog.emit takes this row before it inserts an event. Never wait for its row under table locks.
    inc = s.get(Incident, iid, populate_existing=True, with_for_update={"nowait": True})
    if s.get_bind().dialect.name == "postgresql":
        # Other dev writers do not all acquire a common namespace lock. Fence inserts as well as updates.
        tables = sorted(t.name for t in Base.metadata.tables.values()
                        if "incident_id" in t.c or t in (Incident.__table__, Setting.__table__))
        s.execute(text("LOCK TABLE " + ", ".join(tables) + " IN SHARE ROW EXCLUSIVE MODE NOWAIT"))
    return inc


def reconcile(s, iid, operator, evidence):
    try:
        return _reconcile(s, iid, operator, evidence)
    except DBAPIError as exc:
        state = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        sqlite_code = getattr(exc.orig, "sqlite_errorcode", 0)
        if state in ("55P03", "40P01", "40001") or (sqlite_code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise ReconciliationError("reconciliation_lock_busy_retry") from exc
        raise


def _reconcile(s, iid, operator, evidence):
    from .unified import target_lock

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}", operator):
        raise ReconciliationError("invalid_operator")
    evalguard.lock_incident_fingerprint(s, evalrun.QUARANTINE_PREFIX)
    inc = s.get(Incident, iid)
    if not inc or not inc.evaluation_run_id or inc.namespace != "dev":
        raise ReconciliationError("evaluation_incident_required")
    resources = (inc.handoff or {}).get("evaluation_reservation")
    try:
        targets = evalrun._resources(resources, extra_kinds=CONTROLLERS)
    except ValueError:
        raise ReconciliationError("pinned_reservation_required") from None
    if any(r["namespace"] != "dev" or not r.get("uid") for r in resources):
        raise ReconciliationError("pinned_reservation_required")
    settled = s.scalar(select(AuditLog).where(AuditLog.incident_id == iid, AuditLog.event == evalrun.SETTLEMENT_EVENT,
        AuditLog.detail["reservation"].as_string() == inc.evaluation_run_id).order_by(AuditLog.id.desc()).limit(1))
    evalrun.lock_case_targets(s, targets, settled.detail.get("dependencies", []) if settled else [])
    owner = (inc.namespace, inc.workload, inc.evaluation_run_id)
    workloads = sorted({owner[:2]} | {(ns, name) for kind, ns, name in targets if kind == "Deployment"})
    for ns, name in workloads:
        evalguard.lock_incident_fingerprint(s, f"{ns}/{name}")
    for ns, name in workloads:
        target_lock(s, ns, name)
    inc = _lock_incident_for_review(s, iid)
    if (inc is None or owner != (inc.namespace, inc.workload, inc.evaluation_run_id)
            or resources != (inc.handoff or {}).get("evaluation_reservation")):
        raise ReconciliationError("incident_changed")
    if inc.status not in evalrun.FINAL_INCIDENTS:
        raise ReconciliationError("incident_not_final")
    if not settled or not evalrun.operator_settlement_confirmed(s, iid, audit_id=settled.id):
        raise ReconciliationError("operator_settlement_required")
    # settle_case checks its baseline against the lease. A truncated handoff must never reduce the review scope.
    baseline = evalrun._resources(settled.detail["baseline"], extra_kinds=CONTROLLERS)
    if baseline.keys() != targets.keys() or any(set(baseline[k]) != set(targets[k]) for k in targets):
        raise ReconciliationError("reservation_scope_changed")
    _idle(s, iid)
    expected = _scope(s, inc, resources)
    prior = s.scalar(select(AuditLog).where(AuditLog.incident_id == iid, _current_review()).order_by(AuditLog.id.desc()).limit(1))
    # Use the database clock for the submission cutoff. The persisted record and audit times are UTC.
    now = _database_now(s)
    after = _utc(settled.ts)
    rows = _rows(expected, evidence, after, now)
    if prior and s.scalar(reconciled_incidents().where(Incident.id == iid)):
        if rows != prior.detail["rows"] or prior.detail.get("settlement_id") != settled.id:
            raise ReconciliationError("incident_already_reconciled")
        _require_settlement_order(s, settled, replay=prior)
        return prior.id
    superseded = _require_settlement_order(s, settled)
    return db.audit(s, operator, EVENT, iid, scope=SCOPE, inventory_revision=1, reservation=inc.evaluation_run_id, operator=operator,
                    supersedes=superseded, settlement_id=settled.id, observe_after=after.isoformat(), rows=rows).id
