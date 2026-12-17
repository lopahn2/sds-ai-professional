"""Round-three regressions for durable claims, question privacy and evidence bounds."""
import json
from unittest.mock import Mock

from fastapi import BackgroundTasks
import pytest
from sqlalchemy import Column, MetaData, String, Table, event, select
from sqlalchemy.orm.attributes import flag_modified

from app import db, main, reinvestigation as RI, remediation_plans as RP
from app.llm.base import LLMError
from app.models import AgentRun, Citation, Incident, OperatorMessage, RagChunk, RemediationPlan, RunControl, WorkflowRun
from app.router import CRITICAL_SOURCES
from conftest import needs_db
from test_remediation_plans import Planner
from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_evidence import RAW_QUESTION, bundle, make_service, needs, seed_evidence, unsure
from test_rr_a2_reinvestigation import api_client, good_result, rows, setup_lane, wait_for_dispatch

pytestmark = pytest.mark.autonomy


@pytest.mark.parametrize("in_progress", [False, True], ids=["open", "reinvestigating"])
@pytest.mark.parametrize("body", ["중단해 주세요.", "그만", "stop", "조사 중단", "멈춰"])
def test_bound_chat_stop_is_atomic_and_idempotent(offline_store, monkeypatch, in_progress, body):
    service, qid, _, read = setup_lane(monkeypatch, "ok")
    if in_progress:
        service.claim_reinvestigation(1803, qid, "pending", "operator")
    client = api_client(monkeypatch, service)
    path = "/api/incidents/1803/messages"
    payload = {"client_message_id": "same-stop", "question_id": qid, "body": body}

    def fail_commit(session):
        assert session.get(RunControl, 1803).state == "stopping"
        assert session.scalar(select(OperatorMessage)).intent == "stop"
        raise RuntimeError("synthetic failure before commit")

    event.listen(db._Session, "before_commit", fail_commit, once=True)
    try:
        with pytest.raises(RuntimeError, match="synthetic failure before commit"):
            main.post_message(1803, main.MessageIn(**payload), BackgroundTasks(), user="operator")
    finally:
        event.remove(db._Session, "before_commit", fail_commit)
    with db.session() as session:
        assert session.get(RunControl, 1803) is None
        assert session.scalar(select(OperatorMessage)) is None

    result = client.post(path, json=payload)
    duplicate = client.post(path, json=payload)
    assert result.status_code == duplicate.status_code == 202
    assert result.json() == duplicate.json() and result.json()["intent"] == "stop"
    if in_progress:
        service.tick()
        wait_for_dispatch(service)
    inc, runs, questions = rows()
    assert inc.status == "handed_off" and len(runs) == int(in_progress)
    assert all(run.status == "interrupted" for run in runs)
    assert all(q.status == "withdrawn" and q.answer is None for q in questions)
    with db.session() as session:
        assert session.get(RunControl, 1803).state == "stopping"
        message, = session.scalars(select(OperatorMessage)).all()
        assert message.id == result.json()["message_id"] and message.applied_at is not None
        assert session.scalar(select(RemediationPlan.id)) is None
    events = client.get("/api/incidents/1803/events").json()["events"]
    assert sum(row["kind"] == "stopped" for row in events) == 1
    read.assert_not_called()


def test_worker_dispatches_original_chat_claim_after_publish_failure(offline_store, monkeypatch):
    service, qid, _, read = setup_lane(monkeypatch, "ok")
    client = api_client(monkeypatch, service)
    add_task = Mock()  # Model a response whose registered background task was never delivered.
    monkeypatch.setattr(BackgroundTasks, "add_task", add_task)
    original_publish = main.broker.publish

    def fail_update(iid, kind, status=None):
        if kind == "updated" and status in {None, "analyzing"}:
            raise RuntimeError("synthetic notification failure")
        original_publish(iid, kind, status)

    monkeypatch.setattr(main.broker, "publish", fail_update)
    read.side_effect = None
    read.return_value = bundle(failed=CRITICAL_SOURCES)
    payload = {"client_message_id": "persisted", "question_id": qid, "body": "다시 조사해 주세요."}
    path = "/api/incidents/1803/messages"
    result = client.post(path, json=payload)
    assert result.status_code == 202 and result.json()["intent"] == "reinvestigate"
    run_id = result.json()["run_id"]
    add_task.assert_called_once_with(service.engine.reinvestigate, 1803, "operator", "chat:persisted")
    _, runs, _ = rows()
    assert [(run.id, run.phase) for run in runs] == [(run_id, "reinvestigation_claimed")]
    assert client.post(path, json=payload).json() == result.json()
    read.assert_not_called()

    service.tick()
    wait_for_dispatch(service)
    inc, runs, questions = rows()
    assert inc.status == "awaiting_operator"
    assert [run.id for run in runs] == [run_id]
    assert [(q.status, q.reason_code) for q in questions] == [("answered", "planner_failed"), ("open", "observation_failed")]
    read.assert_called_once()

    service.tick()
    wait_for_dispatch(service)
    task, *args = add_task.call_args.args
    task(*args)
    read.assert_called_once()


