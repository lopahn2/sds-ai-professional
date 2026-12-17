"""Offline contracts for the observation pollers and incident intake."""

import asyncio
import json
import re
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, select

from app import db, dependency_exec, evidence, evidence_logs, evidence_relations, log_detection
from app.config import AppConfig, DependencyService, Settings
from app.dependency_exec import KubeExec, PostgresExecutor, classify
from app.engine import Engine
from app.evidence import Bundle, compact_summary
from app.evalguard import quarantine_key
from app.incidents import _observe_signal
from app.log_detection import RUN_LABEL, STORES, signature
from app.models import AuditLog, Incident, Setting, WorkflowRun
from app.watcher import Watchers
from conftest import needs_db
from test_rr_a1_execution import offline_store  # noqa: F401


NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
POD = "worker-0"
UID = "current-pod-uid"


def moment(seconds=0):
    return NOW + timedelta(seconds=seconds)


def stamp(seconds=0):
    return evidence_logs._ns(moment(seconds))


def pod(name=POD, uid=UID, ns="dev", created=-100, kind="StatefulSet", workload="worker", fixture=None):
    return {"metadata": {"namespace": ns, "name": name, "uid": uid, "creationTimestamp": moment(created).isoformat(),
                         "labels": {RUN_LABEL: fixture} if fixture else {},
                         "ownerReferences": [{"kind": kind, "name": workload, "uid": f"{workload}-uid"}]},
            "spec": {"nodeName": "host-1", "containers": [{"name": "main"}, {"name": "sidecar"}]},
            "status": {"phase": "Running", "containerStatuses": [
                {"name": "main", "restartCount": 0, "state": {"running": {}},
                 "containerID": f"containerd://{'a' * 64}"}]}}


class FakeKube:
    def __init__(self, pods):
        self.pods = pods
        self.reads = []

    def list_pods(self, namespace, *, limit, timeout=8):
        self.reads.append(namespace)
        assert 0 < limit <= 500 and 0 < timeout <= 8
        return deepcopy([p for p in self.pods if p["metadata"]["namespace"] == namespace])

    def list_replicasets(self, namespace, *, limit, timeout=8):
        return [{"metadata": {"name": "replica-a", "uid": "replica-a-uid", "ownerReferences": [
            {"kind": "Deployment", "name": "api", "uid": "api-uid"}]}}]

    def get_pod(self, ns, name, *, timeout=None):
        return next((deepcopy(p) for p in self.pods if (p["metadata"]["namespace"], p["metadata"]["name"])
                     == (ns, name)), None)

    def get_deployment(self, ns, name):
        return None


class FakeLoki:
    def __init__(self, monkeypatch):
        self.rows = []
        self.calls = []
        self.failed = set()
        monkeypatch.setattr(evidence_logs.httpx, "get", self.get)

    def get(self, url, *, timeout, params):
        query = params["query"]
        source = query.split('source="')[1].split('"')[0] if 'source="' in query else ""
        self.calls.append((source, params))
        assert url.endswith("/loki/api/v1/query_range") and 0 < timeout <= 4 and 0 < params["limit"] <= 1000
        if source in self.failed:
            raise httpx.ReadTimeout("private connection metadata")
        namespace = re.search(r'namespace=("[^"]+")', query)
        pods = re.search(r'pod=~("(?:[^"\\]|\\.)+")', query)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"result": [
            {"stream": labels, "values": [[str(ts), body]]}
            for ts, labels, body in self.rows if labels.get("source", "") == source
            and (not namespace or labels.get("namespace") == json.loads(namespace[1]))
            and (not pods or re.fullmatch(json.loads(pods[1]), labels.get("pod", "")))
            and int(params["start"]) <= ts <= int(params["end"])]}})

    def app(self, when, body, **labels):
        self.rows.append((stamp(when), {"namespace": "dev", "pod": POD, "container": "main", **labels}, body))

    def event(self, when, reason, *, uid=UID, message="warning details", event_type="Warning", **fields):
        self.rows.append((stamp(when), {"source": "k8s_event", "namespace": "dev"}, json.dumps({
            "type": event_type, "kind": "Pod", "name": POD, "uid": uid, "reason": reason, "msg": message, **fields,
        })))

    def runtime(self, source, when, body, **labels):
        self.rows.append((stamp(when), {"source": source, "original_time_parsed": "true", **labels}, body))


@pytest.fixture()
def loki(monkeypatch):
    return FakeLoki(monkeypatch)


@pytest.fixture
def offline_intake(offline_store):
    # Port just the reason-class containment predicate for the disposable SQLite database.
    def use_sqlite_json(conn, cursor, statement, parameters, context, executemany):
        return statement.replace(
            "incidents.signal_reasons @> ?",
            "EXISTS (SELECT 1 FROM json_each(incidents.signal_reasons) WHERE value = json_extract(?, '$[0]'))",
        ), parameters

    engine = db.engine()
    event.listen(engine, "before_cursor_execute", use_sqlite_json, retval=True)
    yield
    event.remove(engine, "before_cursor_execute", use_sqlite_json)


def watchers(kube, emit, *, executor=None, cfg=None):
    cfg = cfg or AppConfig(target_namespaces=["dev"])
    return Watchers(kube, cfg, emit, settings=Settings(_env_file=None), dependency_executor=executor)


def test_pod_log_signature_across_db_job_and_sidecar(loki):
    kube = FakeKube([pod(), pod("job-abc", "job-pod-uid", kind="Job", workload="nightly"),
                     pod("api-rs-1", "api-pod-uid", kind="ReplicaSet", workload="replica-a")])
    emitted = []
    detect = watchers(kube, emitted.append).log_detectors
    loki.app(-20, "2026-12-02T11:59:40Z ERROR requestId=xyz sequence 64: invoice unavailable")
    loki.app(-18, "2026-12-02T11:59:42Z ERROR requestId=abc sequence 21: invoice unavailable")
    loki.app(-17, '{"level":50,"msg":"Cannot publish batch 42"}', pod="job-abc", container="sidecar")
    loki.app(-15, "ValueError: malformed request 3", pod="api-rs-1")
    loki.app(-14, '{"level":"info","message":"error counter was reset"}')
    loki.app(-13, "ERROR unexpected companion", container="unknown")
    assert detect.poll_once("pod_logs", now=stamp()) == 3
    assert {(s.kind, s.name) for s in emitted} == {
        ("StatefulSet", "worker"), ("Job", "nightly"), ("Deployment", "api")}
    assert all(s.source == "app_log" for s in emitted)
    assert all(s.detail["evidence"]["source"] == "related_logs" for s in emitted)
    assert detect.poll_once("pod_logs", now=stamp(4)) == 0


def test_normalization_removes_timestamps_uuids_numbers_and_ids():
    first = "2026-12-02T11:59:40.124Z ERROR requestId=ABC: item 64 (abc13d97-ac3a-48c3-a800-7c22a33d064e)"
    retry = "2026-12-02T11:59:42Z ERROR requestId=abc2: item 702 (5cf43d97-5c23-4bc3-b935-fc22a33d064e)"
    assert signature(first) == signature(retry)
    assert signature(first) != signature(retry.replace("item", "invoice"))


def test_rebuilds_rolling_baseline_on_restart_and_detects_burst(loki):
    kube = FakeKube([pod(created=-1000)])
    first = "ValueError: malformed request "
    loki.app(-90, first + "100")
    loki.app(-12, first + "51")
    emitted = []
    detect = watchers(kube, emitted.append).log_detectors
    assert detect.poll_once("pod_logs", now=stamp()) == 0
    # Build a fresh watcher with no in-memory history.
    restarted = watchers(kube, emitted.append).log_detectors
    assert restarted.poll_once("pod_logs", now=stamp()) == 0
    loki.app(-8, first + "77")
    loki.app(-7, first + "82")
    loki.app(-7, first + "82")  # duplicate transport sample
    assert restarted.poll_once("pod_logs", now=stamp(2)) == 1
    row = emitted[0].detail["evidence"]["row"]
    assert (row["trigger"], row["error_count"], row["baseline_count_per_window"]) == ("error_burst", 3, 0.05)
    assert restarted.poll_once("pod_logs", now=stamp(3)) == 0


def test_startup_seeds_signatures_inside_the_recent_window(loki):
    kube = FakeKube([pod()])
    emitted = []
    restarted = watchers(kube, emitted.append).log_detectors
    restarted.started_at = stamp(-16)
    for when in (-20, -19, -18, -15):
        loki.app(when, f"ValueError: malformed request {when}")
    assert restarted.poll_once("pod_logs", now=stamp()) == 0
    loki.app(-11, "TypeError: unexpected input")
    assert restarted.poll_once("pod_logs", now=stamp()) == 1
    assert emitted[0].detail["evidence"]["row"]["trigger"] == "new_signature"


def test_capped_workload_baseline_does_not_block_others_or_mark_signatures_seen(loki, monkeypatch):
    monkeypatch.setattr(log_detection, "BASELINE_LIMIT", 3)
    busy = pod("busy-0", "busy-uid", kind="StatefulSet", workload="busy", created=-1000)
    kube = FakeKube([pod(), busy])
    sent = []
    detect = watchers(kube, sent.append).log_detectors
    for when in (-80, -79, -78):
        loki.app(when, "ValueError: routine busy workload failure", pod="busy-0")
    busy_history = loki.rows.copy()
    loki.app(-12, "RuntimeError: new busy workload failure", pod="busy-0")
    loki.app(-11, "RuntimeError: worker availability")
    assert detect.poll_once("pod_logs", now=stamp()) == 1
    assert [signal.name for signal in sent] == ["worker"]
    assert all(key[0][2] != "busy" for key in detect.seen["pod_logs"])
    loki.rows.remove(busy_history[0])
    assert detect.poll_once("pod_logs", now=stamp(15)) == 1
    assert [signal.name for signal in sent] == ["worker", "busy"]


def test_baseline_query_budget_rotates_across_namespaces(loki, monkeypatch):
    monkeypatch.setattr(log_detection, "BASELINE_QUERIES_PER_POLL", 1)
    kube = FakeKube([pod(), pod(uid="stage-uid", ns="stage", workload="second")])
    sent = []
    cfg = AppConfig(target_namespaces=["dev", "stage"])
    detect = watchers(kube, sent.append, cfg=cfg).log_detectors
    loki.app(-12, "RuntimeError: new symptom")
    loki.app(-12, "RuntimeError: new symptom", namespace="stage")
    for seconds, namespace in [(0, "dev"), (15, "stage")]:
        loki.calls.clear()
        assert detect.poll_once("pod_logs", now=stamp(seconds)) == 1
        baselines = [params for _, params in loki.calls if int(params["start"]) < stamp(-60)]
        assert len(baselines) == 1 and f'namespace="{namespace}"' in baselines[0]["query"]
    assert [signal.namespace for signal in sent] == ["dev", "stage"]


