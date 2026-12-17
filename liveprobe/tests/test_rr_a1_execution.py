from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event, current_thread
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, remediation_plans as rp
from app.commands import CommandError, CommandService
from app.config import AppConfig, get_settings
from app.evalguard import reservation_allows
from app.models import Incident, OperatorCommand, OperatorQuestion, RemediationPlan, RunControl, Setting
from app.plan_limits import envelope, within
from conftest import needs_db
from test_p15_commands import MemoryKube, cm, operation

pytestmark = pytest.mark.autonomy


def test_kill_switch_lookup_failure_and_safe_mode_fail_closed(monkeypatch):
    class SettingsUnavailable:
        def get(self, *_args, **_kwargs):
            raise RuntimeError("unavailable")

    db_setting = SimpleNamespace(get=lambda *_args, **_kwargs: Setting(
        value={"plans_enabled": True, "self_loop_enabled": False, "dependency_exec_enabled": True}))
    assert rp.flags(db_setting)["self_loop_enabled"] is False
    assert set(rp.flags(SettingsUnavailable()).values()) == {False}

    with monkeypatch.context() as scoped:
        get_settings.cache_clear()
        try:
            scoped.setenv("LIVEPROBE_SAFE_MODE", "1")
            assert get_settings().safe_mode is True
            assert set(rp.flags(db_setting).values()) == {False}
            service = rp.PlanService(AppConfig(), None, None, None)
            assert service.tick({19}, "eval:run:driver") == 0
            worker = rp.PlanWorker(service)
            worker.start()
            assert worker._thread is None
        finally:
            get_settings.cache_clear()
    assert rp.flags(db_setting)["plans_enabled"] is True


def test_envelope_binds_each_operation_to_its_target():
    patch = operation(namespace="dev")
    scale = {"op": "scale", "kind": "Deployment", "namespace": "dev", "name": "inventory"}
    approved = envelope([patch, scale], [], None)
    candidate = envelope([{**patch, "op": "scale"}, {**scale, "op": "patch"}], [], None)
    assert within(candidate, approved) == (False, ["target_operations"])
    assert within(envelope([patch], [], None), approved) == (True, [])


def test_reservation_matches_resource_and_fields():
    inc = Incident(evaluation_run_id="f4-01", handoff={"evaluation_reservation": [
        {"kind": "Service", "namespace": "dev", "name": "inventory", "fields": ["/spec/selector"]}]})
    target = {"kind": "Service", "namespace": "dev", "name": "inventory"}
    assert reservation_allows(inc, target, ["/spec/selector/app"])
    assert not reservation_allows(inc, target, ["/spec/selector/app", "/spec/type"])
    assert not reservation_allows(inc, {**target, "kind": "ConfigMap"}, ["/spec/selector/app"])


def test_legacy_dependency_output_is_projected_only_with_diagnostic_receipt():
    old = {"index": 0, "step": "sql_read", "ok": True, "output": "synthetic-legacy-value"}
    new = {"index": 1, "step": "sql_read", "ok": True, "output": "synthetic-diagnostic-value", "diagnostic_read": True}
    view = rp.plan_result_view({"execution": {"dependency": [old, new]}})
    assert view["execution"]["dependency"] == [{k: v for k, v in old.items() if k != "output"}, new]


def test_applied_irreversible_dependency_is_not_compensated():
    transport = SimpleNamespace(rollback=lambda *_: pytest.fail("dependency rollback cannot run automatically"))
    service = rp.PlanService(AppConfig(), None, None, None, dependency_transport=transport)
    result = service._rollback(1, None, [{"type": "session_terminate", "service": "trace-db", "irreversible": True}],
                               [{"index": 0, "outcome": "applied"}], service.owner)
    assert result["ok"] is False
    assert result["dependency"][0]["irreversible"] is True
    assert result["dependency"][0]["status"] == "requires_review"


def test_eval_proxy_approval_is_root_and_inherited_approval_is_not():
    root = RemediationPlan(id=1, incident_id=8, approved_by="evaluation-auto", auto_approved=True,
                           result={"approval_requested": True})
    parent = RemediationPlan(id=2, incident_id=8, parent_id=1, approved_by="liveprobe-loop", auto_approved=True)
    child = RemediationPlan(id=3, incident_id=8, parent_id=2)
    store = SimpleNamespace(get=lambda _, key: {1: root, 2: parent}[key])
    assert rp.PlanService._root(store, child) is root


