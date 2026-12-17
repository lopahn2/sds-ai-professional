"""Round-four regressions at the HTTP, collector and shared-worker boundaries."""
import json
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import event, select

from app import db, engine as E, evalrun, main, reinvestigation as RI, remediation_plans as RP, runlog
from app.commands import CommandService
from app.config import AppConfig, RoleModel, Settings
from app.models import (Incident, OperatorCommand, OperatorMessage, OperatorQuestion, RemediationPlan,
                        RoutingDecision, Setting, WorkflowRun)
from conftest import family1_kube
from test_evidence import fake_http
from test_p15_commands import MemoryKube, Planner as CommandPlanner, cm, operation
from test_remediation_plans import Planner
from test_rr_a1_execution import offline_store, prepared, seed, service_with_kube  # noqa: F401
from test_rr_a2_evidence import RAW_QUESTION, bundle, open_question, planner_input, seed_evidence, unsure
from test_rr_a2_reinvestigation import api_client, rows, setup_lane, wait_for_dispatch

pytestmark = pytest.mark.autonomy


@pytest.mark.parametrize(("body", "intent"), [
    ("Pod가 중단된 원인을 다시 조사해 주세요", "question_answer"),
    ("중단", "stop"),
    ("재조사를 중단해 주세요", "stop"),
    ("Pod가 중단된 원인을 다시 조사하지 마세요", "question_answer"),
    ("Pod가 중단된 시각은 14시입니다.", "question_answer"),
])
def test_bound_chat_distinguishes_reinvestigation_answer_and_stop(offline_store, monkeypatch, body, intent):
    service, qid, _, collect = setup_lane(monkeypatch, "ok")
    client = api_client(monkeypatch, service)
    response = client.post("/api/incidents/1803/messages", json={
        "body": body, "question_id": qid, "client_message_id": "bound-intent",
    })
    assert response.status_code == 202 and response.json()["intent"] == intent
    _, runs, questions = rows()
    assert runlog.control_state(1803) == ("stopping" if intent == "stop" else "running")
    assert collect.call_count == len(runs) == int(intent == "reinvestigate")
    assert questions[0].status == {
        "stop": "withdrawn", "reinvestigate": "answered", "note": "open", "question_answer": "answered",
    }[intent]


@pytest.mark.parametrize(("strategy", "level", "roles"), [
    ("fixed_group", "COMPLEX", {"k8s_log_analyst": ("gpt-6.2-sol", "xhigh")}),
    ("adaptive", "HIGH_RISK", {"evidence_curator": ("gpt-6.2-astra", "low"),
                               "safety_verifier": ("gpt-6-luna", "medium")}),
])
def test_evaluation_reinvestigation_sends_sealed_role_placement(offline_store, monkeypatch, strategy, level, roles):
    event.listen(db.engine(), "begin", lambda connection: connection.exec_driver_sql("BEGIN IMMEDIATE"))
    service, qid, _, collect = setup_lane(monkeypatch, "ok", level=level)
    sealed = service.cfg.model_copy(deep=True)
    for role, (model, effort) in roles.items():
        sealed.llm.roles[role] = RoleModel(model=model, effort=effort)
    with db.session() as session:
        inc = session.get(Incident, 1803)
        inc.evaluation_run_id = "sealed"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        original = session.scalar(select(WorkflowRun))
        original.snapshot = {**original.snapshot, "execution": {"config": sealed.model_dump(mode="json")}}
        session.add(RoutingDecision(incident_id=inc.id, level=level, workflow=E.R.WORKFLOW[level],
                                    decided_by="fixture", rationale="Original evaluation route", features={},
                                    policy=E.R.score_models(level, sealed)))
        session.add(Setting(key=evalrun.DRIVER_PREFIX + str(inc.id), value={"arm": {"strategy": strategy}}))
    service.claim_reinvestigation(1803, qid, "sealed-roles", "operator")
    assert service.tick_retries({1803}, "eval:sealed:driver") == 1
    wait_for_dispatch(service)
    observed = {}
    for call in service.provider.complete.call_args_list:
        role, _, _, model, effort, _ = call.args
        observed.setdefault(role, (model, effort))
    assert {role: observed[role] for role in roles} == roles
    collect.assert_called_once()


