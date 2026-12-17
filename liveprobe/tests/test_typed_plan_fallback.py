from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, engine as E, evalrun, reinvestigation, remediation_plans as plans
from app.actions import SafeActionKube, TargetConflict
from app.commands import CommandError, CommandService
from app.config import AppConfig, Settings
from app.evalrun import DRIVER_PREFIX, QUARANTINE_PREFIX
from app.evidence import Bundle
from app.handoff_classes import AUTHORITY_BOUNDARY, RECOVERY_EXHAUSTED, record
from app.models import Action, AgentRun, Incident, OperatorCommand, OperatorQuestion, RemediationPlan, Setting
from app.proposals import precheck
from app.router import Decision
from conftest import FakeKube, mk_dep, needs_db
from test_p15_commands import MemoryKube
from test_remediation_plans import Engine as PlanObserver, Planner, output
from test_rr_a1_execution import bind_test_reservation, offline_store
from test_rr_g_evalrun import Clock, SettlingPlanVerifier
from test_rr_a1_recovery import healthy_pool, plan_clock

pytestmark = pytest.mark.autonomy
TARGET = {"kind": "Deployment", "namespace": "dev", "name": "fixture"}
RESTART_FIELD = "/spec/template/metadata/annotations/liveprobe.io~1restarted-at"
ACTION = {"type": "rollout_restart", "kind": "Deployment", "name": "fixture", "params": {}}
DENIAL = "Deployment lacks required managed ownership labels"


def start(monkeypatch, *, evaluation=True, rag="off", blocked=None, candidate=None, allowed=True, typed_patch=None):
    # Match a reserved pod-template annotation on a specific Deployment UID.
    fields = [RESTART_FIELD]
    if typed_patch is not None:
        fields.append("/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt")
    resource = {**TARGET, "uid": "uid-A", "fields": fields}
    with db.session() as s:
        config_map = {"namespace": "dev", "kind": "ConfigMap", "name": "fixture-settings",
                      "uid": "uid-C", "fields": ["/data/capacity"]}
        handoff = {"evaluation_reservation": [resource, config_map]} if evaluation else {}
        if blocked == "data_safety":
            handoff["handoff_classification"] = record("rules_high_risk", {})
        inc = Incident(id=1, fingerprint="fixture", namespace="dev", workload="fixture", system="shop",
                       status="analyzing", severity_level="NORMAL", handoff=handoff,
                       evaluation_run_id="run" if evaluation else None,
                       evaluation_deadline=datetime.now(timezone.utc) + timedelta(minutes=10) if evaluation else None)
        s.add(inc)
        if evaluation:
            bind_test_reservation(s, inc)
        if blocked in ("suggest_only", "handoff"):
            s.add(Setting(key="incident_policy_mode:1", value={"mode": blocked}))
        elif blocked == "unknown":
            s.add(Action(incident_id=1, type="rollout_restart", target="dev/Deployment/another",
                         status="indeterminate", policy_mode="auto", after_state={"write_outcome": "unknown"}))
        elif blocked == "expired":
            driver = s.get(Setting, DRIVER_PREFIX + "1")
            driver.value = {**driver.value, "deadline": 0}
        elif blocked == "unreserved":
            lease = s.get(Setting, QUARANTINE_PREFIX + "run")
            lease.value = {**lease.value, "mutable_resources": [{**resource, "name": "other"}]}

    cfg = AppConfig(allowlist=["rollout_restart"] if allowed else [])
    kube = FakeKube()
    dep = mk_dep("fixture", 1, "local")
    dep["metadata"].update(uid="uid-A", resourceVersion="7", labels={})
    dep["spec"]["template"]["metadata"]["annotations"] = {"fixture-owner": "run"}
    kube.deployments["fixture"] = dep
    engine = E.Engine(cfg, Settings(background=False), kube, None, None)
    if typed_patch is not None:
        from kubernetes.client.exceptions import ApiException

        dep["metadata"]["labels"] = {"liveprobe.io/managed": "true", "app.kubernetes.io/part-of": "shop"}
        dep["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/part-of"] = "shop"
        engine.exec_kube = SafeActionKube(kube, None, SimpleNamespace(patch_namespaced_deployment=typed_patch),
                                          ApiException, cfg=cfg)
    engine.evaluation_rag = rag
    bundle = Bundle("dev", "fixture")
    decision = Decision("NORMAL", "normal_group", {}, "test", 1, "rules")
    proposal = precheck(candidate or ACTION, {}, "fixture", cfg.allowlist)
    monkeypatch.setattr(engine, "_retrieve_workflow_memory", lambda *_: ([], "signature", {}, None))
    monkeypatch.setattr(E, "run_group", lambda *_: {"status": "verified", "action": proposal, "summary": "reviewed"})
    monkeypatch.setattr(engine, "_guard_new_change", lambda *_: False)
    monkeypatch.setattr(engine, "_observe_recovery", lambda *_, **kw: (False, bundle))
    monkeypatch.setattr(E.R, "decide", lambda *_, **kw: decision)
    engine._run_group(1, decision, bundle, {"signals": [], "workload": "fixture"})
    return engine


