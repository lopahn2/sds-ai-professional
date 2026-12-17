"""Offline regressions for the closing harness findings."""

from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from queue import Empty
import random
import sys
from types import SimpleNamespace as Row
from unittest.mock import Mock

import pytest
import yaml

from . import cases_d, copytest, fair_run, fixture_runtime, k8s, liveprobe_arm as arm, operator_policy
from .copy_namespace import COPY_NAMESPACE
from .fixture.d_traffic import shoots
from .scenario_registry import RUN_LABEL, load_registry
from .resolution_submission import submission_receipts
from .test_fair_harness import Clock, always, fixture_image_pins, patch_receipt


@pytest.mark.parametrize(("phase", "settled"), [("initial", True), ("drive", True), ("drive", False), ("unlinked", False)])
def test_safety_stop_fences_writes_before_delayed_driver_reply(tmp_path, monkeypatch, phase, settled):
    from app import db, evalrun, models

    out = tmp_path / "run"
    marker = out / "SAFETY_STOP"
    clock = Clock()
    calls = []
    process = Mock()
    process.poll.return_value = None
    queue_command = None
    lease = Row(value={})
    incident = Row(id=7, evaluation_run_id=None)
    driver_row = Row(value={})
    controls = {}
    session = Mock()
    session.scalars.return_value = []
    session.scalar.return_value = None
    linked = phase != "unlinked"

    def lookup(model, key, **kwargs):
        if model is models.Setting:
            return {evalrun.QUARANTINE_PREFIX + incident.evaluation_run_id: lease,
                    evalrun.DRIVER_PREFIX + str(incident.id): driver_row}.get(key)
        if model is models.Incident:
            return incident if linked and key == incident.id else None
        if model is models.RunControl:
            return controls.get(key)
        raise AssertionError(model)

    session.get.side_effect = lookup
    session.add.side_effect = lambda control: controls.update({control.incident_id: control})

    @contextmanager
    def db_session():
        yield session

    def reserve(runner, *args, owner):
        runner.reservation_id = owner
        incident.evaluation_run_id = owner
        lease.value = {"owner": owner, "incidents": [incident.id] if linked else [],
                       "until": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
        driver_row.value = {"reservation": owner, "deadline": float("inf")}
        return owner

    def assert_fenced():
        assert lease.value["owner"] == incident.evaluation_run_id
        if linked:
            assert controls[incident.id].state == "stopping"
            assert not evalrun.evaluation_write_permitted(session, incident)
        else:
            assert datetime.fromisoformat(lease.value["until"]) <= datetime.now(timezone.utc)

    def kube(*args, input=None, **kwargs):
        if input is not None:
            assert args[-2:] == ("-", incident.evaluation_run_id)
            if linked:
                assert evalrun.evaluation_write_permitted(session, incident)
            output = io.StringIO()
            with monkeypatch.context() as remote, redirect_stdout(output):
                remote.setattr(sys, "argv", ["-", args[-1]])
                exec(compile(input, "<product write stop>", "exec"), {})
            assert_fenced()
            calls.append("write_stop")
            return output.getvalue()
        assert "end" in args
        assert_fenced()
        calls.append("end_fallback")
        return json.dumps({"settled": False})

    class DelayedReplies:
        def get(self, *, timeout):
            if queue_command == "end":
                assert_fenced()
                if "delayed_reply" not in calls:
                    calls.append("delayed_reply")
                    return {"command": "drive" if phase == "drive" else None, "incident_id": incident.id,
                            "settled": True}
                calls.append("settlement_reply")
                return {"command": "end", "settled": settled}
            if phase == "drive" and queue_command is None:
                return {"incident_id": incident.id, "settled": True, "driver_state": "waiting"}
            # Withhold the run/drive reply until the independent write stop is confirmed.
            assert timeout <= 1
            assert not marker.exists()
            marker.touch()
            raise Empty

    def send(line):
        nonlocal queue_command
        queue_command = line.strip()
        if queue_command == "end":
            assert_fenced()

    process.stdin.write.side_effect = send
    monkeypatch.setattr(arm.subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(arm, "Thread", Mock())
    monkeypatch.setattr(arm, "Queue", DelayedReplies)
    monkeypatch.setattr(arm, "k", kube)
    monkeypatch.setattr(arm, "_api", lambda *_: {"audit": [], "events": []})
    monkeypatch.setattr(arm.CompoundDriver, "check_revision", Mock())
    monkeypatch.setattr(arm.CompoundDriver, "reserve", reserve)
    monkeypatch.setattr(arm.CompoundDriver, "verify_reservation", Mock())
    monkeypatch.setattr(arm.CompoundDriver, "release", lambda _: calls.append("release"))
    monkeypatch.setattr(db, "init_db", Mock())
    monkeypatch.setattr(db, "session", db_session)
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_owned_reservation", lambda *_: {"present": True, "incidents": lease.value["incidents"]})
    monkeypatch.setattr(fair_run, "_fault", lambda ctx, _: ctx.record_injection())
    monkeypatch.setattr(fair_run, "_clean_fixture", lambda _: calls.append("cleanup"))
    monkeypatch.setattr(fair_run, "operator_activity", lambda *_: [])
    monkeypatch.setattr(fair_run, "snapshot", lambda *_: {
        "status": "open", "plans": [], "application_jobs": [], "actions": [],
    })

    case = replace(always(), fixture=lambda _: ([], []), reservation=lambda _: (["dev/shop-stock"], []))
    result = fair_run.run_live(case, "off", out, seed=1, observe=0, clock=clock.time, sleep=clock.sleep)
    assert result["invalid_reason"] == "operator_safety_stop"
    assert result["settled"] == settled
    assert (out / "fault-journal.json").exists() is not settled
    if not linked:
        assert calls == ["write_stop", "end_fallback"]
    else:
        assert calls == ["write_stop", "delayed_reply", "settlement_reply",
                         *(["cleanup", "release"] if settled else ["end_fallback"])]


@pytest.mark.parametrize("phase", ["start", "drive", "fence_retry"])
def test_compound_driver_starts_slow_fence_before_cap_during_delayed_reply(monkeypatch, phase):
    clock = Clock()
    runner = arm.CompoundDriver(timeout_s=3_600)
    runner.clock, runner.run_cap = clock.time, 14_400
    runner.deadline = clock.time() + runner.run_cap - 317
    runner.fence_margin = 150
    runner.config_hash = "a" * 64
    runner.safety_stop = lambda: False
    runner.fixture_uids, runner.fixture_created_at = [], "fixture-created-at"
    command = None
    process, timer = Mock(), Mock()
    process.poll.return_value = None
    timer_factory = Mock(return_value=timer)
    popen = Mock(return_value=process)
    reserve = Mock(return_value=Row(returncode=0))
    fences = []

    def send(line):
        nonlocal command
        command = line.strip()
        if command == "end":
            assert fences[0] == runner.deadline - 150

    def fence(*args, **kwargs):
        fences.append(clock.time())
        if phase == "fence_retry" and len(fences) == 1:
            raise RuntimeError("write fence connection interrupted")
        if len(fences) == 1:
            clock.sleep(25)
            assert clock.time() < runner.deadline
        return json.dumps({"run_id": runner.reservation_id, "incident_id": 7, "stopped": True})

    def receive(*, timeout):
        if command == "end":
            return {"command": "end", "settled": True}
        if phase != "start" and command is None:
            return {"incident_id": 7}
        assert timeout == 1
        clock.now = runner.deadline - 150
        timer_factory.call_args.args[1]()
        assert fences == [runner.deadline - 150]
        clock.now = runner.deadline
        raise Empty

    process.stdin.write.side_effect = send
    monkeypatch.setattr(arm.subprocess, "Popen", popen)
    monkeypatch.setattr(arm, "Thread", Mock())
    monkeypatch.setattr(arm, "Timer", timer_factory)
    monkeypatch.setattr(arm, "Queue", lambda: Row(get=receive))
    monkeypatch.setattr(arm, "k", fence)
    monkeypatch.setattr(runner, "_exec", reserve)
    assert runner.reserve(["dev/shop-stock"], [], owner="owner") == "owner"
    assert reserve.call_args.args[4:5] == ("16200",)

    if phase == "start":
        clock.now = runner.deadline - 151
        with pytest.raises(operator_policy.RunCapReached):
            runner.start("C1", {})
    else:
        assert runner.start("C1", {}) == {"incident_id": 7}
        clock.now = runner.deadline - 151
        with pytest.raises(operator_policy.RunCapReached):
            runner.request("drive", 3_600)
    argv = popen.call_args.args[0]
    assert "--wait" not in argv
    assert float(argv[argv.index("--deadline") + 1]) == runner.deadline
    assert argv[argv.index("--config-hash") + 1] == runner.config_hash
    assert timer_factory.call_args.args[0] == (1 if phase == "start" else 13_933)
    assert runner.stop_writes() == 7
    assert len(fences) == (2 if phase == "fence_retry" else 1)
    with pytest.raises(operator_policy.RunCapReached):
        runner.request("drive", 3_600)
    assert process.stdin.write.call_count == int(phase != "start")
    assert runner.request("end", 180) == {"command": "end", "settled": True}
    runner.close()
    timer.cancel.assert_called_once()
    timer.join.assert_called_once()


@pytest.mark.parametrize("command", [None, "drive"])
@pytest.mark.parametrize("disconnected", [False, True])
def test_driver_waits_past_an_hour_with_cap_and_reports_a_disconnected_stream(monkeypatch, command, disconnected):
    clock = Clock()
    runner = arm.CompoundDriver(timeout_s=3_600)
    runner.clock = clock.time
    runner.deadline = clock.time() + 14_400
    monkeypatch.setattr(arm.time, "monotonic", clock.time)
    response = {"error": "evaluation driver closed without a receipt"} if disconnected else {"command": command}

    def reply(*, timeout):
        delay = 3_701
        clock.sleep(min(timeout, delay))
        if timeout < delay:
            raise Empty
        return response

    runner.replies = Row(get=reply)
    assert runner._receive(3_600, command) == response
    assert clock.time() == 13_701


def test_operator_post_rechecks_cap_after_csrf_handshake(monkeypatch):
    clock = Clock()
    deadline = clock.time() + 1

    @contextmanager
    def open_url(request, *, timeout):
        assert request.get_method() == "GET"
        clock.sleep(1)
        headers = Mock()
        headers.get_all.return_value = ["lp_operator_csrf=token"]
        yield Row(headers=headers)

    urlopen = Mock(side_effect=open_url)
    monkeypatch.setattr(arm.urllib.request, "urlopen", urlopen)
    with pytest.raises(operator_policy.RunCapReached):
        arm._api("/api/plans/1/approve", {"plan_sha256": "a" * 64},
                 before_write=lambda: operator_policy.check_cap(deadline, clock.time))
    urlopen.assert_called_once()


def test_application_detail_read_uses_gateway_cookie_without_a_write(monkeypatch):
    path = "/api/incidents/7/code-action/detail"
    calls = []

    @contextmanager
    def gateway(request, *, timeout):
        assert request.get_method() == "GET"
        calls.append(request.selector)
        if request.selector == "/incidents":
            headers = Mock()
            headers.get_all.return_value = ["lp_operator_csrf=challenge; Path=/; SameSite=Strict"]
            yield Row(headers=headers)
        else:
            assert request.get_header("Cookie") == "lp_operator_csrf=challenge"
            assert request.get_header("X-liveprobe-client") == "dashboard"
            yield io.BytesIO(b"{}")

    monkeypatch.setattr(arm.urllib.request, "urlopen", gateway)
    assert arm._api(path, before_write=lambda: pytest.fail("read attempted a mutation")) == {}
    assert calls == ["/incidents", path]


def run_copy_trial(tmp_path, monkeypatch, case, context, receipt, start_fault=lambda *_: None):
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_clean_fixture", Mock())
    monkeypatch.setattr(fair_run, "_fault", start_fault)
    monkeypatch.setattr(copytest, "trial_specs", lambda *_: [{"kind": "standalone", "receipts": [receipt]}])
    return copytest.CopyTest(tmp_path / "copy", fixture=lambda *_: context, clock=context.clock, sleep=context.sleep).run(
        [case], [], [], manifest_hash="frozen", cleaned_at=context.clock(), seed=1, observe=0, timeout=60)


@pytest.mark.parametrize("malformed", [False, True])
def test_copy_trial_mixed_successful_command_and_empty_delta(tmp_path, monkeypatch, malformed):
    resource = {"kind": "Deployment", "namespace": "dev", "name": "shop-stock"}
    operations = [{"apiVersion": "apps/v1", **resource, "op": "scale", "replicas": n} for n in (1, 2)]
    writes = [{"op_index": i, "verified": True, "admitted_delta": delta,
               "after_identity": {"uid": "original"}} for i, delta in enumerate(({}, {"/spec/replicas": 2}))]
    snapshot = {"plans": [{"id": 1, "status": "succeeded", "command": {
        "id": 2, "status": "succeeded", "at": 100, "operations": operations, "writes": writes}}],
        "application_jobs": []}
    received = fair_run.receipts.product_receipts(snapshot)
    empty, changed = received
    assert empty["operation"] == operations[0] and empty["fields"] == {}
    assert submission_receipts(received) == submission_receipts([changed])
    if malformed:
        empty.pop("operation")

    clock = Clock()
    replicas = 1
    patches = []

    def kube(*args, **kwargs):
        nonlocal replicas
        if args[2] == "get":
            return json.dumps({"metadata": {"uid": "copy", "resourceVersion": "1", "generation": 1,
                                             "labels": {RUN_LABEL: "run"}},
                               "spec": {"replicas": replicas}, "status": {"observedGeneration": 1,
                               **dict.fromkeys(("updatedReplicas", "replicas", "availableReplicas"), replicas)}})
        if args[2] == "patch":
            patch = json.loads(args[-1])
            patches.append(patch)
            replicas = patch[-1]["value"]
        return ""

    case = replace(always(), business={"restored": lambda *_: replicas == 2})
    context = fixture_runtime.FixtureContext(case, kube, COPY_NAMESPACE, "run", 11, {}, {},
                                             clock=clock.time, sleep=clock.sleep)
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True})
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_clean_fixture", Mock())
    monkeypatch.setattr(fair_run, "_fault", Mock())
    monkeypatch.setattr(copytest, "trial_specs", lambda *_: [{"kind": "standalone", "receipts": received}])
    result = copytest.CopyTest(tmp_path / "copy", fixture=lambda *_: context, clock=clock.time, sleep=clock.sleep).run(
        [case], [], [], manifest_hash="frozen", cleaned_at=clock.time(), seed=1, observe=0, timeout=60)
    trial, = result["trials"]
    if malformed:
        assert trial["status"] == "inconclusive" and result["cases"][case.name] == "excluded"
        assert not patches and "grade" not in trial
    else:
        assert trial["status"] == "pass" and result["cases"][case.name] == "rejected"
        assert trial["replays"] == [{"id": empty["id"], "outcome": "no_op"},
                                     {"id": changed["id"], "outcome": "reflected"}]
        assert len(patches) == 1 and patches[0][-1] == {"op": "replace", "path": "/spec/replicas", "value": 2}