def test_real_collector_pod_list_failure_removes_pod_counts_from_planner_and_card(offline_store, monkeypatch):
    from app import evidence

    seed_evidence(None)
    with db.session() as session:
        session.get(Incident, 1).workload = "inventory"
    kube = family1_kube()
    monkeypatch.setattr(kube, "list_pods", Mock(side_effect=RuntimeError("synthetic Pod list failure")))
    monkeypatch.setattr(evidence.httpx, "get", fake_http())
    provider = Planner(unsure())
    cfg = AppConfig()
    engine = E.Engine(cfg, Settings(background=False), kube, provider, None)
    collect = Mock(wraps=evidence.collect)
    monkeypatch.setattr(E, "collect", collect)
    service = RP.PlanService(cfg, provider, None, engine)
    service.tick()
    collect.assert_called_once()
    with db.session() as session:
        stored, = RI.stored_collections(session, session.get(Incident, 1))
        assert set(stored.unobserved) & E.R.CRITICAL_SOURCES == {"pod_status"}
        assert stored.bundle.service["matching_pods"] == []
    context = planner_input(provider)
    e3 = next(item for item in context["evidence"]["items"] if item["ref"] == "E3_service")
    fields = json.loads(e3["content"])
    assert fields["selector"] and "ready_endpoints" in fields
    assert {"matching_pods", "pods_labeled_app_eq_service"}.isdisjoint(fields)
    assert context["router"]["features"]["ready_pods"] is None
    assert context["router"]["features"]["service_selector_matches_zero_pods"] is None
    card = open_question()
    assert "미관측 출처: pod_status" in card["missing_ko"]
    assert all("Pod" not in fact for fact in card["known_ko"])


def test_paused_automatic_round_does_not_block_another_approved_plan(offline_store, monkeypatch):
    service, qid, clock, _ = setup_lane(monkeypatch, "ok")
    other, kube = service_with_kube("first")
    seed()
    pid, _, digest, _ = prepared(other)
    assert other.approve(pid, digest, "operator")["status"] == "approved"
    other.engine = service.engine
    monkeypatch.setattr(other.engine, "verify_after_plan", Mock(return_value=True))
    with db.session() as session:
        question = session.get(OperatorQuestion, qid)
        question.retry_state, question.retry_at = "scheduled", clock[0]
    monkeypatch.setattr(runlog, "POLL_S", .01)
    paused = threading.Event()
    tick_done = threading.Event()
    errors = []

    def collect(*_args, **_kwargs):
        runlog.set_control(1803, "pause")
        return bundle()

    def observe_pause(iid, kind, summary, *args, **kwargs):
        if iid == 1803 and kind == "note" and summary.startswith("일시정지됨"):
            paused.set()
        return emit(iid, kind, summary, *args, **kwargs)

    def tick():
        try:
            other.tick()
        except Exception as exc:
            errors.append(exc)
        finally:
            tick_done.set()

    emit = runlog.emit
    monkeypatch.setattr(runlog, "emit", observe_pause)
    monkeypatch.setattr(E, "collect", collect)
    worker = threading.Thread(target=tick, daemon=True)
    worker.start()
    try:
        assert paused.wait(5), "automatic retry did not reach the pause gate"
        assert tick_done.wait(5), "paused retry held the shared plan worker"
        assert not errors and runlog.control_state(1803) == "paused"
        assert kube.calls == [("patch", True), ("patch", True), ("patch", False)]
        with db.session() as session:
            assert session.get(RemediationPlan, pid).status == "succeeded"
    finally:
        runlog.set_control(1803, "stop")
        worker.join(5)
        wait_for_dispatch(other)


@pytest.mark.parametrize("switch", ["self_loop_enabled", "plans_enabled", "safe_mode"])
def test_claimed_automatic_retry_rechecks_switches_before_start(offline_store, monkeypatch, switch):
    service, qid, clock, collect = setup_lane(monkeypatch, "ok")
    start = Mock()
    monkeypatch.setattr(service.engine, "reinvestigate", start)
    with db.session() as session:
        question = session.get(OperatorQuestion, qid)
        question.retry_state, question.retry_at = "scheduled", clock[0]
    assert service.tick_retries(None, service.owner) == 1
    wait_for_dispatch(service)
    start.assert_called_once_with(1803, "automatic", f"retry:{qid}")
    if switch == "safe_mode":
        monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "1")
    else:
        with db.session() as session:
            session.add(Setting(key=RP.SETTING, value={switch: False}))
    E.Engine.reinvestigate(service.engine, *start.call_args.args)
    inc, runs, questions = rows()
    assert inc.status == "awaiting_operator"
    assert runs[0].status == "interrupted"
    assert (questions[0].status, questions[0].retry_state) == ("open", "cancelled")
    collect.assert_not_called()
    service.provider.complete.assert_not_called()


