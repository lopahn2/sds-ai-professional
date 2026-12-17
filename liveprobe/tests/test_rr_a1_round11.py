import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from runpy import run_path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from kubernetes import client
from sqlalchemy import event, select

from app import actions, db, remediation_plans as rp
from app.actions import SafeActionKube, propose_typed
from app.commands import CommandService
from app.config import AppConfig
from app.models import Action, Incident, OperatorCommand, RemediationPlan, RunEvent, Setting
from app.operator_kube import OperatorKube
from test_p15_commands import operation
from test_rr_a1_execution import offline_store, seed, service_with_kube
from test_rr_a1_upgrade import legacy, legacy_command, legacy_incident, legacy_plan, sql
from test_typed_actions import Conflict, ExecKube, NS, V1, cfg, json_patch, mk_incident, run

pytestmark = pytest.mark.autonomy


@pytest.fixture
def two_deployments(monkeypatch):
    objects = {
        name: {"apiVersion": "apps/v1", "kind": "Deployment",
               "metadata": {"namespace": "dev", "name": name, "uid": name, "resourceVersion": "1"},
               "spec": {"replicas": 1}}
        for name in ("first", "second")
    }
    requests = []
    after_patch = SimpleNamespace(callback=lambda *_: None)

    def request(method, url, *, body=None, **_kwargs):
        target = urlsplit(url)
        name = target.path.rsplit("/", 1)[-1]
        if target.path == "/apis/apps/v1":
            payload = {"kind": "APIResourceList", "groupVersion": "apps/v1", "resources": [
                {"name": "deployments", "kind": "Deployment", "namespaced": True}]}
        elif method == "GET":
            payload = objects[name]
        else:
            assert method == "PATCH"
            dry_run = parse_qs(target.query).get("dryRun") == ["All"]
            requests.append((name, dry_run))
            payload = json_patch(objects[name], json.loads(body))
            payload["metadata"]["resourceVersion"] = str(int(payload["metadata"]["resourceVersion"]) + 1)
            if not dry_run:
                objects[name] = payload
            after_patch.callback(name, dry_run)
        return SimpleNamespace(status=200, data=json.dumps(payload).encode())

    api = client.ApiClient()
    monkeypatch.setattr(api.rest_client, "pool_manager", SimpleNamespace(request=request))
    with api:
        yield OperatorKube(api), requests, after_patch


