import copy
from datetime import datetime, timezone
import json
import sys
from types import SimpleNamespace

import pytest
import yaml

from evaluation.compound import liveprobe_arm
from evaluation.harness import fence, precheck, real
from evaluation.harness.cases import Catalog, REPO
from evaluation.metrics.compute import _recovery_v2_ok


def legacy_declarations(*, replicas=2):
    dev = json.loads((REPO / "deploy/environments/apps.json").read_text())["items"]
    base = yaml.safe_load_all((REPO / "deploy/base/target/target.yaml").read_text())
    prometheus = yaml.safe_load_all((REPO / "deploy/base/observability/prometheus/prometheus.yaml").read_text())
    overlay = yaml.safe_load((REPO / "deploy/overlays/rancher-desktop/kustomization.yaml").read_text())
    pins = {entry["name"]: f"{entry['newName']}@{entry['digest']}" for entry in overlay["images"]}
    objects = {}
    for obj in [*dev, *base, *prometheus]:
        if obj and obj["kind"] in ("Deployment", "Service", "ConfigMap"):
            namespace, name = (obj["metadata"][key] for key in ("namespace", "name"))
            objects[namespace, obj["kind"], name] = obj
            if obj["kind"] == "Deployment":
                obj["spec"]["replicas"] = replicas
            if namespace == "liveprobe-target" and obj["kind"] == "Deployment":
                for container in obj["spec"]["template"]["spec"]["containers"]:
                    image = container["image"].split(":")[0]
                    container["image"] = pins.get(image, container["image"])
    return objects


def pod_row(namespace, service, suffix, labels, *, uid=None, ready=True, count=0, waiting="",
            last_reason="", finished="", sidecar="", owner=None):
    name = f"{service}-{suffix}"
    uid = uid or f"{namespace}-{name}-uid"
    container = f"{service},{str(ready).lower()},{count},2026-11-29T00:00:00Z,{waiting},,{last_reason},,{finished};"
    owners = [{"kind": "ReplicaSet", "uid": owner or f"{namespace}-{service}-rs", "controller": True}]
    return "|".join((name, uid, "", "Running", "True" if ready else "False", json.dumps(labels),
                     json.dumps(owners), container + sidecar, ""))


def cluster_reads(objects, calls, *, sandbox=False):
    def deployments(namespace):
        return {name: obj for (ns, kind, name), obj in objects.items() if ns == namespace and kind == "Deployment"}

    def kubectl(*args):
        if args[:1] == ("-n",) and args[2] == "exec":
            if "RELEASE_FAULTS" in args[-1]:
                return "disabled"
            assert "intent.json" in args[-1]
            return ""
        if args[:2] == ("get", "namespace"):
            assert args[2:] == ("p15-sandbox", "--ignore-not-found", "-o", "name")
            return "namespace/p15-sandbox" if sandbox else ""
        if args[:2] == ("get", "pv"):
            return ""
        if args[:3] == ("get", "lease", "--all-namespaces"):
            return ""
        flag, namespace, verb, kind, name, *options = args
        assert flag == "-n" and verb == "get"
        if "--ignore-not-found" in options or kind == "job,pod,replicaset":
            return ""
        if kind == "replicasets" and name == "-o":
            return "\n".join(f"{namespace}-{service}-rs|" + json.dumps([{
                "kind": "Deployment", "uid": f"{namespace}-{service}-uid", "controller": True,
            }]) for service in deployments(namespace))
        if kind == "pods" and name == "-o":
            assert ".restartCount" in options[-1]
            return "\n".join(pod_row(namespace, service, suffix, obj["spec"]["template"]["metadata"]["labels"])
                             for service, obj in deployments(namespace).items()
                             for suffix in "abcdefghijklmnopqrstuvwxyz"[:obj["spec"]["replicas"]])
        if kind == "endpointslices":
            service = options[0].removeprefix("kubernetes.io/service-name=")
            return f"true|false|Pod|{namespace}-{service}-a-uid|10.42.0.1"
        calls.add((namespace, kind, name))
        obj = objects[namespace, {"configmap": "ConfigMap"}.get(kind, kind.title()), name]
        if kind == "configmap":
            assert options[-1] == "jsonpath={.data}"
            return json.dumps(obj["data"])
        spec = obj["spec"]
        query = options[-1]
        if query == "jsonpath={.spec.selector}":
            return json.dumps(spec["selector"])
        assert query.startswith("jsonpath={.metadata.uid}") and ".status.observedGeneration" in query
        container = next(row for row in spec["template"]["spec"]["containers"] if row["name"] == name)
        desired = spec["replicas"]
        generation = obj["metadata"].get("generation", 1)
        status = obj.get("status", {"observedGeneration": generation, "updatedReplicas": desired,
                                    "readyReplicas": desired, "availableReplicas": desired})
        annotations = spec["template"]["metadata"].get("annotations", {})
        return "|".join(map(str, (f"{namespace}-{name}-uid", generation,
                                  *(status.get(key, "") for key in ("observedGeneration", "updatedReplicas",
                                                                    "readyReplicas", "availableReplicas")),
                                  desired, container["image"], container["resources"]["limits"].get("memory", ""),
                                  annotations.get("kubectl.kubernetes.io/restartedAt", ""),
                                  annotations.get("liveprobe.io/restarted-at", ""))))
    return kubectl