@pytest.fixture
def offline_store(tmp_path, monkeypatch):
    """Use real ORM transactions without a listener. Lock races and upgrades still require PostgreSQL."""
    from sqlalchemy import BigInteger, Integer, JSON, MetaData, create_engine
    from sqlalchemy.dialects.postgresql import JSONB
    from sqlalchemy.orm import sessionmaker
    from app.change_models import ChangeRequest
    from app.models import (Action, AgentRun, AuditLog, CodeActionLink, Evidence, IncidentEvent, OperatorMessage,
                            RoutingDecision, RunEvent, WorkflowRun)

    engine = create_engine(f"sqlite:///{tmp_path / 'execution-tests.db'}")
    metadata = MetaData()
    for model in (Incident, Action, OperatorCommand, OperatorQuestion, RemediationPlan, Setting,
                  CodeActionLink, RunControl, RunEvent, AuditLog, AgentRun, WorkflowRun, IncidentEvent,
                  RoutingDecision, OperatorMessage, Evidence, ChangeRequest):
        table = model.__table__.to_metadata(metadata)
        for col in table.columns:
            if isinstance(col.type, JSONB):
                col.type = JSON(none_as_null=True)
            if col.primary_key and isinstance(col.type, BigInteger):
                col.type = Integer()
    metadata.create_all(engine)
    monkeypatch.setattr(db, "_engine", engine)
    monkeypatch.setattr(db, "_Session", sessionmaker(engine, expire_on_commit=False))
    yield
    engine.dispose()


def seed(iid=1, *, evaluation_id=None, status="awaiting_operator", handoff=None):
    with db.session() as s:
        incident = Incident(id=iid, fingerprint=f"dev/inventory-{iid}", namespace="dev", workload=f"inventory-{iid}",
                            title="test", status=status, system="inventory", severity_level="NORMAL", handoff=handoff,
                            evaluation_run_id=evaluation_id,
                            evaluation_deadline=(datetime.now(timezone.utc) + timedelta(minutes=10)) if evaluation_id else None)
        s.add(incident)
        if evaluation_id:
            bind_test_reservation(s, incident)


def bind_test_reservation(s, incident):
    from app.evalrun import DRIVER_PREFIX, QUARANTINE_PREFIX

    owner = incident.evaluation_run_id
    key = QUARANTINE_PREFIX + owner
    if s.get(Setting, key) is None:
        s.add(Setting(key=key, value={
            "owner": owner, "incidents": [incident.id], "workloads": [f"{incident.namespace}/{incident.workload}"],
            "dependencies": [], "mutable_resources": (incident.handoff or {}).get("evaluation_reservation") or [],
        }))
        s.add(Setting(key=DRIVER_PREFIX + str(incident.id),
                      value={"reservation": owner, "deadline": incident.evaluation_deadline.timestamp()}))


def prepared(service, iid=1, names=("first",), *, linked=True):
    commands = service.commands
    row = commands.create(iid, "planned change", actor="liveprobe-ai")
    with db.session() as s:
        plan = rp.request(s, s.get(Incident, iid), reason="test", origin="engine")
        if linked:
            plan.command_id = row["id"]
        plan.status = "preparing"
        pid = plan.id
    ops = [operation(namespace="dev", name=name) for name in names]
    row = commands.plan_given(row["id"], {"summary_ko": "테스트 계획", "operations": ops})
    assert row["status"] == "awaiting_confirmation", row["error"]
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        plan.envelope = envelope(row["plan"]["operations"], [], row["side_effects"])
        plan.plan_sha256 = rp.sha({"command": row["plan_sha256"], "dependency": [], "envelope": plan.envelope})
        plan.status = "awaiting_approval"
    return pid, row["id"], plan.plan_sha256, row["plan_sha256"]


def service_with_kube(*names):
    cfg = AppConfig()
    kube = MemoryKube()
    for name in names:
        obj = cm(name)
        obj["metadata"]["namespace"] = "dev"
        kube.objects[kube.key(obj)] = obj
    engine = SimpleNamespace(verify_after_plan=lambda *_a, **_k: True)
    return rp.PlanService(cfg, None, CommandService(cfg, None, kube), engine), kube