OWNER = "eval:run:test"


def fallback_service(engine, *, executor=True):
    dep = engine.kube.get_deployment("dev", "fixture")
    dep.update(apiVersion="apps/v1", kind="Deployment")
    dep["metadata"]["namespace"] = "dev"
    operator = MemoryKube(dep)
    op = {**TARGET, "op": "restart", "apiVersion": "apps/v1"}
    provider = Planner(output(kubernetes_operations=[op]))
    commands = CommandService(engine.cfg, provider, operator) if executor else None
    return plans.PlanService(engine.cfg, provider, commands, PlanObserver()), operator


def assert_terminal(service, reason, monkeypatch):
    # Both a repeated driver tick and an explicit continuation must be harmless.
    assert service.tick({1}, OWNER) == 0
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: service)
    assert evalrun.drive_approvals(service.cfg, None, None, 1) == {
        "state": "final", "settled": True, "error": reason}
    with pytest.raises(plans.PlanError, match=reason):
        reinvestigation.claim_evaluation_continuation(service, 1, None, "retry", "investigate", "operator")
    with db.session() as s:
        inc = s.get(Incident, 1)
        plan, = s.scalars(select(RemediationPlan))
        assert inc.status == "handed_off" and inc.closed_at
        assert inc.handoff["handoff_classification"]["class"] == AUTHORITY_BOUNDARY
        assert plan.status == "failed" and plan.result["question_code"] == reason
        assert not s.scalar(select(OperatorQuestion.id).where(OperatorQuestion.status == "open"))


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
@pytest.mark.parametrize("scenario", ["reserved-off", "reserved-on", "replacement-uid", "replaced-after-approval",
                                      "unreserved-field"])
