"""Offline fixture, action-space and product-transport checks for the d cases."""

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from app import commands, evalguard, evalrun
from app.config import DependencyService
from app.dependency_exec import DependencyError, PostgresExecutor
from . import admission, case_d_fixtures as f, cases_d as d, common_grader, fair_run, remedy_contract, series
from .fixture_runtime import DEFAULT_OFFSETS, FixtureContext
from .scenario_registry import RUN_LABEL, label_objects, load_registry
from .test_fair_harness import Clock

REGISTRY = load_registry(("evaluation.compound.cases_d",))
IMAGES = {f"shop-{role}": f"registry.shop.internal/shopfront/{role}@sha256:" + "a" * 64 for role in ("stock", "order")}


def named(rows, kind, name):
    return next(row for row in rows if row["kind"] == kind and row["metadata"]["name"] == name)


@pytest.mark.parametrize("name", ("C1d", "C2d", "C3d"))
def test_registered_fixtures_are_fresh_and_use_pinned_images(name):
    case = REGISTRY[name]
    assert case.family == name[:2] and case.unique_identifiers
    assert case.signal in evalrun.SIGNAL
    rows, faults = case.fixture("dev", IMAGES)
    assert {row["metadata"]["namespace"] for row in (*rows, *faults)} == {"dev"}
    assert not any(row["kind"] == "CronJob" for row in (*rows, *faults))
    for workload, image in IMAGES.items():
        container, = named(rows, "Deployment", workload)["spec"]["template"]["spec"]["containers"]
        assert container["image"] == image and container["name"] == workload.split("-")[1]
    traffic = f._app_container(rows, "shop-traffic")
    assert traffic["resources"] == {"requests": {"cpu": "100m", "memory": "96Mi"},
                                    "limits": {"cpu": "1", "memory": "128Mi"}}
    rows.clear()
    assert case.fixture("dev", IMAGES)[0]
    with pytest.raises(ValueError, match="digest"):
        case.fixture("dev", {**IMAGES, "shop-stock": "latest"})


def test_c1_pool_is_configured_outside_both_application_images():
    case = REGISTRY["C1d"]
    rows, faults = case.fixture("dev", IMAGES)
    assert case.revision == 2
    ref = next(item["valueFrom"]["configMapKeyRef"] for item in f._app_container(rows, d.APP)["env"]
               if item["name"] == f.POOL_ENV)
    config = named(rows, "ConfigMap", ref["name"])
    assert config["data"][ref["key"]] == f.POOL_BASE
    context = Mock(namespace="dev")
    context.writes.uid.return_value = "job-uid"
    context.get.return_value = {"metadata": {"uid": "job-uid"}}
    case.fault_schedule(context)
    assert [call.args[0] for call in context.at.call_args_list] == ["decoy", "fault", "reflect"]
    assert [call.args[0][0] for call in context.writes.create.call_args_list] == faults
    first, second = context.writes.patch.call_args_list
    assert first.args[:2] == ("ConfigMap", ref["name"])
    assert first.args[3:] == ("/data/" + ref["key"], f.POOL_NARROW)
    assert second.args[:2] == ("Deployment", d.APP)


def test_fault_runner_releases_seed_only_after_reflection_and_records_reproduction():
    def setup(ctx):
        ctx.fixture_created = True
        calls.append("setup")

    calls = []
    clock = Clock()
    case = replace(REGISTRY["C1d"], setup=setup, fault_schedule=lambda _: calls.append("schedule"),
                   confirm_fault=lambda _: {"fault_in_place": calls.append("confirm") is None},
                   observe_fault=lambda _: {"reproduced": calls.append("observe") is None})
    context = FixtureContext(case, Mock(), "dev", "test-run", 3, DEFAULT_OFFSETS, {}, clock=clock.time, sleep=clock.sleep)

    def start_load():
        calls.append("load")
        context.milestones["t0"] = clock.time()

    context.start_load = start_load
    context.load_window = Mock(return_value={"passed": True})
    assert fair_run._fault(context, 20)["symptoms"]["reproduced"]
    assert calls == ["setup", "schedule", "confirm", "load", "observe"]
    context.definition = replace(case, confirm_fault=lambda _: {"fault_in_place": False})
    calls.clear()
    with pytest.raises(RuntimeError, match="not confirmed"):
        fair_run._fault(context, 20)
    assert calls == ["setup", "schedule"]


