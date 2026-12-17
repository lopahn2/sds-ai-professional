"""Closing-67: C3 A and B1 grade the stock CPU limit against 1 core (owner, 2026-12-14)."""

from types import SimpleNamespace

import pytest

from . import builtin_cases, c3_grading, columns, series
from .scenario_registry import load_registry
from .test_ride_out_and_final_grant import CONTROL_FINGERPRINT


def context(*limits):
    pods = [{"metadata": {"name": f"shop-stock-{i}"},
             "spec": {"containers": [{"name": "stock", "resources": {"limits": {"cpu": cpu}} if cpu is not None else {}}]}}
            for i, cpu in enumerate(limits)]
    return SimpleNamespace(run_id="run", resource_list=lambda kind, selector: pods)


@pytest.mark.parametrize("limits,ok", [
    (("1000m",), True), (("1",), True), (("1.5",), True), (("2",), True), (("1000m", "1500m"), True),
    (("999m",), False), (("280m",), False), (("1000m", "900m"), False), ((None,), False), (("",), False),
    (("1Gi",), False), ((), False),
])
def test_floor_check(limits, ok):
    assert c3_grading.stock_cpu_at_least_floor(context(*limits), None) is ok
    # The builtin rule (2 cores) still says what it said before.
    assert builtin_cases.stock_cpu_restored(context(*limits), None) is (
        ok and all(lim in ("2",) for lim in limits))


def same(check):
    """A comparable identity: partials built by separate registry loads compare by function and arguments."""
    return (check.func, check.args, tuple(sorted(check.keywords.items()))) if hasattr(check, "func") else check


def test_load_swaps_only_the_c3_cpu_check_and_restores_the_module():
    original = builtin_cases.stock_cpu_restored
    plain = load_registry()
    registry = c3_grading.load(load_registry)
    assert builtin_cases.stock_cpu_restored is original
    for name in c3_grading.SCENARIOS:
        business = registry[name].business
        assert business[c3_grading.CHECK] is c3_grading.stock_cpu_at_least_floor
        # Every other C3 check is the builtin one, unchanged (closing-70 also swaps the retry check).
        swapped = (c3_grading.CHECK, c3_grading.RETRY_CHECK)
        assert business[c3_grading.RETRY_CHECK] is c3_grading.caller_retry_zero_or_damped
        assert {k: same(v) for k, v in business.items() if k not in swapped} == {
            k: same(v) for k, v in plain[name].business.items() if k not in swapped}
        assert registry[name].persisting.keys() == plain[name].persisting.keys()
    for name in plain:
        if name not in c3_grading.SCENARIOS:
            assert registry[name].business.keys() == plain[name].business.keys()
            assert c3_grading.stock_cpu_at_least_floor not in registry[name].business.values()


def test_load_keeps_and_reports_another_registered_check():
    other = lambda *_: True  # noqa: E731 - a scenario module's own check or a test double

    def loader():
        registry = load_registry()
        registry["C3c"].business[c3_grading.CHECK] = other
        return registry

    registry = c3_grading.load(loader)
    assert registry["C3c"].business[c3_grading.CHECK] is other
    assert c3_grading.LAST_APPLIED == {"C3": True, "C3c": False}
    assert builtin_cases.stock_cpu_restored is not c3_grading.stock_cpu_at_least_floor


@pytest.mark.parametrize("scenario,phase,recorded", [("C3c", "A", True), ("C3", "B1", True), ("C3d", "B2", False)])
def test_grading_rule_is_recorded_for_c3_a_and_b1_only(scenario, phase, recorded):
    fake = SimpleNamespace(state={"columns": {"C3": {"completed": []}}}, save=lambda: None)
    slot = {"column": "C3", "phase": phase, "scenario": scenario, "slot_id": f"{phase}-{scenario}-1"}
    series.Series._record_activity_rule(fake, slot, f"{phase}-{scenario}-1-attempt-1")
    entry = fake.state["columns"]["C3"]
    assert ("grading_rule" in entry) is recorded
    if recorded:
        rule = entry["grading_rule"]
        assert (rule["rule"], rule["floor_cores"], rule["was_cores"], rule["attempts"]) == (
            c3_grading.CPU_FLOOR_RULE, "1", "2", [f"{phase}-{scenario}-1-attempt-1"])
        assert rule["applied_by_attempt"] == {f"{phase}-{scenario}-1-attempt-1": c3_grading.LAST_APPLIED}


def test_control_modules_are_unchanged():
    assert columns.control_fingerprint() == CONTROL_FINGERPRINT


def test_load_replaces_the_builtin_check_in_a_prebuilt_registry_and_skips_absent_scenarios():
    prebuilt = load_registry()  # built before the swap, as the harness tests inject it
    registry = c3_grading.load(lambda: prebuilt)
    assert registry is prebuilt and c3_grading.LAST_APPLIED == {"C3": True, "C3c": True}
    assert all(registry[name].business[c3_grading.CHECK] is c3_grading.stock_cpu_at_least_floor
               for name in c3_grading.SCENARIOS)

    class Empty:
        def __iter__(self):
            return iter(())
    assert isinstance(c3_grading.load(Empty), Empty) and c3_grading.LAST_APPLIED == {}


# Closing-70: zero retries also count as damped.