@pytest.mark.parametrize("replace_last_pod", [False, True])
def test_deferred_baseline_uses_original_window_and_current_pod_uid(loki, replace_last_pod):
    names = [f"workload-{index:02d}" for index in range(25)]
    kube = FakeKube([pod(name, f"{name}-pod-uid", workload=name) for name in names])
    sent = []
    detect = watchers(kube, sent.append).log_detectors
    for name in names:
        loki.app(-12, "RuntimeError: new symptom", pod=name)

    for seconds in (0, 15, 30):
        assert detect.poll_once("pod_logs", now=stamp(seconds)) == 8

    if replace_last_pod:
        kube.pods[-1] = pod(names[-1], "replacement-uid", workload=names[-1])
    loki.calls.clear()
    assert detect.poll_once("pod_logs", now=stamp(45)) == (0 if replace_last_pod else 1)
    assert [signal.name for signal in sent] == (names[:-1] if replace_last_pod else names)
    if not replace_last_pod:
        recent = loki.calls[0][1]
        baseline, = [params for _, params in loki.calls if f'pod=~"{names[-1]}"' in params["query"]]
        assert int(recent["start"]) > stamp(-12)
        assert int(baseline["end"]) == stamp(-50)
        assert sent[-1].detail["evidence"]["row"]["at"] == moment(-12).isoformat()
    assert detect.poll_once("pod_logs", now=stamp(60)) == 0


def test_deferred_baseline_backlog_limits_retained_rows(loki, monkeypatch):
    monkeypatch.setattr(log_detection, "BASELINE_QUERIES_PER_POLL", 1)
    monkeypatch.setattr(log_detection, "MAX_BASELINE_BACKLOG_ROWS", 2)
    names = [f"workload-{index}" for index in range(4)]
    kube = FakeKube([pod(name, f"{name}-pod-uid", workload=name) for name in names])
    sent = []
    detect = watchers(kube, sent.append).log_detectors
    for name in names:
        loki.app(-12, "RuntimeError: new symptom", pod=name)

    assert detect.poll_once("pod_logs", now=stamp()) == 1
    assert "baseline backlog row limit: OverflowError" in detect.status["detect_pod_logs"]["errors"]
    assert [detect.poll_once("pod_logs", now=stamp(seconds)) for seconds in (45, 60, 75)] == [1, 1, 0]
    assert len({signal.name for signal in sent}) == 3


def test_pod_detector_ignores_default_and_explicit_info_debug_levels(loki):
    messages = [
        "using default backend",
        "INFO using default backend",
        f"{moment(-20).isoformat()} [DEBUG] test produced RuntimeError",
        'level=info msg="handled error successfully"',
        "java.io.IOException: stream closed",
        "controllerFault: actual runtime failure",
    ]
    pods = [pod(f"worker-{i}", f"pod-uid-{i}", workload=f"worker-{i}") for i in range(len(messages))]
    sent = []
    detect = watchers(FakeKube(pods), sent.append).log_detectors
    for index, message in enumerate(messages):
        loki.app(-20 + index, message, pod=f"worker-{index}")
    assert detect.poll_once("pod_logs", now=stamp()) == 2
    assert {signal.name for signal in sent} == {"worker-4", "worker-5"}


def test_event_watch_and_retained_warnings_have_disjoint_coverage(loki):
    p = pod(kind="ReplicaSet", workload="replica-a")
    p["status"]["containerStatuses"][0]["state"] = {"waiting": {"reason": "ErrImagePull"}}
    kube = FakeKube([p])
    kube.get_replicaset = lambda ns, name: kube.list_replicasets(ns, limit=500)[0]
    emitted = []
    watch = watchers(kube, emitted.append)
    image_warning = "Failed to pull image"
    watch.handle_event({"type": "Warning", "reason": "Failed", "message": image_warning,
                        "involvedObject": {"kind": "Pod", "namespace": "dev", "uid": UID, "name": POD}})
    assert [(s.source, s.reason) for s in emitted] == [("event_watch", "ErrImagePull")]
    loki.event(-15, "Failed", message=image_warning)
    loki.event(-15, "Failed", message="Failed to inspect resource")
    loki.event(-15, "BackOff", message="Back-off restarting failed container")
    loki.event(-15, "FailedCreatePodSandBox")
    loki.event(-15, "Evicted")
    loki.event(-15, "FailedScheduling", uid="prior-pod")
    loki.event(-15, "Scheduled", event_type="Normal")
    assert watch.log_detectors.poll_once("retained_events", now=stamp()) == 3
    assert {(s.source, s.kind, s.name, s.reason) for s in emitted[1:]} == {
        ("retained_events", "Deployment", "api", f"RetainedEvent/{reason}")
        for reason in ("Failed", "FailedCreatePodSandBox", "Evicted")
    }
    assert watch.log_detectors.poll_once("retained_events", now=stamp(6)) == 0


def test_retained_warning_covers_statefulset_job_and_ready_deployment(loki):
    ready_pod = pod("ready-0", "ready-uid", kind="ReplicaSet", workload="replica-a")
    kube = FakeKube([pod(), pod("batch-0", "batch-uid", kind="Job", workload="batch"), ready_pod])
    kube.get_replicaset = lambda ns, name: kube.list_replicasets(ns, limit=500)[0]
    sent = []
    watch = watchers(kube, sent.append)
    for name, uid in [(POD, UID), ("batch-0", "batch-uid"), ("ready-0", "ready-uid")]:
        watch.handle_event({"type": "Warning", "reason": "Failed", "message": "Failed to pull image",
                            "involvedObject": {"kind": "Pod", "namespace": "dev", "uid": uid, "name": name}})
        loki.event(-16, "Failed", uid=uid, name=name, message="Failed to pull image")
    assert not sent
    assert watch.log_detectors.poll_once("retained_events", now=stamp()) == 3
    assert {(signal.source, signal.kind, signal.name) for signal in sent} == {
        ("retained_events", "StatefulSet", "worker"), ("retained_events", "Job", "batch"),
        ("retained_events", "Deployment", "api"),
    }


def test_retained_storage_eviction_only_defers_to_watch_for_deployments(loki):
    worker = pod()
    deployed = pod("api-0", "api-uid", kind="ReplicaSet", workload="replica-a")
    for item in (worker, deployed):
        item["status"].update(phase="Failed", reason="Evicted")
        md = item["metadata"]
        loki.event(-15, "Evicted", uid=md["uid"], name=md["name"],
                   message="The node was low on resource: ephemeral-storage.")
    sent = []
    detect = watchers(FakeKube([worker, deployed]), sent.append).log_detectors
    assert detect.poll_once("retained_events", now=stamp()) == 1
    assert (sent[0].kind, sent[0].reason) == ("StatefulSet", "RetainedEvent/Evicted")


@pytest.mark.parametrize("source", ["node", "k3s"])
@pytest.mark.parametrize("separator", ["\u2028", "\r"], ids=["unicode-line-separator", "carriage-return"])
def test_runtime_ignores_prefixed_klog_inside_quiet_json_message(loki, source, separator):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = ('{"level":"info","message":"before' + separator
            + '2026-12-04T07:00:00Z E1204 07:00:00.123456 123 kubelet.go:42] unavailable"}')
    loki.runtime(source, -20, body, namespace="dev", pod=POD)

    assert not re.search(log_detection.RUNTIME_PATTERN, body)
    assert log_detection._error_line(body, runtime=True) == ""
    assert detect.poll_once(source + "_logs", now=stamp()) == 0
    assert emitted == []


@pytest.mark.parametrize("source,reason", [("node", "NodeRuntimeError"), ("k3s", "K3sRuntimeError")])
@pytest.mark.parametrize("control", ["\r", "\t"], ids=["carriage-return", "tab"])
@pytest.mark.parametrize("level,expected", [("info", 0), ("error", 1)])
def test_runtime_honors_json_level_with_raw_control_character(loki, source, reason, control, level, expected):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = f'{{"level":"{level}","msg":"Observed{control}Failed to create pod sandbox"}}'
    loki.runtime(source, -20, body, namespace="dev", pod=POD)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once(source + "_logs", now=stamp()) == expected
    assert [(signal.reason, signal.detail["pod_uid"]) for signal in emitted] == [(reason, UID)] * expected


@pytest.mark.parametrize("source", ["node", "k3s"])
@pytest.mark.parametrize("severity", ["E", "F"])
@pytest.mark.parametrize("timestamp", ["2026-12-04T07:00:00.123+09:00", "2026-12-04t07:00:00.123z"],
                         ids=["uppercase-offset", "lowercase-utc"])
