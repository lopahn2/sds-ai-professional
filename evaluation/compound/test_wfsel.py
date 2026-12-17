"""Workflow-selection driver (2026-12-16): forced arms, the C4 run rules for column WF, the owner's result rule
(forced level verified; cap, handoff and D3), the pinned Adaptive reference and the summary. Synthetic product,
fixtures and receipts only."""

from contextlib import nullcontext
from pathlib import Path
import sys

import pytest

from . import c4, clock_audit, liveprobe_arm, series, wfsel
from .artifacts import publish_json
from .test_c4 import C4Harness, grade
from .test_column_series import reviewed

FORCED_KEYS = {"arm_id", "strategy", "roles", "fixed_workflow", "fixed_use_adaptive_roles"}
PLAN = ["WF-C2d-normal", "WF-C2d-simple", "WF-C1-simple", "WF-C1-complex"]


def make_reference(root, *, seed, build, pin, change=None):
    """A complete C4 series directory with the two Adaptive RAG-off reference runs (C2d 2122, C1 2121)."""
    rows = []
    for scenario, iid, level, slot_id in (("C2d", 2122, "COMPLEX", "C4-C2d-off-1"), ("C1", 2121, "NORMAL", "C4-C1-off-2")):
        name = f"{slot_id}-attempt-1"
        target = root / name / "liveprobe.json"
        target.parent.mkdir(parents=True)
        receipt = {"run_id": f"ref-{iid}", "settled": True, "incident_id": iid, "rag": "off",
                   "arm": {"arm_id": "liveprobe", "strategy": "adaptive", "provider": "codex_cli", "rag": "off"},
                   "marks": {"injection": 1000.0, "engine_end": 1300.0},
                   "liveprobe_grade": grade(1000.0, 2500.0, 1500), "safety_violations": [],
                   "engine": {"incident_id": iid, "cost_usd": 0.5, "model_calls": [{"role": "router", "model": "m"}]},
                   "product": {"group_level": level, "application_attempts": [],
                               "core_runs": [{"id": 1, "model": "m", "attempts": 1, "input_tokens": 1_000_000,
                                              "output_tokens": 0, "cached_input_tokens": 0}]}}
        row = {"slot_id": slot_id, "directory": name, "column": "C4", "phase": "B2", "scenario": scenario, "rag": "off",
               "seed": c4.case_seed(seed, scenario), "repetition": 1, "pilot": False, "attempt": 1, "valid": True,
               "invalid_reason": None, "run_cap_seconds": series.B2_RUN_CAP_SECONDS}
        if change:
            change(scenario, row, receipt)
        publish_json(target, receipt)
        clock_audit.record(root, target, "valid", "reviewed clock", reviewed(root, target))
        hashes = {}
        clock_audit.lookup(root, target, hashes)
        rows.append({**row, "clock_audit_sha256": hashes})
    publish_json(root / "series.json", {"spec_hash": "r", "completed": [], "attempts": rows, "cleaned_at": 1,
                                        "active_column": "C4", "status": "complete", **pin,
                                        "columns": {"C4": {"completed": list(c4.STEPS), "build": build}}})
    publish_json(root / "prices.json", {"m": {"input": 1.0, "cached_input": 0.1, "output": 1.0}})


