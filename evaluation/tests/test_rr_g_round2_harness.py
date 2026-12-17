import copy
import json
import re
import subprocess
import sys
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from evaluation.harness import fence, precheck, real
from evaluation.harness.cases import Catalog, REPO
from evaluation.harness.scheduler import run_campaign
from evaluation.metrics.compute import compute
from evaluation.metrics.store_import import load_store
from evaluation.metrics.truth import ApprovedTruthSnapshot
from evaluation.tests.test_harness import _fixture_worker
from evaluation.tests.test_metrics import M, out
from evaluation.tests.test_rr_g_harness import Worker, authorization


def fixture_objects(worker):
    return {(kind, name): worker.c.obj(kind, name) for kind in ("deployment", "service")
            for name in ("inventory", "order")}


def test_case_baseline_is_captured_after_reservation_and_restored_by_uid(tmp_path, monkeypatch):
    worker, case, resources, runner = _fixture_worker(monkeypatch, tmp_path, "F4-01")
    objects = fixture_objects(worker)
    dep = objects["deployment", "inventory"]
    template = dep["spec"]["template"]
    annotations = template.setdefault("metadata", {}).setdefault("annotations", {})
    annotations["kubectl.kubernetes.io/restartedAt"] = "before-campaign"
    resources_now = template["spec"]["containers"][0].setdefault("resources", {"limits": {"memory": "512Mi"}})
    worker.c.obj = lambda kind, name: copy.deepcopy(objects[kind, name])
    worker.c.signal = lambda *args: "no_endpoints"
    worker.c.pg_sessions = lambda: 3

    def kubectl(op, kind, name, *args, **kwargs):
        if op == "rollout":
            return
        assert op == "patch"
        obj = objects[kind, name]
        for patch in json.loads(args[-1]):
            parent = obj
            *keys, field = [part.replace("~1", "/") for part in patch["path"].split("/")[1:]]
            for key in keys:
                parent = parent[int(key)] if isinstance(parent, list) else parent[key]
            if patch["op"] == "test":
                assert parent[field] == patch["value"]
            elif patch["op"] == "add":
                parent[field] = patch["value"]
            else:
                del parent[field]

    worker.c.kubectl.side_effect = kubectl
    with fence.host_fence():
        worker.acquire()
        annotations["kubectl.kubernetes.io/restartedAt"] = "operator-before-case"
        resources_now["limits"]["memory"] = "640Mi"
        worker.begin_case(case, tmp_path, runner.reservation_id, resources, runner=runner)
        worker.inject(case)
        record = json.loads(worker.journal.read_text())
        deployment = next(row for row in record["reserved_baseline"] if row["kind"] == "Deployment")
        assert deployment["uid"] == "deployment-inventory"
        assert {row["kind"]: row["uid"] for row in record["mutable_resources"]} == {
            "Deployment": "deployment-inventory", "Service": "service-inventory"}
        assert deployment["fields"]["/spec/template/spec/containers/0/resources/limits/memory"] == "640Mi"
        annotations["kubectl.kubernetes.io/restartedAt"] = "evaluation-restart"
        resources_now["limits"]["memory"] = "768Mi"
        objects["deployment", "order"]["spec"]["replicas"] = 4
        assert worker.restore_baseline(case)[0]
        assert worker._field(objects["deployment", "inventory"],
                             "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt") == "operator-before-case"
        assert worker._field(objects["deployment", "inventory"],
                             "/spec/template/spec/containers/0/resources/limits/memory") == "640Mi"
        assert objects["deployment", "order"]["spec"]["replicas"] == 4
        worker.finish_case()
        worker.begin_case(case, tmp_path, runner.reservation_id, resources, runner=runner)
        worker.inject(case)
        objects["service", "inventory"]["metadata"]["uid"] = "replacement"
        writes = worker.c.kubectl.call_count
        restored, detail = worker.restore_baseline(case)
        assert not restored and "UID changed" in detail["error"]
        assert worker.c.kubectl.call_count == writes