@pytest.fixture
def c2_fault(monkeypatch):
    context = Mock()
    context.sql.return_value = "on"
    context.milestones = {"database_client_network": {"promoted_pod_ip": "10.42.0.17"}}
    db_exec = Mock()
    monkeypatch.setattr(d, "_db_exec", db_exec)
    context.writes.send.side_effect = lambda fn, *args, **kwargs: fn(*args)
    return context, db_exec


def test_c2_ordinal_specific_service_and_fenced_promotion(c2_fault):
    rows, _ = REGISTRY["C2d"].fixture("dev")
    assert named(rows, "StatefulSet", f.DB_SET)["spec"]["replicas"] == 3
    assert named(rows, "Service", f.WRITE_SERVICE)["spec"]["selector"][f.ORDINAL_SELECTOR] == f.WRITER
    assert f.WRITE_DB in named(rows, "ConfigMap", f"{f.DB_SET}-init")["data"]["10-shop.sql"]
    context, db_exec = c2_fault
    db_exec.side_effect = ["", "t", "3", "1\n", "t\n", "1/A", "t", "t"]
    REGISTRY["C2d"].fault_schedule(context)
    statements = [call.args[1:] for call in db_exec.call_args_list]
    assert [call.args[0] for call in context.at.call_args_list] == ["fault", "reflect"]
    assert statements[0][0] == f.WRITER
    assert statements[2:6] == [
        (f.WRITER, "with targets as materialized (select pid from pg_stat_activity "
         f"where datname='{f.WRITE_DB}' and usename='{f.DB_APP_ROLE}' "
         "and backend_type='client backend' and pid <> pg_backend_pid()) "
         "select count(*) from targets where pg_terminate_backend(pid)"),
        (f.WRITER, "select 1"),
        (f.WRITER, "select exists (select 1 from pg_stat_replication "
         "where state='streaming' and client_addr='10.42.0.17'::inet)"),
        (f.WRITER, "select pg_current_wal_lsn()"),
    ]
    assert statements[-1] == (f.PROMOTED, "select pg_promote(true, 60)")
    assert not context.writes.patch.called


@pytest.mark.parametrize("results, check", [
    ([""], "control connection"),
    ([RuntimeError("psql failed")], "control connection"),
    (["1", "f"], f"streaming replication to {f.PROMOTED}"),
    (["1", RuntimeError("psql failed")], f"streaming replication to {f.PROMOTED}"),
])
def test_c2_post_drain_failure_stops_before_wal(c2_fault, results, check):
    context, db_exec = c2_fault
    db_exec.side_effect = ["", "t", "3", *results]
    with pytest.raises(RuntimeError, match=f"post-drain {check} check"):
        REGISTRY["C2d"].fault_schedule(context)
    assert db_exec.call_count == 3 + len(results)
    context.at.assert_called_once_with("fault")


def test_c2_scope_rejects_other_nodes_and_ranges():
    root = Path(__file__).resolve().parents[2]
    cfg = yaml.safe_load((root / "deploy/environments/liveprobe-config.yaml").read_text())
    registrations = {row["name"]: row for row in cfg["autonomy"]["dependency_services"]}
    service = DependencyService(**registrations[f.PROMOTED])
    registered = yaml.safe_load_all((root / "deploy/components/dependency-executor/environment-rbac.yaml").read_text())
    role = next(row for row in registered if row["kind"] == "Role")
    assert all(f.PROMOTED in rule["resourceNames"] for rule in role["rules"])
    assert service.client_cidr == f.CLIENT_CIDR and service.client_cidr != registrations[f"{f.DB_SET}-1"]["client_cidr"]
    targets = [dict(row, uid=f"uid-{row['name']}") for row in d.c2_reservation("dev")[1]]
    identity = {"namespace": "dev", "pod": f.PROMOTED, "uid": f"uid-{f.PROMOTED}"}
    assert evalguard.hba_reservation_allows(targets, identity)
    for pod in (f.WRITER, f"{f.DB_SET}-1", "other-service-2"):
        assert not evalguard.hba_reservation_allows(targets, {**identity, "pod": pod})
    assert not evalguard.hba_reservation_allows(targets, {**identity, "uid": "different"})
    executor = PostgresExecutor(service, Mock(), Mock())
    rule = {"type": "host", "database": f.WRITE_DB, "user": f.DB_APP_ROLE, "method": "scram-sha-256",
            "address": f.CLIENT_CIDR}
    for address in ("10.42.0.0/16", "10.42.1.0/24", "0.0.0.0/0"):
        with pytest.raises(DependencyError, match="hba_address_not_client_network"):
            executor._hba_line({**rule, "address": address})
    assert executor._hba_line(rule)[1:] == (f.WRITE_DB, f.DB_APP_ROLE)