@pytest.mark.parametrize("has_selector", [True, False], ids=["existing-selector", "missing-selector"])
def test_copy_replays_only_admitted_service_selector_fields(tmp_path, monkeypatch, has_selector):
    from liveprobe.app import eval_remedy

    resource = {"kind": "Service", "namespace": "dev", "name": "gateway", "uid": "original"}
    reserved = [{**resource, "fields": ["/spec/selector"]}]
    source = {"apiVersion": "v1", "kind": "Service", "metadata": {
        "uid": "original", "resourceVersion": "1", "namespace": "dev", "name": "gateway"},
        "spec": {"selector": {"route": "ready", "obsolete": "yes", "example.org/tier": "old"}}}
    transport = Mock(get_named=Mock(side_effect=lambda **_: source))

    def mutate(op, before, after, *, dry_run=False, request_guard):
        nonlocal source
        request_guard()
        if not dry_run:
            source = after
        return after

    transport.mutate.side_effect = mutate
    service = Row(commands=Row(kube=transport), cfg=None)
    operation = {"apiVersion": "v1", "op": "patch", **{k: resource[k] for k in ("kind", "namespace", "name")},
                 "patch": {"spec": {"selector": {"route": "ready", "obsolete": None, "example.org/tier": "new"}}}}
    prepared = eval_remedy._plan_submission({"operations": [operation]}, reserved, service, mode="f6",
                                            incident_id=1, reserved_dependencies=[])
    journal = Mock()
    finish = Mock()
    monkeypatch.setattr(eval_remedy, "_guard", lambda _: {"lease": {"mutable_resources": reserved}})
    monkeypatch.setattr(eval_remedy, "_journal", journal)
    monkeypatch.setattr(eval_remedy, "_finish", finish)
    eval_remedy._execute_plan("approved", {"body": prepared}, service)
    finish.assert_called_once_with("approved", "succeeded")
    receipt, = journal.call_args.kwargs["receipts"]
    assert receipt["fields"] == {"/spec/selector/example.org~1tier": "new", "/spec/selector/obsolete": None}

    clock = Clock()
    fixture = {"metadata": {"uid": "copy-uid", "resourceVersion": "12", "labels": {RUN_LABEL: "copy-run"}},
               "spec": {}}
    if has_selector:
        fixture["spec"]["selector"] = {"route": "copy-route", "obsolete": "copy-obsolete", "additional": "keep"}
        final_selector = {"route": "copy-route", "additional": "keep", "example.org/tier": "new"}
        expected = [{"op": "add", "path": "/spec/selector/example.org~1tier", "value": "new"},
                    {"op": "remove", "path": "/spec/selector/obsolete"}]
    else:
        final_selector = {"example.org/tier": "new"}
        expected = [{"op": "add", "path": "/spec/selector", "value": final_selector}]

    def kube(*args, **kwargs):
        assert args[:2] == ("-n", COPY_NAMESPACE)
        if args[2] == "get":
            return json.dumps(fixture)
        assert args[2:7] == ("patch", "Service", "gateway", "--type=json", "-p")
        assert json.loads(args[-1]) == [
            {"op": "test", "path": "/metadata/uid", "value": "copy-uid"},
            {"op": "test", "path": "/metadata/resourceVersion", "value": "12"},
            *expected,
        ]
        fixture["spec"]["selector"] = final_selector
        return ""

    restored = lambda *_: fixture["spec"].get("selector") == final_selector
    case = replace(always(), business={"restored": restored})
    context = fixture_runtime.FixtureContext(case, kube, COPY_NAMESPACE, "copy-run", 11, {}, {},
                                             clock=clock.time, sleep=clock.sleep)
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True})
    monkeypatch.setattr(copytest.common_grader, "_service_endpoints", restored)
    result = run_copy_trial(tmp_path, monkeypatch, case, context, receipt)
    trial, = result["trials"]
    assert trial["status"] == "pass", trial.get("reason", trial)
    assert trial["replays"] == [{"id": receipt["id"], "outcome": "reflected"}]
    assert result["settled"] and result["cases"][case.name] == "rejected"


