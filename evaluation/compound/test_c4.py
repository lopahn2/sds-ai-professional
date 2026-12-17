"""C4 Part A driver: slot plan, epoch and freeze with the C4 leak rule, the dry probe, the pilot, the ten audited runs,
the per-attempt rules, safety-stop recovery and the result summary. Synthetic product, fixtures and receipts only."""

from contextlib import nullcontext
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from . import c3_retry, c4, clock_audit, columns, common_grader, operator_policy, receipts, series
from . import transport_ride_out as ride
from .artifacts import publish_json
from .test_column_series import reviewed
from .test_fair_harness import Clock, always
from .fixture_runtime import KubectlError
from .test_ride_out_and_final_grant import CONTROL_FINGERPRINT, DB_DOWN, flaky

ROLES = ("api", "application_api", "application_worker", "dashboard")
GENERAL = [{"doc_key": f"general-{n}.md", "kind": "runbook", "source": "internal-runbook", "content_hash": str(n) * 64,
            "document_id": n, "metadata_hash": "m", "chunks": []} for n in (1, 2)]
RESOLVED = [iid for iid in c4.INCIDENTS if iid not in c4.NO_RESOLUTION]
MEMORY = ([{"doc_key": f"analysis-{iid}.md", "source": "past-analysis", "incident_id": iid} for iid in c4.INCIDENTS]
          + [{"doc_key": f"evaluation-resolution-{n}.md", "source": "verified-resolution", "incident_id": iid}
             for n, iid in enumerate(RESOLVED, 101)])
RESOLUTION_OF = {row["incident_id"]: row["doc_key"] for row in MEMORY if row["source"] == "verified-resolution"}
ORIGINAL = (operator_policy.audit_activity, receipts.product_receipts, common_grader.grade)


def grade(injection, completed_at, recovered_after):
    """A verified LiveProbe grade whose last (+5 minute) window is observed `recovered_after` s after injection."""
    return {"completed_at": completed_at, "windows": [
        {"seconds": seconds, "passed": True, "observed_at": injection + recovered_after - 300 + seconds}
        for seconds in common_grader.WINDOWS]}


class C4Harness:
    """A fresh C4 directory after --phase 0 --preflight-only, with a synthetic product, fixture runner and clock."""

    def __init__(self, tmp_path, monkeypatch, name="c4", spec=None, image="1"):
        self.out = tmp_path / name
        self.spec = {"epoch_id": "epoch", "seed": 19, "smoke_proofs": str(tmp_path / f"{name}-proofs"),
                     "images": {role: {"selector": "app=" + role} for role in ROLES},
                     "evaluation_settings_baseline": {"evaluation_config_hash": "c" * 64}, **(spec or {})}
        self.inputs = {"images": {role: {"image": "sha256:" + image * 64} for role in ROLES},
                       "runner_releases": {"source": "same"}, "prices": {}, "general_documents": GENERAL}
        # What the synthetic product expects; a continuation (closing-80) overrides these.
        self.epoch_id, self.counts, self.probe_incidents = c4.EPOCH_ID, (9, 8), c4.PROBE_INCIDENTS
        self.registry = {case: always(case) for cases in series.CASES.values() for case in cases}
        self.clock = Clock()
        self.epoch = None
        self.manifest = None
        self.store = [dict(row, eligible=True) for row in MEMORY]
        self.frozen_general = GENERAL
        self.dry = {scenario: {"incident_id": iid, "found": True,
                               "best": {"doc": RESOLUTION_OF[iid], "source": "verified-resolution",
                                        "incident_id": iid, "similarity": 1.0}}
                    for scenario, iid in c4.PROBE_INCIDENTS.items()}
        self.calls = []
        self.runs = []
        self.outcomes = []
        self.flags = {}
        monkeypatch.setattr(series, "require_host_fence", lambda: None)
        monkeypatch.setattr(series.Series, "_restore_baseline",
                            lambda _: {"status": "verified", "verification": {"profile": "baseline"}})
        monkeypatch.setattr(series, "verify_state", Mock(side_effect=lambda *a: {"profile": a[-1]}))
        monkeypatch.setattr(series, "transition", Mock())
        monkeypatch.setattr(series, "check_leakage", Mock(side_effect=AssertionError("check_leakage called")))
        publish_json(Path(self.spec["smoke_proofs"]), {"checks": dict.fromkeys(series.SMOKES, True), "cleaned_at": 1,
                                                       "freeze_hash": series.digest(self.inputs)})
        self.reopen(series.Series)
        self.manager.execute("0", preflight_only=True)
        publish_json(self.out / "profile-state.json", {
            "images": {role: self.spec["images"][role] for role in series.RUNTIME_ROLES},
            "evaluation_settings_baseline": self.spec["evaluation_settings_baseline"]})
        self.reopen()

    def options(self, kube=True):
        return dict(**({"kube": Mock()} if kube else {}), run=self.run, preflight=lambda *a, **kw: (self.inputs, {}),
                    check=lambda *a, **kw: self.inputs, absent=Mock(), clock=self.clock.time, sleep=self.clock.sleep)

    def reopen(self, constructor=None, **kwargs):
        self.manager = (constructor or c4.C4Series)(self.spec, self.out, self.registry, self, **self.options(),
                                                    **kwargs)
        return self.manager

    # The synthetic product.

    def evaluation_idle(self):
        return True

    def status(self):
        return {"epoch_id": self.epoch["id"] if self.epoch else None,
                "started_at": self.epoch["started_at"] if self.epoch else None, "matches": bool(self.manifest),
                "manifest_hash": series.digest(self.manifest) if self.manifest else None}

    def cli(self, command, *args):
        self.calls.append((command, *args))
        if command == "mark-run":
            run_id, flag = args[1], args[3]
            self.flags.setdefault(run_id, []).append(flag)
            return {"run_id": run_id, flag: True}
        if command == "corpus-check":
            counts = json.loads(args[1])
            assert (counts["past-analysis"], counts["verified-resolution"]) == self.counts
            assert json.loads(args[3]) == series.general_identities(GENERAL)
            return {"matches": True}
        assert command == "corpus-epoch"
        if args[0] == "start":
            assert args[1:] == ("--id", self.epoch_id, "--since", c4.SINCE)
            self.epoch = self.epoch or {"id": args[2], "started_at": args[4], "manifest": None}
            return self.epoch
        if args[0] == "freeze":
            self.manifest = self.manifest or {
                "epoch_id": self.epoch["id"], "started_at": self.epoch["started_at"], "inheritance": [],
                "documents": self.frozen_general + [{"kind": "eval_memory", "doc_key": row["doc_key"],
                                                     "source": row["source"]} for row in self.store]}
            self.epoch["manifest"] = self.manifest
            return self.manifest
        assert args == ("status",)
        return self.status()

    def probe(self, script, *args):
        if script == c4.STORE_MEMORY:
            assert args == (self.epoch_id, c4.SINCE)
            return self.store
        if script == series.CORPUS_DOCUMENTS:
            return [{**row, "text": "synthetic"} for row in self.frozen_general + self.store]
        assert script == c4.DRY_PROBE and json.loads(args[0]) == self.probe_incidents
        return {"pin": {"epoch_id": self.epoch["id"], "manifest_hash": series.digest(self.manifest)},
                "candidates": len(self.store), "results": self.dry}

    # The synthetic fixture runner.

    def run(self, case, rag, path, *, seed, **options):
        self.runs.append({"name": path.name, "scenario": case.name, "rag": rag, "seed": seed,
                          "audit": operator_policy.audit_activity, "receipts": receipts.product_receipts,
                          "grade": common_grader.grade, "product": options["product"],
                          "next_hint": operator_policy.next_hint, "cap": options["run_cap"]})
        iid = 5000 + len(self.runs)
        now = self.clock.time()
        precedent = RESOLUTION_OF[2041] if rag == "on" else None
        row = {"scenario": case.name, "revision": case.revision, "seed": seed, "rag": rag, "settled": True,
               "run_id": f"run-{iid}",
               "engine": {"incident_id": iid, "cost_usd": 2.0 if rag == "off" else 1.0,
                          "model_calls": [{"role": "router"}, {"role": "cause_reasoner"}]},
               "marks": {"injection": now, "deadline": now + options["run_cap"], "engine_end": now + 600,
                         "verified_at": now + (1800 if rag == "off" else 900), "cleaned": now + 2000},
               "liveprobe_grade": grade(now, now + (1500 if rag == "off" else 600), 1800 if rag == "off" else 900),
               "product": {"group_level": "COMPLEX" if rag == "off" else "NORMAL"}, "rounds": [{}] * 3,
               "corpus_pin": self.status(), "rag_validation": {"valid": True, "errors": []},
               "rag_retrieval": {"precedent_reuse": {"retrieved_doc_ids": [precedent] if precedent else [],
                                                     "cited_doc_ids": [precedent] if precedent else []}}}
        for key, value in (self.outcomes.pop(0) if self.outcomes else {}).items():
            if value is None:
                row.pop(key, None)
            else:
                row[key] = value
        self.clock.now += 2000
        path.mkdir()
        publish_json(path / "liveprobe.json", row)
        return row

    # Driving.

    def state(self):
        return series.read(self.out / "series.json")

    def audit(self, decision="valid"):
        name = self.state()["awaiting_clock_audit"]
        target = self.out / name / "liveprobe.json"
        clock_audit.record(self.out, target, decision, "reviewed clock", reviewed(self.out, target))
        return name

    def step(self, decision="valid"):
        """Audit the paused attempt and relaunch, as the planner does after each C4 run."""
        name = self.audit(decision)
        result = self.reopen().execute_c4()
        return name, result