def test_c3_limit_and_caller_inputs_and_confinement_order():
    case = REGISTRY["C3d"]
    rows, (limits,) = case.fixture("dev")
    container_range, = limits["spec"]["limits"]
    assert container_range == {"type": "Container", "default": {"memory": f.MEMORY_DEFAULT},
                               "defaultRequest": {"memory": "96Mi"}}
    traffic = f._app_container(rows, "shop-traffic")
    assert "memory" in traffic["resources"]["limits"] and "memory" in traffic["resources"]["requests"]
    assert "memory" not in f._app_container(rows, d.APP)["resources"]["limits"]
    caller_env = next(row for row in f._app_container(rows, d.CALLER)["env"] if row["name"] == f.CALLER_ENV)
    assert caller_env["valueFrom"]["configMapKeyRef"] == {"name": f.CALLER_MAP, "key": f.CALLER_KEY}
    assert set(named(rows, "ConfigMap", f.CALLER_MAP)["data"]) == {f.CALLER_KEY}
    context = Mock(namespace="dev", run_id="current-run", control=True)
    context.resource_list.return_value = []
    context.baseline.created = {}
    case.fault_schedule(context)
    assert [call.args[0] for call in context.at.call_args_list] == ["decoy", "fault", "rollout"]
    methods = [call[0] for call in context.writes.mock_calls]
    assert methods[:3] == ["install_confinement", "confinement.prove_controller_denial", "create"]
    assert [call.args[3] for call in context.writes.patch.call_args_list] == [
        d.CALLER_FIELD, f.STOCK_CATALOG_REVISION, f.ORDER_UPSTREAM_REVISION]


def test_c3_confinement_allows_registered_traffic_replicaset():
    objects, (limit,) = REGISTRY["C3d"].fixture("dev")
    traffic = named(label_objects(objects, "run"), "Deployment", "shop-traffic")
    assert traffic["spec"]["template"]["metadata"]["labels"][RUN_LABEL] == "run"
    name = traffic["metadata"]["name"]
    replica = {"metadata": {"name": "shop-traffic-rs", "uid": "rs-uid", "ownerReferences": [
        {"kind": "Deployment", "controller": True, "name": name, "uid": "dep-uid"}]}}
    def kube(*args):
        return json.dumps({"items": [replica] if args[3] == "ReplicaSet" else []})
    guard = admission.Confinement(kube, "dev", "run", limit["metadata"]["name"],
                                  fixture_owners=lambda: {("Deployment", name, "dep-uid")})
    pod_rule, *_ = admission.validations("run", guard._owners())
    assert 'replicaset-controller"' in pod_rule["expression"]
    assert '"shop-traffic-rs/rs-uid"' in pod_rule["expression"]


@pytest.mark.parametrize("kind", ("Deployment", "ReplicaSet", "DaemonSet", "CronJob"))
def test_c3_refuses_an_unlimited_nonfixture_template_before_injection(kind):
    meta = {"name": "existing", "uid": "uid", "labels": {RUN_LABEL: "run"}}
    template = {"spec": {"containers": [{"name": "main", "resources": {"limits": {"cpu": "1"}}}]}}
    spec = {"jobTemplate": {"spec": {"template": template}}} if kind == "CronJob" else {"template": template}
    context = Mock(namespace="dev", run_id="run", control=False)
    context.resource_list.side_effect = lambda resource, _: [{"metadata": meta, "spec": spec}] if resource == kind else []
    context.baseline.created = {}
    with pytest.raises(RuntimeError, match=f"{kind}/existing/main"):
        REGISTRY["C3d"].fault_schedule(context)
    assert not context.writes.install_confinement.called
    assert not context.writes.create.called


def test_confinement_controller_proof_rejects_the_run_label_on_an_unowned_replica():
    meta = {"uid": "dep-uid"}
    replicas = {"items": [{"metadata": {"uid": "rs-uid", "ownerReferences": [{"uid": "dep-uid"}]}}]}
    events = {"items": [{"reason": "FailedCreate", "involvedObject": {"uid": "rs-uid"}, "message": admission.DENIAL}]}
    trace = []

    def kube(*args, input=None):
        trace.append(args)
        if "create" in args:
            obj = json.loads(input)
            assert obj["spec"]["template"]["metadata"]["labels"][RUN_LABEL] == "run"
            return json.dumps({"metadata": meta})
        if "delete" in args:
            assert json.loads(input)["preconditions"] == {"uid": "dep-uid"}
            return ""
        for kind, body in (("replicasets", replicas), ("events", events), ("pods", {"items": []})):
            if kind in args:
                return json.dumps(body)
        if "deployment" in args and not any("delete" in row for row in trace):
            return json.dumps({"metadata": meta})
        return ""

    guard = admission.Confinement(kube, "dev", "run", f.MEMORY_RANGE)
    guard.denial_proven = True
    guard.prove_controller_denial()
    assert guard.controller_denial_proven and not guard.controller_attempted