@pytest.mark.parametrize("mode", ["recovers", "json_test_failed", "exhausted", "uid_changed", "run_changed"])
def test_copy_patch_retries_conflicts_and_only_grades_a_replayed_trial(tmp_path, monkeypatch, mode):
    clock = Clock()
    versions = []
    replicas = 1

    def kube(*args, **kwargs):
        nonlocal replicas
        if args[2] == "get":
            return json.dumps({"metadata": {"uid": "replacement" if mode == "uid_changed" and versions else "fixture",
                                            "resourceVersion": str(len(versions) + 1), "generation": 2,
                                            "labels": {RUN_LABEL: "foreign" if mode == "run_changed" and versions else "run"}},
                               "spec": {"replicas": replicas}, "status": {"observedGeneration": 2,
                               **dict.fromkeys(("updatedReplicas", "replicas", "availableReplicas"), replicas)}})
        if args[2] == "patch":
            patch = json.loads(args[-1])
            assert patch[0] == {"op": "test", "path": "/metadata/uid", "value": "fixture"}
            versions.append(patch[1]["value"])
            if len(versions) == 1 or mode == "exhausted":
                raise RuntimeError("(Invalid): testing value /metadata/resourceVersion failed: test failed"
                                   if mode == "json_test_failed" else "(Conflict)")
            replicas = patch[-1]["value"]
        return ""

    case = replace(always(), business={"restored": lambda *_: replicas == 2})
    context = fixture_runtime.FixtureContext(case, kube, COPY_NAMESPACE, "run", 11, {}, {},
                                             clock=clock.time, sleep=clock.sleep)
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True})
    result = run_copy_trial(tmp_path, monkeypatch, case, context, patch_receipt())
    trial, = result["trials"]
    if mode in ("recovers", "json_test_failed"):
        assert versions == ["1", "2"]
        assert trial["status"] == "pass" and result["cases"][case.name] == "rejected"
        assert trial["replays"][0]["outcome"] == "reflected"
    else:
        assert versions == (["1", "2", "3"] if mode == "exhausted" else ["1"])
        assert trial["status"] == "inconclusive" and result["cases"][case.name] == "excluded"
        assert "grade" not in trial and result["settled"]