@pytest.fixture
def h(tmp_path, monkeypatch):
    return C4Harness(tmp_path, monkeypatch)


def test_slot_plan_order_ids_seeds_and_pilot():
    plan = c4.run_slots(19)
    assert [s["slot_id"] for s in plan] == [
        "C4-C2c-off-1", "C4-C2c-on-1", "C4-C2c-on-2", "C4-C2c-off-2", "C4-C1-off-1", "C4-C1-on-1", "C4-C1-on-2",
        "C4-C1-off-2", "C4-C2d-off-1", "C4-C2d-on-1"]
    assert {(s["phase"], s["order"], s["pair"], s["pilot"]) for s in plan} == {("B2", None, None, False)}
    # The seed each case has in the series (seed + its index in its phase), the same for both arms.
    assert {s["scenario"]: s["seed"] for s in plan} == {"C2c": 20, "C1": 19, "C2d": 20}
    pilot = c4.pilot_slot(19)
    assert (pilot["slot_id"], pilot["scenario"], pilot["rag"], pilot["phase"], pilot["seed"], pilot["pilot"]) == (
        "C4-pilot-C2c-on", "C2c", "on", "B2", 20, True)
    assert len(c4.expected_memory()) == 17 and c4.memory_problem(MEMORY) is None


def test_full_flow_pilot_runs_retry_measured_failure_and_completion(h):
    assert h.manager.execute_c4() == "pending_audit"
    entry = h.state()["columns"]["C4"]
    assert entry["completed"] == ["proofs", "epoch", "freeze", "probe"]
    assert h.calls[0] == ("corpus-epoch", "start", "--id", c4.EPOCH_ID, "--since", c4.SINCE)
    assert [c[0] for c in h.calls].count("corpus-check") == 1 and ("corpus-epoch", "freeze") in [c[:2] for c in h.calls]
    state = h.state()
    assert state["epoch"] == c4.EPOCH_ID and state["manifest_hash"] == series.digest(h.manifest)
    assert series.read(h.out / "corpus-manifest-C4.json") == h.manifest
    assert series.read(h.out / c4.DRY_PROBE_FILE)["missing"] == []
    assert state["awaiting_clock_audit"] == "C4-pilot-C2c-on-attempt-1"
    assert [r["name"] for r in h.runs] == ["C4-pilot-C2c-on-attempt-1"]

    # The pilot is indexed, flagged rehearsal through the product, and the first run is dispatched.
    assert h.step() == ("C4-pilot-C2c-on-attempt-1", "pending_audit")
    pilot = h.state()["columns"]["C4"]["pilot"]
    assert pilot["rehearsal"] is True and h.flags[pilot["run_id"]] == ["rehearsal"]
    assert pilot["result"]["retrieval"]["verified_precedent"] is True and pilot["gate"]["unmet"] == []
    assert pilot["result"]["t_verified_source"] == "grader_window"

    # Slot 2 (C2c on 1) ends invalid once and is retried; slot 5 (C1 off 1) reaches the cap unrecovered.
    capped = {"outcome": series.UNRECOVERED_WITHIN_CAP, "invalid_reason": series.UNRECOVERED_WITHIN_CAP,
              "liveprobe_grade": {"verified": False}, "marks": None}
    expected = ["C4-C2c-off-1-attempt-1", "C4-C2c-on-1-attempt-1", "C4-C2c-on-1-attempt-2", "C4-C2c-on-2-attempt-1",
                "C4-C2c-off-2-attempt-1", "C4-C1-off-1-attempt-1", "C4-C1-on-1-attempt-1", "C4-C1-on-2-attempt-1",
                "C4-C1-off-2-attempt-1", "C4-C2d-off-1-attempt-1", "C4-C2d-on-1-attempt-1"]
    audited = []
    while True:
        name = h.state()["awaiting_clock_audit"]
        if name == "C4-C2c-off-1-attempt-1":
            h.outcomes.append({"invalid_reason": "evaluation_engine_failed"})
        if name == "C4-C2c-off-2-attempt-1":
            now = h.clock.time()
            h.outcomes.append({**capped, "marks": {"injection": now, "deadline": now + series.B2_RUN_CAP_SECONDS,
                                                   "engine_end": now + 600, "cleaned": now + 2000}})
        audited.append(name)
        _, result = h.step()
        if result is None:
            break
        assert result == "pending_audit"
    assert audited == expected
    assert [r["name"] for r in h.runs] == ["C4-pilot-C2c-on-attempt-1", *expected]
    assert all(r["cap"] == series.B2_RUN_CAP_SECONDS for r in h.runs)
    state = h.state()
    assert state["status"] == "complete" and state["settings_restore"]["status"] == "verified"
    assert state["columns"]["C4"]["completed"] == list(c4.STEPS)
    rows = {row["directory"]: row for row in state["attempts"]}
    assert set(rows) == {"C4-pilot-C2c-on-attempt-1", *expected}
    retried = rows["C4-C2c-on-1-attempt-1"]
    assert (retried["valid"], retried["invalid_reason"], retried["status"]) == (
        False, "evaluation_engine_failed", "invalidation_confirmed")
    assert h.flags[retried["run_id"]] == ["invalid"]
    failure = rows["C4-C1-off-1-attempt-1"]
    assert (failure["valid"], failure["measured_failure"], failure["outcome"]) == (
        True, True, series.UNRECOVERED_WITHIN_CAP)
    for name, row in rows.items():
        assert row["column"] == "C4" and row["phase"] == "B2" and row["clock_audit_sha256"], name
        assert (row["activity_rule"], row["transport_rule"], row["read_effect_rule"], row["grader_ride_out_rule"]) == (
            series.ACTIVITY_RULE, ride.RIDE_OUT_RULE, series.READ_EFFECT_RULE, c3_retry.RIDE_OUT_RULE)
        assert "hint_rule" not in row and "terminal_rule" not in row and "non_terminal_code_actions" not in row
    entry = state["columns"]["C4"]
    for key in ("activity_rule", "transport_rule", "read_effect_rule", "grader_ride_out_rule"):
        assert entry[key]["attempts"] == [r["name"] for r in h.runs], key
    assert "hint_rule" not in entry and "terminal_rule" not in entry
    # A relaunch of a complete C4 series does nothing.
    before = list(h.runs)
    assert h.reopen().execute_c4() is None and h.runs == before

    summary = c4.summarize(h.out)
    assert summary == series.read(h.out / c4.SUMMARY)
    c2c = summary["scenarios"]["C2c"]
    assert c2c["arms"]["off"]["slots"] == ["C4-C2c-off-1", "C4-C2c-off-2"]
    assert c2c["arms"]["on"]["t_verified_min"]["mean"] == 15.0 and c2c["reduction_pct"]["t_verified_min"] == 50.0
    assert c2c["decision"]["criteria"]["verified_precedent"] is True
    assert c2c["decision"]["met"] is None  # These receipts carry no core runs (known_usd 0): cost undecidable.
    assert c2c["arms"]["on"]["unpriced_calls"] == 2
    c1 = summary["scenarios"]["C1"]
    assert c1["arms"]["off"]["measured_failures"] == 1 and c1["arms"]["off"]["t_verified_min"]["mean"] is None
    assert [a["slot_id"] for a in summary["attempts"] if a["pilot"]] == ["C4-pilot-C2c-on"]


