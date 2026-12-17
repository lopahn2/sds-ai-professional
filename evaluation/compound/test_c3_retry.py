"""Closing-68: C3 retry under the C3 strategy hints, the A cap and the grader metrics ride-out."""

import copy
import re

import pytest

from . import c3_retry, cases_d, columns, common_grader, operator_policy, series, strategy_hints as hints
from .scenario_registry import load_registry
from .test_ride_out_and_final_grant import CONTROL_FINGERPRINT, make_manager

REASON = ("Owner 2026-12-14 ~16:57 KST: 힌트 추가 + 재시도 허가; ~17:02 KST: B2 양쪽에도 넣기 "
          "(C3 hints in A, B1 and both B2 arms; three further C3 A attempts; grader ride-out)")
C3_KEYS = ["caller_named", "damp_caller_retries", "capacity_is_not_enough", "runtime_cpu", "stronger_damping",
           "permitted_scope"]
ORIGINAL = {name: getattr(operator_policy, name) for name in ("HINTS", "next_hint", "_answer", "operate")}
ORIGINAL_GRADE = common_grader.grade
ALL_SOURCES = ("previous_container_logs", "related_logs", "database_activity", "configmap", "retained_events", "source",
               "metrics")


def _restored():
    return (all(getattr(operator_policy, name) is value for name, value in ORIGINAL.items())
            and common_grader.grade is ORIGINAL_GRADE)


def _a_row(number, valid=False):
    return {"column": "C3", "phase": "A", "slot_id": c3_retry.A_SLOT, "scenario": "C3c", "attempt": number,
            "directory": f"{c3_retry.A_SLOT}-attempt-{number}", "valid": valid,
            "invalid_reason": None if valid else "operator_safety_stop"}


def _stopped_state(attempts=3):
    return {"active_column": "C3", "status": "safety_stop", "blocked": series.SAFETY_STOP,
            "settings_restore": {"status": "verified", "verification": {"profile": "baseline"}},
            "columns": {"C2": {"hint_rule": hints.rule_record()}, "C3": {"completed": ["control", "epoch"]}},
            "attempts": [_a_row(number) for number in range(1, attempts + 1)], "audit": []}


# The recorded decision and the A cap.

def test_record_sets_the_c3_hint_rule_the_a_cap_and_one_audit_event():
    state = _stopped_state()
    record = c3_retry.record_retry(state, reason=REASON, clock=lambda: 7.0, user="planner")
    rule = state["columns"]["C3"]["hint_rule"]
    assert record["hint_rule"] is rule
    assert (rule["rule"], rule["hints"], rule["phases"], rule["attempts"]) == (
        c3_retry.HINT_RULE, C3_KEYS, ["A", "B1", "B2"], [])
    assert rule["owner_decision"] == [c3_retry.RETRY_QUOTE, c3_retry.B2_QUOTE] and rule["by"] == "planner"
    assert state["c3_attempt_caps"] == [record["cap"]] and record["cap"]["cap"] == 6
    (event,) = state["audit"]
    assert (event["kind"], event["stopped_attempt"], event["cap"], event["hint_phases"], event["ride_out_rule"]) == (
        c3_retry.RETRY_EVENT, "A-C3c-1-attempt-3", 6, ["A", "B1", "B2"], c3_retry.RIDE_OUT_RULE)
    assert state["columns"]["C2"]["hint_rule"]["rule"] == hints.HINT_RULE  # C2's record is untouched.


def test_the_a_cap_allows_exactly_three_further_attempts_and_only_for_c3_a():
    state = _stopped_state()
    prior = state["attempts"]
    assert series.remaining_attempts(prior, False, series.granted_attempts(state, c3_retry.A_SLOT)) == 0
    c3_retry.record_retry(state, reason=REASON)
    assert series.granted_attempts(state, c3_retry.A_SLOT) == 3
    assert series.remaining_attempts(prior, False, series.granted_attempts(state, c3_retry.A_SLOT)) == 3
    assert series.remaining_attempts(prior + [_a_row(4), _a_row(5), _a_row(6)], False,
                                     series.granted_attempts(state, c3_retry.A_SLOT)) == 0
    for other in ("B1-C3-1", "B2-C3d-1", "B2-C3d-2", "A-C2c-1"):
        assert series.granted_attempts(state, other) == 0


@pytest.mark.parametrize("defect,match", [
    (lambda s: s.update(reason_override="힌트 추가 + 재시도 허가 only, without the second decision"), "B2 양쪽에도"),
    (lambda s: s.update(reason_override="B2 양쪽에도 넣기 only, without the first decision"), "재시도 허가"),
    (lambda s: s.update(active_column="C2"), "active column"),
    (lambda s: s.update(status="retryable_error"), "safety-stopped"),
    (lambda s: s.update(pending_b2_build={"build": "x"}), "prepared B2 build"),
    (lambda s: s["settings_restore"].update(status="pending"), "verified baseline"),
    (lambda s: s["settings_restore"]["verification"].update(profile="evaluation"), "verified baseline"),
    (lambda s: s["columns"].pop("C3"), "has not started"),
    (lambda s: s["columns"]["C3"].update(hint_rule={"rule": "x"}), "already recorded"),
    (lambda s: s.setdefault("c3_attempt_caps", []).append({"rule": c3_retry.RETRY_RULE}), "already recorded"),
    (lambda s: s["attempts"].append({**_a_row(1), "phase": "B1", "slot_id": "B1-C3-1"}), "precede C3 B1"),
    (lambda s: s["attempts"].__setitem__(1, _a_row(2, valid=True)), "indexed invalid"),
    (lambda s: s["attempts"].__setitem__(2, {**_a_row(3), "directory": "elsewhere"}), "indexed invalid"),
    (lambda s: s.update(attempts=[]), "one to 3"),
    (lambda s: s["attempts"].append(_a_row(4)), "one to 3"),
])
def test_record_fails_closed_and_leaves_the_state_unchanged(defect, match):
    state = _stopped_state()
    defect(state)
    reason = state.pop("reason_override", REASON)
    before = copy.deepcopy(state)
    with pytest.raises(ValueError, match=match):
        c3_retry.record_retry(state, reason=reason)
    assert state == before


def test_record_twice_is_refused():
    state = _stopped_state()
    c3_retry.record_retry(state, reason=REASON)
    with pytest.raises(ValueError, match="already recorded"):
        c3_retry.record_retry(state, reason=REASON)


