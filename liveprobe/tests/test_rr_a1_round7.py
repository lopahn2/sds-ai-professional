import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from kubernetes import client
from sqlalchemy import select

from app import db, remediation_plans as rp, runlog
from app.actions import SafeActionKube, propose_typed
from app.commands import CommandService
from app.config import AppConfig
from app.evidence import Bundle, freeze_collection
from app.main import ControlIn, control
from app.models import Action, Incident, RemediationPlan, RunControl, RunEvent, WorkflowRun
from app.operator_kube import OperatorKube
from app.secret_writer import SecretWriter
from evaluation.dev_selector_case import load_selector_case
from test_p15_commands import MemoryKube, Planner
from test_p15_secret_writer import secret_op
from test_remediation_plans import Engine, Planner as RemediationPlanner, output
from test_rr_a1_execution import bind_test_reservation, offline_store, seed
from test_rr_a1_round2_restart import ProcessExited
from test_rr_a1_round5 import diagnostic_config
from test_typed_actions import Conflict, ExecKube, NS, V1, cfg, json_patch, mk_incident, run

pytestmark = pytest.mark.autonomy

ANNOTATIONS = "/spec/template/metadata/annotations"
RESTART_KEY = ANNOTATIONS + "/kubectl.kubernetes.io~1restartedAt"


@pytest.mark.parametrize("phase", ["rollout_restart", "consumer_apply", "consumer_compensation"])
@pytest.mark.parametrize("reserve_parent", [False, True], ids=["key-only", "map"])
def test_typed_action_checks_the_sent_annotations_path(offline_store, monkeypatch, phase, reserve_parent):
    transport, config = ExecKube(), cfg()
    deployment_patches = []

    def patch_deployment(name, ns, ops):
        deployment_patches.append(ops)
        return transport.patch_deployment_json(ns, name, ops)

    def patch_configmap(name, ns, ops):
        response = transport.patch_configmap_json(ns, name, ops)
        if phase == "consumer_compensation" and len(transport.writes) == 3:
            # The map disappears after the first compensation write has passed its checks.
            transport.deployments["inventory"]["spec"]["template"]["metadata"].pop("annotations")
        return response

    core = SimpleNamespace(
        read_namespaced_config_map=lambda name, ns: transport.get_configmap(ns, name),
        patch_namespaced_config_map=patch_configmap,
    )
    apps = SimpleNamespace(patch_namespaced_deployment=patch_deployment)
    kube = SafeActionKube(transport, core, apps, Conflict, cfg=config)

    if phase == "consumer_compensation":
        transport.deployments["inventory"]["spec"]["template"]["metadata"]["annotations"] = {}

        def fail_verification(*_args, **_kwargs):
            return False, {"ready": False}

        monkeypatch.setattr("app.actions.verify", fail_verification)

    with db.session() as s:
        incident = mk_incident(s)
        incident.evaluation_run_id = "round-7"
        incident.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        incident.handoff = {"evaluation_reservation": [
            {"kind": "Deployment", "namespace": NS, "name": "inventory", "uid": "uid-inventory",
             "fields": [ANNOTATIONS if reserve_parent else RESTART_KEY]},
            {"kind": "ConfigMap", "namespace": NS, "name": "inventory-config", "uid": "cm-uid", "fields": ["/data"]},
        ]}
        bind_test_reservation(s, incident)
        if phase == "rollout_restart":
            action = propose_typed(s, config, kube, incident, "SIMPLE", "rollout_restart", "Deployment", "inventory")
        else:
            action = propose_typed(s, config, kube, incident, "SIMPLE", "configmap_restore", "ConfigMap",
                                   "inventory-config", {"version": V1})
        assert action.status in ("proposed", "pending_approval"), action.reason
        aid = action.id
        if action.status == "pending_approval":
            db.audit(s, "operator", "action_approved", incident.id, action_id=aid)

    result = run(kube, aid, config)
    expected_paths = [RESTART_KEY] if phase == "consumer_compensation" else []
    if reserve_parent:
        expected_paths.append(ANNOTATIONS)
    assert [op["path"] for ops in deployment_patches for op in ops if op["op"] != "test"] == expected_paths
    assert sum(kind == "ConfigMap" for _, kind, _, _ in transport.writes) == {
        "rollout_restart": 0, "consumer_apply": int(reserve_parent), "consumer_compensation": 2}[phase]
    if reserve_parent:
        assert result.status == ("rolled_back" if phase == "consumer_compensation" else "succeeded")
    else:
        assert result.reason == "evaluation_reservation_required"
        assert result.status == ("indeterminate" if phase == "consumer_compensation" else "denied")
        with db.session() as s:
            stored = s.get(Action, aid)
            assert stored.after_state["skipped"] == "evaluation_reservation_required"
            if phase != "consumer_compensation":
                assert stored.after_state["write_outcome"] == "not_sent"
            else:
                assert stored.after_state["applied"] == stored.params["applied"]
                assert stored.params["applied"]["data_sha256"]
                assert stored.params["compensation"]["data_sha256"] == stored.before_snapshot["configmap"]["data_sha256"]