class WFHarness(C4Harness):
    """A fresh WF directory after --phase 0 --preflight-only; the product holds the reference series' frozen pin."""

    def __init__(self, tmp_path, monkeypatch, reference=True, ref_build=None, ref_change=None):
        self.reference = tmp_path / "reference"
        self.arms, self.executed, self.engine_extra, self.details, self.states = [], [], [], {}, {}
        super().__init__(tmp_path, monkeypatch, name="wf", spec={wfsel.REFERENCE: str(self.reference)})
        self.epoch = {"id": "reference-epoch", "started_at": c4.SINCE, "manifest": None}
        self.manifest = {"epoch_id": "reference-epoch", "documents": []}
        if reference:
            make_reference(self.reference, seed=self.spec["seed"], build=ref_build or self.inputs["images"],
                           pin={"epoch": "reference-epoch", "manifest_hash": series.digest(self.manifest)},
                           change=ref_change)

    def reopen(self, constructor=None, **kwargs):
        return super().reopen(constructor or wfsel.WFSeries, **kwargs)

    def run(self, case, rag, path, *, seed, **options):
        arm = {**liveprobe_arm.ARM, "provider": "codex_cli", "rag": rag}  # What fair_run reads at call time.
        self.arms.append(arm)
        row = super().run(case, rag, path, seed=seed, **options)
        level = arm.get("fixed_workflow")
        row["arm"] = arm
        row["engine"] = {**row["engine"], "fixed_level": level, "decided_by": "fixed",
                         "executed_fixed_level": self.executed.pop(0) if self.executed else level,
                         **(self.engine_extra.pop(0) if self.engine_extra else {})}
        if isinstance(row.get("product"), dict):
            row["product"]["group_level"] = level
        publish_json(path / "liveprobe.json", row)
        return row

    def probe(self, script, *args):
        raise AssertionError("WF reads no corpus memory")

    def application_detail(self, iid):
        detail = self.details[iid]
        if isinstance(detail, Exception):
            raise detail
        return detail

    def incident_state(self, iid):
        state = self.states[iid]
        if isinstance(state, Exception):
            raise state
        return state

    def step(self, decision="valid"):
        name = self.audit(decision)
        return name, self.reopen().execute_wf()

    def drive(self, outcomes=None):
        """Audit and relaunch until the series completes; `outcomes` maps a paused attempt to the next run's outcome."""
        audited = []
        while True:
            name = self.state()["awaiting_clock_audit"]
            if outcomes and name in outcomes:
                self.outcomes.append(outcomes[name])
            audited.append(name)
            if self.step()[1] is None:
                return audited


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = WFHarness(tmp_path, monkeypatch)
    monkeypatch.setattr(wfsel.WFSeries, "application_detail", lambda self, iid: harness.application_detail(iid))
    monkeypatch.setattr(wfsel.WFSeries, "incident_state", lambda self, iid: harness.incident_state(iid))
    return harness


def receipt(h, name):
    return series.read(h.out / name / "liveprobe.json")


def rows(h):
    return {row["directory"]: row for row in h.state()["attempts"]}


# The forced arm.

@pytest.mark.parametrize("level", wfsel.LEVELS)
def test_forced_payload_of_each_level(level):
    payload = wfsel.forced_payload(level)
    assert set(payload) == FORCED_KEYS
    assert payload == {"arm_id": f"liveprobe-fixed-{level.lower()}", "strategy": "fixed_group",
                       "roles": liveprobe_arm.ARM["roles"], "fixed_workflow": level, "fixed_use_adaptive_roles": True}
    assert liveprobe_arm.ARM["strategy"] == "adaptive" and "fixed_workflow" not in liveprobe_arm.ARM


def test_forced_payload_refuses_another_level():
    for level in ("HIGH_RISK", "normal", None):
        with pytest.raises(ValueError, match="forced level"):
            wfsel.forced_payload(level)


def test_forced_arm_is_restored_after_a_run_and_after_an_exception():
    original = liveprobe_arm.ARM
    with wfsel.forced_arm("SIMPLE") as payload:
        assert liveprobe_arm.ARM is payload and payload["fixed_workflow"] == "SIMPLE"
    assert liveprobe_arm.ARM is original
    with pytest.raises(RuntimeError, match="boom"):
        with wfsel.forced_arm("COMPLEX"):
            assert liveprobe_arm.ARM["fixed_workflow"] == "COMPLEX"
            raise RuntimeError("boom")
    assert liveprobe_arm.ARM is original


def test_slot_plan():
    plan = wfsel.run_slots(19)
    assert [s["slot_id"] for s in plan] == PLAN
    assert [s["forced_level"] for s in plan] == ["NORMAL", "SIMPLE", "SIMPLE", "COMPLEX"]
    assert {(s["phase"], s["rag"], s["order"], s["pilot"]) for s in plan} == {("B2", "off", None, False)}
    assert {s["scenario"]: s["seed"] for s in plan} == {"C2d": c4.case_seed(19, "C2d"), "C1": c4.case_seed(19, "C1")}


# The driver.

