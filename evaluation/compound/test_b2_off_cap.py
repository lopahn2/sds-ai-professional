"""Closing-62: the owner's raised B2 off-attempt cap for C2 and C3 (2026-12-14)."""

import pytest

from . import b2_epoch, b2_off_cap as cap, series
from .artifacts import publish_json
from .test_b2_build_all_columns import _audit, c2_stopped  # noqa: F401 - c2_stopped is a fixture.
from .test_strategy_hints_and_b2_restart import REASON as RESTART_REASON, _refused, c2_on_stopped  # noqa: F401

QUOTE = "Owner 2026-12-14 ~00:50 KST: 끔시도 오늘 나 자야하니까 5번까지 상한 늘리고 (closing-62)"
OFF, ON = "B2-C2d-1", "B2-C2d-2"


def _state(column="C2", epochs=1, rows=()):
    return {"active_column": column, "columns": {column: {"b2_epochs": [{"epoch": n + 1} for n in range(epochs)]}},
            "attempts": list(rows), "audit": []}


def _record(state, **overrides):
    args = {"column": state["active_column"], "slot_id": f"B2-{state['active_column']}d-1", "base": series.MAX_ATTEMPTS,
            "reason": QUOTE, "clock": lambda: 100.0, "user": "planner"} | overrides
    return cap.record_off_cap(state, **args)


# The rule on a plain state.

def test_raise_adds_the_extra_attempts_of_the_current_epoch_only():
    state = _state()
    record = _record(state)
    assert (record["cap"], record["base"], record["epoch"], record["rule"], record["reason"]) == (
        5, series.MAX_ATTEMPTS, 1, cap.OFF_CAP_RULE, QUOTE)
    assert cap.raised_attempts(state, OFF, series.MAX_ATTEMPTS) == 2
    assert cap.raised_attempts(state, ON, series.MAX_ATTEMPTS) == 0
    event = state["audit"][-1]
    assert (event["kind"], event["cap"], event["owner_decision"]) == (cap.OFF_CAP_EVENT, 5, cap.OFF_CAP_QUOTE)
    # A later epoch restart does not carry the raise.
    state["columns"]["C2"]["b2_epochs"].append({"epoch": 2})
    assert cap.raised_attempts(state, OFF, series.MAX_ATTEMPTS) == 0


def test_c3_raise_applies_without_an_epoch():
    state = _state("C3", epochs=0)
    _record(state)
    assert cap.raised_attempts(state, "B2-C3d-1", series.MAX_ATTEMPTS) == 2


@pytest.mark.parametrize("change, match", [
    ({"reason": "owner wants more attempts tonight, please"}, "quote the owner's decision"),
    ({"reason": "short"}, "10-500 characters"),
    ({"column": "C1", "slot_id": "B2-C1d-1"}, "active C2 or C3"),
    ({"column": "C3", "slot_id": "B2-C3d-1"}, "active C2 or C3"),
    ({"cap": 6}, "at most 5"),
    ({"cap": 3}, "above 3"),
    ({"cap": True}, "above 3"),
    ({"cap": "5"}, "above 3"),
])
def test_raise_fails_closed(change, match):
    state = _state()
    before = repr(state)
    with pytest.raises(ValueError, match=match):
        _record(state, **change)
    assert repr(state) == before


def test_raise_is_refused_twice_after_a_valid_off_row_and_after_exhaustion():
    state = _state()
    _record(state)
    with pytest.raises(ValueError, match="already raised"):
        _record(state)
    valid = _state(rows=[{"slot_id": OFF, "valid": True, "directory": "B2-C2d-1-attempt-8"}])
    with pytest.raises(ValueError, match="valid attempt"):
        _record(valid)
    retired = _state(rows=[{"slot_id": OFF, "valid": True, b2_epoch.EPOCH_KEY: 1}])
    assert _record(retired)["cap"] == 5  # a retired valid row belongs to an earlier epoch.
    blocked = _state() | {"blocked": f"{series.RERUN_LIMIT}{OFF}"}
    with pytest.raises(ValueError, match="before the attempt budget is exhausted"):
        _record(blocked)


# The CLI on the restarted C2 series.