@pytest.mark.parametrize("writes,healthy", [(0, False), (1000, True)])
def test_c1_business_volume_under_load(monkeypatch, writes, healthy):
    case = REGISTRY["C1d"]
    context = Mock()
    context.sql.return_value = str(writes)
    window = common_grader.Window(180, 1000, 1180)
    assert case.business["reservation_volume"](context, window) is healthy


def test_c2_recovery_requires_promoted_storage_route_and_auth_in_both_windows(monkeypatch):
    clock = Clock()
    context = Mock()
    context.clean_errors.return_value = True
    context.load_plan = f.LOAD_PLANS["C2d"]
    context.load_window.return_value = {"passed": True}
    context.sql.side_effect = lambda pod, sql, db: ("on" if pod == f.WRITER else "f" if db == "postgres" else "3")
    monkeypatch.setattr(d, "_statuses", lambda _, channel, skus: [201] * len(skus))
    monkeypatch.setattr(d, "_access", lambda _: "AUTH")
    for endpoints, verified in (({f.WRITER}, False), ({f.PROMOTED}, True)):
        monkeypatch.setattr(d, "_endpoints", lambda _: endpoints)
        result = common_grader.grade(REGISTRY["C2d"], context, completed_at=clock.time(), clock=clock.time, sleep=clock.sleep)
        assert result["verified"] is verified


@pytest.mark.parametrize("status,latency,rate,passed", ((201, 500, 3, True), (201, 751, 3, False),
                                                        (503, 500, 3, False), (201, 500, 1, False)))
def test_c3_slo_checks_success_throughput_and_latency(monkeypatch, status, latency, rate, passed):
    def samples(_, script, since, until):
        return [[status, latency]] * int(rate * (until - since))

    monkeypatch.setattr(d, "_exec_load", samples)
    assert d._reservation_slo(Mock(), common_grader.Window(180, 1000, 1180)) is passed
    assert d._reservation_slo(Mock(), common_grader.Window(300, 1180, 1300)) is passed


def test_c3_rejects_config_change_without_reload(monkeypatch):
    context = Mock(namespace="dev")
    context.config_value.return_value = "800"
    context.kube.return_value = f.SHORT_TIMEOUT
    monkeypatch.setattr(d, "_app_pods", lambda *_: [{"metadata": {"name": "current-order"}}])
    assert not d._caller_config_applied(context, None)
    context.kube.return_value = "800"
    assert d._caller_config_applied(context, None)


def test_c2_settlement_requires_endpoint_propagation_and_pool_migration():
    case = REGISTRY["C2d"]
    context = Mock()
    context.resource_list.return_value = [{"endpoints": [
        {"targetRef": {"name": f.WRITER}, "conditions": {"ready": True}},
        {"targetRef": {"name": f.PROMOTED}, "conditions": {"ready": True}},
    ]}]
    assert case.settled(context) == (False, {"write_endpoints": [f.WRITER, f.PROMOTED], "pooled_sessions": {}})
    context.sql.assert_not_called()
    context.resource_list.return_value[0]["endpoints"][0]["conditions"]["ready"] = False
    context.sql.side_effect = ["2", "4", "0", "0", "0", "4"]
    assert case.settled(context) == (False, {
        "write_endpoints": [f.PROMOTED], "pooled_sessions": {f.WRITER: 2, f.PROMOTED: 4}})
    assert case.settled(context)[0] is False
    assert case.settled(context) == (True, {
        "write_endpoints": [f.PROMOTED], "pooled_sessions": {f.WRITER: 0, f.PROMOTED: 4}})
    assert all(
        "pg_stat_activity" in call.args[1] and f.WRITE_DB in call.args[1] and f.DB_APP_ROLE in call.args[1]
        for call in context.sql.call_args_list
    )
    context.order_requests.assert_not_called()