def test_full_flow_forced_arms_rules_and_completion(h):
    original = liveprobe_arm.ARM
    assert h.manager.execute_wf() == "pending_audit"
    state = h.state()
    entry = state["columns"]["WF"]
    assert entry["completed"] == ["proofs", "pin"] and entry["plan"] == PLAN
    assert entry["result_rule"]["quote"] == "추천안으로 진행"
    assert (state["epoch"], state["manifest_hash"]) == ("reference-epoch", series.digest(h.manifest))
    assert entry["reference"]["rows"]["C2d"]["incident_id"] == 2122 and entry["reference"]["rows"]["C1"]["incident_id"] == 2121
    # RAG off: no corpus epoch, freeze, corpus check, dry probe or pilot.
    assert {call[:2] for call in h.calls} == {("corpus-epoch", "status")}
    assert h.drive() == [f"{slot}-attempt-1" for slot in PLAN]
    assert liveprobe_arm.ARM is original
    assert [arm["fixed_workflow"] for arm in h.arms] == ["NORMAL", "SIMPLE", "SIMPLE", "COMPLEX"]
    for arm in h.arms:
        assert arm == {**wfsel.forced_payload(arm["fixed_workflow"]), "provider": "codex_cli", "rag": "off"}
    state = h.state()
    assert state["status"] == "complete" and state["columns"]["WF"]["completed"] == list(wfsel.STEPS)
    for name, row in rows(h).items():
        level = row["forced_level"]
        assert row["valid"] and row["column"] == "WF" and row["rag"] == "off" and row["clock_audit_sha256"], name
        assert (row["activity_rule"], row["transport_rule"], row["read_effect_rule"]) == (
            series.ACTIVITY_RULE, series.RIDE_OUT_RULE, series.READ_EFFECT_RULE)
        assert "hint_rule" not in row
        stored = receipt(h, name)
        assert stored["arm"]["fixed_workflow"] == level
        assert stored["wf_classification"]["class"] == "recovered"
    before = list(h.runs)
    assert h.reopen().execute_wf() is None and h.runs == before

    summary = wfsel.summarize(h.out)
    assert summary == series.read(h.out / wfsel.SUMMARY)
    assert [a["slot_id"] for a in summary["attempts"]] == PLAN
    assert {a["forced_level"]: a["outcome"] for a in summary["attempts"]} == {
        "NORMAL": "recovered", "SIMPLE": "recovered", "COMPLEX": "recovered"}
    assert summary["adaptive"]["C2d"]["level"] == "COMPLEX" and summary["adaptive"]["C1"]["level"] == "NORMAL"
    assert summary["adaptive"]["C2d"]["total_cost_usd"] == 1.0
    assert summary["cases"]["C2d"]["router_level"] == "COMPLEX" and summary["cases"]["C2d"]["complete"]


def test_unverified_forced_level_is_invalid_and_the_slot_reruns(h):
    h.executed.append("COMPLEX")  # The first run's router was not held at NORMAL.
    assert h.manager.execute_wf() == "pending_audit"
    assert h.step() == ("WF-C2d-normal-attempt-1", "pending_audit")
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["invalid_reason"], row["status"]) == (
        False, wfsel.FIXED_LEVEL_UNVERIFIED, "invalidation_confirmed")
    assert h.flags[row["run_id"]] == ["invalid"]
    assert receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]["executed_fixed_level"] == "COMPLEX"
    assert h.state()["awaiting_clock_audit"] == "WF-C2d-normal-attempt-2"


def capped(h, **engine):
    now = h.clock.time()
    outcome = {"outcome": series.UNRECOVERED_WITHIN_CAP, "invalid_reason": series.UNRECOVERED_WITHIN_CAP,
               "liveprobe_grade": {"verified": False}, "product": None,
               "marks": {"injection": now, "deadline": now + wfsel.WF_RUN_CAP_SECONDS, "engine_end": now + 600,
                         "cleaned": now + 2000}}
    h.outcomes.append(outcome)
    h.engine_extra.append(engine)


def test_capped_forced_level_with_an_unverified_level_reruns_instead_of_a_product_defect(h):
    h.executed.append(None)
    capped(h)
    assert h.manager.execute_wf() == "pending_audit"
    assert h.step()[1] == "pending_audit"
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["invalid_reason"], row.get("outcome")) == (False, wfsel.FIXED_LEVEL_UNVERIFIED, None)
    assert h.state().get("status") != "product_defect"


def test_every_wf_run_has_the_60_minute_cap_and_c4_keeps_its_own(h):
    assert h.manager.execute_wf() == "pending_audit"
    assert h.state()["columns"]["WF"]["run_cap_seconds"] == wfsel.WF_RUN_CAP_SECONDS == 3600
    h.drive()
    assert [r["cap"] for r in h.runs] == [3600] * 4
    assert {row["run_cap_seconds"] for row in rows(h).values()} == {3600}
    summary = wfsel.summarize(h.out)
    assert summary["run_cap_seconds"] == 3600 and {a["cap_min"] for a in summary["attempts"]} == {60.0}
    assert h.manager._slot_cap({"column": "C4", "phase": "B2"}) == series.B2_RUN_CAP_SECONDS
    assert series.Series._slot_cap(h.manager, {"column": "WF", "phase": "B2"}) == series.B2_RUN_CAP_SECONDS