def test_wrappers_installed_for_c4_only_and_restored(h):
    h.manager.execute_c4()
    run = h.runs[0]
    assert run["audit"].activity_rule == series.ACTIVITY_RULE
    assert run["receipts"].read_effect_rule == series.READ_EFFECT_RULE
    assert run["grade"].ride_out_rule == c3_retry.RIDE_OUT_RULE
    assert isinstance(run["product"], ride.RideOutProduct) and run["product"]._product is h
    assert not isinstance(run["product"], c3_retry.NonTerminalCodeAction)
    assert getattr(run["next_hint"], "hint_rule", None) is None  # No strategy hints.
    assert (operator_policy.audit_activity, receipts.product_receipts, common_grader.grade) == ORIGINAL


def test_c4_hooks_leave_other_columns_to_series(h):
    slot = {**c4.pilot_slot(19), "column": "C4"}
    assert h.manager.execute_c4() == "pending_audit"
    manager = h.reopen()
    assert manager._audited_slot(slot) and manager._column_mode("C4") and manager._column_mode("C2")
    assert manager._verify_f7_checkpoint("C4") == {}
    manager._check_on_cap(slot, 1)  # Never blocks for C4.
    plain = series.Series._audited_slot(manager, slot)
    assert plain is False and not series.Series._column_mode(manager, "C4")
    with pytest.raises(ValueError, match="use --c4"):
        manager.execute_column("C1")


@pytest.mark.parametrize("failures,blocked", [(2, False), (100, True)])
def test_mark_run_rides_out_a_db_connect_loss(h, failures, blocked):
    h.manager.state.update(active_column="C4", columns={"C4": {}})
    h.manager.product = Mock()
    h.manager.product.cli.side_effect = flaky(failures, result={"run_id": "r", "rehearsal": True},
                                              exc=KubectlError(DB_DOWN))
    if blocked:
        with pytest.raises(RuntimeError, match="mark-run write outcome unverified"):
            h.manager._write_command("mark-run", "--run-id", "r", "--flag", "rehearsal")
    else:
        assert h.manager._write_command("mark-run", "--run-id", "r", "--flag", "rehearsal")["rehearsal"] is True
    outages = h.state()["columns"]["C4"]["transport_outages"]
    assert [row["outcome"] for row in outages] == ["gave_up" if blocked else "recovered"]


def test_clock_audit_invalid_attempt_is_rerun_after_its_invalidation_resumes(h):
    assert h.manager.execute_c4() == "pending_audit"
    h.step()  # The pilot; C4-C2c-off-1-attempt-1 is dispatched.

    def unreachable(command, *args):
        if command == "mark-run":
            raise RuntimeError("transport down")
        return C4Harness.cli(h, command, *args)

    h.cli = unreachable
    h.audit("invalid")
    with pytest.raises(RuntimeError, match="awaiting clock-audit invalidation confirmation"):
        h.reopen().execute_c4()
    del h.cli
    h.reopen()  # Series._resume_invalidations confirms the C4 product invalidation and clears its own block.
    state = h.state()
    row = state["attempts"][-1]
    assert (row["directory"], row["invalid_reason"], row["status"]) == (
        "C4-C2c-off-1-attempt-1", "clock_audit_invalid", "invalidation_confirmed")
    assert "blocked" not in state and state["b2_slot_wait"]["next"] == "C4-C2c-off-1-attempt-2"
    assert h.flags[row["run_id"]] == ["invalid"]
    assert h.manager.execute_c4() == "pending_audit"
    assert h.state()["awaiting_clock_audit"] == "C4-C2c-off-1-attempt-2" and "b2_slot_wait" not in h.state()


def _block(h, match):
    with pytest.raises(RuntimeError, match=match):
        h.manager.execute_c4()
    state = h.state()
    assert state["status"] == "error" and match in state["blocked"]
    return state


@pytest.mark.parametrize("change,match", [
    (lambda h: h.store.append({"doc_key": "analysis-2099.md", "source": "past-analysis", "incident_id": 2099,
                               "eligible": True}), "unexpected incident 2099"),
    (lambda h: h.store.remove(next(r for r in h.store if r["incident_id"] == 2069
                                   and r["source"] == "verified-resolution")), "incident 2069: 0 verified-resolution"),
    (lambda h: h.store.append({"doc_key": "observed-1.md", "source": "observed-resolution", "incident_id": 2015,
                               "eligible": True}), "unexpected source observed-resolution"),
    (lambda h: h.store.append({"doc_key": "evaluation-resolution-999.md", "source": "verified-resolution",
                               "incident_id": 2056, "eligible": True}), "incident 2056: 1 verified-resolution"),
    (lambda h: h.store[0].update(eligible=False), "not eligible"),
])
def test_freeze_refuses_memory_outside_the_c4_set(h, change, match):
    change(h)
    _block(h, match)
    assert h.manifest is None and not (h.out / "corpus-manifest-C4.json").exists()
    assert h.state()["columns"]["C4"]["completed"] == ["proofs", "epoch"]


def test_freeze_refuses_a_changed_general_document(h):
    h.frozen_general = [GENERAL[0], {**GENERAL[1], "content_hash": "f" * 64}]
    _block(h, "general corpus differs from Phase 0")
    assert not (h.out / "corpus-manifest-C4.json").exists()


