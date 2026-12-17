import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import urllib3
from kubernetes import client
from sqlalchemy import event
from urllib3.exceptions import ProtocolError

from app import db, remediation_plans as rp
from app.actions import SafeActionKube, propose_typed
from app.commands import CommandService
from app.config import AppConfig, Settings
from app.engine import Engine
from app.k8s import Kube
from app.models import Action
from app.operator_kube import OperatorKube
from test_rr_a1_execution import bind_test_reservation, offline_store, prepared, seed
from test_rr_a1_round4 import block_next_write, operator_transport, with_read_step
from test_rr_a1_round5 import diagnostic_config
from test_typed_actions import Conflict, ExecKube, NS, V1, cfg, mk_incident, run

pytestmark = pytest.mark.autonomy


@pytest.mark.parametrize("phase", ["apply", "compensation"])
def test_configmap_checks_both_patch_paths_before_any_write(offline_store, monkeypatch, phase):
    observer, config = ExecKube(), cfg()
    core = SimpleNamespace(
        read_namespaced_config_map=lambda name, ns: observer.get_configmap(ns, name),
        patch_namespaced_config_map=lambda name, ns, ops: observer.patch_configmap_json(ns, name, ops),
    )
    apps = SimpleNamespace(patch_namespaced_deployment=lambda name, ns, ops: observer.patch_deployment_json(ns, name, ops))
    kube = SafeActionKube(observer, core, apps, Conflict, cfg=config)
    engine = Engine(config, Settings(), observer, None, None)
    engine.exec_kube = kube
    template = observer.deployments["inventory"]["spec"]["template"]["metadata"]
    assert "annotations" not in template
    if phase == "compensation":
        template["annotations"] = {}

        def verification_failed(*_args, **_kwargs):
            observer.deployments["inventory"]["spec"]["template"]["metadata"].pop("annotations")
            return False, {"ready": False}

        monkeypatch.setattr("app.actions.verify", verification_failed)
    with db.session() as s:
        incident = mk_incident(s)
        incident.status = "analyzing"
        incident.evaluation_run_id = "round-8"
        incident.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        incident.handoff = {"evaluation_reservation": [
            {"namespace": NS, "kind": "ConfigMap", "name": "inventory-config", "uid": "cm-uid", "fields": ["/data"]},
            {"namespace": NS, "kind": "Deployment", "name": "inventory", "uid": "uid-inventory", "fields": [
                "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt"]},
        ]}
        bind_test_reservation(s, incident)
        action = propose_typed(s, config, kube, incident, "SIMPLE", "configmap_restore", "ConfigMap",
                               "inventory-config", {"version": V1})
        assert action.status == "proposed", action.reason
        iid, aid = incident.id, action.id

    result = engine.run_action(iid, aid, "evaluation-auto")
    reason = "evaluation_reservation_required"
    assert result.reason == reason
    assert [entry[1] for entry in observer.writes] == ([] if phase == "apply" else ["ConfigMap", "Deployment"])
    with db.session() as s:
        action = s.get(Action, aid)
        assert action.after_state["skipped"] == reason
        if phase == "apply":
            assert result.status == "denied" and not action.executed and "applied" not in action.params
            assert action.after_state["write_outcome"] == "not_sent"
        else:
            assert result.status == "indeterminate" and action.executed and "compensation" not in action.params
            assert action.after_state["write_outcome"] == "unknown"
    view = rp.listing(iid)
    assert [q["reason_code"] for q in view["questions"]] == [reason if phase == "apply" else "rollback_incomplete"]
    assert view["plans"] == []


def typed_executor(observer, tmp_path, config):
    token_path = tmp_path / "test-token"
    token_path.write_text("synthetic-credential")
    observer.client = client
    return Kube.executor(observer, str(token_path), cfg=config)


@pytest.fixture
def fake_connection_pool(monkeypatch):
    # urllib3 handles retry and redirect logic normally. Only the individual wire attempt is fake.
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "synthetic.invalid")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.delenv("no_proxy", raising=False)

    def install(reply):
        def make_request(_pool, _connection, method, url, *, body=None, **kwargs):
            return reply(method, url, body, **kwargs)

        monkeypatch.setattr(urllib3.HTTPSConnectionPool, "_make_request", make_request)

    return install


