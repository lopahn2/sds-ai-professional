"""Closing-61: an unapplied read-only dependency step is not an unknown write in C2 and C3 (incident 2058)."""

import copy
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from . import columns, fair_run, read_effects, receipts, series

ORIGINAL = receipts.product_receipts
POD = {"kind": "Pod", "namespace": "dev", "name": "shop-db-node-0", "uid": "pod-0"}
HBA_POD = {"kind": "Pod", "namespace": "dev", "name": "shop-db-node-2", "uid": "pod-2"}
HBA_RULE = {"type": "host", "database": "shop", "user": "shop", "address": "10.42.0.0/16", "method": "md5"}
UNKNOWN_WRITE = "unknown dependency write outcome"


def read_step():
    # product_snapshot projects every dependency step as {rule, position, resource}; a read has no rule.
    return {"rule": None, "position": None, "resource": dict(POD)}


def hba_step():
    return {"rule": dict(HBA_RULE), "position": 1, "resource": dict(HBA_POD)}


def read_effect(index, outcome="applied", step="sql_read", **extra):
    effect = {"index": index, "step": step, "target": "shop-db-node-0", "status": outcome, "outcome": outcome,
              "ok": outcome == "applied", **extra}
    if outcome == "applied":
        effect["diagnostic_read"] = True
    return effect


def snapshot_2058():
    # Incident 2058, plan 632 (diagnosed): six sql_read steps; index 3 failed in PostgreSQL and was recorded unknown.
    effects = [read_effect(i) for i in range(6)]
    effects[3] = read_effect(3, "unknown", error="dependency_command_unconfirmed")
    plans = [{"id": 632, "status": "diagnosed", "at": 10, "execution": {"kubernetes": None, "dependency": effects},
              "rollback": None, "dependency_steps": [read_step() for _ in range(6)], "command": None},
             {"id": 634, "status": "superseded", "at": 11, "execution": None, "rollback": None,
              "dependency_steps": [], "command": None}]
    return {"plans": plans, "actions": [], "application_jobs": []}


def wrapped():
    return read_effects.read_aware_receipts(ORIGINAL)


def test_incident_2058_unknown_read_no_longer_raises_and_the_snapshot_is_untouched():
    snapshot = snapshot_2058()
    before = copy.deepcopy(snapshot)
    with pytest.raises(RuntimeError, match=UNKNOWN_WRITE):
        ORIGINAL(snapshot)
    assert wrapped()(snapshot) == ()
    assert snapshot == before


@pytest.mark.parametrize("kind", read_effects.READ_ONLY_STEP_KINDS)
@pytest.mark.parametrize("outcome", ["unknown", "not_sent", "failed", "intent"])
def test_unapplied_read_only_effects_do_not_raise(kind, outcome):
    effect = ({"index": 0, "step": kind, "target": "shop-db-node-0", "state": "intent"} if outcome == "intent"
              else read_effect(0, outcome, step=kind))
    plan = {"id": 1, "status": "diagnosed", "at": 5, "execution": {"dependency": [effect]},
            "dependency_steps": [read_step()], "command": None}
    snapshot = {"plans": [plan], "application_jobs": []}
    assert wrapped()(snapshot) == ()
    assert read_effects.read_only_unapplied(plan, effect) is True


def test_diagnostic_read_not_sent_does_not_raise():
    effect = read_effect(0, "not_sent", step="diagnostic_read", error="dependency_writes_disabled")
    snapshot = {"plans": [{"id": 1, "at": 5, "execution": {"dependency": [effect]},
                           "dependency_steps": [read_step()]}], "application_jobs": []}
    assert wrapped()(snapshot) == ()


def test_applied_reads_are_kept_for_the_frozen_rule():
    plan = snapshot_2058()["plans"][0]
    assert not any(read_effects.read_only_unapplied(plan, e) for e in plan["execution"]["dependency"] if e["ok"])