def test_proofs_must_match_the_freeze(h):
    publish_json(Path(h.spec["smoke_proofs"]), {"checks": dict.fromkeys(series.SMOKES, True), "cleaned_at": 1,
                                                "freeze_hash": "other"})
    with pytest.raises(RuntimeError, match="smoke proofs missing, failed or for a different freeze"):
        h.manager.execute_c4()
    assert h.calls == [] and "columns" not in h.state()


def test_epoch_refuses_a_different_start(h):
    h.epoch = {"id": c4.EPOCH_ID, "started_at": "2026-12-15T00:00:00+00:00", "manifest": None}
    _block(h, "unexpected C4 evaluation epoch")


def test_dry_probe_result_is_required(h):
    h.dry["C1"] = {"incident_id": 2017, "found": True,
                   "best": {"doc": "analysis-2017.md", "source": "past-analysis", "similarity": 0.8}}
    h.dry["C2d"]["best"] = {**h.dry["C2d"]["best"], "similarity": 0.4}
    _block(h, "no verified precedent for C1, C2d")
    assert series.read(h.out / c4.DRY_PROBE_FILE)["missing"] == ["C1", "C2d"]
    assert h.runs == []


def test_pilot_budget_blocks_and_the_planner_rerun_resumes(h):
    h.outcomes.append({"invalid_reason": "evaluation_engine_failed"})
    assert h.manager.execute_c4() == "pending_audit"
    h.audit()
    with pytest.raises(RuntimeError, match="pilot attempt budget"):
        h.reopen().execute_c4()
    state = h.state()
    assert (state["status"], state["blocked"]) == ("error", c4.PILOT_LIMIT)
    assert [r["name"] for r in h.runs] == ["C4-pilot-C2c-on-attempt-1"]
    with pytest.raises(ValueError, match="10-500"):
        c4.pilot_rerun(h.out, h.spec, "short")
    grant = c4.pilot_rerun(h.out, h.spec, "planner: rerun the pilot once after the engine failure")
    assert grant["stopped_attempt"] == "C4-pilot-C2c-on-attempt-1"
    assert h.state()["attempts"][-1][c4.EPOCH_KEY] == "c4-pilot-rerun-1"
    state = h.state()
    assert state["status"] == "retryable_error" and "blocked" not in state
    assert h.reopen().execute_c4() == "pending_audit"
    assert [r["name"] for r in h.runs] == ["C4-pilot-C2c-on-attempt-1", "C4-pilot-C2c-on-attempt-2"]
    with pytest.raises(ValueError, match="pilot attempt budget or gate"):
        c4.pilot_rerun(h.out, h.spec, "planner: another rerun is not a blocked state")


@pytest.mark.parametrize("outcome,unmet", [
    ({"rag_retrieval": {"precedent_reuse": {"retrieved_doc_ids": [], "cited_doc_ids": []}}},
     "no verified precedent retrieved and cited"),
    ({"rag_retrieval": {"precedent_reuse": {"retrieved_doc_ids": ["analysis-2041.md"],
                                            "cited_doc_ids": ["analysis-2041.md"]}}},
     "no verified precedent retrieved and cited"),
])
def test_pilot_gate_blocks_until_the_planner_accepts_or_reruns(h, outcome, unmet):
    h.outcomes.append(outcome)
    assert h.manager.execute_c4() == "pending_audit"
    h.audit()
    with pytest.raises(RuntimeError, match=c4.PILOT_GATE):
        h.reopen().execute_c4()
    state = h.state()
    assert unmet in state["blocked"] and state["blocked"].startswith(c4.PILOT_GATE + "C4-pilot-C2c-on-attempt-1")
    pilot = state["columns"]["C4"]["pilot"]
    assert pilot["gate"]["unmet"] == ["verified_precedent"] and h.flags[pilot["run_id"]] == ["rehearsal"]
    assert [r["name"] for r in h.runs] == ["C4-pilot-C2c-on-attempt-1"]
    # Without a decision a relaunch stays blocked.
    with pytest.raises(RuntimeError, match=c4.PILOT_GATE):
        h.reopen().execute_c4()
    with pytest.raises(ValueError, match="10-500"):
        c4.accept_pilot(h.out, h.spec, "short")
    record = c4.accept_pilot(h.out, h.spec, "planner: the precedent missed by signature variance; acceptable")
    assert record["unmet"] == ["verified_precedent"] and h.state()["audit"][-1]["kind"] == "c4_pilot_accepted"
    assert h.reopen().execute_c4() == "pending_audit"
    state = h.state()
    assert "pilot" in state["columns"]["C4"]["completed"]
    assert state["awaiting_clock_audit"] == "C4-C2c-off-1-attempt-1"
    assert h.flags[pilot["run_id"]] == ["rehearsal"]  # Flagged once.


def test_pilot_gate_rerun_retires_the_valid_pilot(h):
    h.outcomes.append({"rag_validation": {"valid": False, "errors": ["x"]}})
    assert h.manager.execute_c4() == "pending_audit"
    h.audit()
    with pytest.raises(RuntimeError, match="rag_validation not valid"):
        h.reopen().execute_c4()
    with pytest.raises(ValueError, match="phase specification changed"):
        c4.accept_pilot(h.out, {**h.spec, "seed": 1}, "planner: accepting under a changed specification")
    c4.pilot_rerun(h.out, h.spec, "planner: rerun the pilot after invalid retrieval accounting")
    entry = h.state()["columns"]["C4"]
    assert "pilot" not in entry and entry["pilot_history"][0]["gate"]["unmet"] == ["rag_validation"]
    assert h.reopen().execute_c4() == "pending_audit"
    assert h.state()["awaiting_clock_audit"] == "C4-pilot-C2c-on-attempt-2"
    h.step()
    entry = h.state()["columns"]["C4"]
    assert entry["pilot"]["directory"] == "C4-pilot-C2c-on-attempt-2" and entry["pilot"]["gate"]["unmet"] == []
    assert h.state()["awaiting_clock_audit"] == "C4-C2c-off-1-attempt-1"


def c4_cli(h, monkeypatch, spec_path):
    from evaluation.harness import fence

    constructor = c4.C4Series
    monkeypatch.setattr(fence, "FENCE", h.out.parent / "test-fence")
    monkeypatch.setattr(series, "load_registry", lambda _: h.registry)
    monkeypatch.setattr(series, "Product", lambda _: h)
    monkeypatch.setattr(series, "live_node_log_guard", lambda _: nullcontext())
    monkeypatch.setattr(c4, "C4Series", lambda *args, **kwargs: constructor(*args, **kwargs, **h.options(kube=False)))

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["series", "--out", str(h.out), "--spec", str(spec_path), *args])
        series.main()
    return cli