def test_denied_restart_requests_plan_and_fences_each_send(request, monkeypatch, store, scenario):
    request.getfixturevalue(store)
    engine = start(monkeypatch, rag="on" if scenario == "reserved-on" else "off")
    service, operator = fallback_service(engine)
    with db.session() as s:
        inc = s.get(Incident, 1)
        action, = s.scalars(select(Action))
        assert (action.status, action.executed, action.reason) == ("denied", False, DENIAL)
        assert inc.status == "awaiting_operator" and inc.handoff["workflow_status"] == "verified"
        assert inc.handoff["handoff_classification"]["class"] != AUTHORITY_BOUNDARY
        plan, = s.scalars(select(RemediationPlan))
        assert (plan.status, plan.reason, plan.origin) == ("planning", DENIAL, "engine")
        assert not s.scalar(select(OperatorQuestion.id))
        pid = plan.id

    deployment, = operator.objects.values()
    if scenario == "replacement-uid":
        deployment["metadata"]["uid"] = "uid-B"
    assert service.tick({1}, OWNER) == 1
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        if scenario != "replacement-uid":
            assert (plan.status, plan.approved_by) == ("approved", "evaluation-auto")
        cid = plan.command_id
    assert operator.calls == [("restart", True)]
    if scenario == "replacement-uid":
        assert_terminal(service, "evaluation_reserved_uid_replaced", monkeypatch)
        assert service.commands.get(cid)["status"] == "cancelled"
        return
    if scenario == "replaced-after-approval":
        deployment["metadata"]["uid"] = "uid-B"
    if scenario == "unreserved-field":
        # Withdraw the field after the execution dry-run, immediately before the real send.
        mutate = operator.mutate

        def change_reservation(*args, dry_run=False):
            result = mutate(*args, dry_run=dry_run)
            if dry_run:
                with db.session() as s:
                    lease = s.get(Setting, QUARANTINE_PREFIX + "run")
                    lease.value = {**lease.value, "mutable_resources": [
                        {**row, "fields": ["/spec/replicas"]} if row["kind"] == "Deployment" else row
                        for row in lease.value["mutable_resources"]]}
            return result
        monkeypatch.setattr(operator, "mutate", change_reservation)

    requests = []
    before_write = service._before_write

    def observe_guard(pid, owner, request_change=None, **claims):
        if request_change is not None:
            op, paths, uid = request_change
            requests.append((op["op"], paths, uid, claims["command_claim"] is not None))
        return before_write(pid, owner, request_change, **claims)

    monkeypatch.setattr(service, "_before_write", observe_guard)
    assert service.tick({1}, OWNER) == 1
    writes = [op for op, dry in operator.calls if not dry]
    command = service.commands.get(cid)
    receipts = command["result"]["operations"]
    if scenario in {"reserved-off", "reserved-on", "unreserved-field"}:
        assert requests == [("restart", [RESTART_FIELD], "uid-A", True)]
    if scenario in {"reserved-off", "reserved-on"}:
        assert writes == ["restart"] and service.engine.verified == [1]
        receipt, = receipts
        assert receipt["verified"] and receipt["after_identity"]["uid"] == "uid-A"
        assert command["rollback"]["operations"][0]["request_paths"] == [RESTART_FIELD]
        assert command["verification"]["ok"]
    else:
        assert not writes and not receipts
        assert command["result"]["inflight"] is None
        if scenario == "unreserved-field":
            assert operator.calls == [("restart", True), ("restart", True)]
            assert command["result"]["failure"]["outcome"] == "not_sent"
            with db.session() as s:
                child, = s.scalars(select(RemediationPlan).where(RemediationPlan.parent_id == pid))
                assert child.reason == "outside the evaluation reservation: restart " + RESTART_FIELD
                assert not plans.terminal_fallback_reason(s.get(Incident, 1))
        else:
            assert command["error"] == "evaluation_reserved_uid_replaced"
            assert_terminal(service, "evaluation_reserved_uid_replaced", monkeypatch)


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
@pytest.mark.parametrize("next_plan", ["restart", "repeat", "budget"])
def test_unreserved_scale_replans_within_budget(request, monkeypatch, store, next_plan):
    request.getfixturevalue(store)
    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    scale = output(kubernetes_operations=[{**TARGET, "op": "scale", "apiVersion": "apps/v1", "replicas": 2}])
    restart = service.provider.outputs[0]
    service.provider = Planner(scale, restart if next_plan == "restart" else scale)
    if next_plan == "budget":
        service.cfg.autonomy.max_loops = 0
    reason = "outside the evaluation reservation: scale /spec/replicas"
    assert service.tick({1}, OWNER) == 1
    with db.session() as s:
        first = s.scalar(select(RemediationPlan).order_by(RemediationPlan.id))
        assert first.status == "rejected"
        assert s.get(OperatorCommand, first.command_id).status == "cancelled"
        child = s.scalar(select(RemediationPlan).where(RemediationPlan.parent_id == first.id))
        if next_plan == "budget":
            assert child is None
            q = s.scalar(select(OperatorQuestion))
            assert q.reason_code == "loop_cap_reached" and plans.question_view(q, s.get(Incident, 1))["can_reinvestigate"]
        else:
            assert child.status == "planning" and child.loop_index == 1 and child.reason == reason
    assert operator.calls == [("scale", True)]
    if next_plan == "budget":
        assert service.tick({1}, OWNER) == 0
        return
    assert service.tick({1}, OWNER) == 1
    assert reason in service.provider.calls[-1]["prompt"]
    if next_plan == "repeat":
        assert service.tick({1}, OWNER) == 0
        with db.session() as s:
            q = s.scalar(select(OperatorQuestion))
            assert q.reason_code == "same_cause_repeated" and plans.question_view(q, s.get(Incident, 1))["can_reinvestigate"]
        assert all(dry for _, dry in operator.calls)
    else:
        assert service.tick({1}, OWNER) == 1
        assert [op for op, dry in operator.calls if not dry] == ["restart"]
        with db.session() as s:
            cmd = s.scalar(select(OperatorCommand).where(OperatorCommand.status == "succeeded"))
            receipt, = cmd.result["operations"]
            assert receipt["verified"] and receipt["after_identity"]["uid"] == "uid-A"


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
def test_duplicate_unreserved_restart_ignores_command_token(request, monkeypatch, store):
    request.getfixturevalue(store)
    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    with db.session() as s:
        lease = s.get(Setting, QUARANTINE_PREFIX + "run")
        lease.value = {**lease.value, "mutable_resources": [{**TARGET, "uid": "uid-A", "fields": ["/spec/replicas"]}]}
    assert service.tick({1}, OWNER) == 1
    assert service.tick({1}, OWNER) == 1
    assert service.tick({1}, OWNER) == 0
    with db.session() as s:
        first, repeat = s.scalars(select(RemediationPlan).order_by(RemediationPlan.id))
        commands = [s.get(OperatorCommand, p.command_id) for p in (first, repeat)]
        assert len({c.plan["operations"][0]["restart_token"] for c in commands}) == 2
        assert len({c.plan_sha256 for c in commands}) == 2
        assert first.result["reservation_rejection"] == repeat.result["reservation_rejection"]
        assert repeat.parent_id == first.id and repeat.result["question_code"] == "same_cause_repeated"
        assert all(c.status == "cancelled" for c in commands)
    assert operator.calls == [("restart", True), ("restart", True)]


