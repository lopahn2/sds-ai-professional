from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, remediation_plans as rp
from app.config import AppConfig
from app.main import ControlIn, control
from app.models import AuditLog, Incident, IncidentEvent, RemediationPlan, RunEvent, WorkflowRun
from test_rr_a1_execution import offline_store, prepared, seed, service_with_kube

pytestmark = pytest.mark.autonomy


class ProcessExited(BaseException):
    """Crash the worker between two durable commits."""


@pytest.mark.parametrize("boundary", ["unverified_apply", "partial_apply", "unverified_rollback"])
def test_restart_observes_partial_and_unverified_command_receipts_without_replay(offline_store, monkeypatch, boundary):
    seed()
    service, kube = service_with_kube("first", "second")
    pid, cid, digest, _ = prepared(service, names=("first", "second"))
    assert service.approve(pid, digest, "operator")["status"] == "approved"
    get, mutate, rollback = kube.get, kube.mutate, service._rollback
    lose_next_read = False
    observing = []

    def write(op, before, after, *, dry_run=False):
        nonlocal lose_next_read
        if op["name"] == "second" and dry_run:
            raise RuntimeError("second operation refused")
        value = mutate(op, before, after, dry_run=dry_run)
        if not dry_run and (boundary == "unverified_apply" or
                            boundary == "unverified_rollback" and after["data"]["mode"] == "old"):
            lose_next_read = True
        return value

    def read(op):
        nonlocal lose_next_read
        if lose_next_read:
            lose_next_read = False
            raise TimeoutError("verification GET response lost")
        return get(op)

    def process_exit(*args, **kwargs):
        if boundary == "unverified_rollback":
            assert rollback(*args, **kwargs)["ok"] is False
        raise ProcessExited()

    monkeypatch.setattr(kube, "get", read)
    monkeypatch.setattr(kube, "mutate", write)
    monkeypatch.setattr(service, "_rollback", process_exit)
    with pytest.raises(ProcessExited):
        service.run(pid)
    row = service.commands.get(cid)
    assert row["status"] == "failed"
    assert row["result"]["inflight"] is None
    assert row["result"]["operations"][0]["verified"] is (boundary != "unverified_apply")
    if boundary == "unverified_rollback":
        assert row["rollback"]["inflight"] is None
        assert [(r["op_index"], r["ok"]) for r in row["rollback"]["results"]] == [(0, False)]

    def observe(op):
        observing.append(op["name"])
        return get(op)

    monkeypatch.setattr(kube, "get", observe)
    monkeypatch.setattr(kube, "mutate", lambda *_a, **_k: pytest.fail("replayed a request after restart"))
    restarted = rp.PlanService(service.cfg, None, service.commands, service.engine)
    assert restarted.recover_after_restart() == [pid]
    assert restarted.tick() == 0
    assert observing == ["first"]
    listed = rp.listing(1)
    assert [p["status"] for p in listed["plans"]] == ["interrupted"]
    assert [q["reason_code"] for q in listed["questions"]] == ["rollback_incomplete"]
    receipt, = listed["plans"][0]["result"]["reconciliation"]["kubernetes"]
    assert receipt["status"] == "unknown" and receipt["observed"] is True
    assert receipt["op_index"] == 0 and receipt["identity"]["uid"]
    assert receipt["phase"] == ("rollback" if boundary == "unverified_rollback" else "execution")


def test_expired_evaluation_claim_committed_in_planning_cannot_be_taken_over(offline_store, monkeypatch):
    seed(evaluation_id="round-a")
    svc, kube = service_with_kube("first")
    with db.session() as s:
        plan = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        plan.plan_sha256 = digest = rp.sha({"synthetic": "scope"})
        pid = plan.id
    expired_owner, new_owner = "eval:round-a:retired", "eval:round-a:new"

    def crash_after_claim(plan_id):
        with db.session() as s:
            p = s.get(RemediationPlan, plan_id)
            assert (p.status, p.claimed_by) == ("planning", expired_owner)
        raise ProcessExited()

    monkeypatch.setattr(svc, "prepare", crash_after_claim)
    with pytest.raises(ProcessExited):
        svc.tick({1}, expired_owner)
    new = rp.PlanService(svc.cfg, None, svc.commands, svc.engine)
    assert new.recover_after_restart({1}, new_owner) == []
    with db.session() as s:
        s.get(RemediationPlan, pid).claimed_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    monkeypatch.setattr(new, "prepare", lambda *_: pytest.fail("new driver took over preparing"))
    assert new.recover_after_restart({1}, new_owner) == [pid]
    assert new.tick({1}, new_owner) == 0
    context = new._driver.set(new_owner)
    try:
        with pytest.raises(rp.PlanError, match="plan_not_approvable"):
            new.approve(pid, digest, "evaluation-auto", auto=True)
        new.run(pid, new_owner)
    finally:
        new._driver.reset(context)
    assert kube.calls == []
    report = rp.listing(1)
    # Closing-56: the claim lapsed before any change started, so recovery records a planner failure.
    assert [p["status"] for p in report["plans"]] == ["question"]
    assert [q["reason_code"] for q in report["questions"]] == ["planner_failed"]