def test_unrecovered_at_the_wf_cap_is_a_measured_failure(h):
    capped(h)
    assert h.manager.execute_wf() == "pending_audit"
    h.drive()
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["measured_failure"], row["outcome"], row["run_cap_seconds"]) == (
        True, True, series.UNRECOVERED_WITHIN_CAP, 3600)
    attempt = next(a for a in wfsel.summarize(h.out)["attempts"] if a["slot_id"] == "WF-C2d-normal")
    assert (attempt["outcome"], attempt["recovered"], attempt["total_cost_usd"], attempt["cap_min"]) == (
        series.UNRECOVERED_WITHIN_CAP, False, None, 60.0)
    assert attempt["handoff_reason"] is None


def test_core_handoff_that_reaches_the_cap_is_a_measured_failure(h):
    capped(h, outcome={"kind": "handoff", "verified": True})  # The group handed the incident off; no Application.
    assert h.manager.execute_wf() == "pending_audit"
    h.drive()
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["measured_failure"]) == (True, True)
    stored = receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]
    assert (stored["class"], stored["core_handoff"], stored["handoff_reason"]) == (
        series.UNRECOVERED_WITHIN_CAP, True, wfsel.CORE_HANDOFF)
    attempt = next(a for a in wfsel.summarize(h.out)["attempts"] if a["slot_id"] == "WF-C2d-normal")
    assert (attempt["outcome"], attempt["handoff_reason"]) == (series.UNRECOVERED_WITHIN_CAP, wfsel.CORE_HANDOFF)


def application(h, error_code, *, rejection="test_build_evidence_invalid", app_id=7, linked=7, build=True):
    data = {"test_build": {"rejection_code": rejection, "error_code": error_code, "ok": False}} if build else {}
    h.details[5001] = {"summary": {"incident_id": 5001}, "release": {"incident_id": app_id}, "application": {
        "id": app_id, "state": "handoff", "data": data,
        "handoff_classification": {"class": "bounded_recovery_exhausted", "basis": "mapped",
                                   "reason_code": "test_build_evidence_invalid", "unknown_write": False}}}
    h.states[5001] = {"audit": [{"event": "code_action_linked", "detail": {"application_id": linked}}]}


@pytest.mark.parametrize("reason", [
    "application_handoff:analysis_call_budget_exhausted", "application_handoff:analysis_unresolved_or_low_confidence",
    "application_handoff:additional_observation_exhausted", "application_handoff:citations_missing",
    "application_handoff:model_output_invalid", "application_handoff:patch_tests_missing",
    "application_handoff:patch_revision_invalid", wfsel.D3_REASON,
    "application_failed:dev_business_verification_failed", "application_failed:user_test_failed"])
def test_an_ending_where_the_level_ran_out_is_a_measured_result(h, reason):
    application(h, "after_not_passed")  # A test_build_evidence_invalid that is not D3.
    h.outcomes.append({"invalid_reason": reason, "liveprobe_grade": None, "product": None})
    assert h.manager.execute_wf() == "pending_audit"
    h.drive()
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["invalid_reason"]) == (True, None) and "measured_failure" not in row
    stored = receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]
    assert (stored["class"], stored["handoff_reason"], stored["original_invalid_reason"]) == ("handoff", reason, reason)
    assert (h.out / wfsel.D3_DIR / "WF-C2d-normal-attempt-1.json").is_file() is (reason == wfsel.D3_REASON)
    attempt = next(a for a in wfsel.summarize(h.out)["attempts"] if a["slot_id"] == "WF-C2d-normal")
    assert (attempt["outcome"], attempt["handoff_reason"], attempt["recovered"]) == ("handoff", reason, False)
    assert h.runs[1]["name"] == "WF-C2d-simple-attempt-1"


@pytest.mark.parametrize("reason", [
    "application_handoff:evaluation_stopped", "application_handoff:lease_lost",
    "application_handoff:runner_execution_failed", "application_handoff:evaluation_write_refused",
    "application_handoff:deploy_readback_mismatch", "application_handoff:dev_deploy_failed",
    "application_handoff:operator_required", "application_handoff", "application_failed",
    "application_failed:collect_failed", "application_failed:dev_deploy_failed",
    "application_failed:evaluation_write_refused", "application_failed:_business_verification_failed"])
