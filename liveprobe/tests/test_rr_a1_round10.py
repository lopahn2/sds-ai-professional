from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from app import command_api, db, main, remediation_plans as rp
from app.actions import propose_typed
from app.auth import require_user
from app.commands import CommandService
from app.config import AppConfig, Settings
from app.evalguard import quarantine_key
from app.models import Action, Incident, Setting
from app.secret_writer import SecretWriter
from test_p15_commands import MemoryKube, Planner
from test_p15_secret_writer import secret_op
from test_rr_a1_execution import offline_store, prepared, seed
from test_rr_a1_round4 import operator_transport, with_read_step
from test_rr_a1_round5 import diagnostic_config
from test_typed_actions import ExecKube, V1, cfg, mk_incident, run

pytestmark = pytest.mark.autonomy


def test_startup_recovery_blocks_writes_and_preserves_new_secret_receipt(offline_store, monkeypatch):
    from app import app_errors, change_api, dependency_exec, engine, interpret, k8s, llm, rag, rag_model, watcher
    from app.operator_kube import OperatorKube

    seed()
    sends = []

    def request(method, url, **_kwargs):
        sends.append((method, "dryRun=All" in url))
        return SimpleNamespace(status=204, close=lambda: None, release_conn=lambda: None)

    api = SimpleNamespace(configuration=SimpleNamespace(debug=False, host="https://synthetic.invalid"),
                          update_params_for_auth=lambda *_: None,
                          rest_client=SimpleNamespace(pool_manager=SimpleNamespace(request=request)))
    writer = SecretWriter(api)
    config = AppConfig()
    settings = Settings(_env_file=None, hubble_relay=None, admission_audit_log_file=None)
    planner = Planner([secret_op()])
    operator = MemoryKube()
    service = CommandService(config, planner, operator, secret_writer=writer)
    stale = service.create(1, "interrupted planning")["id"]
    reconciled = Event()
    resume = Event()
    recover = command_api.recover_pending_commands

    def paused_recovery():
        reconciled.set()
        assert resume.wait(10)
        recover()

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("offline fixture")

    def idle_worker(*_args, **_kwargs):
        return SimpleNamespace(start=lambda: None)

    def idle_engine(_cfg, _settings, _kube, provider, _rag):
        return SimpleNamespace(provider=provider, attach_executor=lambda _: False, on_signal=lambda _: None,
                               recover_on_startup=lambda: None, start=lambda: None)

    monkeypatch.setitem(main.STATE, "background_requested", True)
    for key in ("ready", "plans", "plan_worker", "commands", "secret_writer", "kube", "engine", "watchers",
                "app_errors", "interpret", "profile"):
        monkeypatch.setitem(main.STATE, key, None)
    monkeypatch.setitem(main.app.dependency_overrides, require_user, lambda: "operator")
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "get_app_config", lambda: config)
    monkeypatch.setattr(rp, "CONFIG", config)
    monkeypatch.setattr("app.safety._PROFILE", "assessment")
    monkeypatch.setattr(rag_model, "IsolatedEmbedder", lambda *_: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(rag, "index_runbooks", unavailable)
    monkeypatch.setattr(k8s, "Kube", lambda **_: operator)
    monkeypatch.setattr(llm, "make_provider", lambda *_: planner)
    monkeypatch.setattr(engine, "Engine", idle_engine)
    monkeypatch.setattr(change_api, "setup_changes", lambda *_: None)
    monkeypatch.setattr(OperatorKube, "from_token_file", lambda _: operator)
    monkeypatch.setattr(SecretWriter, "from_token_file", lambda _: writer)
    monkeypatch.setattr(dependency_exec.KubeExec, "from_token_file", unavailable)
    monkeypatch.setattr(interpret, "InterpretWorker", idle_worker)
    monkeypatch.setattr(rp.PlanWorker, "start", lambda _: None)
    monkeypatch.setattr(watcher, "Watchers", idle_worker)
    monkeypatch.setattr(app_errors, "AppErrorWatcher", idle_worker)
    monkeypatch.setattr(command_api, "recover_pending_commands", paused_recovery)

    client = TestClient(main.app)
    path = "/api/incidents/1/commands"
    with ThreadPoolExecutor(max_workers=1) as worker:
        startup = worker.submit(main._start_background)
        try:
            assert reconciled.wait(5)
            for url, body in [
                (path, {"instruction": "update one key"}),
                ("/api/commands/1/confirm", {"plan_sha256": "a" * 64}),
                ("/api/commands/1/cancel", None),
                ("/api/commands/1/rollback", {"plan_sha256": "a" * 64}),
                ("/api/commands/1/secret-values", None),
                ("/api/plans/1/approve", {"plan_sha256": "a" * 64}),
                ("/api/plans/1/reject", None),
                ("/api/incidents/1/questions/1/answer", {"answer": "다시 조사"}),
                ("/api/incidents/1/messages", {"body": "다시 조사"}),
            ]:
                response = client.post(url, json=body)
                assert (response.status_code, response.json()) == (503, {"detail": "starting"}), url
            assert main.STATE["commands"] is main.STATE["plans"] is main.STATE["secret_writer"] is None
            assert [row["id"] for row in service.list(1)] == [stale]
            assert sends == []
        finally:
            resume.set()
        startup.result(timeout=5)
    assert service.get(stale)["error"] == "process_restarted_outcome_requires_inspection"

    created = client.post(path, json={"instruction": "update one key"})
    assert created.status_code == 201
    cid = created.json()["command"]["id"]
    command = service.get(cid)
    binding = {"plan_sha256": command["plan_sha256"]}
    assert client.post(f"/api/commands/{cid}/confirm", json=binding).json()["status"] == "awaiting_secret"
    response = client.post(f"/api/commands/{cid}/secret-values",
                           json={**binding, "values": {"PASSWORD": "synthetic-only"}})
    assert response.status_code == 200
    assert sends == [("PATCH", True), ("PATCH", True), ("PATCH", False)]
    receipt = {"keys": ["PASSWORD"], "accepted": True}
    assert response.json() == {"status": "succeeded", "keys": ["PASSWORD"]}
    assert service.get(cid)["result"] == receipt
    recover()
    assert service.get(cid)["result"] == receipt


@pytest.mark.parametrize("store", ["offline_store", "db_url"], ids=["sqlite", "postgresql"])
@pytest.mark.parametrize("phase", ["apply", "rollback"])
@pytest.mark.parametrize("late_change", ["workload", "indirect_workload", "case_workload", "case_resource",
                                        "network", "classification"])
def test_plan_fences_late_quarantine_and_authority_at_final_read(request, store, operator_transport, monkeypatch,
                                                                phase, late_change):
    request.getfixturevalue(store)
    seed()
    transport = operator_transport
    config = diagnostic_config() if phase == "rollback" else AppConfig()
    commands = CommandService(config, None, transport.kube)
    service = rp.PlanService(config, None, commands, None)
    pid, cid, digest, _ = prepared(service)
    if phase == "rollback":
        digest = with_read_step(service, pid, lambda _: {"outcome": "not_sent", "error": "read_failed"}, monkeypatch)
    assert service.approve(pid, digest, "operator")["status"] == "approved"
    transport.requests.clear()
    injected = False
    dry_run_completed = False
    auth_ready = False

    def after_request(method, discovery, dry_run):
        nonlocal dry_run_completed
        if (method, discovery, dry_run) == ("PATCH", False, True):
            dry_run_completed = phase == "apply" or transport.object["data"]["mode"] == "new"

    def refresh_auth(_sdk_config):
        nonlocal auth_ready
        if dry_run_completed:
            auth_ready = True

    def before_query(_conn, _cursor, sql, _parameters, *_args):
        nonlocal injected
        if not auth_ready or injected or "JOIN run_control" not in sql or "remediation_plans" not in sql:
            return
        injected = True
        with db.session() as s:
            if late_change in {"workload", "indirect_workload"}:
                workload = "inventory-1" if late_change == "workload" else "other"
                s.add(Setting(key=quarantine_key("dev", workload), value={"namespace": "dev", "workload": workload}))
            elif late_change in {"case_workload", "case_resource"}:
                # Neither case identifies the incident's own workload. The request is what overlaps.
                value = {"workloads": ["dev/other"]} if late_change == "case_workload" else {
                    "mutable_resources": [{"namespace": "dev", "kind": "ConfigMap", "name": "first",
                                           "fields": ["/data"]}]}
                s.add(Setting(key="evaluation-quarantine:round-10", value=value))
            elif late_change == "network":
                s.get(Incident, 1).signal_reasons = ["NetworkDrop"]
            else:
                s.get(Incident, 1).handoff = {"handoff_classification": {"class": "authority_boundary"}}

    sdk_config = transport.kube.api_client.configuration
    monkeypatch.setattr(sdk_config, "api_key", {"authorization": "synthetic-credential"})
    monkeypatch.setattr(sdk_config, "refresh_api_key_hook", refresh_auth)
    monkeypatch.setattr(transport, "after_request", after_request)
    event.listen(db.engine(), "before_cursor_execute", before_query)
    try:
        service.run(pid)
    finally:
        event.remove(db.engine(), "before_cursor_execute", before_query)

    assert injected
    assert transport.requests.count(("PATCH", False, False)) == int(phase == "rollback")
    command = commands.get(cid)
    receipt = command["result" if phase == "apply" else "rollback"]
    expected = "authority_boundary" if late_change in {"network", "classification"} else "evaluation_quarantined"
    assert receipt["failure"]["op_index"] == 0
    assert receipt["failure"]["code"] == expected
    assert receipt["failure"]["outcome"] == "not_sent"
    assert receipt["inflight"] is None
    if phase == "rollback":
        assert command["result"]["operations"][0]["verified"]
        assert not receipt["results"]
        assert rp.listing(1)["questions"][0]["reason_code"] == "rollback_incomplete"
    else:
        assert not receipt["operations"]


@pytest.mark.parametrize("scope, mode", [("global", "suggest_only"), ("incident", "handoff"),
                                         ("incident", "suggest_only")])
@pytest.mark.parametrize("boundary, sent", [("first_apply", []), ("consumer_apply", ["ConfigMap"]),
                                            ("first_compensation", ["ConfigMap", "Deployment"]),
                                            ("consumer_compensation", ["ConfigMap", "Deployment", "ConfigMap"])])
def test_typed_action_fences_policy_at_each_send(offline_store, monkeypatch, scope, mode, boundary, sent):
    kube, config = ExecKube(), cfg()
    with db.session() as s:
        incident = mk_incident(s)
        action = propose_typed(s, config, kube, incident, "SIMPLE", "configmap_restore", "ConfigMap",
                               "inventory-config", {"version": V1})
        assert action.status == "proposed"
        iid, aid = incident.id, action.id
    policy_key = "policy_mode" if scope == "global" else f"incident_policy_mode:{iid}"
    injected = False

    def tighten_policy():
        nonlocal injected
        assert not injected
        with db.session() as s:
            assert s.get(Action, aid).status == "executing"
            s.add(Setting(key=policy_key, value={"mode": mode}))
        injected = True

    patch = kube.patch_configmap_json

    def patch_configmap(*args):
        result = patch(*args)
        if boundary.startswith("consumer_") and len(kube.writes) == len(sent):
            tighten_policy()
        return result

    def fail_verification(*_args, **_kwargs):
        if boundary == "first_compensation":
            tighten_policy()
        return False, {"ready": False}

    def before_controls(_conn, _cursor, sql, _parameters, *_args):
        if boundary == "first_apply" and not injected and "FROM incidents LEFT OUTER JOIN run_control" in sql:
            tighten_policy()

    monkeypatch.setattr(kube, "patch_configmap_json", patch_configmap)
    monkeypatch.setattr("app.actions.verify", fail_verification)
    event.listen(db.engine(), "before_cursor_execute", before_controls)
    try:
        result = run(kube, aid, config)
    finally:
        event.remove(db.engine(), "before_cursor_execute", before_controls)

    assert [entry[1] for entry in kube.writes] == sent
    assert injected
    assert result.reason == "authority_boundary"
    with db.session() as s:
        action = s.get(Action, aid)
        assert action.after_state["skipped"] == "authority_boundary"
        if boundary == "first_apply":
            assert result.status == "denied" and not action.executed and "applied" not in action.params
            assert action.after_state["write_outcome"] == "not_sent"
        else:
            assert result.status == "indeterminate" and action.executed
            assert action.after_state["write_outcome"] == "unknown"
            assert action.after_state["skipped_write_outcome"] == "not_sent"
            assert action.params["applied"]["configmap_resourceVersion"]
            assert ("restarted_at" in action.params["applied"]) == boundary.endswith("compensation")
        assert ("compensation" in action.params) == (boundary == "consumer_compensation")