@pytest.mark.parametrize("reason", ["incident_hidden", "incident_hide_incomplete"])
def test_hidden_and_pending_hide_refuse_command_and_code_action_continuation(offline_store, reason):
    from fastapi import HTTPException
    from app.models import CodeActionLink
    from app.unified import UnifiedService
    from app.visibility import JOURNAL_PREFIX

    seed(status="resolved")
    with db.session() as s:
        if reason == "incident_hidden":
            s.get(Incident, 1).hidden_at = datetime.now(timezone.utc)
        else:
            s.add(Setting(key=f"{JOURNAL_PREFIX}h:synthetic",
                          value={"state": "application_committed", "core_ids": [1]}))
    service, _ = service_with_kube()
    coordinator = object.__new__(UnifiedService)
    coordinator.sessions = db.session
    with pytest.raises(CommandError, match=reason):
        service.commands.create(1, "Resume synthetic incident")
    with pytest.raises(HTTPException) as response:
        coordinator.continue_incident(1, "operator")
    assert response.value.status_code == 409 and response.value.detail["code"] == reason
    with db.session() as s:
        assert s.scalar(select(OperatorCommand.id)) is None
        assert s.scalar(select(CodeActionLink.action_id)) is None


@pytest.mark.parametrize("linked", [False, True])
def test_plan_child_cannot_be_confirmed_executed_cancelled_or_rolled_back(offline_store, linked):
    seed()
    service, kube = service_with_kube("first")
    _, cid, _, command_sha = prepared(service, linked=linked)
    for fn, args in ((service.commands.confirm, (cid, command_sha)), (service.commands.execute, (cid,)),
                     (service.commands.cancel, (cid,)), (service.commands.rollback, (cid, command_sha))):
        with pytest.raises(CommandError, match="command_owned_by_plan"):
            fn(*args)
    assert service.commands.list(1) == []
    assert not [c for c in kube.calls if not c[1]]


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
@pytest.mark.parametrize("lane", ["kubernetes", "dependency"])
def test_duplicate_approval_and_execution_use_one_transition(request, store, lane, monkeypatch):
    from app.models import AuditLog, RunEvent

    request.getfixturevalue(store)
    seed()
    cfg = AppConfig(autonomy={"dependency_services": [{"name": "trade-db", "namespace": "liveprobe-data",
                                                        "pod_selector": {"app": "trade-db"}}]})
    sending, allow_response = Event(), Event()
    late_arrived, allow_late = Event(), Event()
    end_approval, allow_approval_response = Event(), Event()
    sends = []

    def park_send():
        sends.append(lane)
        sending.set()
        assert allow_response.wait(5)

    if lane == "kubernetes":
        service, kube = service_with_kube("first")
        pid, cid, digest, _ = prepared(service)
        mutate = kube.mutate

        def send(op, before, after, *, dry_run=False):
            if not dry_run:
                park_send()
            return mutate(op, before, after, dry_run=dry_run)

        monkeypatch.setattr(kube, "mutate", send)
    else:
        from app import dependency_exec

        # Exercise only the SQL transport's read-only diagnostic lane.
        assert not getattr(dependency_exec, "WRITES_ENABLED", False)
        service = rp.PlanService(cfg, None, None, None)
        step = {"type": "sql_read", "service": "trade-db"}
        private, public = service.bind_dependency(step, step)
        with db.session() as s:
            p = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
            p.status, p.steps = "awaiting_approval", {"private": [private], "dependency": [public]}
            p.plan_sha256 = digest = rp.sha(public)
            pid = p.id

        def read(_step):
            park_send()
            return {"outcome": "applied", "diagnostic_read": True, "output": "synthetic observation"}

        monkeypatch.setattr(service, "_dependency", lambda _: SimpleNamespace(execute=read))

    real_lock, real_publish = service._lock_prepared_targets, rp.runlog.broker.publish

    def lock(s, plan_id):
        if current_thread().name.startswith("late-approval"):
            late_arrived.set()
            assert allow_late.wait(5)
        return real_lock(s, plan_id)

    def publish(iid, kind, *args, **kwargs):
        if kind == "updated" and current_thread().name.startswith("approval-race") and not end_approval.is_set():
            end_approval.set()
            assert allow_approval_response.wait(5)
        return real_publish(iid, kind, *args, **kwargs)

    monkeypatch.setattr(service, "_lock_prepared_targets", lock)
    monkeypatch.setattr(rp.runlog.broker, "publish", publish)
    with (ThreadPoolExecutor(3, thread_name_prefix="approval-race") as pool,
          ThreadPoolExecutor(1, thread_name_prefix="late-approval") as late_pool):
        first = pool.submit(service.approve, pid, digest, "operator")
        assert end_approval.wait(5)
        late = late_pool.submit(service.approve, pid, digest, "operator")
        assert late_arrived.wait(5)
        worker = pool.submit(service.run, pid)
        try:
            assert sending.wait(5)
            allow_late.set()
            reject = pool.submit(service.reject, pid, "operator", None)
            assert late.result(timeout=5)["status"] == "executing"
            with pytest.raises(rp.PlanError, match="plan_not_rejectable"):
                reject.result(timeout=5)
            service.run(pid)
            assert rp.listing(1)["plans"][0]["status"] == "executing"
        finally:
            allow_late.set()
            allow_response.set()
            allow_approval_response.set()
        assert first.result(timeout=5)["status"] == "approved"
        worker.result(timeout=5)
    assert sends == [lane]
    plans = rp.listing(1)["plans"]
    if lane == "kubernetes":
        assert service.commands.get(cid)["status"] == "succeeded"
        assert [p["status"] for p in plans] == ["succeeded"]
    else:
        assert [p["status"] for p in plans] == ["diagnosed", "planning"]
        assert plans[1]["origin"] == "diagnostic" and plans[1]["parent_id"] == pid
    with db.session() as s:
        approvals = list(s.scalars(select(AuditLog).where(AuditLog.event == "remediation_plan_approved")))
        assert len(approvals) == 1
        events = list(s.scalars(select(RunEvent).where(RunEvent.kind == "plan_approved")))
        assert len(events) == 1