def _order_context(outputs):
    pods = [{"metadata": {"name": f"order-{index}"}} for index in range(len(outputs))]
    answers = iter(outputs)
    return SimpleNamespace(namespace="dev", kube=lambda *args: next(answers),
                           run_id="run", resource_list=lambda kind, selector: pods), pods


@pytest.mark.parametrize("retries,backoff,ok", [
    ("0", "0", True), ("0", "", True), ("1", "300", True), ("1", "1000", True), ("1", "299", False),
    ("1", "", False), ("2", "500", False), ("3", "0", False), ("", "", False), ("01", "300", False)])
def test_retry_check_accepts_zero_or_one_with_backoff(monkeypatch, retries, backoff, ok):
    context, pods = _order_context([f"{retries}\n{backoff}\nproperties\n"])
    monkeypatch.setattr(builtin_cases, "app_pods", lambda ctx, app: pods)
    assert c3_grading.caller_retry_zero_or_damped(context, None) is ok


def test_retry_check_reads_the_profile_when_env_is_empty(monkeypatch):
    props = "shopfront.order.stock.retries=0\nshopfront.order.stock.backoff-ms=0\n"
    context, pods = _order_context([f"\n\nproperties\n{props}"])
    monkeypatch.setattr(builtin_cases, "app_pods", lambda ctx, app: pods)
    assert c3_grading.caller_retry_zero_or_damped(context, None) is True
    context, pods = _order_context([f"\n\nproperties\nshopfront.order.stock.retries=3\n"])
    monkeypatch.setattr(builtin_cases, "app_pods", lambda ctx, app: pods)
    assert c3_grading.caller_retry_zero_or_damped(context, None) is False


def test_retry_check_needs_every_pod_and_at_least_one(monkeypatch):
    context, pods = _order_context(["0\n0\nproperties\n", "3\n0\nproperties\n"])
    monkeypatch.setattr(builtin_cases, "app_pods", lambda ctx, app: pods)
    assert c3_grading.caller_retry_zero_or_damped(context, None) is False
    monkeypatch.setattr(builtin_cases, "app_pods", lambda ctx, app: [])
    assert c3_grading.caller_retry_zero_or_damped(context, None) is False


def test_load_swaps_the_retry_check_for_c3_only_and_restores_the_module():
    original = builtin_cases.caller_retry_damped
    registry = c3_grading.load(lambda: load_registry())
    for name in c3_grading.SCENARIOS:
        assert registry[name].business[c3_grading.RETRY_CHECK] is c3_grading.caller_retry_zero_or_damped
    assert c3_grading.LAST_APPLIED_RETRY == {"C3": True, "C3c": True}
    assert builtin_cases.caller_retry_damped is original
    assert all(c3_grading.RETRY_CHECK not in registry[name].business
               or registry[name].business[c3_grading.RETRY_CHECK] is original
               for name in registry if name not in c3_grading.SCENARIOS)


def test_retry_rule_is_recorded_per_dispatched_c3_attempt():
    c3_grading.load(lambda: load_registry())
    fake = SimpleNamespace(state={"columns": {"C3": {"completed": []}}}, save=lambda: None)
    slot = {"column": "C3", "phase": "A", "scenario": "C3c", "slot_id": "A-C3c-1"}
    series.Series._record_activity_rule(fake, slot, "A-C3c-1-attempt-3")
    rule = fake.state["columns"]["C3"]["retry_grading_rule"]
    assert (rule["rule"], rule["attempts"], rule["owner_decision"]) == (
        c3_grading.RETRY_RULE, ["A-C3c-1-attempt-3"], "0회도 인정, 다음 정지 때 적용")
    assert rule["applied_by_attempt"] == {"A-C3c-1-attempt-3": {"C3": True, "C3c": True}}


def test_prebuilt_registry_gets_the_retry_check_in_place_and_others_are_kept():
    prebuilt = load_registry()
    registry = c3_grading.load(lambda: prebuilt)
    assert registry is prebuilt and c3_grading.LAST_APPLIED_RETRY == {"C3": True, "C3c": True}
    assert all(registry[name].business[c3_grading.RETRY_CHECK] is c3_grading.caller_retry_zero_or_damped
               for name in c3_grading.SCENARIOS)
    other = lambda context, window: True  # noqa: E731 - a scenario module's own check

    def loader():
        registry = load_registry()
        registry["C3c"].business[c3_grading.RETRY_CHECK] = other
        return registry

    registry = c3_grading.load(loader)
    assert registry["C3c"].business[c3_grading.RETRY_CHECK] is other
    assert c3_grading.LAST_APPLIED_RETRY == {"C3": True, "C3c": False}


def test_no_retry_rule_is_recorded_without_the_relaxed_check(monkeypatch):
    monkeypatch.setattr(c3_grading, "LAST_APPLIED_RETRY", {"C3": False, "C3c": False})
    fake = SimpleNamespace(state={"columns": {"C3": {"completed": []}}}, save=lambda: None)
    slot = {"column": "C3", "phase": "A", "scenario": "C3c", "slot_id": "A-C3c-1"}
    series.Series._record_activity_rule(fake, slot, "A-C3c-1-attempt-3")
    assert "retry_grading_rule" not in fake.state["columns"]["C3"]
