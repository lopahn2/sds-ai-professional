import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from queue import Queue
from threading import Event, local
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from app import db, remediation_plans as rp, runlog
from app.commands import CommandService
from app.config import AppConfig
from app.models import AuditLog, Incident, IncidentEvent, RemediationPlan, RunEvent, Setting, WorkflowRun
from conftest import needs_db
from test_p15_commands import cm, operation
from test_remediation_plans import Planner, output
from test_rr_a1_execution import offline_store, prepared, seed, service_with_kube

pytestmark = pytest.mark.autonomy


@pytest.mark.parametrize("expiry", ["delete_response", "first_poll"])
def test_real_operator_delete_poll_is_fenced_by_deadline(offline_store, monkeypatch, expiry):
    from kubernetes import client

    from app.operator_kube import OperatorKube

    target = "dev/ConfigMap/first"
    seed(evaluation_id="round-a", handoff={"evaluation_reservation": [
        {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1",
         "fields": ["/apiVersion", "/kind", "/metadata", "/data"]}]})
    cfg = AppConfig()
    api = client.ApiClient()
    requests = []
    expired = False
    deleting = False
    obj = cm("first")
    obj["metadata"]["namespace"] = "dev"

    def request(path, method, _path_params, params, *_args, body=None, **_kwargs):
        nonlocal deleting, expired
        assert not expired, f"{method} {path} sent after the deadline"
        requests.append((method, path, dict(params).get("dryRun")))
        if path == "/api/v1":
            payload = {"kind": "APIResourceList", "groupVersion": "v1", "resources": [
                {"name": "configmaps", "kind": "ConfigMap", "namespaced": True}]}
        elif method == "DELETE":
            payload = {"kind": "Status", "status": "Success"}
            if "dryRun" not in body:
                deleting = True
        else:
            assert method == "GET"
            payload = obj
        if deleting and method == ("DELETE" if expiry == "delete_response" else "GET"):
            with db.session() as s:
                s.get(Incident, 1).evaluation_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
            expired = True
        return SimpleNamespace(data=json.dumps(payload).encode())

    monkeypatch.setattr(api, "call_api", request)
    monkeypatch.setattr("app.operator_kube.DELETE_POLL_S", 0)
    try:
        commands = CommandService(cfg, None, OperatorKube(api))
        row = commands.create(1, "planned deletion", actor="liveprobe-ai")
        command = commands.plan_given(row["id"], {"summary_ko": "시험", "operations": [
            operation("delete", namespace="dev", name="first"),
        ]})
        assert command["status"] == "awaiting_confirmation", command["error"]
        svc = rp.PlanService(cfg, None, commands, None)
        owner = "eval:round-a:driver"
        token = svc._driver.set(owner)
        try:
            with db.session() as s:
                inc = s.get(Incident, 1)
                plan = rp.request(s, inc, reason="test", origin="engine")
                plan.plan_sha256, plan.command_id = command["plan_sha256"], row["id"]
                plan.status = "awaiting_approval"
                svc._set_claim(plan, owner)
                assert svc.approve_prepared(s, inc, plan)
                assert plan.status == "approved", plan.result
                pid = plan.id
        finally:
            svc._driver.reset(token)
        requests.clear()
        svc.run(pid, owner)
        result = commands.get(row["id"])["result"]
        object_path = "/api/v1/namespaces/dev/configmaps/first"
        assert requests == [
            ("GET", object_path, None), ("GET", object_path, None),
            ("DELETE", object_path, "All"), ("DELETE", object_path, None),
        ] + ([("GET", object_path, None)] if expiry == "first_poll" else [])
        assert result["inflight"] == 0 and result["operations"] == []
        assert result["failure"] == {"op_index": 0, "step": "delete", "target": target,
                                     "code": "skipped_after_deadline"}
        report = rp.listing(1)
        assert [q["reason_code"] for q in report["questions"]] == ["rollback_incomplete"]
        assert report["plans"][0]["result"]["rollback"]["ok"] is False
    finally:
        api.close()