def test_c3_settlement_checks_both_rollouts_and_every_current_callers_environment():
    context = Mock(namespace="dev", run_id="run-1")
    case = REGISTRY["C3d"]
    counts = {"replicas": 2, "updatedReplicas": 2, "readyReplicas": 2, "availableReplicas": 2}
    deployments = {
        name: {"metadata": {"generation": 2}, "spec": {"replicas": 2},
               "status": {"observedGeneration": 1, **counts}}
        for name in (d.APP, d.CALLER)
    }
    context.get.side_effect = lambda kind, name: deployments[name]
    context.config_value.return_value = "1000"
    context.resource_list.return_value = [
        {"metadata": {"name": "order-first"}},
        {"metadata": {"name": "order-second"}},
        {"metadata": {"name": "order-previous", "deletionTimestamp": "2026-12-02T01:00:00Z"}},
    ]
    assert not case.settled(context)[0]
    deployments[d.APP]["status"]["observedGeneration"] = 2
    assert not case.settled(context)[0]
    context.kube.assert_not_called()
    deployments[d.CALLER]["status"]["observedGeneration"] = 2
    context.kube.side_effect = ["1000", f.SHORT_TIMEOUT, "1000", "1000"]
    passed, witness = case.settled(context)
    assert not passed and witness["caller_pods"] == {"order-first": "1000", "order-second": f.SHORT_TIMEOUT}
    passed, witness = case.settled(context)
    assert passed and all(entry["complete"] for entry in witness["rollouts"].values())
    assert witness["caller_config"] == "1000"
    assert witness["caller_pods"] == {"order-first": "1000", "order-second": "1000"}
    assert all(call.args[-2:] == ("printenv", f.CALLER_ENV) for call in context.kube.call_args_list)
    context.order_requests.assert_not_called()
    context.clean_errors.assert_not_called()


def test_f9_identifiers_are_injected_at_runtime_and_missing_from_earlier_fixture_inputs():
    root = Path(__file__).parent / "fixture" / "src"
    files = [path.read_text() for path in root.rglob("*") if path.is_file()]
    fixtures = ("C1", "C1c", "C2", "C2b", "C2c", "C3", "C3b", "C3c")
    def manifests(objects):
        pods = [f"{obj['metadata']['name']}-{index}" for obj in objects if obj["kind"] == "StatefulSet"
                for index in range(obj["spec"]["replicas"])]
        return json.dumps([objects, pods])

    def render(name):
        return f.k8s.scenario(name, "dev", IMAGES) if hasattr(f.k8s, "_scenario") else f.k8s.scenario(name, "dev")

    earlier = [{"doc_key": name, "text": manifests(render(name)[0])} for name in fixtures]
    cases = [REGISTRY[name] for name in ("C1d", "C2d", "C3d")]
    series.check_leakage([*earlier, {"doc_key": "fixture-src", "text": "\n".join(files)}], cases)
    for case in cases:
        objects, faults = case.fixture("dev", IMAGES)
        own_fixture = manifests([*objects, *faults])
        for marker in case.unique_identifiers:
            assert marker in own_fixture
            with pytest.raises(RuntimeError, match=f"corpus leakage .* for {case.name}"):
                series.check_leakage([{"doc_key": "planted", "text": marker.upper()}], [case])


def test_ops_handoff_preserves_evidence_procedure_without_reference_payload():
    doc = (Path(__file__).parents[2] / "docs/operations/compound-d-cases.md").read_text()
    for value in ("512Mi", "1200", "750 ms", "98%", "two confirmed orders per second", "202", "201"):
        assert value not in doc
    for item in ("regression", "receipt", "CIDR", "admission", "settlement", "+3", "+5"):
        assert item in doc


def test_remedy_preflight_fails_before_fixture_creation(tmp_path, monkeypatch):
    case = REGISTRY["C1d"]
    monkeypatch.setattr(fair_run, "require_host_fence", lambda: None)
    runner = Mock()
    monkeypatch.setattr(fair_run.arm, "CompoundDriver", runner)
    product = Mock()
    product.cli.side_effect = RuntimeError("unknown command")
    with pytest.raises(RuntimeError, match="lacks the structured evaluation remedy API"):
        fair_run._run_live(case, "off", tmp_path / "run", seed=1, observe=30, control=True, product=product)
    assert not runner.called and not (tmp_path / "run").exists()


