"""Closing-60: the owner's strategy hints and the C2 B2 restart under them ("지금 힌트 넣고 C2 B2 재실행").

The flow fixture rebuilds the live C2 shape of 2026-12-13 in scratch: closing-56's refused and stopped off attempts, the
rebound build, a valid off arm, then the on arm's attempt 1 safety-stopped by the planner, indexed and awaiting its
clock audit, the baseline restored and verified."""

from contextlib import nullcontext
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from . import b2_epoch, cases_d, columns, extract, operator_policy, series, strategy_hints as hints
from .artifacts import publish_json
from .columns import STEPS
from .scenario_registry import load_registry
from .test_b2_build_all_columns import _audit, _run_valid_arm, _stage, c2_stopped  # noqa: F401 - c2_stopped is a fixture.
from .test_fair_harness import Clock
from .test_ride_out_and_final_grant import CONTROL_FINGERPRINT, make_manager

REASON = "Owner 2026-12-13 ~22:50 KST: 지금 힌트 넣고 C2 B2 재실행 (both arms, same hints, closing-60)"
ORIGINAL = {name: getattr(operator_policy, name) for name in ("HINTS", "next_hint", "_answer", "operate")}
NEW_KEYS = ["current_roles", "writer_routing", "access_rule", "client_connections", "combined_change", "permitted_scope"]
ALL_SOURCES = ("previous_container_logs", "related_logs", "database_activity", "configmap", "retained_events", "source",
               "metrics")


def _restored():
    return all(getattr(operator_policy, name) is value for name, value in ORIGINAL.items())


# The hint texts and their order.

def test_six_strategy_hints_follow_the_original_seven_in_order():
    assert hints.STRATEGY_KEYS == tuple(NEW_KEYS)
    assert len(ORIGINAL["HINTS"]) == 7 and not set(NEW_KEYS) & {key for key, _ in ORIGINAL["HINTS"]}
    with hints.strategy_hints(True):
        assert operator_policy.HINTS[:7] == ORIGINAL["HINTS"]
        assert [key for key, _ in operator_policy.HINTS[7:]] == NEW_KEYS
    assert _restored()
    record = hints.rule_record()
    assert record["rule"] == hints.HINT_RULE and record["hints"] == NEW_KEYS and record["attempts"] == []
    assert record["preferred_reasons"] == ["no_confident_plan", "same_cause_repeated", "observation_needed"]


def test_strategy_hints_name_no_case_identifier():
    registry = load_registry()
    cases_d.register(registry)
    identifiers = [*registry, *(value for name in registry for value in registry[name].unique_identifiers)]
    # Count only, so that a failure never prints a case value.
    leaks = sum(value.casefold() in text.casefold() for _, text in hints.STRATEGY_HINTS for value in identifiers)
    assert leaks == 0


@pytest.mark.parametrize("fails", [False, True])
def test_install_restores_the_frozen_policy_on_every_path(fails):
    with pytest.raises(RuntimeError, match="boom") if fails else nullcontext():
        with hints.strategy_hints(True) as state:
            assert operator_policy.next_hint.hint_rule == hints.HINT_RULE and state is not None
            with pytest.raises(RuntimeError, match="already installed"):
                with hints.strategy_hints(True):
                    pass
            assert operator_policy.next_hint.hint_rule == hints.HINT_RULE  # The refused nesting changed nothing.
            if fails:
                raise RuntimeError("boom")
    assert _restored()
    with hints.strategy_hints(False) as state:
        assert state is None and _restored()


def _operate(reason, sources, rounds_wanted, rag="off"):
    """Drive the frozen operate() with a fake incident API; every hint is offered as an accepted free answer."""
    clock, rounds = Clock(), []
    state = {"evidence": [{"source": source, "payload": {"rows": [source]}} for source in sources]}

    def api(path, body=None):
        if body is not None:
            return {"run_id": len(rounds)}
        if path.endswith("/plans"):
            return {"questions": [{"id": 100 + len(rounds), "status": "open", "reason_code": reason}]}
        return state

    with hints.strategy_hints(True):
        operator_policy.operate(9, {"settled": True, "rag": rag}, api=api, drive=lambda: {"settled": True},
                                recovered=lambda _: len(rounds) == rounds_wanted, safety_stop=lambda: False,
                                rounds=rounds, clock=clock.time, sleep=clock.sleep, deadline=clock.time() + 10 ** 6)
    assert _restored()
    return rounds