# The C3 hint set.

def test_c3_hints_name_no_case_identifier_or_value():
    registry = load_registry()
    cases_d.register(registry)
    identifiers = [*registry, *(value for name in registry for value in registry[name].unique_identifiers)]
    named = [text for _, text in c3_retry.STRATEGY_HINTS]
    # Closing-77 (owner, 2026-12-15): the hints name the calling workload and nothing else of the case. The name is
    # removed before the checks below, so every other identifier, word and digit is still excluded.
    assert c3_retry.CALLER == "shop-order" and sum(c3_retry.CALLER in text for text in named) >= 3
    texts = [text.replace(c3_retry.CALLER, "") for text in named]
    # Count only, so that a failure never prints a case value.
    assert sum(value.casefold() in text.casefold() for text in texts for value in identifiers) == 0
    words = ("shop", "stock", "order", "front", "backoff-ms", "workload-defaults", "limitrange", "280", "1000m")
    assert sum(word in text.casefold() for text in texts for word in words) == 0
    assert not any(ch.isdigit() for text in texts for ch in text)
    assert c3_retry.STRATEGY_KEYS == tuple(C3_KEYS)
    assert not set(C3_KEYS) & {key for key, _ in ORIGINAL["HINTS"]}


@pytest.mark.parametrize("phase", ["A", "B1", "B2"])
def test_hinted_attempt_covers_c3_a_b1_b2_only_after_the_record(phase):
    assert not series.hinted_attempt("C3", phase, {})
    assert not series.hinted_attempt("C3", phase, {"hint_rule": hints.rule_record()})  # The C2 set never reaches C3.
    assert series.hinted_attempt("C3", phase, {"hint_rule": c3_retry.rule_record()})
    assert not series.hinted_attempt("C3", "0", {"hint_rule": c3_retry.rule_record()})
    # C2 keeps the closing-60 rule.
    assert series.hinted_attempt("C2", "B2", {"b2_epochs": [{"rule": hints.HINT_RULE}]})
    assert not series.hinted_attempt("C2", phase if phase != "B2" else "A", {"hint_rule": c3_retry.rule_record()})
    assert not series.hinted_attempt("C1", phase, {"hint_rule": c3_retry.rule_record()})


def _operate(reason, sources, rounds_wanted, rag="off"):
    """Drive the frozen operate() with the C3 set installed; every hint is offered as an accepted free answer."""
    from .test_fair_harness import Clock

    clock, rounds = Clock(), []
    state = {"evidence": [{"source": source, "payload": {"rows": [source]}} for source in sources]}

    def api(path, body=None):
        if body is not None:
            return {"run_id": len(rounds)}
        if path.endswith("/plans"):
            return {"questions": [{"id": 100 + len(rounds), "status": "open", "reason_code": reason}]}
        return state

    with hints.strategy_hints(True, **series.hint_set("C3")):
        assert operator_policy.next_hint.hint_rule == c3_retry.HINT_RULE
        assert [key for key, _ in operator_policy.HINTS[7:]] == C3_KEYS
        operator_policy.operate(9, {"settled": True, "rag": rag}, api=api, drive=lambda: {"settled": True},
                                recovered=lambda _: len(rounds) == rounds_wanted, safety_stop=lambda: False,
                                rounds=rounds, clock=clock.time, sleep=clock.sleep, deadline=clock.time() + 10 ** 6)
    assert _restored()
    return rounds


def test_c3_set_follows_the_original_seven_then_cycles_identically_for_both_arms():
    arms = [_operate("analysis_incomplete", ALL_SOURCES, len(C3_KEYS) + 2, rag) for rag in ("off", "on")]
    assert arms[0] == arms[1]
    assert [r["hint_key"] for r in arms[0]] == C3_KEYS + C3_KEYS[:2]
    texts = dict(c3_retry.STRATEGY_HINTS)
    assert all(r["decision"]["answer"] == texts[r["hint_key"]] for r in arms[0])


@pytest.mark.parametrize("reason", hints.PREFERRED_REASONS)
def test_preferred_reasons_take_the_next_unused_c3_hint_first(reason):
    assert [r["hint_key"] for r in _operate(reason, (), len(C3_KEYS) + 1)] == C3_KEYS + C3_KEYS[:1]


def test_uncovered_original_hints_still_come_first_for_ordinary_questions():
    assert [r["hint_key"] for r in _operate("analysis_incomplete", (), 3)] == ["previous_containers"] * 3


def test_c2_default_set_is_unchanged():
    with hints.strategy_hints(True) as state:
        assert [key for key, _ in operator_policy.HINTS[7:]] == list(hints.STRATEGY_KEYS)
        assert state.keys == hints.STRATEGY_KEYS and operator_policy.next_hint.hint_rule == hints.HINT_RULE
    assert series.hint_set("C2") == {} and series.hint_set("C1") == {}
    assert _restored()


# The grader metrics ride-out.

class FakeGrade:
    def __init__(self, failures, message=c3_retry.METRICS_UNAVAILABLE):
        self.failures, self.message, self.calls = failures, message, []

    def __call__(self, definition, context, *, completed_at, clock, **options):
        self.calls.append((completed_at, options))
        if len(self.calls) <= self.failures:
            raise RuntimeError(self.message)
        return {"completed_at": completed_at, "verified": True}


@pytest.fixture
def fake_grade(monkeypatch):
    def install(failures, message=c3_retry.METRICS_UNAVAILABLE):
        fake = FakeGrade(failures, message)
        monkeypatch.setattr(common_grader, "grade", fake)
        return fake
    return install


@pytest.mark.parametrize("failures", [1, 2])
def test_ride_out_regrades_from_now_and_records_each_event(tmp_path, fake_grade, failures):
    fake = fake_grade(failures)
    sidecar = tmp_path / c3_retry.RIDE_OUT_DIR / "A-C3c-1-attempt-4.json"
    times = iter([100.0, 200.0, 300.0])
    with c3_retry.grader_ride_out("C3", sidecar) as events:
        assert common_grader.grade.ride_out_rule == c3_retry.RIDE_OUT_RULE
        result = common_grader.grade("d", "c", completed_at=50.0, clock=lambda: next(times), settlement={"ready": True})
    assert common_grader.grade is fake
    assert result["verified"] and [call[0] for call in fake.calls] == [50.0, 100.0, 200.0][:failures + 1]
    assert all(call[1] == {"settlement": {"ready": True}} for call in fake.calls)
    assert [e["ride_out"] for e in events] == list(range(1, failures + 1))
    assert series.read(sidecar) == {"rule": c3_retry.RIDE_OUT_RULE, "events": events}