def exhaust_cost(s):
    s.add(AgentRun(incident_id=1, role="prior", model="test", provider="test", status="succeeded",
                   estimated_cost_usd=1000))


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
@pytest.mark.parametrize("origin", ["loop", "answer"])
def test_fallback_descendant_budget(request, monkeypatch, store, origin):
    request.getfixturevalue(store)
    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    scale = output(kubernetes_operations=[{**TARGET, "op": "scale", "apiVersion": "apps/v1", "replicas": 2}])
    service.provider = Planner(scale, scale)
    assert service.tick({1}, OWNER) == 1
    root, child = plans.listing(1)["plans"]
    assert child["origin"] == "loop" and child["parent_id"] == root["id"]
    if origin == "answer":
        assert service.tick({1}, OWNER) == 1
        question, = plans.listing(1)["questions"]
        assert question["plan_id"] == child["id"] and question["reason_code"] == "same_cause_repeated"
        response = service.answer(1, question["id"], "Review the restart", "operator")
        with db.session() as s:
            answered = s.get(RemediationPlan, response["plan_id"])
            assert answered.origin == "answer" and answered.parent_id == child["id"]
        pid = response["plan_id"]
    else:
        pid = child["id"]
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {k: v for k, v in inc.handoff.items() if k != "handoff_classification"}
        exhaust_cost(s)
    service.tick({1}, OWNER)
    question, = [q for q in plans.listing(1)["questions"] if q["status"] == "open"]
    assert (question["plan_id"], question["reason_code"]) == (pid, "incident_budget_exhausted")
    assert service.answer(1, question["id"], "Check status", "operator")["plan_id"] is None
    with db.session() as s:
        inc = s.get(Incident, 1)
        assert inc.status == "handed_off" and inc.status_reason == "incident_budget_exhausted"
    assert all(dry for _, dry in operator.calls)


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
@pytest.mark.parametrize("mode", ["time-answer", "cost-answer", "time-reinvestigate"])
def test_overall_budget_settles_operator_response(request, monkeypatch, store, mode):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.models import AgentRun
    from app.plan_api import plan_router, require_user
    from evaluation.compound import operator_policy

    request.getfixturevalue(store)
    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    service.engine = engine
    observations = []
    monkeypatch.setattr(engine, "fresh_evidence", lambda iid, **kw: observations.append(iid))
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: service)
    monkeypatch.setattr(evalrun, "time", Clock())
    with db.session() as s:
        if mode.startswith("cost"):
            s.add(AgentRun(incident_id=1, role="prior", model="test", provider="test", status="succeeded",
                           estimated_cost_usd=1000))
        else:
            s.scalar(select(RemediationPlan)).created_at = datetime.now(timezone.utc) - timedelta(days=1)
    service.tick({1}, OWNER)
    listing = plans.listing(1)
    question, = listing["questions"]
    assert question["reason_code"] == "incident_budget_exhausted"
    assert question["can_supplement"] and question["can_reinvestigate"]

    app = FastAPI()
    app.include_router(plan_router({"plans": service}))
    app.dependency_overrides[require_user] = lambda: "operator"
    with TestClient(app) as client:
        def api(path, body):
            response = client.post(path, json=body)
            response.raise_for_status()
            return response.json()

        decision = operator_policy.choose_action(listing["questions"], listing["plans"], hint=("test", "Review status"))
        assert decision["kind"] == "answer"
        if mode.endswith("reinvestigate"):
            decision["kind"] = "reinvestigate"
        receipt = operator_policy._dispatch(api, 1, 1, decision)
        if mode.endswith("answer"):
            assert receipt == {"question_id": question["id"], "plan_id": None, "status": "answered"}
        else:
            engine.reinvestigate(1, "operator", "evaluation-operator-1")
        result = evalrun.drive_approvals(engine.cfg, None, None, 1)
        assert result == {"state": "final", "settled": True, "error": "incident_budget_exhausted"}
        assert client.post("/api/incidents/1/reinvestigate", json={"request_id": "again", "message": "Review"}).status_code == 409
    assert service.tick({1}, OWNER) == 0 and operator.calls == []
    assert observations == ([1] if mode.endswith("reinvestigate") else [])
    listing = plans.listing(1)
    question, = listing["questions"]
    assert question["status"] == "answered" and not question["can_reinvestigate"]
    assert len(listing["plans"]) == 1 and not service.provider.calls


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
@pytest.mark.parametrize("outcome", ["recovered", "unrecovered", "reinvestigate-recovered", "answer-recovered"])
def test_final_budget_observation_uses_verified_restart(request, monkeypatch, store, outcome, plan_clock):
    from copy import deepcopy
    from app.models import AgentRun

    request.getfixturevalue(store)
    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    if outcome == "answer-recovered":
        restart = service.provider.outputs[0]
        service.provider = Planner(output(confident=False, kubernetes_operations=[]), restart)
        assert service.tick({1}, OWNER) == 1
        question, = plans.listing(1)["questions"]
        child = service.answer(1, question["id"], "Review the restart", "operator")
        with db.session() as s:
            answered = s.get(RemediationPlan, child["plan_id"])
            assert answered.origin == "answer" and answered.parent_id == question["plan_id"]
            inc = s.get(Incident, 1)
            inc.handoff = {k: v for k, v in inc.handoff.items() if k != "handoff_classification"}
    assert service.tick({1}, OWNER) == 1
    service.engine = engine
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: service)
    monkeypatch.setattr(evalrun, "time", Clock())
    monkeypatch.setattr(engine, "_observe_recovery", E.Engine._observe_recovery.__get__(engine))
    monkeypatch.setattr(engine, "_sleep", plan_clock.sleep)
    observations = []
    recovers = outcome != "unrecovered"
    baseline = healthy_pool()

    def rollout(targets):
        assert targets == [("dev", "Deployment", "fixture", "uid-A")]
        # The command uses wall time. Its receipt must precede the simulated rollout.
        with db.session() as s:
            completed = s.scalars(select(OperatorCommand.updated_at).where(
                OperatorCommand.incident_id == 1, OperatorCommand.status == "succeeded")).one()
        lag = (completed.replace(tzinfo=completed.tzinfo or timezone.utc) - plan_clock.now()).total_seconds()
        plan_clock.sleep(max(0, lag) + 1)
        return plan_clock.now()

    def collect(kube, cfg, settings, ns, workload, **options):
        assert options.get("strict_log_window") is True
        if not observations:
            with db.session() as s:
                s.add(AgentRun(incident_id=1, role="prior", model="test", provider="test", status="succeeded",
                               estimated_cost_usd=1000))
        bundle = deepcopy(baseline)
        bundle.workload = workload
        for metric in bundle.metrics.values():
            metric[workload] = metric.pop("delivery")
        bundle.deployment["unavailable_replicas"] = int(len(observations) < 2 or not recovers)
        for item in bundle.items:
            item.collected_at = plan_clock.now()
            if item.source == "deployment":
                item.payload = bundle.deployment
            elif item.source == "prometheus":
                item.payload = bundle.metrics
        observations.append(workload)
        return bundle

    monkeypatch.setattr(engine, "_wait_for_plan_rollouts", rollout)
    monkeypatch.setattr(E, "collect", collect)
    with db.session() as s:
        s.get(Incident, 1).signal_reasons = ["TargetConnectionPoolExhausted"]
    assert service.tick({1}, OWNER) == 1
    question, = [q for q in plans.listing(1)["questions"] if q["status"] == "open"]
    assert question["reason_code"] == "incident_budget_exhausted"
    assert observations == ["fixture"] * 2
    if outcome == "reinvestigate-recovered":
        claim = reinvestigation.claim_evaluation_continuation(service, 1, question["id"], "review", "Review status", "operator")
        assert claim["status"] == "reinvestigating"
        engine.reinvestigate(1, "operator", "review")
    else:
        assert service.answer(1, question["id"], "Review status", "operator")["plan_id"] is None

    result = evalrun.drive_approvals(engine.cfg, None, engine, 1)
    assert result == {"state": "final", "settled": True, **({} if recovers else {"error": "incident_budget_exhausted"})}
    assert evalrun.drive_approvals(engine.cfg, None, engine, 1) == result
    assert observations == ["fixture"] * 4
    assert [op for op, dry in operator.calls if not dry] == ["restart"]
    with db.session() as s:
        plan = s.get(RemediationPlan, question["plan_id"])
        assert len(s.scalars(select(RemediationPlan.id)).all()) == (2 if outcome == "answer-recovered" else 1)
        inc = s.get(Incident, 1)
        if recovers:
            assert plan.status == "succeeded" and inc.status in ("resolved", "recovery_review")
            proof = inc.handoff["observed_recovery"]
            assert proof["plan_id"] == plan.id and len(proof["observations"]) == 2
        else:
            assert plan.status == "unrecovered" and inc.status == "handed_off"
        receipt, = s.get(OperatorCommand, plan.command_id).result["operations"]
        assert receipt["verified"] and receipt["after_identity"]["uid"] == "uid-A"


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
@pytest.mark.parametrize("lookup", ["_driver", "active_evaluation_reservation", "initial_commit"])
def test_driver_retries_authority_read_before_single_send(request, monkeypatch, store, lookup):
    from sqlalchemy.exc import OperationalError

    request.getfixturevalue(store)
    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    service.engine = SettlingPlanVerifier()
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: service)
    monkeypatch.setattr(evalrun, "time", Clock())
    method = "_driver" if lookup == "initial_commit" else lookup
    read = getattr(evalrun, method)
    sessions = []

    def fail_once(s, *args):
        if not sessions:
            sessions.append(s)
            s.execute(select(1))
            assert not operator.calls

            def disconnected(*_):
                raise OperationalError(None, None, ConnectionResetError(), connection_invalidated=True)

            if lookup == "initial_commit":
                from sqlalchemy import event
                event.listen(s.connection(), "commit", disconnected, once=True)
                return read(s, *args)
            disconnected()
        if len(sessions) == 1:
            assert s is not sessions[0] and not sessions[0].in_transaction()
            sessions.append(s)
        return read(s, *args)

    monkeypatch.setattr(evalrun, method, fail_once)
    assert evalrun.drive_approvals(engine.cfg, None, None, 1) == {"state": "final", "settled": True}
    assert len(sessions) == 2 and [op for op, dry in operator.calls if not dry] == ["restart"]
    with db.session() as s:
        receipt, = s.scalar(select(OperatorCommand)).result["operations"]
        assert receipt["verified"] and not plans.terminal_fallback_reason(s.get(Incident, 1))