@pytest.mark.parametrize("phase", ["reading", "posting", "response_lost"])
def test_rearm_stops_before_reset_and_quarantines_unknown_post(tmp_path, monkeypatch, phase):
    worker, case, resources, runner = _fixture_worker(monkeypatch, tmp_path, "F4-02")
    monkeypatch.setattr(real, "REARM_POLL_S", 0.01)
    entered, finish, restored = Event(), Event(), Event()
    calls = []

    def chaosc(_target, method, path, body=None):
        calls.append((method, path))
        if method == "GET":
            if phase == "reading":
                entered.set()
                assert finish.wait(3)
            return 200, {"mode": "off"}
        if path.endswith("/faults"):
            worker._hold_stop.set()
            entered.set()
            assert finish.wait(3)
            if phase == "response_lost":
                raise subprocess.TimeoutExpired("fixture", 1)
            return 202, {"operation_id": "rearmed"}
        expected = "initial" if phase == "reading" else "rearmed"
        assert body == {"expected_operation_id": expected}
        return 200, {"mode": "off", "reset_operation_id": expected}

    worker._cx = chaosc
    with fence.host_fence():
        worker.begin_case(case, tmp_path, runner.reservation_id, resources, runner=runner)
        worker.target, worker.mode = "inventory", "controlled_endpoint_off"
        worker._fault_operation_id = "initial"
        worker._start_hold("inventory", {})
        assert entered.wait(3)
        results = []

        def cleanup():
            results.append(worker.restore_baseline(case))
            restored.set()

        cleanup_thread = Thread(target=cleanup)
        cleanup_thread.start()
        try:
            assert worker._hold_stop.wait(3)
            assert not restored.wait(0.05)
            assert not any(path.endswith("/reset") for _, path in calls)
        finally:
            finish.set()
            cleanup_thread.join(3)
        assert results[0][0] is (phase != "response_lost")
        assert [path for method, path in calls if method == "POST"] == {
            "reading": ["/internal/chaos/v1/reset"],
            "posting": ["/internal/chaos/v1/faults", "/internal/chaos/v1/reset"],
            "response_lost": ["/internal/chaos/v1/faults"],
        }[phase]


def test_inject_requires_host_fence_db_revision_and_exact_reservation(tmp_path, monkeypatch):
    worker, case, resources, reservation_runner = _fixture_worker(monkeypatch, tmp_path, "F4-01")
    runner = real.CodexInClusterRunner()
    runner.reservation_id = reservation_runner.reservation_id
    revision = {"ok": True}
    checked = []

    def execute(*args, **kwargs):
        checked.append(args)
        return SimpleNamespace(returncode=int(not revision["ok"]))

    monkeypatch.setattr(runner, "_exec", execute)
    with pytest.raises(RuntimeError, match="host fence"):
        worker.inject(case)
    with fence.host_fence():
        with pytest.raises(RuntimeError, match="reserved case baseline"):
            worker.inject(case)
        worker.begin_case(case, tmp_path, runner.reservation_id, resources, runner=runner)
        revision["ok"] = False
        with pytest.raises(RuntimeError, match="database revision 0014"):
            worker.inject(case)
        runner.reservation_id = "changed"
        with pytest.raises(RuntimeError, match="does not match"):
            worker.inject(case)
    assert checked[-1][0] == "verify-reservation"
    assert json.loads(checked[-1][4]) == resources
    assert checked[-1][-1] == "dev/inventory"
    worker.c.kubectl.assert_not_called()


