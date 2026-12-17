"""Closing-63: a B2 build change at the off boundary after an operator-settled C2/C3 attempt (2026-12-14)."""

from unittest.mock import Mock

import pytest

from . import columns, series
from .artifacts import publish_json
from .test_b2_build_all_columns import _audit, _stage, c2_stopped  # noqa: F401 - c2_stopped is a fixture.
from .test_rerun_limit_grant import c2_rerun_limit  # noqa: F401 - c2_rerun_limit is a fixture.
from .test_ride_out_and_final_grant import _evidence, attempt4_stalled  # noqa: F401 - attempt4_stalled is a fixture.
from .test_strategy_hints_and_b2_restart import _refused

QUOTE = "Owner 2026-12-14 ~00:50 KST: 하네스 ... 수정해서 재시도하라 (closing-63, 26.33 after an operator-settled attempt)"
CAP = "Owner 2026-12-14 ~00:50 KST: 끔시도 오늘 나 자야하니까 5번까지 상한 늘리고 (closing-62)"
FOURTH = "B2-C2d-1-attempt-4"


@pytest.fixture(autouse=True)
def idle_product(monkeypatch):
    """The live idle check runs a host script; here it records the call and passes unless a test makes it fail."""
    calls = []
    monkeypatch.setattr(series, "require_product_idle", lambda product: calls.append(product))
    return calls


@pytest.fixture
def settled(attempt4_stalled):
    """Attempt 4 is settled by the operator and audited; the fixed build is staged as the next B2 stage."""
    h, cli = attempt4_stalled
    _evidence(h)
    _audit(h, FOURTH, "invalid")
    cli("--raise-b2-off-cap", "--grant-reason", CAP)
    stage = _stage(h, index=1, digit="3")
    series.verify_state.reset_mock()
    h.run.reset_mock()
    return h, cli, stage


def test_boundary_stop_then_prepared_clear_rebind_and_attempt_5_on_the_new_build(settled, idle_product):
    h, cli, stage = settled
    path = h.out / "series.json"
    before = series.read(path)
    assert (before["status"], before["attempts"][-1]["directory"]) == ("error", FOURTH)
    _refused(h, cli, ["--stop-at-b2-boundary", "--grant-reason", "owner wants a new build, without the words"],
             "quote the owner's decision")
    cli("--stop-at-b2-boundary", "--grant-reason", QUOTE)
    state = series.read(path)
    fourth = state["attempts"][-1]
    assert fourth["operator_cleanup"]["path"] == "operator-c2/after-cap-b2-off-4.json"
    assert fourth["receipt_sha256"] == columns.file_hash(h.out / FOURTH / "liveprobe.json")
    assert fourth["clock_audit_sha256"]
    assert (state["status"], state["blocked"], state["columns"]["C2"]["blocked"]) == (
        "safety_stop", series.SAFETY_STOP, series.SAFETY_STOP)
    assert state["settings_restore"]["status"] == "verified"
    assert state["settings_restore"]["verification"]["profile"] == "baseline"
    assert state["settings_restore"]["staged_profile"] == stage.name
    profile = series.verify_state.call_args.args[2]
    assert profile == series.read(stage / "profile-state.json")  # verified against the staged build, not the old one
    boundary = state["b2_boundary_stop"]
    assert (boundary["stopped_attempt"], boundary["next"], boundary["rule"]) == (
        FOURTH, "B2-C2d-1-attempt-5", series.BOUNDARY_RULE)
    event = state["audit"][-1]
    assert (event["kind"], event["stopped_attempt"], event["reason"]) == (series.BOUNDARY_EVENT, FOURTH, QUOTE)
    assert event["blocked"] == before["blocked"] and not h.run.called
    assert idle_product  # the stop checked that the product is idle
    _refused(h, cli, ["--stop-at-b2-boundary", "--grant-reason", QUOTE], "blocked by that attempt's cleanup")
    # The documented prepared clear, rebind and resume follow.
    cli("--clear-safety-stop", "--prepare-b2-build")
    cleared = series.read(path)
    assert cleared["pending_b2_build"] and "blocked" not in cleared and "status" not in cleared
    assert cleared["audit"][-1]["stopped_attempt"] == "before B2-C2d-1-attempt-5"
    cli("--rebind-b2")
    rebound = series.read(path)
    binding = rebound["columns"]["C2"]["b2_build"]
    assert FOURTH in binding["retained_attempts"]
    h.failure = None
    assert cli("--column", "C2") is None
    state = series.read(path)
    assert state["awaiting_clock_audit"] == "B2-C2d-1-attempt-5"
    fifth = series.read(h.out / "B2-C2d-1-attempt-5" / "liveprobe.json")
    assert fifth["marks"]["deadline"] - fifth["marks"]["injection"] == series.B2_RUN_CAP_SECONDS
    assert h.run.call_count == 1


@pytest.mark.parametrize("defect, match", [
    ("no_evidence", "operator settlement evidence"),
    ("no_audit", "clock decision"),
    ("next_exists", "no dispatch or fault journal"),
    ("journal", "no dispatch or fault journal"),
    ("pending_audit", "every B2 attempt indexed"),
    ("stage_profile", "staged settings profile differs"),
    ("baseline_mismatch", "does not match"),
    ("c1", "active, audited C2 or C3"),
    ("busy", "workload guards remain"),
])
def test_boundary_stop_fails_closed(attempt4_stalled, defect, match, monkeypatch):
    h, cli = attempt4_stalled
    if defect == "busy":
        def busy(_product):
            raise RuntimeError("product work or evaluation workload guards remain")
        monkeypatch.setattr(series, "require_product_idle", busy)
    path = h.out / "series.json"
    if defect != "no_evidence":
        _evidence(h)
    if defect != "no_audit":
        _audit(h, FOURTH, "invalid")
    stage = _stage(h, index=1, digit="3")
    if defect == "next_exists":
        (h.out / "B2-C2d-1-attempt-5").mkdir()
    elif defect == "journal":
        publish_json(h.out / FOURTH / "fault-journal.json", {"state": "unrestored"})
    elif defect == "pending_audit":
        state = series.read(path)
        state["awaiting_clock_audit"] = FOURTH
        publish_json(path, state)
    elif defect == "stage_profile":
        profile = series.read(stage / "profile-state.json")
        profile["images"]["api"] = {"namespace": "elsewhere"}
        publish_json(stage / "profile-state.json", profile)
    elif defect == "baseline_mismatch":
        series.verify_state.side_effect = RuntimeError("running API does not match the captured baseline config")
    elif defect == "c1":
        state = series.read(path)
        state["active_column"] = "C1"
        publish_json(path, state)
    _refused(h, cli, ["--stop-at-b2-boundary", "--grant-reason", QUOTE], match)


def test_boundary_location_rechecks_the_record(settled):
    h, cli, _ = settled
    path = h.out / "series.json"
    cli("--stop-at-b2-boundary", "--grant-reason", QUOTE)
    state = series.read(path)
    state["b2_boundary_stop"]["next"] = "B2-C2d-1-attempt-6"
    publish_json(path, state)
    _refused(h, cli, ["--clear-safety-stop", "--prepare-b2-build"], "operator-settled boundary differs")