def test_cli_safety_stop_at_an_audit_pause_clear_and_relaunch(h, monkeypatch, tmp_path, capsys):
    spec_path = tmp_path / "spec.json"
    publish_json(spec_path, h.spec)
    cli = c4_cli(h, monkeypatch, spec_path)
    cli("--c4")
    assert "Awaiting clock audit" in capsys.readouterr().out
    (h.out / "SAFETY_STOP").touch()
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--c4")
    state = h.state()
    assert (state["status"], state["blocked"], state["columns"]["C4"]["blocked"]) == (
        "safety_stop", series.SAFETY_STOP, series.SAFETY_STOP)
    assert state["settings_restore"]["status"] == "verified"
    (h.out / "SAFETY_STOP").unlink()
    with pytest.raises(ValueError, match="no B2 build change"):
        cli("--clear-safety-stop", "--prepare-b2-build")
    cli("--clear-safety-stop")
    state = h.state()
    assert "status" not in state and "blocked" not in state["columns"]["C4"]
    assert state["audit"][-1]["stopped_attempt"] == "C4-pilot-C2c-on-attempt-1"
    h.audit()
    cli("--c4")
    state = h.state()
    assert state["columns"]["C4"]["pilot"]["directory"] == "C4-pilot-C2c-on-attempt-1"
    assert state["awaiting_clock_audit"] == "C4-C2c-off-1-attempt-1"


def test_safety_stop_of_an_attempt_and_clear(h):
    assert h.manager.execute_c4() == "pending_audit"
    h.step()
    h.outcomes.append({"invalid_reason": series.SAFETY_STOP})
    h.audit()
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        h.reopen().execute_c4()
    state = h.state()
    stopped = state["attempts"][-1]
    assert (stopped["directory"], stopped["invalid_reason"]) == ("C4-C2c-on-1-attempt-1", series.SAFETY_STOP)
    assert stopped["stopped_receipt_sha256"] and state["status"] == "safety_stop"
    h.reopen(clear_safety_stop=True)
    assert h.state()["audit"][-1]["stopped_attempt"] == "C4-C2c-on-1-attempt-1"
    h.audit()  # The stopped attempt's own clock decision, taken by the next relaunch.
    assert h.reopen().execute_c4() == "pending_audit"
    assert h.state()["awaiting_clock_audit"] == "C4-C2c-on-1-attempt-2"


def _receipt(out, name, *, rag, verified, fixed, cost, total_tokens, precedent=None, injection=1000.0):
    """fair_run pops marks.verified_at when receipts changed after the in-loop grade: the grader window counts."""
    path = out / name
    path.mkdir(parents=True)
    publish_json(path / "liveprobe.json", {
        "run_id": name, "marks": {"injection": injection, "engine_end": injection + 300},
        "liveprobe_grade": grade(injection, injection + fixed * 60, verified * 60),
        "engine": {"incident_id": 1, "cost_usd": cost, "model_calls": [{"role": "router"}]},
        "product": {"group_level": "NORMAL" if rag == "on" else "COMPLEX", "application_attempts": [],
                    "core_runs": [{"id": 1, "model": "m", "attempts": 1, "input_tokens": total_tokens,
                                   "output_tokens": 0, "cached_input_tokens": 0}]},
        "rounds": [{}, {}],
        "rag_retrieval": {"precedent_reuse": {"retrieved_doc_ids": [precedent] if precedent else [],
                                              "cited_doc_ids": [precedent] if precedent else []}}})


def _synthetic_series(out, cited=True, slots=None, change=None):
    rows = []
    timing = {"off": (30, 25, 4.0, 4_000_000), "on": (15, 10, 1.0, 1_000_000)}
    for slot in slots or c4.run_slots(0):
        verified, fixed, cost, tokens = timing[slot["rag"]]
        name = slot["slot_id"] + "-attempt-1"
        precedent = "evaluation-resolution-1.md" if slot["rag"] == "on" and cited else None
        _receipt(out, name, rag=slot["rag"], verified=verified, fixed=fixed, cost=cost, total_tokens=tokens,
                 precedent=precedent)
        row = {**slot, "column": "C4", "attempt": 1, "directory": name, "valid": True, "invalid_reason": None,
               "run_cap_seconds": series.B2_RUN_CAP_SECONDS}
        if change:
            receipt = series.read(out / name / "liveprobe.json")
            change(slot, row, receipt)
            publish_json(out / name / "liveprobe.json", receipt)
        rows.append(row)
    publish_json(out / "series.json", {"attempts": rows, "epoch": c4.EPOCH_ID, "manifest_hash": "h",
                                       "columns": {"C4": {"completed": list(c4.STEPS)}}})
    publish_json(out / "corpus-documents-C4.json", [{"doc_key": "evaluation-resolution-1.md",
                                                      "source": "verified-resolution", "incident_id": 2041}])
    publish_json(out / "prices.json", {"m": {"input": 1.0, "cached_input": 0.1, "output": 1.0}})


def test_summarize_means_reductions_and_decision_rule(tmp_path):
    _synthetic_series(tmp_path)
    summary = c4.summarize(tmp_path)
    c2c = summary["scenarios"]["C2c"]
    assert c2c["arms"]["off"]["t_verified_min"] == {"values": [30.0, 30.0], "mean": 30.0}
    assert c2c["arms"]["on"]["t_fix_min"]["mean"] == 10.0 and c2c["arms"]["on"]["cost_usd"]["mean"] == 1.0
    assert c2c["arms"]["off"]["total_cost_usd"]["mean"] == 4.0 and c2c["arms"]["on"]["total_cost_usd"]["mean"] == 1.0
    assert c2c["reduction_pct"] == {"t_verified_min": 50.0, "t_fix_min": 60.0, "first_analysis_min": 0.0,
                                    "cost_usd": 75.0, "total_cost_usd": 75.0}
    assert c2c["decision"]["met"] is True and c2c["decision"]["criteria"] == {
        "time": True, "cost": True, "verified_precedent": True}
    assert summary["scenarios"]["C2d"]["decision"] == {"judged": False, "reason": "bound case (design 4.5)"}
    attempt = next(a for a in summary["attempts"] if a["slot_id"] == "C4-C1-on-1")
    assert (attempt["first_analysis_min"], attempt["model_calls"], attempt["operator_rounds"],
            attempt["group_level"]) == (5.0, 1, 2, "NORMAL")
    assert attempt["retrieval"]["precedent_sources"] == {"evaluation-resolution-1.md": "verified-resolution"}


def test_summarize_rule_fails_without_a_cited_precedent_and_is_null_when_incomplete(tmp_path):
    _synthetic_series(tmp_path / "uncited", cited=False)
    decision = c4.summarize(tmp_path / "uncited")["scenarios"]["C1"]["decision"]
    assert decision["criteria"]["verified_precedent"] is False and decision["met"] is False
    _synthetic_series(tmp_path / "partial", slots=c4.run_slots(0)[:3])
    summary = c4.summarize(tmp_path / "partial")
    assert summary["scenarios"]["C2c"]["decision"]["met"] is None
    assert summary["scenarios"]["C1"]["arms"]["on"]["t_verified_min"]["mean"] is None


def _capped(slot_id):
    def change(slot, row, receipt):
        if slot["slot_id"] == slot_id:
            row.update(measured_failure=True, outcome=series.UNRECOVERED_WITHIN_CAP)
            receipt.update(outcome=series.UNRECOVERED_WITHIN_CAP, liveprobe_grade={"windows": []})
    return change


def test_times_follow_the_extractor(tmp_path):
    def change(slot, row, receipt):
        if slot["slot_id"] == "C4-C2c-on-2":  # A recovered run whose grade lacks windows: marks.verified_at.
            receipt["liveprobe_grade"] = {"completed_at": 1600.0}
            receipt["marks"]["verified_at"] = 1000.0 + 900
    _synthetic_series(tmp_path, change=change)
    attempts = {a["slot_id"]: a for a in c4.summarize(tmp_path)["attempts"]}
    assert (attempts["C4-C2c-on-1"]["t_verified_min"], attempts["C4-C2c-on-1"]["t_verified_source"]) == (
        15.0, "grader_window")
    assert (attempts["C4-C2c-on-2"]["t_verified_min"], attempts["C4-C2c-on-2"]["t_verified_source"],
            attempts["C4-C2c-on-2"]["t_fix_min"]) == (15.0, "marks.verified_at", None)