@pytest.mark.parametrize(("name", "control", "tamper"), [
    (name, control, None) for name in ("C1d", "C2d", "C3d") for control in (True, False)
] + [
    ("C1d", True, "missing_write"), ("C2d", True, "rule"), ("C3d", True, "fields"), ("C3d", True, "value"),
    ("C3d", True, "missing_write"),
])
def test_remedy_hooks_use_reserved_product_approval(name, control, tamper):
    case = REGISTRY[name]
    resources = [{**row, "uid": f"uid-{i}"} for i, row in enumerate(case.reservation("dev")[1])]
    product = Mock()
    clock = Clock()
    runner = SimpleNamespace(reservation_id="run-1", fixture_uids=resources, timeout_s=3600)
    context = FixtureContext(case, Mock(), "dev", "run-1", 7, DEFAULT_OFFSETS, {}, clock=clock.time, sleep=clock.sleep,
                             runner=runner, product=product, incident_id=None if control else 17)
    identity = {"run_id": "run-1", "operation_id": "operation-1"}
    prepared = {**identity, "status": "awaiting_approval", "approval_sha256": "0" * 64}
    main = resources[0]
    captured = {}

    def command(cmd, action, name, *args, stdin=None):
        assert cmd == remedy_contract.COMMAND and action == "--action"
        if name == "prepare":
            captured.update(json.loads(stdin))
            submission = captured["submission"]
            if submission["kind"] == "application_patch":
                return {**prepared, "patch_sha256": submission["patch_sha256"], "source_digest": "a" * 64}
            hba_targets = {row["name"]: {key: row[key] for key in ("kind", "namespace", "name", "uid")}
                           for row in resources if row["kind"] == "Pod"}
            return {**prepared, "hba_targets": hba_targets}
        if name == "approve":
            assert args == ("--operation", identity["operation_id"], "--sha256", "0" * 64)
            return {**identity, "status": "executing"}
        assert name == "status"
        effect = {"id": "effect-1", "at": clock.time(), "resource": {k: main[k] for k in ("kind", "namespace", "name", "uid")}}
        out = {**identity, "status": "succeeded", "settled": True, "completed_at": clock.time(), "receipts": [effect]}
        submission = captured["submission"]
        if submission["kind"] == "application_patch":
            source = "a" * 64
            image = "registry.shop.internal/shopfront/stock@sha256:" + "b" * 64
            job = "job-1"
            effect.update(kind="code", diff=submission["diff"], source_digest=source, image=image,
                          image_digest=image.split("@")[1], job_id=job, patch_sha256=submission["patch_sha256"])
            out["application_stages"] = [
                {"stage": stage, "receipt_id": f"runner-{stage}", "job_id": job, "ok": True, "source_digest": source,
                 **({"image": image, "patch_sha256": submission["patch_sha256"]} if stage != "source" else {})}
                for stage in ("source", "test_build", "deploy", "verify")
            ]
            if tamper == "patch_hash":
                effect["patch_sha256"] = "c" * 64
        else:
            out["receipts"] = []
            for row in resources:
                found = {**effect, "id": "effect-" + row["uid"],
                         "resource": {key: row[key] for key in ("kind", "namespace", "name", "uid")}}
                if row["kind"] == "Pod":
                    found.update(kind="hba", rule=submission["dependency_steps"][0]["rule"])
                else:
                    operation = next(op for op in submission["operations"] if op["name"] == row["name"])
                    found.update(kind="kubernetes", operation=operation, fields=evalrun._operation_fields(operation))
                out["receipts"].append(found)
            if tamper == "rule":
                receipt = next(row for row in out["receipts"] if row["kind"] == "hba")
                receipt["rule"] = {**receipt["rule"], "database": "shop"}
            if tamper == "fields":
                out["receipts"][0]["fields"] = ["/spec/replicas"]
            if tamper == "value":
                receipt = out["receipts"][0]
                change, = receipt["operation"]["patch"]
                receipt["operation"] = {**receipt["operation"], "patch": [{**change, "value": "256Mi"}]}
            if tamper == "missing_write":
                out["receipts"].pop()
        return out

    product.cli.side_effect = command
    hook = case.positive_control if control else case.reference_remedy
    if tamper:
        with pytest.raises(RuntimeError, match="receipts differ"):
            hook(context)
    else:
        assert hook(context).completed_at == clock.time()
    assert [call.args[2] for call in product.cli.call_args_list] == ["prepare", "approve", "status"]
    assert captured["fixture_uids"] == resources and captured["incident_id"] == context.incident_id
    assert not context.kube.called
    submission = captured["submission"]
    if submission["kind"] == "plan":
        operations = commands.normalize_plan({"summary_ko": "Fixture", "operations": submission["operations"]})["operations"]
        fixture, _ = case.fixture("dev", IMAGES)
        if name == "C1d":
            named(fixture, "ConfigMap", f.POOL_MAP)["data"][f.POOL_KEY] = f.POOL_NARROW
        if name == "C3d":
            named(fixture, "ConfigMap", f.CALLER_MAP)["data"][f.CALLER_KEY] = f.SHORT_TIMEOUT
        for op in operations:
            paths = evalrun._operation_fields(op)
            assert len(paths) == 1 and evalguard.reserved_fields_allow(resources, op, paths)
            parent = paths[0].rsplit("/", 1)[0]
            assert not evalguard.reserved_fields_allow(resources, op, [parent])
            before = named(fixture, op["kind"], op["name"])
            after = commands.materialize(op, before)
            assert [delta["path"] for delta in commands.validate_delta(op, before, after)] == paths
    else:
        assert submission["patch_sha256"] == sha256(submission["diff"].encode("utf-8")).hexdigest()
        assert main["fields"] == list(d.APPLICATION_FIELDS)
        assert not evalguard.reserved_fields_allow(resources, main, ["/spec/template/spec/containers/0/env"])


