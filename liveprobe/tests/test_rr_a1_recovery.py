from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from kubernetes.client import ApiException
from urllib3.exceptions import ProtocolError

from app import db, engine as engine_app, observed_recovery, remediation_plans as rp, runlog
from app.config import AppConfig, Settings
from app.engine import Engine
from app.models import Action, Incident, OperatorCommand, RemediationPlan, WorkflowRun
from conftest import FakeKube, mk_dep, mk_pod, mk_rs
from test_premature_handoff import healthy, pair, pool_pair
from test_rr_a1_execution import offline_store

pytestmark = pytest.mark.autonomy


@pytest.fixture
def plan_clock(monkeypatch):
    start = datetime.now(timezone.utc)
    clock = SimpleNamespace(start=start, elapsed=0)

    class ClockDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return (start + timedelta(seconds=clock.elapsed)).astimezone(tz)

    def sleep(seconds):
        clock.elapsed += seconds

    monkeypatch.setattr(engine_app, "datetime", ClockDateTime)
    monkeypatch.setattr(observed_recovery, "datetime", ClockDateTime)
    monkeypatch.setattr(engine_app.time, "monotonic", lambda: clock.elapsed)
    clock.now = lambda: ClockDateTime.now(timezone.utc)
    clock.sleep = sleep
    return clock


@pytest.fixture
def plan_verifier(offline_store, plan_clock, monkeypatch):
    def prepare(kube, operations, *, timeout=30, receipt_indexes=None, errors=(), stale_first=False, baseline=None):
        clock = plan_clock
        completed = clock.start - timedelta(seconds=7)
        with db.session() as s:
            s.add(Incident(id=1, fingerprint="dev/delivery", namespace="dev", workload="delivery",
                           status="analyzing", signal_reasons=["CrashLoopBackOff"]))
            indexes = receipt_indexes if receipt_indexes is not None else range(len(operations))
            command = OperatorCommand(id=1, incident_id=1, actor="test", instruction="test",
                                      status="succeeded", plan={"operations": operations}, updated_at=completed,
                                      result={"operations": [{"op_index": index, "verified": True} for index in indexes]},
                                      rollback={"operations": [{"op_index": index, "changes": [{"path": "/spec"}]}
                                                               for index in range(len(operations))]})
            s.add(command)
            s.add(RemediationPlan(id=1, incident_id=1, command_id=1, origin="engine", status="verifying",
                                  claimed_by="test", claimed_until=clock.start + timedelta(minutes=10)))
        cfg = AppConfig(rollout_verify_timeout_seconds=timeout)
        engine = Engine(cfg, Settings(), kube, None, None)
        monkeypatch.setattr(engine, "_sleep", clock.sleep)
        observations = []
        if baseline is None:
            baseline = healthy()

        def collect(_kube, _cfg, _settings, ns, name, *, since, strict_log_window):
            assert strict_log_window
            assert (ns, name) == ("dev", "delivery")
            observed = clock.now()
            bundle = deepcopy(baseline)
            stamp = observed - timedelta(seconds=100) if stale_first and not observations else observed
            for item in bundle.items:
                item.collected_at = stamp
            bundle.logs = [f"[delivery] ERROR request failed at {when.isoformat()}"
                           for when in errors if since <= when <= observed]
            observations.append((since, observed))
            return bundle

        monkeypatch.setattr(engine_app, "collect", collect)
        return engine, completed, observations

    return prepare