@pytest.mark.parametrize("store", ["offline_store", "db_url"], ids=["sqlite", "postgresql"])
@pytest.mark.parametrize("path", ["plan", "operator"])
@pytest.mark.parametrize("late_change", ["second_target_quarantine", "high_risk_switch_first", "high_risk_switch_second"])
def test_command_fences_all_approved_targets_and_current_policy(request, store, two_deployments, monkeypatch,
                                                               path, late_change):
    request.getfixturevalue(store)
    monkeypatch.setattr("app.safety._PROFILE", "assessment")
    seed()
    high_risk = late_change.startswith("high_risk")
    after_first_patch = late_change.endswith("second")
    with db.session() as s:
        s.get(Incident, 1).severity_level = "HIGH_RISK" if high_risk else "NORMAL"
    kube, requests, after_patch = two_deployments
    config = AppConfig()
    commands = CommandService(config, None, kube)
    plans = rp.PlanService(config, None, commands, None)
    cid = commands.create(1, "Scale two Deployments")["id"]
    operations = [{"op": "scale", "apiVersion": "apps/v1", "kind": "Deployment", "namespace": "dev",
                   "name": name, "replicas": 2} for name in ("first", "second")]
    cmd = commands.plan_given(cid, {"summary_ko": "테스트 계획", "operations": operations})
    assert cmd["status"] == "awaiting_confirmation", cmd["error"]
    if path == "plan":
        with db.session() as s:
            plan = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
            plan.envelope = rp.plan_envelope(operations, [], cmd["side_effects"])
            plan.command_id, plan.plan_sha256 = cid, rp.sha({"command": cmd["plan_sha256"], "envelope": plan.envelope})
            plan.status = "awaiting_approval"
            pid, digest = plan.id, plan.plan_sha256
        assert plans.approve(pid, digest, "operator")["status"] == "approved"
    else:
        assert commands.confirm(cid, cmd["plan_sha256"])["status"] == "executing"

    requests.clear()
    authenticated = False
    injected = False

    def change_controls():
        nonlocal injected
        assert not injected
        with db.session() as s:
            if high_risk:
                s.add(Setting(key="autonomy", value={"plans_enabled": False}))
            else:
                s.add(Setting(key="evaluation-quarantine:round-11", value={"workloads": ["dev/second"]}))
        injected = True

    def refresh_auth(_config):
        nonlocal authenticated
        authenticated = requests == [("first", True)]

    def before_query(_conn, _cursor, sql, _parameters, *_args):
        if not after_first_patch and authenticated and not injected and (
                "JOIN run_control" in sql or "FROM run_control" in sql):
            change_controls()

    sdk_config = kube.api_client.configuration
    monkeypatch.setattr(sdk_config, "api_key", {"authorization": "synthetic-credential"})
    monkeypatch.setattr(sdk_config, "refresh_api_key_hook", refresh_auth)
    if after_first_patch:
        after_patch.callback = lambda name, dry_run: change_controls() if name == "first" and not dry_run else None
    event.listen(db.engine(), "before_cursor_execute", before_query)
    try:
        if path == "plan":
            plans.run(pid)
        else:
            commands.execute(cid)
    finally:
        event.remove(db.engine(), "before_cursor_execute", before_query)

    assert injected
    assert [name for name, dry_run in requests if not dry_run] == (["first"] if after_first_patch else [])
    receipt = commands.get(cid)["result"]
    expected = ("plans_disabled" if path == "plan" else "authority_boundary") if high_risk else "evaluation_quarantined"
    assert receipt["failure"]["code"] == expected
    assert receipt["failure"]["op_index"] == int(after_first_patch)
    assert receipt["failure"]["outcome"] == "not_sent"
    assert receipt["inflight"] is None
    assert [item["verified"] for item in receipt["operations"]] == ([True] if after_first_patch else [])