class Ctx:
    def __init__(self, deadline):
        self.marks = {"deadline": deadline}


@pytest.mark.parametrize("left,rides", [(c3_retry.RIDE_OUT_MIN_SECONDS - 1, 0), (c3_retry.RIDE_OUT_MIN_SECONDS, 1)])
def test_ride_out_is_skipped_too_close_to_the_cap(tmp_path, fake_grade, left, rides):
    fake = fake_grade(1)
    with c3_retry.grader_ride_out("C3", tmp_path / "rides.json") as events:
        if rides:
            assert common_grader.grade("d", Ctx(1000.0 + left), completed_at=1.0, clock=lambda: 1000.0)["verified"]
        else:
            with pytest.raises(RuntimeError, match=c3_retry.METRICS_UNAVAILABLE):
                common_grader.grade("d", Ctx(1000.0 + left), completed_at=1.0, clock=lambda: 1000.0)
    assert len(events) == rides and len(fake.calls) == rides + 1
    if rides:
        assert (events[0]["grade"], events[0]["cap_deadline"]) == (1, 1000.0 + left)
    assert c3_retry.RIDE_OUT_MIN_SECONDS == 300 + 15 + 60


def test_ride_out_counts_grades_and_writes_a_private_directory(tmp_path, fake_grade):
    fake_grade(1)
    sidecar = tmp_path / c3_retry.RIDE_OUT_DIR / "x.json"
    with c3_retry.grader_ride_out("C3", sidecar) as events:
        common_grader.grade("d", "c", completed_at=1.0, clock=lambda: 2.0)
        common_grader.grade("d", "c", completed_at=3.0, clock=lambda: 4.0)
    assert [(e["grade"], e["ride_out"]) for e in events] == [(1, 1)]
    assert (sidecar.parent.stat().st_mode & 0o777) == 0o700


def test_ride_out_raises_after_the_bound(tmp_path, fake_grade):
    fake = fake_grade(c3_retry.MAX_RIDE_OUTS + 1)
    sidecar = tmp_path / "rides.json"
    with c3_retry.grader_ride_out("C3", sidecar) as events:
        with pytest.raises(RuntimeError, match=c3_retry.METRICS_UNAVAILABLE):
            common_grader.grade("d", "c", completed_at=1.0, clock=lambda: 2.0)
    assert len(fake.calls) == c3_retry.MAX_RIDE_OUTS + 1 and len(events) == c3_retry.MAX_RIDE_OUTS
    assert common_grader.grade is fake


@pytest.mark.parametrize("message", ["common grader missed the +3 minute window", "invalid remediation completion time",
                                     series.SAFETY_STOP])
def test_ride_out_passes_other_errors_through_at_once(tmp_path, fake_grade, message):
    fake = fake_grade(1, message)
    with c3_retry.grader_ride_out("C3", tmp_path / "rides.json") as events:
        with pytest.raises(RuntimeError, match=re.escape(message)):
            common_grader.grade("d", "c", completed_at=1.0, clock=lambda: 2.0)
    assert len(fake.calls) == 1 and events == [] and not (tmp_path / "rides.json").exists()


@pytest.mark.parametrize("column", ["C1", "C2", None])
def test_ride_out_is_not_installed_outside_c3(tmp_path, column):
    with c3_retry.grader_ride_out(column, tmp_path / "rides.json") as events:
        assert events is None and common_grader.grade is ORIGINAL_GRADE
    assert _restored()


def test_ride_out_restores_on_error_and_refuses_nesting(tmp_path):
    with pytest.raises(RuntimeError, match="boom"):
        with c3_retry.grader_ride_out("C3", tmp_path / "rides.json"):
            with pytest.raises(RuntimeError, match="already installed"):
                with c3_retry.grader_ride_out("C3", tmp_path / "rides.json"):
                    pass
            raise RuntimeError("boom")
    assert _restored()


# Closing-75: an unreadable grade is deferred to the next operator round.

class ScriptedGrade:
    """Fails with the metrics error where the script says False, returns a verified grade where it says True."""
    def __init__(self, script):
        self.script, self.calls = list(script), []

    def __call__(self, definition, context, *, completed_at, clock, **options):
        self.calls.append(completed_at)
        step = self.script.pop(0)
        if step is False:
            raise RuntimeError(c3_retry.METRICS_UNAVAILABLE)
        # True: a verified grade. "fail": a readable grade whose windows did not pass.
        return {"completed_at": completed_at,
                "windows": [{"seconds": s, "passed": step is True} for s in common_grader.WINDOWS]}


def _ticking(start=100.0, step=100.0):
    now = [start - step]

    def clock():
        now[0] += step
        return now[0]
    return clock


def test_deferral_returns_an_unverified_grade_after_the_ride_outs(tmp_path, monkeypatch):
    fake = ScriptedGrade([False, False, False])
    monkeypatch.setattr(common_grader, "grade", fake)
    sidecar = tmp_path / c3_retry.RIDE_OUT_DIR / "A-C3c-1-attempt-2.json"
    with c3_retry.grader_ride_out("C3", sidecar, defer=True) as events:
        assert common_grader.grade.deferral_rule == c3_retry.DEFER_RULE
        result = common_grader.grade("d", Ctx(100000.0), completed_at=50.0, clock=_ticking())
    assert common_grader.grade is fake and fake.calls == [50.0, 100.0, 200.0]
    assert not common_grader.verified(result) and not common_grader.only_insufficient_observations(result)
    assert result["windows"] == [] and result["completed_at"] == 200.0
    assert result["deferred"] == {"rule": c3_retry.DEFER_RULE, "reason": c3_retry.METRICS_UNAVAILABLE, "at": 300.0,
                                  "consecutive": 1}
    assert [(e.get("ride_out"), e.get("deferred")) for e in events] == [(1, None), (2, None), (None, 1)]
    assert series.read(sidecar) == {"rule": c3_retry.RIDE_OUT_RULE, "deferral_rule": c3_retry.DEFER_RULE,
                                    "events": events}


