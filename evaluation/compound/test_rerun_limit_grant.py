"""Closing-58: the owner's extra C2 B2 off attempt can be granted after the rerun-limit block.

The fixture rebuilds the live C2 shape of 2026-12-13 in scratch: C1 complete; C2 through an eligible F7 with audited
B2 runs; off attempt 1 refused before any incident (clock audit valid); off attempt 2 stopped by the operator (clock
audit invalid but not credited); the B2 build rebound; off attempt 3 invalid for external_operator_intervention (clock
audit valid); then the resume that found the budget spent and blocked with "rerun limit reached for B2-C2d-1"."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from . import columns, operator_policy, series
from .artifacts import publish_json
from .test_b2_build_all_columns import _audit, _stage, c2_stopped  # noqa: F401 - c2_stopped is a fixture.

LIMIT = "rerun limit reached for B2-C2d-1"
REASON = "owner 2026-12-13 ~11:00 KST: 추가 시도 허가 (one extra C2 B2 off attempt)"
INTERVENTION = "external_operator_intervention"


@pytest.fixture
def c2_rerun_limit(c2_stopped):
    h, cli = c2_stopped
    path = h.out / "series.json"
    _audit(h, "B2-C2d-1-attempt-2", "invalid")
    _stage(h)
    cli("--clear-safety-stop", "--prepare-b2-build")
    cli("--rebind-b2")
    h.failure = {"invalid_reason": INTERVENTION}
    assert cli("--column", "C2") is None  # Attempt 3 awaits its clock audit.
    assert series.read(path)["awaiting_clock_audit"] == "B2-C2d-1-attempt-3"
    _audit(h, "B2-C2d-1-attempt-3", "valid")
    with pytest.raises(RuntimeError, match=LIMIT):
        cli("--column", "C2")
    state = series.read(path)
    off = [row for row in state["attempts"] if row["slot_id"] == "B2-C2d-1"]
    assert [(row["directory"], row["invalid_reason"]) for row in off] == [
        ("B2-C2d-1-attempt-1", "evaluation reservation refused"), ("B2-C2d-1-attempt-2", series.SAFETY_STOP),
        ("B2-C2d-1-attempt-3", INTERVENTION)]
    assert all(row["clock_audit_sha256"] for row in off) and off[2]["status"] == "invalidation_confirmed"
    assert (state["status"], state["error"], state["blocked"], state["columns"]["C2"]["blocked"]) == (
        "error", LIMIT, LIMIT, LIMIT)
    assert state["settings_restore"]["status"] == "verified"
    assert state["settings_restore"]["verification"]["profile"] == "baseline"
    h.run.reset_mock()
    return h, cli


def test_grant_clears_the_rerun_limit_and_resume_dispatches_attempt_4(c2_rerun_limit, monkeypatch):
    h, cli = c2_rerun_limit
    path = h.out / "series.json"
    before = series.read(path)
    cli("--grant-b2-attempt", "--grant-reason", REASON)
    granted = series.read(path)
    grant, = granted["b2_attempt_grants"]
    assert (grant["slot_id"], grant["after_attempt"], grant["reason"]) == ("B2-C2d-1", "B2-C2d-1-attempt-3", REASON)
    event = granted["audit"][-1]
    assert event == {"kind": "rerun_limit_granted", "at": grant["at"], "slot_id": "B2-C2d-1",
                     "after_attempt": "B2-C2d-1-attempt-3", "stopped_attempt": "B2-C2d-1-attempt-3", "reason": LIMIT}
    assert "blocked" not in granted and "error" not in granted and "blocked" not in granted["columns"]["C2"]
    assert granted["status"] == "retryable_error"
    assert granted["settings_restore"] == before["settings_restore"]
    assert granted["attempts"] == before["attempts"] and granted["columns"]["C2"]["b2_build"] == before["columns"]["C2"][
        "b2_build"]
    # A second grant is refused and changes nothing.
    raw = path.read_bytes()
    with pytest.raises(ValueError, match="requires C2 stopped or blocked|already recorded"):
        cli("--grant-b2-attempt", "--grant-reason", REASON)
    assert path.read_bytes() == raw
    # The resume re-applies the evaluation profile from the verified baseline, then dispatches attempt 4.
    order = []
    original = operator_policy.audit_activity
    monkeypatch.setattr(series, "transition", Mock(side_effect=lambda *a: order.append(("transition", a[-1]))))
    run = h.run

    def dispatch(case, rag, out, **kwargs):
        order.append(("run", out.name, kwargs["run_cap"], operator_policy.audit_activity is not original))
        return run(case, rag, out, **kwargs)
    h.run = Mock(side_effect=dispatch)
    assert cli("--column", "C2") is None
    assert order == [("transition", "evaluation"),
                     ("run", "B2-C2d-1-attempt-4", series.B2_RUN_CAP_SECONDS, True)]
    assert series.transition.call_args.args[2] == series.read(h.out / "b2-build-C2" / "profile-state.json")
    assert operator_policy.audit_activity is original
    paused = series.read(path)
    assert paused["awaiting_clock_audit"] == "B2-C2d-1-attempt-4" and "status" not in paused
    assert "settings_restore" not in paused
    assert paused["columns"]["C2"]["activity_rule"]["attempts"][-1] == "B2-C2d-1-attempt-4"
    _audit(h, "B2-C2d-1-attempt-4")
    order.clear()
    assert cli("--column", "C2") is None  # Indexes attempt 4, then dispatches the on arm.
    state = series.read(path)
    fourth = next(row for row in state["attempts"] if row["directory"] == "B2-C2d-1-attempt-4")
    binding = state["columns"]["C2"]["b2_build"]
    assert fourth["valid"] is True and fourth["build"] == binding["new_build"]
    assert fourth["runner_releases"] == binding["new_runner_releases"]
    assert fourth["run_cap_seconds"] == series.B2_RUN_CAP_SECONDS
    assert fourth["activity_rule"] == series.ACTIVITY_RULE
    assert order == [("run", "B2-C2d-2-attempt-1", series.B2_RUN_CAP_SECONDS, True)]


@pytest.mark.parametrize("defect,match", [
    ("other_slot", "requires C2 stopped or blocked"), ("entry_unblocked", "requires C2 stopped or blocked"),
    ("valid_off", "incomplete C2 B2 off slot"), ("valid_arm", "valid C2 B2 arm"),
    ("awaiting_audit", "off attempt indexed"), ("unaudited", "off attempt indexed"),
    ("pending_invalidation", "off attempt indexed"), ("unindexed_directory", "off attempt indexed"),
    ("missing_receipt", "missing receipt"), ("baseline_pending", "verified baseline"),
    ("budget_left", "attempts remain"), ("pending_build", "precede the prepared clear"),
    ("c1_active", "requires C1 stopped or blocked")])
def test_rerun_limit_grant_fails_closed(c2_rerun_limit, defect, match):
    h, cli = c2_rerun_limit
    path = h.out / "series.json"
    state = series.read(path)
    off = [row for row in state["attempts"] if row["slot_id"] == "B2-C2d-1"]
    if defect == "other_slot":
        state["blocked"] = state["error"] = state["columns"]["C2"]["blocked"] = "rerun limit reached for B2-C2d-2"
    elif defect == "entry_unblocked":
        del state["columns"]["C2"]["blocked"]
    elif defect == "valid_off":
        off[0]["valid"] = True
    elif defect == "valid_arm":
        state["attempts"].append({**off[0], "slot_id": "B2-C2d-2", "valid": True})
    elif defect == "awaiting_audit":
        state["awaiting_clock_audit"] = "B2-C2d-1-attempt-3"
    elif defect == "unaudited":
        del off[1]["clock_audit_sha256"]
    elif defect == "pending_invalidation":
        off[2]["status"] = "invalidation_pending"
    elif defect == "unindexed_directory":
        (h.out / "B2-C2d-1-attempt-4").mkdir()
    elif defect == "missing_receipt":
        (h.out / "B2-C2d-1-attempt-1" / "liveprobe.json").unlink()
    elif defect == "baseline_pending":
        state["settings_restore"] = {"status": "pending"}
    elif defect == "budget_left":
        off[2]["invalid_reason"] = "clock_audit_invalid"
    elif defect == "pending_build":
        state["pending_b2_build"] = {"new_build": {}}
    elif defect == "c1_active":
        state["active_column"] = "C1"
        state["blocked"] = state["error"] = state["columns"]["C1"]["blocked"] = "rerun limit reached for B2-C1d-1"
    publish_json(path, state)
    raw = path.read_bytes()
    with pytest.raises(ValueError, match=match):
        cli("--grant-b2-attempt", "--grant-reason", REASON)
    assert path.read_bytes() == raw and not h.run.called


def test_safety_stop_grant_still_clears_nothing(c2_stopped):
    h, cli = c2_stopped
    path = h.out / "series.json"
    _audit(h, "B2-C2d-1-attempt-2", "invalid")
    _stage(h)
    cli("--clear-safety-stop", "--prepare-b2-build")
    cli("--rebind-b2")
    h.failure = {"invalid_reason": series.SAFETY_STOP}
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C2")
    _audit(h, "B2-C2d-1-attempt-3", "valid")
    before = series.read(path)
    cli("--grant-b2-attempt", "--grant-reason", REASON)
    after = series.read(path)
    grant = after.pop("b2_attempt_grants")
    assert after == before and grant[0]["after_attempt"] == "B2-C2d-1-attempt-3"
    assert (after["status"], after["blocked"], after["columns"]["C2"]["blocked"]) == (
        "safety_stop", series.SAFETY_STOP, series.SAFETY_STOP)


# Computed at main ecc6593, before closing-58; the 17 frozen control modules must stay byte-identical.
CONTROL_FINGERPRINT = "af4220676a689f5b6e8056f8a5fcc31383edeea1df5386e6d1f5a9dca0054702"


def test_control_modules_are_unchanged():
    assert columns.control_fingerprint() == CONTROL_FINGERPRINT
    directory = Path(columns.__file__).resolve().parent
    for module in columns.CONTROL_MODULES:
        head = subprocess.run(["git", "show", f"HEAD:evaluation/compound/{module}"], cwd=directory,
                              capture_output=True, check=False)
        if head.returncode == 0:
            assert head.stdout == (directory / module).read_bytes(), module