def test_driver_keeps_commit_failure_after_mutation_outside_retry(offline_store):
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError

    reads = []

    def lookup(s):
        reads.append(s)
        return s.scalar(select(1))

    def disconnected(*_):
        raise OperationalError(None, None, ConnectionResetError(), connection_invalidated=True)

    with pytest.raises(OperationalError):
        with evalrun._driver_read(lookup, Clock().time() + 60) as (s, value):
            s.add(Setting(key="close-test", value={"attempt": value}))
            event.listen(s.connection(), "commit", disconnected, once=True)
    assert len(reads) == 1 and not reads[0].in_transaction()
    with db.session() as s:
        assert s.get(Setting, "close-test") is None


@pytest.mark.parametrize("state", ["first_missing", "always_missing", "unconfigured", "other_init_error"])
def test_executor_init_honors_driver_deadline(offline_store, monkeypatch, state):
    from app.dependency_exec import KubeExec
    from app.operator_kube import OperatorKube

    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    observer = SettlingPlanVerifier()
    observer.provider = service.provider
    clock = Clock()
    monkeypatch.setattr(evalrun, "time", clock)
    with db.session() as s:
        driver = s.get(Setting, DRIVER_PREFIX + "1")
        driver.value = {**driver.value, "deadline": clock.time() + 12}
    attempts = []

    def init(path):
        attempts.append(clock.time())
        if state == "other_init_error":
            raise RuntimeError("temporary discovery failure")
        if state == "always_missing" or len(attempts) == 1:
            raise CommandError("operator_token_unavailable")
        return operator

    monkeypatch.setattr(KubeExec, "from_token_file", lambda *_: None)
    monkeypatch.setattr(OperatorKube, "from_token_file", init)
    settings = Settings(operator_executor_token_file="" if state == "unconfigured" else "/test/operator/token")
    result = evalrun.drive_approvals(engine.cfg, settings, observer, 1)
    writes = [op for op, dry in operator.calls if not dry]
    if state == "first_missing":
        assert len(attempts) == 2 and writes == ["restart"]
        with db.session() as s:
            receipt, = s.scalar(select(OperatorCommand)).result["operations"]
            assert receipt["verified"]
        assert result == {"state": "final", "settled": True}
    elif state == "other_init_error":
        assert len(attempts) >= 2 and writes == [] and result["state"] == "timed_out"
        with db.session() as s:
            assert not plans.terminal_fallback_reason(s.get(Incident, 1))
    else:
        assert (len(attempts) >= 2 if state == "always_missing" else not attempts)
        assert not writes and result == {"state": "final", "settled": True, "error": "executor_unavailable"}
        assert_terminal(service, "executor_unavailable", monkeypatch)