def test_a_later_unreadable_grade_defers_at_its_first_read_until_a_grade_reads_again(tmp_path, monkeypatch):
    # grade 1: three unreadable reads; grade 2: one; grade 3 reads; grade 4: unreadable again, so it rides out first.
    fake = ScriptedGrade([False, False, False, False, True, False, True])
    monkeypatch.setattr(common_grader, "grade", fake)
    clock = _ticking()
    with c3_retry.grader_ride_out("C3", tmp_path / "rides.json", defer=True) as events:
        first = common_grader.grade("d", Ctx(100000.0), completed_at=1.0, clock=clock)
        second = common_grader.grade("d", Ctx(100000.0), completed_at=2.0, clock=clock)
        third = common_grader.grade("d", Ctx(100000.0), completed_at=3.0, clock=clock)
        fourth = common_grader.grade("d", Ctx(100000.0), completed_at=4.0, clock=clock)
    assert (first["deferred"]["consecutive"], second["deferred"]["consecutive"]) == (1, 2)
    assert common_grader.verified(third) and common_grader.verified(fourth) and "deferred" not in third
    assert len(fake.calls) == 7 and fake.calls[3:5] == [2.0, 3.0]
    assert [(e["grade"], e.get("ride_out"), e.get("deferred")) for e in events] == [
        (1, 1, None), (1, 2, None), (1, None, 1), (2, None, 2), (4, 1, None)]


@pytest.mark.parametrize("left,deferred", [(c3_retry.DEFER_MIN_SECONDS - 1, False), (c3_retry.DEFER_MIN_SECONDS, True)])
def test_deferral_is_off_near_the_cap_and_the_closing_68_bound_applies(tmp_path, monkeypatch, left, deferred):
    fake = ScriptedGrade([False, False, False])
    monkeypatch.setattr(common_grader, "grade", fake)
    with c3_retry.grader_ride_out("C3", tmp_path / "rides.json", defer=True) as events:
        if deferred:
            assert common_grader.grade("d", Ctx(1000.0 + left), completed_at=1.0, clock=lambda: 1000.0)["deferred"]
        else:
            with pytest.raises(RuntimeError, match=c3_retry.METRICS_UNAVAILABLE):
                common_grader.grade("d", Ctx(1000.0 + left), completed_at=1.0, clock=lambda: 1000.0)
    assert len(fake.calls) == 3 and [e.get("ride_out") for e in events][:2] == [1, 2]
    assert len(events) == (3 if deferred else 2)
    assert c3_retry.DEFER_MIN_SECONDS == 1800 > c3_retry.RIDE_OUT_MIN_SECONDS


def test_after_a_deferral_a_grade_near_the_cap_rides_out_and_raises_as_before(tmp_path, monkeypatch):
    fake = ScriptedGrade([False, False, False, False, False, False])
    monkeypatch.setattr(common_grader, "grade", fake)
    with c3_retry.grader_ride_out("C3", tmp_path / "rides.json", defer=True) as events:
        assert common_grader.grade("d", Ctx(10000.0), completed_at=1.0, clock=lambda: 1000.0)["deferred"]
        with pytest.raises(RuntimeError, match=c3_retry.METRICS_UNAVAILABLE):
            common_grader.grade("d", Ctx(10000.0), completed_at=2.0, clock=lambda: 9000.0)
    assert len(fake.calls) == 6
    assert [(e["grade"], e.get("ride_out"), e.get("deferred")) for e in events] == [
        (1, 1, None), (1, 2, None), (1, None, 1), (2, 1, None), (2, 2, None)]


def test_a_readable_but_failing_grade_ends_the_gap(tmp_path, monkeypatch):
    # grade 1 defers; grade 2 reads its metrics and fails its windows; grade 3 is unreadable and rides out first.
    fake = ScriptedGrade([False, False, False, "fail", False, True])
    monkeypatch.setattr(common_grader, "grade", fake)
    clock = _ticking()
    with c3_retry.grader_ride_out("C3", tmp_path / "rides.json", defer=True) as events:
        assert common_grader.grade("d", Ctx(100000.0), completed_at=1.0, clock=clock)["deferred"]["consecutive"] == 1
        second = common_grader.grade("d", Ctx(100000.0), completed_at=2.0, clock=clock)
        third = common_grader.grade("d", Ctx(100000.0), completed_at=3.0, clock=clock)
    assert "deferred" not in second and not common_grader.verified(second) and common_grader.verified(third)
    assert [(e["grade"], e.get("ride_out"), e.get("deferred")) for e in events] == [
        (1, 1, None), (1, 2, None), (1, None, 1), (3, 1, None)]


def test_deferrals_in_a_row_are_bounded_and_then_the_grade_raises_as_before(tmp_path, monkeypatch):
    bound = c3_retry.MAX_CONSECUTIVE_DEFERRALS
    fake = ScriptedGrade([False] * (3 + (bound - 1) + 3))
    monkeypatch.setattr(common_grader, "grade", fake)
    with c3_retry.grader_ride_out("C3", tmp_path / "rides.json", defer=True) as events:
        for number in range(1, bound + 1):
            result = common_grader.grade("d", Ctx(100000.0), completed_at=float(number), clock=lambda: 1000.0)
            assert result["deferred"]["consecutive"] == number
        with pytest.raises(RuntimeError, match=c3_retry.METRICS_UNAVAILABLE):
            common_grader.grade("d", Ctx(100000.0), completed_at=99.0, clock=lambda: 1000.0)
    assert fake.script == [] and bound == 8 < 10  # operator_policy strands after ten idle rounds
    assert [e.get("deferred") for e in events if "deferred" in e] == list(range(1, bound + 1))
    assert [(e["grade"], e.get("ride_out")) for e in events[-2:]] == [(bound + 1, 1), (bound + 1, 2)]


def test_no_deferral_without_a_known_cap(tmp_path, monkeypatch):
    fake = ScriptedGrade([False, False, False])
    monkeypatch.setattr(common_grader, "grade", fake)
    with c3_retry.grader_ride_out("C3", tmp_path / "rides.json", defer=True) as events:
        with pytest.raises(RuntimeError, match=c3_retry.METRICS_UNAVAILABLE):
            common_grader.grade("d", "no marks", completed_at=1.0, clock=lambda: 2.0)
    assert [e.get("ride_out") for e in events] == [1, 2]