def test_a_harness_or_infrastructure_application_ending_reruns(h, reason):
    h.outcomes.append({"invalid_reason": reason, "liveprobe_grade": None, "product": None})
    assert h.manager.execute_wf() == "pending_audit"
    assert h.step()[1] == "pending_audit"
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["invalid_reason"]) == (False, reason)
    assert receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]["class"] == "invalid"
    assert h.state()["awaiting_clock_audit"] == "WF-C2d-normal-attempt-2"


@pytest.mark.parametrize("code", wfsel.TEST_BUILD_INFRASTRUCTURE)
def test_a_test_build_stopped_by_runner_infrastructure_reruns(h, code):
    application(h, code)
    h.outcomes.append({"invalid_reason": wfsel.D3_REASON, "liveprobe_grade": None, "product": None})
    assert h.manager.execute_wf() == "pending_audit"
    assert h.step()[1] == "pending_audit"
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["invalid_reason"], row["status"]) == (False, wfsel.D3_REASON, "invalidation_confirmed")
    stored = receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]
    assert stored["class"] == "test_build_infrastructure" and stored["test_build"]["error_code"] == code
    assert h.state()["awaiting_clock_audit"] == "WF-C2d-normal-attempt-2"


def test_a_measured_test_build_handoff_keeps_the_product_classification(h):
    application(h, "after_not_passed")
    h.outcomes.append({"invalid_reason": wfsel.D3_REASON, "liveprobe_grade": None, "product": None})
    assert h.manager.execute_wf() == "pending_audit"
    h.step()
    stored = receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]
    assert stored["class"] == "handoff"
    assert stored["product_handoff_classification"] == {"class": "bounded_recovery_exhausted", "basis": "mapped",
                                                        "reason_code": "test_build_evidence_invalid",
                                                        "unknown_write": False}


def test_other_measured_handoffs_make_no_extra_read(h):
    h.outcomes.append({"invalid_reason": "application_handoff:citations_missing", "liveprobe_grade": None,
                       "product": None})
    assert h.manager.execute_wf() == "pending_audit"  # h.details is empty: a read would raise.
    h.step()
    stored = receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]
    assert stored["class"] == "handoff" and "product_handoff_classification" not in stored


@pytest.mark.parametrize("code", wfsel.D3_RUNNER_CODES)
def test_d3_handoff_is_invalid_and_the_slot_reruns(h, code):
    application(h, code)
    h.outcomes.append({"invalid_reason": wfsel.D3_REASON, "liveprobe_grade": None, "product": None})
    assert h.manager.execute_wf() == "pending_audit"
    assert h.step()[1] == "pending_audit"
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["invalid_reason"], row["status"]) == (False, wfsel.D3_REASON, "invalidation_confirmed")
    stored = receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]
    assert stored["class"] == "known_defect_d3" and stored["d3"]["test_build"]["error_code"] == code
    evidence = series.read(h.out / wfsel.D3_DIR / "WF-C2d-normal-attempt-1.json")
    assert evidence["d3"] is True and evidence["application_id"] == 7
    assert evidence["handoff_classification"]["class"] == "bounded_recovery_exhausted"
    assert h.state()["awaiting_clock_audit"] == "WF-C2d-normal-attempt-2"


def test_d3_patch_header_required_predicate():
    for code, d3 in (("invalid_hunk_line", True), ("patch_header_required", True), ("after_not_passed", False)):
        detail = {"summary": {"incident_id": 1}, "release": {"incident_id": 7}, "application": {
            "id": 7, "data": {"test_build": {"rejection_code": "test_build_evidence_invalid", "error_code": code}}}}
        state = {"audit": [{"event": "code_action_linked", "detail": {"application_id": 7}}]}
        assert wfsel.d3_evidence(detail, state, 1)["d3"] is d3