def test_on_arm_measured_failure_fails_the_rule_even_with_cost_undecided(tmp_path):
    def change(slot, row, receipt):
        _capped("C4-C1-on-1")(slot, row, receipt)
        if slot["slot_id"] == "C4-C1-on-2":
            receipt["product"] = {}  # No core runs at all: unpriced.
    _synthetic_series(tmp_path, change=change)
    c1 = c4.summarize(tmp_path)["scenarios"]["C1"]
    failed = c1["arms"]["on"]
    assert failed["measured_failures"] == 1 and failed["t_verified_min"]["values"][0] is None
    assert failed["t_fix_min"]["values"][0] is None and failed["unpriced_calls"] == 1
    decision = c1["decision"]
    assert decision["criteria"]["time"] is False and decision["met"] is False
    assert decision["cost_unpriced_calls"] == {"off": 0, "on": 1}


def test_off_arm_censored_uses_the_cap_as_a_lower_bound(tmp_path):
    _synthetic_series(tmp_path, change=_capped("C4-C2c-off-2"))
    c2c = c4.summarize(tmp_path)["scenarios"]["C2c"]
    decision = c2c["decision"]
    assert decision["off_censored"] is True and decision["criteria"]["time"] is True and decision["met"] is True
    assert decision["time_reduction_pct"] == round(100 * (105 - 15) / 105, 1)  # off mean (30 + 180) / 2
    assert "lower bound" in decision["time_note"] and c2c["arms"]["off"]["t_verified_min"]["mean"] is None


def test_reduction_is_compared_unrounded(tmp_path):
    def change(slot, row, receipt):
        if slot["scenario"] == "C2c" and slot["rag"] == "on":  # 24.012 min against 30: 19.96 %, shown as 20.0.
            receipt["liveprobe_grade"] = grade(1000.0, 1600.0, 24.012 * 60)
    _synthetic_series(tmp_path, change=change)
    decision = c4.summarize(tmp_path)["scenarios"]["C2c"]["decision"]
    assert decision["time_reduction_pct"] == 20.0 and decision["criteria"]["time"] is False
    assert decision["met"] is False


def test_control_modules_are_unchanged():
    assert columns.control_fingerprint() == CONTROL_FINGERPRINT


def test_pilot_gate_does_not_accept_a_capped_pilot_as_a_normal_end():
    metrics = {"retrieval": {"verified_precedent": True}}
    receipt = {"settled": True, "rag_validation": {"valid": True}}
    assert c4.pilot_gate({"valid": True}, receipt, metrics)["unmet"] == []
    assert c4.pilot_gate({"valid": True, "measured_failure": True}, receipt, metrics)["unmet"] == ["settled"]


# Closing-80: a C4 series that continues an earlier, stopped C4 series on a later build.

REMAINING = ["C4-C1-on-1", "C4-C1-on-2", "C4-C1-off-2", "C4-C2d-off-1", "C4-C2d-on-1"]
CARRIED = ["C4-C2c-off-1-attempt-1", "C4-C2c-on-1-attempt-2", "C4-C2c-on-2-attempt-1", "C4-C2c-off-2-attempt-1",
           "C4-C1-off-1-attempt-1"]


def stopped_series(h):
    """Drive `h` as the first C4 series went: the pilot, five valid runs (slot 2 retried once), then a safety stop
    of the sixth run (C1 on 1)."""
    assert h.manager.execute_c4() == "pending_audit"
    while True:
        name = h.state()["awaiting_clock_audit"]
        if name == "C4-C2c-off-1-attempt-1":
            h.outcomes.append({"invalid_reason": "evaluation_engine_failed"})
        if name == "C4-C1-off-1-attempt-1":
            break
        assert h.step()[1] == "pending_audit"
    h.outcomes.append({"invalid_reason": series.SAFETY_STOP})
    h.audit()
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        h.reopen().execute_c4()
    state = h.state()
    assert state["status"] == "safety_stop" and state["attempts"][-1]["directory"] == "C4-C1-on-1-attempt-1"
    return state


def continuation(h, tmp_path, monkeypatch, **spec):
    """A second C4 directory on another build whose spec continues the stopped series of `h`, and the synthetic
    product state it meets: the 17 documents plus the memory the product wrote in the five carried runs."""
    receipts_ = {name: series.read(h.out / name / "liveprobe.json") for name in CARRIED}
    incidents = [receipts_[name]["engine"]["incident_id"] for name in CARRIED]
    h2 = C4Harness(tmp_path, monkeypatch, name="c4b", image="2", spec={c4.CONTINUATION: str(h.out), **spec})
    h2.epoch_id, h2.counts = c4.CONTINUATION_EPOCH_ID, (14, 13)
    h2.store = [dict(row, eligible=True) for row in MEMORY] + [
        {"doc_key": key, "source": source, "incident_id": iid, "eligible": True} for iid in incidents
        for key, source in ((f"analysis-{iid}.md", "past-analysis"),
                            (f"evaluation-resolution-{iid}.md", "verified-resolution"))]
    c1 = incidents[-1]
    h2.probe_incidents = {"C1": c1, "C2d": 2069}
    h2.dry = {"C1": {"incident_id": c1, "found": True, "best": {
        "doc": f"evaluation-resolution-{c1}.md", "source": "verified-resolution", "incident_id": c1,
        "similarity": 0.5}}, "C2d": h.dry["C2d"]}
    return h2, incidents