def p18_http(monkeypatch, states=None, *, single_states=None):
    calls = []

    def run(argv, **kwargs):
        _, namespace, verb, pod, _, service, *_ = argv[3:]
        assert verb == "exec"
        assert "GET" in argv and not {"POST", "DELETE"} & set(argv)
        if "/internal/chaos/v1/faults" in argv:
            assert service in ("inventory", "order") and namespace in ("dev", "liveprobe-target")
            path = "/internal/chaos/v1/faults"
            status, body = (single_states or {}).get((namespace, pod), (200, {
                "mode": "off", "latency_delay_ms": 0, "held_connections": 0,
            }))
        else:
            assert namespace == "dev" or service in ("inventory", "order")
            path = "/internal/chaos/v1/app-faults" if service in ("inventory", "order") else "/api/chaos"
            status, body = (states or {}).get(pod, (200, {"active": [], "release_active": []}))
        assert path in argv
        calls.append((service, pod, path))
        stdout = (f"{json.dumps(body)}\n{status}\n0.1" if service in ("inventory", "order") else
                  json.dumps({"status": status, "body": body, "http_seconds": 0.1}))
        return SimpleNamespace(returncode=0, stdout=stdout)

    monkeypatch.setattr(precheck.subprocess, "run", run)
    monkeypatch.setattr(precheck, "WORKLOAD_STABILITY_S", 0)
    return calls


@pytest.mark.parametrize("drift", [None, ("dev", "payment"), ("liveprobe-target", "order")])
def test_precheck_scans_real_0013_targets_without_journals(tmp_path, monkeypatch, drift):
    objects, calls = legacy_declarations(), set()
    p18_http(monkeypatch)
    if drift == ("dev", "payment"):
        objects["dev", "Deployment", "payment"]["spec"]["template"]["spec"]["containers"][0]["image"] = "leftover-fault"
    elif drift:
        objects["liveprobe-target", "Service", "order"]["spec"]["selector"] = {"app": "leftover"}
    kwargs = {"kubectl": cluster_reads(objects, calls), "check_processes": lambda: None}
    if drift == ("liveprobe-target", "order"):
        with pytest.raises(RuntimeError, match="Service selector.*liveprobe-target/order"):
            precheck.precheck([tmp_path], **kwargs)
    else:
        precheck.precheck([tmp_path], **kwargs)
    expected = {(namespace, kind, name) for kind in ("deployment", "service")
                     for namespace, names in [("dev", {"inventory", "order", "catalog", "member", "payment",
                                                       "notification", "delivery"}),
                                              ("liveprobe-target", {"inventory", "order"})] for name in names}
    # The overlay-rendered prometheus-config is no longer compared; Family 2 is audited through its Lease.
    assert calls == expected
    assert not list(tmp_path.iterdir())


def test_precheck_refuses_disposable_p15_namespace_without_journal(tmp_path):
    with pytest.raises(RuntimeError, match="P15 sandbox namespace remains"):
        precheck.precheck([tmp_path], kubectl=cluster_reads({}, set(), sandbox=True), check_processes=lambda: None)