@pytest.mark.parametrize("store", ["offline_store", "db_url"], ids=["sqlite", "postgresql"])
@pytest.mark.parametrize("boundary, sent", [
    ("first_apply", []), ("consumer_apply", ["ConfigMap"]), ("first_compensation", ["ConfigMap", "Deployment"]),
    ("consumer_compensation", ["ConfigMap", "Deployment", "ConfigMap"]),
])
@pytest.mark.parametrize("late_change", ["quarantine", "high_risk_switch"])
def test_typed_fences_quarantine_and_current_policy_at_apply_and_compensation(request, store, monkeypatch,
                                                                              boundary, sent, late_change):
    request.getfixturevalue(store)
    monkeypatch.setattr("app.safety._PROFILE", "assessment")
    transport, config = ExecKube(), cfg()
    high_risk = late_change == "high_risk_switch"

    def patch_configmap(name, ns, ops):
        response = transport.patch_configmap_json(ns, name, ops)
        if high_risk and boundary == "consumer_apply":
            change_controls()
        return response

    core = SimpleNamespace(read_namespaced_config_map=lambda name, ns: transport.get_configmap(ns, name),
                           patch_namespaced_config_map=patch_configmap)
    apps = SimpleNamespace(patch_namespaced_deployment=lambda name, ns, ops:
                           transport.patch_deployment_json(ns, name, ops))
    kube = SafeActionKube(transport, core, apps, Conflict, cfg=config)
    with db.session() as s:
        s.add(Setting(key="autonomy", value={"plans_enabled": True}))
        incident = mk_incident(s, level="HIGH_RISK" if high_risk else "SIMPLE")
        action = propose_typed(s, config, kube, incident, incident.severity_level, "configmap_restore", "ConfigMap",
                               "inventory-config", {"version": V1})
        assert action.status == ("pending_approval" if high_risk else "proposed")
        iid, aid = incident.id, action.id
        if high_risk:
            db.audit(s, "operator", "action_approved", iid, action_id=aid)

    injected = False

    def change_controls():
        nonlocal injected
        with db.session() as s:
            assert s.get(Action, aid).status == "executing"
            if high_risk:
                s.get(Setting, "autonomy").value = {"plans_enabled": False}
            else:
                s.add(Setting(key="evaluation-quarantine:round-11", value={"mutable_resources": [
                    {"namespace": NS, "kind": "Deployment", "name": "inventory"}]}))
        injected = True

    def before_query(_conn, _cursor, sql, _parameters, *_args):
        if (not injected and actions._request_guard.get() is not actions._no_guard and "JOIN run_control" in sql
                and len(transport.writes) == len(sent)):
            change_controls()

    monkeypatch.setattr(actions, "verify", lambda *_a, **_kw: (False, {"ready": False}))
    event.listen(db.engine(), "before_cursor_execute", before_query)
    try:
        result = run(kube, aid, config)
    finally:
        event.remove(db.engine(), "before_cursor_execute", before_query)

    assert injected
    assert [entry[1] for entry in transport.writes] == sent
    expected = "authority_boundary" if high_risk else "evaluation_quarantined"
    assert result.reason == expected
    with db.session() as s:
        action = s.get(Action, aid)
        assert action.after_state["skipped"] == expected
        assert result.status == ("indeterminate" if sent else "denied")
        assert action.executed is bool(sent)
        if sent:
            assert action.after_state["skipped_write_outcome"] == "not_sent"
            assert action.params["applied"]["configmap_resourceVersion"]
            assert ("compensation" in action.params) == (boundary == "consumer_compensation")
        else:
            assert action.after_state["write_outcome"] == "not_sent"
            assert "applied" not in action.params


def assert_policy_change_reprepares(monkeypatch, pid, cid, old_digest):
    service, kube = service_with_kube("first")
    questions = rp.listing(1)["questions"]
    assert len(questions) == 1
    question = questions[0]
    assert (question["status"], question["reason_code"], question["plan_id"]) == ("open", "policy_changed", pid)
    text = rp.server_question_text("policy_changed", {"known_ko": [], "missing_ko": []})
    with db.session() as s:
        assert (s.get(Incident, 1).status, s.get(Incident, 1).status_reason) == ("awaiting_operator", text)
        assert s.get(OperatorCommand, cid).status == "cancelled"
        raised = s.scalar(select(RunEvent).where(RunEvent.kind == "operator_question", RunEvent.incident_id == 1))
        assert raised.detail == {"question_id": question["id"], "reason_code": "policy_changed"}

    with pytest.raises(rp.PlanError, match="plan_not_approvable"):
        service.approve(pid, old_digest, "operator")
    service.run(pid)
    assert service.tick() == 0
    assert kube.calls == []

    # The new planner has only a safe Kubernetes operation. The invalid 0013 dependency is never prepared.
    from test_remediation_plans import Engine, Planner, output
    service.engine = Engine()
    service.provider = Planner(output(kubernetes_operations=[operation(namespace="dev", name="first")]))
    monkeypatch.setattr(service, "_dependency", lambda _: pytest.fail("legacy dependency prepared or sent"))
    new_id = service.answer(1, question["id"], "다시 조사", "operator")["plan_id"]
    assert service.tick() == 1
    with db.session() as s:
        new_plan = s.get(RemediationPlan, new_id)
        assert (new_plan.parent_id, new_plan.status) == (pid, "awaiting_approval")
        assert not new_plan.steps["dependency"]
        new_digest = new_plan.plan_sha256
    assert new_id != pid and new_digest != old_digest
    with pytest.raises(rp.PlanError, match="plan_hash_mismatch"):
        service.approve(new_id, old_digest, "operator")
    assert all(dry for _, dry in kube.calls)
    assert service.approve(new_id, new_digest, "operator")["status"] == "approved"
    service.run(new_id)
    assert kube.calls.count(("patch", False)) == 1