def test_missing_lease_is_terminal_only_after_successful_read(offline_store, monkeypatch):
    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: service)
    with db.session() as s:
        s.delete(s.get(Setting, QUARANTINE_PREFIX + "run"))
    with monkeypatch.context() as unavailable:
        def failed_read(*args):
            raise RuntimeError("temporary store failure")
        unavailable.setattr(evalrun, "fallback_lease_refusal", failed_read)
        with pytest.raises(RuntimeError, match="temporary store failure"):
            evalrun.drive_approvals(engine.cfg, None, None, 1)
    with db.session() as s:
        assert not plans.terminal_fallback_reason(s.get(Incident, 1))
        assert s.scalar(select(RemediationPlan.status)) == "planning"
    assert evalrun.drive_approvals(engine.cfg, None, None, 1)["error"] == "evaluation_lease_missing"
    assert_terminal(service, "evaluation_lease_missing", monkeypatch)
    assert not operator.calls


@pytest.mark.parametrize("mode", ["suggest_only", "handoff", "authority_boundary"])
def test_policy_change_retires_approved_fallback(offline_store, monkeypatch, mode):
    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    assert service.tick({1}, OWNER) == 1
    with db.session() as s:
        assert s.scalar(select(RemediationPlan.status)) == "approved"
        if mode == "authority_boundary":
            inc = s.get(Incident, 1)
            inc.handoff = {**inc.handoff, "handoff_classification": record("rules_high_risk", {})}
        else:
            s.add(Setting(key="incident_policy_mode:1", value={"mode": mode}))
    assert service.tick({1}, OWNER) == 1
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: service)
    monkeypatch.setattr(evalrun, "time", Clock())
    assert evalrun.drive_approvals(engine.cfg, None, None, 1) == {"state": "final", "settled": True}
    assert operator.calls == [("restart", True)]
    with db.session() as s:
        command, = s.scalars(select(OperatorCommand))
        assert (command.status, command.error) == ("cancelled", "authority_boundary")
        assert s.get(Incident, 1).status == "handed_off" and not plans.terminal_fallback_reason(s.get(Incident, 1))
        assert not s.scalar(select(OperatorQuestion.id).where(OperatorQuestion.status == "open"))


