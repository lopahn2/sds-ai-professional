"""HTTP boundary for AI remediation plans and operator questions (2026-11-28)."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from . import db
from .auth import require_user
from .command_api import require_startup_recovery
from .models import Incident


class PlanApprovalIn(BaseModel):
    plan_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class PlanRejectIn(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class AnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=2000)


class ReinvestigateIn(BaseModel):
    question_id: int | None = Field(default=None, gt=0)
    request_id: str = Field(min_length=1, max_length=96, pattern=r"^[a-zA-Z0-9_-]+$")
    message: str | None = Field(default=None, min_length=1, max_length=600)

    @model_validator(mode="after")
    def require_question_or_message(self):
        if self.question_id is None and not (self.message or "").strip():
            raise ValueError("a question or continuation message is required")
        return self


def service(state):
    require_startup_recovery(state)
    plans = state.get("plans")
    if plans is None:
        raise HTTPException(503, "remediation_plans_unavailable")
    return plans


def _call(fn, *args, **kwargs):
    from .remediation_plans import PlanError
    try:
        return fn(*args, **kwargs)
    except PlanError as exc:
        raise HTTPException(exc.status, exc.code) from None


def plan_router(state) -> APIRouter:
    router = APIRouter()

    @router.get("/api/incidents/{iid}/plans")
    def list_plans(iid: int, user: str = Depends(require_user)):
        from .remediation_plans import listing
        with db.session() as s:
            if s.get(Incident, iid) is None:
                raise HTTPException(404, "incident_not_found")
        return listing(iid)

    @router.post("/api/plans/{pid}/approve")
    def approve(pid: int, body: PlanApprovalIn, user: str = Depends(require_user)):
        # Approval only binds this exact plan hash; execution happens on the plan worker, never in the request.
        return _call(service(state).approve, pid, body.plan_sha256, user)

    @router.post("/api/plans/{pid}/reject")
    def reject(pid: int, body: PlanRejectIn | None = None, user: str = Depends(require_user)):
        return _call(service(state).reject, pid, user, body.reason if body else None)

    @router.post("/api/incidents/{iid}/questions/{qid}/answer")
    def answer(iid: int, qid: int, body: AnswerIn, user: str = Depends(require_user)):
        return _call(service(state).answer, iid, qid, body.answer, user)

    @router.post("/api/incidents/{iid}/reinvestigate", status_code=202)
    def reinvestigate(iid: int, body: ReinvestigateIn, tasks: BackgroundTasks, user: str = Depends(require_user)):
        plans = service(state)
        if plans.engine is None:
            raise HTTPException(503, "reinvestigation_unavailable")
        if body.message is None:
            result = _call(plans.claim_reinvestigation, iid, body.question_id, body.request_id, user)
        else:
            from .reinvestigation import claim_evaluation_continuation, notify_update

            result = _call(claim_evaluation_continuation, plans, iid, body.question_id,
                           body.request_id, body.message, user)
            notify_update(iid)
        if result.pop("claimed"):
            tasks.add_task(plans.engine.reinvestigate, iid, "operator", body.request_id)
        return result

    return router