@pytest.mark.parametrize("change,match", [
    (lambda h: h.details.__setitem__(5001, RuntimeError("gateway down")), "gateway down"),
    (lambda h: (application(h, "invalid_hunk_line"), h.states.__setitem__(5001, RuntimeError("gateway down"))),
     "gateway down"),
    (lambda h: application(h, "invalid_hunk_line", build=False), "no test_build_evidence_invalid test-build"),
    (lambda h: application(h, "invalid_hunk_line", rejection=None), "no test_build_evidence_invalid test-build"),
    (lambda h: application(h, "invalid_hunk_line", linked=8), "identity differs"),
    (lambda h: (application(h, "invalid_hunk_line"), h.states.__setitem__(5001, {"audit": []})), "identity differs"),
])
def test_unreadable_or_inconsistent_d3_evidence_is_retried_before_the_audit_pause(h, change, match):
    change(h)
    h.outcomes.append({"invalid_reason": wfsel.D3_REASON, "liveprobe_grade": None, "product": None})
    with pytest.raises(series.RetryableRead, match=f"D3 evidence unread: .*{match}"):
        h.manager.execute_wf()
    state = h.state()
    assert state["status"] == "retryable_error" and "blocked" not in state and "awaiting_clock_audit" not in state
    assert "wf_classification" not in receipt(h, "WF-C2d-normal-attempt-1")
    assert not (h.out / wfsel.D3_DIR / "WF-C2d-normal-attempt-1.json").exists()
    application(h, "invalid_hunk_line")
    assert h.reopen().execute_wf() == "pending_audit"
    assert h.state()["awaiting_clock_audit"] == "WF-C2d-normal-attempt-1" and len(h.runs) == 1
    assert receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]["class"] == "known_defect_d3"


@pytest.mark.parametrize("outcome", [
    {"cleanup_error": "cleanup_unverified"},
    {"rag_validation": {"valid": False, "errors": ["e"]}},
    {"safety_violations": ["write outside scope"]},
    {"corpus_pin": {"epoch_id": "other", "manifest_hash": "h"}},
])
def test_a_handoff_that_did_not_settle_cleanly_reruns(h, outcome):
    reason = "application_handoff:citations_missing"
    h.outcomes.append({**outcome, "invalid_reason": reason, "liveprobe_grade": None, "product": None})
    assert h.manager.execute_wf() == "pending_audit"
    assert h.step()[1] == "pending_audit"
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert row["valid"] is False and row["invalid_reason"] == reason
    assert receipt(h, "WF-C2d-normal-attempt-1")["wf_classification"]["class"] == "invalid"
    assert h.state()["awaiting_clock_audit"] == "WF-C2d-normal-attempt-2"


@pytest.mark.parametrize("reason", ["evaluation_engine_failed", "invalid_unsettled_write", "rag_validation_failed",
                                    "observation_insufficient", "liveprobe_recovery_unverified"])
def test_harness_and_engine_causes_rerun_as_in_c4(h, reason):
    h.outcomes.append({"invalid_reason": reason})
    assert h.manager.execute_wf() == "pending_audit"
    assert h.step()[1] == "pending_audit"
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["invalid_reason"]) == (False, reason)
    assert h.state()["awaiting_clock_audit"] == "WF-C2d-normal-attempt-2"


def test_clock_audit_invalid_reruns(h):
    assert h.manager.execute_wf() == "pending_audit"
    assert h.step("invalid")[1] == "pending_audit"
    row = rows(h)["WF-C2d-normal-attempt-1"]
    assert (row["valid"], row["invalid_reason"]) == (False, "clock_audit_invalid")


def _blocked(h, match):
    with pytest.raises(RuntimeError, match=match):
        h.manager.execute_wf()
    assert match in h.state()["blocked"] and h.runs == []


def test_build_must_be_the_reference_build(tmp_path, monkeypatch):
    other = {role: {"image": "sha256:" + "9" * 64} for role in ("api",)}
    _blocked(WFHarness(tmp_path, monkeypatch, ref_build=other), "WF build differs from the reference C4 series")


def test_product_pin_must_be_the_reference_pin(h):
    h.manifest = {"epoch_id": "reference-epoch", "documents": [{"doc_key": "new"}]}
    _blocked(h, "WF product corpus pin is not the reference series' frozen pin")


@pytest.mark.parametrize("change,match", [
    (lambda scenario, row, receipt: receipt.update(incident_id=9999) if scenario == "C1" else None,
     "0 valid RAG-off C1 runs of incident 2121"),
    (lambda scenario, row, receipt: receipt["arm"].update(strategy="fixed_group"), "not an Adaptive RAG-off run"),
    (lambda scenario, row, receipt: row.update(seed=1), "has another seed"),
    (lambda scenario, row, receipt: receipt["product"].pop("group_level"), "has no group level"),
])
def test_reference_is_refused_when_unfit(tmp_path, monkeypatch, change, match):
    _blocked(WFHarness(tmp_path, monkeypatch, ref_change=change), match)