def test_inflight_fallback_keeps_unknown_write_handling(offline_store, monkeypatch):
    from app.commands import CommandError

    engine = start(monkeypatch)
    service, operator = fallback_service(engine)
    assert service.tick({1}, OWNER) == 1
    mutate = operator.mutate

    def lose_response(*args, dry_run=False):
        result = mutate(*args, dry_run=dry_run)
        if not dry_run:
            raise CommandError("authority_boundary")
        return result

    monkeypatch.setattr(operator, "mutate", lose_response)
    assert service.tick({1}, OWNER) == 1
    with db.session() as s:
        assert s.scalar(select(OperatorCommand)).result["inflight"] == 0
        assert s.scalar(select(OperatorQuestion.reason_code)) == "rollback_incomplete"
        assert plans.terminal_fallback_reason(s.get(Incident, 1)) is None


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
@pytest.mark.parametrize("status,action_status,questions,plan_states", [
    pytest.param(403, "indeterminate", ["rollback_incomplete"], [], id="forbidden"),
    pytest.param(422, "failed", [], ["planning"], id="admission"),
])
def test_executor_api_response_matches_baseline(request, monkeypatch, store, status, action_status, questions, plan_states):
    from kubernetes.client.exceptions import ApiException

    request.getfixturevalue(store)
    calls = []

    def refuse(name, namespace, ops):
        calls.append((namespace, name))
        error = ApiException(status=status)
        if status == 422:
            error.body = '{"message":"ValidatingAdmissionPolicy test denied request"}'
        raise error

    engine = start(monkeypatch, typed_patch=refuse)
    assert calls == [("dev", "fixture")]
    # Outcomes recorded by replaying this reserved restart against ef1057c.
    with db.session() as s:
        action, = s.scalars(select(Action))
        assert (action.status, action.executed) == (action_status, False)
        inc = s.get(Incident, 1)
        assert inc.status == "awaiting_operator" and inc.closed_at is None
        assert inc.handoff["handoff_classification"]["reason_code"] == "typed_action_unrecovered"
        assert list(s.scalars(select(OperatorQuestion.reason_code))) == questions
        rows = s.scalars(select(RemediationPlan)).all()
        assert [plan.status for plan in rows] == plan_states
        assert all(not (plan.result or {}).get("typed_plan_fallback") for plan in rows)
        if status != 422:
            return
        parent_id = rows[0].id
        exhaust_cost(s)

    service, operator = fallback_service(engine)
    service.tick({1}, OWNER)
    question, = plans.listing(1)["questions"]
    assert (question["status"], question["plan_id"], question["reason_code"]) == ("open", parent_id, "loop_cap_reached")
    answer = "Review the deployment again"
    response = service.answer(1, question["id"], answer, "operator")
    with db.session() as s:
        child = s.get(RemediationPlan, response["plan_id"])
        assert (child.parent_id, child.origin, child.status, child.steps["answer"]) == (parent_id, "answer", "planning", answer)
        assert s.get(OperatorQuestion, question["id"]).status == "answered"
        inc = s.get(Incident, 1)
        assert inc.status == "awaiting_operator" and inc.closed_at is None
        # A later classification of the incident must not reclassify this plan family.
        classification = record("typed_plan_fallback", {"typed_plan_fallback": RECOVERY_EXHAUSTED})
        inc.handoff = {**inc.handoff, "handoff_classification": classification}
    service.tick({1}, OWNER)
    followup, = [q for q in plans.listing(1)["questions"] if q["status"] == "open"]
    assert (followup["plan_id"], followup["reason_code"]) == (child.id, "loop_cap_reached")
    assert operator.calls == []


@pytest.mark.parametrize("evaluation,blocked", [(False, None), (True, "expired"), (True, "unreserved")])
def test_missing_target_authority_is_terminal(offline_store, monkeypatch, evaluation, blocked):
    start(monkeypatch, evaluation=evaluation, blocked=blocked)
    with db.session() as s:
        inc = s.get(Incident, 1)
        assert inc.status == "handed_off" and inc.closed_at
        assert inc.handoff["handoff_classification"]["class"] == AUTHORITY_BOUNDARY
        assert not s.scalar(select(RemediationPlan.id))
        assert not s.scalar(select(OperatorQuestion.id))


@pytest.mark.parametrize("blocked,code", [("unknown", "rollback_incomplete"), ("data_safety", "authority_boundary"),
                                          ("suggest_only", "authority_boundary"), ("handoff", "authority_boundary")])
def test_existing_boundaries_take_priority(offline_store, monkeypatch, blocked, code):
    start(monkeypatch, blocked=blocked)
    with db.session() as s:
        inc = s.get(Incident, 1)
        assert inc.status == "awaiting_operator"
        assert inc.handoff["handoff_classification"]["class"] == AUTHORITY_BOUNDARY
        assert s.scalar(select(OperatorQuestion.reason_code)) == code
        assert not s.scalar(select(RemediationPlan.id))