def test_stop_after_approval_blocks_first_write(offline_store):
    seed()
    service, kube = service_with_kube("first")
    pid, cid, digest, _ = prepared(service)
    service.approve(pid, digest, "operator")
    with db.session() as s:
        s.add(RunControl(incident_id=1, state="stopping"))
    service.run(pid)
    assert not [c for c in kube.calls if not c[1]]
    assert service.commands.get(cid)["status"] == "cancelled"
    assert rp.listing(1)["plans"][0]["status"] == "withdrawn"


def test_restart_after_approval_opens_question_and_never_replays(offline_store):
    seed()
    service, kube = service_with_kube("first")
    pid, cid, digest, _ = prepared(service)
    service.approve(pid, digest, "operator")
    restarted = rp.PlanService(service.cfg, None, service.commands, service.engine)
    assert restarted.recover_after_restart() == [pid]
    assert restarted.recover_after_restart() == []
    restarted.tick()
    assert not [c for c in kube.calls if not c[1]]
    assert service.commands.get(cid)["status"] == "cancelled"
    record = rp.listing(1)
    assert record["plans"][0]["status"] == "interrupted"
    assert [q["reason_code"] for q in record["questions"]] == ["execution_interrupted"]


def test_production_and_evaluation_drivers_are_partitioned(offline_store, monkeypatch):
    seed(1)
    seed(2, evaluation_id="round-a")
    service, _ = service_with_kube()
    with db.session() as s:
        prod = rp.request(s, s.get(Incident, 1), reason="test", origin="engine").id
        evaluation = rp.request(s, s.get(Incident, 2), reason="test", origin="engine").id
    observed = []
    monkeypatch.setattr(service, "prepare", observed.append)
    service.tick()
    assert observed == [prod]
    service.tick({1, 2}, "eval:round-b:other")
    assert observed == [prod]
    service.tick({1, 2}, "eval:round-a:driver")
    assert observed == [prod, evaluation]


