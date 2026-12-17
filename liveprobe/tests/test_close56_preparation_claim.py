"""Closing-56: a preparation claim survives planner retries, and a lapsed one is a planner failure.

Incident 2044: two planner timeouts with an evidence refresh between them outlived the single 360 s preparation
claim. The next tick then labelled a plan that never started a change as execution_interrupted.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, reinvestigation as RI, remediation_plans as RP
from app.llm.base import LLMError
from app.models import Incident, OperatorCommand, OperatorQuestion, RemediationPlan
from test_remediation_plans import LOCAL_AND_POSTGRES, Planner, handoff, plan_of, seed, service
from test_rr_a1_execution import offline_store  # noqa: F401 - fixture

pytestmark = pytest.mark.autonomy
OWNER = "eval:run-a:driver"
WINDOW = 360  # max(300, default llm.timeout_s 180 * 2)


class Clock:
    """Shift the plan claim clock and the evidence freshness clock together. Nothing sleeps."""

    def __init__(self, monkeypatch, offset=0):
        self.offset = timedelta(seconds=offset)
        real, clock = datetime, self

        class Shifted(datetime):
            @classmethod
            def now(cls, tz=None):
                return real.now(tz) + clock.offset

        monkeypatch.setattr(RP, "datetime", Shifted)
        monkeypatch.setattr(RI, "utcnow", lambda: real.now(timezone.utc) + clock.offset)

    def advance(self, seconds):
        self.offset += timedelta(seconds=seconds)


class TimingOut(Planner):
    """Each planner call takes `seconds` on the fake clock and then times out."""

    def __init__(self, clock, seconds):
        super().__init__()
        self.clock, self.seconds, self.claims = clock, seconds, []

    def complete(self, role, prompt, schema, model, effort, timeout):
        assert role == "remediation_planner"
        self.calls.append({"role": role, "prompt": prompt})
        self.clock.advance(self.seconds)
        with db.session() as s:
            plan = s.scalar(select(RemediationPlan).where(RemediationPlan.incident_id == 1))
            self.claims.append(RP.PlanService._claim_valid(plan, OWNER))
        raise LLMError("timeout", "synthetic planner timeout")


def evaluation_incident():
    seed(evaluation_run_id="run-a")
    with db.session() as s:
        # Fake-clock offsets stay well inside the evaluation deadline.
        s.get(Incident, 1).evaluation_deadline = datetime.now(timezone.utc) + timedelta(hours=1)


def question_codes():
    with db.session() as s:
        return [q.reason_code for q in s.scalars(select(OperatorQuestion).order_by(OperatorQuestion.id))]


@LOCAL_AND_POSTGRES
def test_two_planner_timeouts_around_an_evidence_refresh_keep_the_claim(request, store, monkeypatch):
    request.getfixturevalue(store)
    evaluation_incident()
    handoff()
    # The stored evidence is 150 s old when preparation claims the plan, so it goes stale during the first call.
    clock = Clock(monkeypatch, offset=150)
    planner = TimingOut(clock, seconds=181)
    svc = service(planner)

    svc.tick({1}, OWNER)

    assert len(planner.calls) == 2
    assert "already refreshed its available Kubernetes evidence" in planner.calls[1]["prompt"]
    # 150 + 181 + 181 = 512 s is past the first window (510 s). The renewal before the re-plan kept the claim.
    assert planner.claims == [True, True]
    plan = plan_of()
    assert plan.status == "question" and plan.claimed_by is None
    assert plan.result["question_code"] == "planner_failed" and "reconciliation" not in plan.result
    assert question_codes() == ["planner_failed"]
    with db.session() as s:
        assert "계획 작성 역할 실패: timeout" in RP.question_view(s.scalar(select(OperatorQuestion)))["known_ko"]

    svc.tick({1}, OWNER)
    assert plan_of().status == "question" and question_codes() == ["planner_failed"]
    assert len(planner.calls) == 2


@LOCAL_AND_POSTGRES
def test_a_claim_that_lapses_during_one_planner_call_is_not_revived_and_reads_as_a_planner_failure(
        request, store, monkeypatch):
    request.getfixturevalue(store)
    evaluation_incident()
    handoff()
    clock = Clock(monkeypatch)
    planner = TimingOut(clock, seconds=WINDOW + 40)
    svc = service(planner)

    svc.tick({1}, OWNER)

    assert len(planner.calls) == 1 and planner.claims == [False]
    plan = plan_of()
    # The lapsed claim was neither renewed nor turned into a question by the late writer.
    assert plan.status == "preparing" and plan.claimed_by == OWNER
    assert plan.claimed_until.replace(tzinfo=plan.claimed_until.tzinfo or timezone.utc) < RP.datetime.now(timezone.utc)
    assert question_codes() == []

    planner.seconds = 0
    svc.tick({1}, OWNER)
    plan = plan_of()
    assert plan.status == "question" and plan.result["question_code"] == "planner_failed"
    assert question_codes() == ["planner_failed"]
    assert incident().status == "awaiting_operator"
    assert len(planner.calls) == 1


def incident():
    with db.session() as s:
        return s.get(Incident, 1)


def claim(owner, seconds):
    return SimpleNamespace(claimed_by=owner, claimed_until=datetime.now(timezone.utc) + timedelta(seconds=seconds))


@pytest.mark.parametrize("holder,seconds", [("eval:run-a:other", 100), (OWNER, -1)], ids=["foreign", "expired"])
def test_a_foreign_or_expired_claim_is_not_renewed(holder, seconds):
    svc = service(Planner())
    plan = claim(holder, seconds)
    before = (plan.claimed_by, plan.claimed_until)
    assert svc._renew_claim(plan, OWNER) is False
    assert (plan.claimed_by, plan.claimed_until) == before


def test_the_owners_live_claim_is_renewed_for_one_planner_window():
    svc = service(Planner())
    plan = claim(OWNER, 10)
    started = datetime.now(timezone.utc)
    assert svc._renew_claim(plan, OWNER) is True
    assert plan.claimed_by == OWNER
    assert started + timedelta(seconds=WINDOW) <= plan.claimed_until <= datetime.now(timezone.utc) + timedelta(seconds=WINDOW)


def expired_plan(status, *, command_status=None):
    evaluation_incident()
    with db.session() as s:
        plan = RP.request(s, s.get(Incident, 1), reason="test", origin="engine")
        plan.status, plan.claimed_by = status, OWNER
        plan.claimed_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        if command_status is not None:
            command = OperatorCommand(incident_id=1, instruction="scale stock", actor="liveprobe-ai",
                                      status=command_status, result={})
            s.add(command)
            s.flush()
            plan.command_id = command.id
        return plan.id


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize("status", ["preparing", "planning"])
def test_reconcile_records_an_expired_preparation_claim_as_a_planner_failure(request, store, status):
    request.getfixturevalue(store)
    pid = expired_plan(status)
    svc = service(Planner())

    assert svc.recover_after_restart({1}, OWNER, startup=False) == [pid]

    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        assert plan.status == "question" and plan.claimed_by is None and plan.claimed_until is None
        assert plan.result["question_code"] == "planner_failed" and "reconciliation" not in plan.result
        assert s.get(Incident, 1).status == "awaiting_operator"
    assert question_codes() == ["planner_failed"]
    assert svc.recover_after_restart({1}, OWNER, startup=False) == []


@LOCAL_AND_POSTGRES
def test_reconcile_keeps_execution_interrupted_for_an_executing_plan_with_a_command(request, store):
    request.getfixturevalue(store)
    pid = expired_plan("executing", command_status="executing")
    svc = service(Planner())

    assert svc.recover_after_restart({1}, OWNER, startup=False) == [pid]

    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        assert plan.status == "interrupted"
        assert plan.result["question_code"] == "execution_interrupted"
        assert plan.result["reconciliation"] == {"kubernetes": [], "dependency": []}
        assert s.get(OperatorCommand, plan.command_id).status == "cancelled"
    assert question_codes() == ["execution_interrupted"]