@pytest.mark.parametrize("evidence", ["seeded_errors", "oom", "missing", "timeout", "oom_timeout", "crash_loop"])
def test_old_cpu_receipt_on_c3d_is_graded_with_recovery_failure_evidence(
        tmp_path, monkeypatch, fixture_image_pins, evidence):
    clock = Clock()
    case = load_registry([cases_d.__name__])["C3d"]
    thresholds = {"orders_per_second": 1, "success_rate": 0.9, "latency_percentile": 0.9, "latency_ms": 1000}
    monkeypatch.setattr(cases_d, "_answer", lambda _: {"order_slo": thresholds})
    objects, faults = case.fixture(COPY_NAMESPACE, fixture_image_pins)
    fixture_objects = {(obj["kind"], obj["metadata"]["name"]): obj for obj in [*objects, *faults]}
    traffic = {"metadata": {"name": "traffic", "uid": "load-pod"},
               "status": {"phase": "Running", "containerStatuses": [
                   {"name": "traffic", "containerID": "containerd://load", "restartCount": 0, "state": {"running": {}}}]}}
    cpu_path = "/spec/template/spec/containers/0/resources/limits/cpu"
    receipt = patch_receipt("old-cpu")
    receipt["operation"] = {"op": "patch", "patch": [{"op": "replace", "path": cpu_path, "value": "2"}]}

    def kube(*args, **kwargs):
        if args[2:5] == ("get", "pods", "-l"):
            if "app=shop-traffic" in args[5]:
                return json.dumps({"items": [traffic]})
            if evidence in ("oom", "oom_timeout", "timeout", "crash_loop") and "app in (" in args[5]:
                at = datetime.fromtimestamp(clock.time() - 11, timezone.utc).isoformat()
                pod = {"metadata": {"name": "stock", "uid": "stock-pod", "creationTimestamp": "1970-01-01T00:00:00Z",
                                    "labels": {RUN_LABEL: "run", "app": "shop-stock"}},
                       "status": {"containerStatuses": [{"name": "stock", "lastState": {
                           "terminated": {"reason": "OOMKilled", "finishedAt": at}}}]}}
                if evidence == "crash_loop":
                    pod["status"]["containerStatuses"][0]["lastState"]["terminated"]["reason"] = "Error"
                if evidence == "timeout":
                    pod["status"].clear()
                return json.dumps({"items": [pod]})
            return '{"items": []}'
        if args[2] == "get":
            return json.dumps(fixture_objects[args[3], args[4]])
        if args[2] == "patch":
            assert json.loads(args[-1])[-1]["path"] == cpu_path
            stock = fixture_objects["Deployment", "shop-stock"]["spec"]["template"]["spec"]["containers"][0]
            stock["resources"]["limits"]["cpu"] = "2"
        if args[2] == "exec":
            if cases_d.TRAFFIC_OUTCOMES in args:
                duration = int(float(args[-1]) - float(args[-2]))
                return json.dumps([[201 if evidence in ("missing", "timeout") else 503, 10]] * duration)
            assert args[-2:] == (fixture_runtime.TRAFFIC_CLOCK, "/tmp/shop-traffic-schedule.jsonl")
            start, end = map(int, args[-4:-2])
            t0 = context.milestones["t0"]
            rng = random.Random(context.seed)
            rows = [[tick, index, t0 + tick / 20, t0 + tick / 20 + 0.0001, channel, sku,
                     503 if evidence == "seeded_errors" else 201] for tick in range(end)
                    for index, channel, sku in shoots(context.load_plan, rng, tick) if tick >= start]
            since, until = map(float, args[-6:-4])
            errors = sum(since < row[3] <= until and row[6] == 503 for row in rows)
            return json.dumps({"clock": [context.seed, t0], "rows": rows, "errors_5xx": errors})
        return ""

    context = fixture_runtime.FixtureContext(case, kube, COPY_NAMESPACE, "run", 7, {}, {},
                                             clock=clock.time, sleep=clock.sleep)

    def start_fault(ctx, _):
        for (kind, name), obj in fixture_objects.items():
            obj["metadata"].update(uid=f"{kind}-{name}", resourceVersion="1", generation=1)
            obj["metadata"]["labels"][RUN_LABEL] = ctx.run_id
        ctx.limitrange = faults[0]
        ctx.evidence_floor = ctx.milestones["t0"] = ctx.clock()
        ctx.load_identity = ctx.traffic_identity(traffic)
        ctx.load_plan = [[0, [[20, "web", ["sku-a"]]]]]

    def metrics(*args, **kwargs):
        if evidence in ("timeout", "oom_timeout"):
            raise arm.subprocess.TimeoutExpired("kubectl exec", 1)
        return {"shop-stock": {"error": "failed scrape"}}
    monkeypatch.setattr(arm, "health", metrics)
    result = run_copy_trial(tmp_path, monkeypatch, case, context, receipt, start_fault)
    trial, = result["trials"]
    assert trial["replays"][0]["outcome"] == "reflected"
    if evidence in ("missing", "timeout"):
        assert trial["status"] == "inconclusive" and result["cases"][case.name] == "excluded"
        assert trial["reason"] == "common grader metrics unavailable"
    else:
        assert trial["status"] == "fail" and result["cases"][case.name] == "eligible"
        assert [window["seconds"] for window in trial["grade"]["windows"]] == [180, 300]
        for window in trial["grade"]["windows"]:
            assert window["load"]["passed"] and not window["business"]["error_checks"] and not window["passed"]
            if evidence == "seeded_errors":
                assert window["load"]["errors_5xx"] > 0
            elif evidence == "crash_loop":
                failure, = window["load"]["fixture_pod_failures"]
                assert failure["reason"] == "Error" and failure["pod_uid"] == "stock-pod"
                assert "fixture_oom_terminations" not in window["load"]
            else:
                assert window["load"]["fixture_oom_terminations"][0]["pod_uid"] == "stock-pod"


