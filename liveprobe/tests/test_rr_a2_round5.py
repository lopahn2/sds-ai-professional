"""Round-five regressions for chat control, crash recovery, and evidence provenance."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select

from app import db, engine as E, evidence, reinvestigation as RI, remediation_plans as RP, runlog
from app.config import AppConfig, Settings
from app.models import Incident, OperatorQuestion, RemediationPlan
from conftest import family1_kube
from test_evidence import fake_http
from test_remediation_plans import Planner, output
from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_evidence import NOW, bundle, make_service, planner_input, seed_evidence, unsure
from test_rr_a2_reinvestigation import api_client, assert_no_writes, rows, setup_lane

pytestmark = pytest.mark.autonomy


@pytest.mark.parametrize(("body", "intent"), [
    ("  재조사를 중단해 주십시오!  ", "stop"),
    ("멈춰 주세요!", "stop"),
    ("재조사 중단 요청", "question_answer"),
    ("이미 재조사 중입니다", "question_answer"),
    ("Pod가 중단된 원인을 다시 조사해 주세요", "question_answer"),
    ("다시 조사하지 마세요", "question_answer"),
    ("사건을 종료해 주세요.", "question_answer"),
    ("“다시 조사 부탁합니다.”", "reinvestigate"),
    ("다시 분석해줘", "reinvestigate"),
    ("RE-RUN!", "reinvestigate"),
])
def test_chat_api_matches_only_normalized_whole_commands(offline_store, monkeypatch, body, intent):
    service, qid, _, collect = setup_lane(monkeypatch, "ok")
    response = api_client(monkeypatch, service).post("/api/incidents/1803/messages", json={
        "body": body, "question_id": qid, "client_message_id": "whole-message",
    })
    assert response.status_code == 202 and response.json()["intent"] == intent
    _, runs, (question,) = rows()
    if intent == "reinvestigate":
        assert len(runs) == 1 and runs[0].status == "succeeded"
        collect.assert_called_once()
    else:
        assert not runs
        collect.assert_not_called()
    assert runlog.control_state(1803) == ("stopping" if intent == "stop" else "running")
    assert question.status == ("withdrawn" if intent == "stop" else "answered")
    if intent == "question_answer":
        assert question.answer == body
    assert_no_writes(service)


@pytest.mark.parametrize(("status", "body"), [
    ("analyzing", "재조사"),
    ("analyzing", "Pod가 중단된 원인을 다시 조사해 주세요"),
    ("resolved", "stop"),
])
def test_chat_api_records_control_language_without_an_applicable_run_as_note(
        offline_store, monkeypatch, status, body):
    with db.session() as session:
        session.add(Incident(id=1803, namespace="dev", workload="stock", fingerprint="dev/stock", status=status))
    response = api_client(monkeypatch, None).post("/api/incidents/1803/messages", json={"body": body})
    assert response.status_code == 202 and response.json()["intent"] == "note"
    inc, runs, questions = rows()
    assert inc.status == status and not runs and not questions
    assert runlog.control_state(1803) == "running"
    with db.session() as session:
        assert session.scalar(select(RemediationPlan.id)) is None


@pytest.mark.parametrize("trigger", ["operator", "automatic"])
def test_startup_repairs_question_after_recovery_commit_and_process_exit(offline_store, monkeypatch, trigger):
    service, qid, _, collect = setup_lane(monkeypatch, "ok", healthy=True)
    with db.session() as session:
        inc = session.get(Incident, 1803)
        claim = service._claim_reinvestigation_locked(session, inc, qid, "interrupted", "operator", trigger)
        assert claim["claimed"]

    def exit_on_recovery_commit(session):
        if any(isinstance(row, Incident) and row.status == "recovery_review"
               for row in session.identity_map.values()):
            raise SystemExit("process exited immediately after recovery commit")

    event.listen(db._Session, "after_commit", exit_on_recovery_commit)
    try:
        with pytest.raises(SystemExit, match="immediately after recovery commit"):
            service.engine.reinvestigate(1803, trigger, "interrupted")
    finally:
        event.remove(db._Session, "after_commit", exit_on_recovery_commit)

    inc, (run,), (question,) = rows()
    assert inc.status == run.phase == "recovery_review"
    assert run.id == claim["run_id"] and run.status == "succeeded"
    assert inc.handoff["observed_recovery"]
    assert question.status == "reinvestigating"
    assert question.retry_state == ("claimed" if trigger == "automatic" else None)

    restarted = E.Engine(service.cfg, service.engine.settings, None, service.provider, None)
    for _ in range(2):
        restarted.recover_on_startup()
        inc, (run,), (question,) = rows()
        assert inc.status == run.phase == "recovery_review"
        assert run.id == claim["run_id"] and run.status == "succeeded"
        assert question.status == "answered"
        assert question.retry_state == ("done" if trigger == "automatic" else None)
        assert question.retry_run_id == (run.id if trigger == "automatic" else None)
    assert collect.call_count == 2
    assert_no_writes(service)
    with db.session() as session:
        assert session.scalar(select(RemediationPlan.id)) is None


def test_plan_failure_uses_legacy_target_call_and_persists_fresh_evidence(offline_store, monkeypatch):
    pid = seed_evidence(bundle(NOW - timedelta(minutes=1), selector="before-failure"))
    with db.session() as session:
        session.add(Incident(id=2, namespace="dev", workload="stock", fingerprint="older-cycle", status="resolved"))

    class FailurePlanner(Planner):
        def complete(self, role, prompt, *args):
            if role == "failure_analyst":
                with db.session() as session:
                    fresh = RI.stored_collections(session, session.get(Incident, 1))[0]
                assert fresh.bundle.service["selector"] == {"app": "after-failure"}
                assert fresh.ref in prompt and "after-failure" in prompt and "before-failure" not in prompt
            return super().complete(role, prompt, *args)

    provider = FailurePlanner(output())
    service, collect = make_service(monkeypatch, provider, bundle(selector="after-failure"))
    service.commands.execute_status = "failed"
    fresh_evidence = Mock(wraps=service.engine.fresh_evidence)
    monkeypatch.setattr(service.engine, "fresh_evidence", fresh_evidence)
    service.tick()
    with db.session() as session:
        prepared = session.get(RemediationPlan, pid)
        assert prepared.status == "awaiting_approval"
        digest = prepared.plan_sha256
    service.approve(pid, digest, "operator")
    service.tick()
    fresh_evidence.assert_called_once_with("dev", "stock")
    collect.assert_called_once()
    assert [call["role"] for call in provider.calls] == ["remediation_planner", "failure_analyst"]
    with db.session() as session:
        plan = session.get(RemediationPlan, pid)
        successor, = session.scalars(select(RemediationPlan).where(RemediationPlan.parent_id == pid))
        assert plan.status == "failed" and successor.origin == "loop"
        assert successor.failure["fresh_evidence"]["E3_service"]["selector"] == {"app": "after-failure"}
        assert not RI.stored_collections(session, session.get(Incident, 2))
        assert session.scalar(select(OperatorQuestion.id)) is None


def test_partial_prometheus_parse_discards_derived_pool_finding_in_planner(offline_store, monkeypatch):
    seed_evidence(None)
    with db.session() as session:
        session.get(Incident, 1).workload = "inventory"
    kube = family1_kube()
    container = kube.pods[0]["status"]["containerStatuses"][0]
    container.update(restartCount=1, lastState={"terminated": {
        "finishedAt": datetime.now(timezone.utc).isoformat(), "reason": "Error", "exitCode": 1,
    }})
    queries = {evidence.PROM_QUERIES[key] % {"ns": "dev"}: value for key, value in
               {"pool_active": "18", "pool_max": "18", "pool_pending": "malformed"}.items()}

    def prom(_settings, query, **_options):
        if query in queries:
            return [{"metric": {"app": "inventory"}, "value": [0, queries[query]]}]
        return []

    monkeypatch.setattr(evidence, "_prom", prom)
    monkeypatch.setattr(evidence.httpx, "get", fake_http(log_line="ERROR synthetic observation"))
    provider = Planner(unsure())
    cfg = AppConfig()
    engine = E.Engine(cfg, Settings(background=False), kube, provider, None)
    RP.PlanService(cfg, provider, None, engine).tick()
    with db.session() as session:
        stored, = RI.stored_collections(session, session.get(Incident, 1))
        assert "prometheus" in stored.unobserved
        assert stored.bundle.metrics["db_pool_active"] == {"inventory": 18}
        assert {row["kind"] for row in stored.bundle.findings} >= {"db_pool_state", "recent_restart"}
    view = planner_input(provider)["evidence"]
    assert "prometheus" in view["unobserved"]
    by_ref = {item["ref"]: json.loads(item["content"]) for item in view["items"]}
    assert "E6_metrics" not in by_ref
    assert [row["kind"] for row in by_ref["E10_findings"]] == ["recent_restart"]
