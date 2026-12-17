"""Exercise question claims in independent PostgreSQL transactions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event
from unittest.mock import Mock

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import event, select

from app import db, remediation_plans as RP
from app.models import OperatorMessage, OperatorQuestion
from app.router import CRITICAL_SOURCES
from conftest import needs_db
from test_rr_a2_evidence import bundle
from test_rr_a2_reinvestigation import api_client, rows, setup_lane, wait_for_dispatch

pytestmark = [pytest.mark.autonomy, needs_db]


@contextmanager
def race_on_open_question(qid, event_name, at_claim):
    barrier = Barrier(2, timeout=5)
    participants = []
    engine = db.engine()

    def synchronize(conn, _cursor, statement, _params, _context, _executemany):
        if not at_claim(statement):
            return
        connection = conn.connection.driver_connection
        with connection.cursor() as probe:
            probe.execute("SELECT status FROM operator_questions WHERE id = %s", (qid,))
            assert probe.fetchone() == ("open",)
        participants.append(connection.info.backend_pid)
        barrier.wait()

    event.listen(engine, event_name, synchronize)
    try:
        yield
    finally:
        event.remove(engine, event_name, synchronize)
    assert len(participants) == len(set(participants)) == 2


def test_duplicate_positive_chat_and_button_collect_once(db_url, monkeypatch):
    service, qid, _, collect = setup_lane(monkeypatch, "ok")
    collect.side_effect = None
    collect.return_value = bundle(failed=CRITICAL_SOURCES)
    chat_path = "/api/incidents/1803/messages"
    chat_payload = {"client_message_id": "investigate-once", "question_id": qid, "body": "재조사해 주세요."}
    button_path = "/api/incidents/1803/reinvestigate"
    button_payload = {"question_id": qid, "request_id": "button-race"}
    chat_client = api_client(monkeypatch, service)
    button_client = api_client(monkeypatch, service)
    dispatch = Mock()
    monkeypatch.setattr(BackgroundTasks, "add_task", dispatch)

    # Both request transactions see the original open question before taking the target lock.
    with race_on_open_question(qid, "before_cursor_execute", lambda sql: "pg_advisory_xact_lock" in sql):
        with ThreadPoolExecutor(max_workers=2) as workers:
            chat = workers.submit(chat_client.post, chat_path, json=chat_payload)
            button = workers.submit(button_client.post, button_path, json=button_payload)
            chat_response, button_response = chat.result(timeout=10), button.result(timeout=10)

    assert chat_response.status_code == 202
    chat_result = chat_response.json()
    if button_response.status_code == 202:
        assert chat_result["intent"] == "note"
        run_id = button_response.json()["run_id"]
    else:
        assert button_response.status_code == 409 and button_response.json()["detail"] == "question_not_open"
        assert chat_result["intent"] == "reinvestigate"
        run_id = chat_result["run_id"]
    assert chat_client.post(chat_path, json=chat_payload).json() == chat_result
    _, (claimed,), (question,) = rows()
    assert (claimed.id, claimed.phase, question.status) == (run_id, "reinvestigation_claimed", "reinvestigating")
    collect.assert_not_called()
    dispatch.assert_called_once()
    task, *args = dispatch.call_args.args
    task(*args)

    _, runs, questions = rows()
    assert [run.id for run in runs] == [run_id]
    original, successor = questions
    assert (original.id, original.status, original.reason_code) == (qid, "answered", "planner_failed")
    assert (successor.status, successor.reason_code) == ("open", "observation_failed")
    collect.assert_called_once()
    with db.session() as session:
        message, = session.scalars(select(OperatorMessage))
        assert message.id == chat_result["message_id"] and message.applied_at is not None


def test_concurrent_retry_workers_claim_one_run_and_collect_once(db_url, monkeypatch):
    service, qid, clock, collect = setup_lane(monkeypatch, "ok")
    second = RP.PlanService(service.cfg, service.provider, None, service.engine)
    allow_collection = Event()

    def read_after_claims(*_args, **_kwargs):
        assert allow_collection.wait(timeout=10)
        return bundle(failed=CRITICAL_SOURCES)

    collect.side_effect = read_after_claims
    with db.session() as session:
        q = session.get(OperatorQuestion, qid)
        q.retry_at, q.retry_state = clock[0], "scheduled"

    def due_scan(sql):
        return "operator_questions.retry_at <=" in sql and "JOIN operator_questions" in sql

    # Both scans have selected the same due row before either can acquire a claim.
    try:
        with race_on_open_question(qid, "after_cursor_execute", due_scan):
            with ThreadPoolExecutor(max_workers=2) as workers:
                first_claim = workers.submit(service.tick_retries, {1803}, service.owner)
                second_claim = workers.submit(second.tick_retries, {1803}, second.owner)
                assert sorted([first_claim.result(timeout=10), second_claim.result(timeout=10)]) == [0, 1]
        _, (claimed,), (question,) = rows()
        assert claimed.id == question.retry_run_id and question.retry_state == "claimed"
    finally:
        allow_collection.set()
        wait_for_dispatch(service)
        wait_for_dispatch(second)

    _, (run,), (question, next_question) = rows()
    assert run.snapshot["trigger"] == "automatic" and run.snapshot["question_id"] == qid
    assert (question.id, question.status, question.retry_state, question.retry_run_id) == (qid, "answered", "done", run.id)
    assert next_question.status == "open" and next_question.reason_code == "observation_failed"
    collect.assert_called_once()
