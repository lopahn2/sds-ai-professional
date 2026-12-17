"""Round-ten regressions through the HTTP routes, worker dispatch and startup recovery."""
from datetime import datetime, timedelta, timezone

from fastapi import BackgroundTasks
import pytest
from sqlalchemy import func, select

from app import db, main, reinvestigation as RI, remediation_plans as RP, runlog, steering
from app.commands import CommandService
from app.models import (Action, AuditLog, IncidentEvent, OperatorCommand, OperatorMessage, OperatorQuestion,
                        RemediationPlan, RoutingDecision, Setting, WorkflowRun)
from test_remediation_plans import Commands
from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_reinvestigation import api_client, assert_no_writes, good_result, rows, setup_lane, wait_for_dispatch

pytestmark = pytest.mark.autonomy
PATH = "/api/incidents/1803"


@pytest.mark.parametrize("path", [
    "worker", "worker-automatic", "startup-claimed", "startup-collecting", "startup-after-settlement",
])
def test_stop_settles_lost_reinvestigation_dispatch(offline_store, monkeypatch, path):
    service, qid, clock, read = setup_lane(monkeypatch, "ok")
    client = api_client(monkeypatch, service)
    request = {"question_id": qid, "request_id": "lost-callback"}
    if path == "worker-automatic":
        with db.session() as s:
            q = s.get(OperatorQuestion, qid)
            q.retry_state, q.retry_at = "scheduled", clock[0]
        with monkeypatch.context() as missing_callback:
            missing_callback.setattr(service, "_dispatch_background", lambda *_: False)
            service.tick()
    elif path == "startup-collecting":
        def lose_started_callback(*_args):
            raise RuntimeError("lost callback after the collecting phase committed")

        with monkeypatch.context() as crash:
            crash.setattr(RI, "notify_update", lose_started_callback)
            with pytest.raises(RuntimeError, match="lost callback"):
                client.post(f"{PATH}/reinvestigate", json=request)
    else:
        with monkeypatch.context() as missing_callback:
            missing_callback.setattr(BackgroundTasks, "add_task", lambda *_: None)
            response = client.post(f"{PATH}/reinvestigate", json=request)
        assert response.status_code == 202
    _, (claimed,), (question,) = rows()
    expected_phase = "reinvestigation_collecting" if path == "startup-collecting" else "reinvestigation_claimed"
    assert claimed.phase == expected_phase and question.status == "reinvestigating"
    if path == "worker-automatic":
        assert question.retry_state == "claimed"

    with monkeypatch.context() as stop:
        if path.startswith("startup"):
            # Exercise recovery of a pending stop from before atomic claim settlement.
            stop.setattr(RI, "interrupt_unstarted_for_stop", lambda *_: None)
        assert client.post(f"{PATH}/control", json={"action": "stop"}).json() == {"state": "stopping"}
    inc, (run,), (question,) = rows()
    if path.startswith("startup"):
        assert (inc.status, run.status, question.status) == ("analyzing", "running", "reinvestigating")
    else:
        assert (inc.status, run.status, question.status) == ("handed_off", "interrupted", "withdrawn")
    with db.session() as s:
        s.add(Setting(key=RP.SETTING, value={"plans_enabled": False}))

    finalized = []
    finalize = runlog.finalize_stop

    def finalize_committed(iid):
        _, (run,), (question,) = rows()
        finalized.append((run.status, question.status, question.reason_code))
        return finalize(iid)

    monkeypatch.setattr(runlog, "finalize_stop", finalize_committed)
    if path.startswith("worker"):
        service.tick()
        wait_for_dispatch(service)
    elif path == "startup-after-settlement":
        with monkeypatch.context() as crash:
            def lose_finalizer(_iid):
                raise RuntimeError("lost finalizer after the committed interruption")

            crash.setattr(runlog, "finalize_stop", lose_finalizer)
            with pytest.raises(RuntimeError, match="lost finalizer"):
                service.engine.recover_on_startup()
    else:
        service.engine.recover_on_startup()
    service.engine.recover_on_startup()

    inc, (run,), (question,) = rows()
    assert finalized == ([("interrupted", "withdrawn", "stop")] if path.startswith("startup") else [])
    assert (inc.status, inc.status_reason) == ("handed_off", "stopped")
    assert (run.id, run.phase) == (claimed.id, "reinvestigation_interrupted")
    if path == "worker-automatic":
        assert question.retry_state == "cancelled"
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.incident_id == inc.id, AuditLog.event == "incident_stopped")) == 1
        assert s.scalar(select(func.count()).select_from(IncidentEvent).where(
            IncidentEvent.incident_id == inc.id, IncidentEvent.event == "handed_off")) == 1
        assert s.scalar(select(RemediationPlan)) is None
    events = client.get(f"{PATH}/events").json()["events"]
    assert sum(event["kind"] == "completed" and event["detail"]["outcome"] == "stopped" for event in events) == 1
    read.assert_not_called()
    service.provider.complete.assert_not_called()
    assert_no_writes(service)