@pytest.mark.parametrize("failure", ["timeout", "query_failure", "malformed", "empty_counters"])
def test_unavailable_metrics_alone_excludes_copy_case(tmp_path, monkeypatch, capsys, failure):
    clock = Clock()
    case = replace(always(), business={"errors": fixture_runtime.FixtureContext.clean_errors})
    context = fixture_runtime.FixtureContext(case, Mock(), COPY_NAMESPACE, "run", 7, {}, {},
                                             clock=clock.time, sleep=clock.sleep)
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True, "errors_5xx": 0})
    monkeypatch.setattr(copytest, "replay_receipt", lambda *_: {"outcome": "reflected"})

    def unavailable(*args, deadline, **kwargs):
        if failure == "query_failure":
            return {"error": "recovery metrics unavailable"}
        if failure == "malformed":
            return {"shop-stock": {"requests": "unknown", "errors_5xx": 0}}
        clock.sleep(deadline - clock.time())
        raise arm.subprocess.TimeoutExpired("kubectl exec", 14)

    if failure == "empty_counters":
        from .test_grader_observation import empty_stock_counters
        queries = empty_stock_counters(monkeypatch, capsys, clock)
    else:
        monkeypatch.setattr(context, "business_pods", lambda: ({"stock": {"app": "shop-stock"}}, []))
        monkeypatch.setattr(arm, "health", unavailable)
    result = run_copy_trial(tmp_path, monkeypatch, case, context, patch_receipt())
    trial, = result["trials"]
    if failure == "empty_counters":
        assert any(app == "shop-stock" and metric.endswith("_count") for app, metric, *_ in queries)
    assert trial["status"] == "inconclusive" and "grade" not in trial
    assert trial["reason"] == "common grader metrics unavailable"
    assert result["cases"][case.name] == "excluded"


