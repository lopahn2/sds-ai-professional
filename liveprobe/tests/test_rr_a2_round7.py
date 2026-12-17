"""Question storage freshness and round-wide retry classification."""
from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app import db, reinvestigation as RI
from app.llm.base import LLMError, Usage
from app.llm.codex_pool import Account, CodexPoolProvider
from app.models import AgentRun, Incident, OperatorQuestion
from test_remediation_plans import Planner
from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_evidence import NOW, bundle, make_service, needs, open_question, planner_input, seed_evidence, unsure
from test_rr_a2_reinvestigation import api_client, assert_no_writes, good_result, rows, setup_lane

pytestmark = pytest.mark.autonomy


@pytest.mark.parametrize("expire_after_refresh", [False, True], ids=["observation-follow-up", "after-refresh"])
def test_question_refreshes_on_expiry_even_after_a_second_planner_call(
        offline_store, monkeypatch, expire_after_refresh):
    clock = [NOW]
    seed_evidence(bundle(NOW - timedelta(seconds=299), selector="original"))
    observation = unsure(question_kind="observation", question_ko=needs("observation"))

    class SlowPlanner(Planner):
        def complete(self, *args):
            call_index = len(self.calls)
            assert open_question() is None
            response = super().complete(*args)
            if call_index == 2 or (expire_after_refresh and call_index == 1):
                with db.session() as session:
                    latest = RI.stored_collections(session, session.get(Incident, 1))[0]
                    assert latest.collected_at == clock[0]
                    assert latest.ref == planner_input(self)["evidence"]["bundle_ref"]
            if expire_after_refresh and call_index == 0:
                clock[0] += timedelta(seconds=2)
            if call_index == 1:
                clock[0] += timedelta(seconds=301 if expire_after_refresh else 2)
            return response

    provider = SlowPlanner(observation, unsure(), unsure())
    service, collect = make_service(monkeypatch, provider, bundle())
    collect.side_effect = [bundle(selector="first-refresh"), bundle(selector="final-refresh")]
    monkeypatch.setattr(RI, "utcnow", lambda: clock[0])

    service.tick()

    selectors = [next(item["content"] for item in planner_input(provider, i)["evidence"]["items"]
                      if item["ref"] == "E3_service") for i in range(len(provider.calls))]
    if expire_after_refresh:
        assert len(selectors) == collect.call_count == 2
        assert "original" in selectors[0] and "first-refresh" in selectors[1]
    else:
        assert len(selectors) == 3 and collect.call_count == 1
        assert "original" in selectors[0] and selectors[0] == selectors[1] and "first-refresh" in selectors[2]
    question = open_question()
    assert question["reason_code"] == "no_confident_plan"
    assert question["observations_ko"][0].startswith(clock[0].isoformat())
    with db.session() as session:
        latest = RI.stored_collections(session, session.get(Incident, 1))[0]
        assert latest.collected_at == clock[0]
        assert latest.bundle.service["selector"]["app"] == ("final-refresh" if expire_after_refresh else "first-refresh")
        assert len(list(session.scalars(select(OperatorQuestion)))) == 1


def test_reinvestigation_question_refreshes_if_analysis_outlasts_collection(offline_store, monkeypatch):
    service, qid, clock, collect = setup_lane(monkeypatch, "quota")
    complete = service.provider.complete.side_effect

    def slow_analysis(role, *args):
        if role == "safety_verifier":
            clock[0] += timedelta(seconds=301)
        return complete(role, *args)

    service.provider.complete.side_effect = slow_analysis
    response = api_client(monkeypatch, service).post(
        "/api/incidents/1803/reinvestigate", json={"question_id": qid, "request_id": "slow-analysis"},
    )

    assert response.status_code == 202
    assert collect.call_count == 2
    assert [role for role, _ in service.provider.observed_calls] == ["evidence_curator", "safety_verifier"]
    question = open_question()
    assert question["reason_code"] == "analysis_quota" and question["retry_at"]
    assert question["observations_ko"][0].startswith(clock[0].isoformat())
    assert_no_writes(service)


@pytest.mark.parametrize("auth_failure", [True, False], ids=["mixed-auth-and-quota", "pure-quota"])
def test_follow_up_planner_quota_uses_analysis_attempts_from_the_same_round(
        offline_store, monkeypatch, auth_failure):
    service, qid, _, collect = setup_lane(monkeypatch, "ok")

    def complete(role, *_args):
        if role == "remediation_planner":
            error = LLMError("quota", "synthetic planner limit", usage=Usage(7, 1))
            error.reset_seconds = 300
            raise error
        result = good_result()
        if role == "safety_verifier":
            result.data["evidence"] = [{"ref": "E3_service", "quote": "svc-id", "supports": "service identity"}]
        return result

    def primary_call(role, *args):
        if auth_failure and role == "evidence_curator":
            raise LLMError("auth", "synthetic account login failure")
        return complete(role, *args)

    primary = Account("primary", Mock(complete=Mock(side_effect=primary_call)))
    spare = Account("spare", Mock(complete=Mock(side_effect=complete)))
    provider = CodexPoolProvider([primary, spare], clock=lambda: 0)
    service.provider = service.engine.provider = provider

    response = api_client(monkeypatch, service).post(
        "/api/incidents/1803/reinvestigate", json={"question_id": qid, "request_id": "planner-quota"},
    )
    assert response.status_code == 202
    assert open_question() is None
    # At planner time the spare is already limited. The primary makes one real quota-failing attempt.
    spare.blocked_until = 300
    service.tick()

    _, (run,), questions = rows()
    assert run.id == response.json()["run_id"]
    curator, verifier = run.snapshot["role_attempts"]
    assert [curator["role"], verifier["role"]] == ["evidence_curator", "safety_verifier"]
    assert curator["final_kind"] is None and verifier["final_kind"] is None
    assert [error["kind"] for error in curator["attempt_errors"]] == (
        ["account_auth_failed"] if auth_failure else [])
    planner, = run.snapshot["planner_attempts"]
    with db.session() as session:
        planner_error = session.get(AgentRun, planner["agent_run_id"]).error
    assert planner["final_kind"] == "quota", planner_error
    assert [error["kind"] for error in planner["attempt_errors"]] == ["account_limited", "quota"]
    question, = [q for q in questions if q.status == "open"]
    assert question.reason_code == ("planner_failed" if auth_failure else "planner_quota")
    assert question.retry_state == (None if auth_failure else "scheduled")
    assert (question.retry_at is None) is auth_failure
    assert ("evidence_curator: 모델 인증" in open_question()["known_ko"]) is auth_failure
    collect.assert_called_once()
    assert_no_writes(service)
