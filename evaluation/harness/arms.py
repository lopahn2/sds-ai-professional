"""Frozen Codex judgment arms and historical specs for replaying evaluation stores."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math

APPROVAL = "approved_2026-12-02_owner_goal_delegated"
OCTOBER_APPROVAL = "approved_2026-10-05_user_delegated"
ROLES = ("router", "signal_analyst", "result_verifier", "evidence_curator", "safety_verifier")
FIXED_LEVELS = ("SIMPLE", "NORMAL", "COMPLEX")


@dataclass(frozen=True)
class RoleModel:
    model: str
    effort: str | None


@dataclass(frozen=True)
class ArmSpec:
    arm_id: str
    label: str
    # "single": one model does the whole analysis; "fixed_group": the same Agents
    # Group for every case; "adaptive": the LiveProbe router picks the group.
    strategy: str
    fixed_workflow: str | None
    roles: dict[str, RoleModel] = field(default_factory=dict)
    # Worst-case USD a single run of this arm may spend; the budget reserves it
    # before the run starts so the ceiling can never be crossed mid-run.
    max_run_cost_usd: float = 0.0
    prompt_version: str = "v1"
    approval: str = APPROVAL
    # RAG source kinds the run may retrieve. None = engine default (runbook + public_doc). P13 only.
    rag_kinds: tuple[str, ...] | None = None

    def spec_hash(self) -> str:
        d = asdict(self)
        if d.get("rag_kinds") is None:       # keep the hashes of the four original arms unchanged
            d.pop("rag_kinds", None)
        return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()


def is_judgment_arm(arm) -> bool:
    return getattr(arm, "approval", None) == APPROVAL


def validate_judgment_result(engine: dict, end: dict, *, settled: bool,
                             fixed_level: str | None, drive_results: Iterable[dict] = ()) -> tuple[int | None, str | None]:
    """Return the confirmed final search count and any reason to reject a judgment run."""
    iid, count = engine.get("incident_id"), end.get("memory_search_count")
    if (end.get("settled") is not True or "error" in end
            or type(iid) is not int or iid <= 0
            or type(end.get("incident_id")) is not int or end["incident_id"] != iid
            or type(count) is not int or count < 0):
        count = None

    if "error" in engine or any("error" in drive for drive in drive_results):
        reason = "engine_error"
    elif not settled or end.get("settled") is not True:
        reason = "invalid_unsettled_write"
    elif fixed_level is not None and (end.get("executed_fixed_level") != fixed_level
                                      or engine.get("decided_by") == "router_failure"):
        reason = "fixed_level_unverified"
    elif count is None:
        reason = "memory_search_unverified"
    elif count != 0:
        reason = "memory_search_detected"
    else:
        reason = None
    return count, reason


def evalrun_payload(arm) -> dict:
    payload = {"arm_id": arm.arm_id, "strategy": arm.strategy,
               "roles": {role: {"model": model.model, "effort": model.effort} for role, model in arm.roles.items()}}
    judgment = is_judgment_arm(arm)
    if judgment:
        payload["provider"] = "codex_cli"
    if arm.strategy == "fixed_group":
        payload["fixed_workflow"] = getattr(arm, "fixed_workflow", None)
        if judgment:
            payload["fixed_use_adaptive_roles"] = True
    if getattr(arm, "rag_kinds", None) is not None:
        payload["rag_kinds"] = list(arm.rag_kinds)
    return payload


def _all(model: str, effort: str | None) -> dict[str, RoleModel]:
    return {role: RoleModel(model, effort) for role in ROLES}


_CODEX_ROLES = {
    "router": RoleModel("gpt-6-luna", "low"),
    "signal_analyst": RoleModel("gpt-6-luna", "low"),
    "result_verifier": RoleModel("gpt-6.2-sol", "low"),
    "evidence_curator": RoleModel("gpt-6.2-sol", "medium"),
    "safety_verifier": RoleModel("gpt-6.2-astra", "xhigh"),
}
ARMS: tuple[ArmSpec, ...] = (
    ArmSpec("single_small", "Single-small", "single", None,
            _all("gpt-6-luna", "low"), max_run_cost_usd=0.50),
    ArmSpec("single_high", "Single-High", "single", None,
            _all("gpt-6.2-astra", "xhigh"), max_run_cost_usd=3.00),
    ArmSpec("fixed_multi_agent", "Fixed Multi-Agent", "fixed_group", "COMPLEX",
            dict(_CODEX_ROLES), max_run_cost_usd=3.00),
    ArmSpec("adaptive", "Adaptive", "adaptive", None,
            dict(_CODEX_ROLES), max_run_cost_usd=3.00),
)
ARM_IDS = tuple(a.arm_id for a in ARMS)

# Preserve the October comparison specs and its earlier Single-High variant.
OCTOBER_ARMS: tuple[ArmSpec, ...] = (
    ArmSpec("single_small", "Single-small", "single", None,
            _all("gpt-6-luna", "low"), max_run_cost_usd=0.50, approval=OCTOBER_APPROVAL),
    ArmSpec("single_high", "Single-High", "single", None,
            _all("gpt-6.2-astra", "xhigh"), max_run_cost_usd=3.00, approval=OCTOBER_APPROVAL),
    ArmSpec("fixed_multi_agent", "Fixed Multi-Agent", "fixed_group", "complex",
            {"router": RoleModel("gpt-6-luna", "low"),
             "signal_analyst": RoleModel("gpt-5.6-terra", "medium"),
             "result_verifier": RoleModel("gpt-5.6-terra", "medium"),
             "evidence_curator": RoleModel("gpt-5.6-terra", "medium"),
             "safety_verifier": RoleModel("gpt-6-sol", "high")}, max_run_cost_usd=3.00, approval=OCTOBER_APPROVAL),
    ArmSpec("adaptive", "Adaptive", "adaptive", None,
            {"router": RoleModel("gpt-6-luna", "low"),
             "signal_analyst": RoleModel("gpt-6-luna", "low"),
             "result_verifier": RoleModel("gpt-5.6-terra", "low"),
             "evidence_curator": RoleModel("gpt-5.6-terra", "medium"),
             "safety_verifier": RoleModel("gpt-6-sol", "xhigh")}, max_run_cost_usd=3.00, approval=OCTOBER_APPROVAL),
)

HISTORICAL_ARMS = (
    *OCTOBER_ARMS,
    ArmSpec("single_high", "Single-High", "single", None,
            _all("gpt-6-sol", "xhigh"), max_run_cost_usd=3.00, approval=OCTOBER_APPROVAL),
)

# P13 (docs/plans/revamp/P13-new-cases.md): same adaptive roles, with and without the judgement guide in RAG.
_OCTOBER_ADAPTIVE = next(a for a in OCTOBER_ARMS if a.arm_id == "adaptive")
P13_APPROVAL = "approved_2026-10-11_user_delegated_P13"
P13_ARMS: tuple[ArmSpec, ...] = (
    ArmSpec("adaptive_noguide", "Adaptive (no guide)", "adaptive", None, dict(_OCTOBER_ADAPTIVE.roles),
            max_run_cost_usd=3.00, approval=P13_APPROVAL, rag_kinds=("runbook", "public_doc")),
    ArmSpec("adaptive_guide", "Adaptive + guide", "adaptive", None, dict(_OCTOBER_ADAPTIVE.roles),
            max_run_cost_usd=3.00, approval=P13_APPROVAL, rag_kinds=("runbook", "public_doc", "reference_guide")),
)
P13_ARM_IDS = tuple(a.arm_id for a in P13_ARMS)


def validate_arms(arms=ARMS) -> list[str]:
    errors = []
    ids = [a.arm_id for a in arms]
    if sorted(ids) not in (sorted(ARM_IDS), sorted(P13_ARM_IDS)) or len(set(ids)) != len(ids):
        errors.append(f"expected exactly the four arms {ARM_IDS} (or the P13 pair {P13_ARM_IDS}), got {ids}")
    for a in arms:
        if a.rag_kinds is not None and (
            not isinstance(a.rag_kinds, (list, tuple))
            or any(kind not in ("runbook", "public_doc", "reference_guide") for kind in a.rag_kinds)
        ):
            errors.append(f"{a.arm_id}: unrecognized RAG document kind")
        if set(a.roles) != set(ROLES):
            errors.append(f"{a.arm_id}: roles must equal {ROLES}")
        if not (isinstance(a.max_run_cost_usd, (int, float))
                and math.isfinite(a.max_run_cost_usd) and a.max_run_cost_usd > 0):
            errors.append(f"{a.arm_id}: max_run_cost_usd must be finite and > 0")
        if a.strategy == "single" and len({(r.model, r.effort) for r in a.roles.values()}) != 1:
            errors.append(f"{a.arm_id}: single arm must use one model/effort")
        if a.fixed_workflow is not None and a.strategy != "fixed_group":
            errors.append(f"{a.arm_id}: fixed_workflow only for fixed_group")
        elif a.fixed_workflow is not None and (
                not isinstance(a.fixed_workflow, str) or a.fixed_workflow.upper() not in FIXED_LEVELS):
            errors.append(f"{a.arm_id}: fixed_workflow must be one of {FIXED_LEVELS}")
    return errors