@pytest.mark.parametrize("state", [{"outcome": "unknown"}, {"state": "intent"}])
@pytest.mark.parametrize("kind", ["hba_rule", "sql_config", "session_terminate"])
def test_unknown_write_capable_step_still_raises(kind, state):
    effect = {"index": 0, "step": kind, "target": "shop-db-node-2", **state}
    snapshot = {"plans": [{"id": 1, "at": 5, "execution": {"dependency": [effect]},
                           "dependency_steps": [hba_step() if kind == "hba_rule" else read_step()]}],
                "application_jobs": []}
    with pytest.raises(RuntimeError, match=UNKNOWN_WRITE):
        wrapped()(snapshot)


def test_unknown_hba_after_an_unknown_read_still_raises_and_an_applied_hba_is_still_receipted():
    snapshot = snapshot_2058()
    plan = snapshot["plans"][0]
    plan["dependency_steps"].append(hba_step())
    plan["execution"]["dependency"].append({"index": 6, "step": "hba_rule", "outcome": "unknown"})
    with pytest.raises(RuntimeError, match=UNKNOWN_WRITE):
        wrapped()(snapshot)
    plan["execution"]["dependency"][-1] = {"index": 6, "step": "hba_rule", "outcome": "applied", "at": 12}
    row, = wrapped()(snapshot)
    assert (row["id"], row["kind"], row["resource"], row["rule"]) == ("plan:632:hba:6", "hba", HBA_POD, HBA_RULE)


@pytest.mark.parametrize("step", [None, "", "SQL_READ", "sql_write", "hba_rule", ["sql_read"]])
def test_unknown_or_missing_step_kind_still_raises(step):
    effect = {"index": 0, "outcome": "unknown"} if step is None else {"index": 0, "step": step, "outcome": "unknown"}
    snapshot = {"plans": [{"id": 1, "at": 5, "execution": {"dependency": [effect]},
                           "dependency_steps": [read_step()]}], "application_jobs": []}
    with pytest.raises(RuntimeError, match=UNKNOWN_WRITE):
        wrapped()(snapshot)


@pytest.mark.parametrize("index", [1, 6, -1, True, "0", None, 0.0])
def test_index_out_of_range_or_malformed_still_raises(index):
    effect = {"step": "sql_read", "outcome": "unknown"} if index is None else {
        "index": index, "step": "sql_read", "outcome": "unknown"}
    snapshot = {"plans": [{"id": 1, "at": 5, "execution": {"dependency": [effect]},
                           "dependency_steps": [read_step()]}], "application_jobs": []}
    with pytest.raises(RuntimeError, match=UNKNOWN_WRITE):
        wrapped()(snapshot)


@pytest.mark.parametrize("entry", [
    "missing_list", "not_a_list", None, "sql_read", {"rule": dict(HBA_RULE), "position": None},
    {"rule": None, "position": 1}, {"rule": None, "position": None, "type": "hba_rule"}])
def test_a_plan_step_entry_that_does_not_corroborate_a_read_still_raises(entry):
    effect = {"index": 0, "step": "sql_read", "outcome": "unknown"}
    plan = {"id": 1, "at": 5, "execution": {"dependency": [effect]}}
    if entry == "not_a_list":
        plan["dependency_steps"] = {"0": read_step()}
    elif entry != "missing_list":
        plan["dependency_steps"] = [entry]
    with pytest.raises(RuntimeError, match=UNKNOWN_WRITE):
        wrapped()(snapshot := {"plans": [plan], "application_jobs": []})
    assert snapshot["plans"][0]["execution"]["dependency"] == [effect]


def test_a_matching_step_type_in_the_plan_entry_is_accepted():
    effect = {"index": 0, "step": "sql_read", "outcome": "unknown"}
    plan = {"id": 1, "at": 5, "execution": {"dependency": [effect]},
            "dependency_steps": [{**read_step(), "type": "sql_read"}]}
    assert wrapped()({"plans": [plan], "application_jobs": []}) == ()