def test_after_full_coverage_each_strategy_hint_is_used_once_then_cycles_identically_for_both_arms():
    arms = [_operate("analysis_incomplete", ALL_SOURCES, 8, rag) for rag in ("off", "on")]
    assert arms[0] == arms[1]
    rounds = arms[0]
    assert [r["hint_key"] for r in rounds] == NEW_KEYS + NEW_KEYS[:2]
    assert all(r["decision_status"] == "accepted" for r in rounds)
    texts = dict(hints.STRATEGY_HINTS)
    assert all(r["decision"]["answer"] == texts[r["hint_key"]] for r in rounds)
    assert rounds[0]["coverage"] == [key for key, _ in ORIGINAL["HINTS"]]


def test_uncovered_original_hints_come_first_for_ordinary_questions():
    rounds = _operate("analysis_incomplete", (), 9)
    assert [r["hint_key"] for r in rounds] == ["previous_containers"] * 9  # The fake evidence never changes.
    rounds = _operate("analysis_incomplete", ALL_SOURCES[:6], 3)
    assert [r["hint_key"] for r in rounds] == ["metrics"] * 3


@pytest.mark.parametrize("reason", hints.PREFERRED_REASONS)
def test_preferred_reasons_take_the_next_unused_strategy_hint_first(reason):
    rounds = _operate(reason, (), 8)
    assert [r["hint_key"] for r in rounds] == NEW_KEYS + NEW_KEYS[:2]


def test_answer_wrapper_leaves_approvals_and_credentials_alone():
    with hints.strategy_hints(True):
        operator_policy.next_hint(set(), 0)
        question = {"id": 3, "status": "open", "reason_code": "no_confident_plan"}
        assert operator_policy.choose_action([{**question, "question": "Please provide the API key"}])["answer"] == (
            operator_policy.NO_CREDENTIALS)
        options = {**question, "answer_options": [{"label": "Proceed", "value": "yes"}]}
        assert operator_policy.choose_action([options])["answer"] == "yes"
        assert operator_policy.choose_action([question])["hint_key"] == "current_roles"
        ordinary = {**question, "reason_code": "analysis_incomplete"}
        assert operator_policy.choose_action([ordinary])["hint_key"] == "previous_containers"
    assert _restored()


# Where the hints are installed.

@pytest.mark.parametrize("column,phase,epoch,expected", [
    ("C3", "A", False, False), ("C3", "B1", False, False), ("C3", "B2", False, False), ("C2", "B2", True, True),
    ("C2", "B2", False, False), ("C2", "A", True, False), ("C1", "B2", True, False)])
@pytest.mark.parametrize("fails", [False, True])
def test_hints_are_recorded_and_installed_only_for_c3_and_restarted_c2_b2(tmp_path, column, phase, epoch, expected,
                                                                         fails):
    seen = []

    def run(_case, _rag, path, **options):
        seen.append((operator_policy.HINTS, operator_policy.next_hint, operator_policy._answer, operator_policy.operate))
        if fails:
            raise RuntimeError("runner failed")
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, column, run)
    slot = {**slot, "phase": phase}
    entry = {"b2_epochs": [{"epoch": 1, "rule": hints.HINT_RULE}]} if epoch else {}
    manager.state.update(active_column=column, columns={column: entry})
    name = f"{phase}-{column}-x-attempt-1"
    manager._record_activity_rule(slot, name)
    recorded = manager.state["columns"][column].get("hint_rule", {}).get("attempts", [])
    assert recorded == ([name] if expected else [])
    manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / name)
    (installed,) = seen
    if expected:
        assert len(installed[0]) == 13 and all(item.hint_rule == hints.HINT_RULE for item in installed[1:])
    else:
        assert installed == tuple(ORIGINAL.values())
    assert _restored()


# The restart.