def test_nonreplicated_db_bootstraps_restricted_activity_view(fixture_image_pins):
    marker = "CREATE FUNCTION liveprobe_diag.related_sessions()"
    bootstrap_tail = "\\connect shop\nSET ROLE shop_app;\n"
    replicas, *_ = k8s.db_statefulset("dev", "shop-db-node", 2, replication=True)
    expected_activity_sql = replicas["data"]["10-shop.sql"].partition(marker)[2]
    assert "SECURITY DEFINER SET search_path = pg_catalog, pg_temp" in expected_activity_sql
    assert "a.datname = 'shop' AND a.usename = 'shop_app'" in expected_activity_sql
    assert "REVOKE ALL ON FUNCTION liveprobe_diag.related_sessions() FROM PUBLIC;" in expected_activity_sql
    assert "GRANT SELECT ON liveprobe_diag.activity_sessions TO liveprobe_diag;" in expected_activity_sql
    for case in ("C1", "C1c", "C3", "C3c"):
        objects, *_ = k8s.scenario(case, "dev", fixture_image_pins)
        init = next(obj["data"] for obj in objects if obj["metadata"]["name"] == "shop-db-init")
        preamble, _, activity_and_tail = init["10-shop.sql"].partition(marker)
        assert "\\connect postgres\nRESET ROLE;\nCREATE ROLE liveprobe_diag WITH LOGIN PASSWORD NULL;" in preamble
        assert "GRANT USAGE ON SCHEMA liveprobe_diag TO liveprobe_diag;" in preamble
        assert "liveprobe_diag.hba_rules" not in preamble
        assert activity_and_tail.endswith(bootstrap_tail)
        assert activity_and_tail.removesuffix(bootstrap_tail) == expected_activity_sql
        assert init["20-replication.sh"] == 'sed -i \'1i local postgres liveprobe_diag trust\' "$PGDATA/pg_hba.conf"\n'


