import copy
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import create_model
from sqlalchemy import event

from app import actions, db, evalguard, lifecycle, remediation_plans as rp
from app.actions import SafeActionKube, propose_typed
from app.commands import CommandService
from app.config import AppConfig, DependencyService
from app.models import Incident, OperatorCommand, RemediationPlan, RunControl, Setting
from app.secret_writer import SecretWriter
from test_p15_commands import MemoryKube, Planner
from test_p15_secret_writer import secret_op
from test_rr_a1_execution import bind_test_reservation, offline_store, prepared, seed, service_with_kube
from test_rr_a1_round2_restart import ProcessExited
from test_rr_a1_round4 import operator_transport, stale_rollback_plan
from test_typed_actions import Conflict, ExecKube, NS, cfg, mk_incident, run

pytestmark = pytest.mark.autonomy


def test_restart_after_stale_rollback_fences_applied_targets(stale_rollback_plan, monkeypatch):
    svc, kube, pid, cid = stale_rollback_plan
    restarted = rp.PlanService(svc.cfg, None, svc.commands, svc.engine)
    seed(2)
    queued, queued_command, digest, _ = prepared(restarted, iid=2, names=("first",))
    assert restarted.approve(queued, digest, "operator")["status"] == "approved"
    save = svc._save_execution

    def exit_before_committing_rollback(*args, rollback=None):
        if rollback is not None:
            assert rollback["kubernetes"]["failure"]["code"] == "stale_rollback"
            assert rollback["ok"] is False
            raise ProcessExited()
        return save(*args)

    monkeypatch.setattr(svc, "_save_execution", exit_before_committing_rollback)
    with pytest.raises(ProcessExited):
        svc.run(pid)
    command = svc.commands.get(cid)
    assert command["status"] == "succeeded"
    assert all(receipt["verified"] for receipt in command["result"]["operations"])
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        assert plan.status == "executing" and "rollback" not in plan.result

    get, observed = kube.get, []

    def observe(op):
        observed.append(op["name"])
        return get(op)

    with monkeypatch.context() as scoped:
        scoped.setattr(kube, "get", observe)
        scoped.setattr(kube, "mutate", lambda *a, **kw: pytest.fail("restart sent a mutation"))
        assert restarted.recover_after_restart() == [pid]
    assert observed == ["first", "second"]
    listed = rp.listing(1)
    parent, = listed["plans"]
    assert parent["status"] == "interrupted"
    assert [q["reason_code"] for q in listed["questions"]] == ["rollback_incomplete"]
    outcomes = parent["result"]["reconciliation"]["kubernetes"]
    assert [(r["op_index"], r["status"], r["observed"]) for r in outcomes] == [
        (0, "applied_unsettled", True), (1, "applied_unsettled", True)]

    # The current generation already approved this plan before the other worker's apply.
    kube.calls.clear()
    restarted.run(queued)
    assert restarted.commands.get(queued_command)["status"] == "cancelled"
    assert not kube.calls
    assert [q["reason_code"] for q in rp.listing(2)["questions"]] == ["target_unsettled_elsewhere"]

    seed(3)
    candidate, child, digest, _ = prepared(restarted, iid=3, names=("second",))
    kube.calls.clear()
    assert restarted.approve(candidate, digest, "operator")["status"] == "question"
    assert restarted.commands.get(child)["status"] == "cancelled"
    assert not kube.calls
    assert [q["reason_code"] for q in rp.listing(3)["questions"]] == ["target_unsettled_elsewhere"]

    seed(4)
    disjoint, child, digest, _ = prepared(restarted, iid=4, names=("unrelated",))
    assert restarted.approve(disjoint, digest, "operator")["status"] == "approved"
    restarted.run(disjoint)
    assert restarted.commands.get(child)["status"] == "succeeded"


@pytest.fixture
def late_control(monkeypatch):
    class Clock:
        now = datetime.now(timezone.utc)

    monkeypatch.setattr(lifecycle, "datetime", SimpleNamespace(now=lambda _tz: Clock.now))

    def change(iid, reason):
        with db.session() as s:
            if reason == "run_stopping":
                s.add(RunControl(incident_id=iid, state="stopping"))
            else:
                deadline = s.get(Incident, iid).evaluation_deadline
                deadline = deadline.replace(tzinfo=deadline.tzinfo or timezone.utc)
                assert Clock.now < deadline
                Clock.now = deadline + timedelta(microseconds=1)
    return change


def diagnostic_config():
    service_model = DependencyService if "read_user" in DependencyService.model_fields else create_model(
        "DiagnosticService", __base__=DependencyService, read_user=(str, ...))
    config = AppConfig(autonomy={"dependency_exec_enabled": False})
    config.autonomy.dependency_services = [service_model(
        name="trade-db", namespace="liveprobe-data", pod_name="trade-db-0",
        pod_selector={"app": "trade-db"}, read_user="diag")]
    return config