@pytest.fixture
def c2_on_stopped(c2_stopped):
    h, cli = c2_stopped
    path = h.out / "series.json"
    _audit(h, "B2-C2d-1-attempt-2", "invalid")
    _stage(h)
    cli("--clear-safety-stop", "--prepare-b2-build")
    cli("--rebind-b2")
    _run_valid_arm(h, cli, "B2-C2d-1-attempt-3")
    # The planner stopped the on arm after injection, as on the host at 22:50.
    now = h.clock.now + series.GAP + 1
    h.failure = {"invalid_reason": series.SAFETY_STOP, "marks": {
        "cleaned": now + 600, "injection": now, "deadline": now + series.B2_RUN_CAP_SECONDS}}
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C2")
    state = series.read(path)
    stopped = state["attempts"][-1]
    assert (stopped["directory"], stopped["invalid_reason"], stopped["status"]) == (
        "B2-C2d-2-attempt-1", series.SAFETY_STOP, "invalidation_confirmed")
    assert stopped["stopped_receipt_sha256"] and "clock_audit_sha256" not in stopped
    assert state["awaiting_clock_audit"] == "B2-C2d-2-attempt-1" and "b2_slot_wait" not in state
    assert (state["status"], state["blocked"]) == ("safety_stop", series.SAFETY_STOP)
    assert state["settings_restore"]["verification"]["profile"] == "baseline"
    assert "hint_rule" not in state["columns"]["C2"]
    h.run.reset_mock()
    return h, cli


def _refused(h, cli, args, match):
    path = h.out / "series.json"
    before = path.read_bytes()
    with pytest.raises((ValueError, RuntimeError), match=match):
        cli(*args)
    assert path.read_bytes() == before and not h.run.called


