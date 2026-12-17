"""Offline operator reconciliation against disposable Core and Application stores."""
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app import db, evalguard, evalrun, write_reconciliation as review
from app.models import (Action, AuditLog, CodeActionLink, Incident, IncidentEvent, OperatorCommand, OperatorQuestion,
                        RemediationPlan, RunControl, RunEvent, Setting, WorkflowRun)
from app.remediation_plans import PlanService
from conftest import needs_db
from test_u2_evaluation_remedy import RUN, WORKLOAD, code_candidate, coordinator, local

OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)
SETTLEMENT = OLD + timedelta(days=1)
OBSERVED = SETTLEMENT + timedelta(hours=1)
RESOURCES = [
    dict(kind="Service", namespace="dev", name="db", uid="svc-1", fields=["/spec/selector"]),
    dict(kind="Pod", namespace="dev", name="db-1", uid="pod-1", fields=[evalguard.HBA_RESERVED_FIELD]),
]


def endpointslices(service):
    return {**service, "state": "endpointslices_absent", "old_owner_absent": True,
            "label_without_current_owner_absent": True, "evidence": "artifact:test/endpoint-inventory"}


def cluster_rows(*nodes):
    observation = {"evidence": "artifact:test/node-inventory", "observed_at": OBSERVED.isoformat()}
    return [{"state": "nodes", "nodes": list(nodes), "complete": True, **observation},
            *[{"state": "node_runtime_inventory", "node": n, "runtime_subset_of_api": True, **observation}
              for n in nodes]]


def evidence(resources, pid, identity):
    rows = [{**{k: r[k] for k in review.IDENTITY}, "state": "absent", "evidence": "artifact:test/absence",
             "observed_at": OBSERVED.isoformat()} for r in resources]
    rows.extend({**r, "state": "descendants_absent", "owner_chain_absent": ["Pod", "ReplicaSet", "Job", "ControllerRevision"]}
                for r in list(rows) if r["kind"] in {"Deployment", "ReplicaSet", "StatefulSet", "DaemonSet", "Job", "CronJob"})
    pod = next(r for r in rows if r["kind"] == "Pod" and r["uid"] == identity["uid"])
    rows.append({**pod, "state": "runtime_absent", "node": "test-k3s", "sandboxes_absent": True,
                 "containers_absent": True, "evidence": "artifact:test/cri-inventory"})
    rows.extend(cluster_rows("test-k3s"))
    rows.append(dict(kind="Pod", namespace=identity["namespace"], name=identity["pod"], uid=identity["uid"],
                     plan_id=pid, step=0, storage="emptyDir", state="absent", observed_at=OBSERVED.isoformat(),
                     evidence="artifact:test/volume-and-absence"))
    return {"rows": rows}


def add_settlement(s, iid, run, resources):
    detail = dict(reservation=run, inflight={"ended": True, "evidence": "ticket:ended"},
                  baseline=[{**r, "matched": True, "evidence": "ticket:baseline"} for r in resources])
    s.add(AuditLog(incident_id=iid, actor="operator", event=evalrun.SETTLEMENT_EVENT, detail=detail, ts=SETTLEMENT))
    s.add(RunControl(incident_id=iid, state="stopping", updated_at=OLD))


def seed_history(s):
    identity = {"uid": "pod-1", "namespace": "dev", "pod": "db-1", "container": "postgres", "path": "/data/pg_hba.conf"}
    inc = Incident(namespace="dev", workload=WORKLOAD, status="closed", fingerprint="test-history",
                   evaluation_run_id=RUN, handoff={"evaluation_reservation": RESOURCES}, updated_at=OLD, created_at=OLD)
    s.add(inc)
    s.flush()
    plan = RemediationPlan(incident_id=inc.id, origin="engine", status="question", created_at=OLD, updated_at=OLD,
                           result={"question_code": "rollback_incomplete"},
                           steps={"private": [{"type": "hba_rule", "service": "db", "identity": identity,
                                               "planned_backup": "/data/pg_hba.conf.liveprobe-test"}]})
    s.add(plan)
    s.add(Action(incident_id=inc.id, type="pod_delete", policy_mode="approval", target="dev/Pod/db-1",
                 status="indeterminate", before_snapshot={"pod": {"uid": "pod-1"}}, after_state={"write_outcome": "unknown"}, created_at=OLD, updated_at=OLD))
    add_settlement(s, inc.id, RUN, RESOURCES)
    s.flush()
    # Older settlement transactions stamped retirement just after inserting their audit.
    inc.updated_at = SETTLEMENT + timedelta(milliseconds=3)
    return inc.id, plan.id, evidence(RESOURCES, plan.id, identity)


@pytest.fixture
def history(local):
    with db.session() as s:
        return seed_history(s)


@pytest.mark.parametrize("issue,code", [
    ("general", "evaluation_incident_required"), ("not_final", "incident_not_final"),
    ("unsettled", "operator_settlement_required"), ("reservation", "evaluation_reservation_active"),
    ("lease", "evaluation_reservation_active"), ("quarantine", "evaluation_reservation_active"),
    ("plan", "dev_work_active"), ("action", "dev_work_active"), ("indeterminate", "dev_work_active"), ("command", "dev_work_active"),
    ("workflow", "dev_work_active"), ("reinvestigation", "dev_work_active"), ("link", "dev_work_active"),
    ("missing", "incomplete_object_coverage"), ("missing_dependency", "incomplete_object_coverage"),
    ("uid", "unexpected_object"), ("pvc", "invalid_dependency_storage"), ("other_storage", "invalid_dependency_storage"),
    ("matched", "absence_required"), ("early", "invalid_observation_time"), ("future", "invalid_observation_time"),
    ("settlement_too_old", "settlement_predates_records"), ("missing_identity", "dependency_identity_unavailable"),
    ("release", "unconfined_write_path"), ("remedy", "unconfined_write_path")])