def test_policy_changed_migration_question_prepares_new_hash(offline_store, monkeypatch):
    seed()
    cid, pid, digest = 51, 101, "b" * 64
    with db.session() as s:
        s.add(OperatorCommand(id=cid, incident_id=1, actor="liveprobe-ai", instruction="legacy",
                              status="cancelled", error="policy_changed"))
        step = {"type": "sql_read", "service": "trade-db", "sql": "SELECT deliberately_unapproved"}
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        s.add(RemediationPlan(id=pid - 1, incident_id=1, origin="engine", status="failed", created_at=old))
        s.add(RemediationPlan(id=pid, incident_id=1, command_id=cid, origin="engine", status="superseded",
                              reason="policy_changed", loop_index=8, created_at=old,
                              plan_sha256=digest, steps={"dependency": [step]}))
    path = Path(__file__).resolve().parents[1] / "alembic/versions/0014_plan_execution_safety.py"
    migration = run_path(str(path))
    with db.engine().begin() as connection:
        migration["_open_policy_change_questions"](connection, rp.server_question_text(
            "policy_changed", {"known_ko": [], "missing_ko": []}))
    assert_policy_change_reprepares(monkeypatch, pid, cid, digest)


def test_confirmed_legacy_child_requires_review_without_repreparing(offline_store, monkeypatch):
    seed()
    command = {"operations": [operation(namespace="dev", name="first")]}
    with db.session() as s:
        s.add(OperatorCommand(id=51, incident_id=1, actor="liveprobe-ai", instruction="legacy",
                              status="awaiting_confirmation", plan=command))
        s.add(RemediationPlan(id=101, incident_id=1, command_id=51, status="interrupted", origin="engine",
                              reason="upgrade_reconciliation"))
        s.add(RunEvent(incident_id=1, seq=1, kind="command_confirmed", summary="confirmed",
                       detail={"command_id": 51}))
    service, kube = service_with_kube("first")
    reads = []
    get = kube.get

    def observe(op):
        reads.append(op["name"])
        return get(op)

    monkeypatch.setattr(kube, "get", observe)
    assert service.recover_after_restart() == [101]
    assert service.tick() == 0
    assert reads == ["first"] and kube.calls == []
    assert [q["reason_code"] for q in rp.listing(1)["questions"]] == ["rollback_incomplete"]


@legacy
@pytest.mark.parametrize("child_confirmed", [False, True], ids=["unsent", "confirmation-event"])
def test_0014_only_unsent_dependency_plan_can_reprepare(db_url, monkeypatch, child_confirmed):
    legacy_incident(1, "dev/inventory")
    cid, pid = 51, 101
    legacy_command(cid, 1, "awaiting_confirmation")
    step = {"type": "sql_read", "service": "trade-db", "sql": "SELECT deliberately_unapproved"}
    legacy_plan(pid, 1, "awaiting_approval", steps={"dependency": [step]}, command_id=cid)
    if child_confirmed:
        sql("""
            INSERT INTO run_events (incident_id, seq, kind, summary, detail)
            VALUES (1, 1, 'command_confirmed', 'confirmed', jsonb_build_object('command_id', :cid))
        """, cid=cid)
    db.run_migrations(db_url)
    if child_confirmed:
        assert sql("SELECT status, reason FROM remediation_plans") == [("interrupted", "upgrade_reconciliation")]
        assert sql("SELECT status FROM operator_commands") == [("awaiting_confirmation",)]
        assert rp.listing(1)["questions"] == []
        service, kube = service_with_kube("first")
        assert service.recover_after_restart() == [pid]
        assert service.tick() == 0 and kube.calls == []
        assert [q["reason_code"] for q in rp.listing(1)["questions"]] == ["rollback_incomplete"]
    else:
        assert sql("SELECT status, reason FROM remediation_plans") == [("superseded", "policy_changed")]
        assert_policy_change_reprepares(monkeypatch, pid, cid, "b" * 64)