class Clock:
    now = 1_800_000_000.0

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    @staticmethod
    def stamp(epoch):
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


@pytest.mark.parametrize("case_id", ["F1-02", "F2-01"])
@pytest.mark.parametrize("pod_effect", ["stable", "restarting", "oom_in_window", "not_ready", "unobserved", "missing_expiry"])
def test_timed_crash_and_oom_require_expiry_and_stable_ready_pods(tmp_path, monkeypatch, case_id, pod_effect):
    clock = Clock()
    monkeypatch.setattr(real, "time", clock)
    worker = real.K8sFaultWorker(stable_s=5)
    public = Catalog().public[case_id]
    case = json.loads((REPO / "chaos/cases" / f"{case_id}.yaml").read_text())
    target = case["target"]
    dep = copy.deepcopy(legacy_declarations(replicas=1)["dev", "Deployment", target])
    dep["metadata"].update(uid="deployment-uid", generation=4)
    dep["status"] = {"observedGeneration": 4, "readyReplicas": 1, "replicas": 1, "updatedReplicas": 1}
    monkeypatch.setattr(worker.c, "obj", lambda *args: dep)
    monkeypatch.setattr(worker.c, "endpoints", lambda *args: 1)
    monkeypatch.setattr(worker.c, "healthy", lambda *args, **kwargs: True)
    monkeypatch.setattr(worker, "_request_receipt", lambda *_: {"status": 200})
    monkeypatch.setattr(worker, "_chaos_signal", lambda *args, **kwargs: "initial_fault")
    monkeypatch.setattr(worker, "_start_hold", lambda *args: pytest.fail("status off cannot authorize a timed rearm"))
    restored = []
    monkeypatch.setattr(worker, "_restore_reserved_fields", lambda: restored.append(True))
    worker.journal = tmp_path / "fault-journal.json"
    worker.journal.write_text('{"state":"unrestored"}')
    worker.reserved_baseline = [{"kind": "Deployment", "name": target, "uid": "deployment-uid", "fields": {}}]
    worker.case_scope = (case_id, "owner", [], [], SimpleNamespace(
        reservation_id="owner", verify_reservation=lambda *args: None))
    accepted = clock.now
    expires = accepted + case["injection"]["parameters"]["duration_seconds"]
    requests = []

    def chaos(target, method, path, body=None):
        requests.append((method, path))
        if method == "POST" and path.endswith("/faults"):
            receipt = {"operation_id": "case-owned", "accepted_at": clock.stamp(accepted)}
            if pod_effect != "missing_expiry":
                receipt["expires_at"] = clock.stamp(expires)
            return 202, receipt
        if method == "GET":
            return 200, {"mode": "off"}
        return 409, {}

    def pods(_target):
        if pod_effect == "unobserved" and clock.now >= expires and int(clock.now - expires) % 2 == 1:
            raise OSError("Pod observation unavailable")
        count = 3 if pod_effect != "restarting" else int(clock.now - accepted)
        reason_at = expires - 1 if pod_effect != "oom_in_window" or clock.now < expires else clock.now
        return [(target, "pod-uid", {"ready": pod_effect != "not_ready" or clock.now < expires, "restartCount": count,
                                    "state": {"running": {}}, "lastState": {"terminated": {
                                        "reason": "OOMKilled", "finishedAt": clock.stamp(reason_at)}}})]

    monkeypatch.setattr(worker, "_cx", chaos)
    monkeypatch.setattr(worker.c, "pod_status", pods)
    if pod_effect == "missing_expiry":
        with pytest.raises(worker.c.Stop, match="no valid expiry"):
            worker._inject_chaos(case, {})
    else:
        proof = worker._inject_chaos(case, {})
        assert proof["expires_at"] == clock.stamp(expires)
        assert worker.verify_outcome(public)["checks"]["fault_cleared"] is False

    clock.now = expires
    settled = pod_effect == "stable"
    if pod_effect != "missing_expiry":
        assert worker.verify_outcome(public)["checks"]["fault_cleared"] is settled
    ok, _ = worker.restore_baseline(public)
    assert ok is settled and bool(restored) is settled
    assert requests == [("POST", "/internal/chaos/v1/faults")]
    if settled:
        worker.finish_case()
        assert not worker.journal.exists()
    else:
        with pytest.raises(worker.c.Stop, match="not been restored"):
            worker.finish_case()
        assert worker.journal.exists()