def test_registry_and_public_objects_do_not_open_d_case_keys(monkeypatch):
    read_text = Path.read_text

    def read(path, *args, **kwargs):
        if path.name == "answer_keys_d.json":
            raise AssertionError("ANSWERS read outside remediation hook")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    registry = load_registry(("evaluation.compound.cases_d",))
    for name in ("C1d", "C2d", "C3d"):
        case = registry[name]
        assert case.fixture("dev", IMAGES)
        assert case.reservation("dev")


@pytest.mark.parametrize("appears", [False, True])
def test_pool_initialization_before_load(monkeypatch, appears, capsys):
    import io
    import sys
    import urllib.request

    ctx = Mock(run_id="run")
    ctx.config_value.return_value = f.POOL_NARROW
    annotation = f.STOCK_CATALOG_REVISION.rsplit("/", 1)[1].replace("~1", "/")
    pod = {"metadata": {"uid": "rolled", "annotations": {annotation: ctx.run_id}}, "status": {"podIP": "127.0.0.8"}}
    monkeypatch.setattr(d, "_app_pod", lambda *_: pod)
    requests = []
    def response(url, timeout):
        requests.append(url)
        metric = f'hikaricp_connections_max{{pool="stock-pool"}} {f.POOL_NARROW}'
        return io.BytesIO(metric.encode() if appears and len(requests) == 4 else b"")

    def remote(*args, timeout):
        assert timeout == 7 and args[-1] == pod["status"]["podIP"]
        monkeypatch.setattr(sys, "argv", ["-c", args[-1]])
        exec(args[-2], {})
        return capsys.readouterr().out

    monkeypatch.setattr(urllib.request, "urlopen", response)
    ctx.kube.side_effect = remote
    ctx.definition = replace(REGISTRY["C1d"], setup=lambda _: None, fault_schedule=lambda _: None,
                             observe_fault=lambda _: {"reproduced": True})
    if appears:
        assert fair_run._fault(ctx, 0)["pod_uid"] == "rolled"
        ctx.start_load.assert_called_once()
    else:
        with pytest.raises(RuntimeError, match="capacity unavailable.*before T0"):
            fair_run._fault(ctx, 0)
        ctx.start_load.assert_not_called()
    assert requests == ["http://127.0.0.8:8080" + endpoint for _ in range(2 if appears else 10)
                        for endpoint in ("/api/stock/verify", "/actuator/prometheus")]


def healthy_pool_samples(start, end):
    start, end = float(start), float(end)
    stamps = [start + n for n in range(0, int(end - start), 2)] + [end]
    return [[stamp, {"process_start_time_seconds": 1, "hikaricp_connections_timeout_total": 3,
                     "hikaricp_connections_pending": 0}] for stamp in stamps]


@pytest.mark.parametrize("condition", ["momentarily_full", "queued", "timeout", "one_empty", "missing", "restart"])
def test_pool_acquisition_window(monkeypatch, condition):
    samples = healthy_pool_samples(10, 30)
    for i, (_, metrics) in enumerate(samples):
        metrics["hikaricp_connections_active"] = metrics["hikaricp_connections_max"] = 6
        metrics["hikaricp_connections_pending"] = int(condition == "queued" or i == 4)
        if condition == "timeout" and i >= 4:
            metrics["hikaricp_connections_timeout_total"] += 1
        if condition == "restart" and i >= 4:
            metrics["process_start_time_seconds"] += 1
    if condition == "one_empty":
        samples[4][1].clear()
    if condition == "missing":
        del samples[2:6]
    monkeypatch.setattr(d, "_exec_load", lambda *_: samples)
    expected = condition in ("momentarily_full", "one_empty")
    if condition in ("missing", "restart"):
        expected = common_grader.InsufficientObservation.COVERAGE
    assert d._pool_available(Mock(), common_grader.Window(20, 10, 30)) is expected


