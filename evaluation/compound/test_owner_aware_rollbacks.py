"""Closing-57: a LiveProbe-owned command's rollback is not operator activity in C2 and C3 (incident 2051)."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from . import columns, fair_run, operator_policy as policy, series
from .test_fair_harness import always

ORIGINAL = policy.audit_activity
PRINCIPAL = "local-operator"


def fake_api(events, commands=None, *, broken=None):
    calls = []

    def api(path):
        calls.append(path)
        if path.endswith("/commands"):
            if broken == "commands":
                raise RuntimeError("commands unavailable")
            return {"items": [{"id": cid, "actor": PRINCIPAL} for cid in (commands or [])]}
        if "/events?since=" in path:
            since = int(path.rsplit("=", 1)[1])
            return {"events": [event for event in events if event["seq"] > since][:500]}
        return {"audit": []}

    api.calls = calls
    return api


def rollback(seq, command_id, kind="command_rolled_back"):
    detail = {"status": "rolled_back"} if command_id is None else {"command_id": command_id, "status": "rolled_back"}
    return {"seq": seq, "kind": kind, "actor": "liveprobe", "detail": detail}


def audit(api):
    return series.owner_aware_audit(ORIGINAL)(api, 2051, [])


def test_plan_owned_rollback_is_dropped_and_activity_verifies():
    # Incident 2051: plan 428 executed as command 65 (liveprobe-ai, plan-owned); its auto rollback was RunEvent seq 55.
    api = fake_api([rollback(55, 65)], commands=[])
    with pytest.raises(RuntimeError, match="external_operator_intervention"):
        policy.verify_activity(ORIGINAL(api, 2051, []), [], PRINCIPAL)
    rows = audit(api)
    assert rows == []
    policy.verify_activity(rows, [], PRINCIPAL)


@pytest.mark.parametrize("kind", series.COMMAND_EVENTS)
def test_operator_owned_command_rollback_or_cancel_still_raises(kind):
    api = fake_api([rollback(55, 65, kind), rollback(56, 66, kind)], commands=[66])
    rows = audit(api)
    assert rows == [{"kind": kind, "actor": "liveprobe", "id": 56}]
    with pytest.raises(RuntimeError, match="external_operator_intervention"):
        policy.verify_activity(rows, [], PRINCIPAL)


def test_other_rows_are_kept_unchanged():
    message = {"seq": 3, "kind": "operator_message", "actor": PRINCIPAL, "detail": {"command_id": 65}}
    api = fake_api([message, rollback(55, 65)], commands=[])
    snapshot = [{"kind": "answer", "actor": PRINCIPAL, "id": 4, "answer": "yes"}]
    rows = series.owner_aware_audit(ORIGINAL)(api, 2051, snapshot)
    assert rows == [snapshot[0], {"kind": "operator_message", "actor": PRINCIPAL, "id": 3}]


def test_events_are_paged_past_five_hundred():
    events = [{"seq": n, "kind": "agent_progress", "actor": "liveprobe", "detail": {}} for n in range(1, 1200)]
    events += [rollback(1200, 65), rollback(1201, 77)]
    api = fake_api(events, commands=[77])
    rows = audit(api)
    assert rows == [{"kind": "command_rolled_back", "actor": "liveprobe", "id": 1201}]
    pages = [path for path in api.calls if "/events?since=" in path]
    assert pages.count("/api/incidents/2051/events?since=1000") == 2  # Original and wrapper both page.


@pytest.mark.parametrize("case", ["commands", "no_command_id", "bad_items"])
def test_fails_closed(case):
    if case == "commands":
        api = fake_api([rollback(55, 65)], broken="commands")
    elif case == "no_command_id":
        api = fake_api([rollback(55, None)], commands=[])
    else:
        base = fake_api([rollback(55, 65)])

        def api(path):
            return {"items": {"id": 1}} if path.endswith("/commands") else base(path)
    rows = audit(api)
    assert rows == [{"kind": "command_rolled_back", "actor": "liveprobe", "id": 55}]
    with pytest.raises(RuntimeError, match="external_operator_intervention"):
        policy.verify_activity(rows, [], PRINCIPAL)


def test_fair_run_reads_the_module_attribute_at_call_time():
    source = Path(fair_run.__file__).read_text()
    assert "operator_policy.audit_activity(arm._api" in source
    assert "from .operator_policy import audit_activity" not in source


def make_manager(tmp_path, column, run):
    slot = next(s for s in series.slots("A", 1) if s["scenario"] == (column or "C1") + "c")
    slot = {**slot, "build": {"api": "image"}, "run_cap_seconds": 123}
    if column:
        slot["column"] = column
    manager = series.Series({"run_cap_seconds": 123}, tmp_path, {slot["scenario"]: always(slot["scenario"])},
                            Mock(), run=run, absent=Mock())
    manager._guard = Mock()
    return manager, slot


@pytest.mark.parametrize("column", ["C2", "C3"])
def test_wrapper_is_installed_for_c2_and_c3_attempts_and_restored(tmp_path, column):
    seen = []

    def run(_case, _rag, path, **_options):
        seen.append(policy.audit_activity)
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, column, run)
    manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / "attempt")
    installed, = seen
    assert installed is not ORIGINAL and installed.activity_rule == series.ACTIVITY_RULE
    assert policy.audit_activity is ORIGINAL


def test_wrapper_is_restored_when_the_attempt_raises(tmp_path):
    seen = []

    def run(_case, _rag, path, **_options):
        seen.append(policy.audit_activity)
        raise RuntimeError("runner failed")

    manager, slot = make_manager(tmp_path, "C2", run)
    row = manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / "attempt")
    assert row["invalid_reason"] == "runner failed"
    assert seen[0] is not ORIGINAL
    assert policy.audit_activity is ORIGINAL


def test_context_manager_restores_on_error():
    with pytest.raises(KeyError):
        with series.owner_aware_rollbacks("C3") as active:
            assert active is True and policy.audit_activity is not ORIGINAL
            raise KeyError("x")
    assert policy.audit_activity is ORIGINAL


@pytest.mark.parametrize("column", ["C1", None])
def test_wrapper_is_not_installed_for_c1(tmp_path, column):
    seen = []

    def run(_case, _rag, path, **_options):
        seen.append(policy.audit_activity)
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, column, run)
    manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / "attempt")
    assert seen == [ORIGINAL]
    with series.owner_aware_rollbacks(column) as active:
        assert active is False and policy.audit_activity is ORIGINAL


@pytest.mark.parametrize("column", ["C1", "C2"])
def test_attempt_row_records_the_rule_only_for_dispatched_c2_c3_attempts(tmp_path, column):
    def run(_case, _rag, path, **_options):
        path.mkdir()
        return {"settled": True, "marks": {"cleaned": 1}, "rag": "off"}

    manager, slot = make_manager(tmp_path, column, run)
    manager.state["columns"] = {column: {}}
    assert manager._run_slot(slot) is None
    attempt, = manager.state["attempts"]
    assert attempt["valid"] is True
    saved = json.loads((tmp_path / "series.json").read_text())
    if column == "C2":
        assert attempt["activity_rule"] == series.ACTIVITY_RULE
        assert saved["columns"]["C2"]["activity_rule"] == {"rule": series.ACTIVITY_RULE,
                                                           "attempts": [attempt["directory"]]}
    else:
        assert "activity_rule" not in attempt and "activity_rule" not in saved["columns"]["C1"]


def test_an_indexed_receipt_from_before_the_rule_is_not_marked(tmp_path):
    run = Mock()
    manager, slot = make_manager(tmp_path, "C2", run)
    manager.state["columns"] = {"C2": {}}
    directory = tmp_path / f"{slot['slot_id']}-attempt-1"
    directory.mkdir()
    (directory / "liveprobe.json").write_text(json.dumps({"settled": True, "marks": {"cleaned": 1}}))
    manager._run_slot(slot)
    run.assert_not_called()
    attempt, = manager.state["attempts"]
    assert "activity_rule" not in attempt


# Computed at main 0411756, before closing-57; the 17 frozen control modules must stay byte-identical.
CONTROL_FINGERPRINT = "af4220676a689f5b6e8056f8a5fcc31383edeea1df5386e6d1f5a9dca0054702"


def test_control_modules_are_unchanged():
    assert columns.control_fingerprint() == CONTROL_FINGERPRINT
    directory = Path(columns.__file__).resolve().parent
    for module in columns.CONTROL_MODULES:
        head = subprocess.run(["git", "show", f"HEAD:evaluation/compound/{module}"], cwd=directory,
                              capture_output=True, check=False)
        if head.returncode == 0:
            assert head.stdout == (directory / module).read_bytes(), module