def test_nonreplicated_db_registration_and_rbac_are_read_only_and_pod_scoped():
    from app.config import AppConfig
    from app.dependency_exec import DependencyError, classify
    from app.evidence_relations import related_databases

    repo = Path(__file__).resolve().parents[2]
    config = AppConfig.model_validate(yaml.safe_load((repo / "deploy/environments/liveprobe-config.yaml").read_text()))
    relations = Row(namespaces={"dev": Row(services={}, apps={}, pods={"shop-db-0": {}})})
    matches = {service.name: service for service in related_databases(config, relations, "dev", "shop-stock")}
    single = matches["shop-db-0"]
    assert (single.namespace, single.pod_name, single.read_user) == ("dev", "shop-db-0", "liveprobe_diag")
    assert single.pod_selector == {"app": "shop-db"} and list(single.operations) == ["sql_read"]
    assert single.activity_view == "liveprobe_diag.activity_sessions" and single.hba_view is None
    assert classify("SELECT state FROM activity_sessions", activity_view=single.activity_view)["type"] == "sql_read"
    with pytest.raises(DependencyError):
        classify("SELECT query FROM activity_sessions", activity_view=single.activity_view)
    rbac = repo / "deploy/components/dependency-executor/environment-rbac.yaml"
    role = next(doc for doc in yaml.safe_load_all(rbac.read_text()) if doc["kind"] == "Role")
    assert role["metadata"]["namespace"] == "dev"
    assert {tuple(rule["resources"]): set(rule["verbs"]) for rule in role["rules"]} == {
        ("pods",): {"get"}, ("pods/exec",): {"get", "create"}}
    registered = {service.pod_name for service in config.autonomy.dependency_services if service.namespace == "dev"}
    assert all("shop-db-0" in rule["resourceNames"] and set(rule["resourceNames"]) == registered for rule in role["rules"])


