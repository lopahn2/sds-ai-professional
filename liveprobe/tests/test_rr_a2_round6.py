"""Round-six regressions for follow-up planning, question freshness and retry classification."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import db, reinvestigation as RI
from app.config import LLMConfig
from app.models import Incident, OperatorCommand, OperatorQuestion, RemediationPlan
from test_remediation_plans import Commands, Planner, output
from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_evidence import (
    NOW, bundle, make_service, open_question, planner_input, seed_evidence, unsure,
)
from test_rr_a2_reinvestigation import api_client, assert_no_writes, rows, setup_lane

pytestmark = pytest.mark.autonomy


def test_follow_up_planner_receives_redacted_failure_analyst_conclusion(offline_store, monkeypatch):
    pid = seed_evidence(bundle(NOW - timedelta(minutes=1), selector="before-failure"))
    conclusion = "실패 뒤 관측에서 롤아웃과 엔드포인트 변화의 시점이 엇갈렸습니다."
    synthetic_secret = "synthetic-canary-failure-value"

    class FailurePlanner(Planner):
        def complete(self, role, prompt, *args):
            response = super().complete(role, prompt, *args)
            if role == "failure_analyst":
                assert "after-failure" in prompt
                response.data["analysis_ko"] = f"{conclusion} password={synthetic_secret} " + "x" * 1100
            return response

    provider = FailurePlanner(output(), unsure())
    service, collect = make_service(monkeypatch, provider, bundle(selector="after-failure"))
    service.commands.execute_status = "failed"
    service.tick()
    with db.session() as session:
        digest = session.get(RemediationPlan, pid).plan_sha256
    response = api_client(monkeypatch, service).post(f"/api/plans/{pid}/approve", json={"plan_sha256": digest})
    assert response.status_code == 200
    service.tick()
    with db.session() as session:
        successor, = session.scalars(select(RemediationPlan).where(RemediationPlan.parent_id == pid))
        assert successor.origin == "loop" and successor.status == "planning"
        successor_id = successor.id
        # Also check the projection of stored analysis that predates producer-side clipping.
        parent = session.get(RemediationPlan, pid)
        parent.failure = {**parent.failure, "analysis_ko": f"password={synthetic_secret} " + "x" * 1100}
    service.tick()

    assert [call["role"] for call in provider.calls] == ["remediation_planner", "failure_analyst", "remediation_planner"]
    assert open_question()["plan_id"] == successor_id
    context = planner_input(provider)
    analysis = context["failure"]["analysis_ko"]
    assert conclusion in analysis and "password=[REDACTED]" in analysis
    legacy_analysis = context["previous_plans"][0]["failure"]["analysis_ko"]
    assert legacy_analysis.startswith("password=[REDACTED]") and len(legacy_analysis) <= 1000
    assert synthetic_secret not in provider.calls[-1]["prompt"] and len(analysis) <= 1000
    collect.assert_called_once()


@pytest.mark.parametrize("path", [
    "low-confidence", "dependency-refusal", "failed-dry-run", "expiry-during-dry-run", "plan-limits",
])
def test_prepare_refreshes_expired_observation_at_question_storage(offline_store, monkeypatch, path):
    clock = [NOW]
    seed_evidence(bundle(NOW - timedelta(seconds=299), selector="before-expiry"))

    initial = {
        "low-confidence": unsure(),
        "dependency-refusal": output(kubernetes_operations=[], dependency_steps=[
            {"type": "sql_read", "service": "unregistered-db", "sql": "SELECT setting FROM pg_settings"},
        ]),
        "failed-dry-run": output(),
        "expiry-during-dry-run": output(),
        "plan-limits": output(),
    }[path]

    class SlowPlanner(Planner):
        def complete(self, *args):
            if not self.calls and path != "expiry-during-dry-run":
                clock[0] += timedelta(seconds=2)
            if self.calls:
                assert open_question() is None
                with db.session() as session:
                    newest = RI.stored_collections(session, session.get(Incident, 1))[0]
                    assert newest.collected_at == clock[0] and newest.bundle.service["selector"] == {"app": "after-refresh"}
            return super().complete(*args)

    provider = SlowPlanner(initial, unsure())
    service, collect = make_service(monkeypatch, provider, bundle(selector="after-refresh"))
    monkeypatch.setattr(RI, "utcnow", lambda: clock[0])
    if path in {"failed-dry-run", "expiry-during-dry-run"}:
        service.commands.plan_status = "failed"
    if path == "expiry-during-dry-run":
        def slow_dry_run(cid, data):
            clock[0] += timedelta(seconds=2)
            return Commands.plan_given(service.commands, cid, data)

        monkeypatch.setattr(service.commands, "plan_given", slow_dry_run)
    if path == "plan-limits":
        service.commands = Commands(ops=[
            {"op": "scale", "kind": "Deployment", "namespace": "outside", "name": "stock", "replicas": 2},
        ])
    service.tick()

    collect.assert_called_once()
    assert len(provider.calls) == 2
    assert "before-expiry" in str(planner_input(provider, 0)["evidence"])
    fresh = planner_input(provider, 1)["evidence"]
    assert "after-refresh" in str(fresh) and "before-expiry" not in str(fresh)
    question = open_question()
    assert question["reason_code"] == "no_confident_plan"
    assert question["observations_ko"][0].startswith(clock[0].isoformat())
    with db.session() as session:
        commands = list(session.scalars(select(OperatorCommand)))
        if path in {"failed-dry-run", "expiry-during-dry-run"}:
            assert [command.status for command in commands] == ["failed"]
        elif path == "plan-limits":
            assert [command.status for command in commands] == ["cancelled"]
        else:
            assert commands == []
        assert len(list(session.scalars(select(OperatorQuestion)))) == 1


def test_missing_curator_mapping_blocks_automatic_quota_retry(offline_store, monkeypatch):
    service, qid, _, collect = setup_lane(monkeypatch, "quota")
    roles = {role: model for role, model in service.cfg.llm.roles.items() if role != "evidence_curator"}
    service.cfg.llm = LLMConfig(provider=service.cfg.llm.provider, roles=roles, timeout_s=1)
    assert "evidence_curator" not in service.cfg.llm.roles and "safety_verifier" in service.cfg.llm.roles

    response = api_client(monkeypatch, service).post(
        "/api/incidents/1803/reinvestigate", json={"question_id": qid, "request_id": "missing-role-and-quota"},
    )
    assert response.status_code == 202
    inc, (run,), questions = rows()
    collect.assert_called_once()
    assert [role for role, _ in service.provider.observed_calls] == ["safety_verifier"]
    question, = [q for q in questions if q.status == "open"]
    assert inc.status == "awaiting_operator" and question.reason_code == "analysis_incomplete"
    assert question.retry_at is None and question.retry_state is None
    curator, verifier = run.snapshot["role_attempts"]
    assert curator["role"] == "evidence_curator" and curator["required"] is True and curator["final_kind"] == "config"
    assert [error["kind"] for error in curator["attempt_errors"]] == ["config"]
    assert verifier["role"] == "safety_verifier" and verifier["final_kind"] == "quota_wait"
    assert RI.retry_reason(run.snapshot) == "analysis_incomplete"
    assert_no_writes(service)
