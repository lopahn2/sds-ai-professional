import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Event
from time import sleep
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import event, select

from app import accountability, commands as command_module, db, evalguard, remediation_plans as rp, runlog
from app.command_api import recover_pending_commands
from app.commands import CommandService
from app.config import AppConfig
from app.main import ControlIn, control
from app.models import Incident, OperatorCommand, RemediationPlan, RunControl, RunEvent, Setting, WorkflowRun
from app.plan_limits import envelope
from app.secret_writer import SecretWriter
from test_p15_commands import MemoryKube, Planner, operation
from test_p15_secret_writer import secret_op
from test_premature_handoff import engine, healthy
from test_rr_a1_execution import offline_store, prepared, seed, service_with_kube
from test_rr_a1_round2_restart import ProcessExited
from test_rr_a1_round4 import operator_transport
from test_rr_a1_round5 import diagnostic_config

pytestmark = pytest.mark.autonomy

EVALUATION_OWNER = "eval:round-6:driver"
CONFIGMAP_RESERVATION = {"evaluation_reservation": [
    {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1", "fields": ["/data/mode"]}]}


def auto_approve(service, pid):
    token = service._driver.set(EVALUATION_OWNER)
    try:
        with db.session() as s:
            inc, plan = service._lock_plan(s, pid)
            service._set_claim(plan, EVALUATION_OWNER)
            assert service.approve_prepared(s, inc, plan)
            return plan.status
    finally:
        service._driver.reset(token)


@pytest.mark.parametrize("phase", ["apply", "rollback"])
@pytest.mark.parametrize("race", ["plans_enabled", "self_loop_enabled", "claim_expired"])
def test_final_controls_fence_adapter_send(offline_store, operator_transport, monkeypatch, phase, race):
    seed(evaluation_id="round-6", handoff=CONFIGMAP_RESERVATION)
    config = diagnostic_config()
    commands = CommandService(config, None, operator_transport.kube)
    service = rp.PlanService(config, None, commands, None)
    pid, cid, _, _ = prepared(service)
    read = {"type": "sql_read", "service": "trade-db", "identity": {"read_user": "diag"}}
    private, public = service.bind_dependency(read, read)
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        plan.origin = "loop"
        if phase == "rollback":
            plan.steps = {"private": [private], "dependency": [public]}
            plan.plan_sha256 = rp.sha({"command": plan.plan_sha256, "dependency": [public]})
    monkeypatch.setattr(service, "_dependency", lambda _: SimpleNamespace(
        execute=lambda _: {"outcome": "not_sent", "error": "diagnostic_failure"}))
    assert auto_approve(service, pid) == "approved"
    with db.session() as s:
        expiration = s.get(RemediationPlan, pid).claimed_until.replace(tzinfo=timezone.utc)

    class Clock(datetime):
        now_utc = datetime.now(timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.now_utc.astimezone(tz)

    monkeypatch.setattr(rp, "datetime", Clock)
    reservation_allows = evalguard.reservation_allows
    staged_checks, changed = [], []

    def lookup(inc, op, paths):
        reserved = reservation_allows(inc, op, paths)
        with db.session() as s:
            command = s.get(OperatorCommand, cid)
            staged = command.result if phase == "apply" else command.rollback
        if (staged or {}).get("inflight") == 0:
            staged_checks.append(op["name"])
            if len(staged_checks) == 2 and race != "claim_expired":
                with db.session() as s:
                    s.add(Setting(key=rp.SETTING, value={race: False}))
                changed.append(race)
        return reserved

    def after_query(_conn, _cursor, sql, *_):
        # Move time while the final RunControl query is returning its snapshot.
        if race == "claim_expired" and len(staged_checks) == 2 and "run_control" in sql and not changed:
            Clock.now_utc = expiration + timedelta(microseconds=1)
            changed.append(race)

    monkeypatch.setattr(evalguard, "reservation_allows", lookup)
    operator_transport.requests.clear()
    event.listen(db.engine(), "after_cursor_execute", after_query)
    try:
        service.run(pid, owner=EVALUATION_OWNER)
    finally:
        event.remove(db.engine(), "after_cursor_execute", after_query)
    assert changed == [race]
    assert staged_checks == ["first", "first"]
    assert operator_transport.requests.count(("PATCH", False, False)) == (phase == "rollback")
    stored = commands.get(cid)
    receipt = stored["result" if phase == "apply" else "rollback"]
    code = {"plans_enabled": "plans_disabled", "self_loop_enabled": "loop_disabled",
            "claim_expired": "plan_claim_lost"}[race]
    assert receipt["inflight"] is None
    assert receipt["failure"]["outcome"] == "not_sent" and receipt["failure"]["code"] == code


@pytest.mark.parametrize("introduced", ["preparation", "execution"])
def test_reservation_checks_request_fields_stripped_by_dry_run(offline_store, operator_transport, monkeypatch, introduced):
    seed(evaluation_id="round-6", handoff=CONFIGMAP_RESERVATION)
    cfg = AppConfig()
    commands = CommandService(cfg, None, operator_transport.kube)
    service = rp.PlanService(cfg, None, commands, None)
    command = commands.create(1, "ConfigMap mode update", actor="liveprobe-ai")
    with db.session() as s:
        plan = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        plan.command_id, plan.status = command["id"], "preparing"
        pid = plan.id

    request = operator_transport.request
    dry_paths, writes = [], []

    def server(method, url, *, body=None, **kwargs):
        response = request(method, url, body=body, **kwargs)
        if method == "PATCH":
            patch = json.loads(body)
            if parse_qs(urlsplit(url).query).get("dryRun") == ["All"]:
                dry_paths.append([item["path"] for item in patch if item["op"] != "test"])
                obj = json.loads(response.data)
                obj["data"].pop("outside", None)
                response.data = json.dumps(obj).encode()
            else:
                writes.append(patch)
        return response

    monkeypatch.setattr(operator_transport, "request", server)
    op = operation(namespace="dev", name="first")
    if introduced == "preparation":
        op["patch"]["data"]["outside"] = "outside-reservation"
    cmd = commands.plan_given(command["id"], {"summary_ko": "테스트 계획", "operations": [op]})
    assert cmd["status"] == "awaiting_confirmation"
    undo, = cmd["rollback"]["operations"]
    assert [change["path"] for change in undo["changes"]] == ["/data/mode"]
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        plan.envelope = envelope(cmd["plan"]["operations"], [], cmd["side_effects"])
        plan.plan_sha256 = rp.sha({"command": cmd["plan_sha256"], "envelope": plan.envelope})

    if introduced == "preparation":
        # Closing-52: the write-free out-of-scope proposal is re-planned within the loop budget, without a write.
        assert auto_approve(service, pid) == "rejected"
        service.run(pid, owner=EVALUATION_OWNER)
        assert not writes and not rp.listing(1)["questions"]
        with db.session() as s:
            assert (s.get(RemediationPlan, pid).result or {}).get("reservation_rejection")
            child = s.scalar(select(RemediationPlan).where(RemediationPlan.parent_id == pid))
            assert child.loop_index == 1 and "outside the evaluation reservation" in child.reason
    else:
        assert auto_approve(service, pid) == "approved"
        materialize = command_module.materialize

        def change_before_send(op, before):
            after = materialize(op, before)
            after["data"]["outside"] = "outside-reservation"
            return after

        monkeypatch.setattr(command_module, "materialize", change_before_send)
        service.run(pid, owner=EVALUATION_OWNER)
        stored = commands.get(command["id"])
        assert stored["error"] == "evaluation_reservation_required"
        assert stored["result"]["failure"]["outcome"] == "not_sent"
    assert dry_paths[-1] == ["/data/mode", "/data/outside"]
    assert writes == []
    assert operator_transport.object["data"] == {"mode": "old"}


@pytest.mark.parametrize("terminal", ["resolved", "closed", "different_plan"])
def test_restart_settles_only_the_plan_in_committed_recovery_proof(offline_store, monkeypatch, terminal):
    seed()
    service, kube = service_with_kube("first")
    service.engine = engine(monkeypatch, [])
    observed = healthy()

    def collect(*_args, **_kwargs):
        bundle = deepcopy(observed)
        now = datetime.now(timezone.utc)
        for item in bundle.items:
            item.collected_at = now
        return bundle

    monkeypatch.setattr("app.engine.collect", collect)
    monkeypatch.setattr(service.engine, "_sleep", lambda seconds: sleep(0.11) if seconds == 0.1 else None)
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.workload = "delivery"
        inc.signal_reasons = ["CrashLoopBackOff"]
    investigate = accountability.investigate
    monkeypatch.setattr(accountability, "investigate", lambda *a: {**investigate(*a), "status": "explained"})
    pid, cid, digest, _ = prepared(service)
    assert service.approve(pid, digest, "operator")["status"] == "approved"
    # This hook follows the real engine's recovery commit and precedes PlanService's completion commit.
    def exit_after_recovery(_):
        raise ProcessExited()

    monkeypatch.setattr(service.engine, "_request_readings", exit_after_recovery)
    with pytest.raises(ProcessExited):
        service.run(pid)

    with db.session() as s:
        plan, inc = s.get(RemediationPlan, pid), s.get(Incident, 1)
        assert (plan.status, inc.status) == ("verifying", "resolved")
        proof = inc.handoff["observed_recovery"]
        assert len(proof["observations"]) == 2
        if terminal == "closed":
            inc.status = "closed"
        elif terminal == "different_plan":
            inc.handoff = {**inc.handoff, "observed_recovery": {**proof, "plan_id": pid + 1}}

    restarted = rp.PlanService(service.cfg, None, service.commands, None)
    kube.calls.clear()
    assert restarted.recover_after_restart() == [pid]
    assert restarted.recover_after_restart() == []
    assert not kube.calls and service.commands.get(cid)["status"] == "succeeded"
    state = rp.listing(1)
    result, = state["plans"]
    assert state["questions"] == []
    if terminal == "different_plan":
        assert result["status"] == "interrupted"
    else:
        assert result["status"] == "succeeded" and "reconciliation" not in result["result"]
    seed(2)
    candidate, _, digest, _ = prepared(restarted, iid=2)
    expected = "question" if terminal == "different_plan" else "approved"
    assert restarted.approve(candidate, digest, "operator")["status"] == expected


def test_diagnostic_return_rechecks_real_operator_stop(offline_store, monkeypatch):
    seed()
    service = rp.PlanService(diagnostic_config(), None, None, None)
    read = {"type": "sql_read", "service": "trade-db", "identity": {"read_user": "diag"}}
    private, public = service.bind_dependency(read, read)
    running, respond = Event(), Event()

    def execute(_):
        running.set()
        assert respond.wait(5)
        return {"outcome": "applied", "diagnostic_read": True, "output": "synthetic diagnostic result"}

    monkeypatch.setattr(service, "_dependency", lambda _: SimpleNamespace(execute=execute))
    with db.session() as s:
        plan = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        plan.status = "awaiting_approval"
        plan.steps = {"private": [private], "dependency": [public]}
        plan.plan_sha256 = digest = rp.sha(public)
        pid = plan.id
    assert service.approve(pid, digest, "operator")["status"] == "approved"
    with ThreadPoolExecutor(max_workers=1) as worker:
        done = worker.submit(service.run, pid)
        try:
            assert running.wait(5)
            assert control(1, ControlIn(action="stop"), user="operator") == {"state": "stopping"}
            with db.session() as s:
                assert s.get(Incident, 1).status == "acting"
                assert s.scalar(select(WorkflowRun.status)) == "running"
        finally:
            respond.set()
        done.result(timeout=5)

    with db.session() as s:
        assert s.get(Incident, 1).status == "handed_off"
        assert s.scalar(select(WorkflowRun.status)) != "running"
    plan, = rp.listing(1)["plans"]
    assert plan["status"] == "diagnosed"
    assert plan["result"]["execution"]["dependency"][0]["diagnostic_read"] is True
    assert runlog.finalize_stop(1) is False
    with db.session() as s:
        assert [e.detail["outcome"] for e in s.scalars(select(RunEvent).where(RunEvent.kind == "completed"))] == ["stopped"]


@pytest.mark.parametrize("scenario", ["dry_refused", "dry_lost", "dry_interrupted", "real_refused", "real_lost"])
def test_secret_tracks_uncertainty_only_after_real_patch(offline_store, scenario):
    seed(status="acting")
    mentioned = []
    real = scenario.startswith("real")

    def request(method, url, **_kwargs):
        dry = "dryRun=All" in url
        mentioned.append((method, dry))
        status = 200
        if len(mentioned) > 1 and dry != real:
            assert control(1, ControlIn(action="stop"), user="operator") == {"state": "stopping"}
            if scenario.endswith("interrupted"):
                raise ProcessExited()
            if scenario.endswith("lost"):
                raise TimeoutError()
            status = 403
        return SimpleNamespace(status=status, close=lambda: None, release_conn=lambda: None)

    api = SimpleNamespace(configuration=SimpleNamespace(debug=False, host="https://synthetic.invalid"),
                          update_params_for_auth=lambda *_: None,
                          rest_client=SimpleNamespace(pool_manager=SimpleNamespace(request=request)))
    writer = SecretWriter(api)
    service = CommandService(AppConfig(), Planner([secret_op()]), MemoryKube(), secret_writer=writer)
    cmd = service.plan(service.create(1, "update one key")["id"])
    cid, digest = cmd["id"], cmd["plan_sha256"]
    assert service.confirm(cid, digest)["status"] == "awaiting_secret"
    if scenario == "dry_interrupted":
        with pytest.raises(ProcessExited):
            service.secret_values(cid, digest, {"PASSWORD": "synthetic-fixture-input"}, writer)
        assert service.get(cid)["result"]["inflight"] is None
        recover_pending_commands()
    else:
        assert service.secret_values(cid, digest, {"PASSWORD": "synthetic-fixture-input"}, writer)["status"] == "failed"
    assert mentioned == [("PATCH", True), ("PATCH", True)] + ([("PATCH", False)] if real else [])
    result = service.get(cid)["result"]
    uncertain = scenario == "real_lost"
    assert result["inflight"] == (0 if uncertain else None)
    assert result["failure"]["outcome"] == ("unknown" if uncertain else "rejected" if real else "not_sent")
    with db.session() as s:
        assert s.get(Incident, 1).status == ("acting" if uncertain else "handed_off")
        assert s.get(RunControl, 1).state == "stopping"