@pytest.mark.parametrize("phase", ["approval", "execution"])
@pytest.mark.parametrize("target", ["first", "second"])
def test_uncertain_kubernetes_receipt_blocks_only_its_target_across_incidents(
        offline_store, monkeypatch, phase, target):
    seed(1)
    seed(2)
    svc, kube = service_with_kube("first", "second")
    earlier, first_cid, first_hash, _ = prepared(svc, iid=1, names=("first", "second"))
    later, later_cid, later_hash, _ = prepared(svc, iid=2, names=(target,))
    assert svc.approve(earlier, first_hash, "operator")["status"] == "approved"
    if phase == "execution":
        assert svc.approve(later, later_hash, "operator")["status"] == "approved"
    sent, original_get, original_mutate = [], kube.get, kube.mutate
    lost = False

    def get(op):
        sent.append(("get", op["name"]))
        return original_get(op)

    def mutate(op, before, after, *, dry_run=False):
        nonlocal lost
        sent.append(("dry" if dry_run else "write", op["name"]))
        result = original_mutate(op, before, after, dry_run=dry_run)
        if not dry_run and not lost:
            lost = True
            raise TimeoutError("synthetic response loss")
        return result

    monkeypatch.setattr(kube, "get", get)
    monkeypatch.setattr(kube, "mutate", mutate)
    svc.run(earlier)
    assert svc.commands.get(first_cid)["result"]["inflight"] == 0
    assert [entry for entry in sent if entry[0] == "write"] == [("write", "first")]
    sent.clear()
    if phase == "approval":
        assert svc.approve(later, later_hash, "operator")["status"] == (
            "question" if target == "first" else "approved")
    svc.run(later)
    report = rp.listing(2)
    assert len(report["plans"]) == 1
    if target == "first":
        assert sent == []
        assert svc.commands.get(later_cid)["status"] == "cancelled"
        assert [q["reason_code"] for q in report["questions"]] == ["target_unsettled_elsewhere"]
    else:
        assert [entry for entry in sent if entry[0] == "write"] == [("write", "second")]
        assert report["plans"][0]["status"] == "succeeded"


@pytest.mark.parametrize("crash_after_reconciliation", [False, True])
def test_restart_after_approval_and_stop_finalizes_committed_cancellation(
        offline_store, monkeypatch, crash_after_reconciliation):
    seed()
    svc, kube = service_with_kube("first")
    pid, cid, digest, _ = prepared(svc)
    assert svc.approve(pid, digest, "operator")["status"] == "approved"
    assert runlog.set_control(1, "stop", "operator") == "stopping"
    assert svc.commands.get(cid)["status"] == "executing"
    with db.session() as s:
        assert s.get(Incident, 1).status == "acting"
    restarted = rp.PlanService(svc.cfg, None, svc.commands, None)

    if crash_after_reconciliation:
        with monkeypatch.context() as m:
            def exit_before_finalizing(_iid):
                raise SystemExit()

            m.setattr(runlog, "finalize_stop", exit_before_finalizing)
            with pytest.raises(SystemExit):
                restarted.recover_after_restart()
        assert svc.commands.get(cid)["status"] == "cancelled"
        assert restarted.recover_after_restart() == []
    else:
        assert restarted.recover_after_restart() == [pid]
    assert restarted.recover_after_restart() == []
    assert svc.commands.get(cid)["status"] == "cancelled"
    assert not [c for c in kube.calls if not c[1]]
    with db.session() as s:
        inc = s.get(Incident, 1)
        assert (inc.status, inc.status_reason) == ("handed_off", "stopped")
        assert s.get(RemediationPlan, pid).status == "interrupted"
        completed = s.scalars(select(RunEvent).where(RunEvent.kind == "completed")).all()
        assert [event.detail["outcome"] for event in completed] == ["stopped"]
        assert s.scalars(select(IncidentEvent).where(IncidentEvent.event == "handed_off")).one().status == "handed_off"