def test_command_deadline_stops_second_operation_and_compensation(offline_store, monkeypatch):
    reservation = [{"kind": "ConfigMap", "namespace": "dev", "name": name, "uid": "uid-1", "fields": ["/data/mode"]}
                   for name in ("first", "second")]
    seed(evaluation_id="round-a", handoff={"evaluation_reservation": reservation})
    service, kube = service_with_kube("first", "second")
    pid, cid, _, _ = prepared(service, names=("first", "second"))
    owner = "eval:round-a:driver"
    token = service._driver.set(owner)
    try:
        with db.session() as s:
            inc, plan = service._lock_plan(s, pid)
            service._set_claim(plan, owner)
            assert service.approve_prepared(s, inc, plan)
    finally:
        service._driver.reset(token)
    mutate, get = kube.mutate, kube.get
    expired = False

    def read(op):
        assert not expired, "Kubernetes GET after the evaluation deadline"
        return get(op)

    def expire_after_write(op, before, after, *, dry_run=False):
        nonlocal expired
        output = mutate(op, before, after, dry_run=dry_run)
        if not dry_run:
            with db.session() as s:
                s.get(Incident, 1).evaluation_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
            expired = True
        return output

    monkeypatch.setattr(kube, "get", read)
    monkeypatch.setattr(kube, "mutate", expire_after_write)
    kube.calls.clear()
    service.tick({1}, owner)
    assert kube.calls == [("patch", True), ("patch", False)]
    out = service.commands.get(cid)
    assert out["result"]["failure"] == {"op_index": 0, "step": "patch",
                                         "target": "dev/ConfigMap/first", "code": "skipped_after_deadline"}
    assert out["result"]["inflight"] is None
    assert [(r["op_index"], r["verified"]) for r in out["result"]["operations"]] == [(0, False)]
    record = rp.listing(1)
    assert record["plans"][0]["result"]["rollback"]["ok"] is False
    assert [q["reason_code"] for q in record["questions"]] == ["rollback_incomplete"]


def test_dependency_registry_change_blocks_remote_call(offline_store):
    seed()
    cfg = AppConfig(autonomy={"dependency_services": [{"name": "trade-db", "namespace": "liveprobe-data",
                                                        "pod_selector": {"app": "original"}}]})
    svc = rp.PlanService(cfg, None, None, None)
    step = {"type": "sql_read", "service": "trade-db"}
    private, public = svc.bind_dependency(step, step)
    with db.session() as s:
        inc = s.get(Incident, 1)
        p = rp.request(s, inc, reason="test", origin="engine")
        p.status, p.steps, p.plan_sha256 = "awaiting_approval", {"private": [private], "dependency": [public]}, rp.sha(public)
        pid = p.id
    cfg.autonomy.dependency_services[0].pod_selector = {"app": "different"}
    assert svc.approve(pid, rp.sha(public), "operator")["status"] == "question"
    with db.session() as s:
        assert s.scalar(select(OperatorQuestion)).reason_code == "policy_changed"