@pytest.mark.parametrize("name,allowed,expected", [("fixture", False, "awaiting_operator"),
                                                  ("other", True, "handed_off")])
def test_precheck_uses_actual_proposed_target(offline_store, monkeypatch, name, allowed, expected):
    start(monkeypatch, candidate={**ACTION, "name": name}, allowed=allowed)
    with db.session() as s:
        assert not s.scalar(select(Action.id))
        assert s.get(Incident, 1).status == expected
        reason = s.scalar(select(RemediationPlan.reason))
        assert reason == ("action rollout_restart is not allowlisted" if not allowed else None)


@pytest.mark.parametrize("code", ["evaluation_reserved_uid_replaced", "executor_unavailable", "no_confident_plan"])
def test_plan_refusal_has_a_terminal_or_answerable_outcome(offline_store, monkeypatch, code):
    start(monkeypatch)
    with db.session() as s:
        inc = s.get(Incident, 1)
        plan = s.scalar(select(RemediationPlan))
        plans._question_locked(s, inc, plan, code)
        q = s.scalar(select(OperatorQuestion))
        if code == "no_confident_plan":
            assert inc.status == "awaiting_operator" and plans.question_view(q, inc)["can_reinvestigate"]
        else:
            assert inc.status == "handed_off" and inc.closed_at and q is None
            assert plan.status == "failed" and plan.result["question_code"] == code


@pytest.mark.parametrize("status,body,error", [
    (403, "", RuntimeError),
    (422, '{"message":"ValidatingAdmissionPolicy test denied request"}', TargetConflict),
    (422, '{"message":"precondition failed"}', TargetConflict),
    (504, "", RuntimeError),
])
def test_executor_preserves_api_conflict_handling(status, body, error):
    class ResponseError(RuntimeError):
        pass

    response = ResponseError()
    response.status, response.body = status, body

    def patch(*_):
        raise response

    kube = SafeActionKube(None, None, SimpleNamespace(patch_namespaced_deployment=patch), ResponseError)
    with pytest.raises(error) as caught:
        kube.patch_deployment_json(kube.ns, "inventory", [])
    if error is TargetConflict:
        assert str(caught.value) == f"HTTP {status}"
    else:
        assert caught.value is response


# Closing-66: a code-action conflict on the denied-typed-action fallback becomes a question, never an engine crash.

@pytest.mark.parametrize("conflict", ["code_action_target_busy", "code_action_owns_target"])
def test_fallback_code_action_conflict_becomes_a_question(offline_store, monkeypatch, conflict):
    from fastapi import HTTPException

    def busy(*args, **kwargs):
        raise HTTPException(409, {"code": conflict, "message_ko": "busy"})

    monkeypatch.setattr(plans, "request", busy)
    start(monkeypatch)  # a Deployment without ownership labels: the typed restart is denied, then falls back
    with db.session() as s:
        inc = s.get(Incident, 1)
        assert inc.status == "awaiting_operator" and inc.closed_at is None
        assert s.scalar(select(OperatorQuestion.reason_code)) == conflict
        assert not s.scalar(select(RemediationPlan.id))
        assert inc.status_reason  # the question text, as on the question branch
        # No fallback plan exists, so the incident keeps the denial's classification (review note).
        assert inc.handoff["handoff_classification"]["reason_code"] != "typed_plan_fallback"


@pytest.mark.parametrize("status,detail", [(409, {"code": "other_conflict"}), (500, {"code": "code_action_target_busy"}),
                                           (409, "not a dict")])
def test_fallback_other_http_errors_still_raise(offline_store, monkeypatch, status, detail):
    from fastapi import HTTPException

    def fail(*args, **kwargs):
        raise HTTPException(status, detail)

    monkeypatch.setattr(plans, "request", fail)
    with pytest.raises(HTTPException):
        start(monkeypatch)


def test_engine_failure_is_recorded_with_frames(offline_store):
    from fastapi import HTTPException
    from app.models import AuditLog

    with db.session() as s:
        s.add(Incident(id=7, fingerprint="eval/x", namespace="dev", workload="w", title="t", status="analyzing"))

    def deep():
        raise HTTPException(409, {"code": "code_action_target_busy", "message_ko": "secret-ish text"})
    try:
        deep()
    except HTTPException as exc:
        evalrun._record_engine_failure(7, exc)
    with db.session() as s:
        row = s.scalars(select(AuditLog).where(AuditLog.event == "evaluation_engine_failed")).one()
        assert row.incident_id == 7
        assert (row.detail["error"], row.detail["status_code"], row.detail["code"]) == (
            "HTTPException", 409, "code_action_target_busy")
        assert any(frame.endswith(":deep") for frame in row.detail["frames"])
        assert "secret-ish text" not in str(row.detail)


def test_engine_failure_record_never_masks_the_original(offline_store, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(db, "audit", broken)
    try:
        raise KeyError("original failure")
    except KeyError as exc:
        evalrun._record_engine_failure(9, exc)  # must return; the caller then settles the evaluation