def test_compound_plan_id_refusal_is_persisted_and_never_scores_recovery(tmp_path, monkeypatch):
    plans = [{"id": 7, "plan_sha256": "a" * 64, "status": "succeeded", "approved_by": "evaluation-auto",
              "auto_approved": True, "result": {"approval_requested": True}}]
    api_calls = []

    def api(path, body=None):
        api_calls.append((path, body))
        return ({"plans": plans, "questions": [{"id": 6, "status": "open"}]} if path.endswith("/plans")
                else {"incident": {"workload": "shop-stock"}})

    monkeypatch.setattr(liveprobe_arm, "_api", api)
    monkeypatch.setattr(liveprobe_arm, "wait_decision", lambda *args: {
        "plan_id": 7, "plan_sha256": "a" * 64, "question_id": 6, "answer": "also refused"})
    monkeypatch.setattr(liveprobe_arm, "health", lambda *_: pytest.fail("a refused decision cannot score recovery"))
    runner = SimpleNamespace(timeout_s=1, request=lambda *_: pytest.fail("a refused decision cannot drive"))
    record = {"engine": {"incident_id": 42, "state": "awaiting_answer", "settled": True}}
    liveprobe_arm.operator_rounds(tmp_path, record, {}, 1, runner)
    entry, = record["rounds"]
    assert entry["mode"] == "answer_only"
    assert entry["decision"] == {"status": "refused", "reason": "evaluation_driver_owns_plan_approval"}
    assert json.loads((tmp_path / "round-1-handoff.json").read_text()) == entry
    assert [row for row in api_calls if row[1] is not None] == []
    assert "resolved_in_round" not in record
    assert _recovery_v2_ok(SimpleNamespace(), "C1", entry["outcome"]) is False


@pytest.mark.parametrize("settled", [False, True])
def test_compound_uses_standalone_end_when_driver_disappears(tmp_path, monkeypatch, settled, compound_images_file):
    out = tmp_path / "run"
    owner = "a" * 32
    events = []
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C1", "--out", str(out), "--images", str(compound_images_file)])

    class Driver(liveprobe_arm.CompoundDriver):
        def check_revision(self):
            pass

        def reserve(self, workloads, resources):
            self.reservation_id = owner
            return owner

        def _exec(self, *argv, timeout=None):
            assert argv == ("end", "--incident", "42", "--reservation", owner)
            events.append("standalone end")
            return SimpleNamespace(returncode=0, stdout=real.RESULT_PREFIX + json.dumps({"settled": settled}))

        def release(self):
            events.append("release")

    def setup_fixture(_scenario, _marks, *, runner, writes, objects):
        writes.first_created_at = "2026-12-02T00:00:00Z"

    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", Driver)
    monkeypatch.setattr(liveprobe_arm, "_require_absent", lambda *_: None)
    monkeypatch.setattr(liveprobe_arm, "setup", setup_fixture)
    monkeypatch.setattr(liveprobe_arm, "inject", lambda *a, **kw: None)
    monkeypatch.setattr(liveprobe_arm, "fault_state", lambda *_: {"fault_in_place": True})
    monkeypatch.setattr(liveprobe_arm, "run_engine", lambda *a, **kw: {"incident_id": 42, "settled": True})
    monkeypatch.setattr(liveprobe_arm, "collect", lambda *_: None)
    monkeypatch.setattr(liveprobe_arm, "cleanup", lambda *_: events.append("cleanup"))
    if settled:
        liveprobe_arm.main()
    else:
        with pytest.raises(RuntimeError, match="invalid_unsettled_write"):
            liveprobe_arm.main()
    assert events == (["standalone end", "cleanup", "release"] if settled else ["standalone end"])
    assert (out / "fault-journal.json").exists() is not settled
