"""Round-eleven worker and recovery-proof regressions through the HTTP routes."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import select

from app import db, reinvestigation as RI, remediation_plans as RP
from app.models import Action, AuditLog, IncidentEvent, OperatorCommand, OperatorQuestion, RemediationPlan, Setting
from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_reinvestigation import api_client, assert_no_writes, rows, setup_lane, wait_for_dispatch

pytestmark = pytest.mark.autonomy
PATH = "/api/incidents/1803"


@pytest.mark.parametrize("trigger", ["button", "automatic", "chat-stop"])
def test_disabled_worker_tick_leaves_lost_claim_handed_off_once(offline_store, monkeypatch, trigger):
    service, qid, clock, read = setup_lane(monkeypatch, "ok")
    client = api_client(monkeypatch, service)
    with monkeypatch.context() as lose_dispatch:
        if trigger == "automatic":
            with db.session() as s:
                q = s.get(OperatorQuestion, qid)
                q.retry_at, q.retry_state = clock[0], "scheduled"
            lose_dispatch.setattr(service, "_dispatch_background", lambda *_: False)
            service.tick()
        else:
            lose_dispatch.setattr(BackgroundTasks, "add_task", lambda *_: None)
            response = client.post(f"{PATH}/reinvestigate", json={"question_id": qid, "request_id": "lost"})
            assert response.status_code == 202
    inc, (claim,), (question,) = rows()
    assert (inc.status, claim.phase, question.status) == ("analyzing", "reinvestigation_claimed", "reinvestigating")
    with db.session() as s:
        s.add(Setting(key=RP.SETTING, value={"plans_enabled": False}))
    assert not RP.flags()["plans_enabled"]

    if trigger == "chat-stop":
        response = client.post(f"{PATH}/messages", json={"body": "재조사 중단", "question_id": qid,
                                                         "client_message_id": "stop-lost-claim"})
        assert response.status_code == 202 and response.json()["intent"] == "stop"
    else:
        response = client.post(f"{PATH}/control", json={"action": "stop"})
        assert response.status_code == 200 and response.json() == {"state": "stopping"}
    for _ in range(2):
        service.tick()
        wait_for_dispatch(service)

    inc, (run,), (question,) = rows()
    assert (inc.status, inc.status_reason) == ("handed_off", "stopped")
    assert (run.id, run.status, run.phase) == (claim.id, "interrupted", "reinvestigation_interrupted")
    assert (question.id, question.status, question.reason_code) == (qid, "withdrawn", "stop")
    if trigger == "automatic":
        assert question.retry_state == "cancelled"
    with db.session() as s:
        assert len(list(s.scalars(select(AuditLog.id).where(AuditLog.event == "incident_stopped")))) == 1
        assert len(list(s.scalars(select(IncidentEvent.id).where(IncidentEvent.event == "handed_off")))) == 1
        assert s.scalar(select(RemediationPlan)) is None
    events = client.get(f"{PATH}/events").json()["events"]
    assert sum(event["kind"] == "completed" and event["detail"]["outcome"] == "stopped" for event in events) == 1
    read.assert_not_called()
    service.provider.complete.assert_not_called()
    assert_no_writes(service)


def observe_again(client, qid, read, monkeypatch):
    # The recovery collector uses wall-clock timestamps. Question freshness uses the same clock here.
    monkeypatch.setattr(RI, "utcnow", lambda: datetime.now(timezone.utc))
    response = client.post(f"{PATH}/reinvestigate", json={"question_id": qid, "request_id": "verify-write-history"})
    assert response.status_code == 202
    inc, (run,), (answered, *questions) = rows()
    assert answered.id == qid and answered.status == "answered"
    assert read.call_count == 2
    observations = run.snapshot["observations"]
    assert [o["phase"] for o in observations] == ["reinvestigation", "reinvestigation_verify"]
    return inc, questions


def assert_write_question(client, inc, questions, code):
    question, = questions
    assert inc.status == "awaiting_operator" and not (inc.handoff or {}).get("observed_recovery")
    assert (question.status, question.reason_code) == ("open", code)
    text = RP.question_text(code)
    assert text == question.question_ko == inc.status_reason
    card = next(q for q in client.get(f"{PATH}/plans").json()["questions"] if q["id"] == question.id)
    assert card["question_ko"] == text and not card["can_supplement"] and card["retry_at"] is None
    assert card["can_reinvestigate"] == (code == "reinvestigation_write_changed")
    events = client.get(f"{PATH}/events").json()["events"]
    event, = (event for event in events if event["kind"] == "operator_question")
    assert event["detail"]["question_id"] == question.id
    with db.session() as s:
        assert s.scalar(select(RemediationPlan).where(RemediationPlan.origin == "reinvestigate")) is None
        assert s.scalar(select(AuditLog).where(AuditLog.event == "observed_recovery")) is None


@pytest.mark.parametrize(("status", "marker"), [("failed", None), ("denied", None), ("failed", "verified"),
                                                   ("denied", "not_sent")],
                         ids=["lost-controller-response", "unmarked-denial", "verified", "not-sent"])
def test_historical_failed_or_denied_action_requires_explicit_outcome(offline_store, monkeypatch, status, marker):
    service, qid, clock, read = setup_lane(monkeypatch, "ok", healthy=True)
    prior = clock[0] - timedelta(minutes=3)
    with db.session() as s:
        s.add(Action(incident_id=1803, type="rollout_undo", target="dev/Deployment/stock", policy_mode="approval",
                     status=status, executed=False, reason="TimeoutError: rollback controller response lost" if not marker else None,
                     after_state={"write_outcome": marker} if marker else None, created_at=prior, updated_at=prior))

    client = api_client(monkeypatch, service)
    inc, questions = observe_again(client, qid, read, monkeypatch)
    if marker is None:
        assert_write_question(client, inc, questions, "reinvestigation_write_unsettled")
        assert "결과가 확정되지 않아" in questions[0].question_ko
    else:
        assert not questions and inc.status in {"resolved", "recovery_review"} and inc.handoff["observed_recovery"]
    service.engine._propose_and_run.assert_not_called()


@pytest.mark.parametrize("change", ["command-created", "command-finished", "command-rolled-back", "plan-step-finished"])
def test_writes_recorded_between_healthy_observations_block_recovery(offline_store, monkeypatch, change):
    service, qid, clock, read = setup_lane(monkeypatch, "ok", healthy=True)
    prior = clock[0] - timedelta(minutes=3)
    finished_plan = change == "plan-step-finished"
    if change != "command-created":
        with db.session() as s:
            if finished_plan:
                row = RemediationPlan(incident_id=1803, origin="engine", status="executing",
                                      created_at=prior, updated_at=prior)
            else:
                row = OperatorCommand(incident_id=1803, actor="operator", instruction="Change stock Deployment",
                                      status="succeeded" if change == "command-rolled-back" else "executing",
                                      created_at=prior, updated_at=prior)
            s.add(row)
    collect = read.side_effect

    def collect_after_write(*args, **kwargs):
        if read.call_count == 2:
            with db.session() as s:
                if change == "command-created":
                    s.add(OperatorCommand(incident_id=1803, actor="operator", instruction="Change stock Deployment",
                                          status="succeeded", result={"operations": [{"verified": True}]}))
                elif finished_plan:
                    saved = s.get(RemediationPlan, row.id)
                    saved.status = "succeeded"
                    saved.result = {"execution": {"dependency": [{"step": "sql_config", "outcome": "applied"}]}}
                else:
                    saved = s.get(OperatorCommand, row.id)
                    saved.status = "rolled_back" if change == "command-rolled-back" else "succeeded"
                    saved.result = {"inflight": None, "operations": [{"verified": True}]}
                    if change == "command-rolled-back":
                        saved.rollback = {"inflight": None, "verified": True}
        return collect(*args, **kwargs)

    read.side_effect = collect_after_write
    client = api_client(monkeypatch, service)
    inc, questions = observe_again(client, qid, read, monkeypatch)
    assert_write_question(client, inc, questions, "reinvestigation_write_changed")
    assert "재조사 관측 중 변경" in questions[0].question_ko
    service.engine._propose_and_run.assert_not_called()


@pytest.mark.parametrize(("receipt", "healthy"), [
    ("result", True), ("rollback", True), ("settled", True), ("restart", True),
    ("result", False), ("rollback", False), ("restart", False),
])
def test_failed_command_with_inflight_receipt_blocks_recovery(offline_store, monkeypatch, receipt, healthy):
    service, qid, clock, read = setup_lane(monkeypatch, "ok", healthy=healthy)
    prior = clock[0] - timedelta(minutes=3)
    with db.session() as s:
        s.add(OperatorCommand(incident_id=1803, actor="operator", instruction="Change stock Deployment",
                              status="failed" if receipt != "settled" else "succeeded",
                              result={"inflight": 0 if receipt == "result" else None},
                              rollback={"inflight": 0 if receipt == "rollback" else None},
                              error="process_restarted_outcome_requires_inspection" if receipt == "restart" else None,
                              created_at=prior, updated_at=prior))
    client = api_client(monkeypatch, service)
    if healthy:
        inc, questions = observe_again(client, qid, read, monkeypatch)
    else:
        response = client.post(f"{PATH}/reinvestigate", json={"question_id": qid, "request_id": "persistent-fault"})
        assert response.status_code == 202
        inc, _, (_, *questions) = rows()
        read.assert_called_once()
    if receipt == "settled":
        assert not questions and inc.status in {"resolved", "recovery_review"} and inc.handoff["observed_recovery"]
    else:
        assert_write_question(client, inc, questions, "reinvestigation_write_unsettled")
    service.engine._propose_and_run.assert_not_called()