@pytest.mark.parametrize("phase", ["apply", "rollback"])
@pytest.mark.parametrize("reason", ["run_stopping", "skipped_after_deadline"])
def test_operator_blocks_when_control_changes_during_last_reservation_lookup(
        offline_store, operator_transport, late_control, monkeypatch, phase, reason):
    owner = "eval:round-5:driver"
    seed(evaluation_id="round-5", handoff={"evaluation_reservation": [
        {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1", "fields": ["/data/mode"]}]})
    transport = operator_transport
    config = diagnostic_config()
    commands = CommandService(config, None, transport.kube)
    svc = rp.PlanService(config, None, commands, SimpleNamespace(verify_after_plan=lambda *_a, **_kw: True))
    pid, cid, digest, _ = prepared(svc)
    if phase == "rollback":
        # A read refusal asks the real CommandService to compensate the already applied ConfigMap.
        prepared_read = {"type": "sql_read", "service": "trade-db", "identity": {"read_user": "diag"}}
        private, public = svc.bind_dependency(prepared_read, prepared_read)
        with db.session() as s:
            plan = s.get(RemediationPlan, pid)
            plan.steps = {"private": [private], "dependency": [public]}
            plan.plan_sha256 = digest = rp.sha({"command": digest, "diagnostic": public})
        monkeypatch.setattr(svc, "_dependency", lambda _: SimpleNamespace(
            execute=lambda _: {"outcome": "not_sent", "error": "read_failed"}))
    with db.session() as s:
        svc._set_claim(s.get(RemediationPlan, pid), owner)
    token = svc._driver.set(owner)
    try:
        assert svc.approve(pid, digest, "evaluation-auto", auto=True)["status"] == "approved"
    finally:
        svc._driver.reset(token)

    reservation_allows = evalguard.reservation_allows
    in_flight_checks = 0

    def lookup(inc, op, paths):
        nonlocal in_flight_checks
        with db.session() as s:
            command = s.get(OperatorCommand, cid)
            staged = command.result if phase == "apply" else command.rollback
        reserved = reservation_allows(inc, op, paths)
        if staged and staged.get("inflight") == 0:
            in_flight_checks += 1
            # The real adapter checks once before discovery and again just before PATCH.
            if in_flight_checks == 2:
                late_control(inc.id, reason)
        return reserved

    transport.requests.clear()
    monkeypatch.setattr(evalguard, "reservation_allows", lookup)
    svc.run(pid, owner=owner)
    assert in_flight_checks == 2
    actual_patches = [request for request in transport.requests if request == ("PATCH", False, False)]
    assert len(actual_patches) == (1 if phase == "rollback" else 0)
    command = commands.get(cid)
    assert command["status"] == "failed" and command["error"] == reason
    receipt = command["result" if phase == "apply" else "rollback"]
    assert receipt["inflight"] is None
    assert (receipt["failure"]["op_index"], receipt["failure"]["outcome"]) == (0, "not_sent")
    if phase == "rollback":
        assert rp.listing(1)["questions"][0]["reason_code"] == "rollback_incomplete"


@pytest.mark.parametrize("phase", ["apply", "compensation"])
@pytest.mark.parametrize("reason", ["run_stopping", "skipped_after_deadline"])
def test_typed_action_blocks_when_control_changes_at_final_read(
        offline_store, late_control, monkeypatch, phase, reason):
    transport, config = ExecKube(), cfg()
    transport.deployments["inventory"]["spec"]["template"]["metadata"]["annotations"] = {}
    apps = SimpleNamespace(patch_namespaced_deployment=lambda name, ns, ops:
                           transport.patch_deployment_json(ns, name, ops))
    kube = SafeActionKube(transport, None, apps, Conflict, cfg=config)
    with db.session() as s:
        inc = mk_incident(s)
        inc.evaluation_run_id = "round-5"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        inc.handoff = {"evaluation_reservation": [
            {"namespace": NS, "kind": "Deployment", "name": "inventory", "uid": "uid-inventory",
             "fields": ["/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt"]}]}
        bind_test_reservation(s, inc)
        s.add(Setting(key=f"incident_policy_mode:{inc.id}", value={"mode": "auto"}))
        action = propose_typed(s, config, kube, inc, "SIMPLE", "rollout_restart", "Deployment", "inventory")
        assert action.status in ("proposed", "pending_approval"), action.reason
        iid, aid = inc.id, action.id
        if action.status == "pending_approval":
            db.audit(s, "operator", "action_approved", inc.id, action_id=aid)

    intercepted = []
    if phase == "compensation":
        monkeypatch.setattr(actions, "verify", lambda *_a, **_kw: (False, {"ready": False}))

    def before_query(_conn, _cursor, sql, _parameters, *_args):
        at_adapter = actions._request_guard.get() is not actions._no_guard
        if at_adapter and "JOIN run_control" in sql and bool(transport.writes) == (phase == "compensation"):
            intercepted.append(iid)
            late_control(iid, reason)

    event.listen(db.engine(), "before_cursor_execute", before_query)
    try:
        result = run(kube, aid, config)
    finally:
        event.remove(db.engine(), "before_cursor_execute", before_query)
    assert intercepted == [iid]
    assert result.reason == reason
    assert len(transport.writes) == (1 if phase == "compensation" else 0)
    assert result.status == ("indeterminate" if phase == "compensation" else "denied")


@pytest.mark.parametrize("stop", [True, False])
def test_secret_rechecks_stop_between_dry_run_and_real_patch(offline_store, late_control, stop):
    seed(status="acting")
    requests = []
    response = SimpleNamespace(status=200, close=lambda: None, release_conn=lambda: None)

    def request(method, url, **_kwargs):
        requests.append((method, "dryRun=All" in url))
        if stop and len(requests) == 2:
            late_control(1, "run_stopping")
        return response

    api = SimpleNamespace(configuration=SimpleNamespace(debug=False, host="https://synthetic.invalid"),
                          update_params_for_auth=lambda *_: None,
                          rest_client=SimpleNamespace(pool_manager=SimpleNamespace(request=request)))
    writer = SecretWriter(api)
    service = CommandService(AppConfig(), Planner([secret_op()]), MemoryKube(), secret_writer=writer)
    plan = service.plan(service.create(1, "update one key")["id"])
    cid, digest = plan["id"], plan["plan_sha256"]
    assert service.confirm(cid, digest)["status"] == "awaiting_secret"
    result = service.secret_values(cid, digest, {"PASSWORD": "synthetic-round-five-input"}, writer)
    assert requests == [("PATCH", True), ("PATCH", True)] + ([] if stop else [("PATCH", False)])
    stored = service.get(cid)
    if stop:
        assert result["status"] == "failed"
        assert stored["result"]["inflight"] is None
        assert stored["result"]["failure"] == {"op_index": 0, "code": "run_stopping", "outcome": "not_sent"}
    else:
        assert result["status"] == "succeeded" and stored["result"]["accepted"] is True


@pytest.mark.parametrize("step_type", ["sql_read", "unbound_read_user", "diagnostics_stopped", "sql_config"])
def test_evaluation_auto_approval_allows_only_bound_diagnostic_reads_without_reservation(
        offline_store, monkeypatch, step_type):
    seed(evaluation_id="round-5")
    owner = "eval:round-5:driver"
    sends = []

    def send(namespace, pod, container, argv):
        sends.append((namespace, pod, container, argv))
        return 0, "name,setting\nmax_connections,100"

    pod = {"name": "trade-db-0", "uid": "db-uid", "phase": "Running", "labels": {"app": "trade-db"}}
    transport = SimpleNamespace(pods=lambda *_: pod, run=send)
    service = rp.PlanService(diagnostic_config(), None, None, None, dependency_transport=transport)
    monkeypatch.setattr(rp, "CONFIG", service.cfg)
    if "read_user" not in DependencyService.model_fields:
        # A1 merges first. The combined tree uses B's real prepare and execute with the fake transport.
        monkeypatch.setattr(service, "_dependency", lambda _: SimpleNamespace(
            prepare=lambda step: {**step, "identity": {"read_user": "diag", "pod": "trade-db-0", "uid": "db-uid"}},
            execute=lambda _: {"outcome": "applied", "diagnostic_read": True,
                               "output": send("liveprobe-data", "trade-db-0", "postgres",
                                              ["-U", "diag"])[1]}))
    executor = service._dependency("trade-db")
    prepared_read = executor.prepare({"type": "sql_read", "service": "trade-db",
                                      "sql": "SELECT name, setting FROM pg_settings WHERE name = 'max_connections'"})
    if step_type == "unbound_read_user":
        prepared_read["identity"].pop("read_user")
    elif step_type == "sql_config":
        prepared_read = {"type": "sql_config", "service": "trade-db",
                         "sql": "ALTER SYSTEM RESET work_mem"}
    private, public = service.bind_dependency(prepared_read, {"type": prepared_read["type"], "service": "trade-db"})
    token = service._driver.set(owner)
    try:
        with db.session() as s:
            if step_type in {"diagnostics_stopped", "sql_config"}:
                s.add(Setting(key=rp.SETTING, value={"dependency_exec_enabled": step_type == "sql_config"}))
            inc = s.get(Incident, 1)
            plan = rp.request(s, inc, reason="test", origin="engine")
            plan.status = "preparing"
            service._set_claim(plan, owner)
            plan.steps = {"private": [private], "dependency": [public]}
            plan.plan_sha256 = rp.sha(public)
            pid = plan.id
            assert service.approve_prepared(s, inc, plan)
    finally:
        service._driver.reset(token)
    service.run(pid, owner=owner)
    listed = rp.listing(1)
    parent = listed["plans"][0]
    if step_type == "sql_read":
        assert parent["status"] == "diagnosed" and parent["approved_by"] == "evaluation-auto"
        receipt, = parent["result"]["execution"]["dependency"]
        assert (receipt["diagnostic_read"], receipt["source"], receipt["output"]) == (
            True, "trade-db", "name,setting\nmax_connections,100")
        assert len(sends) == 1 and sends[0][3][sends[0][3].index("-U") + 1] == "diag"
        followup = listed["plans"][1]
        assert (followup["status"], followup["origin"], followup["parent_id"]) == ("planning", "diagnostic", pid)
        assert listed["questions"] == []
    else:
        assert parent["status"] == "question" and sends == []
        code = "evaluation_reservation_required" if step_type == "sql_config" else "dependency_step_rejected"
        assert [question["reason_code"] for question in listed["questions"]] == [code]


def test_plan_card_renders_per_operation_admission_drift_from_real_rollback(offline_store, monkeypatch):
    seed()
    service, kube = service_with_kube("first", "second")
    pid, cid, digest, _ = prepared(service, names=("first", "second"))
    assert service.approve(pid, digest, "operator")["status"] == "approved"
    mutate = kube.mutate

    def add_drift(op, before, after, *, dry_run=False):
        if op["name"] == "second" and not dry_run and after["data"]["mode"] == "new":
            after = copy.deepcopy(after)
            after["data"]["unexpected"] = "admission-added"
        return mutate(op, before, after, dry_run=dry_run)

    monkeypatch.setattr(kube, "mutate", add_drift)
    service.run(pid)
    command = service.commands.get(cid)
    assert command["error"] == "rollback_unreviewed_admission_drift"
    undone = {r["op_index"]: r for r in command["rollback"]["results"]}
    assert undone[0]["ok"] is True
    assert undone[1]["ok"] is False and undone[1]["approved_fields_restored"] is True
    assert undone[1]["status"] == "requires_review"
    assert not command["rollback"].get("failure")
    assert kube.objects[("v1", "ConfigMap", "dev", "first")]["data"] == {"mode": "old"}
    assert kube.objects[("v1", "ConfigMap", "dev", "second")]["data"] == {
        "mode": "old", "unexpected": "admission-added"}

    node = shutil.which("node")
    dashboard = Path(__file__).resolve().parents[2] / "dashboard"
    if not node or not (dashboard / "node_modules" / "typescript").is_dir():
        pytest.skip("dashboard Node dependencies unavailable")
    plan, = rp.listing(1)["plans"]
    render = r"""
        import assert from 'node:assert/strict';
        import { readFileSync } from 'node:fs';
        import { createRequire } from 'node:module';
        import { runInNewContext } from 'node:vm';
        import { createElement } from 'react';
        import { renderToStaticMarkup } from 'react-dom/server';
        import ts from 'typescript';
        const plan = JSON.parse(readFileSync(0, 'utf8'));
        const { outputText } = ts.transpileModule(readFileSync('src/PlanCards.tsx', 'utf8'), {
          compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS },
        });
        const exports = {};
        const require = createRequire(import.meta.url);
        runInNewContext(outputText, { exports, require: id => id.startsWith('.') ? {} : require(id) });
        const markup = renderToStaticMarkup(createElement(exports.PlanSteps, { plan }));
        const [first, second] = [...markup.matchAll(/<li>(.*?)<\/li>/gs)].map(match => match[1])
          .filter(row => row.includes('class="step-progress"'));
        assert.match(first, /dev\/first.*badge ok">되돌리기 확인<\/span>/s);
        assert.doesNotMatch(first, /되돌리기 확인 필요|rollback_unreviewed_admission_drift/);
        assert.match(second, /dev\/second.*승인한 필드만 되돌림 · 되돌리기 확인 필요 \(rollback_unreviewed_admission_drift\)/s);
        assert.doesNotMatch(second, /badge ok">되돌리기 확인/);
    """
    result = subprocess.run([node, "--input-type=module", "-e", render], input=json.dumps(plan), text=True,
                            capture_output=True, cwd=dashboard, timeout=15)
    assert result.returncode == 0, result.stderr
