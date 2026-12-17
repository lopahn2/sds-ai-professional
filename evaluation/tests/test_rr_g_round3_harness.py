import copy
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from evaluation.compound import liveprobe_arm
from evaluation.harness import fence, precheck, real
from evaluation.harness.cases import Catalog, REPO
from evaluation.tests.test_harness import _fixture_worker


@pytest.fixture
def dev():
    declarations = json.loads((REPO / "deploy/environments/apps.json").read_text())["items"]
    return {(row["kind"], row["metadata"]["name"]): row for row in declarations
            if row["metadata"].get("namespace") == "dev"}


def test_p18_dev_can_acquire_without_loadgen_and_reject_upstream_503(dev, monkeypatch):
    worker = real.K8sFaultWorker(stable_s=0)
    assert worker.c.NS == "dev"
    assert ("Deployment", "loadgen") not in dev
    assert all(dev["ConfigMap", f"{target}-config"]["data"]["SELF_TRAFFIC"] == "1"
               for target in worker.TARGETS)
    for name in worker.TARGETS:
        dep = dev["Deployment", name]
        dep["metadata"]["generation"] = 4
        dep["status"] = {"observedGeneration": 4, "readyReplicas": 1, "replicas": 1, "updatedReplicas": 1}
    monkeypatch.setattr(worker, "_gate", lambda: {})
    monkeypatch.setattr(worker.c, "obj", lambda kind, name: dev[kind.title(), name])
    monkeypatch.setattr(worker.c, "endpoints", lambda target: 1)
    monkeypatch.setattr(worker.c, "pg_sessions", lambda: 3)
    monkeypatch.setattr(worker.c, "pod_status", lambda target: [(target, "uid", {"restartCount": 0})])
    monkeypatch.setattr(worker, "_cx", lambda *args: (200, {"mode": "off"}))
    order_status = 200
    business_calls = []

    def kubectl(verb, deployment, container_flag, container, *args, **kwargs):
        assert verb == "exec" and container_flag == "-c"
        assert (deployment, container) == (f"deploy/{container}", container)
        assert ("Deployment", container) in dev
        if args[-1].endswith("/internal/chaos/v1/faults"):
            return "401"
        path = "/api/orders/check?item=a" if container == "order" else "/api/stock/a"
        assert args[-1] == "http://127.0.0.1:8080" + path
        business_calls.append(container)
        return f"{order_status if container == 'order' else 200} 0.01"

    monkeypatch.setattr(worker.c, "kubectl", kubectl)
    worker.acquire()
    assert business_calls == ["order"] * 3
    worker.target, worker.mode, worker.signal_seen = "inventory", "controlled_endpoint_off", "no_endpoints"
    case = Catalog().public["F4-02"]
    assert worker.verify_outcome(case)["status"] == "healthy"
    order_status = 503
    proof = worker.verify_outcome(case)
    assert proof["status"] == "unhealthy"
    assert [(row["workload"], row["status"]) for row in proof["original_requests"]] == [
        ("inventory", 200), ("inventory", 200), ("order", 503), ("order", 503)]


def test_first_fault_conflict_never_resets_a_foreign_operation(tmp_path, monkeypatch):
    worker, case, resources, runner = _fixture_worker(monkeypatch, tmp_path, "F4-02")
    requests = []

    def chaos(target, method, path, body=None):
        requests.append((method, path))
        if path.endswith("/reset"):
            pytest.fail("initial conflict must never issue reset")
        if method == "POST":
            return 409, {"error": "fault_already_active"}
        return 200, {"mode": "endpoint_off", "operation_id": "foreign"}

    monkeypatch.setattr(worker, "_cx", chaos)
    with fence.host_fence():
        worker.begin_case(case, tmp_path, runner.reservation_id, resources, runner=runner)
        with pytest.raises(worker.c.Stop, match="returned 409"):
            worker.inject(case)
        restored, detail = worker.restore_baseline(case)
    assert requests == [("POST", "/internal/chaos/v1/faults"), ("GET", "/internal/chaos/v1/faults")]
    assert not restored and "baseline not confirmed" in detail["error"]
    assert worker.journal.exists()


def test_reset_uses_only_the_acknowledged_fault_id(tmp_path, monkeypatch):
    worker, case, resources, runner = _fixture_worker(monkeypatch, tmp_path, "F4-02")
    resets = []
    monkeypatch.setattr(worker, "_start_hold", lambda *args: None)
    monkeypatch.setattr(worker, "_chaos_signal", lambda *args, **kwargs: "no_endpoints")

    def chaos(target, method, path, body=None):
        assert target == "inventory" and method == "POST"
        if path.endswith("/faults"):
            return 202, {"operation_id": "injected-by-case"}
        resets.append(body)
        return 200, {"mode": "off", "reset_operation_id": "injected-by-case"}

    monkeypatch.setattr(worker, "_cx", chaos)
    with fence.host_fence():
        worker.begin_case(case, tmp_path, runner.reservation_id, resources, runner=runner)
        worker.inject(case)
        assert worker.restore_baseline(case)[0] is True
    assert resets == [{"expected_operation_id": "injected-by-case"}]