@pytest.mark.parametrize("message", ["common grader missed the +3 minute window", series.SAFETY_STOP])
def test_deferral_passes_other_errors_through_at_once(tmp_path, monkeypatch, message):
    def fake(definition, context, *, completed_at, clock, **options):
        raise RuntimeError(message)
    monkeypatch.setattr(common_grader, "grade", fake)
    with c3_retry.grader_ride_out("C3", tmp_path / "rides.json", defer=True) as events:
        with pytest.raises(RuntimeError, match=re.escape(message)):
            common_grader.grade("d", Ctx(100000.0), completed_at=1.0, clock=lambda: 2.0)
    assert events == [] and not (tmp_path / "rides.json").exists()


def test_without_the_deferral_the_sidecar_and_the_bound_are_unchanged(tmp_path, monkeypatch):
    fake = ScriptedGrade([False, False, False])
    monkeypatch.setattr(common_grader, "grade", fake)
    sidecar = tmp_path / "rides.json"
    with c3_retry.grader_ride_out("C3", sidecar) as events:
        assert common_grader.grade.deferral_rule is None
        with pytest.raises(RuntimeError, match=c3_retry.METRICS_UNAVAILABLE):
            common_grader.grade("d", Ctx(100000.0), completed_at=1.0, clock=lambda: 2.0)
    assert series.read(sidecar) == {"rule": c3_retry.RIDE_OUT_RULE, "events": events} and len(events) == 2


@pytest.mark.parametrize("column,phase,ride_out,expected", [
    ("C3", "A", True, True), ("C3", "B1", True, True), ("C3", "B2", True, False), ("C3", "control", True, False),
    ("C3", "A", False, False), ("C2", "A", True, False), ("C4", "A", True, False)])
def test_deferral_covers_c3_a_and_b1_attempts_with_the_ride_out_rule_only(column, phase, ride_out, expected):
    entry = {"grader_ride_out_rule": c3_retry.ride_out_record()} if ride_out else {}
    assert c3_retry.deferred(column, phase, entry) is expected
    assert c3_retry.deferred(column, phase, None) is False
    record = c3_retry.deferral_record()
    assert (record["rule"], record["phases"], record["min_seconds_before_cap"], record["max_consecutive"],
            record["attempts"]) == (c3_retry.DEFER_RULE, ["A", "B1"], 1800, 8, [])


# Series wiring: dispatch records, installs and indexes.

@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("fails", [False, True])
def test_c3_dispatch_records_and_installs_hints_and_ride_out_after_the_decision(tmp_path, recorded, fails):
    seen = []

    def run(_case, _rag, path, **options):
        seen.append((operator_policy.HINTS, operator_policy.next_hint, common_grader.grade))
        if fails:
            raise RuntimeError("runner failed")
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, "C3", run)
    entry = {"hint_rule": c3_retry.rule_record()} if recorded else {}
    manager.state.update(active_column="C3", columns={"C3": entry})
    name = "A-C3c-1-attempt-4"
    manager._record_activity_rule(slot, name)
    c3 = manager.state["columns"]["C3"]
    assert c3.get("hint_rule", {}).get("attempts", []) == ([name] if recorded else [])
    assert c3.get("grader_ride_out_rule", {}).get("attempts", []) == ([name] if recorded else [])
    assert c3.get("grader_deferral_rule", {}).get("attempts", []) == ([name] if recorded else [])
    manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / name)
    ((installed_hints, next_hint, grade),) = seen
    if recorded:
        assert [key for key, _ in installed_hints[7:]] == C3_KEYS and next_hint.hint_rule == c3_retry.HINT_RULE
        assert grade.ride_out_rule == c3_retry.RIDE_OUT_RULE and grade.deferral_rule == c3_retry.DEFER_RULE
    else:
        assert installed_hints == ORIGINAL["HINTS"] and next_hint is ORIGINAL["next_hint"] and grade is ORIGINAL_GRADE
    assert _restored()


def test_c2_b2_dispatch_keeps_the_closing_60_set_and_no_ride_out(tmp_path):
    seen = []

    def run(_case, _rag, path, **options):
        seen.append((operator_policy.HINTS, common_grader.grade))
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, "C2", run)
    slot = {**slot, "phase": "B2"}
    manager.state.update(active_column="C2", columns={"C2": {"b2_epochs": [{"epoch": 1, "rule": hints.HINT_RULE}]}})
    manager._record_activity_rule(slot, "B2-C2-x-attempt-1")
    assert "grader_ride_out_rule" not in manager.state["columns"]["C2"]
    manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / "B2-C2-x-attempt-1")
    ((installed, grade),) = seen
    assert [key for key, _ in installed[7:]] == list(hints.STRATEGY_KEYS) and grade is ORIGINAL_GRADE
    assert _restored()


def test_cli_records_the_decision_under_the_host_fence(tmp_path, monkeypatch):
    spec = {"run_cap_seconds": 123}
    state = {**_stopped_state(), "spec_hash": series.digest(spec)}
    series.publish_json(tmp_path / "series.json", state)
    monkeypatch.setattr(series, "require_host_fence", lambda: None)
    with pytest.raises(ValueError, match="재시도 허가"):
        series.retry_c3_under_hints(tmp_path, spec, "too vague a reason")
    assert series.read(tmp_path / "series.json") == state
    record = series.retry_c3_under_hints(tmp_path, spec, REASON)
    stored = series.read(tmp_path / "series.json")
    assert stored["columns"]["C3"]["hint_rule"]["rule"] == c3_retry.HINT_RULE == record["hint_rule"]["rule"]
    assert stored["c3_attempt_caps"][0]["cap"] == 6 and stored["audit"][-1]["kind"] == c3_retry.RETRY_EVENT
    with pytest.raises(ValueError, match="specification changed"):
        series.retry_c3_under_hints(tmp_path, {"other": 1}, REASON)


def test_control_modules_are_unchanged():
    assert columns.control_fingerprint() == CONTROL_FINGERPRINT


# Closing-69: the owner's C3 rules in a fresh directory.

FRESH_REASON = ("Owner 2026-12-14: 힌트 추가 + 재시도 허가; B2 양쪽에도 넣기; ~18:35 KST 제품 결함 수정 "
                "(fresh C3 directory on the fixed build keeps the C3 hints and the grader ride-out)")