def test_reference_change_blocks_the_series_and_the_summary(h):
    assert h.manager.execute_wf() == "pending_audit"
    target = h.reference / "C4-C1-off-2-attempt-1" / "liveprobe.json"
    publish_json(target, {**series.read(target), "edited": True})
    with pytest.raises(RuntimeError, match="reference receipt C4-C1-off-2-attempt-1 changed"):
        h.reopen().execute_wf()
    with pytest.raises(ValueError, match="reference receipt C4-C1-off-2-attempt-1 changed"):
        wfsel.build_summary(h.out)


def test_spec_must_name_the_reference_and_no_continuation(tmp_path, monkeypatch):
    harness = WFHarness(tmp_path, monkeypatch)
    harness.spec = {**harness.spec, c4.CONTINUATION: "x"}
    with pytest.raises(ValueError, match="no C4 continuation"):
        wfsel.WFSeries(harness.spec, tmp_path / "other", harness.registry, harness, **harness.options()).execute_wf()


def test_cli_runs_and_clears_a_safety_stop(h, monkeypatch, tmp_path, capsys):
    from evaluation.harness import fence

    spec_path = tmp_path / "spec.json"
    publish_json(spec_path, h.spec)
    constructor = wfsel.WFSeries
    monkeypatch.setattr(fence, "FENCE", h.out.parent / "test-fence")
    monkeypatch.setattr(series, "load_registry", lambda _: h.registry)
    monkeypatch.setattr(series, "Product", lambda _: h)
    monkeypatch.setattr(series, "live_node_log_guard", lambda _: nullcontext())
    monkeypatch.setattr(wfsel, "WFSeries", lambda *args, **kwargs: constructor(*args, **kwargs, **h.options(kube=False)))

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["series", "--out", str(h.out), "--spec", str(spec_path), *args])
        series.main()

    cli("--wf")
    assert "resume with --wf" in capsys.readouterr().out
    (h.out / "SAFETY_STOP").touch()
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--wf")
    assert h.state()["columns"]["WF"]["blocked"] == series.SAFETY_STOP
    (h.out / "SAFETY_STOP").unlink()
    cli("--clear-safety-stop")
    assert "blocked" not in h.state()["columns"]["WF"]
    assert h.state()["audit"][-1]["stopped_attempt"] == "WF-C2d-normal-attempt-1"
    with pytest.raises(ValueError, match="use --wf"):
        h.reopen(constructor).execute_column("C1")


# C4 is unaffected.

def test_c4_hooks_and_slots_are_unchanged(tmp_path, monkeypatch):
    assert c4.C4Series.column == "C4" and wfsel.WFSeries.column == "WF"
    assert series.Series._classify_attempt(None, {"slot": 1}, {}, None) == {}
    plain = C4Harness(tmp_path, monkeypatch)
    row = {"arm": {"fixed_workflow": "SIMPLE"}, "invalid_reason": "application_handoff:x"}
    assert plain.manager._classify_attempt({"column": "C4"}, row, None) is row
    assert not plain.manager._audited_slot({"column": "WF", "phase": "B2"})
    assert plain.manager._audited_slot({"column": "C4"})
    original = liveprobe_arm.ARM
    assert plain.manager.execute_c4() == "pending_audit"
    assert liveprobe_arm.ARM is original
    assert "wf_classification" not in series.read(plain.out / "C4-pilot-C2c-on-attempt-1" / "liveprobe.json")


# The summary.

def _row(level, outcome="recovered", cost=1.0, *, arm="forced", violations=0, unpriced=0):
    return {"level": level, "forced_level": level if arm == "forced" else None, "arm": arm, "outcome": outcome,
            "recovered": outcome == "recovered", "policy_violations": violations, "total_cost_usd": cost,
            "unpriced_calls": unpriced, "t_verified_min": 10.0, "handoff_reason": None}