def test_diagnostic_only_plan_finishes_diagnosed_and_queues_same_incident(offline_store, monkeypatch):
    seed()
    cfg = AppConfig(autonomy={"dependency_services": [{"name": "trade-db", "namespace": "liveprobe-data",
                                                        "pod_selector": {"app": "original"}}]})
    svc = rp.PlanService(cfg, None, None, SimpleNamespace(
        verify_after_plan=lambda *_a, **_k: pytest.fail("diagnostic read is not recovery verification")))
    step = {"type": "sql_read", "service": "trade-db"}
    private, public = svc.bind_dependency(step, step)
    with db.session() as s:
        p = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        p.status, p.steps, p.plan_sha256 = "awaiting_approval", {"private": [private], "dependency": [public]}, rp.sha(public)
        pid = p.id

    def execute(_prepared):
        with db.session() as s:
            receipt = s.get(RemediationPlan, pid).result["execution"]["dependency"][0]
            assert receipt["state"] == "intent"
        return {"outcome": "applied", "diagnostic_read": True, "output": "synthetic-fresh-diagnostic"}

    monkeypatch.setattr(svc, "_dependency", lambda _: SimpleNamespace(execute=execute))
    assert svc.approve(pid, rp.sha(public), "operator")["status"] == "approved"
    svc.run(pid)
    first, second = rp.listing(1)["plans"]
    assert first["status"] == "diagnosed"
    assert first["result"]["execution"]["dependency"][0]["output"] == "synthetic-fresh-diagnostic"
    assert second["origin"] == "diagnostic" and second["parent_id"] == pid


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
@pytest.mark.parametrize("mode", ["deadline", "cost"])
def test_approved_plan_stops_at_persisted_budget(request, store, mode):
    from app.incidents import Signal, ingest
    from app.models import AgentRun, WorkflowRun

    request.getfixturevalue(store)
    svc, kube = service_with_kube("first")
    signal = Signal("dev", "Deployment", "inventory-1", "CrashLoopBackOff", "watcher")
    seed()
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.signal_reasons, inc.signal_count = [signal.reason], 1
    pid, _, digest, _ = prepared(svc)
    assert svc.approve(pid, digest, "operator")["status"] == "approved"
    with db.session() as s:
        if mode == "deadline":
            s.get(RemediationPlan, pid).created_at = datetime.now(timezone.utc) - timedelta(hours=3)
        else:
            s.add(AgentRun(incident_id=1, role="prior", model="fake", provider="fake", status="succeeded",
                           estimated_cost_usd=100))
    svc.run(pid)
    assert not [c for c in kube.calls if not c[1]]
    question, = rp.listing(1)["questions"]
    assert question["reason_code"] == "loop_cap_reached"
    answer = "Check the workload again"
    response = svc.answer(1, question["id"], answer, "operator")
    with db.session() as s:
        child = s.get(RemediationPlan, response["plan_id"])
        assert (child.incident_id, child.parent_id, child.origin, child.steps["answer"]) == (1, pid, "answer", answer)
        inc, outcome = ingest(s, svc.cfg, signal)
        assert (outcome, inc.id, inc.signal_count) == ("merged", 1, 2)
        assert inc.status == "awaiting_operator" and inc.closed_at is None

    # The answer supplies context. Preparing its new plan still checks the same budget.
    svc.tick()
    with db.session() as s:
        next_question = s.scalars(select(OperatorQuestion).where(OperatorQuestion.status == "open")).one()
        assert (next_question.plan_id, next_question.reason_code) == (child.id, "loop_cap_reached")
    claim = svc.claim_reinvestigation(1, next_question.id, "review", "operator")
    with db.session() as s:
        run = s.get(WorkflowRun, claim["run_id"])
        assert run.phase == "reinvestigation_claimed" and "budget_read_only" not in run.snapshot
    assert not [c for c in kube.calls if not c[1]]


@pytest.mark.parametrize("classification, expected", [
    ({"class": "authority_boundary", "reason_code": "csi_registration_missing"}, "authority_boundary"),
    ({"class": "bounded_recovery_exhausted", "reason_code": "critical_evidence_unavailable"}, "observation_failed"),
    ({"class": "authority_boundary", "unknown_write": True}, "rollback_incomplete"),
])
def test_redirect_opens_boundary_question_before_planning(offline_store, classification, expected):
    from app.engine import Engine

    seed(status="analyzing")
    with db.session() as s:
        inc = s.get(Incident, 1)
        Engine._persist_status(s, inc, "handed_off", {"status_reason": "handoff",
                              "handoff": {"handoff_classification": classification}})
    record = rp.listing(1)
    assert record["plans"] == []
    assert record["questions"][0]["reason_code"] == expected


def test_read_only_reassessment_does_not_create_a_plan(offline_store):
    from app.engine import Engine

    seed(status="analyzing")
    with db.session() as s:
        inc = s.get(Incident, 1)
        Engine._persist_status(s, inc, "handed_off", {"status_reason": "reassessed",
                              "handoff": {"reassessment": {"read_only": True}}})
    assert rp.listing(1) == {"plans": [], "questions": []}