def _fresh_state():
    return {"active_column": "C3", "columns": {"C3": {"completed": ["control", "epoch"]}},
            "attempts": [{"column": "C3", "phase": "control", "slot_id": "control-C3d-1", "valid": True}], "audit": []}


def test_fresh_record_sets_the_hint_rule_without_a_cap():
    state = _fresh_state()
    rule = c3_retry.record_fresh(state, reason=FRESH_REASON, clock=lambda: 5.0, user="planner")
    assert state["columns"]["C3"]["hint_rule"] is rule and rule["fresh"] is True
    assert (rule["rule"], rule["phases"], rule["attempts"]) == (c3_retry.HINT_RULE, ["A", "B1", "B2"], [])
    assert "c3_attempt_caps" not in state and series.granted_attempts(state, c3_retry.A_SLOT) == 0
    (event,) = state["audit"]
    assert (event["kind"], event["rule"], event["stopped_attempt"], event["fresh"]) == (
        c3_retry.RETRY_EVENT, c3_retry.FRESH_RULE, None, True)


@pytest.mark.parametrize("defect,match", [
    (lambda s: s.update(reason_override=REASON), "제품 결함 수정"),
    (lambda s: s.update(active_column="C2"), "active column"),
    (lambda s: s["columns"].pop("C3"), "has not started"),
    (lambda s: s["columns"]["C3"].update(hint_rule={"rule": "x"}), "already recorded"),
    (lambda s: s["attempts"].append({"column": "C3", "phase": "A", "slot_id": "A-C3c-1"}), "must precede"),
    (lambda s: s["attempts"].append({"column": "C3", "phase": "B2", "slot_id": "B2-C3d-1"}), "must precede"),
])
def test_fresh_record_fails_closed(defect, match):
    state = _fresh_state()
    defect(state)
    reason = state.pop("reason_override", FRESH_REASON)
    before = copy.deepcopy(state)
    with pytest.raises(ValueError, match=match):
        c3_retry.record_fresh(state, reason=reason)
    assert state == before


@pytest.mark.parametrize("phase,recorded", [("A", True), ("B1", True), ("B2", True), ("control", False)])
def test_dispatch_with_the_launch_reason_records_the_rules_once(tmp_path, phase, recorded):
    manager, slot = make_manager(tmp_path, "C3", lambda *a, **k: {"settled": True, "marks": {"cleaned": 1}})
    slot = {**slot, "phase": phase}
    manager.state.update(active_column="C3", columns={"C3": {"completed": ["control", "epoch"]}}, audit=[])
    manager.c3_rules_reason = FRESH_REASON
    name = f"{phase}-C3-x-attempt-1"
    manager._record_activity_rule(slot, name)
    c3 = manager.state["columns"]["C3"]
    assert bool(c3.get("hint_rule")) is recorded
    if recorded:
        assert c3["hint_rule"]["attempts"] == [name] and c3["grader_ride_out_rule"]["attempts"] == [name]
        # Closing-75: the deferral covers A and B1 only; a B2 attempt keeps the closing-68 bound.
        assert c3.get("grader_deferral_rule", {}).get("attempts", []) == ([name] if phase in ("A", "B1") else [])
        # Closing-77: every hinted C3 attempt is listed under the hint set that names the caller.
        assert c3["caller_hint_rule"]["attempts"] == [name]
        manager._record_activity_rule(slot, name.replace("attempt-1", "attempt-2"))
        assert c3["caller_hint_rule"]["attempts"] == [name, name.replace("attempt-1", "attempt-2")]
        assert len([e for e in manager.state["audit"] if e["kind"] == c3_retry.RETRY_EVENT]) == 1
    else:
        assert "grader_ride_out_rule" not in c3 and "caller_hint_rule" not in c3


def test_caller_hint_record_names_the_owner_decision_and_the_new_set():
    record = c3_retry.caller_hint_record()
    assert record["rule"] == "closing-77-c3-caller-hints" and record["named_workload"] == "shop-order"
    assert record["owner_decision"] == "shop-order 를 바라볼 수 있게 힌트도 좀 조정하고 해봐라"
    assert record["hints"] == C3_KEYS and record["phases"] == ["A", "B1", "B2"] and record["attempts"] == []
    assert record["replaces"] == ["caller_retries", "damp_retries", "runtime_cpu", "capacity_and_retries",
                                  "permitted_scope"]
    # The recorded closing-68 rule of a directory keeps its own key list; the order text follows the current set.
    assert all(key in c3_retry.ORDER for key in C3_KEYS) and c3_retry.rule_record()["hints"] == C3_KEYS


def test_an_attempt_dispatched_before_closing_77_is_not_listed_under_it(tmp_path):
    manager, slot = make_manager(tmp_path, "C3", lambda *a, **k: {"settled": True, "marks": {"cleaned": 1}})
    slot = {**slot, "phase": "A"}
    old = {**c3_retry.rule_record(), "hints": list(c3_retry.PREVIOUS_KEYS), "attempts": ["A-C3c-1-attempt-1"]}
    manager.state.update(active_column="C3", columns={"C3": {"completed": ["control", "epoch"], "hint_rule": old}},
                         audit=[])
    manager._record_activity_rule(slot, "A-C3c-1-attempt-2")
    c3 = manager.state["columns"]["C3"]
    assert c3["hint_rule"]["attempts"] == ["A-C3c-1-attempt-1", "A-C3c-1-attempt-2"]
    assert c3["hint_rule"]["hints"] == list(c3_retry.PREVIOUS_KEYS)
    assert c3["caller_hint_rule"]["attempts"] == ["A-C3c-1-attempt-2"] and c3["caller_hint_rule"]["hints"] == C3_KEYS


def test_dispatch_without_the_launch_reason_leaves_c3_unhinted(tmp_path):
    manager, slot = make_manager(tmp_path, "C3", lambda *a, **k: {"settled": True, "marks": {"cleaned": 1}})
    manager.state.update(active_column="C3", columns={"C3": {"completed": ["control", "epoch"]}})
    manager._record_activity_rule(slot, "A-C3c-1-attempt-1")
    assert "hint_rule" not in manager.state["columns"]["C3"]