@pytest.mark.parametrize("path", ["worker", "startup"])
def test_lost_dispatch_without_stop_reopens_question(offline_store, monkeypatch, path):
    service, qid, _, read = setup_lane(monkeypatch, "ok")
    client = api_client(monkeypatch, service)
    with monkeypatch.context() as missing_callback:
        missing_callback.setattr(BackgroundTasks, "add_task", lambda *_: None)
        response = client.post(f"{PATH}/reinvestigate", json={"question_id": qid, "request_id": "unstarted"})
    assert response.status_code == 202
    with db.session() as s:
        s.add(Setting(key=RP.SETTING, value={"plans_enabled": False}))

    if path == "worker":
        assert service.tick_retries(None, service.owner) == 1
        wait_for_dispatch(service)
    else:
        service.engine.recover_on_startup()

    inc, (run,), (question,) = rows()
    assert (inc.status, run.status, question.status, question.reason_code) == (
        "awaiting_operator", "interrupted", "open", "planner_failed")
    read.assert_not_called()
    assert_no_writes(service)


def test_control_stop_withdraws_scheduled_question_before_unbound_follow_up(offline_store, monkeypatch):
    service, qid, clock, read = setup_lane(monkeypatch, "ok")
    service.commands = commands = Commands()
    commands._dict = CommandService._dict
    monkeypatch.setitem(main.STATE, "commands", commands)
    with db.session() as s:
        q = s.get(OperatorQuestion, qid)
        q.retry_state, q.retry_at = "scheduled", clock[0] + timedelta(minutes=1)
    client = api_client(monkeypatch, service)
    before, = client.get(f"{PATH}/plans").json()["questions"]
    assert before["can_reinvestigate"] and before["retry_at"]

    finish = runlog._finish_stop_locked

    def finish_with_withdrawal(s, inc, actor):
        q = s.get(OperatorQuestion, qid)
        assert (q.status, q.reason_code, q.retry_state) == ("withdrawn", "stop", "cancelled")
        return finish(s, inc, actor)

    monkeypatch.setattr(runlog, "_finish_stop_locked", finish_with_withdrawal)
    response = client.post(f"{PATH}/control", json={"action": "stop"})
    assert response.status_code == 200 and response.json() == {"state": "stopping"}
    inc, (), (question,) = rows()
    assert (inc.status, question.status, question.retry_state) == ("handed_off", "withdrawn", "cancelled")
    after, = client.get(f"{PATH}/plans").json()["questions"]
    assert not after["can_reinvestigate"] and not after["can_supplement"] and after["retry_at"] is None
    assert after["reason_code"] == "stop"
    clock[0] += timedelta(minutes=2)
    assert service.tick_retries(None, service.owner) == 0
    read.assert_not_called()

    instruction = "Deployment를 재시작해 주세요"
    response = client.post(f"{PATH}/messages", json={"body": instruction, "client_message_id": "after-control-stop"})
    assert response.status_code == 202
    assert response.json()["applies"] == "command_confirmation_required"
    with db.session() as s:
        command, = s.scalars(select(OperatorCommand))
        assert (command.id, command.instruction, command.status) == (
            response.json()["command_id"], instruction, "awaiting_confirmation")
        assert command.message_id == response.json()["message_id"]
    assert commands.calls == [("plan", command.id)]


@pytest.mark.parametrize("state", ["settled", "executing", "indeterminate", "unknown", "inflight", "changed",
                                   "denied-before-execution", "denied-after-execution", "failed-legacy-executed"])