def test_failure_caps_same_operation_even_when_its_index_changes(offline_store, monkeypatch):
    seed()
    svc, _ = service_with_kube()
    monkeypatch.setattr(svc, "_fresh_evidence", lambda _: {"E2_pods": ["synthetic observation"]})
    analyses = []

    def analyze(_iid, failure, evidence):
        analyses.append((failure, evidence))
        return "새 관측에 따른 실패 분석"

    monkeypatch.setattr(svc, "_analyse_failure", analyze)
    with db.session() as s:
        previous = rp.request(s, s.get(Incident, 1), reason="test", origin="engine").id
    for index in (1, 0, 1):
        with db.session() as s:
            p = s.get(RemediationPlan, previous)
            p.status = "executing"
            svc._set_claim(p, svc.owner)
        svc.failure(previous, {"step": "patch", "target": "dev/ConfigMap/policy", "op_index": index,
                               "code": "execution_verification_failed"})
        plans = rp.listing(1)["plans"]
        previous = plans[-1]["id"]
    assert len(plans) == 3
    assert len({p["cause_key"] for p in plans}) == 1
    assert [a[0]["op_index"] for a in analyses] == [1, 0]
    assert rp.listing(1)["questions"][0]["reason_code"] == "same_cause_repeated"


@pytest.mark.parametrize("fresh, analysis_available", [(False, True), (True, False)])
def test_failed_collection_or_analyst_never_starts_followup(offline_store, monkeypatch, fresh, analysis_available):
    seed()
    svc, _ = service_with_kube()
    svc.engine.fresh_evidence = lambda *_: {
        "E2_pods": [],
        "collection_errors": ([] if fresh else [f"{source}: unavailable" for source in
                              ("deployment", "pod_status", "service", "endpoints")]),
    }
    calls = []
    monkeypatch.setattr(svc, "_analyse_failure", lambda *_: calls.append("analyst") or (
        "분석" if analysis_available else None))
    with db.session() as s:
        p = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        p.status = "executing"
        svc._set_claim(p, svc.owner)
        pid = p.id
    svc.failure(pid, {"step": "scale", "target": "dev/Deployment/stock", "code": "test_failure"})
    assert calls == (["analyst"] if fresh else [])
    report = rp.listing(1)
    assert len(report["plans"]) == 1
    assert report["questions"][0]["reason_code"] == "failure_analysis_unavailable"


@pytest.mark.parametrize("when", ["before_approval", "after_approval"])
def test_dependency_switch_change_blocks_prepared_step(offline_store, monkeypatch, when):
    seed()
    cfg = AppConfig(autonomy={"dependency_services": [{"name": "trace-db", "namespace": "liveprobe-data",
                                                        "pod_selector": {"app": "inventory"}}]})
    svc = rp.PlanService(cfg, None, None, None)
    step = {"type": "sql_read", "service": "trace-db"}
    private, public = svc.bind_dependency(step, step)
    digest = rp.sha(public)
    with db.session() as s:
        p = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        p.status, p.steps, p.plan_sha256 = "awaiting_approval", {"private": [private], "dependency": [public]}, digest
        pid = p.id
    monkeypatch.setattr(svc, "_dependency", lambda *_: pytest.fail("dependency transport was called"))
    if when == "after_approval":
        assert svc.approve(pid, digest, "operator")["status"] == "approved"
    with db.session() as s:
        s.add(Setting(key=rp.SETTING, value={"dependency_exec_enabled": False}))
    if when == "after_approval":
        svc.run(pid)
    else:
        assert svc.approve(pid, digest, "operator")["status"] == "question"
    assert rp.listing(1)["questions"][0]["reason_code"] == "dependency_step_rejected"


def test_expired_plan_claim_is_interrupted_without_writes(offline_store):
    seed()
    svc, kube = service_with_kube("first")
    pid, _, digest, _ = prepared(svc)
    assert svc.approve(pid, digest, "operator")["status"] == "approved"
    with db.session() as s:
        s.get(RemediationPlan, pid).claimed_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert svc.tick() == 0
    assert not [c for c in kube.calls if not c[1]]
    assert rp.listing(1)["plans"][0]["status"] == "interrupted"


def test_lost_write_response_keeps_uncertain_step_without_rollback_or_resend(offline_store, monkeypatch):
    seed()
    svc, kube = service_with_kube("first")
    pid, cid, digest, _ = prepared(svc)
    assert svc.approve(pid, digest, "operator")["status"] == "approved"
    mutate = kube.mutate

    def lose_response(op, before, after, *, dry_run=False):
        result = mutate(op, before, after, dry_run=dry_run)
        if not dry_run:
            raise TimeoutError("synthetic response loss")
        return result

    monkeypatch.setattr(kube, "mutate", lose_response)
    svc.run(pid)
    svc.tick()
    assert len([c for c in kube.calls if not c[1]]) == 1
    assert svc.commands.get(cid)["result"]["inflight"] == 0
    report = rp.listing(1)
    assert len(report["plans"]) == 1
    assert report["questions"][0]["reason_code"] == "rollback_incomplete"