def test_continuation_carries_the_valid_runs_and_runs_the_remaining_slots(h, tmp_path, monkeypatch):
    first = stopped_series(h)
    before = (h.out / "series.json").read_bytes()
    h2, incidents = continuation(h, tmp_path, monkeypatch)
    assert h2.manager.execute_c4() == "pending_audit"
    state = h2.state()
    entry = state["columns"]["C4"]
    # No second pilot: the steps through "pilot" are done and the first remaining slot is dispatched.
    assert entry["completed"] == list(c4.STEPS[:-1]) and "pilot" not in entry and entry["plan"] == REMAINING
    assert [r["name"] for r in h2.runs] == ["C4-C1-on-1-attempt-1"]
    assert state["awaiting_clock_audit"] == "C4-C1-on-1-attempt-1"
    record = entry["continuation"]
    assert record["from"] == str(h.out.resolve()) and record["epoch_id"] == c4.CONTINUATION_EPOCH_ID
    assert [item["directory"] for item in record["carried"]] == CARRIED
    assert [item["incident_id"] for item in record["carried"]] == incidents
    assert record["incidents"] == sorted({*c4.INCIDENTS, *incidents})
    assert record["build"] == first["columns"]["C4"]["build"]
    assert record["pilot"]["directory"] == "C4-pilot-C2c-on-attempt-1" and record["pilot"]["unmet"] == []
    assert record["carried_epoch"] == {"epoch_id": c4.EPOCH_ID, "manifest_hash": first["manifest_hash"]}
    assert entry["build"] != record["build"]  # The continuation runs on another build; both are recorded.
    # Its own epoch, with the 17 documents and the memory of the carried runs; the probe requires a same-case precedent.
    assert h2.calls[0] == ("corpus-epoch", "start", "--id", c4.CONTINUATION_EPOCH_ID, "--since", c4.SINCE)
    assert state["epoch"] == c4.CONTINUATION_EPOCH_ID and state["manifest_hash"] == series.digest(h2.manifest)
    check = series.read(h2.out / c4.MEMORY_CHECK)
    assert check["epoch_id"] == c4.CONTINUATION_EPOCH_ID and check["incidents"] == record["incidents"]
    assert len(check["store"]) == 27
    required = series.read(h2.out / c4.DRY_PROBE_FILE)["required"]
    assert required["incidents"] == {"C1": incidents[-1], "C2d": 2069}
    assert required["precedent_incidents"] == {"C1": sorted({2015, 2017, incidents[-1]}), "C2d": [2069, 2070]}

    while True:
        _, result = h2.step()
        if result is None:
            break
        assert result == "pending_audit"
    assert [r["name"] for r in h2.runs] == [slot + "-attempt-1" for slot in REMAINING]
    assert [r["seed"] for r in h2.runs] == [19, 19, 19, 20, 20]  # The seeds the same slots have in a full series.
    state = h2.state()
    assert state["status"] == "complete" and state["columns"]["C4"]["completed"] == list(c4.STEPS)
    assert {row["directory"] for row in state["attempts"]} == {slot + "-attempt-1" for slot in REMAINING}
    assert h2.flags == {}  # Nothing of the earlier series is flagged or re-marked.
    assert (h.out / "series.json").read_bytes() == before  # The earlier series is only read.
    assert h2.reopen().execute_c4() is None and len(h2.runs) == 5

    summary = c4.summarize(h2.out)
    assert summary["continuation"]["carried_slots"] == [name.rsplit("-attempt-", 1)[0] for name in CARRIED]
    assert summary["continuation"]["build"] == record["build"] and summary["epoch_id"] == c4.CONTINUATION_EPOCH_ID
    # The corpus the carried runs saw is named next to the continuation's own.
    assert summary["continuation"]["carried_epoch"] == record["carried_epoch"]
    assert summary["manifest_hash"] != record["carried_epoch"]["manifest_hash"]
    earlier = [a for a in summary["attempts"] if a.get("carried_from")]
    assert [a["directory"] for a in earlier if a["carried"]] == CARRIED
    assert {a["directory"] for a in earlier if not a["carried"]} == {
        "C4-pilot-C2c-on-attempt-1", "C4-C2c-on-1-attempt-1", "C4-C1-on-1-attempt-1"}
    c2c, c1, c2d = (summary["scenarios"][name] for name in ("C2c", "C1", "C2d"))
    assert c2c["arms"]["off"]["slots"] == ["C4-C2c-off-1", "C4-C2c-off-2"]
    assert c2c["arms"]["on"]["slots"] == ["C4-C2c-on-1", "C4-C2c-on-2"] and c2c["decision"]["complete"] is True
    assert c1["arms"]["off"]["slots"] == ["C4-C1-off-1", "C4-C1-off-2"]  # One carried, one run here.
    assert c1["arms"]["on"]["slots"] == ["C4-C1-on-1", "C4-C1-on-2"] and c1["decision"]["complete"] is True
    assert c1["reduction_pct"]["t_verified_min"] == 50.0 and c1["decision"]["criteria"]["verified_precedent"] is True
    assert (c2d["arms"]["off"]["n"], c2d["arms"]["on"]["n"]) == (1, 1)


def test_continuation_blocks_when_the_earlier_series_changes(h, tmp_path, monkeypatch):
    stopped_series(h)
    h2, _ = continuation(h, tmp_path, monkeypatch)
    assert h2.manager.execute_c4() == "pending_audit"
    target = h.out / CARRIED[0] / "liveprobe.json"
    publish_json(target, {**series.read(target), "rounds": []})
    h2.audit()
    with pytest.raises(RuntimeError, match="C4 continuation source changed: the earlier series.json changed|"
                                           "C4 continuation source changed: carried receipt"):
        h2.reopen().execute_c4()
    assert len(h2.runs) == 1
    with pytest.raises(ValueError, match="C4 continuation source changed"):
        c4.build_summary(h2.out)


def _audit_file(h, name):
    row = next(row for row in h.state()["attempts"] if row["directory"] == name)
    return h.out / next(iter(row["clock_audit_sha256"]))


@pytest.mark.parametrize("change,match", [
    (lambda h: publish_json(h.out / "C4-pilot-C2c-on-attempt-1" / "liveprobe.json", {}), "pilot receipt changed"),
    (lambda h: _audit_file(h, CARRIED[1]).write_text("{}"), "clock audit of carried run " + CARRIED[1]),
    (lambda h: _audit_file(h, CARRIED[-1]).unlink(), "clock audit of carried run " + CARRIED[-1]),
])
def test_continuation_blocks_when_a_pinned_file_of_the_earlier_series_changes(h, tmp_path, monkeypatch, change,
                                                                               match):
    """Review 2026-12-15: the pilot receipt and the carried runs' clock audits are checked at every launch too."""
    stopped_series(h)
    h2, _ = continuation(h, tmp_path, monkeypatch)
    assert h2.manager.execute_c4() == "pending_audit"
    record = h2.state()["columns"]["C4"]["continuation"]
    assert c4.continuation_problem(record) is None
    change(h)
    assert match in c4.continuation_problem(record)
    h2.audit()
    with pytest.raises(RuntimeError, match="C4 continuation source changed: .*" + match):
        h2.reopen().execute_c4()
    assert len(h2.runs) == 1
    with pytest.raises(ValueError, match="C4 continuation source changed"):
        c4.build_summary(h2.out)


def test_continuation_requires_the_specification_to_keep_naming_it(h, tmp_path, monkeypatch):
    stopped_series(h)
    h2, _ = continuation(h, tmp_path, monkeypatch)
    assert h2.manager.execute_c4() == "pending_audit"
    h2.audit()
    h2.spec = {key: value for key, value in h2.spec.items() if key != c4.CONTINUATION}
    with pytest.raises((RuntimeError, ValueError)):
        h2.reopen().execute_c4()
    assert len(h2.runs) == 1


def test_continuation_probe_requires_a_precedent_of_the_same_case(h, tmp_path, monkeypatch):
    stopped_series(h)
    h2, _ = continuation(h, tmp_path, monkeypatch)
    # The tie the first series hit: the best precedent for the C1 signature is another case's resolution (C1d, 2039).
    h2.dry["C1"]["best"] = {"doc": RESOLUTION_OF[2039], "source": "verified-resolution", "incident_id": 2039,
                            "similarity": 0.5}
    with pytest.raises(RuntimeError, match="C1"):
        h2.manager.execute_c4()
    assert series.read(h2.out / c4.DRY_PROBE_FILE)["missing"] == ["C1"] and h2.runs == []


@pytest.mark.parametrize("change,match", [
    (lambda h2: h2.store.pop(), "0 verified-resolution"),
    (lambda h2: h2.store.append({"doc_key": "analysis-5099.md", "source": "past-analysis", "incident_id": 5099,
                                 "eligible": True}), "unexpected incident 5099"),
])
def test_continuation_freeze_refuses_memory_outside_its_set(h, tmp_path, monkeypatch, change, match):
    stopped_series(h)
    h2, _ = continuation(h, tmp_path, monkeypatch)
    change(h2)
    with pytest.raises(RuntimeError, match=match):
        h2.manager.execute_c4()
    assert h2.runs == [] and h2.manifest is None