def test_restart_finalizes_stop_after_diagnostic_commit(offline_store, monkeypatch):
    seed()
    config = diagnostic_config()
    service = rp.PlanService(config, None, None, None)
    read = {"type": "sql_read", "service": "trade-db", "identity": {"read_user": "diag"}}
    private, public = service.bind_dependency(read, read)
    reads = []

    def execute(_):
        reads.append("sql_read")
        assert control(1, ControlIn(action="stop"), user="operator") == {"state": "stopping"}
        return {"outcome": "applied", "diagnostic_read": True, "output": "synthetic diagnostic result"}

    monkeypatch.setattr(service, "_dependency", lambda _: SimpleNamespace(execute=execute))
    with db.session() as s:
        plan = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        plan.status = "awaiting_approval"
        plan.steps = {"private": [private], "dependency": [public]}
        plan.plan_sha256 = digest = rp.sha(public)
        pid = plan.id
    assert service.approve(pid, digest, "operator")["status"] == "approved"

    def exit_before_stop_completion(iid):
        with db.session() as s:
            assert s.get(RemediationPlan, pid).status == "diagnosed"
            assert s.get(Incident, iid).status == "awaiting_operator"
            assert s.scalar(select(WorkflowRun.status)) != "running"
            assert s.scalar(select(RunEvent).where(RunEvent.kind == "completed")) is None
        raise ProcessExited()

    with monkeypatch.context() as crashed:
        crashed.setattr(runlog, "finalize_stop", exit_before_stop_completion)
        with pytest.raises(ProcessExited):
            service.run(pid)

    restarted = rp.PlanService(config, None, None, None)
    assert restarted.recover_after_restart() == []
    assert restarted.recover_after_restart() == []
    assert restarted.tick() == 0
    assert reads == ["sql_read"]
    with db.session() as s:
        assert s.get(Incident, 1).status == "handed_off"
        plan, = s.scalars(select(RemediationPlan))
        assert plan.status == "diagnosed"
        assert plan.result["execution"]["dependency"][0]["diagnostic_read"] is True
        completed, = s.scalars(select(RunEvent).where(RunEvent.kind == "completed"))
        assert completed.detail["outcome"] == "stopped"


@pytest.mark.parametrize("status", ["question", "failed", "withdrawn"])
def test_restart_finalizes_stop_for_other_terminal_plan_states(offline_store, status):
    seed(status="acting")
    with db.session() as s:
        s.add(WorkflowRun(incident_id=1, status="running", phase="acting", snapshot={}))
    assert control(1, ControlIn(action="stop"), user="operator") == {"state": "stopping"}
    with db.session() as s:
        s.scalar(select(WorkflowRun)).status = "succeeded"
        s.add(RemediationPlan(incident_id=1, origin="engine", status=status))

    assert rp.PlanService(AppConfig(), None, None, None).recover_after_restart() == []
    with db.session() as s:
        assert s.get(Incident, 1).status == "handed_off"
        assert s.scalar(select(RemediationPlan.status)) == status
        assert s.scalar(select(RunEvent).where(RunEvent.kind == "completed")).detail["outcome"] == "stopped"