def assert_evidence_round_trip(monkeypatch, *, reorder=False):
    current = bundle(selector="preserved")
    current.service.update(aa='\\"\n' * 450, ports=[{"name": "http", "port": 80}], status="observed")
    seed_evidence(None)
    service, _ = make_service(monkeypatch, Planner(unsure()), current)
    fresh = service.engine.fresh_evidence(1)
    with db.session() as session:
        if reorder:
            # Match JSONB's short-key-first order even when running the offline SQLite fixture.
            run = session.scalar(select(WorkflowRun))
            frozen = run.snapshot["observations"][0]["collection"]
            frozen["service"] = dict(sorted(frozen["service"].items(), key=lambda pair: (len(pair[0]), pair[0])))
            flag_modified(run, "snapshot")
            session.flush()
        stored, = RI.stored_collections(session, session.get(Incident, 1))
    fresh_view, stored_view = fresh.context(), stored.context()
    assert stored_view == fresh_view and fresh_view["bundle_ref"] == fresh.ref
    for past in (False, True):
        context = stored.context(past=past)
        assert context["bundle_ref"] == fresh.ref and context["provenance"] == ("past" if past else "current")
        item = next(item for item in context["items"] if item["ref"] == "E3_service")
        content = json.loads(item["content"])
        assert len(item["content"]) <= 800 and item["source"] == "service"
        assert content["selector"] == {"app": "preserved"}
        assert content["ports"] == [{"name": "http", "port": 80}] and content["status"] == "observed"


def test_evidence_field_cap_survives_json_key_reordering(offline_store, monkeypatch):
    assert_evidence_round_trip(monkeypatch, reorder=True)


@needs_db
def test_evidence_fields_and_ref_survive_postgres_jsonb_round_trip(db_url, monkeypatch):
    assert_evidence_round_trip(monkeypatch)


def test_incident_detail_and_new_planner_run_exclude_model_question_text(offline_store, monkeypatch):
    # The detail API joins citation tables even for the uncited synthetic planner run.
    Table(RagChunk.__tablename__, MetaData(), *(Column(c.name, String) for c in RagChunk.__table__.columns)).create(db._engine)
    Citation.__table__.create(db._engine)
    seed_evidence(bundle())
    missing = "모델이 작성한 추가 질문입니다."
    new_question = "외부 작업 승인 여부를 알려 주세요."
    legacy_output = {"summary_ko": "기존 계획", "question_ko": RAW_QUESTION, "missing_ko": [missing]}
    with db.session() as session:
        session.add(AgentRun(incident_id=1, role="remediation_planner", provider="fixture", model="fixture",
                             status="succeeded", output=legacy_output, estimated_cost_usd=0, duration_ms=3))
    service, _ = make_service(monkeypatch, Planner(unsure(question_ko=needs("decision", new_question),
                                                        missing_ko=[needs("external_fact", missing)])), bundle())
    service.tick()
    question = RP.listing(1)["questions"][-1]
    with db.session() as session:
        session.get(Incident, 1).status_reason = RAW_QUESTION
    client = api_client(monkeypatch, service)
    detail = client.get("/api/incidents/1").json()
    legacy, new = detail["agent_runs"]
    assert legacy["output"] == {"summary_ko": "기존 계획"} and new["output"]["confident"] is False
    assert all(text not in str(detail) for text in (RAW_QUESTION, new_question, missing))
    assert detail["incident"]["status_reason"] == question["question_ko"]
    with db.session() as session:
        saved_legacy, saved_new = session.scalars(select(AgentRun).order_by(AgentRun.id)).all()
        assert saved_legacy.output == legacy_output
        assert saved_new.output == new["output"]


def test_curator_quota_with_uncited_safety_review_does_not_schedule_retry(offline_store, monkeypatch):
    service, qid, _, read = setup_lane(monkeypatch, "ok")

    def complete(role, *_args):
        if role == "evidence_curator":
            raise LLMError("quota", "synthetic curator limit")
        assert role == "safety_verifier"
        return good_result()

    service.provider.complete.side_effect = complete
    service.claim_reinvestigation(1803, qid, "quota-without-citations", "operator")
    service.engine.reinvestigate(1803, "operator", "quota-without-citations")
    _, runs, questions = rows()
    curator, verifier = runs[0].snapshot["role_attempts"]
    assert curator["final_kind"] == "quota_wait"
    assert verifier["role"] == "safety_verifier" and verifier["final_kind"] is None
    assert verifier["attempt_errors"] == [{"kind": "evidence_failure"}]
    assert questions[-1].reason_code == "analysis_incomplete" and questions[-1].retry_at is None
    assert questions[-1].retry_state is None
    read.assert_called_once()