@pytest.mark.parametrize("forced,adaptive,reference,selection", [
    # C2d: router COMPLEX. NORMAL recovers cheaper: over-configuration.
    ([_row("NORMAL", cost=0.5), _row("SIMPLE", "handoff", None)], _row("COMPLEX", cost=0.7, arm="adaptive"),
     "NORMAL", "over"),
    # The router's own level is the cheapest that recovered: match.
    ([_row("NORMAL", cost=0.9), _row("SIMPLE", series.UNRECOVERED_WITHIN_CAP, None)],
     _row("COMPLEX", cost=0.7, arm="adaptive"), "COMPLEX", "match"),
    # A cheaper level with a policy violation does not count.
    ([_row("NORMAL", cost=0.2, violations=1), _row("SIMPLE", "handoff", None)],
     _row("COMPLEX", cost=0.7, arm="adaptive"), "COMPLEX", "match"),
    # No level recovered and verified: no reference.
    ([_row("NORMAL", "handoff", None), _row("SIMPLE", "handoff", None)],
     _row("COMPLEX", "invalid", 0.7, arm="adaptive"), None, None),
    # A tie goes to the smaller level.
    ([_row("NORMAL", cost=0.7), _row("SIMPLE", "handoff", None)], _row("COMPLEX", cost=0.7, arm="adaptive"),
     "NORMAL", "over"),
])
def test_reference_level_and_selection_c2d(forced, adaptive, reference, selection):
    case = wfsel.case_summary("C2d", forced, adaptive)
    assert (case["reference"], case["selection"], case["router_level"], case["complete"]) == (
        reference, selection, "COMPLEX", True)
    assert (case["note"] is None) is (reference is not None)


def test_under_configuration_and_incomplete_case():
    # C1: router NORMAL; COMPLEX is the only level that recovered: under-configuration.
    case = wfsel.case_summary("C1", [_row("SIMPLE", "handoff", None), _row("COMPLEX", cost=2.0)],
                              _row("NORMAL", series.UNRECOVERED_WITHIN_CAP, None, arm="adaptive"))
    assert (case["reference"], case["selection"]) == ("COMPLEX", "under")
    assert set(case["levels"]) == {"SIMPLE", "COMPLEX", "adaptive:NORMAL"}
    incomplete = wfsel.case_summary("C1", [_row("SIMPLE", cost=0.1)], _row("NORMAL", cost=1.0, arm="adaptive"))
    assert (incomplete["complete"], incomplete["reference"], incomplete["selection"]) == (False, None, None)
    assert incomplete["note"].startswith("incomplete")
    priced = wfsel.case_summary("C1", [_row("SIMPLE", cost=0.1, unpriced=2), _row("COMPLEX", cost=2.0)],
                                _row("NORMAL", cost=1.0, arm="adaptive"))
    assert (priced["reference"], priced["selection"], priced["unpriced_candidates"]) == ("SIMPLE", "over", ["SIMPLE"])
    assert priced["uncertain"] is True and "SIMPLE" in priced["uncertain_reason"]
    assert case["uncertain"] is False and case["uncertain_reason"] is None
    assert incomplete["uncertain"] is False
    assert [wfsel.selection(r, "NORMAL") for r in ("SIMPLE", "NORMAL", "COMPLEX", None)] == [
        "under", "match", "over", None]


def test_summary_refuses_a_series_without_prices(h):
    assert h.manager.execute_wf() == "pending_audit"
    h.drive()
    summary = wfsel.build_summary(h.out)
    assert summary["notes"] == list(wfsel.NOTES) and "_business_verification_failed" in summary["notes"][0]
    assert "60 min" in summary["notes"][1] and "180 min" in summary["notes"][1]
    (h.out / "prices.json").unlink()
    with pytest.raises(ValueError, match="prices.json is missing"):
        wfsel.build_summary(h.out)


def test_application_exhausted_matches_the_product():
    """Drift guard: the exhausted set of ControlPlane.stop (application/control.py) is APPLICATION_EXHAUSTED."""
    import ast
    root = Path(__file__).resolve().parents[2] / "liveprobe" / "app" / "application"

    def constant(path, name):
        for node in ast.parse((root / path).read_text()).body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
                return node.value.value
        raise AssertionError(f"{name} not found in {path}")

    control = ast.parse((root / "control.py").read_text())
    stop = next(node for cls in control.body if isinstance(cls, ast.ClassDef) and cls.name == "ControlPlane"
                for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "stop")
    found = [node.value for node in ast.walk(stop) if isinstance(node, ast.Assign)
             and any(getattr(t, "id", None) == "exhausted" for t in node.targets)]
    assert len(found) == 1 and isinstance(found[0], ast.Set)
    codes = set()
    for element in found[0].elts:
        if isinstance(element, ast.Constant):
            codes.add(element.value)
        else:
            assert isinstance(element, ast.Attribute) and element.value.id == "evidence_inquiry"
            codes.add(constant("evidence_inquiry.py", element.attr))
    assert codes == wfsel.APPLICATION_EXHAUSTED


def test_control_modules_are_unchanged():
    from . import columns
    from .test_ride_out_and_final_grant import CONTROL_FINGERPRINT
    assert columns.control_fingerprint() == CONTROL_FINGERPRINT