def test_stop_awaiting_approval_finalizes_after_child_cancel(offline_store):
    seed()
    svc, kube = service_with_kube("first")
    pid, cid, _, _ = prepared(svc)
    with db.session() as s:
        s.add(WorkflowRun(incident_id=1, status="running", phase="awaiting_operator", snapshot={}))
    assert control(1, ControlIn(action="stop"), user="operator") == {"state": "stopping"}
    with db.session() as s:
        assert s.get(Incident, 1).status == "awaiting_operator"
    kube.calls.clear()
    svc.tick()
    svc.tick()
    assert kube.calls == []
    assert svc.commands.get(cid)["status"] == "cancelled"
    with db.session() as s:
        inc = s.get(Incident, 1)
        assert (inc.status, inc.status_reason) == ("handed_off", "stopped")
        assert s.get(RemediationPlan, pid).status == "withdrawn"
        assert (s.scalar(select(WorkflowRun)).status, s.scalar(select(WorkflowRun)).phase) == ("failed", "stopped")
        assert [r.detail["outcome"] for r in s.scalars(select(RunEvent).where(RunEvent.kind == "completed"))] == ["stopped"]
        assert len(list(s.scalars(select(IncidentEvent).where(IncidentEvent.event == "handed_off")))) == 1
        assert len(list(s.scalars(select(AuditLog).where(AuditLog.event == "incident_stopped")))) == 1


@pytest.mark.parametrize("identity", ["missing_uid", "wrong_namespace", "legacy", "bound"])
def test_dependency_recovery_projects_read_only_state_when_identity_is_pinned(offline_store, monkeypatch, identity):
    seed()
    cfg = AppConfig(autonomy={"dependency_services": [
        {"name": "trade-db", "namespace": "liveprobe-data", "pod_selector": {"app": "trade-db"}}]})
    svc = rp.PlanService(cfg, None, None, None)
    private = {"type": "sql_config", "service": "trade-db", "parameter": "log_min_duration_statement",
               "pod": "trade-db-0", "pod_uid": "recorded-uid"}
    if identity == "missing_uid":
        private.pop("pod_uid")
    elif identity == "wrong_namespace":
        private["namespace"] = "other-data"
    elif identity == "bound":
        private, _ = svc.bind_dependency(private, private)
    with db.session() as s:
        p = rp.request(s, s.get(Incident, 1), reason="upgrade_reconciliation", origin="engine")
        p.status, p.steps = "interrupted", {"private": [private]}
        pid = p.id
    observed = []

    def observe(step):
        observed.append(step)
        if identity == "legacy":
            assert step["identity"] == {"namespace": "liveprobe-data", "pod": "trade-db-0",
                                       "uid": "recorded-uid", "container": "postgres",
                                       "parameter": "log_min_duration_statement"}
            assert step["after"] == {}
        return {"outcome": "unknown", "error": "config_outcome_unconfirmed",
                "evidence": {"state": {"effective": "25", "pending_restart": True,
                                       "raw": "synthetic raw file contents"}, "file": "synthetic raw file contents"}}

    monkeypatch.setattr(svc, "_dependency", lambda _: SimpleNamespace(
        observe=observe, execute=lambda *_: pytest.fail("recovery tried to execute"),
        rollback=lambda *_: pytest.fail("recovery tried to compensate")))
    assert svc.recover_after_restart() == [pid]
    assert svc.tick() == 0
    report = rp.listing(1)
    assert [p["status"] for p in report["plans"]] == ["interrupted"]
    assert [q["reason_code"] for q in report["questions"]] == ["rollback_incomplete"]
    receipt, = report["plans"][0]["result"]["reconciliation"]["dependency"]
    assert receipt["index"] == 0
    observation = receipt["observation"]
    if identity in {"legacy", "bound"}:
        assert len(observed) == 1
        assert observation == {"observed": True, "outcome": "unknown", "code": "config_outcome_unconfirmed",
                               "evidence": {"state": {"effective": "25", "pending_restart": True}}}
    else:
        assert observed == []
        assert observation == {"observed": False, "outcome": "unknown", "code": "dependency_target_unverified",
                               "evidence": {}}