def _edit(h, change):
    state = h.state()
    change(state)
    publish_json(h.out / "series.json", state)


@pytest.mark.parametrize("change,match", [
    (lambda h: _edit(h, lambda s: s.update(status="error")), "not stopped by a safety stop"),
    (lambda h: _edit(h, lambda s: s["settings_restore"].update(status="pending")), "no verified baseline"),
    (lambda h: _edit(h, lambda s: s["attempts"][1].update(clock_audit_sha256={})), "no matching clock audit"),
    (lambda h: _edit(h, lambda s: s["attempts"][1].update(measured_failure=True)), "did not recover"),
    (lambda h: _edit(h, lambda s: s["attempts"][-1].update(status="invalidation_pending")), "unindexed or pending"),
    (lambda h: (h.out / "C4-C2d-on-1-attempt-9").mkdir(), "unindexed or pending"),
    (lambda h: _edit(h, lambda s: s["columns"]["C4"]["pilot"].update(receipt_sha256="0" * 64)), "pilot is not passed"),
    (lambda h: _edit(h, lambda s: s["columns"]["C4"]["pilot"]["gate"].update(unmet=["verified_precedent"])),
     "pilot is not passed"),
    (lambda h: _edit(h, lambda s: s["attempts"][1].update(seed=7)), "is not slot C4-C2c-off-1"),
    (lambda h: publish_json(h.out / "C4-C1-on-1-attempt-1" / "liveprobe.json", {}), "stopped attempt receipt differs"),
    (lambda h: (h.out / "series.json").unlink(), "no earlier C4 series.json"),
    (lambda h: _edit(h, lambda s: s["columns"]["C4"].pop("manifest_hash")), "no frozen corpus"),
    # A malformed earlier series is refused like an unfit one, not with a crash.
    (lambda h: _edit(h, lambda s: s["attempts"][1].pop("directory")), "cannot be read"),
    (lambda h: _edit(h, lambda s: s.update(attempts="none")), "cannot be read"),
])
def test_continuation_is_refused_for_an_unfit_earlier_series(h, tmp_path, monkeypatch, change, match):
    stopped_series(h)
    h2, _ = continuation(h, tmp_path, monkeypatch)
    change(h)
    with pytest.raises(ValueError, match=match):
        c4.continuation_record(h.out, 19)
    with pytest.raises(RuntimeError, match="C4 continuation refused"):
        h2.manager.execute_c4()
    assert h2.calls == [] and h2.runs == [] and "C4" not in h2.state().get("columns", {})


@pytest.mark.parametrize("position", [1, 2, 3, 4, 5])
def test_a_later_continuation_of_the_same_series_names_its_own_epoch(h, tmp_path, monkeypatch, position):
    """Closing-82: the first series is continued a second time on a later build. The earlier continuation froze the
    default epoch, so the new one names the next accepted id; the carried runs and the plan are the same.
    Closing-84: every later id is accepted the same way (one per later directory that continues the first series).
    Closing-87: two more ids in reserve."""
    stopped_series(h)
    assert len(set(c4.CONTINUATION_EPOCH_IDS)) == len(c4.CONTINUATION_EPOCH_IDS) == 6
    assert c4.CONTINUATION_EPOCH_IDS[1:] == tuple(f"fair-rerun-2026-12-03-C4{letter}" for letter in "cdefg")
    later = c4.CONTINUATION_EPOCH_IDS[position]
    assert later != c4.CONTINUATION_EPOCH_ID and c4.CONTINUATION_EPOCH_IDS[0] == c4.CONTINUATION_EPOCH_ID
    default = c4.continuation_record(h.out, 19)
    named = c4.continuation_record(h.out, 19, later)
    assert default["epoch_id"] == c4.CONTINUATION_EPOCH_ID and named["epoch_id"] == later
    assert {**named, "epoch_id": None} == {**default, "epoch_id": None}
    h2, incidents = continuation(h, tmp_path, monkeypatch, **{c4.CONTINUATION_EPOCH: later})
    h2.epoch_id = later
    assert h2.manager.execute_c4() == "pending_audit"
    state = h2.state()
    record = state["columns"]["C4"]["continuation"]
    assert record["epoch_id"] == later and state["epoch"] == later
    assert [item["incident_id"] for item in record["carried"]] == incidents
    assert h2.calls[0] == ("corpus-epoch", "start", "--id", later, "--since", c4.SINCE)
    assert series.read(h2.out / c4.MEMORY_CHECK)["epoch_id"] == later
    assert state["columns"]["C4"]["plan"] == REMAINING


@pytest.mark.parametrize("epoch", ["fair-rerun-2026-12-03-C4", "fair-rerun-2026-12-03-C4-unlisted", "", None, 7, ["x"]])
def test_continuation_refuses_an_epoch_outside_the_accepted_ids(h, tmp_path, monkeypatch, epoch):
    stopped_series(h)
    with pytest.raises(ValueError, match="continuation epoch"):
        c4.continuation_record(h.out, 19, epoch)
    if epoch:
        h2, _ = continuation(h, tmp_path, monkeypatch, **{c4.CONTINUATION_EPOCH: epoch})
        with pytest.raises(RuntimeError, match="C4 continuation refused"):
            h2.manager.execute_c4()
        assert h2.calls == [] and h2.runs == [] and "C4" not in h2.state().get("columns", {})


@pytest.mark.parametrize("epoch", [c4.CONTINUATION_EPOCH_IDS[1], c4.CONTINUATION_EPOCH_ID, None])
def test_a_first_series_refuses_the_continuation_epoch_key(tmp_path, monkeypatch, epoch):
    """The epoch key belongs to a continuation: a first series that carries it is blocked before any product call."""
    first = C4Harness(tmp_path, monkeypatch, name="c4x", spec={c4.CONTINUATION_EPOCH: epoch})
    with pytest.raises(RuntimeError, match="C4 continuation differs from the specification"):
        first.manager.execute_c4()
    assert first.calls == [] and first.runs == []
    assert "epoch" not in first.state() and "continuation" not in first.state()["columns"]["C4"]


def test_a_stored_continuation_blocks_when_its_epoch_and_the_specification_differ(h, tmp_path, monkeypatch):
    """The stored record, not the spec, names the epoch a started continuation uses; a mismatch is refused."""
    stopped_series(h)
    h2, _ = continuation(h, tmp_path, monkeypatch)
    assert h2.manager.execute_c4() == "pending_audit"
    calls = len(h2.calls)
    state = h2.state()
    state["columns"]["C4"]["continuation"]["epoch_id"] = c4.CONTINUATION_EPOCH_IDS[1]
    series.write_json(h2.out / "series.json", state)
    with pytest.raises(RuntimeError, match="C4 continuation differs from the specification"):
        h2.reopen().execute_c4()
    assert len(h2.calls) == calls


def test_continuation_refuses_a_series_with_nothing_to_carry_or_no_slot_left(h, tmp_path, monkeypatch):
    assert h.manager.execute_c4() == "pending_audit"
    (h.out / "SAFETY_STOP").touch()
    h.audit()
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        h.reopen().execute_c4()
    with pytest.raises(ValueError):
        c4.continuation_record(h.out, 19)
    # A continuation is not itself continued.
    with pytest.raises(ValueError, match="no earlier C4 series.json"):
        c4.continuation_record(tmp_path / "absent", 19)