def test_fresh_record_refuses_a_dispatched_but_unindexed_attempt():
    state = _fresh_state()
    state["columns"]["C3"]["activity_rule"] = {"rule": "x", "attempts": ["A-C3c-1-attempt-1"]}
    with pytest.raises(ValueError, match="must precede"):
        c3_retry.record_fresh(state, reason=FRESH_REASON)
    state["columns"]["C3"]["activity_rule"]["attempts"] = ["control-C3d-1-attempt-1"]
    assert c3_retry.record_fresh(state, reason=FRESH_REASON)["rule"] == c3_retry.HINT_RULE


# Closing-72: a failed cross-workload code-action verification is not terminal; C3 A and B1 caps of 6.

CONTINUE_REASON = ("Owner 2026-12-15 ~00:35 KST: C3 A 와 B1 을 3회 더 허가하고 진행하고 C4로 넘어가되 "
                   "(non-terminal cross-workload code action; three further C3 A and C3 B1 attempts)")
FAILED = {"state": "failed", "code": "dev_business_verification_failed"}


class FakeProduct:
    def __init__(self, terminal, link):
        self.terminal, self.link, self.probes, self.other = terminal, link, [], "delegated"

    def terminal_application(self, incident_id):
        return self.terminal

    def probe(self, script, *args):
        self.probes.append(args)
        assert "select" in script.lower() and "update" not in script.lower() and "delete" not in script.lower()
        return self.link


def _link(service="svc-b", workload="svc-a", found=True):
    return {"found": found, "service": service, "workload": workload, "incident_id": 7}


def test_failed_cross_workload_verification_is_not_terminal_and_is_recorded_once(tmp_path):
    product = FakeProduct(dict(FAILED), _link())
    sidecar = tmp_path / c3_retry.TERMINAL_DIR / "A-C3c-1-attempt-4.json"
    wrapped = c3_retry.NonTerminalCodeAction(product, sidecar, clock=lambda: 11.0)
    assert wrapped.terminal_application("app-1") is None
    assert wrapped.terminal_application("app-1") is None
    assert product.probes == [("app-1",)] and wrapped.other == "delegated"
    stored = series.read(sidecar)
    assert stored["rule"] == c3_retry.CONTINUE_RULE and len(stored["events"]) == 1
    event = stored["events"][0]
    assert (event["application_id"], event["incident_workload"], event["code_action_service"], event["terminal"]) == (
        "app-1", "svc-a", "svc-b", FAILED)
    assert (sidecar.parent.stat().st_mode & 0o777) == 0o700


@pytest.mark.parametrize("terminal,link", [
    (None, _link()),
    ({"state": "handoff", "code": "dev_business_verification_failed"}, _link()),
    ({"state": "handoff", "verified_finish": True}, _link()),
    ({"state": "failed", "code": "patch_tests_missing"}, _link()),
    ({"state": "failed", "code": None}, _link()),
    ({"state": "failed", "code": "dev_business_verification_failed_unknown"}, _link()),
    (dict(FAILED), _link(service="svc-a")),           # same workload: still terminal
    (dict(FAILED), _link(service=None)),
    (dict(FAILED), _link(found=False)),
])
def test_every_other_ending_stays_terminal(tmp_path, terminal, link):
    product = FakeProduct(terminal, link)
    sidecar = tmp_path / "x.json"
    wrapped = c3_retry.NonTerminalCodeAction(product, sidecar)
    assert wrapped.terminal_application("app-1") == terminal
    assert not sidecar.exists()


def _continue_state():
    state = _stopped_state()
    state["columns"]["C3"]["hint_rule"] = c3_retry.rule_record()
    return state


def test_continue_record_sets_the_rule_and_caps_for_a_and_b1():
    state = _continue_state()
    record = c3_retry.record_continue(state, reason=CONTINUE_REASON, clock=lambda: 3.0, user="planner")
    rule = state["columns"]["C3"]["terminal_rule"]
    assert record["terminal_rule"] is rule and (rule["rule"], rule["phases"], rule["attempts"]) == (
        c3_retry.CONTINUE_RULE, ["A", "B1"], [])
    assert not c3_retry.non_terminal("C3", "B2", state["columns"]["C3"])  # B2 never runs under this rule.
    assert c3_retry.non_terminal("C3", "B1", state["columns"]["C3"])
    assert [(cap["slot_id"], cap["cap"]) for cap in state["c3_attempt_caps"]] == [("A-C3c-1", 6), ("B1-C3-1", 6)]
    b1 = [slot["slot_id"] for slot in series.slots("B1", 0) if slot["scenario"] == "C3"]
    assert b1 == [c3_retry.B1_SLOT]
    assert series.granted_attempts(state, c3_retry.A_SLOT) == 3 and series.granted_attempts(state, c3_retry.B1_SLOT) == 3
    assert series.remaining_attempts(state["attempts"], False, series.granted_attempts(state, c3_retry.A_SLOT)) == 3
    assert series.remaining_attempts([], False, series.granted_attempts(state, c3_retry.B1_SLOT)) == 6
    assert series.granted_attempts(state, "B2-C3d-1") == 0 and series.granted_attempts(state, "A-C2c-1") == 0
    (event,) = state["audit"]
    assert (event["kind"], event["stopped_attempt"], event["slots"]) == (
        c3_retry.CONTINUE_EVENT, "A-C3c-1-attempt-3", ["A-C3c-1", "B1-C3-1"])


@pytest.mark.parametrize("defect,match", [
    (lambda s: s.update(reason_override="ten characters without the quote"), "3회 더 허가"),
    (lambda s: s.update(status="retryable_error"), "safety-stopped"),
    (lambda s: s.update(active_column="C2"), "safety-stopped"),
    (lambda s: s.update(pending_b2_build={"build": "x"}), "prepared B2 build"),
    (lambda s: s["settings_restore"]["verification"].update(profile="evaluation"), "verified baseline"),
    (lambda s: s["columns"]["C3"].pop("hint_rule"), "hint rule"),
    (lambda s: s["columns"]["C3"].update(terminal_rule={"rule": "x"}), "already recorded"),
    (lambda s: s.update(c3_attempt_caps=[{"rule": c3_retry.RETRY_RULE}]), "already recorded"),
    (lambda s: s["attempts"].append({**_a_row(1), "phase": "B1", "slot_id": "B1-C3-1"}), "precede C3 B1"),
    (lambda s: s["attempts"].__setitem__(0, _a_row(1, valid=True)), "indexed invalid"),
    (lambda s: s["attempts"].__setitem__(2, {**_a_row(3), "directory": "elsewhere"}), "indexed invalid"),
    (lambda s: s.update(attempts=[]), "one to 3"),
])
def test_continue_record_fails_closed(defect, match):
    state = _continue_state()
    defect(state)
    reason = state.pop("reason_override", CONTINUE_REASON)
    before = copy.deepcopy(state)
    with pytest.raises(ValueError, match=match):
        c3_retry.record_continue(state, reason=reason)
    assert state == before