@pytest.mark.parametrize(("last", "stateful_field"), [
    ("worker", "currentReplicas"), ("incident", "currentReplicas"),
    ("statefulset", "currentReplicas"), ("statefulset", "currentRevision"),
])
def test_verify_after_plan_waits_for_all_executed_rollouts(plan_verifier, plan_clock, last, stateful_field):
    clock = plan_clock
    finishes = {"worker": 18, "incident": 21, "statefulset": 24, last: 27}

    class RollingKube(FakeKube):
        def get_deployment(self, ns, name):
            assert (ns, name) in {("dev", "worker"), ("dev", "delivery")}
            deployment = mk_dep(name, 2, "new", replicas=2)
            if name == "delivery" and clock.elapsed < finishes["incident"]:
                deployment["status"]["observedGeneration"] -= 1
            if name == "worker" and clock.elapsed < 6:
                deployment["status"]["replicas"] = 3
            return deployment

        def get_statefulset(self, ns, name):
            assert (ns, name) == ("dev", "delivery")
            statefulset = mk_dep(name, 2, "new", replicas=2)
            status = statefulset["status"]
            status.update(currentRevision="new", updateRevision="new", currentReplicas=2)
            if clock.elapsed < finishes["statefulset"]:
                status[stateful_field] = 1 if stateful_field == "currentReplicas" else "old"
            if clock.elapsed < 12:
                status["updatedReplicas"] = 0
            if clock.elapsed < 15:
                status["availableReplicas"] = 0
            return statefulset

        def list_pods(self, ns, selector=None):
            if clock.elapsed < finishes["worker"]:
                # A terminating Pod can remain active after it stops being Ready.
                pod = mk_pod("old-pod", "worker", "worker-old", ready=False)
                pod["metadata"]["deletionTimestamp"] = clock.start.isoformat()
                pod["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
                return [pod]
            return []

    kube = RollingKube()
    kube.replicasets = [mk_rs("worker-old", "worker", 1, "new"), mk_rs("worker-new", "worker", 2, "new")]
    operations = [{"namespace": "dev", "kind": kind, "op": op, "name": name} for kind, op, name in (
        ("Deployment", "restart", "worker"), ("StatefulSet", "patch", "delivery"),
        ("Deployment", "scale", "not-executed"))]
    rolled_out = clock.start + timedelta(seconds=27)
    engine, _, observations = plan_verifier(kube, operations, timeout=28, receipt_indexes=[0, 1],
                                             errors=[rolled_out - timedelta(microseconds=1)])

    assert engine.verify_after_plan(1, plan_id=1, owner="test")
    first_at = rolled_out + timedelta(seconds=engine.cfg.change_observation_seconds)
    interval = engine.cfg.recovery.observation_interval_s
    assert observations == [(rolled_out, first_at), (first_at, first_at + timedelta(seconds=interval))]
    assert clock.elapsed <= 28 + engine.cfg.change_observation_seconds + interval
    with db.session() as s:
        saved = s.query(WorkflowRun).one().snapshot["observations"]
        assert saved[0]["changed_at"] == rolled_out.isoformat()


def test_verify_after_plan_requires_deployment_total_replica_count(plan_verifier, plan_clock):
    class SurgingKube(FakeKube):
        def get_deployment(self, ns, name):
            deployment = mk_dep(name, 2, "new", replicas=2)
            deployment["status"]["replicas"] = 3 if plan_clock.elapsed < 6 else 2
            return deployment

        def list_pods(self, ns, selector=None):
            pod = mk_pod("old-pod", "delivery", "delivery-old", ready=False)
            # A terminal old Pod is harmless, but the controller must also report the desired total.
            pod["status"].update(phase="Failed", conditions=[{"type": "Ready", "status": "False"}])
            return [pod]

    kube = SurgingKube()
    kube.replicasets = [mk_rs("delivery-old", "delivery", 1, "old")]
    engine, _, observations = plan_verifier(kube, [
        {"namespace": "dev", "kind": "Deployment", "op": "restart", "name": "delivery"},
    ])
    assert engine.verify_after_plan(1, plan_id=1, owner="test")
    assert observations[0][0] == plan_clock.start + timedelta(seconds=6)


@pytest.mark.parametrize("error", [ApiException(status=503), ProtocolError("connection reset")])
@pytest.mark.parametrize("recovers", [True, False])
def test_verify_after_plan_retries_rollout_reads(plan_verifier, plan_clock, error, recovers):
    attempts = []

    class UnreliableKube(FakeKube):
        def get_deployment(self, ns, name):
            attempts.append(plan_clock.elapsed)
            if len(attempts) == 1 or not recovers:
                raise error
            return mk_dep(name, 2, "new")

    engine, _, observations = plan_verifier(UnreliableKube(), [
        {"namespace": "dev", "kind": "Deployment", "op": "patch", "name": "delivery"},
    ], timeout=8)

    assert engine.verify_after_plan(1, plan_id=1, owner="test") is recovers
    if recovers:
        assert attempts == [0, 3]
        assert observations[0][0] == plan_clock.start + timedelta(seconds=3)
    else:
        assert attempts == [0, 3, 6]
        assert plan_clock.elapsed == 8
        assert observations == []


def test_verify_after_plan_times_out_with_one_shared_rollout_budget(plan_verifier, plan_clock):
    class UnfinishedKube(FakeKube):
        def get_deployment(self, ns, name):
            deployment = mk_dep(name, 2, "new")
            if name == "worker" or plan_clock.elapsed < 6:
                deployment["status"]["availableReplicas"] = 0
            return deployment

    engine, _, observations = plan_verifier(UnfinishedKube(), [
        {"namespace": "dev", "kind": "Deployment", "op": "scale", "name": "worker"},
    ], timeout=8)
    assert not engine.verify_after_plan(1, plan_id=1, owner="test")
    assert plan_clock.elapsed == 8
    assert observations == []


def test_plan_verification_refreshes_the_active_claim_before_waiting(plan_verifier, plan_clock, monkeypatch):
    class RollingKube(FakeKube):
        def get_deployment(self, ns, name):
            deployment = mk_dep(name, 2, "new")
            if plan_clock.elapsed < 6:
                deployment["status"]["availableReplicas"] = 0
            return deployment

    engine, _, observations = plan_verifier(RollingKube(), [
        {"namespace": "dev", "kind": "Deployment", "op": "restart", "name": "delivery"},
    ], timeout=8)
    engine.cfg.change_observation_seconds = 600
    service = rp.PlanService(engine.cfg, None, None, engine)
    old_expiry = plan_clock.start + timedelta(seconds=5)
    with db.session() as s:
        s.get(RemediationPlan, 1).claimed_until = old_expiry
    monkeypatch.setattr(rp, "datetime", engine_app.datetime)

    def sleep(seconds):
        with db.session() as s:
            plan = s.get(RemediationPlan, 1)
            expiry = plan.claimed_until.replace(tzinfo=timezone.utc)
            assert plan.claimed_by == "test"
            assert expiry > plan_clock.now() + timedelta(seconds=seconds)
        plan_clock.sleep(seconds)

    monkeypatch.setattr(engine, "_sleep", sleep)
    service.verify(1, owner="test")
    assert observations[0][1] > old_expiry
    assert plan_clock.elapsed <= 8 + 600 + engine.cfg.recovery.observation_interval_s
    with db.session() as s:
        plan = s.get(RemediationPlan, 1)
        assert plan.status == "succeeded"
        assert plan.claimed_by is None and plan.claimed_until is None


@pytest.mark.parametrize(("error_offset", "recovered"), [(-1, True), (1, True), (19.5, True), (20.5, False),
                                                        (60.5, False), (79.5, False), (80.5, False)])
def test_verify_after_plan_service_uses_command_completion(plan_verifier, plan_clock, error_offset, recovered):
    """Closing-64: errors in the settle period after a change without a rollout do not veto its recovery."""
    changed_at = plan_clock.start - timedelta(seconds=7)
    engine, completed, observations = plan_verifier(object(), [
        {"namespace": "dev", "kind": "Service", "op": "patch", "name": "delivery"},
    ], errors=[changed_at + timedelta(seconds=error_offset)])
    assert engine.verify_after_plan(1, plan_id=1, owner="test") is recovered
    settled = changed_at + timedelta(seconds=engine_app.PLAN_SETTLE_SECONDS)
    first_at = settled + timedelta(seconds=max(engine.cfg.change_observation_seconds,
                                               engine_app.RECOVERY_RATE_WINDOW_SECONDS))
    assert observations[0] == (settled, first_at)
    assert observations[1] == (first_at, first_at + timedelta(seconds=engine.cfg.recovery.observation_interval_s))


def test_verify_after_plan_service_settles_with_a_short_fresh_window(plan_verifier):
    """Closing-64: a short configured window still waits for a full metric rate window after the settle period."""
    engine, completed, observations = plan_verifier(object(), [
        {"namespace": "dev", "kind": "Service", "op": "patch", "name": "delivery"},
    ])
    engine.cfg.change_observation_seconds = 1
    assert engine.verify_after_plan(1, plan_id=1, owner="test")
    settled = completed + timedelta(seconds=engine_app.PLAN_SETTLE_SECONDS)
    assert observations[0] == (settled, settled + timedelta(seconds=engine_app.RECOVERY_RATE_WINDOW_SECONDS))


@pytest.mark.parametrize(("execution", "recovered"), [
    ("command_change", True), ("command_noop", False), ("command_no_receipts", False),
    ("dependency_change", True), ("dependency_read", False), ("dependency_unknown", False),
    ("no_change", False), ("reverify_change", True), ("reverify_no_change", False),
    ("reverify_other_incident", False),
])
def test_verify_after_plan_requires_an_applied_change_for_pool_recovery(plan_verifier, plan_clock, execution, recovered):
    engine, _, observations = plan_verifier(object(), [
        {"namespace": "dev", "kind": "Service", "op": "patch", "name": "delivery"},
    ], baseline=healthy_pool())
    pid = 1
    with db.session() as s:
        s.get(Incident, 1).signal_reasons = ["TargetConnectionPoolExhausted"]
        plan = s.get(RemediationPlan, 1)
        command = s.get(OperatorCommand, 1)
        plan.updated_at = plan_clock.start - timedelta(seconds=1)
        command.updated_at = plan_clock.start - timedelta(seconds=3)
        if execution == "command_noop":
            command.rollback = {"operations": [{"op_index": 0, "changes": []}]}
        elif execution == "command_no_receipts":
            command.result = {"operations": []}
        elif execution in {"no_change", "reverify_no_change"}:
            plan.command_id = None
            plan.steps = {"no_change": True}
        elif execution.startswith("dependency_"):
            plan.command_id = None
            step = "sql_read" if execution == "dependency_read" else "hba_rule"
            outcome = "unknown" if execution == "dependency_unknown" else "applied"
            plan.result = {"execution": {"dependency": [{"index": 0, "step": step, "outcome": outcome}]}}
        if execution.startswith("reverify_"):
            plan.status = "unrecovered"
            if execution == "reverify_other_incident":
                s.add(Incident(id=2, fingerprint="dev/other", namespace="dev", workload="other", status="analyzing"))
                plan.incident_id = command.incident_id = 2
            pid = 2
            s.add(RemediationPlan(id=pid, incident_id=1, origin="loop", status="verifying", steps={"reverify_of": 1},
                                  claimed_by="test", claimed_until=plan_clock.start + timedelta(minutes=10),
                                  updated_at=plan_clock.start))
    assert engine.verify_after_plan(1, plan_id=pid, owner="test") is recovered
    assert len(observations) == (0 if execution == "reverify_other_incident" else 2)
    if execution == "reverify_change":
        # Closing-64: the boundary of a change without a rollout is its completion plus the settle period.
        assert observations[0][0] == plan_clock.start - timedelta(seconds=3) + timedelta(
            seconds=engine_app.PLAN_SETTLE_SECONDS)
    with db.session() as s:
        incident = s.get(Incident, 1)
        proof = (incident.handoff or {}).get("observed_recovery")
        if recovered:
            assert proof["plan_id"] == pid and len(proof["observations"]) == 2
        else:
            assert proof is None and incident.status == "analyzing"


def healthy_pool():
    baseline, _ = pool_pair()
    baseline.metrics["db_pool_active"]["delivery"] = 1
    baseline.metrics["db_pool_acquire_timeouts_5m"]["delivery"] = 0
    baseline.metrics["http_rate_per_s"] = {"delivery": 2.5}
    next(item for item in baseline.items if item.source == "prometheus").payload = deepcopy(baseline.metrics)
    return baseline


def test_reverify_after_plan_requires_the_original_rollout_for_pool_recovery(plan_verifier, plan_clock):
    kube = FakeKube()
    deployment = kube.deployments["delivery"] = mk_dep("delivery", 2, "new")
    deployment["status"]["updatedReplicas"] = 0
    kube.replicasets = [mk_rs("delivery-old", "delivery", 1, "old")]
    kube.pods = [mk_pod("delivery-pod", "delivery", "delivery-old", ready=True, image="old")]
    timeout = 8
    engine, _, observations = plan_verifier(kube, [
        {"namespace": "dev", "kind": "Deployment", "op": "restart", "name": "delivery"},
    ], timeout=timeout, baseline=healthy_pool())
    with db.session() as s:
        s.get(Incident, 1).signal_reasons = ["TargetConnectionPoolExhausted"]

    assert not engine.verify_after_plan(1, plan_id=1, owner="test")
    assert plan_clock.elapsed == timeout
    assert observations == []
    with db.session() as s:
        s.get(RemediationPlan, 1).status = "unrecovered"
        s.add(RemediationPlan(id=2, incident_id=1, origin="loop", status="verifying", steps={"reverify_of": 1},
                              claimed_by="test", claimed_until=plan_clock.start + timedelta(minutes=10),
                              updated_at=plan_clock.now()))

    assert not engine.verify_after_plan(1, plan_id=2, owner="test")
    assert plan_clock.elapsed == 2 * timeout
    assert observations == []
    with db.session() as s:
        incident = s.get(Incident, 1)
        assert incident.status == "analyzing"
        assert "observed_recovery" not in (incident.handoff or {})


def test_verify_after_plan_refresh_keeps_change_boundary(plan_verifier):
    engine, completed, observations = plan_verifier(object(), [], stale_first=True)
    assert engine.verify_after_plan(1, plan_id=1, owner="test")
    settled = completed + timedelta(seconds=engine_app.PLAN_SETTLE_SECONDS)  # closing-64, no rollout target
    assert [since for since, _ in observations] == [settled, settled, observations[1][1]]


@pytest.mark.parametrize(("observation", "source", "recovered", "count"), [
    (0, "logs", False, 1),
    (1, "logs", False, 1),
    (0, "pod_logs", True, 2),
    (1, "pod_logs", True, 1),
    (None, None, True, 0),
])
def test_verify_after_plan_reports_log_collection_degradation(
    plan_verifier, monkeypatch, observation, source, recovered, count,
):
    warning = "[shop-stock] failed to create fsnotify watcher: too many open files (repeated 19 times)"
    engine, _, observations = plan_verifier(object(), [])
    original_collect = engine_app.collect

    def collect(*args, **kwargs):
        index = len(observations)
        bundle = original_collect(*args, **kwargs)
        if index == observation:
            getattr(bundle, source).extend([warning] * count)
        return bundle

    monkeypatch.setattr(engine_app, "collect", collect)
    assert engine.verify_after_plan(1, plan_id=1, owner="test") is recovered

    event = next(event for event in runlog.events_since(1) if event["detail"].get("phase") == "plan_executed")
    assert event["kind"] == "note"
    assert event["detail"]["recovered"] is recovered
    assert "repeated 19 times" not in str(event)
    summary = "정상 상태 재확인" if recovered else "추가 관측 후 진단 계속"
    if observation is None:
        assert "collection_warnings" not in event["detail"]
        assert event["summary"] == summary
    else:
        assert event["detail"]["collection_warnings"] == [
            {"code": "kubelet_fsnotify_watcher_exhausted", "lines": count},
        ]
        assert event["summary"] == summary + " · 로그 수집 저하"


def test_verify_after_plan_kubelet_log_fallback_filters_both_containers(plan_clock):
    from app.evidence_depth import pod_error_tail

    def read_log(_name, _namespace, *, timestamps, previous, **_options):
        assert timestamps
        before = plan_clock.now() - timedelta(seconds=1)
        text = (f"{before.isoformat()} ERROR from before the change\n"
                f"{plan_clock.now().isoformat()} ERROR from {'previous' if previous else 'current'} container")
        return SimpleNamespace(data=text.encode(), close=lambda: None)

    kube = SimpleNamespace(core=SimpleNamespace(
        read_namespaced_pod=lambda *_a, **_kw: SimpleNamespace(metadata=SimpleNamespace(uid="delivery-uid")),
        read_namespaced_pod_log=read_log))
    pods = [{"name": "delivery-pod", "uid": "delivery-uid", "containers": [{"restart_count": 1}]}]
    assert pod_error_tail(kube, "dev", pods, "delivery", plan_clock.now(), None, strict_log_window=True) == [
        "[delivery] ERROR from current container", "[delivery previous container] ERROR from previous container",
    ]


@pytest.mark.parametrize("concurrent", [False, True])
def test_verify_after_plan_proof_refuses_concurrent_action(offline_store, monkeypatch, plan_clock, concurrent):
    first, last = pair()
    reads = iter([first, last])
    now = datetime.now(timezone.utc)
    with db.session() as s:
        s.add(Incident(id=1, fingerprint="dev/delivery", namespace="dev", workload="delivery",
                       status="analyzing", signal_reasons=["CrashLoopBackOff"]))
        s.flush()
        s.add(Action(incident_id=1, type="rollout_restart", target="dev/Deployment/delivery", policy_mode="auto",
                     status="executing" if concurrent else "rejected", updated_at=now - timedelta(minutes=1)))
        s.add(WorkflowRun(incident_id=1, status="running", phase="analyzing", snapshot={}))
    cfg = AppConfig()
    engine = Engine(cfg, Settings(), SimpleNamespace(), SimpleNamespace(name="test"), None)
    for bundle, offset in ((first, 60), (last, 61)):
        for item in bundle.items:
            item.collected_at = plan_clock.start + timedelta(seconds=offset)
    monkeypatch.setattr(engine, "_sleep", plan_clock.sleep)
    monkeypatch.setattr("app.engine.collect", lambda *_a, **_k: next(reads))
    assert engine.verify_after_plan(1) is not concurrent
    with db.session() as s:
        inc = s.get(Incident, 1)
        assert inc.status == ("analyzing" if concurrent else "recovery_review")


def test_typed_action_reject_uses_remediation_handoff(offline_store):
    from app.main import reject

    with db.session() as s:
        s.add(Incident(id=1, fingerprint="dev/delivery", namespace="dev", workload="delivery",
                       status="action_pending"))
        s.flush()
        action = Action(incident_id=1, type="rollout_restart", target="dev/Deployment/delivery",
                        status="pending_approval", policy_mode="approval")
        s.add(action)
        s.flush()
        aid = action.id
    assert reject(aid, body=None, user="operator")["status"] == "rejected"
    with db.session() as s:
        assert s.get(Incident, 1).status == "awaiting_operator"
    assert rp.listing(1)["plans"][0]["status"] == "planning"


def test_typed_action_applied_without_recovery_proof_uses_remediation_handoff(offline_store, monkeypatch):
    from app import safety

    with db.session() as s:
        s.add(Incident(id=1, fingerprint="dev/delivery", namespace="dev", workload="delivery",
                       status="action_pending", signal_reasons=["UnknownSymptom"]))
        s.flush()
        action = Action(incident_id=1, type="rollout_restart", target="dev/Deployment/delivery",
                        status="pending_approval", policy_mode="approval")
        s.add(action)
        s.flush()
        aid = action.id
    engine = Engine(AppConfig(), Settings(), SimpleNamespace(), SimpleNamespace(), None)

    def execute(*_a, **_kw):
        with db.session() as s:
            action = s.get(Action, aid)
            action.status, action.executed = "succeeded", True
        return safety.ExecResult(aid, "succeeded")

    monkeypatch.setattr("app.safety.execute", execute)
    monkeypatch.setattr(engine, "_kube_for", lambda _: None)
    assert engine.run_action(1, aid, "operator").status == "succeeded"
    with db.session() as s:
        assert s.get(Incident, 1).status == "awaiting_operator"
    assert rp.listing(1)["plans"][0]["status"] == "planning"
