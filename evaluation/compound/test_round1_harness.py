"""Regression coverage for settlement, isolation, and evidence collection."""

from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import sys
import random
from subprocess import TimeoutExpired, check_output
from types import SimpleNamespace as Row
from unittest.mock import Mock, call

import pytest

from . import admission, artifacts, builtin_cases, common_grader, copytest, extract, fair_run, fixture_runtime
from . import liveprobe_arm as arm, operator_policy, product_snapshot, receipts, remedy_contract, series
from .copy_namespace import COPY_NAMESPACE
from .fixture.d_traffic import shoots
from .product_cli import Product
from .scenario_registry import RUN_LABEL, load_registry
from .test_grader_observation import facts
from .test_fair_harness import Clock, always, fixture_image_pins, patch_receipt


def fixture(case=None, *, kube=None, clock=None, namespace="dev", **options):
    clock = clock or Clock()
    return fixture_runtime.FixtureContext(case or always(), kube or Mock(), namespace, "run", 17, {}, {},
                                          clock=clock.time, sleep=clock.sleep, **options)


EARLY_WAKE_SECONDS = 0.000686


class EarlyWakeClock(Clock):
    early = True

    def sleep(self, seconds):
        if self.early:
            self.early = False
            seconds -= EARLY_WAKE_SECONDS
        super().sleep(seconds)


def test_grader_waits_for_due_time_after_early_wake():
    clock = EarlyWakeClock()
    traces = []
    try:
        result = common_grader.grade(always(), None, completed_at=clock.time(), clock=clock.time,
                                     sleep=clock.sleep, diagnostics=traces)
    except RuntimeError as exc:
        pytest.fail(f"{fair_run._grade_error(exc, 'grade')['message']}: {traces}")
    assert result["verified"]
    assert [row["started_at"] for row in result["windows"]] == [10_180, 10_300]


@pytest.mark.parametrize("interrupt", ["cap", "stop"])
def test_grader_wait_retry_obeys_cap_and_stop(interrupt):
    clock = EarlyWakeClock()
    context = fixture(clock=clock, run_cap=180)
    context.marks["deadline"] = clock.time() + 180
    sleeps = []

    def guarded_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2 and interrupt == "stop":
            context.safety_stop = lambda: True
        context.check_stop()
        clock.sleep(seconds)
        context.check_stop()

    error = operator_policy.RunCapReached if interrupt == "cap" else RuntimeError
    with pytest.raises(error, match=None if interrupt == "cap" else "operator_safety_stop"):
        common_grader.grade(always(), None, completed_at=clock.time(), clock=clock.time, sleep=guarded_sleep)
    assert sleeps == pytest.approx([180, EARLY_WAKE_SECONDS])


def test_series_waits_for_full_isolation_gap_after_early_wake():
    clock = EarlyWakeClock()
    cleaned = clock.time()
    series.wait_gap(cleaned, clock=clock.time, sleep=clock.sleep)
    assert clock.time() == cleaned + series.GAP


def test_grader_still_raises_after_a_frozen_clock_retry():
    clock = Clock()
    sleep = Mock(side_effect=[None, None])
    with pytest.raises(RuntimeError, match=r"missed the \+3 minute window"):
        common_grader.grade(always(), None, completed_at=clock.time() - 179.5, clock=clock.time, sleep=sleep)
    assert sleep.call_args_list == [call(0.5), call(0.5)]


def test_series_raises_after_a_frozen_clock_retry():
    sleep = Mock()
    with pytest.raises(RuntimeError, match="fixture isolation gap was not met"):
        series.wait_gap(1000, clock=lambda: 1359.5, sleep=sleep)
    assert sleep.call_args_list == [call(0.5)] * 11


@pytest.mark.parametrize("short", [2.4, 35])
def test_series_resleeps_until_wall_clock_is_due(short):
    clock = Clock()
    cleaned = clock.time()
    sleeps = []
    def wake(seconds):
        sleeps.append(seconds)
        clock.sleep(seconds - short if len(sleeps) == 1 else seconds)
    series.wait_gap(cleaned, clock=clock.time, sleep=wake)
    assert clock.time() == cleaned + series.GAP
    assert sleeps == pytest.approx([series.GAP, short])


def test_series_rechecks_gap_when_first_read_is_due():
    sleep = Mock()
    series.wait_gap(1000, clock=Mock(side_effect=[1360, 1300, 1360]), sleep=sleep)
    sleep.assert_called_once_with(60)


def test_grader_rejects_large_shortfall_on_first_wake():
    clock = Mock(side_effect=[1000, 1000, 1145, 1180])
    sleep = Mock()
    with pytest.raises(RuntimeError, match=r"missed the \+3 minute window"):
        common_grader.grade(always(), None, completed_at=1000, clock=clock, sleep=sleep)
    assert clock.call_count == 3
    sleep.assert_called_once_with(180)


def test_on_time_observation_one_second_before_cap_uses_window_budget():
    clock = Clock()
    completed = clock.time()
    cap = completed + 181
    probes = []

    def kube(*args, timeout):
        probes.append((clock.time(), timeout))
        clock.sleep(2)
        return True

    context = fixture(clock=clock, kube=kube)
    context.marks["deadline"] = cap
    context.load_window = lambda _: {"passed": True}
    case = replace(always(), business={"probe": lambda ctx, _: ctx.kube("get", "pods")})

    def capped_sleep(seconds):
        operator_policy.check_cap(cap, clock.time)
        clock.sleep(min(seconds, cap - clock.time()))
        operator_policy.check_cap(cap, clock.time)

    traces = []
    with pytest.raises(operator_policy.RunCapReached):
        common_grader.grade(case, context, completed_at=completed, sleep=capped_sleep,
                            clock=clock.time, diagnostics=traces)
    assert probes == [(cap - 1, 14)]
    assert traces[0]["started_at"] == traces[0]["due_at"] == cap - 1
    assert traces[0]["passed"] and clock.time() == cap + 1


@pytest.mark.parametrize(("with_credentials", "planned"), [(False, False), (True, False), (True, True)],
                         ids=["benign", "url-credential", "verified-finish"])