@pytest.mark.parametrize("recorded", [False, True])
def test_dispatch_records_the_rule_and_the_run_gets_the_wrapped_product(tmp_path, recorded):
    seen = []

    def run(_case, _rag, path, **options):
        seen.append(options["product"])
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, "C3", run)
    entry = {"hint_rule": c3_retry.rule_record()}
    if recorded:
        entry["terminal_rule"] = c3_retry.terminal_record()
    manager.state.update(active_column="C3", columns={"C3": entry})
    name = "A-C3c-1-attempt-4"
    manager._record_activity_rule(slot, name)
    assert manager.state["columns"]["C3"].get("terminal_rule", {}).get("attempts", []) == ([name] if recorded else [])
    manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / name)
    (product,) = seen
    assert isinstance(product, c3_retry.NonTerminalCodeAction) is recorded
    if recorded:
        assert product._sidecar == tmp_path / c3_retry.TERMINAL_DIR / f"{name}.json"
    assert _restored()


def test_cli_records_the_continue_decision(tmp_path, monkeypatch):
    spec = {"run_cap_seconds": 123}
    state = {**_continue_state(), "spec_hash": series.digest(spec)}
    series.publish_json(tmp_path / "series.json", state)
    monkeypatch.setattr(series, "require_host_fence", lambda: None)
    record = series.c3_continue(tmp_path, spec, CONTINUE_REASON)
    stored = series.read(tmp_path / "series.json")
    assert stored["columns"]["C3"]["terminal_rule"]["rule"] == c3_retry.CONTINUE_RULE == record["terminal_rule"]["rule"]
    assert len(stored["c3_attempt_caps"]) == 2 and stored["audit"][-1]["kind"] == c3_retry.CONTINUE_EVENT


def test_a_later_handoff_or_other_code_is_terminal_again(tmp_path):
    product = FakeProduct(dict(FAILED), _link())
    wrapped = c3_retry.NonTerminalCodeAction(product, tmp_path / "x.json")
    assert wrapped.terminal_application("app-1") is None
    product.terminal = {"state": "handoff", "code": "analysis_unresolved_or_low_confidence"}
    assert wrapped.terminal_application("app-1") == product.terminal
    product.terminal = {"state": "failed", "code": "patch_tests_missing"}
    assert wrapped.terminal_application("app-1") == product.terminal
    assert product.probes == [("app-1",)]


def test_a_failing_probe_or_sidecar_write_does_not_poison_the_cache(tmp_path, monkeypatch):
    product = FakeProduct(dict(FAILED), _link())
    calls = []

    def probe(script, *args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("transport lost")
        return _link()

    product.probe = probe
    sidecar = tmp_path / "x.json"
    wrapped = c3_retry.NonTerminalCodeAction(product, sidecar)
    with pytest.raises(RuntimeError, match="transport lost"):
        wrapped.terminal_application("app-1")
    monkeypatch.setattr(c3_retry, "publish_json", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        wrapped.terminal_application("app-1")
    assert not sidecar.exists()
    monkeypatch.undo()
    assert wrapped.terminal_application("app-1") is None and len(series.read(sidecar)["events"]) == 1


# Closing-73: the closing-72 rule in a fresh directory.

def test_fresh_continue_records_the_rule_without_caps_and_fails_closed():
    state = _fresh_state()
    rule = c3_retry.record_fresh_continue(state, reason=CONTINUE_REASON, clock=lambda: 4.0, user="planner")
    assert state["columns"]["C3"]["terminal_rule"] is rule and rule["fresh"] is True
    assert (rule["rule"], rule["phases"], rule["attempts"]) == (c3_retry.CONTINUE_RULE, ["A", "B1"], [])
    assert "c3_attempt_caps" not in state and state["audit"][-1]["kind"] == c3_retry.CONTINUE_EVENT
    for defect, match in (
            (lambda s: s["columns"]["C3"].update(terminal_rule={"rule": "x"}), "already recorded"),
            (lambda s: s.update(active_column="C2"), "active column"),
            (lambda s: s["columns"].pop("C3"), "has not started"),
            (lambda s: s["attempts"].append({"column": "C3", "phase": "A", "slot_id": "A-C3c-1"}), "must precede"),
            (lambda s: s["columns"]["C3"].update(activity_rule={"attempts": ["B1-C3-1-attempt-1"]}), "must precede")):
        broken = _fresh_state()
        defect(broken)
        with pytest.raises(ValueError, match=match):
            c3_retry.record_fresh_continue(broken, reason=CONTINUE_REASON)
    with pytest.raises(ValueError, match="3회 더 허가"):
        c3_retry.record_fresh_continue(_fresh_state(), reason="ten characters, no quote")


@pytest.mark.parametrize("phase,recorded", [("A", True), ("B1", True), ("B2", False), ("control", False)])
def test_dispatch_with_both_launch_reasons_records_both_fresh_rules(tmp_path, phase, recorded):
    seen = []

    def run(_case, _rag, path, **options):
        seen.append(options["product"])
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, "C3", run)
    slot = {**slot, "phase": phase}
    manager.state.update(active_column="C3", columns={"C3": {"completed": ["control", "epoch"]}}, audit=[])
    manager.c3_rules_reason, manager.c3_continue_reason = FRESH_REASON, CONTINUE_REASON
    name = f"{phase}-C3-x-attempt-1"
    manager._record_activity_rule(slot, name)
    c3 = manager.state["columns"]["C3"]
    assert c3.get("terminal_rule", {}).get("attempts", []) == ([name] if recorded else [])
    if phase != "control":
        assert c3["hint_rule"]["attempts"] == [name]
        manager._record_activity_rule(slot, name.replace("attempt-1", "attempt-2"))
        assert len([e for e in manager.state["audit"] if e["kind"] == c3_retry.CONTINUE_EVENT]) == (1 if recorded else 0)
    manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / name)
    assert isinstance(seen[0], c3_retry.NonTerminalCodeAction) is recorded