@pytest.mark.parametrize("argv", [
    ["scripts/p15-live-verify.py"],
    ["chaos/run-case.py", "--context", "rancher-desktop", "--namespace", "liveprobe-target", "--evidence", ".", "--execute"],
    ["-m", "evaluation.k8s_dev_pool_trial", "--output", "/invalid-fixture"],
    ["scripts/p18-campaign-run.py", "--execute"],
    ["scripts/p15-hitm-verify.py", "--incident", "1"],
    ["scripts/verify-inventory-chaos.py"],
    ["-m", "evaluation.ki10_dns_fixture"],
])
def test_legacy_launchers_refused_and_visible_to_precheck(argv, tmp_path, monkeypatch):
    if "k8s_dev_pool_trial" in " ".join(argv):
        argv = [*argv, "--arm", "liveprobe"]
    monkeypatch.setenv("PATH", str(tmp_path))
    command = [sys.executable, *argv]
    assert re.search(precheck.EVALUATION_PROCESS, " ".join(command))
    result = subprocess.run(command, cwd=REPO, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert "legacy fault injection is disabled" in result.stderr


def test_upgrade_cas_keeps_fence_until_new_api_and_revision_are_verified(tmp_path, monkeypatch):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    monkeypatch.setattr(precheck, "precheck", lambda roots, *, settled_ledgers: None)
    assert precheck.main([]) == 1
    state = {"image": "liveprobe/old", "generation": 1, "revision_ok": False}
    calls = []

    def kubectl(*args, **kwargs):
        with pytest.raises(RuntimeError, match="host fence is held"):
            with fence.host_fence():
                pytest.fail("worker entered mid-upgrade")
        if args[2] == "get":
            return f"api\n{state['generation']}\napi\t{state['image']}"
        if args[2] == "patch":
            ops = json.loads(args[-1])
            assert [op["value"] for op in ops[:-1]] == ["api", 1, state["image"]]
            state.update(image=ops[-1]["value"], generation=2)
            calls.append("patch")
        elif args[2] == "rollout":
            calls.append("rollout")
        elif args[-1] == "revision":
            calls.append("revision")
            if not state["revision_ok"]:
                raise RuntimeError("revision below 0014")
        else:
            assert "/api/readyz" in args[-1] and state["image"] == "liveprobe/new"
            calls.append("ready")
            return '{"status":"ok"}'
        return ""

    monkeypatch.setattr(precheck, "_kubectl", kubectl)
    argv = ["--from-image", "liveprobe/old", "--image", "liveprobe/new"]
    assert precheck.main(argv) == 1
    with pytest.raises(RuntimeError, match="upgrade has not been verified"):
        with fence.host_fence():
            pytest.fail("worker entered after failed verification")
    state["revision_ok"] = True
    assert precheck.main(argv) == 0
    assert calls == ["patch", "rollout", "ready", "revision", "rollout", "ready", "revision"]
    with fence.host_fence():
        pass


class Runner(real.CodexInClusterRunner):
    def __init__(self, respond):
        super().__init__()
        self.respond = respond

    def _exec(self, *args, **kwargs):
        payload = self.respond(args)
        return SimpleNamespace(returncode=0, stdout=real.RESULT_PREFIX + json.dumps(payload), stderr="")


def ledger_rows(path):
    return [row for row in map(json.loads, (path / "progress.jsonl").read_text().splitlines()) if row["kind"] == "done"]


def test_settled_timeout_charges_usage_and_is_retried_on_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    calls = []

    def respond(args):
        if args[0] != "run":
            return {}
        calls.append(args)
        cost, state = (0.25, "timed_out") if len(calls) == 1 else (0.1, "final")
        return dict(incident_id=len(calls), settled=True, driver_state=state, cost_usd=cost, memory_search_count=0)

    worker = Worker([], None)
    store = tmp_path / "store"

    def campaign():
        return run_campaign(store, Catalog(), Runner(respond), worker,
                            cost_ceiling_usd=100, dry_run=False, authorization=authorization(),
                            case_ids=["F4-01"], arm_ids=["adaptive"])

    first = campaign()
    assert first.stopped and first.tally["accepted_pairs"] == 0 and first.tally["spent_usd"] == 0.25
    assert worker.events[-1] == "restore" and not (store / "fault-journal.json").exists()
    second = campaign()
    assert second.tally["spent_usd"] == 0.35 and second.tally["accepted_pairs"] == 1
    assert [(row["attempt"], row["status"], row["cost_usd"]) for row in ledger_rows(store)] == [
        (1, "failed", 0.25), (2, "completed", 0.1)]


def test_upstream_recovery_probes_order_and_rejects_503_in_ledger(tmp_path, monkeypatch):
    raw, _, _, _ = _fixture_worker(monkeypatch, tmp_path, "F4-02")
    raw.target, raw.mode, raw.signal_seen = "inventory", "controlled_endpoint_off", "no_endpoints"
    raw.c.obj = lambda *_: {"metadata": {"generation": 4}, "spec": {"replicas": 1},
                           "status": {"observedGeneration": 4, "readyReplicas": 1, "replicas": 1, "updatedReplicas": 1}}
    raw.c.endpoints = lambda target: 1
    raw._cx = lambda *args: (200, {"mode": "off"})

    def request(*args, **kwargs):
        if args[-1] == "http://127.0.0.1:8080/api/stock/a":
            assert args[:4] == ("exec", "deploy/inventory", "-c", "inventory")
            return "200 0.01"
        assert args[:4] == ("exec", "deploy/order", "-c", "order")
        assert args[-1] == "http://127.0.0.1:8080/api/orders/check?item=a"
        return "503 0.02"

    raw.c.kubectl.side_effect = request
    worker = Worker([], None)
    worker.verify_outcome = raw.verify_outcome
    store = tmp_path / "store"
    output = dict(incident_id=42, settled=True, driver_state="final", cost_usd=0.1, memory_search_count=0,
                  outcome={"kind": "recovered_after_approval", "verified": True, "approval_requested": True})
    run_campaign(store, Catalog(), Runner(lambda args: output if args[0] == "run" else {}), worker,
                 cost_ceiling_usd=100, dry_run=False, authorization=authorization(), case_ids=["F4-02"], arm_ids=["adaptive"])
    row, = ledger_rows(store)
    assert row["output"]["outcome"]["verified"] is False
    assert [(receipt["workload"], receipt["status"]) for receipt in
            row["output"]["before_cleanup_verification"]["original_requests"]] == [
                ("inventory", 200), ("inventory", 200), ("order", 503), ("order", 503)]


def test_actual_single_high_arm_config_reaches_planner_and_metrics(tmp_path, monkeypatch):
    from app import evalrun

    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    requests = {}

    def respond(args):
        if args[0] != "run":
            return {}
        arm = json.loads(args[args.index("--arm") + 1])
        cfg = evalrun.build_cfg(arm)
        planner = cfg.autonomy.remediation_planner
        requests[arm["arm_id"]] = (arm["roles"]["signal_analyst"]["model"], planner.model, planner.effort)
        output = out(models=[planner.model])
        output["model_calls"][0]["role"] = "remediation_planner"
        return dict(output, incident_id=len(requests), settled=True, driver_state="final", cost_usd=0.1,
                    memory_search_count=0)

    store = tmp_path / "store"
    outcome = run_campaign(store, Catalog(), Runner(respond), Worker([], {"status": "healthy"}),
                           cost_ceiling_usd=100, dry_run=False, authorization=authorization(),
                           case_ids=["F4-01"], arm_ids=["single_high", "adaptive"])
    assert not outcome.stopped
    assert requests["single_high"] == ("gpt-6.2-astra", "gpt-6.2-astra", "xhigh")
    assert requests["adaptive"][1] == "gpt-6.2-sol"
    stored = load_store(store)
    assert all(not row.issues for row in stored.rows)
    report = compute(stored, ApprovedTruthSnapshot(Catalog().cases_dir))
    assert M(report, "high_class_call_reduction", "adaptive")["value"] == 1