def test_other_frozen_checks_are_unchanged():
    snapshot = snapshot_2058()
    snapshot["plans"][0]["status"] = "reconciliation_required"
    with pytest.raises(RuntimeError, match="unknown remediation write outcome"):
        wrapped()(snapshot)
    snapshot = snapshot_2058()
    snapshot["application_jobs"] = [{"write_outcome": "unknown"}]
    with pytest.raises(RuntimeError, match="unknown Application write outcome"):
        wrapped()(snapshot)


def test_a_filter_failure_falls_back_to_the_frozen_rule(monkeypatch):
    monkeypatch.setattr(read_effects, "filtered", Mock(side_effect=TypeError("unreadable")))
    with pytest.raises(RuntimeError, match=UNKNOWN_WRITE):
        wrapped()(snapshot_2058())


def test_read_only_kinds_match_the_product_classification():
    from liveprobe.app import dependency_exec

    product_reads = set(dependency_exec.STEP_TYPES) - dependency_exec.WRITE_TYPES
    assert product_reads == {"sql_read"} and product_reads <= set(read_effects.READ_ONLY_STEP_KINDS)
    assert not dependency_exec.WRITE_TYPES & set(read_effects.READ_ONLY_STEP_KINDS)


def test_fair_run_resolves_product_receipts_through_the_module_attribute():
    source = Path(fair_run.__file__).read_text()
    assert "receipts.product_receipts(data)" in source
    assert "from .receipts import" not in source and "import product_receipts" not in source


def make_manager(tmp_path, column, run):
    from .test_fair_harness import always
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
    seen, results = [], []

    def run(_case, _rag, path, **_options):
        seen.append(receipts.product_receipts)
        results.append(fair_run.receipts.product_receipts(snapshot_2058()))
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, column, run)
    row = manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / "attempt")
    assert row == {"settled": True, "marks": {"cleaned": 1}} and results == [()]
    installed, = seen
    assert installed is not ORIGINAL and installed.read_effect_rule == read_effects.READ_EFFECT_RULE
    assert receipts.product_receipts is ORIGINAL


def test_wrapper_is_restored_when_the_attempt_raises(tmp_path):
    seen = []

    def run(_case, _rag, path, **_options):
        seen.append(receipts.product_receipts)
        raise RuntimeError("runner failed")

    manager, slot = make_manager(tmp_path, "C2", run)
    row = manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / "attempt")
    assert row["invalid_reason"] == "runner failed"
    assert seen[0] is not ORIGINAL
    assert receipts.product_receipts is ORIGINAL


def test_context_manager_restores_on_error_and_refuses_nesting():
    with pytest.raises(KeyError):
        with read_effects.read_effects("C3") as active:
            assert active is True and receipts.product_receipts is not ORIGINAL
            with pytest.raises(RuntimeError, match="already installed"):
                with read_effects.read_effects("C2"):
                    pass
            assert receipts.product_receipts.read_effect_rule == read_effects.READ_EFFECT_RULE
            raise KeyError("x")
    assert receipts.product_receipts is ORIGINAL


@pytest.mark.parametrize("column", ["C1", None])
def test_wrapper_is_not_installed_for_c1(tmp_path, column):
    seen = []

    def run(_case, _rag, path, **_options):
        seen.append(receipts.product_receipts)
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, column, run)
    manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / "attempt")
    assert seen == [ORIGINAL]
    with read_effects.read_effects(column) as active:
        assert active is False and receipts.product_receipts is ORIGINAL
    with pytest.raises(RuntimeError, match=UNKNOWN_WRITE):
        receipts.product_receipts(snapshot_2058())


@pytest.mark.parametrize("column", ["C1", "C2", "C3"])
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
    if column in ("C2", "C3"):
        assert attempt["read_effect_rule"] == read_effects.READ_EFFECT_RULE
        assert saved["columns"][column]["read_effect_rule"] == {**read_effects.rule_record(),
                                                                "attempts": [attempt["directory"]]}
        assert attempt["activity_rule"] == series.ACTIVITY_RULE
    else:
        assert "read_effect_rule" not in attempt and "read_effect_rule" not in saved["columns"]["C1"]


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
    assert "read_effect_rule" not in attempt
    assert "read_effect_rule" not in manager.state["columns"]["C2"]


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