@pytest.mark.parametrize("status", [204, 403])
@pytest.mark.parametrize("cleanup_failure", ["close", "release_conn"])
def test_secret_http_status_is_persisted_despite_cleanup_error(offline_store, caplog, status, cleanup_failure):
    seed(status="acting")
    sent, cleanup = [], []
    synthetic_value = "synthetic-round-seven-input"

    class Response:
        def __init__(self, dry_run):
            self.dry_run = dry_run
            self.status = 200 if dry_run else status

        @property
        def data(self):
            pytest.fail("Secret response body was accessed")

        def read(self, *_args, **_kwargs):
            pytest.fail("Secret response body was read")

        def close(self):
            self.clean("close")

        def release_conn(self):
            self.clean("release_conn")

        def clean(self, phase):
            cleanup.append((self.dry_run, phase))
            if not self.dry_run and cleanup_failure == phase:
                raise RuntimeError(synthetic_value)

    def request(method, url, *, preload_content, **_kwargs):
        assert preload_content is False
        dry_run = "dryRun=All" in url
        sent.append((method, dry_run))
        if not dry_run:
            assert control(1, ControlIn(action="stop"), user="operator") == {"state": "stopping"}
        return Response(dry_run)

    api = SimpleNamespace(configuration=SimpleNamespace(debug=False, host="https://synthetic.invalid"),
                          update_params_for_auth=lambda *_: None,
                          rest_client=SimpleNamespace(pool_manager=SimpleNamespace(request=request)))
    writer = SecretWriter(api)
    service = CommandService(AppConfig(), Planner([secret_op()]), MemoryKube(), secret_writer=writer)
    command = service.plan(service.create(1, "update one key")["id"])
    cid, digest = command["id"], command["plan_sha256"]
    assert service.confirm(cid, digest)["status"] == "awaiting_secret"
    service.secret_values(cid, digest, {"PASSWORD": synthetic_value}, writer)

    assert sent == [("PATCH", True), ("PATCH", True), ("PATCH", False)]
    assert cleanup == [(True, "close"), (True, "release_conn")] * 2 + [(False, "close")] + (
        [(False, "release_conn")] if cleanup_failure == "release_conn" else [])
    stored = service.get(cid)
    assert stored["result"].get("inflight") is None
    assert synthetic_value not in str(stored) and synthetic_value not in caplog.text
    if status == 204:
        assert stored["status"] == "succeeded"
        assert stored["result"] == {"keys": ["PASSWORD"], "accepted": True}
        assert stored["verification"]["ok"] is True
    else:
        assert stored["status"] == "failed"
        assert stored["result"]["failure"] == {"op_index": 0, "code": "secret_write_rejected:403", "outcome": "rejected"}
    with db.session() as s:
        assert s.get(Incident, 1).status == "handed_off"
        assert s.get(RunControl, 1).state == "stopping"
        completed, = s.scalars(select(RunEvent).where(RunEvent.kind == "completed"))
        assert completed.detail["outcome"] == "stopped"


def test_f4_01_plan_auto_approves_and_patches_reserved_service_selector(offline_store, monkeypatch):
    case = load_selector_case("F4-01")
    selector_path = "/spec/selector/app"
    target = {"kind": "Service", "namespace": "dev", "name": case.workload}
    seed(evaluation_id="f4-01", handoff={"evaluation_reservation": [{**target, "uid": "service-uid", "fields": [selector_path]}]})
    bundle = Bundle("dev", case.workload, service={"selector": {"app": case.bad_app}, "ready_endpoints": 0})
    bundle.add("service", case.target, bundle.service)
    with db.session() as s:
        incident = s.get(Incident, 1)
        incident.workload = case.workload
        s.add(WorkflowRun(incident_id=1, status="succeeded", phase="awaiting_operator",
                          snapshot={"collection": freeze_collection(bundle)}))
        pid = rp.request(s, incident, reason="NoEndpoints", origin="engine").id

    service_object = {"apiVersion": "v1", "kind": "Service",
                      "metadata": {"name": case.workload, "namespace": "dev", "uid": "service-uid", "resourceVersion": "1"},
                      "spec": {"selector": {"app": case.bad_app, "other": "kept"}}}
    sends = []
    patch = [{"op": "replace", "path": selector_path, "value": case.workload}]

    def request(path, method, _path_params, params, *_args, body=None, **_kwargs):
        nonlocal service_object
        if path == "/api/v1":
            response = {"kind": "APIResourceList", "groupVersion": "v1", "resources": [
                {"name": "services", "kind": "Service", "namespaced": True}]}
        else:
            assert path == "/api/v1/namespaces/dev/services/inventory"
            if method == "PATCH":
                dry_run = dict(params).get("dryRun") == "All"
                sends.append(dry_run)
                assert [op for op in body if op["op"] != "test"] == patch
                response = json_patch(service_object, body)
                response["metadata"]["resourceVersion"] = "2"
                if not dry_run:
                    service_object = response
            else:
                assert method == "GET"
                response = service_object
        return SimpleNamespace(data=json.dumps(response).encode())

    config = AppConfig()
    provider = RemediationPlanner(output(kubernetes_operations=[
        {**target, "apiVersion": "v1", "op": "patch", "patch_json": json.dumps(patch)}]))
    owner = "eval:f4-01:driver"
    with client.ApiClient(client.Configuration()) as api:
        monkeypatch.setattr(api, "call_api", request)
        service = rp.PlanService(config, provider, CommandService(config, None, OperatorKube(api)), Engine())
        assert service.tick({1}, owner) == 1
        assert sends == [True]
        with db.session() as s:
            plan = s.get(RemediationPlan, pid)
            assert plan.status == "approved" and plan.approved_by == "evaluation-auto"
            assert plan.auto_approved and plan.result["approval_requested"] is True
            cid = plan.command_id
        assert service.tick({1}, owner) == 1
        assert sends == [True, True, False]
        assert service_object["spec"]["selector"] == {"app": case.workload, "other": "kept"}
        command = service.commands.get(cid)
        assert command["rollback"]["operations"][0]["request_paths"] == [selector_path]
        assert command["result"]["operations"][0]["verified"] is True
        assert command["result"]["inflight"] is None
        with db.session() as s:
            assert s.get(RemediationPlan, pid).status == "succeeded"