def test_refusal(history, issue, code):
    iid, pid, payload = history
    rows = payload["rows"]
    with db.session() as s:
        inc = s.get(Incident, iid)
        other = Incident(namespace="dev", workload="another-workload", fingerprint="other", status="open")
        s.add(other)
        s.flush()
        if issue == "general":
            inc.evaluation_run_id = None
        elif issue == "not_final":
            inc.status = "acting"
        elif issue == "unsettled":
            s.delete(s.scalar(select(AuditLog)))
        elif issue in ("reservation", "quarantine", "lease"):
            key = {"reservation": evalrun.QUARANTINE_PREFIX + "unrelated", "quarantine": evalguard.quarantine_key("dev", "other"),
                   "lease": evalguard._lease_key("dev", "other")}[issue]
            s.add(Setting(key=key, value={"owner": "other", "namespace": "dev", "workload": "other",
                                          "until": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()}))
        elif issue in ("action", "indeterminate"):
            s.add(Action(incident_id=other.id, type="rollout_restart", policy_mode="manual",
                         target="dev/Deployment/another-workload", status="executing" if issue == "action" else issue))
        elif issue == "plan":
            s.add(RemediationPlan(incident_id=other.id, status="preparing", origin="engine"))
        elif issue == "command":
            s.add(OperatorCommand(incident_id=other.id, status="rolling_back", actor="operator", instruction="rollback"))
        elif issue == "workflow":
            s.add(WorkflowRun(incident_id=other.id, status="running", phase="analysis"))
        elif issue == "reinvestigation":
            s.add(OperatorQuestion(incident_id=other.id, status="reinvestigating", reason_code="test", question_ko="?"))
        elif issue in ("link", "release"):
            s.add(CodeActionLink(incident_id=other.id if issue == "link" else iid, state="requested" if issue == "link"
                                 else "intake_rejected", action_id="action", application_id="app", request={},
                                 request_sha256="0"*64, created_by="ops"))
        elif issue == "remedy":
            s.add(Setting(key="evaluation-remedy:test", value={"incident_id": iid}))
        elif issue == "missing":
            rows.pop(0)
        elif issue == "missing_dependency":
            rows.pop()
        elif issue == "uid":
            rows[0]["uid"] = "different"
        elif issue in ("pvc", "other_storage"):
            rows[-1]["storage"] = issue
        elif issue == "matched":
            rows[0]["state"] = "matched"
        elif issue in ("early", "future"):
            rows[-1]["observed_at"] = (SETTLEMENT if issue == "early" else datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        elif issue == "settlement_too_old":
            s.get(RemediationPlan, pid).updated_at = SETTLEMENT
        elif issue == "missing_identity":
            s.get(RemediationPlan, pid).steps = {"private": [{"type": "hba_rule", "service": "db"}]}
    with pytest.raises(review.ReconciliationError, match=f"^{code}$"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)
    with db.session() as s:
        assert not s.scalar(select(AuditLog.id).where(AuditLog.event == review.EVENT))


def test_review_applies_to_one_incident(history, local, monkeypatch, tmp_path, capsys):
    iid, _, payload = history
    service = coordinator(local[0], monkeypatch)
    with db.session() as s:
        inc = s.get(Incident, iid)
        assert service._busy(s, inc) and service._unknown_target(s, inc)
    path = tmp_path / "absence.json"
    path.write_text(json.dumps(payload))
    monkeypatch.setattr(db, "init_db", lambda *_: None)
    assert evalrun.main(["reconcile-incident-writes", "--incident", str(iid), "--operator", "ops",
                         "--evidence", str(path)]) == 0
    audit_id = json.loads(capsys.readouterr().out.split(evalrun.RESULT_PREFIX)[-1])["audit_id"]
    payload["rows"].reverse()
    assert evalrun.reconcile_incident_writes(iid, "ops", payload) == audit_id
    with db.session() as s:
        assert list(s.scalars(select(AuditLog.id).where(AuditLog.event == review.EVENT))) == [audit_id]
        inc = s.get(Incident, iid)
        assert not service._busy(s, inc) and not service._unknown_target(s, inc)
    candidate_id, pid = code_candidate(local)
    with db.session() as s:
        candidate = s.get(Incident, candidate_id)
        plan = s.get(RemediationPlan, pid)
        args = s, candidate, plan, PlanService._code_defect_facts(s, candidate), "operator"
        assert service.reserve_code_defect(*args, automatic=False) is None
        sibling = Incident(namespace="dev", workload=WORKLOAD, status="closed", fingerprint="sibling")
        s.add(sibling)
        s.flush()
        s.add(RemediationPlan(incident_id=sibling.id, origin="engine", status="question",
                              result={"question_code": "rollback_incomplete"}))
        assert service.reserve_code_defect(*args, automatic=False) == "unknown_write"
        s.get(Action, s.scalar(select(Action.id))).updated_at = datetime.now(timezone.utc)
        assert service._unknown_target(s, candidate)


def test_harness_cannot_submit_review():
    from evaluation.compound.product_cli import Product
    kube = Mock()
    with pytest.raises(ValueError, match="requires an operator"):
        Product(kube).cli("reconcile-incident-writes", "--incident", "1831")
    kube.assert_not_called()
    root = Path(__file__).resolve().parents[2]
    # Both series arms use the guarded Product transport. Core workflows also have no direct entry point.
    for module in ("liveprobe/app/engine.py", "liveprobe/app/remediation_plans.py", "liveprobe/app/workflows.py"):
        source = (root / module).read_text()
        assert "reconcile_incident_writes" not in source and "reconcile-incident-writes" not in source


@pytest.mark.parametrize("pid", [89, 93, 96, 101, 107, 126])
def test_exported_incident(local, monkeypatch, pid):
    source = os.environ.get("CLOSE36_EXPORT")
    if not source:
        pytest.skip("requires the planner's read-only historical export")
    entry, = [e for e in json.loads(Path(source).read_text())["plans"] if e["plan"]["id"] == pid]
    incident, plan, settlement = entry["incident"], entry["plan"], entry["settlement_audit"]
    iid = incident["id"]
    resources = incident["handoff"]["evaluation_reservation"]
    assert len(resources) == 12
    stamp = datetime.fromisoformat(incident["updated_at"])
    assert datetime.fromisoformat(settlement["ts"]) < stamp
    with db.session() as s:
        inc = Incident(id=iid, namespace=incident["namespace"], workload=incident["workload"], fingerprint="replay",
                       status=incident["status"], evaluation_run_id=incident["evaluation_run_id"],
                       handoff={"evaluation_reservation": resources}, created_at=datetime.fromisoformat(incident["created_at"]), updated_at=stamp)
        s.add(inc)
        s.flush()
        s.add(RunControl(incident_id=iid, state="stopping", updated_at=datetime.fromisoformat(settlement["ts"]) - timedelta(microseconds=1)))
        s.add(AuditLog(id=settlement["id"], incident_id=iid, actor="operator", event=evalrun.SETTLEMENT_EVENT,
                       detail=settlement["detail"], ts=datetime.fromisoformat(settlement["ts"])))
        for cmd in entry["commands_of_incident"]:
            s.add(OperatorCommand(id=cmd["id"], incident_id=iid, actor="operator", instruction="offline",
                                  created_at=datetime.fromisoformat(cmd["created_at"]), updated_at=datetime.fromisoformat(cmd["updated_at"]),
                                  **{k: cmd[k] for k in ("status", "plan", "dry_run", "result", "rollback", "verification")}))
        s.flush()
        s.add(RemediationPlan(id=pid, incident_id=iid, created_at=datetime.fromisoformat(plan["created_at"]),
                              updated_at=datetime.fromisoformat(plan["updated_at"]),
                              **{k: plan[k] for k in ("command_id", "origin", "steps", "envelope", "result", "status")}))
        new = Incident(namespace="dev", workload=inc.workload, fingerprint="replay-current", severity_level="NORMAL")
        s.add(new)
        s.flush()
        new_id = new.id
    service = coordinator(local[0], monkeypatch)
    def admission():
        with db.session() as s:
            return service.reserve_code_defect(s, s.get(Incident, new_id), None, {}, "operator", automatic=False)
    step, = plan["steps"]["private"]
    payload = evidence(resources, pid, step["identity"])
    rows = payload["rows"]
    service_row, = [r for r in rows if r.get("kind") == "Service" and r["name"] == "shop-db"]
    rows.append(endpointslices(service_row))
    for row in rows:
        row["observed_at"] = (stamp + timedelta(days=1)).isoformat()
    assert len(rows) == 21
    assert admission() == "unknown_write"
    for index, omitted in enumerate(rows):
        reason = ("node_inventory_coverage_required" if omitted["state"] in ("nodes", "node_runtime_inventory")
                  else "incomplete_object_coverage")
        with pytest.raises(review.ReconciliationError, match=reason):
            evalrun.reconcile_incident_writes(iid, "offline-replay", {"rows": rows[:index] + rows[index+1:]})
        assert admission() == "unknown_write"
    review_id = evalrun.reconcile_incident_writes(iid, "offline-replay", payload)
    with db.session() as s:
        assert s.get(AuditLog, review_id).detail["settlement_id"] == settlement["id"]
    assert admission() == "service_unregistered"  # The local catalog has no shop-stock profile.


def add_command(iid, pid, *, ops, result, rollback=None, phases=None, status="failed"):
    with db.session() as s:
        cmd = OperatorCommand(incident_id=iid, actor="operator", instruction="test", plan={"operations": ops},
                              status=status, result=result, rollback=rollback, updated_at=OLD, created_at=OLD)
        s.add(cmd)
        s.flush()
        plan = s.get(RemediationPlan, pid)
        plan.command_id = cmd.id
        plan.updated_at = OLD + timedelta(seconds=1)
        plan.result = {**plan.result, **(phases or {})}


@pytest.mark.parametrize("kind", ["Deployment", "ReplicaSet", "StatefulSet", "DaemonSet", "Job", "CronJob"])
def test_written_uid_and_its_descendants_are_additional(history, kind):
    iid, pid, payload = history
    target = {"kind": kind, "namespace": "dev", "name": "controller"}
    resource = dict(**target, uid="reserved", fields=["/spec"])
    with db.session() as s:
        inc = s.get(Incident, iid)
        inc.handoff = {"evaluation_reservation": [*RESOURCES, resource]}
        inc.updated_at = OLD + timedelta(seconds=1)
        settled = s.scalar(select(AuditLog))
        base = {**resource, "evidence": "ticket:controller", "matched": True}
        settled.detail = {**settled.detail, "baseline": [*settled.detail["baseline"], base]}
    add_command(iid, pid, ops=[{**target, "op": "patch"}],
                result={"operations": [{"op_index": 0, "after_identity": {"uid": "written"}}]})
    original = payload["rows"][0]
    absent = {**original, **target, "uid": "reserved"}
    descendants = {**absent, "state": "descendants_absent",
                   "owner_chain_absent": ["ReplicaSet", "Pod", "Job", "ControllerRevision"]}
    payload["rows"].extend([absent, descendants])
    with pytest.raises(review.ReconciliationError, match="incomplete_object_coverage"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)
    payload["rows"].append({**absent, "uid": "written"})
    with pytest.raises(review.ReconciliationError, match="incomplete_object_coverage"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)
    payload["rows"].append({**descendants, "uid": "wrong"})
    with pytest.raises(review.ReconciliationError, match="unexpected_object"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)
    payload["rows"][-1]["uid"] = "written"
    assert evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("source", ["precondition", "forward", "rollback", "plan_execution", "plan_rollback",
                                    "plan_reconciliation", "action"])
def test_each_receipt_adds_its_own_uid(history, source):
    iid, pid, payload = history
    target = {"kind": "Service", "namespace": "dev", "name": "db"}
    op = {**target, "op": "patch"}
    forward = {"op_index": 0, "after_identity": {"uid": "svc-1"}}
    extra = {"op_index": 0, "target": {**target, "uid": "different"}}
    rollback = {"operations": [{"op_index": 0, "before_identity": {"uid": "svc-1"}}]}
    phases = {}
    if source == "action":
        with db.session() as s:
            action = s.scalar(select(Action))
            action.after_state = {"applied": {"deleted_pod_uid": "different"}}
            action.updated_at = OLD + timedelta(seconds=1)
        target = {"kind": "Pod", "namespace": "dev", "name": "db-1"}
    else:
        if source == "precondition":
            op["patch"] = [{"op": "test", "path": "/metadata/uid", "value": "different"}]
        elif source == "forward":
            forward["after_identity"] = {"uid": "different"}
        elif source == "rollback":
            rollback["results"] = [extra]
        else:
            phase = source.removeprefix("plan_")
            phases[phase] = {"kubernetes": [extra] if phase == "reconciliation" else {"operations": [extra]}}
        add_command(iid, pid, ops=[op], result={"operations": [forward]}, rollback=rollback, phases=phases)
    with pytest.raises(review.ReconciliationError, match="incomplete_object_coverage"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)
    different = {**payload["rows"][0], **target, "uid": "different"}
    payload["rows"].append(different)
    if source != "action":
        payload["rows"].append(endpointslices(payload["rows"][0]))
        if source != "plan_reconciliation":
            payload["rows"].append(endpointslices(different))
    assert evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("case,reason", [
    ("no_send", None), ("rejected_before_send", None), ("cancelled", "write_uid_unrecorded"),
    ("unknown", "write_uid_unrecorded"), ("second_unbound", "write_uid_unrecorded"),
    ("action_unknown", "write_uid_unrecorded"), ("create", "created_uid_unrecorded"),
    ("recreate", "created_uid_unrecorded"), ("read_after_send", "write_uid_unrecorded")])
def test_uncertain_send_requires_its_own_uid(history, case, reason):
    iid, pid, payload = history
    op = dict(kind="Service", namespace="dev", name="db", op="patch")
    if case == "action_unknown":
        with db.session() as s:
            action = s.scalar(select(Action))
            action.before_snapshot = {}
            action.updated_at = OLD + timedelta(seconds=1)
    else:
        result = {"inflight": 0}
        phases, rollback, ops = {}, {}, [op]
        if case == "no_send":
            result = {"failure": {"op_index": 0, "outcome": "not_sent"}}
        elif case in ("cancelled", "rejected_before_send"):
            result = None
        elif case == "second_unbound":
            ops.append({**op, "name": "other"})
            result = {"operations": [{"op_index": 0, "after_identity": {"uid": "svc-1"}}], "inflight": 1}
        elif case == "create":
            op["op"] = "apply"
            rollback = {"operations": [{"op_index": 0, "created": True}]}
        elif case == "recreate":
            op["op"] = "delete"
            rollback = {"inflight": 0, "operations": [{"op_index": 0, "deleted": True,
                                                       "before_identity": {"uid": "svc-1"}}]}
        elif case == "read_after_send":
            phases = {"reconciliation": {"kubernetes": [{"op_index": 0, "identity": {"uid": "svc-1"}}]}}
        add_command(iid, pid, ops=ops, result=result, rollback=rollback, phases=phases,
                    status="rejected" if case == "rejected_before_send" else case)
    if reason:
        with pytest.raises(review.ReconciliationError, match=reason):
            evalrun.reconcile_incident_writes(iid, "ops", payload)
    else:
        assert evalrun.reconcile_incident_writes(iid, "ops", payload)


def test_prd_link_uses_current_application_state(history, local):
    from app.application.storage import Incident as ApplicationIncident
    iid, _, payload = history
    with db.session() as s:
        other = Incident(namespace="prd", workload="other", fingerprint="prd-general")
        s.add(other)
        s.flush()
        s.add(CodeActionLink(incident_id=other.id, state="linked", application_state="completed",
                             action_id="prd-job", application_id="prd-job", request={}, request_sha256="0"*64,
                             created_by="ops"))
    with local[0].store.transaction() as s:
        s.add(ApplicationIncident(id="prd-job", state="dev_deploy_queued", created_at=1,
                                  document={"environment": "prd", "service": "other", "system": "test", "data": {}}))
    with pytest.raises(review.ReconciliationError, match="dev_work_active"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)


def test_selected_settlement_itself_must_attest_requests_ended(history):
    iid, _, payload = history
    with db.session() as s:
        prior = s.scalar(select(AuditLog))
        s.add(AuditLog(incident_id=iid, actor="ops", event=evalrun.SETTLEMENT_EVENT, ts=SETTLEMENT + timedelta(seconds=1),
                       detail={**prior.detail, "inflight": {"ended": False, "evidence": "ticket:unknown"}}))
    with pytest.raises(review.ReconciliationError, match="operator_settlement_required"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)


def test_new_settlement_postdates_its_own_retirement(local):
    from test_u2_evaluation_remedy import reservation
    iid = reservation(RESOURCES, linked=True, status="awaiting_operator")
    audit_id = evalrun.settle_case(RUN, {"reservation": RUN, "incident_id": iid, "operator": "ops",
        "inflight": {"ended": True, "evidence": "ticket:ended"},
        "baseline": [{**r, "matched": True, "evidence": "ticket:compared"} for r in RESOURCES]})
    with db.session() as s:
        inc = s.get(Incident, iid)
        assert inc.status == "closed"
        assert s.get(AuditLog, audit_id).ts > inc.updated_at


def test_legacy_action_compensation_requires_separate_uid(history):
    iid, _, payload = history
    with db.session() as s:
        action = s.scalar(select(Action))
        action.type, action.target, action.status = "scale_replicas", "dev/Deployment/shop", "rolled_back"
        action.before_snapshot = {"uid": "forward"}
        action.updated_at = OLD + timedelta(seconds=1)
    with pytest.raises(review.ReconciliationError, match="rollback_uid_unrecorded"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)
    with db.session() as s:
        action = s.scalar(select(Action))
        action.params = {"compensation": {"preconditions": {"uid": "inverse"}}}
        action.updated_at = OLD + timedelta(seconds=2)
    for uid in ("forward", "inverse"):
        row = {**payload["rows"][0], "kind": "Deployment", "name": "shop", "uid": uid}
        payload["rows"].extend([row, {**row, "state": "descendants_absent",
            "owner_chain_absent": ["Pod", "ReplicaSet", "Job", "ControllerRevision"]}])
    assert evalrun.reconcile_incident_writes(iid, "ops", payload)


def test_settlement_transaction_can_update_incident_after_audit(history):
    iid, _, payload = history
    with db.session() as s:
        assert s.get(Incident, iid).updated_at > s.scalar(select(AuditLog.ts))
    assert evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("source", ["plan", "action", "command", "workflow"])
def test_write_updated_after_settlement_refuses(history, source):
    iid, pid, payload = history
    updated = SETTLEMENT + timedelta(microseconds=1)
    with db.session() as s:
        if source == "plan":
            s.get(RemediationPlan, pid).updated_at = updated
        elif source == "action":
            s.scalar(select(Action)).updated_at = updated
        elif source == "command":
            s.add(OperatorCommand(incident_id=iid, actor="operator", instruction="test", status="rejected",
                                  created_at=OLD, updated_at=updated))
        else:
            s.add(WorkflowRun(incident_id=iid, status="failed", phase="stopped", created_at=OLD, updated_at=updated))
    with pytest.raises(review.ReconciliationError, match="settlement_predates_records"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)


def later_activity(kind, iid, seq=1):
    stamp = SETTLEMENT + timedelta(milliseconds=1)
    if kind == "audit":
        return AuditLog(incident_id=iid, actor="operator", event="note", ts=stamp)
    if kind == "incident_event":
        return IncidentEvent(incident_id=iid, event="updated", created_at=stamp)
    return RunEvent(incident_id=iid, seq=seq, kind="note", summary="later activity", created_at=stamp)


@pytest.mark.parametrize("kind", ["audit", "incident_event", "run_event"])
def test_sqlite_later_activity_refuses_even_in_settlement_transaction(local, kind):
    with db.session() as s:
        iid, _, payload = seed_history(s)
        s.add(later_activity(kind, iid))
    with pytest.raises(review.ReconciliationError, match="post_settlement_activity"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)


def test_exact_replay_checks_other_later_audits(history):
    iid, _, payload = history
    review_id = evalrun.reconcile_incident_writes(iid, "ops", payload)
    with db.session() as s:
        s.add(later_activity("audit", iid))
    with pytest.raises(review.ReconciliationError, match="post_settlement_activity"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)
    with db.session() as s:
        assert list(s.scalars(select(AuditLog.id).where(AuditLog.event == review.EVENT))) == [review_id]


@needs_db
@pytest.mark.parametrize("kind", ["audit", "incident_event", "run_event"])
def test_postgres_activity_uses_settlement_xmin(db_url, kind):
    with db.session() as s:
        iid, _, payload = seed_history(s)
        s.add(later_activity(kind, iid))
    review_id = evalrun.reconcile_incident_writes(iid, "ops", payload)
    assert evalrun.reconcile_incident_writes(iid, "ops", payload) == review_id
    with db.session() as s:
        s.add(later_activity(kind, iid, seq=2))
    with pytest.raises(review.ReconciliationError, match="post_settlement_activity"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("early_kind", ["Deployment", "ReplicaSet"])
def test_inventory_follows_every_possible_controller_ancestor(early_kind):
    resources = [dict(kind=kind, namespace="dev", name="app", uid=kind) for kind in ("Deployment", "ReplicaSet")]
    rows = []
    for resource in resources:
        absent = {**resource, "state": "absent", "observed_at": OBSERVED.isoformat(), "evidence": "artifact:test/uid"}
        rows.extend([absent, {**absent, "state": "descendants_absent", "owner_chain_absent": list(review.DESCENDANTS)}])
    # ReplicaSet was already absent, but its Deployment could still replace it before the inventory.
    rows[2]["observed_at"] = (OBSERVED - timedelta(minutes=2)).isoformat()
    inventory = next(r for r in rows if r["kind"] == early_kind and r["state"] == "descendants_absent")
    inventory["observed_at"] = (OBSERVED - timedelta(minutes=1)).isoformat()
    expected = {(*(r[k] for k in review.IDENTITY), None, None, r["state"]) for r in rows}
    rows.extend(cluster_rows("test-k3s"))
    with pytest.raises(review.ReconciliationError, match="descendant_inventory_predates_controller"):
        review._rows(expected, {"rows": rows}, SETTLEMENT, OBSERVED)
    inventory["observed_at"] = OBSERVED.isoformat()
    assert len(review._rows(expected, {"rows": rows[::-1]}, SETTLEMENT, OBSERVED)) == 6


@pytest.mark.parametrize("positive", [
    {"ok": True}, {"verified": True}, {"recreated": True}, {"after_identity": {"uid": "svc-1"}}])
@pytest.mark.parametrize("split", [False, True])
def test_indexed_no_send_conflicts_with_rollback_response(history, positive, split):
    iid, pid, payload = history
    op = dict(kind="Service", namespace="dev", name="db", op="patch")
    failure = {"op_index": 0, "outcome": "not_sent"}
    rollback = {"failure": failure} if split else {"results": [{**failure, **positive}]}
    phases = {"rollback": {"kubernetes": {"operations": [{"op_index": 0, **positive}]}}} if split else {}
    add_command(iid, pid, ops=[op], result={"operations": [{"op_index": 0, "after_identity": {"uid": "svc-1"}}]},
                rollback=rollback, phases=phases, status="failed" if split else "rolled_back")
    with pytest.raises(review.ReconciliationError, match="conflicting_write_receipts"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("case,reason", [
    ("other_response", None), ("other_inflight", "created_uid_unrecorded"),
    ("unindexed", "unbound_operation_index"), ("outside_failure", "conflicting_write_receipts")])
def test_no_send_only_excuses_its_indexed_failure(history, case, reason):
    iid, pid, payload = history
    op = dict(kind="Service", namespace="dev", name="db", op="apply")
    ops = [op, {**op, "name": "other"}]
    result = {"failure": {"op_index": 1, "outcome": "not_sent"},
              "operations": [{"op_index": 0, "after_identity": {"uid": "svc-1"}}]}
    if case == "unindexed":
        del result["failure"]["op_index"]
    elif case == "other_inflight":
        result.update(inflight=0, operations=[])
    elif case == "outside_failure":
        result["operations"].append(result.pop("failure"))
    add_command(iid, pid, ops=ops, result=result)
    if not reason:
        payload["rows"].append(endpointslices(payload["rows"][0]))
    if reason:
        with pytest.raises(review.ReconciliationError, match=reason):
            evalrun.reconcile_incident_writes(iid, "ops", payload)
    else:
        assert evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("direction", ["execution", "rollback"])
@pytest.mark.parametrize("lost", [False, True])
def test_restart_get_only_adds_coverage_for_created_uid(history, direction, lost):
    iid, pid, payload = history
    inverse = direction == "rollback"
    op = dict(kind="Service", namespace="dev", name="db", op="delete" if inverse else "apply")
    attempt = {"op_index": 0, "after_identity": {"uid": "svc-1"}}
    rollback = {"operations": [{"op_index": 0, "deleted": inverse, "created": not inverse,
                                "before_identity": {"uid": "svc-1"} if inverse else None}]}
    result = {}
    section = rollback if inverse else result
    if lost:
        section["inflight"] = 0
    else:
        section["results" if inverse else "operations"] = [attempt]
    phases = {"reconciliation": {"kubernetes": [{"op_index": 0, "phase": direction, "observed": True,
                                                 "identity": {"uid": "replacement"}}]}}
    add_command(iid, pid, ops=[op], result=result, rollback=rollback, phases=phases)
    if not lost:
        payload["rows"].append(endpointslices(payload["rows"][0]))
        with pytest.raises(review.ReconciliationError, match="incomplete_object_coverage"):
            evalrun.reconcile_incident_writes(iid, "ops", payload)
    payload["rows"].append({**payload["rows"][0], "uid": "replacement"})
    if lost:
        with pytest.raises(review.ReconciliationError, match="created_uid_unrecorded"):
            evalrun.reconcile_incident_writes(iid, "ops", payload)
    else:
        assert evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("phase", ["execution", "rollback", "restore"])
@pytest.mark.parametrize("change", [None, "uid", "pod", "container", "path", "missing_uid", "backup"])
def test_dependency_checkpoint_matches_pinned_location(history, phase, change):
    iid, pid, payload = history
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        step = plan.steps["private"][0]
        checkpoint = {"state": "intent", "identity": dict(step["identity"]), "planned_backup": step["planned_backup"]}
        if change == "missing_uid":
            del checkpoint["identity"]["uid"]
        elif change == "backup":
            checkpoint["planned_backup"] = "/different/backup"
        elif change:
            checkpoint["identity"][change] = "different"
        binding = {"index": 0, "step": "hba_rule", "target": "db"}
        receipt = {**binding, "restore": checkpoint} if phase == "restore" else {**binding, **checkpoint}
        section = "execution" if phase == "restore" else phase
        plan.result = {**plan.result, section: {"dependency": [receipt]}}
        plan.updated_at = OLD + timedelta(seconds=1)
    if change:
        with pytest.raises(review.ReconciliationError, match="dependency_identity_unavailable"):
            evalrun.reconcile_incident_writes(iid, "ops", payload)
    else:
        assert evalrun.reconcile_incident_writes(iid, "ops", payload)


def test_postgresql_review_takes_row_nowait_before_table_nowait():
    session = Mock()
    session.get_bind.return_value.dialect.name = "postgresql"
    review._lock_incident_for_review(session, 1831)
    assert [call[0] for call in session.method_calls] == ["get", "get_bind", "execute"]
    session.get.assert_called_once_with(Incident, 1831, populate_existing=True, with_for_update={"nowait": True})
    statement = str(session.execute.call_args.args[0])
    assert statement.startswith("LOCK TABLE ") and statement.endswith("NOWAIT") and "run_events" in statement


@needs_db
@pytest.mark.parametrize("held", ["incident", "run_events"])
def test_pg_lock_contention_preserves_runlog(db_url, held):
    from sqlalchemy import event, text
    from app import runlog

    with db.session() as s:
        iid, _, payload = seed_history(s)

    def try_review():
        with pytest.raises(review.ReconciliationError, match="reconciliation_lock_busy_retry"):
            with db.session() as contender:
                contender.execute(text("SET LOCAL lock_timeout = '1s'"))
                review.reconcile(contender, iid, "ops", payload)

    if held == "incident":
        # Interleave at the real emitter's row lock, before it allocates a sequence and inserts its event.
        attempts = []
        def on_lock(conn, cursor, statement, parameters, context, executemany):
            if not attempts and "FOR UPDATE" in statement and "FROM incidents" in statement:
                attempts.append(True)
                try_review()
        engine = db.engine()
        event.listen(engine, "after_cursor_execute", on_lock)
        try:
            assert runlog.emit(iid, "note", "writer retained") == 1
        finally:
            event.remove(engine, "after_cursor_execute", on_lock)
        assert attempts
    else:
        with db.session() as writer:
            writer.execute(text("LOCK TABLE run_events IN ROW EXCLUSIVE MODE"))
            try_review()
        assert runlog.emit(iid, "note", "writer retained") == 1
    with db.session() as s:
        assert s.scalar(select(RunEvent.summary).where(RunEvent.incident_id == iid)) == "writer retained"
        assert not s.scalar(select(AuditLog.id).where(AuditLog.event == review.EVENT))


def test_lock_refusal_rolls_back_without_audit(history, monkeypatch):
    from sqlalchemy.exc import OperationalError
    iid, _, payload = history

    def busy(s, incident_id):
        error = RuntimeError("row already locked")
        error.sqlstate = "55P03"
        raise OperationalError("SELECT FOR UPDATE NOWAIT", {}, error)

    monkeypatch.setattr(review, "_lock_incident_for_review", busy)
    with pytest.raises(review.ReconciliationError, match="reconciliation_lock_busy_retry"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)
    with db.session() as s:
        assert not s.scalar(select(AuditLog.id).where(AuditLog.event == review.EVENT))


@pytest.mark.parametrize("old_scope,blocker", [
    ("evaluation_incident_absence_v3", None), (review.SCOPE, None),
    ("evaluation_incident_absence_v3", "later_note"), (review.SCOPE, "other_reservation"),
    (review.SCOPE, "other_settlement"), (review.SCOPE, "missing_settlement"),
    (review.SCOPE, "unknown_revision")])
def test_operator_supersedes_only_matching_legacy_reviews(local, monkeypatch, tmp_path, capsys, old_scope, blocker):
    from test_u2_evaluation_remedy import reservation

    resources = [RESOURCES[1]]
    iid = reservation(resources, linked=True, status="awaiting_operator")
    with db.session() as s:
        s.add(Action(incident_id=iid, type="pod_delete", policy_mode="approval", target="dev/Pod/db-1",
                     status="executing", before_snapshot={"pod": {"uid": "pod-1"}}, after_state={"write_outcome": "unknown"}))

    monkeypatch.setattr(db, "init_db", lambda *_: None)  # Use the disposable store for both CLI commands.
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps({"incident_id": iid, "reservation": RUN, "operator": "ops",
        "inflight": {"ended": True, "evidence": "artifact:test/ended"},
        "baseline": [{**resources[0], "matched": True, "evidence": "artifact:test/baseline"}]}))
    assert evalrun.main(["settle", "--case", RUN, "--evidence", str(path)]) == 0
    settlement_id = json.loads(capsys.readouterr().out.split(evalrun.RESULT_PREFIX)[-1])["audit_id"]
    with db.session() as s:
        assert s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN) is None
        pod_absence = {"kind": "Pod", "namespace": "dev", "name": "db-1", "uid": "pod-1", "state": "absent",
                       "observed_at": datetime.now(timezone.utc).isoformat(), "evidence": "artifact:test/pod"}
        detail = {"scope": old_scope, "reservation": RUN, "settlement_id": settlement_id, "rows": [pod_absence]}
        if blocker == "other_reservation":
            detail["reservation"] = RUN + "-other"
        elif blocker == "other_settlement":
            detail["settlement_id"] += 1
        elif blocker == "missing_settlement":
            del detail["settlement_id"]
        elif blocker == "unknown_revision":
            detail["inventory_revision"] = 2
        legacy_id = db.audit(s, "previous-operator", review.EVENT, iid, **detail).id
        if blocker == "later_note":
            db.audit(s, "operator", "note", iid)
    service = coordinator(local[0], monkeypatch)
    with db.session() as s:
        assert service._unknown_target(s, s.get(Incident, iid))
    rows = [pod_absence, *cluster_rows("test-k3s")]
    observed = datetime.now(timezone.utc).isoformat()
    path.write_text(json.dumps({"rows": [{**row, "observed_at": observed} for row in rows]}))
    args = ["reconcile-incident-writes", "--incident", str(iid), "--operator", "ops", "--evidence", str(path)]
    assert evalrun.main(args) == (1 if blocker else 0)
    response = json.loads(capsys.readouterr().out.split(evalrun.RESULT_PREFIX)[-1])
    with db.session() as s:
        assert list(s.scalars(select(AuditLog.id).where(AuditLog.event == evalrun.SETTLEMENT_EVENT))) == [settlement_id]
        assert s.get(AuditLog, legacy_id).detail == detail
        if blocker:
            assert response == {"error": "post_settlement_activity"}
            assert list(s.scalars(select(AuditLog.id).where(AuditLog.event == review.EVENT))) == [legacy_id]
            assert service._unknown_target(s, s.get(Incident, iid))
            return
        granted = s.get(AuditLog, response["audit_id"])
        assert granted.detail["supersedes"] == [legacy_id] and granted.detail["settlement_id"] == settlement_id
        assert not service._unknown_target(s, s.get(Incident, iid))
    assert evalrun.main(args) == 0
    assert json.loads(capsys.readouterr().out.split(evalrun.RESULT_PREFIX)[-1]) == response
    with db.session() as s:
        db.audit(s, "later-operator", review.EVENT, iid, **detail)
    assert evalrun.main(args) == 1
    assert json.loads(capsys.readouterr().out.split(evalrun.RESULT_PREFIX)[-1]) == {"error": "post_settlement_activity"}


@pytest.mark.parametrize("issue,reason", [
    ("missing", "incomplete_object_coverage"), ("early", "observation_predates_object_absence"),
    ("old_owner", "endpointslice_coverage_required"), ("orphan", "endpointslice_coverage_required"),
    ("wrong_uid", "unexpected_object"), ("complete", None)])
def test_deleted_service_requires_endpointslice_inventory(history, issue, reason):
    iid, pid, payload = history
    op = dict(kind="Service", namespace="dev", name="db", op="delete")
    add_command(iid, pid, ops=[op], result={"operations": [{"op_index": 0, "verified": True, "after_identity": None}]},
                rollback={"operations": [{"op_index": 0, "deleted": True, "before_identity": {"uid": "svc-1"}}]},
                status="succeeded")
    row = endpointslices(payload["rows"][0])
    if issue == "early":
        row["observed_at"] = (OBSERVED - timedelta(seconds=1)).isoformat()
    elif issue == "old_owner":
        row["old_owner_absent"] = False
    elif issue == "orphan":
        row["label_without_current_owner_absent"] = False
    elif issue == "wrong_uid":
        row["uid"] = "replacement"
    if issue != "missing":
        payload["rows"].insert(0, row)
    if reason:
        with pytest.raises(review.ReconciliationError, match=reason):
            evalrun.reconcile_incident_writes(iid, "ops", payload)
    else:
        assert evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("issue,reason", [
    ("missing", "incomplete_object_coverage"), ("early", "observation_predates_object_absence"),
    ("before_storage_observation", "observation_predates_object_absence"),
    ("wrong_uid", "unexpected_object"), ("node", "runtime_coverage_required"),
    ("sandbox", "runtime_coverage_required"), ("container", "runtime_coverage_required")])
def test_force_deleted_hba_pod_requires_runtime_inventory(history, issue, reason):
    iid, _, payload = history
    row, = [r for r in payload["rows"] if r["state"] == "runtime_absent"]
    if issue == "missing":
        payload["rows"].remove(row)
    elif issue == "early":
        row["observed_at"] = (OBSERVED - timedelta(seconds=1)).isoformat()
    elif issue == "wrong_uid":
        row["uid"] = "replacement"
    elif issue == "before_storage_observation":
        storage, = [r for r in payload["rows"] if r.get("storage")]
        storage["observed_at"] = (OBSERVED + timedelta(seconds=1)).isoformat()
    elif issue == "node":
        del row["node"]
    elif issue == "sandbox":
        row["sandboxes_absent"] = False
    else:
        row["containers_absent"] = False
    with pytest.raises(review.ReconciliationError, match=reason):
        evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("shape", ["writer", "old", "missing_backup"])
def test_interrupted_hba_restore_reconciles_from_writer_checkpoint(history, monkeypatch, shape):
    iid, pid, payload = history
    service = PlanService(None, None, None, None)
    owner = f"eval:{RUN}:driver"
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        plan.status, plan.claimed_by = "executing", owner
        plan.claimed_until = datetime.now(timezone.utc) + timedelta(minutes=1)
        steps = plan.steps["private"]
    receipt = {"index": 0, "step": "hba_rule", "target": "db", "outcome": "applied", "ok": True}
    results = {"dependency": [receipt], "kubernetes": None}

    class Interrupted(Exception):
        pass

    def interrupt_after_commit():
        assert service._save_execution(pid, owner, results)
        raise Interrupted

    send = Mock(side_effect=AssertionError("unexpected restore dispatch"))
    monkeypatch.setattr(service, "_send_hba", send)
    with pytest.raises(Interrupted):
        service._rollback(pid, None, steps, results["dependency"], owner, checkpoint=interrupt_after_commit)
    send.assert_not_called()
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        saved = plan.result["execution"]["dependency"][0]
        intent = saved["restore"]
        assert intent["state"] == "intent" and intent["planned_backup"] == steps[0]["planned_backup"]
        assert all(intent["identity"][k] == steps[0]["identity"][k] for k in ("namespace", "pod", "uid", "container", "path"))
        if shape != "writer":
            restore = {"state": "intent"} if shape == "old" else {k: v for k, v in intent.items() if k != "planned_backup"}
            plan.result = {"execution": {**results, "dependency": [{**saved, "restore": restore}]}}
        plan.status, plan.claimed_by, plan.claimed_until = "interrupted", None, None
        s.flush()
        baseline = s.scalar(select(AuditLog))
        s.add(AuditLog(incident_id=iid, actor="operator", event=evalrun.SETTLEMENT_EVENT, detail=baseline.detail))
    observed = datetime.now(timezone.utc).isoformat()
    for row in payload["rows"]:
        row["observed_at"] = observed
    if shape == "writer":
        assert evalrun.reconcile_incident_writes(iid, "ops", payload)
    else:
        with pytest.raises(review.ReconciliationError, match="dependency_identity_unavailable"):
            evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.mark.parametrize("issue,reason", [
    ("no_list", "node_inventory_coverage_required"), ("no_inventory", "node_inventory_coverage_required"),
    ("unlisted", "node_inventory_coverage_required"), ("incomplete", "invalid_node_list"),
    ("empty", "invalid_node_list"), ("duplicate_name", "invalid_node_list"),
    ("duplicate_list", "invalid_node_list"), ("duplicate_inventory", "invalid_node_inventory"),
    ("unmatched_runtime_uid", "invalid_node_inventory"), ("early", "node_inventory_predates_observation"),
    ("before_list", "node_inventory_predates_observation"), ("complete", None)])
def test_every_listed_node_requires_a_current_runtime_inventory(history, issue, reason):
    iid, _, payload = history
    rows = [r for r in payload["rows"] if r["state"] not in ("nodes", "node_runtime_inventory")]
    census, first, second = cluster_rows("test-k3s", "worker-2")
    rows.extend([second, first, census])
    if issue == "no_list":
        rows.remove(census)
    elif issue == "no_inventory":
        rows.remove(second)
    elif issue == "unlisted":
        second["node"] = "other"
    elif issue == "incomplete":
        census["complete"] = False
    elif issue == "empty":
        census["nodes"] = []
    elif issue == "duplicate_name":
        census["nodes"].append("worker-2")
    elif issue == "duplicate_list":
        rows.append(census)
    elif issue == "duplicate_inventory":
        rows.append(second)
    elif issue == "unmatched_runtime_uid":
        second["runtime_subset_of_api"] = False
    elif issue == "early":
        # The old HBA Pod is absent in the API, but the per-Pod runtime observation is later.
        next(r for r in rows if r["state"] == "runtime_absent")["observed_at"] = (OBSERVED + timedelta(seconds=1)).isoformat()
    elif issue == "before_list":
        census["observed_at"] = (OBSERVED + timedelta(seconds=1)).isoformat()
    if reason:
        with pytest.raises(review.ReconciliationError, match=reason):
            evalrun.reconcile_incident_writes(iid, "ops", {"rows": rows})
        with db.session() as s:
            assert s.scalar(select(AuditLog.id).where(AuditLog.event == review.EVENT)) is None
    else:
        audit_id = evalrun.reconcile_incident_writes(iid, "ops", {"rows": rows})
        census["nodes"].reverse()
        assert evalrun.reconcile_incident_writes(iid, "ops", {"rows": rows[::-1]}) == audit_id


@pytest.mark.parametrize("kind", ["ConfigMap", "Secret"])
@pytest.mark.parametrize("issue,reason", [
    ("missing", "incomplete_object_coverage"), ("early", "observation_predates_object_absence"),
    ("referenced", "consumer_coverage_required"), ("wrong_namespace", "unexpected_object"),
    ("invalid_count", "consumer_coverage_required"), ("complete", None), ("no_send", None)])
def test_written_configuration_requires_pod_consumer_check(history, kind, issue, reason):
    iid, pid, payload = history
    obj = {**payload["rows"][0], "kind": kind, "name": "settings", "uid": "settings-1"}
    op = {"kind": kind, "namespace": "dev", "name": "settings", "op": "patch"}
    result = ({"failure": {"op_index": 0, "outcome": "not_sent"}} if issue == "no_send"
              else {"operations": [{"op_index": 0, "after_identity": {"uid": obj["uid"]}}]})
    add_command(iid, pid, ops=[op], result=result,
                rollback={"operations": [{"op_index": 0, "before_identity": {"uid": obj["uid"]}}]})
    payload["rows"].append(obj)
    check = {**obj, "state": "consumers_checked", "pods_examined": 7,
             "references_absent": ["env", "envFrom", "volumes", "projected"]}
    if issue == "early":
        check["observed_at"] = (OBSERVED - timedelta(seconds=1)).isoformat()
    elif issue == "referenced":
        check["references_absent"].remove("projected")
    elif issue == "wrong_namespace":
        check["namespace"] = "other"
    elif issue == "invalid_count":
        check["pods_examined"] = -1
    if issue not in ("missing", "no_send"):
        payload["rows"].append(check)
    if reason:
        with pytest.raises(review.ReconciliationError, match=reason):
            evalrun.reconcile_incident_writes(iid, "ops", payload)
    else:
        assert evalrun.reconcile_incident_writes(iid, "ops", payload)


def test_configmap_action_requires_consumer_check(history):
    iid, _, payload = history
    with db.session() as s:
        act = s.scalar(select(Action))
        act.type, act.target, act.status = "configmap_restore", "dev/ConfigMap/settings", "succeeded"
        act.params = {"workload": "api"}
        act.before_snapshot = {"configmap": {"uid": "cm-1"}, "deployment": {"uid": "app-1"}}
        act.updated_at = OLD + timedelta(seconds=1)
    cm = {**payload["rows"][0], "kind": "ConfigMap", "name": "settings", "uid": "cm-1"}
    deploy = {**cm, "kind": "Deployment", "name": "api", "uid": "app-1"}
    payload["rows"].extend([cm, deploy, {**deploy, "state": "descendants_absent",
                                         "owner_chain_absent": list(review.DESCENDANTS)}])
    with pytest.raises(review.ReconciliationError, match="incomplete_object_coverage"):
        evalrun.reconcile_incident_writes(iid, "ops", payload)
    payload["rows"].append({**cm, "state": "consumers_checked", "pods_examined": 0,
                            "references_absent": ["volumes", "env", "projected", "envFrom"]})
    assert evalrun.reconcile_incident_writes(iid, "ops", payload)


@pytest.fixture
def jq_project():
    jq = shutil.which("jq")
    if jq is None:
        pytest.skip("Runbook evidence projection tests require jq on PATH")
    script = Path(__file__).resolve().parents[2] / "scripts/reconciliation-evidence.jq"

    def project(view, data, *args, check=True):
        return subprocess.run([jq, "-ce", "--arg", "view", view, *args, "-f", script],
                              input=json.dumps(data), text=True, capture_output=True, check=check)

    return project


def test_runbook_projects_identities_and_references_without_env_values(jq_project):
    marker = "private-inline-fixture-value"
    container = {"name": "db", "env": [{"name": "POSTGRES_PASSWORD", "value": marker},
                 {"name": "DB", "valueFrom": {"secretKeyRef": {"name": "db-auth", "key": "internal-key"}}}]}
    pod = {"kind": "Pod", "metadata": {"namespace": "dev", "name": "db-1", "uid": "pod-1",
           "annotations": {"last-applied": marker}},
           "spec": {"nodeName": "test-k3s", "containers": [container],
                    "initContainers": [{"envFrom": [{"configMapRef": {"name": "init-config"}}]}],
                    "ephemeralContainers": [{"env": [{"valueFrom": {"configMapKeyRef": {"name": "debug-config"}}}]}],
                    "volumes": [{"secret": {"secretName": "volume-secret"}}, {"configMap": {"name": "cfg"}},
                                {"projected": {"sources": [{"secret": {"name": "proj-secret"}},
                                                           {"configMap": {"name": "proj-config"}}]}}]}}
    def project(view):
        result = jq_project(view, {"items": [pod]})
        for excluded in (marker, "POSTGRES_PASSWORD", "internal-key"):
            assert excluded not in result.stdout and excluded not in result.stderr
        return json.loads(result.stdout)

    assert project("api-pods") == [{"uid": "pod-1", "node": "test-k3s"}]
    assert project("descendants") == [{"kind": "Pod", "name": "db-1", "uid": "pod-1", "owners": []}]
    record, = project("consumers")
    refs = record.pop("references")
    assert record == {"namespace": "dev", "name": "db-1", "uid": "pod-1"}
    assert all(set(ref) == {"via", "kind", "name"} for ref in refs)
    assert {(r["via"], r["kind"], r["name"]) for r in refs} == {
        ("env", "Secret", "db-auth"), ("env", "ConfigMap", "debug-config"), ("envFrom", "ConfigMap", "init-config"),
        ("volumes", "Secret", "volume-secret"), ("volumes", "ConfigMap", "cfg"),
        ("projected", "Secret", "proj-secret"), ("projected", "ConfigMap", "proj-config")}


@pytest.mark.parametrize("sandbox_id,label,expected", [
    ("sb-1", None, "pod-1"), ("sb-1", "pod-1", "pod-1"), ("sb-2", "pod-2", "pod-2"),
    ("sb-1", "pod-2", None), ("sb-2", None, None),
])
def test_cri_container_uid_uses_sandbox_binding(jq_project, tmp_path, sandbox_id, label, expected):
    extra = {"env": [{"name": "PRIVATE", "value": "private-fixture-value"}]}
    sandbox = {"id": "sb-1", "metadata": {"uid": "pod-1"}, **extra}
    projected = jq_project("sandboxes", {"items": [sandbox]})
    assert json.loads(projected.stdout) == [{"sandbox_id": "sb-1", "uid": "pod-1"}]
    bindings = tmp_path / "sandboxes.json"
    bindings.write_text(projected.stdout)
    container = {"podSandboxId": sandbox_id, **extra}
    if label is not None:
        container["labels"] = {"io.kubernetes.pod.uid": label}
    result = jq_project("containers", {"containers": [container]}, "--slurpfile", "sandboxes", bindings, check=False)
    assert "private-fixture-value" not in result.stdout + result.stderr + projected.stderr
    if expected is None:
        assert result.returncode != 0 and not result.stdout
        assert ("conflicting Pod UIDs" if label else "missing object identity") in result.stderr
    else:
        assert result.returncode == 0
        assert json.loads(result.stdout) == [{"sandbox_id": sandbox_id, "uid": expected}]