def test_runtime_detects_time_field_prefixed_klog(loki, source, severity, timestamp):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = (f'time="{timestamp}" {severity}1204 07:00:00.123456 '
            f'123 kubelet.go:42] "Pod unavailable" pod="dev/{POD}"')
    loki.runtime(source, -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once(source + "_logs", now=stamp()) == 1
    assert len(emitted) == 1
    assert json.loads(loki.calls[0][1]["query"].split(" |~ ", 1)[1]) == log_detection.RUNTIME_PATTERN


@pytest.mark.parametrize("source", ["node", "k3s"])
@pytest.mark.parametrize("prefix", [
    "Dec  4 07:00:00 host kubelet[123]: ",
    "Dec  4 07:00:00 host daemon.err kubelet[123]: ",
    "2026-12-04T07:00:00.123+09:00 ",
])
@pytest.mark.parametrize("severity", ["E", "F"])
def test_runtime_detects_prefixed_klog_severity(loki, source, prefix, severity):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = f'{prefix}{severity}1204 07:00:00.123456 123 kubelet.go:42] "Pod unavailable" pod="dev/{POD}"'
    loki.runtime(source, -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert not re.search(log_detection.JSON_PATTERN, body)
    assert log_detection._error_line(body) == ""
    assert detect.poll_once(source + "_logs", now=stamp()) == 1
    assert len(emitted) == 1
    assert json.loads(loki.calls[0][1]["query"].split(" |~ ", 1)[1]) == log_detection.RUNTIME_PATTERN


@pytest.mark.parametrize("prefix", [
    "Dec  4 07:00:00 host kubelet[123]: ",
    "Dec  4 07:00:00 host daemon.err kubelet[123]: ",
    "2026-12-04T07:00:00.123+09:00 ",
    'time="2026-12-04T07:00:00Z" ',
])
def test_prefixed_klog_housekeeping_and_embedded_severity_are_ignored(loki, prefix):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    housekeeping = (f'{prefix}E1204 07:00:00.123456 123 container_log_manager.go:404] '
                    f'"Failed to rename rotated log" pod="dev/{POD}"')
    quoted = f'{prefix}I1204 07:00:00.123456 123 kubelet.go:42] "saw E1204 07:00" pod="dev/{POD}"'
    double = f'{prefix}{prefix}E1204 07:00:00.123456 123 kubelet.go:42] "Pod unavailable" pod="dev/{POD}"'
    loki.runtime("node", -20, housekeeping)
    loki.runtime("node", -19, quoted)
    loki.runtime("node", -18, double)

    assert re.search(log_detection.RUNTIME_PATTERN, housekeeping)
    assert not re.search(log_detection.RUNTIME_PATTERN, quoted)
    assert not re.search(log_detection.RUNTIME_PATTERN, double)
    assert detect.poll_once("node_logs", now=stamp()) == 0
    assert emitted == []


@pytest.mark.parametrize("source", ["node", "k3s"])
@pytest.mark.parametrize("location,message,error", [
    ("remote_runtime.go:387", "ReopenContainerLog from runtime service failed",
     "rpc error: code = Unimplemented desc = ReopenContainerLog"),
    ("container_log_manager.go:231", "Container log doesn't exist, reopen container log failed",
     "rpc error: code = Unimplemented desc = ReopenContainerLog"),
    ("container_log_manager.go:245", "Failed to rotate log for container", "failed to compress log: permission denied"),
    ("container_log_manager.go:404", "Failed to rename rotated log", "rename: no such file or directory"),
])
def test_runtime_ignores_container_log_housekeeping(loki, source, location, message, error):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    container_id = "a" * 64
    loki.runtime(source, -20, f'E1202 20:59:40.123456 1234 {location}] "{message}" '
                 f'err="{error}" containerID="{container_id}"')

    assert detect.poll_once(source + "_logs", now=stamp()) == 0
    assert emitted == []


@pytest.mark.parametrize("source,reason", [("node", "NodeRuntimeError"), ("k3s", "K3sRuntimeError")])
@pytest.mark.parametrize("caller,operation,status,description,expected", [
    ("remote_runtime.go:569", "ContainerStatus", "Canceled", "context canceled", 0),
    ("remote_runtime.go:312", "StopContainer", "Canceled", "context canceled", 0),
    ("remote_runtime_service.go:312", "StopContainer", "Canceled", "context canceled", 0),
    ("kuberuntime_sandbox.go:72", "RunPodSandbox", "Canceled", "context canceled", 0),
    ("remote_runtime.go:531", "PodSandboxStatus", "Canceled", "context canceled", 0),
    ("controller.go:42", "ContainerStatus", "Canceled", "context canceled", 0),
    ("controller.go:42", "ReconcileWorkload", "Canceled", "context canceled", 1),
    ("remote_runtime.go:569", "SyncWorkload", "Canceled", "context canceled", 0),
    ("remote_runtime.go:569", "ContainerStatus", "Unknown", "context canceled", 1),
    ("remote_runtime.go:569", "ContainerStatus", "NotFound", "container is gone", 1),
    ("remote_runtime.go:569", "ContainerStatus", "DeadlineExceeded", "context deadline exceeded", 1),
    ("remote_runtime.go:312", "StopContainer", "NotFound", "rpc error: code = Canceled desc = inner error", 1),
    ("kuberuntime_sandbox.go:72", "RunPodSandbox", "DeadlineExceeded", "context canceled", 1),
])
def test_runtime_service_rpc_result(loki, source, reason, caller, operation, status, description, expected):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    container_id = "a" * 64
    body = (f'E1204 06:27:28.820285    5977 {caller}] "{operation} from runtime service failed" '
            f'err="rpc error: code = {status} desc = {description}" containerID="{container_id}"')
    loki.runtime(source, -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once(source + "_logs", now=stamp()) == expected
    assert [(signal.reason, signal.detail["pod_uid"]) for signal in emitted] == [(reason, UID)] * expected


@pytest.mark.parametrize("codes,expected", [
    (["Canceled", "Canceled"], 0),
    (["Canceled", "Unknown"], 1),
    (["Unknown", "Canceled"], 1),
])
def test_runtime_service_rpc_uses_every_code_in_the_record(loki, codes, expected):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = ('E1204 06:27:28.820285 5977 remote_runtime.go:569] "ContainerStatus failed" '
            f'err="rpc error: code = {codes[0]} desc = context canceled" '
            f'output="inner rpc error: code = {codes[1]} desc = context canceled" pod="dev/{POD}"')
    loki.runtime("node", -20, body)

    assert detect.poll_once("node_logs", now=stamp()) == expected
    assert [s.detail["pod_uid"] for s in emitted] == [UID] * expected


@pytest.mark.parametrize("code,expected", [("Canceled", 0), ("Unknown", 1)])
def test_runtime_service_rpc_uses_code_nested_in_output(loki, code, expected):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    output = json.dumps(f'inner err="rpc error: code = {code} desc = context canceled"')
    body = ('E1204 06:27:28.820285 5977 remote_runtime.go:569] "ContainerStatus from runtime service failed" '
            f'output={output} pod="dev/{POD}"')
    loki.runtime("node", -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once("node_logs", now=stamp()) == expected
    assert [s.detail["pod_uid"] for s in emitted] == [UID] * expected


@pytest.mark.parametrize("source", ["node", "k3s"])
@pytest.mark.parametrize("code,expected", [("Canceled", 0), ("Unknown", 1)])
def test_runtime_multiline_stop_container_rpc(loki, source, code, expected):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = (f'E1204 06:27:28.820285 5977 remote_runtime.go:312] "StopContainer failed" pod="dev/{POD}" err=<\n'
            f'    rpc error: code = {code} desc = context canceled\n >')
    loki.runtime(source, -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once(source + "_logs", now=stamp()) == expected
    assert [signal.detail["evidence"]["row"]["line"] for signal in emitted] == [body] * expected


@pytest.mark.parametrize("source,reason", [("node", "NodeRuntimeError"), ("k3s", "K3sRuntimeError")])
@pytest.mark.parametrize("result,output,expected", [
    ("success", "error: failed to read temporary file", 0),
    ("failure", "error: failed to read temporary file", 1),
    ("failure", "HTTP 503", 1),
])
def test_runtime_kubelet_probe_result(loki, source, reason, result, output, expected):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = ('time="2026-12-04T06:27:28Z" I1204 06:27:28.820285    5977 prober.go:116] '
            f'"Probe result" probeType="Readiness" pod="dev/{POD}" probeResult="{result}" '
            f'output="{output}"')
    loki.runtime(source, -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once(source + "_logs", now=stamp()) == expected
    assert [(signal.reason, signal.detail["pod_uid"]) for signal in emitted] == [(reason, UID)] * expected


def test_runtime_result_classification_requires_an_anchored_record():
    prefix = 'time="2026-12-04T06:27:28Z" '
    canceled = ('E1204 06:27:28.820285 5977 remote_runtime.go:569] "ContainerStatus failed" '
                'err="rpc error: code = Canceled desc = caller stopped"')
    probe = 'I1204 06:27:28.820285 5977 prober.go:116] "Probe result"'
    assert log_detection._error_line(prefix + probe + ' output="error" probeResult="success"', runtime=True) == ""
    assert log_detection._error_line(prefix + canceled, runtime=True) == ""
    for fault in (canceled.replace("Canceled", "CanceledElse"), prefix + prefix + canceled,
                  probe + ' output="error with result=success"', 'runtime error: ' + probe + ' result=success'):
        assert log_detection._error_line(fault, runtime=True)
    assert log_detection._error_line(canceled) == canceled


@pytest.mark.parametrize("source", ["node", "k3s"])
@pytest.mark.parametrize("result,output,expected", [
    ("success", "HTTP 200\n    error counter: 0", 0),
    ("failure", "HTTP 503", 1),
])
def test_runtime_multiline_probe_result_after_output(loki, source, result, output, expected):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = (f'I1204 06:27:28.820285 5977 prober.go:116] "Probe result" pod="dev/{POD}" '
            f'output=<\n    {output}\n > probeResult="{result}"')
    loki.runtime(source, -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once(source + "_logs", now=stamp()) == expected
    assert [signal.detail["evidence"]["row"]["line"] for signal in emitted] == [body] * expected


@pytest.mark.parametrize("first,last", [("success", "failure"), ("failure", "success")])
def test_runtime_mixed_probe_outcomes_keep_failure(loki, first, last):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = (f'I1204 06:27:28.820285 5977 prober.go:116] "Probe result" pod="dev/{POD}" '
            f'probeResult="{first}" output=<\n    HTTP 503\n > result="{last}"')
    loki.runtime("node", -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once("node_logs", now=stamp()) == 1
    assert emitted[0].detail["pod_uid"] == UID


def test_runtime_multiline_success_and_separate_failed_probe(loki):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    header = f'I1204 06:27:28.820285 5977 prober.go:116] "Probe result" pod="dev/{POD}" '
    success = header + 'probeResult="success" output=<\n    HTTP 200\n    error counter: 0\n >'
    failure = header + 'probeResult="failure" output="HTTP 503"'
    loki.runtime("node", -20, success)
    loki.runtime("node", -18, failure)

    assert all(re.search(log_detection.RUNTIME_PATTERN, body) for body in (success, failure))
    assert detect.poll_once("node_logs", now=stamp()) == 1
    signal, = emitted
    assert (signal.reason, signal.detail["pod_uid"], signal.detail["evidence"]["row"]["line"]) == (
        "NodeRuntimeError", UID, failure)


@pytest.mark.parametrize("message", ["StopContainer failed", "Failed to get container status"])
def test_runtime_kuberuntime_rpc_wrapper(loki, message):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    for when, code in [(-20, "Canceled"), (-18, "Unknown")]:
        fields = {"caller": "kuberuntime/kuberuntime_container.go:42", "msg": message,
                  "err": f"rpc error: code = {code} desc = canceled", "pod": f"dev/{POD}"}
        loki.runtime("node", when, json.dumps(fields))

    assert detect.poll_once("node_logs", now=stamp()) == 1
    signal, = emitted
    assert "code = Unknown" in signal.detail["evidence"]["row"]["line"]


def test_runtime_json_probe_accepts_top_level_pod_object(loki):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = json.dumps({"caller": "prober.go:116", "msg": "Probe failed", "pod": {"namespace": "dev", "name": POD},
                       "output": "error contacting pod=dev/peer-0"})
    loki.runtime("node", -20, body)

    assert detect.poll_once("node_logs", now=stamp()) == 1
    assert emitted[0].detail["pod_uid"] == UID


@pytest.mark.parametrize("record_format", ["klog", "json", "klog-after-block"])
@pytest.mark.parametrize("stream_pod,expected", [(None, 1), (POD, 1), ("peer-0", 0)])
def test_runtime_failed_probe_identity_uses_top_level_fields(loki, record_format, stream_pod, expected):
    emitted = []
    peer = pod("peer-0", "peer-pod-uid", workload="peer")
    detect = watchers(FakeKube([pod(), peer]), emitted.append).log_detectors
    output = 'error contacting pod=dev/peer-0'
    if record_format == "json":
        body = json.dumps({"caller": "prober/prober.go:116", "msg": "Probe result", "pod": f"dev/{POD}",
                           "probeResult": "failure", "output": output})
    elif record_format == "klog-after-block":
        body = (f'I1204 06:27:28.820285 5977 prober.go:116] "Probe result" output=<\n    {output}\n'
                f' > pod="dev/{POD}" probeResult="failure"')
    else:
        body = (f'I1204 06:27:28.820285 5977 prober.go:116] "Probe result" pod="dev/{POD}" '
                f'probeResult="failure" output="{output}"')
    labels = {"pod": stream_pod, "namespace": "dev"} if stream_pod else {}
    loki.runtime("k3s", -20, body, **labels)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once("k3s_logs", now=stamp()) == expected
    assert [(signal.reason, signal.detail["pod_uid"], signal.detail["evidence"]["row"]["line"])
            for signal in emitted] == [("K3sRuntimeError", UID, body)] * expected


@pytest.mark.parametrize("labels,identity,expected", [
    ({"namespace": "dev"}, "", 1),
    ({"pod_uid": UID}, "", 1),
    ({}, f' podUID="{UID}"', 1),
    ({}, "", 0),
    ({"namespace": "dev", "pod_uid": "stage-worker-uid"}, "", 0),
])
def test_runtime_failed_probe_matches_namespace_less_pod(loki, labels, identity, expected):
    emitted = []
    cfg = AppConfig(target_namespaces=["dev", "stage"])
    kube = FakeKube([pod(), pod(ns="stage", uid="stage-worker-uid")])
    detect = watchers(kube, emitted.append, cfg=cfg).log_detectors
    body = (f'I1204 06:27:28.820285 5977 prober.go:116] "Probe result" '
            f'pod="{POD}"{identity} result="failure" output="HTTP 503"')
    loki.runtime("node", -20, body, **labels)

    assert detect.poll_once("node_logs", now=stamp()) == expected
    assert [(s.namespace, s.detail["pod_uid"]) for s in emitted] == [("dev", UID)] * expected


def test_runtime_failed_probe_uses_raw_long_pod_name_and_masks_evidence(loki):
    name = "notificationdispatcher-7cdf67f9c-9plfq"
    emitted = []
    detect = watchers(FakeKube([pod(name=name, workload="notificationdispatcher")]), emitted.append).log_detectors
    body = (f'I1204 06:27:28.820285 5977 prober.go:116] "Probe result" '
            f'pod="dev/{name}" output="HTTP 503" probeResult="failure" password="synthetic-secret"')
    loki.runtime("k3s", -20, body)

    assert detect.poll_once("k3s_logs", now=stamp()) == 1
    signal, = emitted
    assert (signal.name, signal.detail["pod_uid"]) == ("notificationdispatcher", UID)
    line = signal.detail["evidence"]["row"]["line"]
    assert "synthetic-secret" not in line and "[REDACTED]" in line
    assert name not in line and "HTTP 503" in line


@pytest.mark.parametrize("encoding", ["klog", "json"])
@pytest.mark.parametrize("owner,uid,labels,expected", [
    (f"dev/{POD}", "previous-uid", {"pod_uid": UID}, []),
    (f"dev/{POD}", UID, {}, [UID]),
    (POD, UID, {"podUID": "previous-uid"}, []),
    (POD, None, {"namespace": "dev"}, [UID]),
    (None, None, {}, []),
])
def test_failed_probe_attribution_with_peer_in_output(loki, encoding, owner, uid, labels, expected):
    emitted = []
    detect = watchers(FakeKube([pod(), pod("peer-0", "peer-uid")]), emitted.append).log_detectors
    fields = {"output": "HTTP 503 contacting pod=dev/peer-0", "probeResult": "failure"}
    if owner is not None:
        fields["pod"] = owner
    if uid is not None:
        fields["podUID"] = uid
    if encoding == "klog":
        body = ('I1204 06:27:28.820285 5977 prober.go:116] "Probe result" '
                + " ".join(f'{key}="{value}"' for key, value in fields.items()))
    else:
        body = json.dumps({"caller": "prober.go:116", "msg": "Probe result", **fields})
    loki.runtime("k3s", -20, body, **labels)

    assert detect.poll_once("k3s_logs", now=stamp()) == len(expected)
    assert [s.detail["pod_uid"] for s in emitted] == expected


@pytest.mark.parametrize("output", [
    f'"HTTP 503 contacting pod=dev/{POD} and pod=dev/peer-0"',
    '"HTTP 503 contacting pod=dev/peer-0',
])
def test_runtime_failed_probe_without_top_level_pod_ignores_output(loki, output):
    emitted = []
    detect = watchers(FakeKube([pod(), pod("peer-0", "peer-pod-uid")]), emitted.append).log_detectors
    body = (f'I1204 06:27:28.820285 5977 prober.go:116] "Probe result" result="failure" '
            f'output={output}')
    loki.runtime("node", -20, body)

    assert detect.poll_once("node_logs", now=stamp()) == 0
    assert emitted == []


@pytest.mark.parametrize("prefix", ["Dec  4 06:27:28 host kubelet[5977]: ", 'time="2026-12-04T06:27:28Z" '])
@pytest.mark.parametrize("copies,result,output,expected", [
    (1, "success", "error counter: 0", 0),
    (1, "failure", "HTTP 503", 1),
    (2, "success", "error counter: 0", 1),
    (2, "failure", "HTTP 503", 0),
])
def test_runtime_transport_prefixed_json_probe(loki, prefix, copies, result, output, expected):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = prefix * copies + json.dumps({"caller": "prober.go:116", "msg": "Probe result", "level": "info",
                                         "probeResult": result, "pod": f"dev/{POD}", "output": output})
    loki.runtime("node", -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once("node_logs", now=stamp()) == expected
    assert [(signal.reason, signal.detail["pod_uid"]) for signal in emitted] == [("NodeRuntimeError", UID)] * expected


@pytest.mark.parametrize("message,result,output,expected", [
    ("Probe result", "failure", "HTTP 503", 1),
    ("Probe result", "success", "error from command", 0),
    ("Probe succeeded", None, "error from command", 0),
    ("Probe failed", None, "HTTP 503", 1),
    ("Other message", "failure", "error from command", 1),
])
def test_runtime_json_probe_result(loki, message, result, output, expected):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    fields = {"level": "info", "caller": "prober/prober.go:116", "msg": message,
              "output": output, "pod": f"dev/{POD}"}
    if result:
        fields["probeResult"] = result
    body = json.dumps(fields)
    loki.runtime("node", -20, body)

    if expected:
        assert re.search(log_detection.RUNTIME_PATTERN, body)
        assert re.search(log_detection.RUNTIME_PATTERN, json.dumps(dict(reversed(fields.items()))))
    healthy = {"caller": fields["caller"], "msg": "Probe result", "result": "success", "output": "HTTP 200"}
    assert not re.search(log_detection.RUNTIME_PATTERN, json.dumps(healthy))
    assert detect.poll_once("node_logs", now=stamp()) == expected
    assert [signal.reason for signal in emitted] == ["NodeRuntimeError"] * expected


@pytest.mark.parametrize("source,reason", [("node", "NodeRuntimeError"), ("k3s", "K3sRuntimeError")])
@pytest.mark.parametrize("record_format", ["klog", "json"])
def test_runtime_keeps_container_status_failure_from_log_manager(loki, source, reason, record_format):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    container_id = "a" * 64
    message = "Failed to get container status"
    error = "rpc error: code = Unavailable desc = runtime is unavailable"
    if record_format == "json":
        body = json.dumps({"ts": 1796212780000, "caller": "logs/container_log_manager.go:215",
                           "msg": message, "err": error, "worker": 1, "containerID": container_id})
    else:
        body = (f'E1202 20:59:40.123456 1234 container_log_manager.go:215] "{message}" '
                f'err="{error}" worker=1 containerID="{container_id}"')
    loki.runtime(source, -20, body)

    assert detect.poll_once(source + "_logs", now=stamp()) == 1
    signal, = emitted
    assert (signal.reason, signal.detail["pod_uid"]) == (reason, UID)
    assert signal.detail["evidence"]["row"]["line"] == body


@pytest.mark.parametrize("caller,message", [
    ("kuberuntime_sandbox.go:72", "Failed to create pod sandbox"),
    ("cni.go:292", "Failed to configure CNI network"),
    ("operation_generator.go:732", "MountVolume.SetUp failed"),
])
def test_runtime_real_fault_identifies_pod_without_container_id(loki, caller, message):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    body = f'E1204 06:27:28.820285 5977 {caller}] "{message}" pod="dev/{POD}"'
    loki.runtime("node", -20, body)

    assert re.search(log_detection.RUNTIME_PATTERN, body)
    assert detect.poll_once("node_logs", now=stamp()) == 1
    signal, = emitted
    assert (signal.reason, signal.detail["pod_uid"], signal.detail["evidence"]["row"]["line"]) == (
        "NodeRuntimeError", UID, body)


@pytest.mark.parametrize("source", ["node", "k3s"])
@pytest.mark.parametrize("location,message", [
    ("kuberuntime_sandbox.go:72", "Failed to create pod sandbox"),
    ("cni.go:292", "Failed to configure CNI network"),
    ("operation_generator.go:732", "MountVolume.SetUp failed"),
    ("kuberuntime_manager.go:998", "Failed to get container status"),
])
def test_runtime_keeps_other_errors_and_deduplicates_redacted_evidence(loki, source, location, message):
    emitted = []
    detect = watchers(FakeKube([pod()]), emitted.append).log_detectors
    container_id = "a" * 64
    body = (f'E1202 20:59:40.123456 1234 {location}] "{message}" pod="dev/{POD}" '
            f'containerID="{container_id}" err="earlier ReopenContainerLog from runtime service failed" '
            'password=synthetic-secret')
    loki.runtime(source, -20, body)
    loki.runtime(source, -20, body)

    assert detect.poll_once(source + "_logs", now=stamp()) == 1
    signal, = emitted
    assert (signal.name, signal.reason, signal.detail["pod_uid"]) == (
        "worker", "NodeRuntimeError" if source == "node" else "K3sRuntimeError", UID)
    row = signal.detail["evidence"]["row"]
    assert message in row["line"] and "ReopenContainerLog from runtime service failed" in row["line"]
    assert "synthetic-secret" not in json.dumps(row) and "[REDACTED]" in row["line"]
    assert detect.poll_once(source + "_logs", now=stamp(4)) == 0
    assert len(emitted) == 1


@pytest.mark.parametrize("source", ["node", "k3s"])
def test_runtime_error_needs_unique_current_identity(loki, source):
    next_pod = pod("worker-1", "other-live-uid", workload="second")
    next_pod["status"]["containerStatuses"][0]["containerID"] = "containerd://" + "c" * 64
    kube = FakeKube([pod(created=-35, fixture="this-run"), next_pod])
    loki.runtime(source, -42, f'ERROR failed to configure pod="dev/{POD}"')
    loki.runtime(source, -22, f'ERROR failed to configure pod="dev/{POD}" podUID="previous-uid"')
    loki.runtime(source, -19, f'ERROR failed to configure pod="dev/{POD}" containerID={"b" * 64}')
    loki.runtime(source, -18, f'ERROR failed to configure pod="dev/{POD}"', original_time_parsed="false")
    loki.runtime(source, -17, f'ERROR failed to configure pod="dev/{POD}"', node="wrong-host")
    loki.runtime(source, -16, 'ERROR failed to configure network')
    loki.runtime(source, -16, f'ERROR failed to configure {POD}')
    loki.runtime(source, -15, f'ERROR failed to configure pod="dev/{POD}" podUID="{UID}"')
    loki.runtime(source, -13, f'ERROR failed to stop containerd://{"c" * 12}')
    emitted = []
    detect = watchers(kube, emitted.append).log_detectors
    assert detect.poll_once(source + "_logs", now=stamp()) == 2
    assert {s.name for s in emitted} == {"worker", "second"}
    assert {s.detail["evidence"]["row"]["at"] for s in emitted} == {
        moment(-15).isoformat(), moment(-13).isoformat()}


@pytest.mark.parametrize("source", ["node", "k3s"])
def test_runtime_namespace_fields_take_precedence_for_same_pod_name(loki, source):
    other = pod(uid="stage-uid", ns="stage")
    other["status"]["containerStatuses"][0]["containerID"] = f"containerd://{'b' * 64}"
    kube = FakeKube([pod(), other, pod(uid="copy-uid", ns="liveprobe-copy-test")])
    cfg = AppConfig(target_namespaces=["dev", "stage", "liveprobe-copy-test"])
    sent = []
    detect = watchers(kube, sent.append, cfg=cfg).log_detectors
    loki.runtime(source, -24, f'ERROR unable to start pod: podName="{POD}" podNamespace="liveprobe-copy-test"',
                 namespace="dev")
    loki.runtime(source, -23, f'ERROR unable to start pod: podName="{POD}" podNamespace="liveprobe-copy-test"')
    loki.runtime(source, -22, f'ERROR unable to start pod: podName="{POD}" pod_namespace="stage" podUID="{UID}"')
    loki.runtime(source, -21, f'ERROR first pod="dev/{POD}" and second pod="stage/{POD}"')
    loki.runtime(source, -20, f'ERROR unable to start pod "{POD}"', pod=POD)
    loki.runtime(source, -19, f'ERROR pod="{POD}" podUID="{UID}" containerID={"b" * 64}')
    loki.runtime(source, -18, f'ERROR pod="dev/{POD}" podName="different" podUID="{UID}"')
    loki.runtime(source, -18, json.dumps({"level": "error", "pod": {"name": "wrong", "namespace": "dev"},
                                         "podUID": UID}))
    assert detect.poll_once(source + "_logs", now=stamp()) == 0
    loki.runtime(source, -17, f'ERROR could not mount pod: podName="{POD}" podNamespace="stage"')
    loki.runtime(source, -16, f'ERROR could not mount pod: podName="{POD}" podUID="{UID}"')
    loki.runtime(source, -15, f'ERROR could not update pod: podName="{POD}" containerd://{"b" * 12}')
    assert detect.poll_once(source + "_logs", now=stamp()) == 3
    assert {(s.namespace, s.detail["pod_uid"], s.detail["evidence"]["row"]["at"]) for s in sent} == {
        ("stage", "stage-uid", moment(-17).isoformat()), ("dev", UID, moment(-16).isoformat()),
        ("stage", "stage-uid", moment(-15).isoformat()),
    }


@pytest.mark.parametrize("source", ["node", "k3s"])
def test_runtime_error_rejects_conflicting_quoted_pod_name_and_uid(loki, source):
    kube = FakeKube([pod(), pod("worker-1", "other-pod-uid", workload="second")])
    sent = []
    detect = watchers(kube, sent.append).log_detectors
    loki.runtime(source, -12, f'ERROR failed to start pod "worker-1" podUID="{UID}"')
    loki.runtime(source, -11, 'ERROR failed to stop pod \'worker-1\' podUID="other-pod-uid"')
    assert detect.poll_once(source + "_logs", now=stamp()) == 1
    assert [(signal.name, signal.detail["pod_uid"]) for signal in sent] == [("second", "other-pod-uid")]


def test_previous_logs_require_a_current_restart_and_keep_terminal_line(loki, monkeypatch):
    p = pod()
    status = p["status"]["containerStatuses"][0]
    status.update(restartCount=1, lastState={"terminated": {
        "finishedAt": moment(-10).isoformat(), "containerID": "containerd://old"}})
    kube = FakeKube([p])
    emitted = []
    calls = []

    def previous(kube, ns, name, uid, deadline, **options):
        calls.append(options)
        assert (ns, name, uid) == ("dev", POD, UID)
        return f"{moment(-30).isoformat()} ERROR early\n{moment(-9.8).isoformat()} FatalError: terminating"

    monkeypatch.setattr("app.log_detection.read_pod_log", previous)
    detect = watchers(kube, emitted.append).log_detectors
    assert detect.poll_once("previous_container_logs", now=stamp()) == 1
    assert calls == [{"container": "main", "previous": True, "timestamps": True,
                      "tail_lines": 80, "limit_bytes": 32000}]
    assert emitted[0].detail["evidence"]["row"]["line"] == "FatalError: terminating"
    assert detect.poll_once("previous_container_logs", now=stamp(15)) == 0
    detect = watchers(kube, emitted.append).log_detectors

    def restarted_again(*args, **options):
        status.update(restartCount=2)
        return previous(*args, **options)

    monkeypatch.setattr("app.log_detection.read_pod_log", restarted_again)
    assert detect.poll_once("previous_container_logs", now=stamp()) == 0


def test_previous_logs_decode_raw_bytes_before_polling_and_redact_credentials():
    p = pod()
    p["status"]["containerStatuses"][0].update(restartCount=1, lastState={"terminated": {
        "finishedAt": moment(-10).isoformat(), "containerID": "containerd://old"}})
    kube = FakeKube([p])
    calls, emitted, closed = [], [], []
    secret = "synthetic-secret"
    payload = (f"{moment(-14).isoformat()} ERROR earlier failure\n"
               f"{moment(-13).isoformat()} ERROR terminal failure ").encode() + b"\xff" + (
               f" password={secret}\n{moment(-12).isoformat()} INFO shutdown complete\n").encode()

    def read_pod(name, ns, **options):
        calls.append(("uid", name, ns, options))
        return SimpleNamespace(metadata=SimpleNamespace(uid=UID))

    def read_log(name, ns, **options):
        calls.append(("log", name, ns, options))
        if options.get("_preload_content") is False:
            return SimpleNamespace(data=payload, close=lambda: closed.append(True))
        return str(payload)

    kube.core = SimpleNamespace(read_namespaced_pod=read_pod, read_namespaced_pod_log=read_log)
    detect = watchers(kube, emitted.append).log_detectors
    assert detect.poll_once("previous_container_logs", now=stamp()) == 1
    assert [call[0] for call in calls] == ["uid", "log", "uid"]
    assert all(call[1:3] == (POD, "dev") for call in calls)
    assert all(0 < call[3]["_request_timeout"] <= 6 for call in calls)
    options = calls[1][3]
    assert options["_preload_content"] is False
    assert (options["container"], options["previous"], options["timestamps"]) == ("main", True, True)
    assert (options["tail_lines"], options["limit_bytes"]) == (80, 32000)
    assert closed == [True]
    row = emitted[0].detail["evidence"]["row"]
    assert row["at"] == moment(-13).isoformat()
    assert row["line"] == "ERROR terminal failure \ufffd password=[REDACTED]"
    assert secret not in json.dumps(row)


class FakeExecutor:
    def __init__(self, service, uid=UID, *, count=90, idle=4):
        self.service, self.uid = service, uid
        self.count, self.idle = count, idle
        self.sql = []

    def prepare(self, step, *, deadline):
        assert step["type"] == "sql_read" and step["service"] == self.service.name
        parsed = classify(step["sql"], activity_view=self.service.activity_view)
        assert parsed["type"] == "sql_read"
        self.sql.append(step["sql"])
        return {**step, "identity": {"uid": self.uid}}

    def execute(self, step, *, deadline):
        sql = step["sql"]
        column, number = ("setting", 100) if "max_connections" in sql else (
            "sum" if "sum(numbackends)" in sql else "count", self.idle if "state = " in sql else self.count)
        return {"outcome": "applied", "diagnostic_read": True, "output": f"{column}\n{number}\n"}


@pytest.mark.parametrize("fixture", [None, "current-run"])
def test_database_activity_is_read_only_uid_bound_and_thresholded(loki, fixture):
    service = DependencyService(name="worker-db", namespace="dev", pod_name=POD,
                                read_user="diag_user", activity_view="restricted.activity")
    cfg = AppConfig(target_namespaces=["dev"], autonomy={"dependency_services": [service]})
    executor = FakeExecutor(service)
    emitted = []
    detect = watchers(FakeKube([pod(fixture=fixture)]), emitted.append, cfg=cfg,
                      executor=lambda *args: executor).log_detectors
    assert detect.poll_once("database_activity", now=stamp()) == 2
    assert {sig.reason for sig in emitted} == {"DatabaseConnectionSaturation", "DatabaseIdleInTransaction"}
    assert all(sql.endswith("LIMIT 1") for sql in executor.sql)
    assert len(executor.sql) == 3
    if fixture:
        assert "backend_start" in executor.sql[0] and "xact_start" in executor.sql[1]
    else:
        assert "sum(numbackends)" in executor.sql[0]
    assert emitted[-1].detail["evidence"]["row"]["max_connections"] == 100
    assert detect.poll_once("database_activity", now=stamp(30)) == 0
    executor.count = executor.idle = 1
    assert detect.poll_once("database_activity", now=stamp(60)) == 0
    executor.idle = 3
    assert detect.poll_once("database_activity", now=stamp(90)) == 1
    executor.uid = "stale-db-pod"
    assert detect.poll_once("database_activity", now=stamp(120)) == 0
    assert detect.status["detect_database_activity"]["state"] == "degraded"


def test_database_without_activity_view_can_still_detect_connection_pressure(loki):
    service = DependencyService(name="worker-db", namespace="dev", pod_name=POD, read_user="diag_user")
    cfg = AppConfig(target_namespaces=["dev"], autonomy={"dependency_services": [service]})
    executor = FakeExecutor(service)
    sent = []
    detect = watchers(FakeKube([pod()]), sent.append, cfg=cfg, executor=lambda *args: executor).log_detectors
    assert detect.poll_once("database_activity", now=stamp()) == 1
    assert sent[0].reason == "DatabaseConnectionSaturation"
    assert sent[0].detail["evidence"]["row"]["idle_in_transaction"] is None
    assert len(executor.sql) == 2


def test_database_signal_keeps_consumer_identity_separate_from_source():
    service = DependencyService(name="worker-db", namespace="data", pod_name=POD, read_user="diag_user",
                                workloads=["dev/consumer"])
    cfg = AppConfig(target_namespaces=["dev"], autonomy={"dependency_services": [service]})
    kube = FakeKube([pod(ns="data"), pod("consumer-0", "consumer-uid", kind="StatefulSet", workload="consumer")])
    emitted = []
    detect = watchers(kube, emitted.append, cfg=cfg, executor=lambda *_: FakeExecutor(service)).log_detectors

    assert detect.poll_once("database_activity", now=stamp()) >= 1
    for signal in emitted:
        assert (signal.namespace, signal.kind, signal.name) == ("dev", "StatefulSet", "consumer")
        assert (signal.detail["pod"], signal.detail["pod_uid"]) == (POD, UID)
        assert (signal.detail["target_pod"], signal.detail["target_pod_uid"]) == ("consumer-0", "consumer-uid")


def test_slow_database_cannot_consume_next_services_poll_budget(monkeypatch):
    from app import database_detection

    clock = SimpleNamespace(seconds=100.0)
    for module in (log_detection, database_detection, dependency_exec, evidence_logs):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.seconds))

    slow = DependencyService(name="slow", namespace="dev", pod_name="slow-0", read_user="diag")
    fast = DependencyService(name="fast", namespace="dev", pod_name=POD, read_user="diag")
    cfg = AppConfig(target_namespaces=["dev"], autonomy={"dependency_services": [slow, fast]})
    sent, target_reads, execs = [], [], []

    def real_pod_lookup(name, namespace, *, _request_timeout):
        target_reads.append((name, _request_timeout))
        if name == "slow-0":
            clock.seconds += 5 if len(target_reads) == 1 else 3
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, uid="slow-uid" if name == "slow-0" else UID, labels={},
                                     deletion_timestamp=None),
            status=SimpleNamespace(phase="Running"),
        )

    class Transport(KubeExec):
        def run(self, namespace, pod_name, container, argv, *, timeout=None):
            execs.append((pod_name, timeout))
            if pod_name == "slow-0":
                clock.seconds += 20 if timeout is None else timeout
                raise dependency_exec.DependencyError("exec_timed_out")
            return (0, "setting\n100\n") if "max_connections" in argv[-1] else (0, "sum\n97\n")

    transport = Transport(SimpleNamespace(read_namespaced_pod=real_pod_lookup))
    executors = {s.name: PostgresExecutor(s, transport, transport.pods) for s in (slow, fast)}
    kube = FakeKube([pod(), pod("slow-0", "slow-uid", workload="slow")])
    detect = watchers(kube, sent.append, cfg=cfg, executor=lambda ns, workload, name: executors[name]).log_detectors
    assert detect.poll_once("database_activity", now=stamp()) == 1
    assert target_reads[:2] == [("slow-0", 8), ("slow-0", 7)]
    assert execs == [("slow-0", 4), (POD, 12), (POD, 12)]
    assert clock.seconds == 112
    assert sent[0].reason == "DatabaseConnectionSaturation" and sent[0].detail["pod_uid"] == UID
    assert detect.status["detect_database_activity"]["errors"] == ["slow: DatabaseReadUnavailable"]


def test_same_name_previous_fixture_records_and_concurrent_pod_replacement(loki):
    p = pod(created=-25, fixture="this-run")
    kube = FakeKube([p])
    emitted = []
    detect = watchers(kube, emitted.append).log_detectors
    loki.app(-30, "RuntimeError: previous fixture with identical pod name")
    loki.app(-20, "RuntimeError: wrong UID", pod_uid="prior-pod-uid")
    loki.app(-20, "RuntimeError: different run identity", run_id="prior-run")
    loki.event(-20, "FailedMount", uid="prior-pod-uid")
    assert detect.poll_once("pod_logs", now=stamp()) == 0
    assert detect.poll_once("retained_events", now=stamp()) == 0
    loki.app(-19, "RuntimeError: valid current fixture observation", pod_uid=UID)
    loki.event(-19, "FailedMount", uid=UID)
    assert detect.poll_once("pod_logs", now=stamp()) == 1
    assert detect.poll_once("retained_events", now=stamp()) == 1
    assert all(sig.detail["fixture_run"] == "this-run" for sig in emitted)
    loki.app(-18, "RuntimeError: candidate from once-current pod", pod_uid=UID)
    kube.get_pod = lambda ns, name, **options: pod(uid="replacement")
    assert detect.poll_once("pod_logs", now=stamp()) == 0


def test_self_and_copy_test_namespaces_are_excluded_before_reads(loki):
    namespaces = ["liveprobe-system", "liveprobe-observability", "liveprobe-copy-test", "dev"]
    kube = FakeKube([pod(ns=ns) for ns in namespaces])
    for ns in namespaces[:-1]:
        loki.app(-17, "RuntimeError: should be ignored", namespace=ns)
    loki.app(-16, "RuntimeError: copy system", system="shopfront-copy-test")
    emitted = []
    detect = watchers(kube, emitted.append, cfg=AppConfig(target_namespaces=namespaces)).log_detectors
    assert detect.poll_once("pod_logs", now=stamp()) == 0
    assert kube.reads == ["dev"] and not emitted


@pytest.mark.parametrize("store", STORES)
def test_kill_switch_short_circuits_all_io(loki, store):
    kube = FakeKube([pod()])
    detect = watchers(kube, pytest.fail, cfg=AppConfig(target_namespaces=["dev"], **{
        "detect_" + store: False,
    })).log_detectors
    assert detect.poll_once(store, now=stamp()) == 0
    assert not kube.reads and not loki.calls
    assert detect.status["detect_" + store] == {"state": "disabled"}


def test_loki_and_executor_fail_independently(loki, caplog):
    kube = FakeKube([pod()])
    loki.failed.add("node")
    loki.runtime("k3s", -15, f'ERROR could not inspect pod="dev/{POD}"')
    loki.app(-11, "RuntimeError: application symptom")
    loki.event(-13, "FailedMount")
    service = DependencyService(name="db", namespace="dev", pod_name=POD, read_user="diag_user")
    cfg = AppConfig(target_namespaces=["dev"], autonomy={"dependency_services": [service]})
    sent = []
    detect = watchers(kube, sent.append, cfg=cfg, executor=lambda *args: None).log_detectors
    assert detect.poll_once("node_logs", now=stamp()) == 0
    assert detect.poll_once("database_activity", now=stamp()) == 0
    for source in ("pod_logs", "retained_events", "k3s_logs"):
        assert detect.poll_once(source, now=stamp()) == 1
    assert detect.status["detect_node_logs"]["state"] == "degraded"
    assert detect.status["detect_database_activity"]["state"] == "degraded"
    assert "ReadTimeout" in caplog.text and "DatabaseReadUnavailable" in caplog.text
    assert "private connection metadata" not in caplog.text


def test_detection_uses_existing_quarantine_for_reserved_workload_and_labeled_job(loki, offline_store):
    kube = FakeKube([pod(), pod("load-test-1", "job-pod", kind="Job", workload="load-test", fixture="sample-run")])
    cfg = AppConfig(target_namespaces=["dev"])
    engine = Engine(cfg, Settings(_env_file=None), kube, None, None)
    detect = watchers(kube, engine.on_signal, cfg=cfg).log_detectors
    with db.session() as s:
        s.add(Setting(key=quarantine_key("dev", "worker"), value={"evaluation_run_id": "sample-run"}))
    loki.app(-14, "RuntimeError: workload symptom")
    loki.app(-13, "RuntimeError: fixture job symptom", pod="load-test-1")
    assert detect.poll_once("pod_logs", now=stamp()) == 2
    with db.session() as s:
        assert s.scalars(select(Incident)).all() == []
    assert not engine._scheduled


@needs_db
@pytest.mark.parametrize("rag_on", [False, True], ids=["rag-off", "rag-on"])
def test_log_only_fault_opens_incident(loki, rag_on, db_url):
    kube = FakeKube([pod()])
    cfg = AppConfig(target_namespaces=["dev"])
    engine = Engine(cfg, Settings(_env_file=None), kube, None, object() if rag_on else None)
    detect = watchers(kube, engine.on_signal, cfg=cfg).log_detectors
    loki.app(-20, "ValueError: invoice id=first")
    loki.app(-17, "ValueError: invoice id=second")
    assert detect.poll_once("pod_logs", now=stamp()) == 1
    assert detect.poll_once("pod_logs", now=stamp(4)) == 0
    with db.session() as s:
        incident = s.scalars(select(Incident)).one()
        assert incident.signal_reasons == ["ApplicationException"] and incident.signal_count == 1
        assert incident.id in engine._scheduled


class OwnerEvidenceKube(FakeKube):
    """Kubernetes read double for a single log-producing Pod and its controller."""

    def __init__(self, kind):
        from conftest import mk_dep, mk_rs

        owner_kind = "ReplicaSet" if kind == "Deployment" else kind
        owner_name = "replica-a" if kind == "Deployment" else "worker"
        p = pod(kind=owner_kind, workload=owner_name)
        p["metadata"]["labels"] = {"app": "unrelated-label"}
        p["status"]["containerStatuses"][0]["ready"] = False
        if kind == "Pod":
            p["metadata"]["ownerReferences"] = []
        super().__init__([p])
        self.kind = kind
        self.owner = {"kind": kind, "metadata": {"name": "worker", "namespace": "dev", "uid": "worker-uid"},
                      "spec": {"selector": {"matchLabels": {"app": "unrelated-label"}},
                               "template": {"metadata": {"labels": {"app": "unrelated-label"}},
                                            "spec": {"containers": [{"name": "main", "image": "example:v1"}]}}},
                      "status": {"readyReplicas": 0, "replicas": 1}}
        if kind == "Job":
            self.owner["status"] = {"active": 1, "failed": 1}
        elif kind == "DaemonSet":
            self.owner["status"] = {"desiredNumberScheduled": 1, "numberReady": 0}
        self.deployment = mk_dep("worker", 1, "example:v1")
        self.deployment["metadata"]["uid"] = "worker-uid"
        self.deployment["spec"]["selector"] = {"matchLabels": {"app": "unrelated-label"}}
        self.replicaset = mk_rs("replica-a", "worker", 1, "example:v1")
        self.replicaset["metadata"].update(uid="replica-a-uid", namespace="dev")
        self.replicaset["metadata"]["ownerReferences"][0]["uid"] = "worker-uid"

    def list_pods(self, namespace, selector=None, *, limit=500, timeout=8):
        return super().list_pods(namespace, limit=limit, timeout=timeout)

    def list_replicasets(self, namespace, *, limit=500, timeout=8):
        return [deepcopy(self.replicaset)] if self.kind == "Deployment" else []

    def get_replicaset(self, ns, name):
        return deepcopy(self.replicaset) if self.kind == "Deployment" and name == "replica-a" else None

    def get_deployment(self, ns, name):
        return deepcopy(self.deployment) if self.kind == "Deployment" and name == "worker" else None

    def _owner(self, kind, name):
        return deepcopy(self.owner) if self.kind == kind and name == "worker" else None

    def get_statefulset(self, ns, name):
        return self._owner("StatefulSet", name)

    def get_job(self, ns, name):
        return self._owner("Job", name)

    def get_daemonset(self, ns, name):
        return self._owner("DaemonSet", name)

    def get_cronjob(self, ns, name):
        return None

    def get_service(self, ns, name):
        return None

    def list_events(self, ns, **options):
        return []

    def get_node(self, name):
        return None


@pytest.mark.parametrize("source,reason", [("node", "NodeRuntimeError"), ("k3s", "K3sRuntimeError")])
def test_runtime_housekeeping_remains_evidence_without_opening_or_extending_incident(
    loki, offline_intake, source, reason,
):
    kube = OwnerEvidenceKube("Deployment")
    container = kube.pods[0]["status"]["containerStatuses"][0]
    container_id = "0ad6cd2781cd83d2784038ebdb77c4a16aa962d3f1a9928a56f742288cb831f4"
    container.update(ready=True, containerID=f"docker://{container_id}")
    cfg, settings = AppConfig(target_namespaces=["dev"]), Settings(_env_file=None)
    engine = Engine(cfg, settings, kube, None, None)
    detect = watchers(kube, engine.on_signal, cfg=cfg).log_detectors
    prefix = "Dec  2 20:59:40 host-1 daemon.err kubelet[1234]: " if source == "node" else ""
    reopen = (f'{prefix}E1202 20:59:40.123456 1234 remote_runtime.go:387] '
              '"ReopenContainerLog from runtime service failed" '
              'err="rpc error: code = Unimplemented desc = ReopenContainerLog" '
              f'containerID="{container_id}"')
    canceled = (f'{prefix}E1202 20:59:41.123456 1234 remote_runtime.go:569] "ContainerStatus from runtime service failed" '
                f'err="rpc error: code = Canceled desc = context canceled" containerID="{container_id}"')
    probe = (f'{prefix}I1202 20:59:42.123456 1234 prober.go:116] "Probe result" probeResult="success" '
             f'pod="dev/{POD}" output="error counter 0"')
    loki.runtime(source, -20, reopen, node="host-1", original_time_parsed="false")
    loki.runtime(source, -19, canceled, node="host-1")
    loki.runtime(source, -18, probe, node="host-1")
    assert detect.poll_once(source + "_logs", now=stamp()) == 0
    with db.session() as session:
        assert session.scalar(select(Incident.id)) is None

    fault = f'E1202 20:59:55.123456 1234 kuberuntime_sandbox.go:72] "Failed to create pod sandbox" pod="dev/{POD}"'
    loki.runtime(source, -5, fault, node="host-1")
    assert detect.poll_once(source + "_logs", now=stamp()) == 1
    with db.session() as session:
        incident = session.scalars(select(Incident)).one()
        incident_id = incident.id
        assert incident.signal_reasons == [reason] and incident.signal_count == 1

    rotation = json.dumps({"level": "error", "msg": "Failed to rotate log for container",
                           "err": "failed to cleanup logs: permission denied", "containerID": container_id})
    rename = json.dumps({"ts": 1796212800000, "caller": "logs/container_log_manager.go:404",
                         "msg": "Failed to rename rotated log", "err": "rename: no such file or directory",
                         "containerID": container_id})
    loki.runtime(source, 0, rotation, node="host-1")
    loki.runtime(source, 0, rename, node="host-1")
    loki.runtime(source, 1, canceled, node="host-1")
    loki.runtime(source, 2, probe, node="host-1")
    assert detect.poll_once(source + "_logs", now=stamp(10)) == 0
    with db.session() as session:
        incident = session.scalars(select(Incident)).one()
        assert incident.id == incident_id and incident.signal_count == 1

    relations = evidence_relations.Relations.seed("dev", "worker")
    relations.add_pod(relations.namespaces["dev"], POD, kube.pods[0])
    payload, error = evidence_logs.infrastructure_logs(
        settings, source, relations, stamp(-30), stamp(10), time.monotonic() + 1,
    )
    assert error is None
    assert {row["line"] for row in payload["rows"]} == {reopen, fault, rotation, rename, canceled, probe}


@needs_db
@pytest.mark.autonomy
@pytest.mark.parametrize("kind", ["Pod", "StatefulSet", "Job", "DaemonSet", "Deployment"])
def test_log_only_detector_runs_analysis_with_owned_evidence(loki, monkeypatch, db_url, kind):
    """A non-Deployment log signal must reach Core instead of failing collection as a Deployment."""
    from app.models import AgentRun, Evidence, OperatorQuestion, RemediationPlan
    from test_agent_groups import FakeProvider, good, verifier

    kube = OwnerEvidenceKube(kind)
    cfg = AppConfig(target_namespaces=["dev"], recovery={"evidence_recollect": False})
    msg = good(evidence=[{"ref": "E2_pods", "quote": f'"name": "{POD}"', "supports": "current Pod"}],
               root_cause_candidates=[{"cause": "application exception", "confidence": 0.9,
                                       "evidence_refs": ["E2_pods"]}])
    class RecordingProvider(FakeProvider):
        def __init__(self, by_role):
            super().__init__(by_role)
            self.prompts = []

        def complete(self, role, prompt, schema, model, effort, timeout):
            self.prompts.append((role, prompt))
            return super().complete(role, prompt, schema, model, effort, timeout)

    provider = RecordingProvider({role: msg for role in ("k8s_analyst", "log_summarizer", "coordinator",
                                                         "k8s_log_analyst", "cause_reasoner", "recovery_planner")}
                                 | {"group_verifier": {**verifier(), "evidence": msg["evidence"]},
                                    "challenger": {**verifier(), "evidence": msg["evidence"]}})
    engine = Engine(cfg, Settings(_env_file=None), kube, provider, None)

    def empty_optional(*args, **kwargs):
        return Bundle("dev", "worker-0" if kind == "Pod" else "worker")

    for worker in ("_collect_prom", "_collect_loki", "_collect_code_refs", "_collect_depth"):
        monkeypatch.setattr(evidence, worker, empty_optional)
    # Keep the evidence collection under test; suppress only the later health-recheck delay.
    monkeypatch.setattr(Engine, "_observe_recovery", lambda self, iid, first, view, **kw: (False, first))
    detect = watchers(kube, engine.on_signal, cfg=cfg).log_detectors
    loki.app(-20, "ValueError: invoice unavailable")
    assert detect.poll_once("pod_logs", now=stamp()) == 1
    with db.session() as s:
        incident = s.scalars(select(Incident)).one()
        iid = incident.id
        assert incident.signal_reasons == ["ApplicationException"]
    engine.process(iid)

    with db.session() as s:
        incident = s.get(Incident, iid)
        run = s.scalars(select(WorkflowRun).where(WorkflowRun.incident_id == iid)).one()
        stored = list(s.scalars(select(Evidence).where(Evidence.incident_id == iid)))
        analyses = list(s.scalars(select(AgentRun).where(AgentRun.incident_id == iid, AgentRun.role != "router")))
        assert analyses and any(role != "router" for role, _, _ in provider.calls)
        assert incident.status == "awaiting_operator"
        assert (s.scalar(select(RemediationPlan.id).where(RemediationPlan.incident_id == iid)) is not None
                or s.scalar(select(OperatorQuestion.id).where(OperatorQuestion.incident_id == iid)) is not None)
        collection = run.snapshot["collection"]
        assert collection["workload_kind"] == kind
        assert [row["name"] for row in collection["pods"]] == [POD]
        assert any(item.source == "pod_status" and not item.error and item.payload for item in stored)
        if kind != "Deployment":
            assert not any(item.source == "deployment" and item.error for item in stored)
        retained = next(item for item in stored if item.source == "related_logs")
        assert retained.payload["rows"][0]["pod_uid"] == UID
        assert "invoice unavailable" in retained.payload["rows"][0]["line"]
        if kind == "Pod":
            assert collection["pods"][0]["spec"]
        elif kind == "Deployment":
            assert any(item.source == "deployment" and not item.error and item.payload for item in stored)
            assert collection["deployment"]["name"] == "worker"
        else:
            item = next(item for item in stored if item.source == kind.lower())
            assert not item.error and item.payload["kind"] == kind and item.payload["name"] == "worker"
            assert item.payload["uid"] == "worker-uid" and item.payload["status"]
            assert any("E32_workload_owners" in prompt and '"kind": "' + kind + '"' in prompt
                       for role, prompt in provider.prompts if role != "router")


def _freeze_trigger_after_store_failure(engine, iid, source, monkeypatch):
    with db.session() as session:
        run = WorkflowRun(incident_id=iid, status="running", phase="collection", snapshot={})
        session.add(run)
        session.flush()
        engine._workflow_run_id = run.id
        incident = session.get(Incident, iid)
        namespace, workload = incident.namespace, incident.workload

    def empty_reread(*args, **kwargs):
        return Bundle(namespace, workload)

    def unavailable_reread(*args, **kwargs):
        bundle = empty_reread()
        bundle.add(source, f"{namespace}/{workload}", error="Source unavailable")
        return bundle

    for worker in ("_collect_prom", "_collect_loki", "_collect_code_refs"):
        monkeypatch.setattr(evidence, worker, empty_reread)
    monkeypatch.setattr(evidence, "_collect_depth", unavailable_reread)
    monkeypatch.setattr(evidence, "_log_workers", lambda *_args, **_kwargs: ({}, None))
    first = engine._collect_or_reuse(namespace, workload, moment(-60), detection_incident_id=iid)
    # Reopen the checkpoint independently of the incident observations.
    engine._collection_attempts = []
    restored = engine._collect_or_reuse(namespace, workload, moment(-60))
    assert compact_summary(first) == compact_summary(restored)
    return compact_summary(restored)


@pytest.mark.autonomy
def test_missing_workload_owner_asks_observation_question_without_analysis(offline_intake, loki, monkeypatch):
    from app.models import AgentRun, OperatorQuestion, RoutingDecision

    kube = OwnerEvidenceKube("StatefulSet")
    monkeypatch.setattr(kube, "get_statefulset", lambda *_: None)
    cfg = AppConfig(target_namespaces=["dev"], recovery={"evidence_recollect": False})
    engine = Engine(cfg, Settings(_env_file=None), kube, None, None)
    monkeypatch.setattr(Engine, "_call", lambda *_args, **_kwargs: pytest.fail("Required owner evidence is missing"))
    for worker in ("_collect_prom", "_collect_loki", "_collect_code_refs", "_collect_depth"):
        monkeypatch.setattr(evidence, worker, lambda *_args, **_kw: Bundle("dev", "worker"))
    detect = watchers(kube, engine.on_signal, cfg=cfg).log_detectors
    loki.app(-20, "ValueError: invoice unavailable")
    assert detect.poll_once("pod_logs", now=stamp()) == 1
    with db.session() as session:
        iid = session.scalars(select(Incident.id)).one()

    engine.process(iid)

    with db.session() as session:
        incident = session.get(Incident, iid)
        route = session.scalars(select(RoutingDecision).where(RoutingDecision.incident_id == iid)).one()
        question = session.scalars(select(OperatorQuestion).where(OperatorQuestion.incident_id == iid)).one()
        assert incident.status == "awaiting_operator"
        assert route.decided_by == "router_failure"
        assert "statefulset" in route.features["evidence_errors"]
        assert "deployment" not in route.features["evidence_errors"]
        assert question.reason_code == "observation_failed"
        assert session.scalars(select(AgentRun).where(AgentRun.incident_id == iid)).first() is None


@pytest.mark.autonomy
def test_non_deployment_proposal_waits_for_operator(offline_intake, monkeypatch):
    from app import engine as engine_module, router
    from app.models import Action, OperatorQuestion

    cfg = AppConfig(target_namespaces=["dev"])
    engine = Engine(cfg, Settings(_env_file=None), None, None, None)
    with db.session() as session:
        incident = Incident(namespace="dev", workload="worker", fingerprint="dev/worker", title="Application error",
                            signal_reasons=["ApplicationException"], status="analyzing")
        session.add(incident)
        session.flush()
        iid = incident.id
    bundle = Bundle("dev", "worker", workload_kind="StatefulSet")
    decision = router.Decision("NORMAL", "normal_group", {}, "Application error", None, "rules",
                               policy=router.score_models("NORMAL", cfg))
    monkeypatch.setattr(engine, "_retrieve_workflow_memory", lambda *_: ([], None, None, None))
    monkeypatch.setattr(engine, "_save_remediation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine, "_guard_new_change", lambda *_args: False)
    monkeypatch.setattr(engine, "_propose_and_run", lambda *_: pytest.fail("Unexpected automatic action"))
    monkeypatch.setattr(engine_module, "run_group", lambda *_: {
        "status": "verified", "summary": "Application error",
        "action": {"propose": True, "type": "restart", "kind": "Deployment", "name": "worker"},
    })

    engine._run_group(iid, decision, bundle, {"workload": "worker", "signals": ["ApplicationException"]})

    with db.session() as session:
        assert session.get(Incident, iid).status == "awaiting_operator"
        question = session.scalars(select(OperatorQuestion).where(OperatorQuestion.incident_id == iid)).one()
        assert question.reason_code == "authority_boundary"
        assert session.scalars(select(Action).where(Action.incident_id == iid)).first() is None


def test_previous_container_cookie_is_masked_in_audit_and_frozen_e15(offline_intake, monkeypatch):
    p = pod()
    p["status"]["containerStatuses"][0].update(restartCount=1, lastState={"terminated": {
        "finishedAt": moment(-10).isoformat(), "containerID": "containerd://old"}})
    kube = FakeKube([p])
    cookie_one, cookie_two = "synthetic-crumb", "synthetic-session"
    read_calls = []

    def raw_previous(name, ns, **options):
        read_calls.append((name, ns, options))
        body = (f"{moment(-14).isoformat()} ERROR upstream rejected request Cookie: crumb={cookie_one}; sid={cookie_two}\n"
                f'{moment(-13).isoformat()} ERROR ambiguous Cookie: crumb="{cookie_one}; sid={cookie_two}')
        if options.get("_preload_content") is False:
            return SimpleNamespace(data=body.encode(), close=lambda: None)
        return body

    kube.core = SimpleNamespace(
        read_namespaced_pod=lambda name, ns, **opts: SimpleNamespace(metadata=SimpleNamespace(uid=UID)),
        read_namespaced_pod_log=raw_previous,
    )
    cfg = AppConfig(target_namespaces=["dev"], recovery={"evidence_recollect": False})
    engine = Engine(cfg, Settings(_env_file=None), kube, None, None)
    detect = watchers(kube, engine.on_signal, cfg=cfg).log_detectors
    assert detect.poll_once("previous_container_logs", now=stamp()) == 1
    assert len(read_calls) == 1 and read_calls[0][:2] == (POD, "dev") and read_calls[0][2]["previous"]
    with db.session() as session:
        observed = session.scalar(select(AuditLog).where(AuditLog.event == "signal_observed"))
        iid = observed.incident_id
        detail = observed.detail
    row = detail["signal"]["detail"]["evidence"]["row"]
    assert row["line"] == "ERROR ambiguous Cookie: [REDACTED]"
    assert row["at"] == moment(-13).isoformat()
    summary = _freeze_trigger_after_store_failure(engine, iid, "previous_container_logs", monkeypatch)
    assert summary["E15_previous_container_logs"] == [row]
    assert all(value not in json.dumps([detail, summary]) for value in (cookie_one, cookie_two))


def test_alertmanager_webhook_freezes_masked_e18_when_loki_is_down(offline_intake, monkeypatch):
    from app import main

    cfg = AppConfig(target_namespaces=["dev"], recovery={"evidence_recollect": False})
    engine = Engine(cfg, Settings(_env_file=None), None, None, None)
    secret = "synthetic-alert-cookie"
    alert = {
        "status": "firing", "startsAt": moment(-10).isoformat(), "fingerprint": "8c34b089d02fa5b2",
        "labels": {"alertname": "High5xx", "namespace": "dev", "app": "frontend", "severity": "warning",
                   "password": "synthetic-label-password"},
        "annotations": {"summary": f"Checkout failed Cookie: first=synthetic-first; sid={secret}\nCheckout unavailable",
                        "description": "unlisted-annotation"},
    }

    def unavailable(*args, **kwargs):
        raise httpx.ConnectError("Loki unavailable")

    async def request():
        return {"alerts": [alert]}

    monkeypatch.setitem(main.STATE, "engine", engine)
    monkeypatch.setitem(main.STATE, "alert_archive", True)
    monkeypatch.setattr(main, "get_app_config", lambda: cfg)
    monkeypatch.setattr(evidence_logs.httpx, "post", unavailable)
    with pytest.raises(main.HTTPException) as error:
        asyncio.run(main.alertmanager_hook(SimpleNamespace(json=request)))
    assert error.value.status_code == 503
    with db.session() as session:
        incident = session.scalars(select(Incident)).one()
        iid = incident.id
        observed = session.scalar(select(AuditLog).where(AuditLog.incident_id == iid, AuditLog.event == "signal_observed"))
        detail = observed.detail
    summary = _freeze_trigger_after_store_failure(engine, iid, "alert_history", monkeypatch)
    row = detail["signal"]["detail"]["evidence"]["row"]
    assert summary["E18_alert_history"] == [row]
    assert row == {"namespace": "dev", "at": row["at"], "alertname": "High5xx", "app": "frontend",
                   "severity": "warning", "status": "firing", "startsAt": alert["startsAt"],
                   "fingerprint": alert["fingerprint"],
                   "summary": "Checkout failed Cookie: [REDACTED]\nCheckout unavailable"}
    assert all(value not in json.dumps([detail, summary]) for value in (
        secret, "synthetic-first", "synthetic-label-password", "unlisted-annotation"))


def test_reserved_diagnostic_slot_opens_database_incident_at_ordinary_capacity(offline_intake, monkeypatch):
    service = DependencyService(name="worker-db", namespace="dev", pod_name=POD, read_user="liveprobe_diag")
    cfg = AppConfig(target_namespaces=["dev"], recovery={"evidence_recollect": False},
                    autonomy={"dependency_services": [service]})
    kube = FakeKube([pod()])
    engine = Engine(cfg, Settings(_env_file=None), kube, None, None)

    class Transport:
        ordinary_connections = 1
        ordinary_capacity = 96

        def run(self, namespace, pod_name, container, argv, *, timeout):
            assert (namespace, pod_name, container) == ("dev", POD, "postgres")
            assert argv[argv.index("-U") + 1] == service.read_user
            assert "/var/run/postgresql" in argv and "--csv" in argv
            assert any("default_transaction_read_only=on" in option for option in argv)
            if self.ordinary_connections == self.ordinary_capacity and "pg_use_reserved_connections" not in argv[-1]:
                return 1, ""
            return (0, "setting\n100\n") if "max_connections" in argv[-1] else (
                0, f"sum\n{self.ordinary_connections + 1}\n")

    transport = Transport()
    executor = PostgresExecutor(service, transport, lambda *args, **kwargs: {
        "name": POD, "uid": UID, "phase": "Running"})
    detect = watchers(kube, engine.on_signal, cfg=cfg, executor=lambda *args: executor).log_detectors
    assert detect.poll_once("database_activity", now=stamp()) == 0
    transport.ordinary_connections = transport.ordinary_capacity
    assert detect.poll_once("database_activity", now=stamp(30)) == 1
    with db.session() as session:
        incident = session.scalars(select(Incident)).one()
        iid = incident.id
        assert incident.signal_reasons == ["DatabaseConnectionSaturation"]
    summary = _freeze_trigger_after_store_failure(engine, iid, "database_activity", monkeypatch)
    assert len(summary["E30_database_activity"]) == 1
    row = summary["E30_database_activity"][0]
    assert (row["pod"], row["pod_uid"], row["connections"], row["max_connections"]) == (POD, UID, 96, 100)


def test_log_trigger_keeps_source_id_after_store_reread_fails(loki, offline_store, monkeypatch):
    kube = FakeKube([pod()])
    cfg = AppConfig(target_namespaces=["dev"], recovery={"evidence_recollect": False})
    engine = Engine(cfg, Settings(_env_file=None), kube, None, None)
    sent = []
    detect = watchers(kube, sent.append, cfg=cfg).log_detectors
    loki.app(-20, "ValueError: invoice id=first password=synthetic-password")
    loki.app(-17, "ValueError: invoice id=second password=synthetic-password")
    assert detect.poll_once("pod_logs", now=stamp()) == 1
    with db.session() as s:
        incident = Incident(namespace="dev", workload="worker", fingerprint="dev/worker", title="Worker error",
                            signal_reasons=["ApplicationException"], status="open")
        s.add(incident)
        s.flush()
        iid = incident.id
        _observe_signal(s, iid, sent[0], moment())

    summary = _freeze_trigger_after_store_failure(engine, iid, "related_logs", monkeypatch)
    assert summary["E13_related_logs"][0]["pod_uid"] == UID
    assert "ValueError: invoice" in summary["E13_related_logs"][0]["line"]
    assert "synthetic-password" not in json.dumps(summary)