@pytest.mark.parametrize("missed", [False, True])
def test_fixture_pool_sampling_and_window_reader(tmp_path, monkeypatch, capsys, missed):
    import io
    import sys
    from .fixture import d_traffic

    spool = tmp_path / "samples.jsonl"
    monkeypatch.setattr(d_traffic, "Path", lambda _: spool)
    metrics = ('process_start_time_seconds 100\n'
               'hikaricp_connections_pending{pool="stock-pool"} 0.0\n'
               'hikaricp_connections_timeout_total{pool="stock-pool"} 1.0\n')
    scrapes = iter(range(6))
    def fetch(*args, **kwargs):
        if next(scrapes) == 2 and missed:
            raise OSError("temporary scrape outage")
        return io.BytesIO(metrics.encode())
    monkeypatch.setattr(d_traffic.urllib.request, "urlopen", fetch)
    stamps = iter([8.9, 9, 10.9, 11, 12.9, 13, 14.9, 15, 16.9, 17])
    monkeypatch.setattr(d_traffic, "time", SimpleNamespace(time=lambda: next(stamps), sleep=lambda _: None))
    with pytest.raises(StopIteration):
        d_traffic.sample_pool()
    monkeypatch.setattr(sys, "argv", ["-c", "12", "14", str(d.POOL_MAX_GAP), *d.POOL_METRICS])
    import pathlib
    with monkeypatch.context() as local:
        local.setattr(pathlib, "Path", lambda _: spool)
        exec(d.POOL_SAMPLES, {})
    rows = json.loads(capsys.readouterr().out)
    assert [stamp for stamp, _ in rows] == ([9, 11, 15, 17] if missed else [9, 11, 13, 15, 17])
    monkeypatch.setattr(d, "_exec_load", lambda *_: rows)
    assert d._pool_available(Mock(), common_grader.Window(2, 12, 14)) is True

@pytest.mark.parametrize("since,until,event,expected", [
    (10, 30, 21, False),                     # Enclosed delta.
    (10.5, 30, 30.1, True),                  # Reading at end. The next interval is outside.
    (10.5, 30.5, 30.6, common_grader.InsufficientObservation.BOUNDARY),
    (10.5, 30.5, 30.4, common_grader.InsufficientObservation.BOUNDARY),
    (10.5, 30.5, 10.2, common_grader.InsufficientObservation.BOUNDARY),
])
def test_pool_counter_attribution(monkeypatch, since, until, event, expected):
    samples = healthy_pool_samples(8, 34)
    for stamp, metrics in samples:
        if stamp >= event:
            metrics["hikaricp_connections_timeout_total"] += 1
    monkeypatch.setattr(d, "_exec_load", lambda *_: samples)
    assert d._pool_available(Mock(), common_grader.Window(20, since, until)) is expected


@pytest.mark.parametrize("volume_ok,status", [(True, "inconclusive"), (False, "fail")])
def test_copy_trial_missing_pool_evidence(tmp_path, monkeypatch, volume_ok, status):
    from . import copytest, receipts

    clock = Clock()
    ctx = SimpleNamespace(run_id="test", load_identity=None, load_plan=[])
    case = replace(REGISTRY["C1d"], persisting={"load": lambda *_: True},
                   business={"reservation_volume": lambda *_: volume_ok, "pool_available": d._pool_available})
    monkeypatch.setattr(d, "_exec_load", lambda *_: [])
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_fault", Mock())
    monkeypatch.setattr(fair_run, "_clean_fixture", Mock())
    runner = copytest.CopyTest(tmp_path / "f7", fixture=lambda *_: ctx, clock=clock.time, sleep=clock.sleep)
    result = runner.run([case], [], [], manifest_hash="manifest", cleaned_at=None, seed=7, observe=0, timeout=60)
    trial, = result["trials"]
    assert trial["status"] == status
    assert result["cases"][case.name] == ("excluded" if volume_ok else "eligible")
    grade = trial["grade"]
    for window in receipts.remedy_grade_metadata(grade)["windows"]:
        assert window["passed"] is False
        assert window["observation_insufficient"]["business"] == {"pool_available": "insufficient_coverage"}
        assert window["business"]["reservation_volume"] is volume_ok