def test_reinvestigation_recovery_requires_settled_action_history(offline_store, monkeypatch, state):
    service, qid, clock, read = setup_lane(monkeypatch, "ok", healthy=True)
    monkeypatch.setattr(RI, "utcnow", lambda: datetime.now(timezone.utc))
    ats = clock[0] - timedelta(minutes=5)
    refused = {"denied-before-execution": "denied", "denied-after-execution": "denied", "failed-legacy-executed": "failed"}
    with db.session() as s:
        action = Action(incident_id=1803, type="rollout_restart", target="dev/Deployment/stock", policy_mode="approval",
                        status=refused.get(state, state if state in {"executing", "indeterminate"} else "succeeded"),
                        executed=state not in refused,
                        created_at=ats, updated_at=ats,
                        reason="Deployment lacks required managed ownership labels" if state in refused else None,
                        after_state={"reconciliation": {"write_outcome": "unknown"}} if state == "unknown" else {},
                        params={"compensation": {"inflight": 0}} if state == "inflight" else {})
        s.add(action)
        s.flush()
        if state in {"denied-after-execution", "failed-legacy-executed"}:
            # The executing transition and its audit are committed together by both executors.
            s.add(AuditLog(actor="engine", event="action_executing", incident_id=1803, ts=ats,
                           detail={"action_id": action.id, "type": "rollout_restart"}))
        if state == "denied-after-execution":
            # A later pre-request-stage denial audit on the same action must not settle an action that executed.
            s.add(AuditLog(actor="engine", event="action_denied", incident_id=1803, ts=ats + timedelta(seconds=1),
                           detail={"action_id": action.id, "stage": "pre_execution"}))
        elif state == "denied-before-execution":
            s.add(AuditLog(actor="engine", event="action_denied", incident_id=1803, ts=ats,
                           detail={"action_id": action.id, "stage": "proposal"}))

    if state == "changed":
        collect = read.side_effect

        def collect_with_change(*args, **kwargs):
            if read.call_count == 2:
                with db.session() as s:
                    s.get(Action, action.id).reason = "verification updated after the first observation"
            return collect(*args, **kwargs)

        read.side_effect = collect_with_change

    response = api_client(monkeypatch, service).post(f"{PATH}/reinvestigate", json={
        "question_id": qid, "request_id": "verify-history",
    })
    assert response.status_code == 202
    inc, (run,), (question, *questions) = rows()
    assert read.call_count == 2 and question.status == "answered"
    assert [phase["phase"] for phase in run.snapshot["observations"]] == ["reinvestigation", "reinvestigation_verify"]
    with db.session() as s:
        assert list(s.scalars(select(Action.id))) == [action.id]
        assert s.scalar(select(OperatorCommand)) is None
        plan = s.scalar(select(RemediationPlan))
        if state in {"settled", "denied-before-execution"}:
            assert inc.status in {"resolved", "recovery_review"} and inc.handoff["observed_recovery"]
            assert run.status == "succeeded" and plan is None and not questions
        else:
            assert not (inc.handoff or {}).get("observed_recovery")
            assert inc.status == "awaiting_operator" and plan is None
            followup, = questions
            expected = "reinvestigation_write_changed" if state == "changed" else "reinvestigation_write_unsettled"
            assert (followup.status, followup.reason_code) == ("open", expected)
    service.engine._propose_and_run.assert_not_called()
    service.engine._guard_new_change.assert_not_called()


@pytest.mark.parametrize(("intent", "message", "client_id"), [
    ("reroute", "COMPLEX 그룹으로 바꿔 주세요", "next-group"),
    ("reroute", "COMPLEX 그룹으로 바꿔 주세요", None),
    ("escalate", "상위 모델로 바꿔 주세요", "next-model"),
], ids=["reroute-identified", "reroute-legacy", "escalate"])
def test_ordinary_reinvestigation_defers_steering_and_finishes_recorded_group(offline_store, monkeypatch,
                                                                          intent, message, client_id):
    service, qid, _, read = setup_lane(monkeypatch, "ok", healthy=True, level="SIMPLE")
    client = api_client(monkeypatch, service)
    replies = []

    def complete(role, *_args):
        result = good_result()
        if role == "signal_analyst":
            replies.append(client.post(f"{PATH}/messages", json={"body": message, "client_message_id": client_id}))
        else:
            result.data["evidence"] = [{"ref": "E3_service", "quote": "svc-id", "supports": "service identity"}]
        return result

    service.provider.complete.side_effect = complete
    response = client.post(f"{PATH}/reinvestigate", json={"question_id": qid, "request_id": "recorded-group"})
    assert response.status_code == 202
    reply, = replies
    assert reply.status_code == 202
    queued = reply.json()
    assert queued["intent"] == intent and queued["applies"] == "next_ordinary_analysis"
    assert "다음 일반 분석" in queued["ack_ko"]
    if client_id is not None:
        assert client.post(f"{PATH}/messages", json={"body": message, "client_message_id": client_id}).json() == queued
    assert [call.args[0] for call in service.provider.complete.call_args_list] == ["signal_analyst", "result_verifier"]
    inc, (run,), (question,) = rows()
    assert inc.status in {"resolved", "recovery_review"} and inc.handoff["observed_recovery"]
    assert run.status == "succeeded" and question.status == "answered" and read.call_count == 2
    with db.session() as s:
        assert list(s.scalars(select(RoutingDecision.level))) == ["SIMPLE"]
        assert s.get(OperatorMessage, queued["message_id"]).applied_at is None
        assert s.scalar(select(RemediationPlan)) is None

    next_analysis = steering.take(1803, "signal_analyst", "SIMPLE")
    if intent == "reroute":
        assert next_analysis.reroute.level == "COMPLEX" and next_analysis.reroute.message_id == queued["message_id"]
    else:
        assert next_analysis.escalate_message_ids == [queued["message_id"]]
    assert_no_writes(service)