@pytest.mark.parametrize("target, expected_requests", [("first", 1), ("second", 2)])
def test_eval_proxy_records_only_new_approval_envelopes(offline_store, target, expected_requests):
    reservation = [{"kind": "ConfigMap", "namespace": "dev", "name": name, "uid": "uid-1", "fields": ["/data/mode"]}
                   for name in ("first", "second")]
    seed(evaluation_id="round-a", handoff={"evaluation_reservation": reservation})
    svc, _ = service_with_kube("first", "second")
    root, _, _, _ = prepared(svc)
    owner = "eval:round-a:driver"
    token = svc._driver.set(owner)
    try:
        with db.session() as s:
            inc, p = svc._lock_plan(s, root)
            svc._set_claim(p, owner)
            assert svc.approve_prepared(s, inc, p)
            p.status = "succeeded"
            inc.status = "awaiting_operator"
        child, _, _, _ = prepared(svc, names=(target,))
        with db.session() as s:
            inc, p = svc._lock_plan(s, child)
            p.parent_id, p.origin, p.loop_index = root, "loop", 1
            svc._set_claim(p, owner)
            assert svc.approve_prepared(s, inc, p)
    finally:
        svc._driver.reset(token)
    plans = rp.listing(1)["plans"]
    assert sum(bool((p["result"] or {}).get("approval_requested")) for p in plans) == expected_requests
    assert plans[-1]["approved_by"] == ("liveprobe-loop" if target == "first" else "evaluation-auto")


@pytest.mark.parametrize("case", ["live", "lost_reservation", "repeated"])
def test_eval_plan_outside_reservation_replans_without_writes(offline_store, case):
    """Closing-52 scan: a write-free ordinary evaluation plan outside the live reservation is re-planned within the loop
    budget. A lost reservation and a repeated proposal never re-plan."""
    from app.evalrun import QUARANTINE_PREFIX

    seed(evaluation_id="round-a", handoff={"evaluation_reservation": [
        {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1", "fields": ["/data/mode"]}]})
    svc, kube = service_with_kube("second")
    if case == "lost_reservation":
        with db.session() as s:
            s.delete(s.get(Setting, QUARANTINE_PREFIX + "round-a"))
    owner = "eval:round-a:driver"

    def approve(pid):
        token = svc._driver.set(owner)
        try:
            with db.session() as s:
                inc, plan = svc._lock_plan(s, pid)
                svc._set_claim(plan, owner)
                assert svc.approve_prepared(s, inc, plan)
        finally:
            svc._driver.reset(token)

    pid, _, _, _ = prepared(svc, names=("second",))
    approve(pid)
    if case == "repeated":
        with db.session() as s:
            s.delete(s.scalar(select(RemediationPlan).where(RemediationPlan.parent_id == pid)))
        second, _, _, _ = prepared(svc, names=("second",))
        approve(second)
    assert not [c for c in kube.calls if not c[1]]
    with db.session() as s:
        plans = s.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == 1)
                          .order_by(RemediationPlan.id)).all()
        rows = [(p.status, p.parent_id, p.loop_index, (p.result or {}).get("question_code")) for p in plans]
        fingerprints = [(p.result or {}).get("reservation_rejection") for p in plans]
        assert not any((p.result or {}).get("typed_plan_fallback") for p in plans)
    questions = rp.listing(1)["questions"]
    if case == "live":
        assert rows == [("rejected", None, 0, None), ("planning", pid, 1, None)] and fingerprints[0]
        assert not questions
    elif case == "lost_reservation":
        assert rows == [("question", None, 0, "evaluation_reservation_exceeded")]
        assert questions[0]["reason_code"] == "evaluation_reservation_exceeded" and not questions[0]["can_reinvestigate"]
    else:
        assert rows[-1][0] == "rejected" and rows[-1][3] == "same_cause_repeated"
        assert fingerprints[0] == fingerprints[-1] and len(rows) == 2
        assert questions[0]["reason_code"] == "same_cause_repeated"