@pytest.mark.parametrize("change", ["run_stopping", "skipped_after_deadline"])
def test_typed_delete_does_not_replay_lost_response(offline_store, tmp_path, fake_connection_pool, change):
    observer, config = ExecKube(), cfg()
    kube = typed_executor(observer, tmp_path, config)
    with db.session() as s:
        incident = mk_incident(s)
        incident.evaluation_run_id = "round-8"
        incident.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        incident.handoff = {"evaluation_reservation": [
            {"namespace": NS, "kind": "Pod", "name": "inventory-aaa-1", "uid": "pod-uid-1", "fields": ["/"]},
        ]}
        bind_test_reservation(s, incident)
        action = propose_typed(s, config, kube, incident, "SIMPLE", "pod_delete", "Pod", "inventory-aaa-1")
        assert action.status == "proposed", action.reason
        iid, aid = incident.id, action.id

    sends = []

    def wire(method, path, body, **_kwargs):
        options = json.loads(body)
        sends.append((method, path, options["preconditions"]))
        if len(sends) == 1:
            block_next_write(iid, change)
            raise ProtocolError("synthetic lost response")
        return urllib3.HTTPResponse(status=200, body=b'{"kind":"Status","status":"Success"}')

    fake_connection_pool(wire)
    result = run(kube, aid, config)
    assert sends == [("DELETE", f"/api/v1/namespaces/{NS}/pods/inventory-aaa-1",
                      {"uid": "pod-uid-1", "resourceVersion": "50"})]
    assert result.status == "indeterminate"
    with db.session() as s:
        assert s.get(Action, aid).after_state == {"write_outcome": "unknown"}


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
@pytest.mark.parametrize("adapter", ["typed", "operator"])
def test_sdk_mutations_do_not_follow_redirects(tmp_path, fake_connection_pool, method, adapter):
    if adapter == "typed":
        api = typed_executor(ExecKube(), tmp_path, cfg())._core.api_client
    else:
        config = client.Configuration(host="https://synthetic.invalid")
        api = OperatorKube(client.ApiClient(config)).api_client
    sends = []

    def wire(verb, path, _body, **_kwargs):
        sends.append((verb, path))
        return urllib3.HTTPResponse(status=307, body=b"{}", headers={"Location": "/unexpected-target"})

    fake_connection_pool(wire)
    with api, pytest.raises(client.ApiException) as error:
        api.call_api("/original-target", method, body={"data": {}}, response_types_map={})
    assert error.value.status == 307
    assert sends == [(method, "/original-target")]


@pytest.mark.parametrize("phase", ["apply", "rollback"])
def test_operator_records_lost_patch_outcome(offline_store, operator_transport, monkeypatch, phase):
    seed()
    config = diagnostic_config() if phase == "rollback" else AppConfig()
    commands = CommandService(config, None, operator_transport.kube)
    service = rp.PlanService(config, None, commands, None)
    pid, cid, digest, _ = prepared(service)
    if phase == "rollback":
        digest = with_read_step(service, pid, lambda _: {"outcome": "not_sent", "error": "read_failed"}, monkeypatch)
    assert service.approve(pid, digest, "operator")["status"] == "approved"

    request = operator_transport.request
    writes = []

    def drop_response(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if operator_transport.requests[-1] == ("PATCH", False, False):
            writes.append((kwargs.get("retries"), kwargs.get("redirect")))
            if len(writes) == (1 if phase == "apply" else 2):
                raise ProtocolError("synthetic lost response")
        return response

    monkeypatch.setattr(operator_transport, "request", drop_response)
    service.run(pid)
    assert writes == [(False, False)] * (1 if phase == "apply" else 2)
    command = commands.get(cid)
    receipt = command["result" if phase == "apply" else "rollback"]
    assert receipt["inflight"] == 0
    assert receipt["failure"]["outcome"] == "unknown"
    assert rp.listing(1)["questions"][0]["reason_code"] == "rollback_incomplete"


@pytest.mark.parametrize("phase", ["apply", "rollback"])
@pytest.mark.parametrize("change", ["run_stopping", "plans_disabled", None], ids=["stop", "switch", "unchanged"])
def test_operator_checks_controls_after_sdk_auth_refresh(offline_store, operator_transport, monkeypatch, phase, change):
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
    armed = False
    sequence, wire_sequence = [], []

    def after_request(method, discovery, dry_run):
        nonlocal armed
        if (method, discovery, dry_run) == ("PATCH", False, True):
            armed = phase == "apply" or transport.object["data"]["mode"] == "new"
        if armed and (method, discovery, dry_run) == ("PATCH", False, False):
            wire_sequence.append(sequence.copy())

    def refresh(sdk_config):
        if armed and "auth_refreshed" not in sequence:
            sequence.clear()
            if change is not None:
                block_next_write(1, change)
            sdk_config.api_key["authorization"] = "synthetic-refreshed-credential"
            sequence.append("auth_refreshed")

    def query_done(_conn, _cursor, sql, *_):
        if armed and "JOIN run_control" in sql and "remediation_plans" in sql:
            sequence.append("final_read")

    def db_commit(_conn):
        if armed:
            sequence.append("commit")

    sdk_config = transport.kube.api_client.configuration
    monkeypatch.setattr(sdk_config, "api_key", {"authorization": "synthetic-credential"})
    monkeypatch.setattr(sdk_config, "refresh_api_key_hook", refresh)
    monkeypatch.setattr(transport, "after_request", after_request)
    event.listen(db.engine(), "after_cursor_execute", query_done)
    event.listen(db.engine(), "commit", db_commit)
    try:
        service.run(pid)
    finally:
        event.remove(db.engine(), "after_cursor_execute", query_done)
        event.remove(db.engine(), "commit", db_commit)

    auth_ready = sequence.index("auth_refreshed")
    assert "final_read" in sequence[auth_ready + 1:]
    actual_writes = transport.requests.count(("PATCH", False, False))
    assert actual_writes == int(phase == "rollback") + int(change is None)
    stored = commands.get(cid)
    receipt = stored["result" if phase == "apply" else "rollback"]
    assert receipt["inflight"] is None
    if change is None:
        at_wire, = wire_sequence
        assert at_wire[-1] == "final_read"
        assert stored["status"] == ("succeeded" if phase == "apply" else "rolled_back")
    else:
        assert wire_sequence == []
        assert receipt["failure"]["code"] == change
        assert receipt["failure"]["outcome"] == "not_sent"