@pytest.mark.parametrize("phase", ["preparation", "approval", "execution", "send"])
def test_stale_followup_respects_self_loop_switch(offline_store, monkeypatch, phase):
    eval_id = "round-a" if phase != "approval" else None
    seed(evaluation_id=eval_id, handoff={"evaluation_reservation": [
        {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1", "fields": ["/data/mode"]}]})
    svc, kube = service_with_kube("first")
    from test_remediation_plans import Engine
    svc.engine = Engine()
    svc.provider = Planner(output(kubernetes_operations=[operation(namespace="dev", name="first")]))
    original, _, digest, _ = prepared(svc)
    next(iter(kube.objects.values()))["data"]["mode"] = "changed-since-preview"
    owner = "eval:round-a:driver" if eval_id else svc.owner
    if eval_id:
        token = svc._driver.set(owner)
        try:
            with db.session() as s:
                inc, plan = svc._lock_plan(s, original)
                svc._set_claim(plan, owner)
                assert svc.approve_prepared(s, inc, plan)
        finally:
            svc._driver.reset(token)
    else:
        assert svc.approve(original, digest, "operator")["status"] == "superseded"
    stale = rp.listing(1)["plans"][-1]
    assert (stale["origin"], stale["status"], stale["parent_id"]) == ("stale", "planning", original)

    if phase != "preparation":
        svc.tick({1}, owner)
        stale = rp.listing(1)["plans"][-1]
        assert stale["status"] == ("approved" if eval_id else "awaiting_approval")

    def disable():
        with db.session() as s:
            s.add(Setting(key=rp.SETTING, value={"self_loop_enabled": False}))

    if phase == "send":
        execute = svc.commands.execute

        def disable_after_claim(*args, **kwargs):
            disable()
            return execute(*args, **kwargs)

        monkeypatch.setattr(svc.commands, "execute", disable_after_claim)
    else:
        disable()
    sent, planner_calls = [], len(svc.provider.calls)
    monkeypatch.setattr(kube, "get", lambda op: sent.append(op))
    kube.calls.clear()
    if phase == "approval":
        assert svc.approve(stale["id"], stale["plan_sha256"], "operator")["status"] == "question"
    else:
        svc.tick({1}, owner)
    assert sent == [] and kube.calls == []
    assert len(svc.provider.calls) == planner_calls
    report = rp.listing(1)
    assert len(report["plans"]) == 2
    assert [q["reason_code"] for q in report["questions"]] == ["loop_disabled"]


@pytest.mark.parametrize("critical_failure", [False, True])
def test_large_fresh_evidence_stays_structured_and_preserves_source_errors(
        offline_store, monkeypatch, critical_failure):
    from app import engine as engine_module
    from app.evidence import Bundle
    from app.router import CRITICAL_SOURCES

    seed()
    bundle = Bundle("dev", "inventory-1", logs=['synthetic "error" \\ \n' * 1000],
                    metrics={"synthetic_metric": {str(i): i for i in range(2000)}},
                    service={"name": "inventory-1", "ready_endpoints": 0})
    failed_sources = sorted(CRITICAL_SOURCES) if critical_failure else ["endpoints"]
    for source in sorted(CRITICAL_SOURCES):
        bundle.add(source, "dev/inventory-1", error="unavailable" if source in failed_sources else None)
    bundle.add("loki", "dev/inventory-1", payload={"lines": len(bundle.logs)})
    monkeypatch.setattr(engine_module, "collect", lambda *_a, **_kw: bundle)
    cfg = AppConfig()
    engine = engine_module.Engine(cfg, None, None, None, None)
    provider = Planner()
    svc = rp.PlanService(cfg, provider, None, engine)
    with db.session() as s:
        inc = s.get(Incident, 1)
        s.add(WorkflowRun(incident_id=inc.id, status="succeeded", phase="plan_budget", snapshot={}))
        plan = rp.request(s, inc, reason="test", origin="engine")
        plan.status = "executing"
        svc._set_claim(plan, svc.owner)
        pid = plan.id
    svc.failure(pid, {"step": "patch", "target": "dev/ConfigMap/policy", "code": "test_failure"})
    report = rp.listing(1)
    if critical_failure:
        assert provider.calls == []
        assert len(report["plans"]) == 1
        assert [q["reason_code"] for q in report["questions"]] == ["failure_analysis_unavailable"]
    else:
        call, = provider.calls
        assert call["role"] == "failure_analyst"
        observed = json.loads(call["prompt"].split("\n", 1)[1])["evidence"]
        assert observed["collection_errors"] == ["endpoints: unavailable"]
        assert observed["E3_service"]["name"] == "inventory-1"
        assert "ready_endpoints" not in observed["E3_service"]
        metric = observed["E6_metrics"]["synthetic_metric"]
        assert metric["0"] == 0 and metric["1"] == 1
        assert 5 < len(metric) < 2000
        assert observed["E7_error_logs"][0].startswith('synthetic "error"')
        assert all(len(json.dumps(v, ensure_ascii=False, separators=(",", ":"))) <= 800
                   for k, v in observed.items() if k != "collection_errors")
        with db.session() as s:
            followup = s.get(RemediationPlan, report["plans"][1]["id"])
            assert followup.origin == "loop" and followup.failure["fresh_evidence"] == observed


@pytest.mark.parametrize("write_type", ["session_terminate", "hba_rule"])
def test_irreversible_dependency_then_failure_has_no_compensation_or_followup(offline_store, monkeypatch, write_type):
    from app import dependency_exec

    seed()
    irreversible = write_type == "session_terminate"
    if irreversible:
        cfg = AppConfig(autonomy={"dependency_services": [
            {"name": "trade-db", "namespace": "liveprobe-data", "pod_selector": {"app": "trade-db"}}]})
        steps = [{"type": write_type, "service": "trade-db", "irreversible": irreversible},
                 {"type": "sql_read", "service": "trade-db"}]
    else:
        from test_dependency_hba_plans import READ_REGISTRY, REGISTRY, hba_step

        cfg = AppConfig(autonomy={"dependency_exec_enabled": True, "dependency_services": [REGISTRY, READ_REGISTRY]})
        steps = [hba_step(), {"type": "sql_read", "service": READ_REGISTRY["name"],
                              "identity": {"read_user": READ_REGISTRY["read_user"]}}]
    engine = SimpleNamespace(fresh_evidence=lambda *_: {"E2_pods": ["synthetic observation"]})
    svc = rp.PlanService(cfg, Planner(), None, engine)
    bound = [svc.bind_dependency(step, step) for step in steps]
    private, public = [value for value, _ in bound], [value for _, value in bound]
    with db.session() as s:
        s.add(Setting(key=rp.SETTING, value={"dependency_exec_enabled": True}))
        s.add(WorkflowRun(incident_id=1, status="succeeded", phase="plan_budget", snapshot={}))
        plan = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        plan.status = "awaiting_approval"
        plan.steps = {"private": private, "dependency": public}
        plan.plan_sha256 = digest = rp.sha(public)
        pid = plan.id
    calls = []

    def execute(step):
        calls.append(("execute", step["type"]))
        if step["type"] == "hba_rule":
            return {"outcome": "not_sent", "error": "hba_reload_unconfirmed"}
        return ({"outcome": "applied"} if step["type"] == "session_terminate"
                else {"outcome": "not_sent", "error": "diagnostic_failed"})

    def observe(step):
        calls.append(("observe", step["type"]))
        return {"outcome": "unknown", "error": "hba_reload_unconfirmed"}

    fake = SimpleNamespace(execute=execute, observe=observe, rollback=lambda step: calls.append(("rollback", step["type"])))
    monkeypatch.setattr(svc, "_dependency", lambda _: fake)
    if irreversible:
        # The fake transport simulates an irreversible effect from a write-enabled executor.
        monkeypatch.setattr(dependency_exec, "WRITES_ENABLED", True, raising=False)
    else:
        monkeypatch.setattr(dependency_exec, "ENABLED_WRITE_TYPES", frozenset({"hba_rule"}))
    assert svc.approve(pid, digest, "operator")["status"] == "approved"
    svc.run(pid)
    svc.tick()
    assert calls == ([("execute", "session_terminate"), ("execute", "sql_read")] if irreversible
                     else [("execute", "hba_rule"), ("observe", "hba_rule")])
    assert svc.provider.calls == []
    report = rp.listing(1)
    plan, = report["plans"]
    assert plan["status"] == "question"
    assert plan["result"]["rollback"]["ok"] is False
    assert plan["result"]["rollback"]["dependency"][0]["irreversible"] is irreversible
    if not irreversible:
        receipt, = plan["result"]["execution"]["dependency"]
        assert (receipt["outcome"], receipt["error"]) == ("unknown", "hba_reload_unconfirmed")
    assert [q["reason_code"] for q in report["questions"]] == ["rollback_incomplete"]


@needs_db
@pytest.mark.parametrize("lane", ["kubernetes", "dependency"])
def test_postgres_uncommitted_approval_serializes_worker_duplicate_and_reject(db_url, monkeypatch, lane):
    seed()
    entered_confirmation, commit_approval = Event(), Event()
    entered_transport, respond = Event(), Event()
    sends = []

    def park_send():
        sends.append(lane)
        entered_transport.set()
        assert respond.wait(10)

    if lane == "kubernetes":
        svc, kube = service_with_kube("first")
        pid, cid, digest, _ = prepared(svc)
        mutate = kube.mutate

        def send(op, before, after, *, dry_run=False):
            if not dry_run:
                park_send()
            return mutate(op, before, after, dry_run=dry_run)

        monkeypatch.setattr(kube, "mutate", send)
    else:
        cfg = AppConfig(autonomy={"dependency_services": [
            {"name": "trade-db", "namespace": "liveprobe-data", "pod_selector": {"app": "trade-db"}}]})
        svc = rp.PlanService(cfg, None, None, None)
        step = {"type": "sql_read", "service": "trade-db"}
        private, public = svc.bind_dependency(step, step)
        with db.session() as s:
            plan = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
            plan.status = "awaiting_approval"
            plan.steps = {"private": [private], "dependency": [public]}
            plan.plan_sha256 = digest = rp.sha(public)
            pid = plan.id

        def read(_step):
            park_send()
            return {"outcome": "applied", "diagnostic_read": True, "output": "synthetic observation"}

        monkeypatch.setattr(svc, "_dependency", lambda _: SimpleNamespace(execute=read))

    caller = local()
    backends = Queue()
    lock_plan, lock_targets, confirm_approval = svc._lock_plan, svc._lock_prepared_targets, svc._confirm_approval

    def record_entry(s):
        name = getattr(caller, "name", None)
        if name:
            caller.name = None
            backends.put((name, s.scalar(text("SELECT pg_backend_pid()"))))

    def record_lock(s, plan_id):
        record_entry(s)
        return lock_plan(s, plan_id)

    def record_target_lock(s, plan_id):
        record_entry(s)
        return lock_targets(s, plan_id)

    def hold_first_commit(s, *args, **kwargs):
        confirm_approval(s, *args, **kwargs)
        s.flush()
        entered_confirmation.set()
        assert commit_approval.wait(10)

    def call(name, method, *args):
        caller.name = name
        return method(*args)

    def wait_for_block(conn, backend):
        until = monotonic() + 5
        while monotonic() < until:
            if conn.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": backend}):
                return
            sleep(0.01)
        pytest.fail(f"PostgreSQL backend {backend} did not wait for the approval lock")

    monkeypatch.setattr(svc, "_lock_plan", record_lock)
    monkeypatch.setattr(svc, "_lock_prepared_targets", record_target_lock)
    monkeypatch.setattr(svc, "_confirm_approval", hold_first_commit)
    with ThreadPoolExecutor(4) as pool, db.engine().connect() as observer:
        first = pool.submit(call, "first", svc.approve, pid, digest, "operator")
        try:
            assert backends.get(timeout=5)[0] == "first"
            assert entered_confirmation.wait(5)
            assert observer.scalar(select(RemediationPlan.status).where(RemediationPlan.id == pid)) == "awaiting_approval"
            worker = pool.submit(call, "worker", svc.run, pid)
            role, backend = backends.get(timeout=5)
            assert role == "worker"
            wait_for_block(observer, backend)
            second = pool.submit(call, "second", svc.approve, pid, digest, "operator")
            role, backend = backends.get(timeout=5)
            assert role == "second"
            wait_for_block(observer, backend)
            reject = pool.submit(call, "reject", svc.reject, pid, "operator", None)
            role, backend = backends.get(timeout=5)
            assert role == "reject"
            wait_for_block(observer, backend)
            assert not any(future.done() for future in (first, worker, second, reject))

            commit_approval.set()
            assert first.result(timeout=5)["status"] == "approved"
            assert entered_transport.wait(5)
            assert second.result(timeout=5)["status"] in {"approved", "executing"}
            with pytest.raises(rp.PlanError, match="plan_not_rejectable"):
                reject.result(timeout=5)
            svc.run(pid)
            assert rp.listing(1)["plans"][0]["status"] == "executing"
        finally:
            commit_approval.set()
            respond.set()
        worker.result(timeout=5)

    assert sends == [lane]
    report = rp.listing(1)
    assert report["questions"] == []
    if lane == "kubernetes":
        assert svc.commands.get(cid)["status"] == "succeeded"
        assert [p["status"] for p in report["plans"]] == ["succeeded"]
    else:
        original, diagnostic = report["plans"]
        assert original["status"] == "diagnosed"
        assert (diagnostic["origin"], diagnostic["parent_id"]) == ("diagnostic", pid)
    with db.session() as s:
        assert len(s.scalars(select(AuditLog).where(AuditLog.event == "remediation_plan_approved")).all()) == 1
        assert len(s.scalars(select(RunEvent).where(RunEvent.kind == "plan_approved")).all()) == 1