def test_cli_raises_the_c2_off_cap_after_the_hint_restart(c2_on_stopped):
    h, cli = c2_on_stopped
    path = h.out / "series.json"
    _audit(h, "B2-C2d-2-attempt-1", "valid")
    cli("--restart-b2-under-hints", "--grant-reason", RESTART_REASON)
    _refused(h, cli, ["--raise-b2-off-cap", "--grant-reason", "owner wants more attempts tonight, please"],
             "quote the owner's decision")
    before = series.read(path)
    assert series.granted_attempts(before, OFF) == 0
    cli("--raise-b2-off-cap", "--grant-reason", QUOTE)
    state = series.read(path)
    record, = state["b2_off_caps"]
    assert (record["column"], record["slot_id"], record["cap"], record["epoch"]) == ("C2", OFF, 5, 1)
    assert state["audit"][-1]["kind"] == cap.OFF_CAP_EVENT
    # Only the cap record and its audit event were added; status, settings and attempts are unchanged.
    assert {key: value for key, value in state.items() if key not in ("b2_off_caps", "audit")} == {
        key: value for key, value in before.items() if key != "audit"}
    assert state["audit"][:-1] == before["audit"]
    assert series.granted_attempts(state, OFF) == 2 and series.granted_attempts(state, ON) == 0
    off = b2_epoch.current_rows(row for row in state["attempts"] if row["slot_id"] == OFF)
    assert series.remaining_attempts(off, True, series.granted_attempts(state, OFF)) == 5
    # Three invalid off rows in the epoch leave two more under the raised cap, and none under the old one.
    spent = [{"slot_id": OFF, "valid": False}] * 3
    assert series.remaining_attempts(spent, True, series.granted_attempts(state, OFF)) == 2
    assert series.remaining_attempts(spent, True, 0) == 0
    _refused(h, cli, ["--raise-b2-off-cap", "--grant-reason", QUOTE], "already raised")


def test_a_cap_raised_before_the_restart_is_not_carried(c2_on_stopped):
    h, cli = c2_on_stopped
    path = h.out / "series.json"
    _audit(h, "B2-C2d-2-attempt-1", "valid")
    state = series.read(path)
    state["b2_off_caps"] = [{"column": "C2", "slot_id": OFF, "cap": 5, "epoch": 0, "rule": cap.OFF_CAP_RULE}]
    assert series.granted_attempts(state, OFF) == 2
    publish_json(path, state)
    cli("--restart-b2-under-hints", "--grant-reason", RESTART_REASON)
    assert series.granted_attempts(series.read(path), OFF) == 0


# Review fixes (closing-62 round 2).

def test_the_audit_event_carries_the_keys_the_report_renders(tmp_path):
    from . import extract
    state = _state(rows=[{"slot_id": OFF, "valid": False, "directory": "B2-C2d-1-attempt-7"}])
    _record(state)
    event = state["audit"][-1]
    assert (event["stopped_attempt"], event["reason"]) == ("B2-C2d-1-attempt-7", QUOTE)
    fresh = _state("C3", epochs=0)
    _record(fresh)
    assert fresh["audit"][-1]["stopped_attempt"] is None
    # The report table renders every audit event; run the same row expression extract uses.
    rows = [(e["kind"], e["at"], e["stopped_attempt"], e["reason"], "root") for e in state["audit"] + fresh["audit"]]
    assert extract._table(("Event", "Time", "Stopped attempt", "Reason", "Series"), rows)


def test_raise_is_refused_while_a_prepared_build_waits():
    state = _state() | {"pending_b2_build": {"stage": "b2-build-C2-2"}}
    with pytest.raises(ValueError, match="prepared B2 build"):
        _record(state)


def test_the_raised_cap_is_absolute_with_live_grants():
    state = _state("C3", epochs=0, rows=[{"slot_id": "B2-C3d-1", "directory": "B2-C3d-1-attempt-3", "valid": False}])
    state["b2_attempt_grants"] = [{"slot_id": "B2-C3d-1", "after_attempt": "B2-C3d-1-attempt-3"}]
    assert series.granted_attempts(state, "B2-C3d-1") == 1
    _record(state)
    assert series.granted_attempts(state, "B2-C3d-1") == 2  # cap 5 in all, not 6