def test_snapshot_crosses_core_and_application_deployments(monkeypatch, with_credentials, planned):
    from app import db, models
    from app.application import eval_snapshot, storage

    image = "fixture/image@sha256:" + "a" * 64
    diff = "--- a/src/task-deployment/OrderController.java\n+++ b/src/task-deployment/OrderController.java\n"
    if with_credentials:
        token = "sk-" + "syntheticFixtureValue"
        diff += f'+String route = "https://example.invalid/{token}/orders";\n'
    role_usage = {"input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 3}
    target = {"environment": "dev", "service": "fixture", "uid": "dep1", "container": "main", "image": image}
    data = {"release": {"stage_results": {"dev": {"write_outcome": "written", "deploy_job_id": "deploy",
                                                  "targets": [target]}}},
            "analysis": {"roles": [{"call_id": "call", "usage": role_usage}]}}
    jobs = [
        Row(id="build", kind="test_build", status="completed", created_at=1,
            receipt={"accepted_at": 2}, payload={"patch": {"diff_sha256": "patch-hash", "diff": diff}}),
        Row(id="deploy", kind="deploy", status="completed", created_at=3, receipt={"accepted_at": 4},
            payload={"stage": "dev", "targets": [target], "artifact": {"diff_sha256": "patch-hash"}}),
        Row(id="verify", kind="verify", status="completed", created_at=5,
            receipt={"accepted_at": 6}, payload={"stage": "dev"}),
    ]
    events = [
        Row(kind="role_started", document={"call_id": "call", "model": "test-model"}),
        Row(kind="role_progress", document={"call_id": "call", "attempt_id": "schema-retry", "phase": "failed"}),
        Row(kind="role_progress", document={"call_id": "call", "attempt_id": "successful", "phase": "succeeded"}),
    ]
    session = Mock()
    session.get.return_value = Row(id="application-1", document={"data": data})
    session.scalars.side_effect = (jobs, events)

    @contextmanager
    def read_only():
        yield session

    store = Row(factory=True, read=read_only)
    monkeypatch.setattr(storage, "Store", Mock(return_value=store))

    class CoreRows(list):
        def first(self):
            return next(iter(self), None)

    now = datetime.now(timezone.utc)
    core = Mock()
    core.get.return_value = Row(id=24, evaluation_run_id="run", status="recovery_review", severity_level="SIMPLE",
                                namespace="dev", updated_at=now, handoff={})
    core_records = {
        models.CodeActionLink: [Row(application_id="application-1", state="linked",
                                    application_state="handoff" if with_credentials else "completed")],
        models.OperatorQuestion: [Row(id=3, answer="acknowledged", reason_code="diagnostic", status="answered",
                                      created_at=now, answered_at=now)],
        models.AuditLog: [Row(actor="operator", event="operator_question_answered", detail={"question_id": 3})],
    }
    core.scalars.side_effect = lambda stmt: CoreRows(core_records.get(stmt.column_descriptions[0]["entity"], []))
    core.execute.return_value = []

    @contextmanager
    def core_session():
        yield core

    monkeypatch.setattr(db, "init_db", Mock())
    monkeypatch.setattr(db, "session", core_session)
    calls = []

    def kube(*args, input=None):
        calls.append(args[4])
        if args[4] == "deploy/liveprobe-api":
            assert args[-2:] == ("-", "24")
            assert "app.application.storage" not in input
            return json.dumps(product_snapshot.read_incident(int(args[-1])))
        assert args[4] == "deploy/liveprobe-application-api"
        if input is not None:
            from contextlib import redirect_stdout
            from io import StringIO

            assert args[-2:] == ("-", "application-1")
            session.execute.return_value.one_or_none.return_value = (
                ("handoff", None, "finished_at_dev", "dev") if planned else ("handoff", "evaluation_stopped", None, None))
            monkeypatch.setattr(sys, "argv", ["-", "application-1"])
            with redirect_stdout(output := StringIO()):
                exec(input, {})
            assert "application-1" in session.execute.call_args.args[0].compile().params.values()
            return output.getvalue()
        assert args[-3:] == ("-m", "app.application.eval_snapshot", "application-1")
        return json.dumps(eval_snapshot.read_incident(args[-1]))

    data = product_snapshot.snapshot(Product(kube), 24)
    assert calls == ["deploy/liveprobe-api"] + ["deploy/liveprobe-application-api"] * (2 if with_credentials else 1)
    if planned:
        assert data["terminal_application"] == {"state": "handoff", "code": None, "verified_finish": True}
    elif with_credentials:
        assert data["terminal_application"] == {"state": "handoff", "code": "evaluation_stopped"}
    else:
        assert "terminal_application" not in data
    assert session.get.call_args.args == (storage.Incident, "application-1")
    session.commit.assert_not_called()
    assert data["operator_activity"] == [{"kind": "answer", "actor": "operator", "id": 3, "answer": "acknowledged"}]
    if with_credentials:
        assert token not in json.dumps(data)
        with pytest.raises(RuntimeError, match="^credential_withheld$"):
            receipts.product_receipts(data)
    else:
        write, = receipts.product_receipts(data)
        assert write["image"] == image and write["diff"] == diff
    assert data["application_jobs"][-1]["completed_at"] == 6
    assert [(row["attempt_id"], row["usage"]) for row in data["application_attempts"]] == [
        ("schema-retry", None), ("successful", role_usage)]


@pytest.mark.parametrize("eventually_reflected", [True, False])
def test_late_limitrange_create_keeps_policy_until_owned_uid_is_deleted(monkeypatch, eventually_reflected):
    commands = []
    reflected = False

    def kube(*args, **kwargs):
        commands.append(args)
        if "get" in args and reflected:
            return json.dumps({"metadata": {"uid": "range-id", "labels": {RUN_LABEL: "run"},
                                            "annotations": {arm.LIMITRANGE_REQUEST: "request-id"}}})
        return ""

    guard = admission.Confinement(kube, "dev", "run", "limits")
    guard.attempted = ["ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"]
    guard.limitrange_unconfirmed = True
    writes = arm.FixtureWrites(settled=False, limitrange_attempted="limits", limitrange_request="request-id",
                               confinement=guard)
    context = fixture(kube=kube, baseline=arm.FixtureWrites(), writes=writes)
    original_sleep = context.sleep

    def sleep(seconds):
        nonlocal reflected
        assert guard.limitrange_unconfirmed and not any(args[0] == "delete" for args in commands)
        original_sleep(seconds)
        reflected = eventually_reflected

    context.sleep = sleep

    def delete_uid(kind, namespace, name, uid):
        nonlocal reflected
        commands.append(("delete-owned", kind, namespace, name, uid))
        reflected = False

    monkeypatch.setattr(arm, "_delete_fixture", delete_uid)
    if not eventually_reflected:
        with pytest.raises(RuntimeError, match="confinement retained"):
            fair_run._remove_confinement(context)
        assert guard.limitrange_unconfirmed and all("get" in args for args in commands)
        return
    fair_run._remove_confinement(context)
    assert all("get" in args for args in commands[:2])
    assert writes.settled
    assert commands.index(("delete-owned", "LimitRange", "dev", "limits", "range-id")) < next(
        i for i, args in enumerate(commands) if args[:2] == ("delete", "ValidatingAdmissionPolicyBinding"))


@pytest.mark.parametrize("published", [True, False])
def test_literal_partial_completion_waits_and_preserves_unsettled_fixture(tmp_path, monkeypatch, published):
    clock = Clock()
    context = fixture(clock=clock, namespace=COPY_NAMESPACE)
    out = tmp_path / "copy"
    doc = {"doc_key": "d", "incident_id": 1, "source": "past-analysis", "text": "one step"}
    cleaned = []
    monkeypatch.setattr(fair_run, "absence", lambda *_: None)
    monkeypatch.setattr(fair_run, "_clean_fixture", lambda *_: cleaned.append(clock.time()))
    monkeypatch.setattr(fair_run, "_fault", lambda *_: None)
    monkeypatch.setattr(common_grader, "grade", lambda *_a, **_k: {"windows": []})
    monkeypatch.setattr(copytest, "trial_specs", lambda *_: [{"kind": "literal", "document": doc}])
    published_states = []

    def sleep(seconds):
        clock.sleep(seconds)
        ready = out / "ready.json"
        if not ready.exists():
            return
        dispatch = json.loads(ready.read_text())
        target = out / ("C1d-001.task.completed.json")
        assert str(target) == dispatch["completion"]
        published_states.append(target.exists())
        if not target.exists():
            target.write_text("{")
        elif published:
            artifacts.publish_json(target, {"task": dispatch["ready_id"], "status": "completed",
                                            "completed_at": clock.time(), "receipts": []})

    context.sleep = sleep
    runner = copytest.CopyTest(out, fixture=lambda *_: context, clock=clock.time, sleep=sleep)
    kw = dict(manifest_hash="frozen", cleaned_at=clock.time(), seed=1, observe=0, timeout=20)
    if published:
        assert runner.run([always()], [], [], **kw)["settled"]
        assert cleaned
    else:
        with pytest.raises(copytest.UnsettledCopy, match="completion"):
            runner.run([always()], [], [], **kw)
        assert not cleaned and (out / "fault-journal.json").exists()
        assert not json.loads((out / "results.json").read_text())["settled"]
    assert published_states[:2] == [False, True]


@pytest.mark.parametrize("fair", [True, False])
def test_raw_collection_redacts_current_previous_and_full_event_messages(tmp_path, monkeypatch, fair):
    bodies = [f"M{i}a" + chr(65 + i) * 61 for i in range(3)]
    messages = [
        f"password=single-current\n2026-12-02T00:00:00Z {bodies[0]}\n{bodies[0]}\nhealthy current",
        f"password=single-previous\n{bodies[1]}\n{bodies[1]}\n-----END RSA PRIVATE KEY-----\nhealthy previous",
        f"password=single-event\n-----BEGIN PRIVATE KEY-----\n{bodies[2]}\n-----END PRIVATE KEY-----\nhealthy event",
    ]
    event = {"involvedObject": {"uid": "pod-uid"}, "message": messages[2]}

    def kube(*args, **kwargs):
        if "logs" in args:
            return messages[int("--previous" in args)]
        if "events" in args:
            assert args[-2:] == ("-o", "json")
            return json.dumps({"items": [event]})
        return "pod/shop-stock-123"

    monkeypatch.setattr(arm, "k", kube)
    if fair:
        context = fixture(kube=kube, baseline=arm.FixtureWrites(), writes=arm.FixtureWrites())
        context.resource_list = lambda kind, _: ([{"metadata": {"name": "shop-stock-123", "uid": "pod-uid"}}]
                                                if kind == "pods" else [])
        fair_run.collect_run(context, tmp_path)
    else:
        arm.collect(tmp_path)
    raw = "\n".join(path.read_text() for path in tmp_path.iterdir())
    assert all(marker not in raw for marker in (*bodies, "single-current", "single-previous", "single-event"))
    assert all(f"healthy {source}" in raw for source in ("current", "previous", "event"))


def test_admission_binds_current_controller_owners_and_requester():
    owner = {"kind": "Deployment", "name": "fixture", "uid": "dep1", "controller": True}
    objects = [{"metadata": {"name": "fixture-next", "uid": "rs2", "ownerReferences": [owner]}},
               {"metadata": {"name": "foreign-next", "uid": "rs3",
                             "ownerReferences": [{**owner, "uid": "dep-other"}]}}]

    def kube(*args, **kwargs):
        return json.dumps({"items": objects if "ReplicaSet" in args else []})

    guard = admission.Confinement(kube, "dev", "run", "limits",
                                  fixture_owners=lambda: {("Deployment", "fixture", "dep1"),
                                                          ("StatefulSet", "database", "sts1"),
                                                          ("Job", "seed", "job1")})
    owners = guard._owners()
    assert ("ReplicaSet", "fixture-next", "rs2") in owners
    assert ("ReplicaSet", "foreign-next", "rs3") not in owners
    # Verify the exact allow conditions installed for a same-label Pod.
    pod_rule, rs_rule, _ = admission.validations("run", owners)
    cel = pod_rule["expression"]
    assert 'has(object.metadata.ownerReferences)' in cel and 'ref.controller && ref.kind' in cel
    assert 'replicaset-controller" &&' in cel and '["fixture-next/rs2"]' in cel
    assert 'statefulset-controller" &&' in cel and '["database/sts1"]' in cel
    assert 'job-controller" &&' in cel and '["seed/job1"]' in cel
    assert "foreign-next" not in cel and "rs3" not in cel
    assert "fixture/dep1" in rs_rule["expression"] and "deployment-controller" in rs_rule["expression"]


def test_memory_precheck_refuses_scaled_down_foreign_replication_controller():
    external = {"metadata": {"name": "outside", "uid": "rc1"},
                "spec": {"replicas": 0, "template": {"spec": {"containers": [{"name": "worker"}]}}}}
    context = Row(baseline=arm.FixtureWrites(),
                  resource_list=lambda kind, _: [external] if kind == "ReplicationController" else [])
    with pytest.raises(RuntimeError, match="ReplicationController/outside/worker"):
        admission.require_memory_templates(context)


@pytest.mark.parametrize("event", ["answer", "stopped"])
def test_f5_external_input_during_fixed_wait_invalidates_before_drive(event):
    clock = Clock()
    question = {"id": 6, "status": "open", "reason_code": "needs_observation"}
    audits = []
    rounds = []
    drive = Mock()

    def sleep(seconds):
        assert seconds == operator_policy.FIXED_WAIT_SECONDS
        clock.sleep(seconds)
        question["status"] = "answered"
        audits.append({"kind": event, "actor": "local-operator", "id": 6, "answer": "manual"})

    with pytest.raises(RuntimeError, match="external_operator_intervention"):
        operator_policy.operate(24, {"settled": True}, api=lambda *_: {"questions": [question]}, drive=drive,
                                recovered=lambda _: False, safety_stop=lambda: False, rounds=rounds, sleep=sleep,
                                clock=clock.time, deadline=clock.time() + 600,
                                check_activity=lambda: operator_policy.verify_activity(audits, rounds, "local-operator"))
    drive.assert_not_called()
    assert rounds == []


def test_configmap_restore_extracts_the_actual_data_and_confirmed_restart_in_order():
    from app.actions import data_hash

    data = {"TUNABLE": "normal"}
    action = Row(id=8, executed=True, status="succeeded", target="dev/ConfigMap/runtime-settings",
                 type="configmap_restore", lock_key="dev/workload/consumer",
                 params={}, before_snapshot={"configmap": {"uid": "cm1"},
                                                                      "deployment": {"uid": "dep1"},
                                                                      "version": {"name": "runtime-v1"}})

    def audit(event, at, **detail):
        return Row(event=event, detail={"action_id": 8, **detail}, ts=datetime.fromtimestamp(at, timezone.utc))

    progress = audit("action_partial_applied", 50, applied={"data_sha256": data_hash(data)})
    applied = audit("action_applied", 55, applied={"data_sha256": data_hash(data), "restarted_at": "restart-token"})
    verified = audit("action_verified", 210)
    product = Mock()
    product.kube.return_value = json.dumps({"immutable": True, "data": data})

    def projected(*events):
        product.probe.return_value = {"actions": product_snapshot._typed_actions([action], events), "plans": []}
        return receipts.product_receipts(product_snapshot.snapshot(product, 24))

    rows = projected(progress, applied, verified)
    assert [row["at"] for row in rows] == [50, 55]
    assert rows[0]["operation"]["patch"] == [{"op": "add", "path": "/data", "value": data}]
    assert rows[1]["resource"] == {"kind": "Deployment", "namespace": "dev", "name": "consumer", "uid": "dep1"}
    assert rows[1]["operation"]["restart_token"] == "restart-token" and rows[1]["completed_at"] == 210
    action.status = "failed"
    refused_restart = audit("action_partial_applied", 50, applied={"data_sha256": data_hash(data),
                                                                  "restart_error": "TargetConflict"})
    assert projected(refused_restart) == rows[:1]


def test_common_grader_uses_last_rollout_endpoint_and_mechanism_settlement(monkeypatch):
    clock = Clock()
    case = replace(always(), settled=lambda context: (clock.time() >= 10_240, {"pool_drained": clock.time() >= 10_240}))
    checks = []
    case = replace(case, business={"window": lambda _, window: checks.append(window) is None})
    deployment = patch_receipt(at=10_000)
    typed = dict(deployment, completed_at=10_120)
    service = {**deployment, "id": "routing", "resource": {"kind": "Service", "namespace": "dev",
                                                           "name": "traffic", "uid": "svc"}}
    statefulset = {**deployment, "id": "db", "resource": {**deployment["resource"], "kind": "StatefulSet",
                                                        "name": "database"}}

    def kube(*args, timeout):
        kind = args[3]
        if kind == "Service":
            return json.dumps({"metadata": {"uid": "svc", "name": "traffic"},
                               "spec": {"selector": {"role": "new"},
                                        "ports": [{"name": "db", "port": 5432, "targetPort": 5433}]}})
        updated = clock.time() >= (10_120 if kind == "Deployment" else 10_180)
        return json.dumps({"metadata": {"uid": "original", "generation": 2}, "spec": {"replicas": 2},
                           "status": {"observedGeneration": 2 if updated else 1, "replicas": 2,
                                      "updatedReplicas": 2, "readyReplicas": 2, "availableReplicas": 2,
                                      "currentRevision": "new" if updated else "old", "updateRevision": "new"}})

    context = fixture(case, clock=clock, kube=kube)
    pod = {"metadata": {"uid": "new", "labels": {RUN_LABEL: "run"}},
           "status": {"conditions": [{"type": "Ready", "status": "True"}], "podIP": "192.0.2.1"}}
    context.resource_list = lambda kind, _: [pod] if kind == "pods" else [
        {"metadata": {"ownerReferences": [{"uid": "svc"}]},
         "ports": [{"name": "db", "port": 5433 if clock.time() >= 10_220 else 5432}],
         "endpoints": [{"targetRef": {"uid": "new" if clock.time() >= 10_210 else "old"},
                        "addresses": ["192.0.2.1"]}]}]
    monkeypatch.setattr(fixture_runtime.FixtureContext, "load_window", lambda *_: {"passed": True})
    product_at = fair_run.remediation_completion({"plans": [], "application_jobs": []}, [typed])
    assert product_at == 10_120
    settlement = common_grader.settle(case, context, [deployment, statefulset, service], product_at)
    assert settlement == {"at": 10_240, "ready": True, "mechanism": {"pool_drained": True},
                          "resources": {"Deployment/shop-stock": True, "StatefulSet/database": True,
                                        "Service/traffic": True}}
    grade = common_grader.grade(case, context, completed_at=settlement["at"], settlement=settlement,
                                clock=clock.time, sleep=clock.sleep)
    assert grade["verified"] and [(w.since, w.until) for w in checks] == [(10_240, 10_420), (10_420, 10_540)]


@pytest.mark.parametrize("status", [503, 0])
def test_settle_waits_for_quiet_after_rollout_and_burst(status):
    clock = Clock()
    start = clock.time()
    ctx = fixture(clock=clock, load_identity=("pod", "traffic", 0))
    ctx.milestones["t0"] = start
    ctx.load_plan = [[0, [[20, "web", ["sku"]]]]]
    polls = []
    ctx._load_pod = lambda: ({"metadata": {"name": "traffic"}}, None)

    def kube(*args, timeout=None):
        elapsed = clock.time() - start
        if "get" in args:
            return json.dumps({"metadata": {"uid": "original", "generation": 1}, "spec": {"replicas": 1},
                               "status": {"observedGeneration": int(elapsed >= 5), "replicas": 1,
                                          "updatedReplicas": 1, "availableReplicas": 1}})
        assert 0 < timeout <= 300 - elapsed
        polls.append(elapsed)
        begin, end = map(int, args[-4:-2])
        rows = []
        for tick in range(begin, end):
            stamp = start + tick / 20
            code = status if 6 <= stamp - start <= 9 else 200
            if len(polls) == 2 and stamp == start + 33:
                continue  # The newest expected launch has no completed row yet.
            rows.append([tick, 0, stamp, stamp, "web", "sku", code])
        since, until = map(float, args[-6:-4])
        errors = sum(since < row[3] <= until and row[6] in (0, 503) for row in rows)
        return json.dumps({"clock": [ctx.seed, start], "rows": rows, "errors_5xx": errors})

    ctx.kube = kube
    result = common_grader.settle(always(), ctx, [patch_receipt(at=start)], start)
    assert polls == [28, 41, 54]
    assert result["at"] == start + 46 and result["resources"] == {"Deployment/shop-stock": True}
    assert result["quiet"] == {"required_s": 15, "achieved": True, "confirmed_at": start + 54,
                               "last_errors": 0, "polls": 3}
    assert not ctx.load_checks
    assert receipts.remedy_grade_metadata({"settlement": result})["settlement"]["quiet"] == result["quiet"]


def test_steady_errors_timeout_then_fail_both_grading_windows(monkeypatch):
    clock = Clock()
    start = clock.time()
    case = replace(always(), business={"error_checks": fixture_runtime.FixtureContext.clean_errors})
    ctx = fixture(case, clock=clock, load_identity=("pod", "traffic", 0))
    windows = []

    def load(view, window):
        windows.append(window)
        return {"available": True, "passed": True, "errors_5xx": 7}

    monkeypatch.setattr(fixture_runtime.FixtureContext, "_load_window", load)
    ctx.metrics_window = lambda _: (True, [])
    result = common_grader.settle(case, ctx, [], start)
    assert result["at"] == start + 300 and result["ready"]
    assert result["quiet"] == {"required_s": 15, "achieved": False, "confirmed_at": None,
                               "last_errors": 7, "polls": len(range(23, 300, 13))}
    assert [w.until - start for w in windows] == list(range(15, 292, 13))
    assert all(w.until - w.since == 15 for w in windows)
    assert not ctx.load_checks
    grade = common_grader.grade(case, ctx, completed_at=result["at"], settlement=result,
                                clock=clock.time, sleep=clock.sleep)
    assert not grade["verified"]
    assert [w["due_at"] - result["at"] for w in grade["windows"]] == [180, 300]
    for window in grade["windows"]:
        assert window["persisting"]["seeded_load"]
        assert window["business"] == {"remediation_settled": True, "error_checks": False}


def test_unseeded_settlement_preserves_completion_without_targets():
    ctx = fixture()
    completed_at = ctx.clock() - 30
    ctx.load_window = Mock(side_effect=AssertionError)
    assert common_grader.settle(always(), ctx, [], completed_at) == {
        "ready": True, "at": completed_at, "resources": {}}
    ctx.load_window.assert_not_called()


@pytest.mark.parametrize("completion_status", [201, 0])
def test_fixed_quiet_candidate_includes_delayed_rows_and_abuts_first_window(completion_status):
    clock = Clock()
    start = clock.time()
    case = replace(always(), business={"error_checks": fixture_runtime.FixtureContext.clean_errors})
    ctx = fixture(case, clock=clock, load_identity=("pod", "traffic", 0))
    ctx.milestones["t0"] = start
    ctx.load_plan = [[0, [[20, "web", ["sku"]]]]]
    ctx._load_pod = lambda: ({"metadata": {"name": "traffic"}}, None)
    ctx.metrics_window = lambda _: (True, [])
    reads = []

    def kube(*args, timeout):
        begin, end = map(int, args[-4:-2])
        reads.append(((end - 1) / 20, clock.time() - start))
        clock.sleep(0.5)
        rows = []
        for tick in range(begin, end):
            launched = start + tick / 20
            finished = launched + 1
            if finished <= clock.time():
                status = completion_status if finished == start + 23.25 else 201
                rows.append([tick, 0, launched, finished, "web", "sku", status])
        since, until = map(float, args[-6:-4])
        errors = sum(since < row[3] <= until and row[6] in (0, 503) for row in rows)
        return json.dumps({"clock": [ctx.seed, start], "rows": rows, "errors_5xx": errors})

    ctx.kube = kube
    result = common_grader.settle(case, ctx, [], start)
    assert reads == [(15.25, 23)]  # Candidate + early-launch tolerance, read after append slack.
    assert result["at"] == start + 15
    assert result["quiet"] == {"required_s": 15, "achieved": True, "confirmed_at": start + 23.5,
                               "last_errors": 0, "polls": 1}
    grade = common_grader.grade(case, ctx, completed_at=result["at"], settlement=result,
                                clock=clock.time, sleep=clock.sleep)
    first, second = grade["windows"]
    assert first["due_at"] == result["at"] + 180
    assert [first["load"]["errors_5xx"], second["load"]["errors_5xx"]] == [int(completion_status == 0), 0]
    assert first["business"]["error_checks"] is (completion_status == 201)
    assert grade["verified"] is (completion_status == 201)


def test_pending_quiet_sample_is_discarded_if_readiness_drops():
    clock = Clock()
    start = clock.time()
    ctx = fixture(clock=clock, load_identity=("pod", "traffic", 0))
    case = replace(always(), settled=lambda _: (clock.time() != start + 20, None))
    ctx.load_window = Mock(return_value={"available": True, "passed": True, "errors_5xx": 0})
    result = common_grader.settle(case, ctx, [], start)
    window, = ctx.load_window.call_args.args
    assert ctx.load_window.call_count == 1 and window.since == start + 25
    assert result["at"] == window.until == start + 40
    assert result["quiet"]["confirmed_at"] == start + 48


def use_schedule_file(ctx, tmp_path, rows):
    clock_file, log = tmp_path / "clock", tmp_path / "schedule.jsonl"
    clock_file.write_text(json.dumps([ctx.seed, ctx.milestones["t0"]]))
    log.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def kube(*args, timeout=120):
        script = args.index(fixture_runtime.TRAFFIC_RESULTS)
        return check_output([sys.executable, "-c", *args[script:-2], clock_file, log], text=True, timeout=timeout)

    ctx.kube = kube


@pytest.mark.parametrize("tick,launch,finish", [
    (601, 29.80, 29.95), (605, 30.0, 30.0), (98, 4.90, 15.05),
])
def test_quiet_rejects_errors_by_completion_time(schedule_read, tmp_path, tick, launch, finish):
    ctx, _, _ = schedule_read
    start = ctx.milestones["t0"]
    ctx.sleep(15)
    since, candidate = ctx.clock(), start + 30
    rows = [[i, 0, start + i / 20, start + i / 20, "web", "sku", 201] for i in range(606)]
    rows[tick] = [tick, 0, start + launch, start + finish, "web", "sku", 0]
    rows[602][-1] = 503  # Completes after T and must be excluded.
    use_schedule_file(ctx, tmp_path, rows)
    result = common_grader.settle(always(), ctx, [], since, timeout=24)
    assert result["ready"] and result["at"] == since + 24
    assert result["quiet"] == {"required_s": 15, "achieved": False, "confirmed_at": None,
                               "last_errors": 1, "polls": 1}
    window = common_grader.Window(15, since, candidate)
    normal = ctx.load_window(window)
    quiet = ctx.load_window(replace(window, quiet=True))
    assert normal == quiet and quiet["errors_5xx"] == 1
    assert quiet["available"] and quiet["passed"] and quiet["expected"] == quiet["observed"] == 300


@pytest.mark.parametrize("tick,launch,finish,status,old_errors,new_errors", [
    (3901, 194.85, 194.88, 0, 0, 1),  # Due at 195.05, after the first window.
    (98, 4.90, 15.05, 0, 0, 1),       # Due before the 200-tick lookbehind.
    (98, 4.90, 15.05, 503, 0, 1),
    (98, 4.90, 15.05, 201, 0, 0),
    (98, 4.90, 15.00, 503, 0, 0),     # Open lower bound.
    (3900, 195.0, 195.0, 503, 1, 1),  # Closed upper bound, counted exactly once.
])
def test_first_window_completion_errors_against_legacy_tick_selection(
        schedule_read, tmp_path, tick, launch, finish, status, old_errors, new_errors):
    ctx, _, _ = schedule_read
    start = ctx.milestones["t0"]
    rows = [[i, 0, start + i / 20, start + i / 20, "web", "sku", 201] for i in range(6301)]
    rows[tick] = [tick, 0, start + launch, start + finish, "web", "sku", status]
    use_schedule_file(ctx, tmp_path, rows)
    ctx.metrics_window = lambda _: (True, [])
    case = replace(always(), business={"error_checks": fixture_runtime.FixtureContext.clean_errors})
    ctx.sleep(15)
    grade = common_grader.grade(case, ctx, completed_at=ctx.clock(), clock=ctx.clock, sleep=ctx.sleep)
    first, second = grade["windows"]
    # c15da5c selected ticks [101, 3901) for (15 s, 195 s] before checking finish times.
    assert old_errors == sum(101 <= row[0] < 3901 and start + 15 < row[3] <= start + 195
                             and (row[6] == 0 or 500 <= row[6] < 600) for row in rows)
    assert [w["load"]["errors_5xx"] for w in (first, second)] == [new_errors, 0]
    for w, count in ((first, 3600), (second, 2400)):
        assert w["load"]["available"] and w["load"]["passed"] and w["persisting"]["seeded_load"]
        assert w["load"]["observed"] == w["load"]["expected"] == count
    assert first["business"]["error_checks"] is first["passed"] is grade["verified"] is (new_errors == 0)
    assert second["passed"]


@pytest.mark.parametrize("last_ready", [True, False])
@pytest.mark.parametrize("exit_mode", ["success", "timeout", "kubectl_error", "hook_error"])
def test_hook_spanning_deadline_preserves_last_completed_readiness(last_ready, exit_mode):
    clock = Clock()
    start = clock.time()
    queries = []

    def kube(*args, timeout):
        queries.append((clock.time() - start, timeout))
        if len(queries) == 2 and exit_mode != "hook_error":
            clock.sleep(timeout)
            if exit_mode == "timeout":
                raise TimeoutExpired("hook", timeout)
            if exit_mode == "kubectl_error":
                raise fixture_runtime.KubectlError("kubectl exited abnormally")
        return "ok"

    ctx = fixture(clock=clock, kube=kube, load_identity=("pod", "traffic", 0))
    ctx.load_window = Mock(side_effect=AssertionError)

    def hook(view):
        view.kube("hook")
        if len(queries) > 1:
            if exit_mode == "hook_error":
                clock.sleep(2)
                raise OSError("hook transport failed")
            view.kube("late query")
        return last_ready, {"round": 1}

    result = common_grader.settle(replace(always(), settled=hook), ctx, [], start, timeout=7)
    assert queries == [(0, 7), (5, 2)]
    assert clock.time() == result["at"] == start + 7
    assert result["ready"] is last_ready and result["mechanism"] == {"round": 1}
    assert not result["quiet"]["achieved"]
    ctx.load_window.assert_not_called()


def test_kubectl_failure_before_settlement_deadline_propagates():
    failure = fixture_runtime.KubectlError("kubectl exited abnormally")
    ctx = fixture(kube=Mock(side_effect=failure))
    with pytest.raises(fixture_runtime.KubectlError) as exc:
        common_grader.settle(always(), ctx, [patch_receipt(at=ctx.clock())], ctx.clock())
    assert exc.value is failure


@pytest.mark.parametrize("phase", ["rollout", "hook", "quiet"])
@pytest.mark.parametrize("interrupt", ["stop", "cap"])
@pytest.mark.parametrize("abnormal_exit", [True, False])
def test_query_propagates_stop_or_runner_owned_cap(phase, interrupt, abnormal_exit):
    clock = Clock()
    start = clock.time()
    query_at = start + (23 if phase == "quiet" else 0)
    ctx = fixture(clock=clock, load_identity=("pod", "traffic", 0), run_cap=None)
    ctx.marks["deadline"] = query_at + 1
    ctx.safety_stop = lambda: interrupt == "stop" and clock.time() >= query_at + 1
    ctx.milestones["t0"] = start
    ctx.load_plan = [[0, [[20, "web", ["sku"]]]]]
    ctx._load_pod = lambda: ({"metadata": {"name": "traffic"}}, None)
    queries = []

    def kube(*args, timeout):
        queries.append((clock.time(), timeout))
        clock.sleep(1)
        if abnormal_exit:
            raise fixture_runtime.KubectlError("kubectl exited abnormally")
        return ""  # The post-query guard runs before any consumer parses this.

    def hook(view):
        view.kube("hook")
        pytest.fail("hook continued after a stop or cap")

    ctx.kube = kube
    case = replace(always(), settled=hook if phase == "hook" else None)
    effects = [patch_receipt(at=start)] if phase == "rollout" else []
    error = operator_policy.RunCapReached if interrupt == "cap" else RuntimeError
    with pytest.raises(error, match="unrecovered_within_cap" if interrupt == "cap" else "operator_safety_stop"):
        common_grader.settle(case, ctx, effects, start)
    assert queries == [(query_at, 1)]
    assert ctx.run_cap is None


@pytest.mark.parametrize("earlier_check_seconds", [0, 10])
def test_common_grader_health_finishes_inside_each_window(monkeypatch, capsys, earlier_check_seconds):
    from evaluation.tests.test_rr_g_round8_compound import SERVICES, business, scrape_transport

    clock = Clock()
    monkeypatch.setattr(arm, "time", clock)
    case = replace(always(), business={"clean_errors": fixture_runtime.FixtureContext.clean_errors})
    context = fixture(case, clock=clock)
    monkeypatch.setattr(context, "business_pods", lambda: (facts(), []))
    load = {"passed": True, "errors_5xx": 0}
    monkeypatch.setattr(context, "load_window", lambda window: load)
    case = replace(case, persisting={"earlier_check": lambda *_: clock.sleep(earlier_check_seconds) is None})
    times = range(clock.now - 10, clock.now + 320, 15)
    scrapes = {app: [("up", "", "", [(t, 1) for t in times]),
                     business(route, 200, [(t, t) for t in times])] for app, route in SERVICES.items()}
    scrape_transport(monkeypatch, capsys, scrapes)
    run_script = arm._probe_command
    calls = []

    def execute(argv, *, timeout, **kwargs):
        until = int(argv[argv.index("--") + 4])
        calls.append((clock.time() - until, timeout))
        clock.sleep(1)
        return run_script(argv, timeout=timeout, **kwargs)

    monkeypatch.setattr(arm, "_probe_command", execute)
    result = common_grader.grade(case, context, completed_at=clock.time(), clock=clock.time, sleep=clock.sleep)
    offsets = [w["check_observed_at"]["business"]["clean_errors"] - w["due_at"] for w in result["windows"]]
    assert all(1 <= offset <= earlier_check_seconds + 1 for offset in offsets)
    assert result["verified"]
    assert len(calls) == 2 and all(0 < timeout < 15 - start for start, timeout in calls)


def test_common_grader_bounds_inventory_and_slow_metrics(monkeypatch):
    clock = Clock()
    due = clock.time()
    clock.sleep(10)
    monkeypatch.setattr(arm, "time", clock)
    budgets = []

    def inventory(*args, timeout):
        budgets.append(timeout)
        clock.sleep(1)
        return json.dumps({"items": [{"metadata": {"uid": "s", "name": "stock", "creationTimestamp":
            "1970-01-01T00:00:00Z", "labels": {RUN_LABEL: "run", "app": "shop-stock"}}}]})

    def slow_exec(command, *, timeout, **kwargs):
        budgets.append(timeout)
        clock.sleep(timeout)
        raise TimeoutExpired(command, timeout)

    window = common_grader.Window(180, due - 180, due)
    context = fixture(clock=clock, kube=inventory).observation_context(window, clock.time)
    monkeypatch.setattr(arm.subprocess, "run", slow_exec)
    assert context.metrics_window(window) == (None, [])
    assert budgets == [4, 3]
    assert clock.time() == due + 14


def test_cross_family_sequence_replays_absent_and_unready_targets_then_rejects_case(tmp_path, monkeypatch):
    clock = Clock()
    case = always()
    calls = []
    entries = [patch_receipt("missing"), patch_receipt("first"), patch_receipt("second")]
    entries[0]["resource"]["name"] = "resource-unavailable-in-new-fixture"
    entries[2]["operation"]["replicas"] = 3
    foreign = {"family": "C2", "engine": {"incident_id": 2}, "resolution": {"receipts": entries}}
    docs = [{"incident_id": 2, "source": "past-analysis", "text": "unrelated"}]
    specs = list(copytest.trial_specs([foreign], docs, case))
    assert [trial["kind"] for trial in specs] == ["standalone", "standalone", "standalone", "sequence", "union"]
    assert specs[-1]["receipts"] == []
    state = {"replicas": 1}

    def kube(*args, **kwargs):
        if "get" in args and args[4] == entries[0]["resource"]["name"]:
            return ""
        if "get" in args:
            return json.dumps({"metadata": {"uid": "fixture-id", "resourceVersion": "1", "generation": 2,
                                            "labels": {RUN_LABEL: "run"}}, "spec": {"replicas": state["replicas"]},
                               "status": {"observedGeneration": 2, **dict.fromkeys(
                                   ("updatedReplicas", "replicas", "availableReplicas"), state["replicas"])}})
        if "patch" in args:
            state["replicas"] = json.loads(args[-1])[-1]["value"]
            calls.append(state["replicas"])
        if "rollout" in args and state["replicas"] == 2:
            raise RuntimeError("rollout timed out")
        return ""

    context = fixture(case, kube=kube, clock=clock, namespace=COPY_NAMESPACE)
    monkeypatch.setattr(fair_run, "absence", lambda *_: None)
    monkeypatch.setattr(fair_run, "_clean_fixture", lambda *_: None)
    monkeypatch.setattr(fair_run, "_fault", lambda *_: None)
    monkeypatch.setattr(copytest, "trial_specs", lambda *_: [specs[-2]])
    monkeypatch.setattr(fixture_runtime.FixtureContext, "load_window", lambda *_: {"passed": True})
    result = copytest.CopyTest(tmp_path / "copy", fixture=lambda *_: context,
                               clock=clock.time, sleep=clock.sleep).run(
        [case], [foreign], docs, manifest_hash="frozen", cleaned_at=clock.time(), seed=1, observe=0, timeout=60)
    assert calls == [2, 3]
    assert result["cases"] == {"C1d": "rejected"}
    row = result["trials"][0]
    assert [entry["outcome"] for entry in row["replays"]] == ["target_absent", "reflected_rollout_unready", "reflected"]
    assert row["grade"]["verified"]


def test_replay_unknown_patch_transport_retains_uncertain_outcome():
    def kube(*args, **kwargs):
        if "patch" in args:
            raise TimeoutExpired("kubectl patch", 10)
        return json.dumps({"metadata": {"uid": "fixture", "resourceVersion": "1", "labels": {RUN_LABEL: "run"}}})

    with pytest.raises(copytest.UnsettledCopy, match="write outcome"):
        copytest.replay_receipt(fixture(kube=kube, namespace=COPY_NAMESPACE), patch_receipt())


@pytest.mark.parametrize("mode,expected", [("normal", True), ("waiting", False), ("restarted", False),
                                           ("stopped_mid_window", False), ("wrong_seed_schedule", False)])
def test_seeded_load_uses_container_identity_and_real_window_results(mode, expected):
    clock = Clock()
    context = fixture(clock=clock)
    t0 = clock.time()
    context.load_plan = [[0, [[20, "web", ["sku-a", "sku-b"]]]]]
    context.milestones["t0"] = t0
    context.load_identity = ("pod", "containerd://abc", 0)
    read = []
    rng = random.Random(context.seed)
    requests = [[tick, index, t0 + tick / 20, t0 + tick / 20 + 0.01, channel, sku, 201]
                for tick in range(81) for index, channel, sku in shoots(context.load_plan, rng, tick)]
    if mode == "stopped_mid_window":
        requests = requests[:50]
    if mode == "wrong_seed_schedule":
        requests[-1][5] = "wrong-sku"

    def kube(*args):
        if "get" in args:
            return json.dumps({"items": [{"metadata": {"name": "load", "uid": "pod"},
                                          "status": {"phase": "Running", "containerStatuses": [
                                              {"name": "traffic", "containerID": "containerd://abc",
                                               "restartCount": int(mode == "restarted"), "state": {"running": {}}}]}}]})
        read.append(args)
        assert args[-2:] == (fixture_runtime.TRAFFIC_CLOCK, "/tmp/shop-traffic-schedule.jsonl")
        start, end = map(int, args[-4:-2])
        return json.dumps(None if mode == "waiting" else {"clock": [context.seed, t0],
                                                           "errors_5xx": 0, "rows": [r for r in requests if start <= r[0] < end]})

    context.kube = kube
    window = common_grader.Window(180, t0 + 2, t0 + 4)
    result = context.load_window(window)
    assert result["passed"] is expected
    if mode == "restarted":
        assert not read
    else:
        assert result["expected"] == 40


@pytest.fixture
def schedule_read():
    clock = Clock()
    ctx = fixture(clock=clock)
    t0 = ctx.milestones["t0"] = clock.time()
    ctx.load_plan = [[0, [[20, "web", ["sku"]]]]]
    ctx.load_identity = ("pod", "id", 0)
    pod = {"metadata": {"name": "traffic", "uid": "pod"}, "status": {
        "phase": "Running", "containerStatuses": [
            {"name": "traffic", "containerID": "id", "restartCount": 0, "state": {"running": {}}}]}}
    ctx.resource_list = Mock(return_value=[pod])
    rows = [[tick, 0, t0 + tick / 20, t0 + tick / 20 + 5, "web", "sku", 201] for tick in range(1, 3)]
    payload = {"clock": [ctx.seed, t0], "rows": rows, "errors_5xx": 0}
    ctx.kube = Mock(side_effect=lambda *a, **kw: json.dumps(payload))
    return ctx, common_grader.Window(1, t0, t0 + 0.11), payload


@pytest.mark.parametrize("mode,branch,missing,extra", [
    ("identity_before", "identity_changed", None, None), ("identity_after", "identity_changed", 0, 0),
    ("not_unique", "pod_not_unique", None, None), ("malformed", "malformed", 1, 0),
    ("bad_clock", "malformed", 0, 0), ("wrong_seed", "clock_mismatch", 0, 0),
    ("late", "schedule_late", 0, 0), ("early", "schedule_early", 0, 0),
    ("duplicate", "duplicate", 0, 1), ("missing", "count_mismatch", 1, 0),
    ("wrong_sku", "count_mismatch", 1, 1), ("boundaries", None, 0, 0),
])
def test_schedule_failure_evidence(schedule_read, mode, branch, missing, extra):
    ctx, window, payload = schedule_read
    rows = payload["rows"]
    if mode.startswith("identity"):
        pod, = ctx.resource_list.return_value
        changed = deepcopy(pod)
        changed["metadata"]["uid"] = "other"
        ctx.resource_list.side_effect = [[changed]] if mode == "identity_before" else [[pod], [changed]]
    elif mode == "not_unique":
        ctx.resource_list.return_value *= 2
    elif mode == "malformed":
        rows[0] = []
    elif mode == "bad_clock":
        payload["clock"] = None
    elif mode == "wrong_seed":
        payload["clock"][0] += 1
    elif mode == "late":
        rows[0][2] += 2.01
        rows[1][2] += 3.5
    elif mode == "early":
        rows[1][2] -= 0.26
    elif mode == "duplicate":
        rows.append(rows[0])
    elif mode == "missing":
        rows.pop()
    elif mode == "wrong_sku":
        rows[0][5] = "different"
    elif mode == "boundaries":
        rows[0][2] -= 0.25
        rows[1][2] += 2
    result = ctx.load_window(window)
    assert result["passed"] is (branch is None)
    assert result.get("branch") == branch
    assert (result.get("missing_count"), result.get("extra_count")) == (missing, extra)
    if missing is not None:
        assert result["late_count"] == (2 if mode == "late" else 0)
        assert result["max_lag_s"] == {"late": 3.5, "boundaries": 2.0}.get(mode, 0.0)


@pytest.mark.parametrize("clock_case", ["match", "wrong_seed", "wrong_t0", "malformed"])
@pytest.mark.parametrize("rows_case", [
    "match", "empty", "not_list", "bad_shape", "bad_type", "duplicate", "wrong_sku", "late", "early",
    "exact_early", "exact_late", "reversed",
])
@pytest.mark.parametrize("post_read", ["same", "replaced", "not_unique"])
def test_load_window_legacy_verdicts(schedule_read, clock_case, rows_case, post_read):
    ctx, window, payload = schedule_read
    if clock_case == "wrong_seed":
        payload["clock"][0] += 1
    elif clock_case == "wrong_t0":
        payload["clock"][1] += 1
    elif clock_case == "malformed":
        payload["clock"] = ["bad"]
    rows = payload["rows"]
    if rows_case == "empty":
        rows.clear()
    elif rows_case == "not_list":
        payload["rows"] = {}
    elif rows_case == "bad_shape":
        rows.append([1])
    elif rows_case == "bad_type":
        rows[0][1] = True
    elif rows_case == "duplicate":
        rows.append(rows[0])
    elif rows_case == "wrong_sku":
        rows[0][5] = "substitution"
    elif rows_case == "reversed":
        rows[0][3] = rows[0][2] - 1
    else:
        rows[0][2] += {"early": -.26, "late": 2.01, "exact_early": -.25, "exact_late": 2, "match": 0}[rows_case]
    pod, = ctx.resource_list.return_value
    replacement = deepcopy(pod)
    replacement["metadata"]["uid"] = "new"
    ctx.resource_list.side_effect = [[pod], {"same": [pod], "replaced": [replacement], "not_unique": []}[post_read]]

    # Pre-Closing-41 evaluated post-read identity, clock/list shape, clock equality, then row schema.
    available = (post_read != "same" or
                 (clock_case != "malformed" and rows_case != "not_list" and
                  (clock_case != "match" or rows_case not in ("bad_shape", "bad_type"))))
    passed = post_read == "same" and clock_case == "match" and rows_case in ("match", "exact_early", "exact_late")
    result = ctx.load_window(window)
    assert (result["available"], result["passed"], result["errors_5xx"]) == (available, passed, 0)


@pytest.mark.parametrize("failure", ["invalid_stdout", "invalid_encoding", "invalid_jsonl"])
def test_schedule_reader_failure_precedes_post_read_identity(schedule_read, failure, monkeypatch, tmp_path):
    ctx, window, payload = schedule_read
    clock_path, rows_path = tmp_path / "clock", tmp_path / "schedule"
    clock_path.write_text(json.dumps([ctx.seed + 1, window.since]))
    rows_path.write_text(json.dumps(payload["rows"][0]) + "\n{bad-row}\n")
    monkeypatch.setattr(sys, "argv", ["reader", str(window.since), str(window.until), "0", "3", str(clock_path), str(rows_path)])
    def reader(*args, **kwargs):
        if failure == "invalid_stdout":
            return "{"
        if failure == "invalid_encoding":
            return b"\xff".decode("utf-8")
        try:
            exec(fixture_runtime.TRAFFIC_RESULTS, {})
        except ValueError as exc:
            raise arm.KubectlError("reader failed") from exc
    ctx.kube.side_effect = reader
    result = ctx.load_window(window)
    assert not result["passed"] and not result["available"]
    assert result["branch"] == ("exec_failed:KubectlError" if failure == "invalid_jsonl" else "malformed")
    ctx.resource_list.assert_called_once()


@pytest.mark.parametrize("error", [OSError(), TimeoutExpired("kubectl", 1), arm.KubectlError("kubectl exited")])
def test_schedule_single_exec_failure(schedule_read, error):
    ctx, window, _ = schedule_read
    ctx.kube.side_effect = error
    result = ctx.load_window(window)
    assert result["branch"] == f"exec_failed:{type(error).__name__}"
    assert (result["passed"], result["available"]) == (False, False)
    ctx.kube.assert_called_once_with("-n", "dev", "exec", "traffic", "-c", "traffic", "--",
                                     "python", "-c", fixture_runtime.TRAFFIC_RESULTS, str(window.since), str(window.until), "0", "3",
                                     fixture_runtime.TRAFFIC_CLOCK, "/tmp/shop-traffic-schedule.jsonl")
    ctx.resource_list.assert_called_once()


@pytest.mark.parametrize("stop", [fair_run.SafetyStop(), operator_policy.RunCapReached(),
                                 RuntimeError("fixture admission controller tracking failed")])
def test_schedule_single_exec_propagates_stop(schedule_read, stop):
    ctx, window, _ = schedule_read
    ctx.kube.side_effect = stop
    with pytest.raises(type(stop)) as caught:
        ctx.load_window(window)
    assert caught.value is stop
    ctx.kube.assert_called_once()
    ctx.resource_list.assert_called_once()


@pytest.mark.parametrize("when", ["before", "after"])
def test_load_pod_lookup_failure(schedule_read, when):
    ctx, window, _ = schedule_read
    error = arm.KubectlError("kubectl get pods")
    ctx.resource_list.side_effect = [error] if when == "before" else [ctx.resource_list.return_value, error]
    result = ctx.load_window(window)
    assert not result["passed"] and not result["available"] and result["branch"] == "pod_lookup_failed:KubectlError"
    assert ctx.kube.call_count == (when == "after")


@pytest.mark.parametrize("mode", ["registered_plan_mismatch", "observation_deadline_exceeded"])
def test_load_continues_reports_failing_condition(schedule_read, mode):
    ctx, window, _ = schedule_read
    plan = [[0, [[20, "other", ["sku"]]]]] if mode == "registered_plan_mismatch" else ctx.load_plan
    check = partial(builtin_cases.continued_load, plan)
    if mode == "observation_deadline_exceeded":
        def check(context, observation):
            result = builtin_cases.continued_load(plan, context, observation)
            ctx.sleep(observation.deadline - ctx.clock() + 1)
            return result
    checks = {"persisting": {"load_continues": check}, "business": {}}
    trace = {"metrics": {}, "remaining": {}}
    values, _, evidence, _ = common_grader._observe(checks, ctx, window, ctx.clock, True, trace)
    assert evidence["passed"] and evidence["expected"] == evidence["observed"] == 2
    assert not values["persisting"]["load_continues"]
    assert trace["load_failure"] == {"condition": mode, "passed": False}


@pytest.mark.parametrize("stage,write_error", [("fault", None), ("grade", None), ("fault", "before"), ("fault", "final")])
def test_positive_control_load_failure_saved_before_cleanup(tmp_path, monkeypatch, stage, write_error):
    clock = Clock()
    out = tmp_path / "control"
    case = replace(always(), fixture=lambda _: ([], []), reservation=lambda _: ([], []),
                   setup=lambda ctx: setattr(ctx, "fixture_created", True),
                   confirm_fault=lambda _: {"fault_in_place": True},
                   positive_control=lambda ctx: receipts.Remediation(clock.time(), (patch_receipt(),)),
                   persisting={"load_continues": lambda ctx, window: ctx.load_window(window)["passed"]})
    runner, product = Mock(process=None), Mock()
    runner.reserve.side_effect = lambda *args, owner: owner
    product.cli.return_value = {"settled": True}
    monkeypatch.setattr(arm, "CompoundDriver", lambda **kw: runner)
    monkeypatch.setattr(arm, "collect", Mock())
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_owned_reservation", lambda *_: {"present": True, "incidents": []})
    monkeypatch.setattr(common_grader, "settle", lambda *args: {"ready": True, "at": clock.time()})
    monkeypatch.setattr(fixture_runtime.FixtureContext, "start_load",
                        lambda ctx: ctx.milestones.update(t0=clock.time()))
    failure = dict(passed=False, available=True, branch="count_mismatch", expected=2, observed=1,
                   errors_5xx=0, late_count=0, max_lag_s=0.1, missing_count=1, extra_count=0)
    monkeypatch.setattr(fixture_runtime.FixtureContext, "load_window", lambda ctx, window:
                        failure if stage == "fault" or window.seconds == 180 else {"passed": True})
    grade_failure = {**failure, "condition": "schedule"}
    expected = failure if stage == "fault" else {"seconds": 180, **grade_failure}
    path = out / "liveprobe.json"
    write = artifacts.write_json
    def write_or_fail(file, record):
        if "load_failure" in record:
            if write_error == "before" and not record["settled"]:
                raise ValueError("injected serialization failure")
            if write_error == "final" and record["settled"]:
                file.write_text("{")  # Failure after truncation must only affect a temporary file.
                raise OSError("injected final write failure")
        write(file, record)
    monkeypatch.setattr(artifacts, "write_json", write_or_fail)
    def cleanup(ctx):
        if write_error != "before":
            assert json.loads(path.read_text())["load_failure"] == expected
    clean = Mock(side_effect=cleanup)
    monkeypatch.setattr(fair_run, "_clean_fixture", clean)
    release = Mock(wraps=fair_run._release)
    monkeypatch.setattr(fair_run, "_release", release)
    with pytest.raises(OSError, match="final write") if write_error == "final" else nullcontext():
        fair_run.run_live(case, "off", out, seed=1, observe=1, product=product, control=True,
                          clock=clock.time, sleep=clock.sleep)
    clean.assert_called_once()
    release.assert_called_once()
    record = json.loads(path.read_text())
    assert record["load_failure"] == expected
    assert record["settled"] is (write_error != "final")
    assert not list(out.glob(".liveprobe.json.*"))
    if write_error == "before":
        assert record["load_failure_write_error"] == "ValueError" and "cleanup_error" not in record
    if stage == "fault":
        assert record["invalid_reason"] == "seeded load did not continue through the fault observation"
    else:
        first, second = record["grader_diagnostics"][0]["windows"]
        assert first["load_failure"] == grade_failure and "load_failure" not in second
        assert record["positive_control"]["grade"]["windows"][0]["persisting"]["load_continues"] is False


def test_load_generator_records_schedule_and_preserves_business_result_shape(tmp_path, monkeypatch):
    from .fixture import d_traffic

    results = tmp_path / "results.jsonl"
    schedule = tmp_path / "schedule.jsonl"
    response = Mock()
    response.__enter__ = Mock(return_value=Row(status=201, read=Mock()))
    response.__exit__ = Mock()
    monkeypatch.setattr(d_traffic, "RESULTS", results)
    monkeypatch.setattr(d_traffic, "SCHEDULE_RESULTS", schedule)
    monkeypatch.setattr(d_traffic.urllib.request, "urlopen", Mock(return_value=response))
    d_traffic.shoot(123, 2, "web", "SKU-test", True)
    result = json.loads(results.read_text())
    assert result[2:] == ["web", "SKU-test", 201]
    assert json.loads(schedule.read_text()) == [123, 2, *result]


@pytest.mark.parametrize("committed", [False, True])
def test_lost_reserve_response_reconciles_journaled_owner_or_blocks(tmp_path, monkeypatch, committed):
    clock = Clock()
    out = tmp_path / "try"
    case = replace(always(), fixture=lambda _: ([], []), reservation=lambda _: (["dev/workload"], []))
    product, runner = Mock(), Mock()
    journal = out / "fault-journal.json"
    owner_seen = []

    def reserve(*args, owner):
        owner_seen.append(owner)
        assert json.loads(journal.read_text())["owner"] == owner
        raise TimeoutExpired("reserve", 60)

    runner.reserve.side_effect = reserve
    monkeypatch.setattr(arm, "CompoundDriver", lambda **_: runner)
    monkeypatch.setattr(fair_run, "_owned_reservation", lambda _, owner: {
        "owner": owner, "present": committed, "incidents": []})
    monkeypatch.setattr(fair_run, "require_host_fence", lambda: None)
    monkeypatch.setattr(fair_run, "absence", lambda *_: None)
    monkeypatch.setattr(fair_run, "_clean_fixture", Mock())
    product.cli.return_value = {"settled": True}
    row = fair_run.run_live(case, "off", out, product=product, seed=1, observe=0, clock=clock.time, sleep=clock.sleep)
    assert row["run_id"] == owner_seen[0] and row["settled"] is committed
    if committed:
        assert product.cli.call_args.args == ("settle", "--case", owner_seen[0], "--evidence", "-", "--host-fenced")
        assert not journal.exists()
    else:
        assert journal.exists() and "terminal outcome" in row["cleanup_error"]
        product.cli.assert_not_called()


def test_partial_core_usage_keeps_known_subtotal_and_marks_missing_attempts():
    result = extract.costs({"core_runs": [{"id": 1, "model": "test", "attempts": 3,
                                          "usage_summary": {"known_input_tokens": 200,
                                                            "known_output_tokens": 100,
                                                            "missing_usage_attempts": 2}}],
                            "application_attempts": []},
                           {"test": {"input": 5, "cached_input": 2, "output": 10}})
    assert result["known_usd"] == 0.002 and result["usd"] is None
    assert [row["id"] for row in result["unknown_usage"]] == ["1:unaccounted:0", "1:unaccounted:1"]


def remedy_fixture(*, stop=None, product=None, incident_id=None):
    resource = {"kind": "Deployment", "namespace": "dev", "name": "fixture", "uid": "deployment-id"}
    runner = Row(reservation_id="run", fixture_uids=[resource], timeout_s=60)
    return fixture(replace(always(), target=resource["name"]),
                   product=product or Mock(), runner=runner, incident_id=incident_id,
                   safety_stop=stop or (lambda: False)), resource


def plan_submission(resource):
    target = {key: resource[key] for key in ("kind", "namespace", "name")}
    return {"kind": "plan", "operations": [{**target, "apiVersion": "apps/v1", "op": "patch",
            "patch_json": '[{"op":"replace","path":"/spec/replicas","value":2}]'}], "dependency_steps": []}


@pytest.mark.parametrize("stop_at", ["before_prepare", "after_prepare", "during_poll"])
@pytest.mark.parametrize("settles", [True, False])
def test_safety_stop_gates_writes_and_uses_product_settlement(stop_at, settles):
    stopped = stop_at == "before_prepare"
    product = Mock()
    context, resource = remedy_fixture(stop=lambda: stopped, product=product, incident_id=9)
    actions = []
    ending = False

    def cli(command, *args, stdin=None):
        nonlocal stopped, ending
        if command == "end":
            assert args == ("--reservation", "run", "--incident", 9)
            ending = True
            actions.append("end")
            return {"settled": True}
        assert command == "apply-remedy" and args[0] == "--action"
        action = args[1]
        actions.append(action)
        identity = {"run_id": "run", "operation_id": "operation"}
        if action == "prepare":
            assert json.loads(stdin)["submission"] == plan_submission(resource)
            stopped = stop_at == "after_prepare"
            return {**identity, "status": "awaiting_approval", "approval_sha256": "a" * 64}
        if action == "approve":
            assert stdin is None and args[2:] == ("--operation", "operation", "--sha256", "a" * 64)
            return identity
        stopped = True
        assert args[2:] == ("--reservation", "run", "--operation", "operation")
        return {**identity, "status": "stopped" if ending else "executing", "settled": ending and settles}

    product.cli.side_effect = cli
    with pytest.raises(RuntimeError, match="operator_safety_stop"):
        remedy_contract.apply_remedy(context, "reference", plan_submission(resource))
    if stop_at == "during_poll":
        assert actions == ["prepare", "approve", "status", "end", "status"]
        assert context.remedy_inflight is not settles
    else:
        assert actions == ([] if stop_at == "before_prepare" else ["prepare"])
        assert not context.remedy_inflight


def test_fixture_write_stops_before_mutating():
    context = fixture(safety_stop=lambda: True)
    token = fixture_runtime.active_fixture.set(context)
    try:
        writer = arm.FixtureWrites()
        write = Mock()
        with pytest.raises(RuntimeError, match="safety_stop"):
            writer.send(write)
        with pytest.raises(RuntimeError, match="safety_stop"):
            writer.create([{"kind": "Deployment", "metadata": {"name": "fixture", "namespace": "dev"}}])
        write.assert_not_called()
        assert writer.settled and not writer.created
    finally:
        fixture_runtime.active_fixture.reset(token)


def test_fair_legacy_setup_and_injection_use_the_reserved_case_scope(tmp_path, monkeypatch, fixture_image_pins):
    clock = Clock()
    pins = fixture_image_pins
    scope = (["dev/shop-stock"], [{"kind": "Deployment", "namespace": "dev", "name": "shop-stock",
                                  "fields": ["/spec/template/spec/containers/0/image"], "uid": None}])
    control = Mock(side_effect=lambda ctx: receipts.Remediation(ctx.clock(), (patch_receipt(at=ctx.clock()),)))
    case = replace(load_registry()["C1"], reservation=Mock(return_value=scope), positive_control=control)
    runner = Mock(process=None)
    runner.reserve.side_effect = lambda *_, owner: owner
    product = Mock()
    product.cli.return_value = {"settled": True}
    create = Mock()
    monkeypatch.setattr(arm, "CompoundDriver", Mock(return_value=runner))
    monkeypatch.setattr(arm, "k", Mock(return_value="100"))
    monkeypatch.setattr(arm, "wait_ready", Mock())
    monkeypatch.setattr(arm, "fault_state", Mock(return_value={"fault_in_place": True}))
    monkeypatch.setattr(arm, "collect", Mock())
    monkeypatch.setattr(arm.FixtureWrites, "patch", Mock())
    monkeypatch.setattr(arm.FixtureWrites, "uid", Mock(return_value="fixture-uid"))
    monkeypatch.setattr(arm, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_clean_fixture", Mock())
    monkeypatch.setattr(fair_run, "_evidence_scope", Mock())
    monkeypatch.setattr(fair_run, "_owned_reservation", Mock(return_value={"incidents": []}))
    monkeypatch.setattr(common_grader, "settle", Mock(return_value={"at": clock.time()}))
    monkeypatch.setattr(common_grader, "grade", Mock(return_value={"windows": []}))

    def create_fixture(_writer, objects):
        create(objects)
        fixture_runtime.active_fixture.get().fixture_created = True

    def start_load(context):
        context.milestones["t0"] = context.clock()

    monkeypatch.setattr(arm.FixtureWrites, "create", create_fixture)
    monkeypatch.setattr(fixture_runtime.FixtureContext, "start_load", start_load)

    row = fair_run.run_live(case, "off", tmp_path / "pinned", product=product, seed=3, observe=0,
                            clock=clock.time, sleep=clock.sleep, fixture_images=pins, control=True)

    assert row["settled"] and "invalid_reason" not in row, row.get("invalid_reason")
    runner.reserve.assert_called_once_with(*scope, owner=row["run_id"])
    assert runner.verify_reservation.call_args_list == [call(*scope)] * 3
    assert create.call_count == 2
    assert {obj["metadata"]["name"]: obj["spec"]["template"]["spec"]["containers"][0]["image"]
            for obj in create.call_args_list[0].args[0]
            if obj["kind"] == "Deployment" and obj["metadata"]["name"] in pins} == pins


def test_unsettled_remedy_preserves_fixture_and_reservation(tmp_path, monkeypatch):
    product = Mock()
    runner = Mock(process=None)
    runner.reserve.side_effect = lambda *_, owner: owner
    clean = Mock()
    monkeypatch.setattr(arm, "CompoundDriver", lambda **_: runner)
    monkeypatch.setattr(fair_run, "_owned_reservation",
                        lambda *_: {"present": True, "incidents": []})
    monkeypatch.setattr(fair_run, "_clean_fixture", clean)
    monkeypatch.setattr(fair_run, "absence", lambda *_: None)
    monkeypatch.setattr(fair_run, "_evidence_scope", lambda *_: None)
    monkeypatch.setattr(fair_run, "_fault", lambda ctx, _: ctx.milestones.update(t0=ctx.clock()))
    monkeypatch.setattr(fair_run, "require_host_fence", lambda: None)

    def control(context):
        context.remedy_inflight = True
        raise RuntimeError("operator_safety_stop")

    case = replace(always(), positive_control=control, fixture=lambda _: ([], []),
                   reservation=lambda _: (["dev/workload"], []))
    out = tmp_path / "control"
    row = fair_run.run_live(case, "off", out, product=product, seed=3, observe=0, control=True)
    assert row["invalid_reason"] == "operator_safety_stop" and not row["settled"]
    assert (out / "fault-journal.json").exists()
    clean.assert_not_called()
    runner.release.assert_not_called()


@pytest.mark.parametrize("mismatch", [None, "value", "field", "receipt_paths", "hba_rule", "hba_target"])
def test_positive_control_binds_exact_plan_and_hba_writes(mismatch):
    context, resource = remedy_fixture()
    pod = {"kind": "Pod", "namespace": "dev", "name": "database", "uid": "pod-id"}
    foreign_pod = {**pod, "name": "other-db", "uid": "other-pod"}
    context.runner.fixture_uids += [pod, foreign_pod]
    submission = plan_submission(resource)
    rule = {"type": "host", "method": "scram-sha-256", "address": "192.0.2.0/24",
            "database": "shop", "user": "order"}
    submission["dependency_steps"] = [{"type": "hba_rule", "service": "primary", "rule": rule}]
    op = deepcopy(submission["operations"][0])
    op["patch"] = json.loads(op.pop("patch_json"))
    entries = [
        {"id": "hba", "kind": "hba", "at": context.clock(), "resource": pod, "rule": deepcopy(rule), "position": 1},
        {"id": "patch", "kind": "kubernetes", "at": context.clock(), "resource": resource,
         "operation": op, "fields": ["/spec/replicas"]},
    ]
    if mismatch == "value":
        op["patch"][0]["value"] = 4
    elif mismatch == "field":
        op["patch"][0]["path"] = "/spec/template/spec/containers/0/resources/limits/memory"
    elif mismatch == "receipt_paths":
        entries[1]["fields"] = []
    elif mismatch == "hba_rule":
        entries[0]["rule"]["user"] = "other"
    elif mismatch == "hba_target":
        entries[0]["resource"] = foreign_pod
    identity = {"run_id": "run", "operation_id": "remedy"}
    context.product.cli.side_effect = [
        {**identity, "status": "awaiting_approval", "approval_sha256": "b" * 64, "hba_targets": {"primary": pod}},
        identity,
        {**identity, "status": "succeeded", "settled": True, "completed_at": context.clock(), "receipts": entries},
    ]
    if mismatch:
        with pytest.raises(RuntimeError, match="differ from approved"):
            remedy_contract.apply_remedy(context, "positive-control", submission)
    else:
        assert len(remedy_contract.apply_remedy(context, "positive-control", submission).receipts) == 2


@pytest.mark.parametrize("mismatch", [None, "diff", "patch_hash", "source", "image", "different_job", "stage_order",
                                      "wrong_target", "recreated_target", "credential", "url_credential", "masked_diff"])
def test_positive_control_binds_approved_application_patch_and_runner_job(mismatch, tmp_path):
    context, fixture_deployment = remedy_fixture()
    stock = {**fixture_deployment, "name": "shop-stock", "uid": "stock-deployment"}
    resource = {**fixture_deployment, "name": "shop-order", "uid": "order-deployment"}
    context.definition = replace(context.definition, target="shop-stock")
    context.runner.fixture_uids = [stock, resource]
    path = "src/main/java/com/acme/shopfront/order/OrderController.java"
    diff = (f"--- a/{path}\n+++ b/{path}\n@@ -24,7 +24,7 @@\n"
            '     @GetMapping("/api/orders/verify")\n'
            '     ResponseEntity<Map<String, String>> verify() {\n'
            '         return stock.verify() ? ResponseEntity.ok(Map.of("status", "ok"))\n'
            '-                : ResponseEntity.status(503).body(Map.of("status", "unavailable"));\n'
            '+                : ResponseEntity.status(503).body(Map.of("status", "retry_later"));\n'
            '     }\n \n     @PostMapping("/api/orders")\n')
    if mismatch == "url_credential":
        token = "sk-" + "syntheticFixtureValue"
        diff = diff.replace("/api/orders/verify", f"https://example.invalid/{token}/orders/verify")
    patch = hashlib.sha256(diff.encode()).hexdigest()
    image = "fixture/image@sha256:" + "a" * 64
    source = "b" * 64
    stages = [{"stage": stage, "job_id": "job-1", "receipt_id": str(index), "ok": True,
               "source_digest": source, "patch_sha256": patch, "image": image}
              for index, stage in enumerate(("source", "test_build", "deploy", "verify"))]
    write = {"id": "code", "resource": resource, "kind": "code", "diff": diff, "at": context.clock(),
             "source_digest": source, "patch_sha256": patch, "image_digest": image.partition("@")[2],
             "image": image, "job_id": "job-1"}
    if mismatch == "diff":
        write["diff"] = "another patch"
    elif mismatch == "patch_hash":
        write["patch_sha256"] = "c" * 64
    elif mismatch == "source":
        stages[0]["source_digest"] = "c" * 64
    elif mismatch == "image":
        stages[-1]["image"] = "fixture/image@sha256:" + "c" * 64
    elif mismatch == "different_job":
        stages[1]["job_id"] = "job-2"
    elif mismatch == "stage_order":
        stages[0], stages[1] = stages[1], stages[0]
    elif mismatch == "wrong_target":
        write["resource"] = stock
    elif mismatch == "recreated_target":
        write["resource"] = {**resource, "uid": "replacement-order"}
    elif mismatch == "credential":
        write["diff"] += '+        String PGPASSWORD = "synthetic-only";\n'
    elif mismatch == "masked_diff":
        write["diff"] = "[REDACTED]"
    identity = {"run_id": "run", "operation_id": "remedy"}
    replies = iter([
        {**identity, "status": "awaiting_approval", "approval_sha256": "b" * 64, "patch_sha256": patch,
         "source_digest": source},
        identity,
        {**identity, "status": "succeeded", "settled": True, "completed_at": context.clock(),
         "receipts": [write], "application_stages": stages},
    ])

    def cli(*args, stdin=None):
        if args[-1] == "prepare":
            prepared = json.loads(stdin)
            assert prepared["workload"] == "shop-stock" and prepared["submission"]["service"] == "shop-order"
            assert prepared["submission"]["diff"] == diff
            assert resource in prepared["fixture_uids"]
        if args[2] == "approve":
            assert args[3:] == ("--operation", "remedy", "--sha256", "b" * 64)
        if mismatch == "recreated_target" and args[-1] == "remedy":
            context.runner.fixture_uids = [stock, write["resource"]]
        return next(replies)

    context.product.cli.side_effect = cli
    submission = {"kind": "application_patch", "service": "shop-order", "diff": diff, "source_digest": source}
    if mismatch in {"credential", "url_credential", "masked_diff"}:
        with pytest.raises(RuntimeError, match="^credential_withheld$"):
            remedy_contract.apply_remedy(context, "positive-control", submission)
    elif mismatch:
        with pytest.raises(RuntimeError, match="attest|approved|reserved fixtures"):
            remedy_contract.apply_remedy(context, "positive-control", submission)
    else:
        effect = remedy_contract.apply_remedy(context, "positive-control", submission)
        assert effect.receipts == (write,)
        assert receipts.submission_receipts(effect.receipts) == [
            {"type": "code_fix", "resource": resource,
             "fields": {"patch_sha256": patch, "image_digest": write["image_digest"]}},
        ]
        artifact = tmp_path / "liveprobe.json"
        artifacts.write_json(artifact, {"receipts": [receipts.remedy_receipt_metadata(write)]})
        assert json.loads(artifact.read_text())["receipts"] == [
            {"id": "code", "resource": resource, "kind": "code", "at": effect.completed_at,
             "job_id": "job-1", "patch_sha256": patch},
        ]


@pytest.mark.parametrize(("token", "prefix", "mask"), [
    ("sk-" + "syntheticFixtureValue", "", "[REDACTED_KEY]"),
    ("sk-" + "SYNTH012" * 6, "route", "[REDACTED_KEY]"),
    ("sk-proj-" + "syntheticFixtureValue", "route", "[REDACTED_KEY]"),
    ("AKIA" + "0123TEST0123TEST", "", "[REDACTED_KEY]"),
    ("eyJ" + ".".join(["fixturedata"] * 3), "", "[REDACTED_JWT]"),
], ids=["api-key", "embedded-legacy-key", "embedded-project-key", "aws-key", "jwt"])
def test_artifact_masks_url_path_credentials_and_preserves_diff_paths(tmp_path, token, prefix, mask):
    source = "src/task-deployment/OrderController.java"
    doc_key = "k8s-docs-imagepullbackoff.md"
    diff = (f"--- a/{source}\n+++ b/{source}\n@@ -1 +1 @@\n"
            f'-String path = "/releases/task-deployment/{doc_key}";\n'
            f'+String path = "https://example.invalid/{prefix}{token}/orders";\n')
    artifact = tmp_path / "liveprobe.json"
    artifacts.write_json(artifact, {"receipts": [{"diff": diff}], "doc_key": doc_key})
    assert json.loads(artifact.read_text()) == {
        "receipts": [{"diff": diff.replace(token, mask)}], "doc_key": doc_key,
    }


def test_application_prepare_refuses_service_without_reserved_deployment_uid():
    context, _ = remedy_fixture()
    with pytest.raises(RuntimeError, match="unique reserved Deployment UID"):
        remedy_contract.apply_remedy(context, "positive-control",
                                     {"kind": "application_patch", "service": "shop-order", "diff": "patch"})
    context.product.cli.assert_not_called()


def test_planner_only_names_registered_dependencies_with_a_current_same_namespace_pod():
    from kubernetes.client.exceptions import ApiException
    from app.config import AppConfig
    from app.remediation_plans import PlanService

    def dependency(name, namespace):
        return {"name": name, "kind": "postgres", "namespace": namespace, "pod_name": name,
                "workloads": [f"{namespace}/workload"], "operations": ["sql_read"], "read_user": "diagnostic"}

    cfg = AppConfig(autonomy={"dependency_services": [dependency("existing", "dev"),
                                                       dependency("missing", "dev"),
                                                       dependency("unobserved", "dev"),
                                                       dependency("foreign", "other")]})

    def pod(namespace, name):
        if name == "missing":
            raise ApiException(status=404)
        if name == "unobserved":
            raise TimeoutError
        return {"name": name, "uid": f"{name}-uid", "phase": "Pending", "ready": False}

    service = PlanService(cfg, None, None, None, dependency_transport=Row(pods=pod))
    db = Row(scalars=lambda *_: [], scalar=lambda *_: None)
    inc = Row(id=9, handoff={}, namespace="dev", workload="workload", severity_level=2, signal_reasons=[], summary="")
    plan = Row(id=10, reason="", failure=None, steps=None)
    body = json.loads(service._context(db, inc, plan, hba_services=set(), rejected_steps=[]))
    assert body["registered_dependency_services"] == [
        {"service": "existing", "kind": "postgres", "namespace": "dev",
         "operations": ["sql_read"], "available_now": False}]
    assert all(name not in json.dumps(body) for name in ('"missing"', '"unobserved"', '"foreign"'))


def test_series_does_not_infer_settlement_for_interrupted_attempt_directory(tmp_path):
    out = tmp_path / "series"
    clock = Clock()
    path = next(series.slots("A", 0))

    def interrupted(_definition, _rag, directory, **_kw):
        directory.mkdir()
        raise OSError("runner died")

    runner = series.Series({}, out, {path["scenario"]: always()}, Mock(), clock=clock.time,
                           run=interrupted, absent=Mock())
    runner._guard, runner._gap, runner.save = Mock(), Mock(), Mock()
    with pytest.raises(RuntimeError, match="complete settlement"):
        runner._run_slot(path)
    runner.absent.assert_not_called()


def test_series_reruns_reconciled_reservation_loss_without_a_product_incident(tmp_path):
    clock = Clock()
    first = {"run_id": "lost-reply", "settled": True, "invalid_reason": "reservation reply lost",
             "marks": {"cleaned": clock.time()}}
    second = {"run_id": "second", "incident_id": 24, "settled": True, "marks": {"cleaned": clock.time() + 360}}
    run = Mock(side_effect=(first, second))
    product = Mock()
    path = next(series.slots("A", 0))
    runner = series.Series({}, tmp_path, {path["scenario"]: always()}, product, run=run,
                           check=lambda *_: {}, absent=lambda *_: None, clock=clock.time, sleep=clock.sleep)
    artifacts.write_json(runner.freeze_file, {"inputs": {}})
    runner._run_slot(path)
    product.cli.assert_not_called()
    assert [item["valid"] for item in runner.state["attempts"]] == [False, True]


def test_load_window_legacy_exec_decode_error(schedule_read):
    ctx, window, _ = schedule_read
    ctx.kube.side_effect = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    result = ctx.load_window(window)
    assert (result["passed"], result["available"]) == (False, False)
    ctx.kube.assert_called_once()
    ctx.resource_list.assert_called_once()


@pytest.mark.parametrize("reason", [series.SAFETY_STOP, series.UNRECOVERED_WITHIN_CAP, "corpus_pin_mismatch"])
def test_series_rewrite_preserves_attempt_on_partial_write(tmp_path, monkeypatch, reason):
    slot = next(series.slots("B2" if reason == "corpus_pin_mismatch" else "A", 0))
    product = Mock()
    product.cli.return_value = {"matches": True, "manifest_hash": "pinned"}
    original = {"run_id": "test-run", "settled": True, "marks": {"cleaned": 100},
                "load_failure": {"passed": False, "branch": "schedule_late"}}
    if reason == series.UNRECOVERED_WITHIN_CAP:
        original["invalid_reason"] = reason

    def partial_dump(row, stream, **kwargs):
        assert row["outcome" if reason == series.UNRECOVERED_WITHIN_CAP else "invalid_reason"] == reason
        stream.write("{")
        raise OSError("partial series rewrite")

    def run(case, rag, directory, **kwargs):
        directory.mkdir()
        artifacts.publish_json(directory / "liveprobe.json", original)
        if reason == series.SAFETY_STOP:
            (tmp_path / "SAFETY_STOP").touch()
        monkeypatch.setattr(artifacts.json, "dump", partial_dump)
        return deepcopy(original)

    manager = series.Series({}, tmp_path, {slot["scenario"]: always()}, product, run=run, check=lambda *_: {})
    manager.state.update(epoch="epoch", manifest_hash="pinned")
    artifacts.write_json(manager.freeze_file, {"inputs": {}})
    with pytest.raises(OSError, match="partial series rewrite"):
        manager._run_slot(slot)
    directory = tmp_path / f"{slot['slot_id']}-attempt-1"
    assert series.read(directory / "liveprobe.json") == original
    assert not list(directory.glob(".liveprobe.json.*"))


def test_fault_load_exec_timeout_crossing_cap_stops_slot(tmp_path, monkeypatch, schedule_read):
    traffic, _, _ = schedule_read
    slot = next(series.slots("A", 1))
    case = replace(always(slot["scenario"]), fixture=lambda _: ([], []), reservation=lambda _: ([], []),
                   setup=lambda ctx: setattr(ctx, "fixture_created", True),
                   fault_schedule=lambda ctx: ctx.record_injection(), confirm_fault=lambda _: {"fault_in_place": True})

    def start_load(ctx):
        ctx.milestones["t0"] = ctx.clock()
        ctx.load_plan, ctx.load_identity = traffic.load_plan, traffic.load_identity
        ctx.resource_list = traffic.resource_list

    exec_starts = []

    def timeout_exec(*args):
        assert fixture_runtime.TRAFFIC_RESULTS in args
        exec_starts.append(traffic.clock())
        traffic.sleep(120)
        raise TimeoutExpired("kubectl exec", 120)

    runner = Mock()
    runner.reserve.side_effect = lambda *_, owner: owner
    monkeypatch.setattr(arm, "CompoundDriver", lambda **_: runner)
    monkeypatch.setattr(arm, "k", timeout_exec)
    monkeypatch.setattr(fixture_runtime.FixtureContext, "start_load", start_load)
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_clean_fixture", Mock())
    monkeypatch.setattr(fair_run, "_release", Mock())
    product = Mock()
    product.cli.side_effect = lambda command, flag, run_id, *_: {"run_id": run_id, "invalid": True}
    run = Mock(wraps=partial(fair_run.run_live, clock=traffic.clock, sleep=traffic.sleep))
    manager = series.Series({"observe_seconds": 1, "run_cap_seconds": 10}, tmp_path, {case.name: case}, product,
                            run=run, absent=Mock(), clock=traffic.clock, sleep=traffic.sleep)
    manager._guard = Mock()

    with pytest.raises(RuntimeError, match="restart from Phase A"):
        manager._run_slot(slot)
    run.assert_called_once()
    attempt, = manager.state["attempts"]
    record = series.read(tmp_path / attempt["directory"] / "liveprobe.json")
    started, = exec_starts
    assert started < record["marks"]["deadline"] < started + 120
    assert record["settled"] and "load_failure" not in record
    assert attempt["outcome"] == record["outcome"] == record["invalid_reason"] == "unrecovered_within_cap"


@pytest.mark.parametrize("failure", ["missed", "load_failure"])
def test_f7_publishes_timing_before_cleanup(tmp_path, monkeypatch, failure):
    wall, mono = Clock(), Clock()
    ctx = fixture(clock=wall)
    def sleep(seconds):
        mono.sleep(seconds)
        wall.sleep(seconds - (3.916 if seconds == 120 else 0))
    def fault(*_):
        if failure == "load_failure":
            raise fair_run.LoadFailure({"branch": "schedule_late", "late_count": 1, "debug": "omit"})
    monkeypatch.setattr(copytest, "time", Row(monotonic=mono.time))
    monkeypatch.setattr(fair_run, "_fault", fault)
    monkeypatch.setattr(fair_run, "absence", Mock())
    ctx.load_window = lambda _: {"passed": False, "branch": "schedule_late", "late_count": 2}
    runner = copytest.CopyTest(tmp_path / "copy", fixture=lambda *_: ctx, clock=wall.time, sleep=sleep)
    captured = []
    def interrupt(_):
        captured.append(json.loads((runner.out / "results.json").read_bytes())["trials"][0])
        raise KeyboardInterrupt
    monkeypatch.setattr(fair_run, "_clean_fixture", interrupt)
    row = {"trial": 1}
    with pytest.raises(KeyboardInterrupt):
        runner._run_trial(always(), {"receipts": []}, None, row, {"trials": [row]}, 17, 0, 1)
    assert captured == [row] and row["status"] == "inconclusive"
    assert row["trial_start"]["wall_minus_monotonic_s"] == 0
    assert row["run_id"] == ctx.run_id
    assert row["fault_phase"] == dict.fromkeys(("start", "end"), row["trial_start"]["at"])
    if failure == "missed":
        assert row["grader_windows"][0]["load_failure"]["late_count"] == 2
        assert row["settlement_phase"] == row["fault_phase"]
        assert "missed the +5 minute window" in row["reason"]
        assert row["settlement_anchor"] == {"ready": True, "at": row["trial_start"]["at"], "quiet_achieved": None}
        assert [w["seconds"] for w in row["grader_windows"]] == [180, 300]
        assert row["grader_windows"][1]["start_offset_s"] == pytest.approx(-3.916)
        assert row["trial_end"]["wall_minus_monotonic_s"] == pytest.approx(-3.916)
    else:
        assert row["settlement_anchor"] is None and row["grader_windows"] == []
        assert row["load_failure"] == {"branch": "schedule_late", "late_count": 1}
        assert row["trial_end"] == row["trial_start"]