def test_compound_decision_does_not_send_evaluation_plan_to_gateway(tmp_path, monkeypatch):
    decision = {"plan_id": 7, "plan_sha256": "a" * 64}

    def api(path, body=None):
        assert body is None
        if path.endswith("/plans"):
            return {"plans": [{"id": decision["plan_id"], "plan_sha256": decision["plan_sha256"],
                               "status": "awaiting_approval"}]}
        return {"incident": {"workload": "shop-stock"}}

    monkeypatch.setattr(liveprobe_arm, "_api", api)
    monkeypatch.setattr(liveprobe_arm, "wait_decision", lambda *args: decision)
    record = {"engine": {"incident_id": 42}}
    liveprobe_arm.operator_rounds(tmp_path, record, {}, 1, SimpleNamespace())
    assert record["rounds"][0]["decision"]["reason"] == "evaluation_driver_owns_plan_approval"


@pytest.mark.parametrize("late_stage", ["setup", "inject"])
def test_late_compound_fixture_write_retains_quarantine(tmp_path, monkeypatch, late_stage, compound_images_file):
    out = tmp_path / "run"
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C1", "--out", str(out), "--observe", "0", "--images", str(compound_images_file)])
    monkeypatch.setattr(liveprobe_arm.time, "sleep", lambda _: None)
    resources = set()
    pending = []
    events = []

    class Driver:
        def __init__(self, **kwargs):
            self.reserved = False

        def check_revision(self):
            pass

        def reserve(self, workloads, targets):
            self.reserved = True
            return "fixture-owner"

        def verify_reservation(self, workloads, targets):
            assert self.reserved

        def release(self):
            self.reserved = False
            events.append("released")

        def close(self):
            events.append("closed")

    def kubectl(namespace_flag, namespace, verb, *args, **kwargs):
        assert (namespace_flag, namespace) == ("-n", "dev")
        if verb == "get":
            return ""
        if verb == "exec":
            return "100"
        if verb == "delete":
            resources.clear()
            events.append("deleted")
        if verb == "create" or (verb == "patch" and late_stage == "inject"):
            resource = "fixture" if verb == "create" else "late-patch"
            if verb == "create" and late_stage == "inject":
                resources.add(resource)
                return "created-uid\t2026-12-02T00:00:00Z"
            pending.append(resource)
            raise subprocess.TimeoutExpired("fixture write", 1)
        return ""

    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", Driver)
    monkeypatch.setattr(liveprobe_arm, "k", kubectl)
    with pytest.raises(subprocess.TimeoutExpired):
        liveprobe_arm.main()
    resources.update(pending)  # The API server applies the request after the client timed out.
    assert pending and resources
    assert events == ["closed"]
    assert json.loads((out / "fault-journal.json").read_text())["state"] == "unrestored"
    record = json.loads((out / "liveprobe.json").read_text())
    assert record["settlement"] == {"setup": late_stage != "setup", "inject": late_stage != "inject", "driver": True}
    assert record["settled"] is False and record["invalid_reason"] == "invalid_unsettled_write"


def dev_reads(dev):
    from evaluation.tests.test_rr_g_round4_harness import cluster_reads, legacy_declarations

    objects = legacy_declarations()
    objects.update({("dev", *key): obj for key, obj in dev.items()})
    return cluster_reads(objects, set())


def test_precheck_accepts_healthy_images_across_dev_releases(tmp_path, dev, monkeypatch):
    from evaluation.tests.test_rr_g_round4_harness import p18_http

    p18_http(monkeypatch)
    pins = json.loads((REPO / "deploy/samsung/images.json").read_text())
    for name in ("order", "inventory"):
        container, = dev["Deployment", name]["spec"]["template"]["spec"]["containers"]
        assert container["image"] == pins[name]
    precheck.precheck([tmp_path], kubectl=dev_reads(dev), check_processes=lambda: None)
    drifted = copy.deepcopy(dev)
    drifted["Deployment", "inventory"]["spec"]["template"]["spec"]["containers"][0]["image"] = "unapproved"
    precheck.precheck([tmp_path], kubectl=dev_reads(drifted), check_processes=lambda: None)


@pytest.mark.parametrize(("format", "restore_ok"), [("p15", True), ("p15", False), ("p15", None),
                                                     ("p18", True), ("p18", False), ("p18", None)])
def test_precheck_reads_p15_and_p18_output_without_runner_files(tmp_path, dev, format, restore_ok, monkeypatch):
    from evaluation.tests.test_rr_g_round4_harness import p18_http

    p18_http(monkeypatch)
    started = "2026-11-29T00:00:00Z"
    if format == "p15":
        row = {"case": "F4-02", "target": "inventory", "mode": "controlled_endpoint_off",
               "started_at": started, "incident_id": 7}
        if restore_ok is not None:
            row.update(restore={"case": "F4-02", "ok": restore_ok}, finished_at=started)
        (tmp_path / "results.jsonl").write_text(json.dumps(row) + "\n")
    else:
        case = tmp_path / "inventory-01"
        case.mkdir()
        row = {"id": "inventory-01", "service": "inventory", "system": "order", "started_at": started,
               "state": "injected", "injection_started_at": started, "incidents": [], "excluded_incidents": []}
        (case / "progress.json").write_text(json.dumps(row))
        if restore_ok is not None:
            row.update(state="completed" if restore_ok else "indeterminate", drain={"verified": True},
                       restoration={"verified": restore_ok, "skipped": False}, finished_at=started)
            (case / "result.json").write_text(json.dumps(row))
    kwargs = {"kubectl": dev_reads(dev), "check_processes": lambda: None}
    if restore_ok:
        precheck.precheck([tmp_path], **kwargs)
    else:
        with pytest.raises(RuntimeError, match=f"{format.upper()}.*(restore proof|no result)"):
            precheck.precheck([tmp_path], **kwargs)