@pytest.mark.parametrize("recover_by", ["initial_dispatch", "same_message", "worker_scan"])
def test_chat_command_is_planned_once_despite_lost_notification_or_dispatch(offline_store, monkeypatch, recover_by):
    seed(status="analyzing")
    planner, kube = CommandPlanner([operation()]), MemoryKube(cm())
    cfg = AppConfig()
    commands = CommandService(cfg, planner, kube)
    service = RP.PlanService(cfg, None, commands, None)
    monkeypatch.setitem(main.STATE, "commands", commands)
    client = api_client(monkeypatch, service)
    path = "/api/incidents/1/messages"
    payload = {"body": "ConfigMap 설정을 변경해 주세요", "client_message_id": "change-replay"}
    dropped = Mock()

    def fail_publish(iid, kind, status=None):
        if kind == "updated":
            with db.session() as session:
                assert session.scalar(select(OperatorCommand.id)) is not None
            raise RuntimeError("synthetic notification failure after commit")

    with monkeypatch.context() as patch:
        patch.setattr(main.broker, "publish", fail_publish)
        if recover_by != "initial_dispatch":
            patch.setattr(BackgroundTasks, "add_task", dropped)
        first = client.post(path, json=payload)
    assert first.status_code == 202 and first.json()["intent"] == "cluster_change"
    cid = first.json()["command_id"]
    if recover_by != "initial_dispatch":
        dropped.assert_called_once()
        assert commands.get(cid)["status"] == "planning" and not planner.prompts
    if recover_by == "worker_scan":
        service.tick()
        wait_for_dispatch(service)
        assert commands.get(cid)["status"] == "awaiting_confirmation"
    response = client.post(path, json=payload)
    assert response.status_code == 202
    assert response.json()["command_id"] == cid and response.json()["message_id"] == first.json()["message_id"]
    assert commands.get(cid)["status"] == "awaiting_confirmation"
    service.tick()
    wait_for_dispatch(service)
    if dropped.called:
        task, *args = dropped.call_args.args
        task(*args)
    with db.session() as session:
        assert list(session.scalars(select(OperatorCommand.id))) == [cid]
        assert list(session.scalars(select(OperatorMessage.id))) == [response.json()["message_id"]]
    assert len(planner.prompts) == 1 and kube.calls == [("patch", True)]


def test_server_fact_arrays_reach_question_card_and_event_while_legacy_text_stays_hidden(offline_store, monkeypatch):
    seed()
    known = "실패 단계: kubernetes (command_outcome_unknown)"
    missing = "시작된 변경의 결과를 확인하지 못했습니다."
    observed = "Deployment 준비 복제본 1/2개"
    service = RP.PlanService(AppConfig(), None, None, None)
    with db.session() as session:
        inc = session.get(Incident, 1)
        legacy = OperatorQuestion(incident_id=1, reason_code="no_confident_plan", status="open",
                                  question_ko=RP.question_text("no_confident_plan"),
                                  known_ko=[RAW_QUESTION], missing_ko=[RAW_QUESTION])
        session.add(legacy)
        session.flush()
        RP._event_locked(session, 1, "operator_question", RAW_QUESTION,
                         {"question_id": legacy.id, "reason_code": legacy.reason_code})
        wrapped_id = service._ask_locked(session, inc, None, "observation_needed", known=[observed]).id
        qid = RP._question_locked(session, inc, None, "rollback_incomplete", known=[known], missing=[missing])
    client = api_client(monkeypatch, None)
    cards = {q["id"]: q for q in RP.listing(1)["questions"]}
    card = cards[qid]
    assert card["known_ko"] == [known] and card["missing_ko"] == [missing]
    events = client.get("/api/incidents/1/events").json()["events"]
    assert cards[wrapped_id]["known_ko"] == [observed]
    assert events[-2]["detail"]["question"] == cards[wrapped_id]
    assert events[-1]["detail"]["question"] == card
    assert RAW_QUESTION not in str(events)