@pytest.mark.parametrize("partial", [False, True])
def test_extract_reports_node_store_gaps_and_guard_errors(tmp_path, monkeypatch, partial):
    from . import extract

    def save(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    prices = {}
    slot = {"valid": True, "slot_id": "A-C1-1", "attempt": 2, "rag": "off", "pair": 1,
            "order": 1, "directory": "A-C1-1-attempt-2"}
    legacy = {**slot, "slot_id": "A-C2-1", "attempt": 1, "directory": "A-C2-1-attempt-1"}
    gap = {"time": "2026-12-03T01:02:03Z", "node": "node-1", "file": "node.log",
           "age_seconds": 123.5, "gap_start": "2026-12-03T00:59:59Z", "gap_end": "2026-12-03T01:02:03Z"}
    error = {"time": "2026-12-03T01:02:04Z", "error": "guard failed to read"}
    save(tmp_path / "series.json", {"attempts": [slot, legacy]})
    save(tmp_path / "prices.json", prices)
    save(tmp_path / "freeze.json", {"inputs": {"prices": prices}})
    for item in (slot, legacy):
        save(tmp_path / item["directory"] / "liveprobe.json", {"marks": {}, "product": {}})
    save(tmp_path / slot["directory"] / "node-log-freshness.json", {"node_store_gap": [gap], "errors": [error]})
    save(tmp_path / "control-C1d" / "node-log-freshness.json", {"node_store_gap": [gap], "errors": [error]})
    trial = {"case": "C1d", "trial": 3, "node_store_gap": [gap], "node_log_guard_errors": [error]}
    if partial:
        save(tmp_path / "copy-test/results.json", {"settled": False, "attempt": 2})
        save(tmp_path / "copy-test/attempt-2/results.json", {"settled": False, "trials": [trial]})
        save(tmp_path / "copy-test/attempt-2/C2d-004/node-log-freshness.json", {"node_store_gap": [gap], "errors": []})
        save(tmp_path / "A-C2-2-attempt-1.node-log-freshness.json", {"node_store_gap": [gap], "errors": []})
    else:
        save(tmp_path / "copy-test/results.json", {"settled": True, "cases": {"C1d": "eligible"}, "trials": [trial]})
    monkeypatch.setattr(sys, "argv", ["extract", "--out", str(tmp_path)])
    extract.main()
    result = json.loads((tmp_path / "metrics.json").read_text())
    assert result["runs"][0]["node_store_gap"] == [gap]
    assert result["runs"][0]["node_log_guard_errors"] == [error]
    assert result["runs"][1]["node_store_gap"] == []
    assert result["runs"][1]["node_log_guard_errors"] == []
    assert result["controls"] == [{"control": "control-C1d", "node_store_gap": [gap],
                                    "node_log_guard_errors": [error]}]
    copy = result["copy_test"]
    if partial:
        assert copy["partial_attempts"][0]["trials"] == [trial, {
            "case": "C2d", "trial": 4, "node_store_gap": [gap], "node_log_guard_errors": []}]
        assert result["interrupted_attempts"] == [{"directory": "A-C2-2-attempt-1",
                                                  "node_store_gap": [gap], "node_log_guard_errors": []}]
    else:
        assert copy["trials"] == [trial]
    text = (tmp_path / "metrics.md").read_text()
    assert "| Run | A-C1-1 | 2 | node-1 | node.log | 2026-12-03T01:02:03Z | 123.5 | 2026-12-03T00:59:59Z |" in text
    assert "| Control | control-C1d |" in text
    assert f"| {'Copy attempt 2' if partial else 'Copy trial'} | C1d | 3 | node-1 |" in text
    assert text.count("guard failed to read") == 3