def test_restart_reruns_both_arms_under_the_hints_and_completes(c2_on_stopped, monkeypatch):
    h, cli = c2_on_stopped
    path = h.out / "series.json"
    _audit(h, "B2-C2d-2-attempt-1", "valid")
    before = series.read(path)
    _refused(h, cli, ["--restart-b2-under-hints", "--grant-reason", "owner wants a rerun without the decision"],
             "quote the owner's decision")
    cli("--restart-b2-under-hints", "--grant-reason", REASON)
    state = series.read(path)
    entry = state["columns"]["C2"]
    old = [row["directory"] for row in before["attempts"] if row["phase"] == "B2" and row["column"] == "C2"]
    assert old == ["B2-C2d-1-attempt-1", "B2-C2d-1-attempt-2", "B2-C2d-1-attempt-3", "B2-C2d-2-attempt-1"]
    epoch, = entry["b2_epochs"]
    assert (epoch["epoch"], epoch["start_after"], epoch["rule"], epoch["reason"], epoch["retired"]) == (
        1, "B2-C2d-2-attempt-1", hints.HINT_RULE, REASON, old)
    assert epoch["budget"] == {"B2-C2d-1": series.MAX_ATTEMPTS, "B2-C2d-2": series.MAX_ATTEMPTS}
    rows = {row["directory"]: row for row in state["attempts"]}
    assert [row["directory"] for row in state["attempts"]] == [row["directory"] for row in before["attempts"]]
    assert all(rows[name][b2_epoch.EPOCH_KEY] == 1 for name in old)
    assert rows["B2-C2d-2-attempt-1"]["clock_audit_sha256"]
    assert entry["hint_rule"] == hints.rule_record()
    event = state["audit"][-1]
    assert (event["kind"], event["stopped_attempt"], event["reason"], event["blocked"], event["owner_decision"]) == (
        series.RESTART_EVENT, "B2-C2d-2-attempt-1", REASON, series.SAFETY_STOP, series.RESTART_QUOTE)
    assert state["status"] == "retryable_error" and state["settings_restore"] == before["settings_restore"]
    assert not {"blocked", "error", "awaiting_clock_audit", "b2_slot_wait"} & state.keys()
    assert "blocked" not in entry
    _refused(h, cli, ["--restart-b2-under-hints", "--grant-reason", REASON], "already restarted")
    # The resume re-applies the evaluation profile, then dispatches off attempt 4 with a fresh budget and the hints.
    order = []
    monkeypatch.setattr(series, "transition", Mock(side_effect=lambda *a: order.append(("transition", a[-1]))))
    run = h.run

    def dispatch(case, rag, out, **kwargs):
        order.append(("run", out.name, rag, kwargs["run_cap"], len(operator_policy.HINTS),
                      getattr(operator_policy.next_hint, "hint_rule", None)))
        return run(case, rag, out, **kwargs)
    h.run = Mock(side_effect=dispatch)
    assert cli("--column", "C2") is None
    assert order == [("transition", "evaluation"),
                     ("run", "B2-C2d-1-attempt-4", "off", series.B2_RUN_CAP_SECONDS, 13, hints.HINT_RULE)]
    assert _restored()
    paused = series.read(path)
    assert paused["awaiting_clock_audit"] == "B2-C2d-1-attempt-4" and "status" not in paused
    assert paused["columns"]["C2"]["hint_rule"]["attempts"] == ["B2-C2d-1-attempt-4"]
    _audit(h, "B2-C2d-1-attempt-4")
    order.clear()
    assert cli("--column", "C2") is None  # Indexes off attempt 4, then dispatches the on arm after the audit pause.
    assert order == [("run", "B2-C2d-2-attempt-2", "on", series.B2_RUN_CAP_SECONDS, 13, hints.HINT_RULE)]
    _audit(h, "B2-C2d-2-attempt-2")
    order.clear()
    cli("--column", "C2")
    assert order == []
    done = series.read(path)
    entry = done["columns"]["C2"]
    assert entry["completed"] == list(STEPS) and entry["hint_rule"]["attempts"] == [
        "B2-C2d-1-attempt-4", "B2-C2d-2-attempt-2"]
    b2 = [row for row in done["attempts"] if row["phase"] == "B2" and row["column"] == "C2"]
    assert [(row["directory"], row["valid"], row.get(b2_epoch.EPOCH_KEY), row.get("hint_rule")) for row in b2] == [
        ("B2-C2d-1-attempt-1", False, 1, None), ("B2-C2d-1-attempt-2", False, 1, None),
        ("B2-C2d-1-attempt-3", True, 1, None), ("B2-C2d-2-attempt-1", False, 1, None),
        ("B2-C2d-1-attempt-4", True, None, hints.HINT_RULE), ("B2-C2d-2-attempt-2", True, None, hints.HINT_RULE)]
    # Retired rows stay hashed as history; the result is the latest epoch's pair.
    for name in old + ["B2-C2d-1-attempt-4", "B2-C2d-2-attempt-2"]:
        assert entry["evidence_sha256"][f"{name}/liveprobe.json"] == columns.file_hash(h.out / name / "liveprobe.json")
    columns.verify_attempts(h.out, "C2", entry, done["attempts"], series.slots, h.spec["seed"], "eligible")
    extract._column_report(h.out, done)
    report = series.read(h.out / "metrics.json")
    runs = {r["directory"]: r for r in report["runs"] if r.get("phase") == "B2" and r.get("column") == "C2"}
    assert {name for name, r in runs.items() if r["b2_result"]} == {"B2-C2d-1-attempt-4", "B2-C2d-2-attempt-2"}
    assert set(runs) == set(old) | {"B2-C2d-1-attempt-4", "B2-C2d-2-attempt-2"}
    text = (h.out / "metrics.md").read_text()
    assert "superseded by B2 epoch 1" in text and series.RESTART_EVENT in text
    # The carried prefix (C3 continues in a fresh directory) accepts the epoch; a tampered history does not.
    stage = h.out / columns.b2_stage(0, "C2")
    prefix = columns.completed_prefix(h.out, series.effective_spec(series.read(stage / "source-spec.json")),
                                      series.slots, series.checked_spec)
    assert prefix["C2"]["b2_epochs"] == entry["b2_epochs"]
    damaged = series.read(path)
    del next(row for row in damaged["attempts"] if row["directory"] == "B2-C2d-1-attempt-3")[b2_epoch.EPOCH_KEY]
    with pytest.raises(ValueError, match="epoch history differs"):
        columns.verify_attempts(h.out, "C2", entry, damaged["attempts"], series.slots, h.spec["seed"], "eligible")


@pytest.mark.parametrize("defect,match", [
    ("wrong_column", "allowed for C2 only"), ("c1_attempt", "allowed for C2 only"), ("missing_quote", "quote the owner"),
    ("valid_on", "valid C2 B2 on attempt"), ("unaudited", "clock audit pending"), ("unaudited_earlier", "no clock audit"),
    ("pending_journal", "pending C2 B2 dispatch, fixture or journal"),
    ("pending_dispatch", "pending C2 B2 dispatch, fixture or journal"),
    ("unindexed_directory", "pending C2 B2 dispatch, fixture or journal"),
    ("safety_request", "remove the SAFETY_STOP"), ("not_stopped", "safety-stopped C2 B2"),
    ("baseline_pending", "verified baseline"), ("pending_build", "indexed and settled"),
    ("pending_invalidation", "indexed and settled"), ("unsettled", "settlement remains unconfirmed"),
    ("receipt_changed", "stopped B2 receipt differs"), ("not_eligible", "audited, eligible C2 B2 boundary")])
