"""Round-eight races and API contracts, exercised without a database listener."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app import db, engine as E, evalrun, main, reinvestigation as RI, remediation_plans as RP, runlog, steering
from app.commands import CommandService
from app.llm.base import LLMError, Usage
from app.llm.codex_pool import Account, CodexPoolProvider
from app.models import (Incident, OperatorCommand, OperatorMessage, OperatorQuestion, RemediationPlan, RoutingDecision,
                        Setting, WorkflowRun)
from test_remediation_plans import Commands
from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_reinvestigation import api_client, assert_no_writes, good_result, rows, setup_lane

pytestmark = pytest.mark.autonomy


@pytest.mark.parametrize("replacement_running", [False, True], ids=["open-replacement", "running-replacement"])
def test_stop_for_replaced_question_preserves_current_question_and_retry(offline_store, monkeypatch, replacement_running):
    service, old_id, clock, collect = setup_lane(monkeypatch, "ok")
    with db.session() as s:
        inc = s.get(Incident, 1803)
        current_id = RP._question_locked(s, inc, None, "analysis_quota")
        current = s.get(OperatorQuestion, current_id)
        current.retry_state, current.retry_at = "scheduled", clock[0] + timedelta(minutes=10)
    if replacement_running:
        service.claim_reinvestigation(1803, current_id, "current-round", "operator")

    client = api_client(monkeypatch, service)
    path = "/api/incidents/1803/messages"
    payload = {"client_message_id": "late-stop", "question_id": old_id, "body": "재조사 중단"}
    response = client.post(path, json=payload)
    assert response.status_code == 202
    result = response.json()
    assert result["intent"] == "note" and "질문이 바뀌어" in result["ack_ko"]
    assert client.post(path, json=payload).json() == result
    assert runlog.control_state(1803) == "running"
    assert not any(event["kind"] == "stopped" for event in runlog.events_since(1803))
    inc, runs, (previous, current) = rows()
    assert previous.status == "withdrawn"
    assert current.id == current_id and current.retry_at.replace(tzinfo=timezone.utc) == clock[0] + timedelta(minutes=10)
    if replacement_running:
        active, = runs
        assert active.status == "running" and active.snapshot["question_id"] == current_id
        assert inc.status == "analyzing" and current.status == "reinvestigating" and current.retry_state == "cancelled"
    else:
        assert not runs
        assert inc.status == "awaiting_operator" and current.status == "open" and current.retry_state == "scheduled"
    with db.session() as s:
        message, = s.scalars(select(OperatorMessage))
        assert message.body == payload["body"] and message.intent_detail["question_id"] == old_id
        assert message.applied_at is not None
    collect.assert_not_called()


@pytest.mark.parametrize("auth_failed", [True, False], ids=["mixed-auth-and-quota", "pure-quota"])
def test_initial_engine_planner_quota_uses_attempts_from_the_same_round(offline_store, monkeypatch, auth_failed):
    service, _, _, collect = setup_lane(monkeypatch, "ok")
    monkeypatch.setattr(RI, "utcnow", lambda: datetime.now(timezone.utc))
    with db.session() as s:
        s.add(Incident(id=2, namespace="dev", workload="stock", fingerprint="dev/stock-initial",
                       status="open", signal_reasons=["NoEndpoints"]))
    monkeypatch.setattr(E.R, "decide", lambda *_args, **_kwargs: E.R.Decision(
        "HIGH_RISK", E.R.WORKFLOW["HIGH_RISK"], {}, "Fixture selects the high-risk workflow", None, "fixture",
        policy=E.R.score_models("HIGH_RISK", service.cfg)))

    def complete(role, *_args):
        if role == "remediation_planner":
            error = LLMError("quota", "synthetic planner limit", usage=Usage(7, 1))
            error.reset_seconds = 300
            raise error
        result = good_result()
        result.data["evidence"] = [{"ref": "E3_service", "quote": "svc-id", "supports": "service identity"}]
        return result

    def primary_call(role, *args):
        if role == "evidence_curator" and auth_failed:
            raise LLMError("auth", "synthetic account login failure")
        return complete(role, *args)

    primary = Account("primary", Mock(complete=Mock(side_effect=primary_call)))
    spare = Account("spare", Mock(complete=Mock(side_effect=complete)))
    service.provider = service.engine.provider = CodexPoolProvider([primary, spare], clock=lambda: 0)

    service.engine.process(2)
    with db.session() as s:
        plan, = s.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == 2))
        assert plan.origin == "engine" and plan.status == "planning"
    spare.blocked_until = 300
    service.tick()

    with db.session() as s:
        run, = s.scalars(select(WorkflowRun).where(WorkflowRun.incident_id == 2))
        curator, verifier = run.snapshot["role_attempts"]
        assert [curator["role"], verifier["role"]] == ["evidence_curator", "safety_verifier"]
        assert curator["final_kind"] is None and verifier["final_kind"] is None
        assert [error["kind"] for error in curator["attempt_errors"]] == (
            ["account_auth_failed"] if auth_failed else [])
        planner, = run.snapshot["planner_attempts"]
        assert planner["final_kind"] == "quota"
        assert [error["kind"] for error in planner["attempt_errors"]] == ["account_limited", "quota"]
        question, = s.scalars(select(OperatorQuestion).where(OperatorQuestion.incident_id == 2))
        assert question.reason_code == ("planner_failed" if auth_failed else "planner_quota")
        assert question.retry_state == (None if auth_failed else "scheduled")
        assert (question.retry_at is None) is auth_failed
    collect.assert_called_once()


@pytest.mark.parametrize("text", ["상위 모델로 바꿔 주세요", "COMPLEX 그룹으로 바꿔 주세요"], ids=["escalate", "reroute"])
def test_evaluation_reinvestigation_keeps_queued_model_and_group_steering(offline_store, monkeypatch, text):
    service, qid, _, collect = setup_lane(monkeypatch, "ok", level="SIMPLE")
    vendor = "anthropic" if service.cfg.llm.provider in {"claude_cli", "anthropic_api"} else "openai"
    small, large = service.cfg.workflows.model_ladder[vendor][:2]
    role = {"model": small, "effort": "low"}
    assert steering.escalate_model(service.cfg, small, "low") == (large, "low")
    with db.session() as s:
        inc = s.get(Incident, 1803)
        inc.evaluation_run_id = "sealed"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        original = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == inc.id))
        original.snapshot = {**original.snapshot, "execution": {"config": service.cfg.model_dump(mode="json")}}
        s.add(Setting(key=evalrun.DRIVER_PREFIX + str(inc.id), value={"arm": {
            "strategy": "single", "roles": {"signal_analyst": role},
        }}))
    request_id = "fixed-arm"
    service.claim_reinvestigation(1803, qid, request_id, "operator")
    response = api_client(monkeypatch, service).post("/api/incidents/1803/messages", json={
        "body": text, "client_message_id": "queued-steering",
    })
    assert response.status_code == 202
    intent = steering.classify(text)["intent"]
    assert intent in {"escalate", "reroute"} and response.json()["intent"] == intent

    service.engine.reinvestigate(1803, "operator", request_id)

    service.provider.complete.assert_called_once()
    called_role, _, _, model, effort, _ = service.provider.complete.call_args.args
    assert (called_role, model, effort) == ("signal_analyst", small, "low")
    with db.session() as s:
        message = s.get(OperatorMessage, response.json()["message_id"])
        decision, = s.scalars(select(RoutingDecision))
        assert decision.level == "SIMPLE" and message.applied_at is None
    next_run = steering.take(1803, "signal_analyst", "SIMPLE")
    assert (next_run.escalate if intent == "escalate" else next_run.reroute.level == "COMPLEX")
    collect.assert_called_once()
    assert_no_writes(service)


@pytest.mark.parametrize("blocked", [None, "authority", "unknown-write", "rollback-incomplete"])
def test_failure_analysis_question_card_and_endpoint_share_original_id(offline_store, monkeypatch, blocked):
    service, _, _, collect = setup_lane(monkeypatch, "ok")
    with db.session() as s:
        inc = s.get(Incident, 1803)
        plan = RP.request(s, inc, reason="fixture", origin="engine")
        plan.result = {"execution": {"kubernetes": {"status": "failed", "outcome": "not_sent"}}}
        reason = "rollback_incomplete" if blocked == "rollback-incomplete" else "failure_analysis_unavailable"
        if blocked == "authority":
            inc.handoff = {"handoff_classification": {"class": "authority_boundary"}}
        if blocked == "unknown-write":
            inc.handoff = {"handoff_classification": {"unknown_write": True}}
        qid = RP._question_locked(s, inc, plan, reason, status="failed")

    client = api_client(monkeypatch, service)
    questions = client.get("/api/incidents/1803/plans").json()["questions"]
    card, = (question for question in questions if question["status"] == "open")
    assert card["id"] == qid and card["can_reinvestigate"] is (blocked is None)
    response = client.post("/api/incidents/1803/reinvestigate", json={
        "question_id": card["id"], "request_id": "failure-analysis-button",
    })
    if blocked:
        assert response.status_code == 409 and response.json()["detail"] == "question_reinvestigation_unavailable"
        assert not rows()[1]
        collect.assert_not_called()
    else:
        assert response.status_code == 202 and response.json()["question_id"] == qid
        run, = rows()[1]
        assert run.id == response.json()["run_id"] and run.snapshot["question_id"] == qid
        collect.assert_called_once()
    assert_no_writes(service)


def test_messages_accept_full_length_follow_up_and_keep_bound_drafts_as_notes(offline_store, monkeypatch):
    service, qid, _, _ = setup_lane(monkeypatch, "ok")
    service.commands = commands = Commands()
    commands._dict = CommandService._dict
    monkeypatch.setitem(main.STATE, "commands", commands)
    client = api_client(monkeypatch, service)
    path = "/api/incidents/1803/messages"
    instruction = "후속 작업을 검토해 주세요. " + "가" * (8000 - len("후속 작업을 검토해 주세요. "))
    bound = {"body": instruction, "question_id": qid, "client_message_id": "bound-draft"}
    assert client.post(path, json=bound).status_code == 422
    with db.session() as s:
        s.get(OperatorQuestion, qid).status = "answered"
        s.get(Incident, 1803).status = "resolved"

    stale = client.post(path, json=bound)
    assert stale.status_code == 202 and stale.json()["intent"] == "note"
    assert "질문이 바뀌어" in stale.json()["ack_ko"]
    payload = {"body": instruction, "client_message_id": "fresh-follow-up"}
    assert client.post(path, json={**payload, "body": instruction + "나"}).status_code == 422
    response = client.post(path, json=payload)
    assert response.status_code == 202
    result = response.json()
    assert result["intent"] == "cluster_change" and result["applies"] == "command_confirmation_required"
    with db.session() as s:
        command, = s.scalars(select(OperatorCommand))
        assert command.id == result["command_id"] and command.instruction == instruction
        assert command.status == "awaiting_confirmation" and command.message_id == result["message_id"]
        note = s.get(OperatorMessage, stale.json()["message_id"])
        assert note.body == instruction and note.intent_detail["question_id"] == qid and note.applied_at is not None
    assert commands.calls == [("plan", result["command_id"])]
