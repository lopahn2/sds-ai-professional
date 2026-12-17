"""Round-nine chat, fixed-arm recovery, and stop-at-start regressions."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import db, evalrun, main, reinvestigation as RI, remediation_plans as RP, runlog, steering
from app.commands import CommandService
from app.models import Incident, OperatorCommand, OperatorMessage, OperatorQuestion, RemediationPlan, Setting, WorkflowRun
from test_remediation_plans import Commands
from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_reinvestigation import api_client, assert_no_writes, rows, setup_lane

pytestmark = pytest.mark.autonomy


@pytest.mark.parametrize("client_id", ["follow-up", None], ids=["identified", "legacy"])
def test_finished_chat_with_stop_inside_follow_up_queues_only_unbound_command(offline_store, monkeypatch, client_id):
    service, qid, _, _ = setup_lane(monkeypatch, "ok")
    service.commands = commands = Commands()
    commands._dict = CommandService._dict
    monkeypatch.setitem(main.STATE, "commands", commands)
    with db.session() as s:
        s.get(Incident, 1803).status = "resolved"
        s.get(OperatorQuestion, qid).status = "answered"
    client = api_client(monkeypatch, service)
    path = "/api/incidents/1803/messages"
    instruction = "중단된 Deployment를 재시작해 주세요"
    note = client.post(path, json={"body": instruction, "question_id": qid, "client_message_id": "old-draft"})
    assert note.status_code == 202 and note.json()["intent"] == "note"
    assert "질문이 바뀌어" in note.json()["ack_ko"]
    stop = client.post(path, json={"body": "중단해 주세요", "client_message_id": "whole-stop"})
    assert stop.status_code == 202 and stop.json()["intent"] == "note"

    payload = {"body": instruction, "client_message_id": client_id}
    response = client.post(path, json=payload)
    assert response.status_code == 202
    result = response.json()
    assert result["intent"] == "cluster_change" and result["applies"] == "command_confirmation_required"
    if client_id is not None:
        assert client.post(path, json=payload).json()["command_id"] == result["command_id"]
    with db.session() as s:
        command, = s.scalars(select(OperatorCommand))
        assert (command.id, command.status, command.instruction) == (result["command_id"], "awaiting_confirmation", instruction)
        assert command.message_id == result["message_id"]
        old_draft = s.get(OperatorMessage, note.json()["message_id"])
        assert old_draft.body == instruction and old_draft.intent_detail["question_id"] == qid
        assert old_draft.applied_at is not None
    assert commands.calls.count(("plan", result["command_id"])) == 1
    assert runlog.control_state(1803) == "running"


@pytest.mark.parametrize(("text", "blocker"), [
    ("상위 모델로 바꿔 주세요", None),
    ("COMPLEX 그룹으로 바꿔 주세요", None),
    ("상위 모델로 바꿔 주세요", "unapplied-change"),
    ("상위 모델로 바꿔 주세요", "pending-command"),
], ids=["escalate", "reroute", "unapplied-change", "pending-command"])
def test_fixed_arm_recovery_preserves_deferred_steering_and_checks_changes(offline_store, monkeypatch, text, blocker):
    service, qid, clock, read = setup_lane(monkeypatch, "ok", healthy=True, level="SIMPLE")
    monkeypatch.setattr(RI, "utcnow", lambda: datetime.now(timezone.utc))
    role = service.cfg.llm.roles["signal_analyst"].model_dump()
    with db.session() as s:
        inc = s.get(Incident, 1803)
        inc.evaluation_run_id = "sealed"
        inc.evaluation_deadline = clock[0] + timedelta(minutes=5)
        original = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == inc.id))
        original.snapshot = {**original.snapshot, "execution": {"config": service.cfg.model_dump(mode="json")}}
        s.add(Setting(key=evalrun.DRIVER_PREFIX + str(inc.id), value={"arm": {
            "strategy": "single", "roles": {"signal_analyst": role},
        }}))
    service.claim_reinvestigation(1803, qid, "fixed-arm", "operator")
    response = api_client(monkeypatch, service).post("/api/incidents/1803/messages", json={
        "body": text, "client_message_id": "next-round-steering",
    })
    assert response.status_code == 202 and response.json()["intent"] in {"escalate", "reroute"}
    with db.session() as s:
        if blocker == "unapplied-change":
            s.add(OperatorMessage(incident_id=1803, body="Deployment를 재시작해 주세요", intent="cluster_change"))
        elif blocker == "pending-command":
            s.add(OperatorCommand(incident_id=1803, instruction="Deployment를 재시작해 주세요",
                                  actor="operator", status="awaiting_confirmation"))

    service.engine.reinvestigate(1803, "operator", "fixed-arm")

    assert read.call_count == 2
    inc, (run,), (question,) = rows()
    assert run.status == "succeeded" and question.status == "answered"
    with db.session() as s:
        assert s.get(OperatorMessage, response.json()["message_id"]).applied_at is None
        plan = s.scalar(select(RemediationPlan))
        if blocker:
            assert inc.status == "awaiting_operator" and not (inc.handoff or {}).get("observed_recovery")
            assert plan.origin == "reinvestigate" and plan.status == "planning"
        else:
            assert inc.status in {"resolved", "recovery_review"} and inc.handoff["observed_recovery"]
            assert plan is None
    if blocker is None:
        next_run = steering.take(1803, "signal_analyst", "SIMPLE")
        assert next_run.escalate if response.json()["intent"] == "escalate" else next_run.reroute.level == "COMPLEX"
        assert_no_writes(service)


@pytest.mark.parametrize("blocker", ["evaluation-deadline", "plans-disabled", "safe-mode", "automatic-disabled"])
def test_stop_between_claim_and_refused_start_finishes_handoff(offline_store, monkeypatch, blocker):
    service, qid, clock, read = setup_lane(monkeypatch, "ok")
    trigger = "automatic" if blocker == "automatic-disabled" else "operator"
    with db.session() as s:
        inc = s.get(Incident, 1803)
        if blocker == "evaluation-deadline":
            inc.evaluation_run_id = "deadline-test"
            inc.evaluation_deadline = clock[0] + timedelta(minutes=5)
        claim = service._claim_reinvestigation_locked(s, inc, qid, "claimed", "operator", trigger)
    client = api_client(monkeypatch, service)
    # Emulate a pending stop recorded before stop itself could interrupt an unstarted claim.
    with monkeypatch.context() as legacy_stop:
        legacy_stop.setattr(RI, "interrupt_unstarted_for_stop", lambda *_: None)
        response = client.post("/api/incidents/1803/control", json={"action": "stop"})
    assert response.status_code == 200 and response.json() == {"state": "stopping"}
    inc, (run,), (question,) = rows()
    assert (inc.status, run.status, question.status) == ("analyzing", "running", "reinvestigating")
    with db.session() as s:
        if blocker == "evaluation-deadline":
            s.get(Incident, 1803).evaluation_deadline = clock[0] - timedelta(seconds=1)
        elif blocker == "safe-mode":
            monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "1")
        else:
            setting = "self_loop_enabled" if trigger == "automatic" else "plans_enabled"
            s.add(Setting(key=RP.SETTING, value={setting: False}))

    finalized = []
    finalize_stop = runlog.finalize_stop

    def check_committed_settlement(iid):
        _, (run,), (question,) = rows()
        finalized.append((run.status, question.status))
        return finalize_stop(iid)

    monkeypatch.setattr(runlog, "finalize_stop", check_committed_settlement)
    service.engine.reinvestigate(1803, trigger, "claimed")
    service.engine.reinvestigate(1803, trigger, "claimed")

    assert finalized == [("interrupted", "withdrawn")]
    inc, (run,), (question,) = rows()
    assert inc.status == "handed_off" and inc.status_reason == "stopped"
    assert (run.id, run.status, run.phase) == (claim["run_id"], "interrupted", "reinvestigation_interrupted")
    assert question.id == qid and question.status == "withdrawn"
    if trigger == "automatic":
        assert question.retry_state == "cancelled"
    events = client.get("/api/incidents/1803/events").json()["events"]
    assert sum(event["kind"] == "completed" and event["detail"]["outcome"] == "stopped" for event in events) == 1
    with db.session() as s:
        assert s.scalar(select(RemediationPlan)) is None
    read.assert_not_called()
    service.provider.complete.assert_not_called()
    assert_no_writes(service)