def test_restart_fails_closed(c2_on_stopped, defect, match):
    h, cli = c2_on_stopped
    path = h.out / "series.json"
    state = series.read(path)
    stopped = h.out / "B2-C2d-2-attempt-1"
    if defect != "unaudited":
        _audit(h, "B2-C2d-2-attempt-1", "valid")
    reason = "owner wants a rerun with hints, quoted loosely" if defect == "missing_quote" else REASON
    if defect == "wrong_column":
        state["active_column"] = "C3"
        state["columns"]["C3"] = {"completed": [], "blocked": series.SAFETY_STOP}
    elif defect == "c1_attempt":
        state["active_column"] = "C1"
        state["columns"]["C1"]["blocked"] = series.SAFETY_STOP
    elif defect == "valid_on":
        state["attempts"][-1]["valid"] = True
    elif defect == "unaudited_earlier":
        del state["attempts"][-2]["clock_audit_sha256"]
    elif defect == "pending_journal":
        publish_json(stopped / "fault-journal.json", {"state": "unrestored"})
    elif defect == "pending_dispatch":
        publish_json(stopped / "ready.json", {})
    elif defect == "unindexed_directory":
        (h.out / "B2-C2d-2-attempt-2").mkdir()
    elif defect == "safety_request":
        (h.out / "SAFETY_STOP").write_text("stop")
    elif defect == "not_stopped":
        state.pop("blocked")
    elif defect == "baseline_pending":
        state["settings_restore"] = {"status": "pending"}
    elif defect == "pending_build":
        state["pending_b2_build"] = {"new_build": {}}
    elif defect == "pending_invalidation":
        state["attempts"][-1]["status"] = "invalidation_pending"
    elif defect == "unsettled":
        receipt = series.read(stopped / "liveprobe.json")
        publish_json(stopped / "liveprobe.json", {**receipt, "settled": False})
        state["attempts"][-1]["stopped_receipt_sha256"] = columns.file_hash(stopped / "liveprobe.json")
    elif defect == "receipt_changed":
        state["attempts"][-1]["stopped_receipt_sha256"] = "0" * 64
    elif defect == "not_eligible":
        state["columns"]["C2"]["copy_verdict"] = "excluded"
    publish_json(path, state)
    _refused(h, cli, ["--restart-b2-under-hints", "--grant-reason", reason], match)
    if defect not in ("wrong_column", "c1_attempt"):
        assert "b2_epochs" not in series.read(path)["columns"]["C2"]


def test_no_grant_is_carried_into_the_restarted_epoch(c2_on_stopped):
    h, cli = c2_on_stopped
    _audit(h, "B2-C2d-2-attempt-1", "valid")
    state = series.read(h.out / "series.json")
    state["b2_attempt_grants"] = [{"slot_id": "B2-C2d-1", "after_attempt": "B2-C2d-1-attempt-2"}]
    assert series.granted_attempts(state, "B2-C2d-1") == 1
    publish_json(h.out / "series.json", state)
    cli("--restart-b2-under-hints", "--grant-reason", REASON)
    restarted = series.read(h.out / "series.json")
    assert series.granted_attempts(restarted, "B2-C2d-1") == 0
    off = b2_epoch.current_rows(row for row in restarted["attempts"] if row["slot_id"] == "B2-C2d-1")
    assert off == [] and series.remaining_attempts(off, True, 0) == series.MAX_ATTEMPTS


def test_control_modules_are_unchanged():
    assert columns.control_fingerprint() == CONTROL_FINGERPRINT
    directory = Path(columns.__file__).resolve().parent
    for module in columns.CONTROL_MODULES:
        head = subprocess.run(["git", "show", f"HEAD:evaluation/compound/{module}"], cwd=directory,
                              capture_output=True, check=False)
        if head.returncode == 0:
            assert head.stdout == (directory / module).read_bytes(), module
