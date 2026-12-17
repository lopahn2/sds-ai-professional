"""Column protocol integration tests using a simulated clock, product and fixture."""

from contextlib import nullcontext, redirect_stdout
from functools import partial
from io import StringIO
import errno
import json
import os
import subprocess
import signal
import shutil
from pathlib import Path
import sys
from unittest.mock import MagicMock, Mock

import pytest

from . import clock_audit, columns, common_grader, copytest, extract, preflight, series
from .artifacts import publish_json
from .columns import COLUMNS, STEPS
from .resolution_submission import submission_receipts
from .test_eval_settings_profile import Deployment
from .test_fair_harness import Clock, always


PUBLISHED_SEALED_DIGESTS = {"answer_keys.json": "2f46b16c1a2dad5b6d22569b7c337dbed349c4bb5a8cf6330947244a0099b6c8",
                            "answer_keys_d.json": "b415105780318652ee5fe17f6e5aa7c17682b8f19905c83d72335401b2ce7d16",
                            "reference_hooks_ab.py": "d6dc9b45b1fb1380904fd8c554c7947ed6ed5beed57b7781d3e928d5831330ed"}


class Harness:
    def __init__(self, tmp_path):
        self.out = tmp_path / "old"
        self.spec = {"epoch_id": "epoch", "seed": 19, "smoke_proofs": str(tmp_path / "proofs"),
                     "images": {"api": {"selector": "old"}}}
        self.inputs = {"images": {"api": {"image": "old"}}, "runner_releases": {"source": "same"},
                       "prices": {}, "general_documents": []}
        self.registry = {case: always(case) for cases in series.CASES.values() for case in cases}
        self.clock = Clock()
        self.events = []
        self.epoch = None
        self.manifest = None
        self.docs = []
        self.resolutions = []
        self.failure = None
        self.reopen()

    def reopen(self):
        proofs = {"checks": dict.fromkeys(series.SMOKES, True), "cleaned_at": 1,
                  "freeze_hash": series.digest(self.inputs)}
        publish_json(Path(self.spec["smoke_proofs"]), proofs)
        self.manager = series.Series(self.spec, self.out, self.registry, self, kube=Mock(), run=self.run,
                                     preflight=lambda *_: (self.inputs, {}), check=lambda *_: self.inputs,
                                     absent=Mock(), clock=self.clock.time, sleep=self.clock.sleep)

    def redeploy(self, name):
        self.out = self.out.parent / name
        self.inputs["images"] = {"api": {"image": name}}
        self.spec["images"] = {"api": {"selector": name}}
        self.reopen()

    def cli(self, command, op, *args):
        if command == "mark-run":
            return {"run_id": args[0], "invalid": True}
        if command == "corpus-check":
            counts = json.loads(args[0])
            for source in ("past-analysis", "verified-resolution"):
                assert counts[source] == sum(doc["source"] == source for doc in self.docs)
            return {"matches": True}
        assert command == "corpus-epoch"
        if op == "start":
            self.events.append(("start", args[1]))
            if self.epoch != args[1]:
                self.docs = []
                self.resolutions = []
                self.manifest = None
                self.epoch = args[1]
            return {"id": self.epoch, "manifest": self.manifest}
        if op == "freeze":
            self.events.append(("freeze", self.epoch))
            self.manifest = {"epoch_id": self.epoch,
                             "inheritance": [{"incident_id": iid} for iid in sorted({d["incident_id"] for d in self.docs})],
                             "documents": [{"kind": "eval_memory", "doc_key": d["doc_key"], "source": d["source"]}
                                           for d in self.docs]}
            return self.manifest
        assert op == "status"
        return {"epoch_id": self.epoch, "matches": bool(self.manifest),
                "manifest_hash": series.digest(self.manifest) if self.manifest else None}

    def probe(self, script, *args):
        if script == series.NO_WORKLOAD_GUARDS:
            return self.no_workload_guards
        if script == copytest.FROZEN_RESOLUTIONS:
            assert args == (series.digest(self.manifest),)
            return self.resolutions
        assert script == series.CORPUS_DOCUMENTS
        return self.docs

    def run(self, case, rag, path, *, seed, control=False, **kwargs):
        self.events.append(("run", case.name, control, rag, seed, self.epoch))
        iid = len(self.events)
        row = {"scenario": case.name, "revision": case.revision, "seed": seed, "rag": rag, "settled": True, "run_id": str(iid),
               "engine": {"incident_id": iid}, "marks": {"cleaned": self.clock.time()}}
        if control:
            row["positive_control"] = {"grade": {"verified": True}}
        elif self.failure:
            row.update(self.failure)
            self.failure = None
        elif case.name.endswith("d"):
            row["marks"].update(injection=self.clock.time(), deadline=self.clock.time() + kwargs["run_cap"])
            row["corpus_pin"] = self.cli("corpus-epoch", "status")
        else:
            receipt = {"id": case.name, "recovers": "C2d" if case.name == "C1" else None,
                       "kind": "kubernetes", "resource": {"kind": "Deployment", "namespace": "dev",
                                                         "name": case.name, "uid": str(iid)},
                       "fields": {"/spec/replicas": 2}}
            row.update(product={"has_analysis": True}, resolution={"verified": True, "receipts": [receipt]})
            self.resolutions.append({"doc_key": f"{iid}-verified-resolution", "incident_id": iid,
                                     "run_id": str(iid), "receipt_hash": series.digest(submission_receipts([receipt]))})
            self.docs.extend({"doc_key": f"{iid}-{source}", "source": source, "incident_id": iid, "text": "example"}
                             for source in ("past-analysis", "verified-resolution"))
        path.mkdir()
        publish_json(path / "liveprobe.json", row)
        return row

    def f7(self, column, verdict="eligible"):
        root = self.out / f"copy-test-{column}"
        root.mkdir()
        copy = {"manifest_hash": series.digest(self.manifest), "cases": {column + "d": verdict},
                "settled": True, "cleaned_at": self.clock.time(), "trials": [], "attempt": 1}
        copy["trials"] = [{"case": column + "d", "trial": 1, "status": {
            "eligible": "fail", "excluded": "inconclusive", "rejected": "pass"}[verdict]}]
        (root / "attempt-1").mkdir()
        publish_json(root / "attempt-1" / "results.json", copy)
        publish_json(root / "results.json", copy)

    def finish(self, column, **kwargs):
        assert self.manager.execute_column(column, **kwargs) == "awaiting_f7"
        self.f7(column)
        self.manager.execute_column(column)


@pytest.mark.parametrize("row_zero", [True, False])
def test_protocol_order_controls_epoch_seeds_and_b2_order(tmp_path, row_zero):
    h = Harness(tmp_path)
    with pytest.raises(ValueError, match="protocol order"):
        h.manager.execute_column("C2")
    if row_zero:
        h.manager.execute("0")
        h.reopen()
    for column in COLUMNS:
        h.finish(column)
        completed = h.manager.state["columns"][column]
        assert completed["completed"] == list(STEPS)
        epoch = "epoch" if column == "C1" else f"epoch-{column}"
        assert completed["epoch"] == epoch
        manifest = series.read(h.out / f"corpus-manifest-{column}.json")
        assert len(manifest["documents"]) == 4 and series.digest(manifest) == completed["manifest_hash"]
        assert (h.manager.state.get("status") == "complete") == (column == "C3")
        before = h.events.copy()
        h.manager.execute_column(column)
        assert h.events == before
        h.reopen()
    expected = []
    if row_zero:
        expected.extend(("run", c + "d", True, "off", 19 + i, None) for i, c in enumerate(COLUMNS))
    previous = None
    for i, c in enumerate(COLUMNS):
        if not row_zero:
            expected.append(("run", c + "d", True, "off", 19 + i, previous))
        epoch = "epoch" if i == 0 else f"epoch-{c}"
        expected.append(("start", epoch))
        expected.extend(("run", name, False, "off", 19 + i, epoch) for name in (c + "c", c))
        expected.append(("freeze", epoch))
        expected.extend(("run", c + "d", False, rag, 19 + i, epoch) for rag in ("off", "on"))
        previous = epoch
    assert h.events == expected
    assert h.manager.state["completed"] == (["0"] if row_zero else [])


def frozen_abba_spec(h):
    seed = h.spec["seed"]
    training = [row for phase in ("A", "B1") for row in series.slots(phase, seed)]
    legacy = [{"slot_id": f"B2-{case}-{order}", "phase": "B2", "scenario": case,
               "order": order, "pair": (order + 1) // 2, "seed": seed + index, "rag": rag}
              for index, case in enumerate(("C1d", "C2d", "C3d"))
              for order, rag in enumerate(("on", "off", "off", "on"), 1)]
    return {**h.spec, "slots": training + legacy}


def test_series_r4_resume_before_freeze_and_carry(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.spec = frozen_abba_spec(h)
    h.reopen()
    h.manager.execute("0")
    monkeypatch.setattr(h.manager, "_freeze_corpus", Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        h.manager.execute_column("C1")
    del h.manager.state["b2_order"]  # The closing-43 checkpoint predates the amendment.
    h.manager.save()
    source = h.out
    archive = (source / "source-spec.json").read_bytes()
    entry = h.manager.state["columns"]["C1"]
    assert entry["completed"] == ["control", "epoch", "A", "B1"]
    assert [r["phase"] for r in h.manager.state["attempts"]] == ["A", "B1"]
    h.events.clear()
    h.reopen()
    h.finish("C1")
    assert h.events == [("freeze", "epoch"), ("run", "C1d", False, "off", 19, "epoch"),
                        ("run", "C1d", False, "on", 19, "epoch")]
    assert (source / "source-spec.json").read_bytes() == archive
    assert h.manager.state["spec_hash"] == series.digest(h.spec)
    assert h.manager.state["b2_order"] == ["off", "on"]
    hashes = h.manager.state["columns"]["C1"]["evidence_sha256"]
    assert sorted(k for k in hashes if k.startswith("B2-")) == [
        "B2-C1d-1-attempt-1/liveprobe.json", "B2-C1d-2-attempt-1/liveprobe.json"]
    h.spec["slots"] = [r for phase in ("A", "B1", "B2") for r in series.slots(phase, 19)]
    h.redeploy("fixed")
    h.finish("C2", carry_from=source)
    extract._column_report(h.out, h.manager.state)
    report = series.read(h.out / "metrics.json")
    md = (h.out / "metrics.md").read_text()
    for column in ("C1", "C2"):
        rows = [r for r in report["runs"] if r["column"] == column and r["phase"] == "B2"]
        assert [(r["pair"], r["order"], r["rag"]) for r in rows] == [(1, 1, "off"), (1, 2, "on")]
        assert [line.split(" | ")[:5] for line in md.splitlines() if line.startswith(f"| B2-{column}d-")
                and "operator needed" in line] == [
            [f"| B2-{column}d-1", "1", "off", "1", "1"], [f"| B2-{column}d-2", "1", "on", "1", "2"]]


@pytest.mark.parametrize("defect", ["indexed", "unindexed", "changed_spec"])
def test_b2_amendment_refuses_incompatible_checkpoint(tmp_path, defect):
    h = Harness(tmp_path)
    h.spec = frozen_abba_spec(h)
    if defect == "changed_spec":
        h.spec["slots"][0]["seed"] += 1
    h.reopen()
    if defect == "indexed":
        h.manager.state["attempts"].append({"phase": "B2", "column": "C1"})
    elif defect == "unindexed":
        (h.out / "B2-C1d-1-attempt-1").mkdir()
    h.manager.save()
    before = h.manager.file.read_bytes()
    with pytest.raises(ValueError, match="after a B2 attempt|unrecognized frozen slot"):
        h.manager.execute_column("C1")
    assert h.manager.file.read_bytes() == before
    assert h.events == []


def test_migration_refuses_row_attempts_and_missing_control(tmp_path):
    h = Harness(tmp_path)
    h.manager.execute("0")
    h.manager.state["attempts"].append({"phase": "A"})
    with pytest.raises(ValueError, match="only row Phase 0"):
        h.manager.execute_column("C1")
    h.manager.state["attempts"].clear()
    path = h.out / "control-C1d" / "liveprobe.json"
    publish_json(path, {**series.read(path), "settled": False})
    with pytest.raises((RuntimeError, ValueError), match="control evidence"):
        h.manager.execute_column("C1")


def test_epoch_predecessor_pin_and_column_freeze_membership(tmp_path):
    h = Harness(tmp_path)
    h.finish("C1")
    h.manifest["documents"].clear()
    with pytest.raises(RuntimeError, match="previous column corpus"):
        h.manager.execute_column("C2")
    assert ("start", "epoch-C2") not in h.events


def test_freeze_rejects_equal_counts_from_wrong_incident(tmp_path):
    h = Harness(tmp_path)
    h.probe = lambda _: [{**doc, "incident_id": -1} for doc in h.docs]
    with pytest.raises(RuntimeError, match="lacks past-analysis"):
        h.manager.execute_column("C1")


@pytest.mark.parametrize("issue,reason", [("foreign", "incomplete"), ("rejected", "replay"), ("pin", "corpus"),
                                          ("leak", "leakage"), ("attempt_pin", "manifest mismatch")])
def test_f7_and_b2_refuse_bad_evidence(tmp_path, issue, reason):
    h = Harness(tmp_path)
    assert h.manager.execute_column("C1") == "awaiting_f7"
    h.f7("C1", "rejected" if issue == "rejected" else "eligible")
    path = h.out / "copy-test-C1" / "results.json"
    result = series.read(path)
    if issue == "foreign":
        result["cases"]["C2d"] = "eligible"
    if issue == "pin":
        result["manifest_hash"] = "different"
    if issue == "leak":
        h.docs[0]["text"] = "unique-C1d"
    if issue == "attempt_pin":
        h.failure = {"corpus_pin": {"epoch_id": "other", "manifest_hash": result["manifest_hash"]}}
    publish_json(path, result)
    with pytest.raises(RuntimeError, match=reason):
        h.manager.execute_column("C1")
    assert h.manager.state["blocked"]


def test_f7_excluded_and_other_case_leakage(tmp_path):
    h = Harness(tmp_path)
    h.manager.execute_column("C1")
    h.docs[0]["text"] = "unique-C2d"
    h.f7("C1", "excluded")
    h.manager.execute_column("C1")
    assert len(h.manager.state["attempts"]) == 2
    assert h.manager.state["columns"]["C1"]["copy_verdict"] == "excluded"


def test_resume_mid_pair_skips_valid_slots_and_keeps_invalids(tmp_path):
    h = Harness(tmp_path)
    h.failure = {"invalid_reason": "fixture error"}
    h.manager.execute_column("C1")
    h.f7("C1")
    original = h.manager._run_slot
    def run(slot):
        if slot["order"] == 2:
            raise series.RetryableRead("temporary read")
        original(slot)
    h.manager._run_slot = run
    with pytest.raises(series.RetryableRead):
        h.manager.execute_column("C1")
    h.reopen()
    assert h.manager.state["status"] == "retryable_error"
    h.manager.execute_column("C1")
    attempts = h.manager.state["attempts"]
    assert [r["order"] for r in attempts if r["phase"] == "B2"] == [1, 2]
    assert [r["valid"] for r in attempts if r["phase"] == "A"] == [False, True]


@pytest.mark.parametrize("missing", [1, 2])
def test_column_cannot_complete_without_both_b2_slots(tmp_path, missing):
    h = Harness(tmp_path)
    assert h.manager.execute_column("C1") == "awaiting_f7"
    h.f7("C1")
    run = h.manager._run_slot
    def omit_slot(slot):
        if slot["order"] != missing:
            run(slot)
    h.manager._run_slot = omit_slot
    error, message = (RuntimeError, "verified off cap") if missing == 1 else (ValueError, "attempts are incomplete")
    with pytest.raises(error, match=message):
        h.manager.execute_column("C1")
    entry = series.read(h.manager.file)["columns"]["C1"]
    assert "B2" not in entry["completed"] and "evidence_sha256" not in entry


@pytest.mark.parametrize("amended,order,rag,pair", [(True, 1, "off", 1), (True, 2, "on", 1), (False, 4, "on", 2)])
def test_extract_unindexed_b2_order(tmp_path, amended, order, rag, pair):
    h = Harness(tmp_path)
    publish_json(h.manager.freeze_file, {"inputs": h.inputs})
    path = h.out / f"B2-C1d-{order}-attempt-1"
    path.mkdir()
    publish_json(path / "liveprobe.json", {"rag": rag, "seed": 19})
    if amended:
        h.manager.state["b2_order"] = ["off", "on"]
    row, = extract._attempt_index(h.out, h.manager.state)
    assert (row["status"], row["pair"], row["order"], row["rag"]) == ("unindexed", pair, order, rag)


@pytest.mark.parametrize("failure", [{"outcome": series.UNRECOVERED_WITHIN_CAP}, {"invalid_reason": "cap_unconfirmed"}])
def test_carry_after_cap_preserves_build_and_source_evidence(tmp_path, failure):
    h = Harness(tmp_path)
    h.finish("C1")
    h.failure = failure
    with pytest.raises(RuntimeError):
        h.manager.execute_column("C2")
    source = h.out
    before = (source / "series.json").read_bytes()
    h.redeploy("fixed")
    h.finish("C2", carry_from=source)
    assert h.manager.state["columns"]["C1"]["source_dir"] == str(source)
    assert h.events.count(("start", "epoch-C2")) == 2
    assert sum(e[:3] == ("run", "C1d", True) for e in h.events) == 1
    extract._column_report(h.out, h.manager.state)
    report = series.read(h.out / "metrics.json")
    assert [row["build"]["api"]["image"] for row in report["runs"]] == ["old"] * 5 + ["fixed"] * 4
    assert [r["column"] for r in report["copy_tests"]] == ["C1", "C2"]
    assert [r["build"]["api"]["image"] for r in report["controls"]] == ["old", "old", "fixed"]
    assert (source / "series.json").read_bytes() == before
    # A second redeploy resolves the original C1 evidence directly.
    middle = h.out
    h.redeploy("fixed-again")
    h.finish("C3", carry_from=middle)
    assert [c.get("source_dir") for c in h.manager.state["columns"].values()] == [str(source), str(middle), None]


@pytest.mark.parametrize("defect", ["different_seed", "no_finished", "missing_attempt", "missing_control",
                                     "missing_copy", "missing_trial", "changed_manifest", "missing_slot"])
def test_carry_checks_spec_complete_prefix_and_evidence(tmp_path, defect):
    h = Harness(tmp_path)
    h.finish("C1")
    source = h.out
    if defect == "different_seed":
        h.spec["seed"] += 1
    elif defect == "no_finished":
        h.manager.state["columns"]["C1"]["completed"].pop()
        h.manager.save()
    elif defect == "missing_slot":
        h.manager.state["attempts"].pop()
        h.manager.save()
    elif defect == "changed_manifest":
        publish_json(source / "corpus-manifest-C1.json", {})
    else:
        path = {"missing_attempt": "B2-C1d-2-attempt-1/liveprobe.json", "missing_control": "control-C1d/liveprobe.json",
                "missing_copy": "copy-test-C1/results.json", "missing_trial": "copy-test-C1/attempt-1/results.json"}[defect]
        (source / path).unlink()
    h.redeploy("fixed")
    with pytest.raises((ValueError, FileNotFoundError)):
        h.manager.execute_column("C2", source)
    assert "columns" not in h.manager.state


@pytest.mark.parametrize("stopped", [False, True])
def test_copy_cli_scopes_trials_and_freeze(monkeypatch, tmp_path, stopped):
    h = Harness(tmp_path)
    h.finish("C1")
    h.manager.execute_column("C2")
    spec = tmp_path / "spec.json"
    publish_json(spec, h.spec)
    monkeypatch.setattr(sys, "argv", ["copytest", "--spec", str(spec), "--out", str(h.out), "--column", "C2"])
    monkeypatch.setattr(copytest, "host_fence", nullcontext)
    monkeypatch.setattr(copytest, "Product", lambda _: h)
    monkeypatch.setattr(copytest, "load_registry", lambda _: h.registry)
    monkeypatch.setattr(copytest, "freeze_inputs", lambda *_: h.inputs)
    monkeypatch.setattr(copytest, "k", lambda *_: json.dumps(
        {"metadata": {"labels": {"app.kubernetes.io/part-of": copytest.COPY_SYSTEM}}}))
    runner = Mock()
    def run(cases, runs, docs, **kwargs):
        # In this fixture C1's receipt recovers C2d. Only a receipt in C2's pinned
        # memory may disqualify C2d. Exercise the same trial expansion as live F7.
        foreign = series.read(h.out / "B1-C1-1-attempt-1" / "liveprobe.json")
        assert foreign["resolution"]["receipts"][0]["recovers"] == "C2d"
        trials = list(copytest.trial_specs(runs, docs, cases[0]))
        assert not any(r["recovers"] == "C2d" for t in trials for r in t.get("receipts", []))
        path = h.out / "copy-test-C2" / "attempt-1"
        path.mkdir()
        result = {"cases": {"C2d": "eligible"}, "trials": [{"case": "C2d", "trial": 1, "status": "fail"}],
                  "settled": True, "cleaned_at": h.clock.time(), "manifest_hash": series.digest(h.manifest)}
        publish_json(path / "results.json", result)
        return result
    runner.run.side_effect = run
    factory = Mock(return_value=runner)
    monkeypatch.setattr(copytest, "CopyTest", factory)
    if stopped:
        (h.out / "SAFETY_STOP").touch()
        with pytest.raises(series.SafetyStop):
            copytest.main()
        factory.assert_not_called()
        assert series.read(h.manager.file)["blocked"] == series.SAFETY_STOP
        return
    copytest.main()
    assert factory.call_args.args == (h.out / "copy-test-C2" / "attempt-1",)
    cases, runs, docs = runner.run.call_args.args
    assert [c.name for c in cases] == ["C2d"]
    assert [r["scenario"] for r in runs] == ["C2c", "C2"] and docs == h.docs
    h.manager.execute_column("C2")
    with pytest.raises(SystemExit):
        copytest.main()


@pytest.mark.parametrize("safety_stop", [True, False])
def test_profile_survives_f7_pause_and_restores_at_terminal(tmp_path, monkeypatch, safety_stop):
    h = Harness(tmp_path)
    h.spec["evaluation_settings_baseline"] = {}
    h.reopen()
    h.evaluation_idle = lambda: True
    monkeypatch.setattr(h.manager, "_settings_profile", lambda: {})
    transitions = Mock()
    monkeypatch.setattr(series, "transition", transitions)
    monkeypatch.setattr(series, "verify_state", lambda *_: {"verified": True})
    for column in COLUMNS:
        assert h.manager.execute_column(column) == "awaiting_f7"
        transitions.assert_not_called()
        if safety_stop:
            (h.out / "SAFETY_STOP").touch()
            with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
                h.manager.execute_column(column)
            assert h.manager.state["columns"][column]["blocked"] == series.SAFETY_STOP
            break
        h.f7(column)
        h.manager.execute_column(column)
    assert [c.args[-1] for c in transitions.call_args_list] == ["baseline"]
    assert h.manager.state["settings_restore"]["status"] == "verified"


def test_copy_journal_blocks_terminal_restoration(tmp_path):
    h = Harness(tmp_path)
    h.manager.execute_column("C1")
    (h.out / "profile-state.json").touch()
    journal = h.out / "copy-test-C1" / "attempt-1" / "fault-journal.json"
    journal.parent.mkdir(parents=True)
    journal.touch()
    (h.out / "SAFETY_STOP").touch()
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        h.manager.execute_column("C1")
    assert h.manager.state["settings_restore"]["status"] == "pending"
    assert "unsettled fault journal" in h.manager.state["settings_restore"]["error"]


def test_restart_first_column_with_same_epoch_id(tmp_path):
    h = Harness(tmp_path)
    h.manager.execute_column("C1")
    old_manifest = series.digest(h.manifest)
    h.redeploy("fixed")
    h.finish("C1")
    assert h.epoch == "epoch" and series.digest(h.manifest) != old_manifest
    assert h.events.count(("start", "epoch")) == 2


def test_migration_checks_frozen_harness_before_reusing_control(tmp_path):
    h = Harness(tmp_path)
    h.manager.execute("0")
    before = h.events.copy()
    h.inputs["runner_releases"]["source"] = "modified"
    with pytest.raises(RuntimeError, match="frozen product settings"):
        h.manager.execute_column("C1")
    assert h.events == before


@pytest.mark.parametrize("damage", ["summary", "document", "spec", "slot", "trial"])
def test_carry_reverifies_file_hashes_and_individual_f7(tmp_path, damage):
    h = Harness(tmp_path)
    h.finish("C1")
    source = h.out
    if damage == "summary":
        # Forge matching summary and checkpoint; the actual trial still failed.
        path = source / "copy-test-C1/results.json"
        summary = series.read(path)
        summary["cases"] = {"C1d": "excluded"}
        publish_json(path, summary)
        h.manager.state["columns"]["C1"]["copy_verdict"] = "excluded"
        h.manager.save()
    else:
        name = {"document": "corpus-documents-C1.json", "spec": "source-spec.json",
                "slot": "A-C1c-1-attempt-1/liveprobe.json", "trial": "copy-test-C1/attempt-1/results.json"}[damage]
        path = source / name
        path.write_bytes(path.read_bytes() + b" ")
    h.redeploy("fixed")
    with pytest.raises(ValueError, match="summary differs from trials|hash differs"):
        h.manager.execute_column("C2", source)
    assert "columns" not in h.manager.state


@pytest.mark.parametrize("damage", ["receipt", "inheritance", "source"])
def test_f7_scope_fails_closed_on_pin_membership_drift(tmp_path, damage):
    h = Harness(tmp_path)
    h.manager.execute_column("C1")
    runs = [series.read(h.out / row["directory"] / "liveprobe.json") for row in h.manager.state["attempts"]]
    entry = h.manager.state["columns"]["C1"]
    if damage == "receipt":
        runs[1]["resolution"]["receipts"].append({"id": "foreign"})
    elif damage == "inheritance":
        h.manifest["inheritance"].pop()
        publish_json(h.out / "corpus-manifest-C1.json", h.manifest)
        entry["manifest_hash"] = series.digest(h.manifest)
    else:
        h.docs[0]["incident_id"] = 12345
    with pytest.raises(ValueError, match="pinned corpus"):
        copytest._verify_receipt_scope(h.out, "C1", entry, runs, h.docs, h)


def test_history_only_carry_requires_last_cleanup_and_waits_f10(tmp_path):
    h = Harness(tmp_path)
    source = h.out
    h.failure = {"outcome": series.UNRECOVERED_WITHIN_CAP}
    with pytest.raises(RuntimeError):
        h.manager.execute_column("C1")
    path = source / "A-C1c-1-attempt-1/liveprobe.json"
    row = series.read(path)
    cleaned = h.clock.time() + 200
    row.update(settled=False)
    publish_json(path, row)
    h.redeploy("fixed")
    with pytest.raises(ValueError, match="cleanup"):
        h.manager.execute_column("C1", source)
    row.update(settled=True, marks={"cleaned": cleaned})
    publish_json(path, row)
    h.clock.now = cleaned
    h.finish("C1", carry_from=source)
    control = series.read(h.out / "control-C1d/liveprobe.json")
    assert control["marks"]["cleaned"] == cleaned + series.GAP
    extract._column_report(h.out, h.manager.state)
    results = series.read(h.out / "metrics.json")["runs"]
    assert [r["build"]["api"]["image"] for r in results] == ["old"] + ["fixed"] * 4
    assert results[0]["outcome"] == series.UNRECOVERED_WITHIN_CAP


def test_legacy_control_migration_compares_recorded_modules(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.manager.execute("0")
    directory = h.out / "control-C1d"
    binding = directory / "compatibility.json"
    h.manager.state.pop("control_fingerprints")
    h.manager.save()
    blobs = {}
    for module in columns.CONTROL_MODULES:
        path = f"evaluation/compound/{module}"
        blobs[path] = subprocess.check_output(["git", "rev-parse", f"{columns.LEGACY_HEAD}:{path}"], text=True).strip()
    operator = h.out / "operator-phase0"
    operator.mkdir()
    publish_json(operator / "launch.json", {"harness_head": "892fd50 (closing-42)"})
    publish_json(operator / "ready.json", {"checks": {"harness_provenance": {
        "passed": True, "head": columns.LEGACY_HEAD, "imported_module_git_blobs": blobs}}})
    # The current operator handles Application questions. Its bytes no longer
    # qualify for legacy control reuse. Exercise both real sets of module bytes.
    with pytest.raises(ValueError, match="legacy control harness fingerprint differs"):
        columns.bind_control(directory)
    original_read = Path.read_bytes
    archived = {Path(columns.__file__).parent / module: subprocess.check_output(
        ["git", "cat-file", "blob", blobs[f"evaluation/compound/{module}"]]) for module in columns.CONTROL_MODULES}
    def read_legacy(path):
        return archived[path] if path in archived else original_read(path)
    monkeypatch.setattr(Path, "read_bytes", read_legacy)
    assert h.manager.execute_column("C1") == "awaiting_f7"
    assert series.read(binding)["harness_sha256"] == columns.control_fingerprint()
    monkeypatch.setattr(Path, "read_bytes", lambda p: b"changed grader" if p.name == "common_grader.py" else read_legacy(p))
    with pytest.raises(ValueError, match="fingerprint"):
        columns.bind_control(directory)
    binding.unlink()
    with pytest.raises(ValueError, match="fingerprint"):
        columns.bind_control(directory)
    assert not binding.exists()


@pytest.mark.parametrize("failure", ["mark", "index"])
def test_extract_invalid_attempt_with_failed_publication(tmp_path, monkeypatch, failure):
    h = Harness(tmp_path)
    h.failure = {"invalid_reason": "fixture invalid"}
    cli = h.cli
    def mark(command, *args):
        if command == "mark-run":
            record, = series.read(h.manager.file)["attempts"]
            assert record["status"] == "invalidation_pending" and record["build"] == h.inputs["images"]
            raise OSError("mark failed")
        return cli(command, *args)
    monkeypatch.setattr(h, "cli", mark)
    if failure == "index":
        save = h.manager.save
        def crash():
            if h.manager.state["attempts"]:
                raise SystemExit("crash before index rename")
            save()
        monkeypatch.setattr(h.manager, "save", crash)
    with pytest.raises((RuntimeError, SystemExit), match="mark failed|crash before index"):
        h.manager.execute_column("C1")
    state = series.read(h.manager.file)
    extract._column_report(h.out, state)
    row, = series.read(h.out / "metrics.json")["runs"]
    assert row["status"] == ("invalidation_pending" if failure == "mark" else "unindexed")
    assert row["invalid_reason"] == "fixture invalid" and row["incident_id"] is not None
    assert row["cleanup"]["at"] > 0 and row["build"] == h.inputs["images"]


@pytest.mark.parametrize("journal", [False, True])
def test_carry_uses_last_f7_cleanup_record(tmp_path, journal):
    h = Harness(tmp_path)
    h.finish("C1")
    h.manager.execute_column("C2")
    source = h.out
    h.clock.sleep(123)
    h.f7("C2", "rejected")
    cleaned = h.clock.time()
    with pytest.raises(RuntimeError, match="replay"):
        h.manager.execute_column("C2")
    assert h.manager.state["cleaned_at"] < cleaned
    if journal:
        (source / "copy-test-C2/attempt-1/fault-journal.json").touch()
    h.redeploy("fixed")
    if journal:
        with pytest.raises(ValueError, match="unresolved"):
            h.manager.execute_column("C2", source)
    else:
        h.finish("C2", carry_from=source)
        assert series.read(h.out / "control-C2d/liveprobe.json")["marks"]["cleaned"] == cleaned + series.GAP


@pytest.mark.parametrize("change", ["missing", "foreign", "correct", "wrong_run", "noop"])
def test_f7_replay_matches_product_resolutions_before_dispatch(tmp_path, monkeypatch, change):
    h = Harness(tmp_path)
    training_run = h.manager.run
    def before_freeze(case, rag, path, **kwargs):
        row = training_run(case, rag, path, **kwargs)
        if case.name == "C1":
            # The fixture product has committed its independent resolution record.
            replay = row["resolution"]["receipts"]
            if change == "missing":
                replay.clear()
            elif change == "foreign":
                foreign = series.read(h.out / "A-C1c-1-attempt-1/liveprobe.json")
                replay.extend(foreign["resolution"]["receipts"])
            elif change == "wrong_run":
                row["run_id"] = "other-run"
            elif change == "noop":
                replay.insert(0, {**replay[0], "id": "noop", "fields": {},
                                  "operation": {"op": "scale", "replicas": 2}})
            publish_json(path / "liveprobe.json", row)
        return row
    h.manager.run = before_freeze
    assert h.manager.execute_column("C1") == "awaiting_f7"
    args = Mock(out=h.out, column="C1", literal_timeout=1)
    monkeypatch.setattr(copytest, "freeze_inputs", lambda *_: h.inputs)
    monkeypatch.setattr(copytest, "k", lambda *_: json.dumps(
        {"metadata": {"labels": {"app.kubernetes.io/part-of": copytest.COPY_SYSTEM}}}))
    factory = Mock()
    factory.return_value.run.return_value = {}
    monkeypatch.setattr(copytest, "CopyTest", factory)
    def dispatch():
        copytest._execute(args, h.spec, h.registry, [h.registry["C1d"]], h, h.manager.state)
    if change in ("correct", "noop"):
        dispatch()
        factory.return_value.run.assert_called_once()
        if change == "noop":
            row = series.read(h.out / "B1-C1-1-attempt-1/liveprobe.json")
            audit = row["resolution"]["receipts"]
            assert [r["id"] for r in audit] == ["noop", "C1"]
            entry = h.manager.state["columns"]["C1"]
            assert entry["training_receipts"][str(row["engine"]["incident_id"])] == series.digest(audit)
            cases, runs, docs = factory.return_value.run.call_args.args
            trials = list(copytest.trial_specs(runs, docs, cases[0]))
            assert [t["receipts"][0]["id"] for t in trials if t["kind"] == "standalone"] == ["C1c", "C1"]
            assert all(r["id"] != "noop" for t in trials for r in t.get("receipts", []))
    else:
        with pytest.raises(ValueError, match="product resolution records"):
            dispatch()
        factory.assert_not_called()


@pytest.mark.parametrize("resume", [True, False])
def test_changed_f7_bytes_prevent_next_b2_slot(tmp_path, resume):
    h = Harness(tmp_path)
    assert h.manager.execute_column("C1") == "awaiting_f7"
    h.f7("C1")
    before_slot = h.manager._run_slot
    path = h.out / "copy-test-C1/attempt-1/results.json"
    def next_slot(slot):
        if slot["order"] == 2:
            if resume:
                raise series.RetryableRead("injected interruption")
            path.write_bytes(path.read_bytes() + b" ")
        before_slot(slot)
    h.manager._run_slot = next_slot
    if resume:
        with pytest.raises(series.RetryableRead):
            h.manager.execute_column("C1")
        h.reopen()
        path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(RuntimeError, match="F7 evidence changed"):
        h.manager.execute_column("C1")
    assert len([r for r in h.manager.state["attempts"] if r["phase"] == "B2"]) == 1
    assert len([e for e in h.events if e[:3] == ("run", "C1d", False)]) == 1


@pytest.mark.parametrize("old_row", [True, False])
def test_control_resume_after_result_save(tmp_path, old_row):
    h = Harness(tmp_path)
    start = h.manager.run
    def crash(case, rag, path, **kwargs):
        start(case, rag, path, **kwargs)
        assert (path / "liveprobe.json").is_file()
        raise SystemExit("after result save")
    h.manager.run = crash
    with pytest.raises(SystemExit, match="result save"):
        if old_row:
            h.manager.execute("0")
        else:
            h.manager.execute_column("C1")
    binding = h.out / "control-C1d/compatibility.json"
    assert not binding.exists()
    if old_row:
        # Old partial row-mode directories predate fingerprints and operator migration evidence.
        h.manager.state.pop("control_fingerprints")
        h.manager.save()
    h.reopen()
    if old_row:
        h.manager.execute("0")
        assert h.manager.state["completed"] == ["0"] and not binding.exists()
    else:
        assert h.manager.execute_column("C1") == "awaiting_f7"
        assert series.read(binding)["harness_sha256"] == columns.control_fingerprint()
    assert sum(e[:3] == ("run", "C1d", True) for e in h.events) == 1


@pytest.mark.parametrize("valid_proof", [False, True])
def test_carry_binds_different_smoke_proof_path_to_new_build(tmp_path, valid_proof):
    h = Harness(tmp_path)
    h.finish("C1")
    source = h.out
    old_path = Path(h.spec["smoke_proofs"])
    original = old_path.read_bytes()
    new_path = tmp_path / "fixed-proof.json"
    h.spec["smoke_proofs"] = str(new_path)
    h.redeploy("fixed")
    if valid_proof:
        h.finish("C2", carry_from=source)
        assert series.read(h.out / "phase-zero-proofs.json") == series.read(new_path)
        assert series.read(new_path)["freeze_hash"] == series.digest(h.inputs)
    else:
        new_path.write_bytes(original)
        with pytest.raises(RuntimeError, match="different freeze"):
            h.manager.execute_column("C2", source)
        assert not (h.out / "control-C2d").exists()
    assert old_path.read_bytes() == original


def test_lost_invalidation_ack_reconciles_before_carry(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.finish("C1")
    source = h.out
    original = h.cli
    flagged = set()
    def product(command, *args):
        if command == "mark-run":
            run_id = args[1]
            if run_id not in flagged:
                flagged.add(run_id)
                raise OSError("lost mark acknowledgement")
            series.require_host_fence()
        return original(command, *args)
    h.cli = product
    h.failure = {"invalid_reason": "invalid training attempt"}
    with pytest.raises(RuntimeError, match="lost mark acknowledgement"):
        h.manager.execute_column("C2")
    pending = series.read(h.manager.file)["attempts"][-1]
    assert pending["status"] == "invalidation_pending" and flagged == {pending["run_id"]}
    events = list(h.events)
    from evaluation.harness import fence
    monkeypatch.setattr(fence, "FENCE", tmp_path / "host-fence")
    with fence.host_fence(), monkeypatch.context() as delayed:
        delayed.setattr(h, "cli", lambda *_: {"run_id": "different-run", "invalid": True})
        with pytest.raises(RuntimeError, match="not confirmed"):
            h.reopen()
        assert series.read(source / "series.json")["attempts"][-1]["status"] == "invalidation_pending"
    with fence.host_fence(), pytest.raises(RuntimeError, match="lost mark acknowledgement"):
        h.reopen()
    assert h.events == events
    assert series.read(source / "series.json")["attempts"][-1]["status"] == "invalidation_confirmed"
    h.redeploy("fixed")
    h.finish("C2", carry_from=source)
    assert h.manager.state["columns"]["C1"]["source_dir"] == str(source)


@pytest.fixture
def frozen_session(monkeypatch):
    from app import config
    import sqlalchemy
    from types import SimpleNamespace

    session = MagicMock()
    session.__enter__.return_value = session
    session.get_bind.return_value.dialect.name = "postgresql"
    engine = Mock()
    create = Mock(return_value=engine)
    constructor = Mock(return_value=session)
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(sqlalchemy_url=lambda: "offline"))
    monkeypatch.setattr(sqlalchemy, "create_engine", create)
    monkeypatch.setattr(sqlalchemy.orm, "Session", constructor)
    yield session
    create.assert_called_once_with("offline", connect_args={"connect_timeout": 10})
    constructor.assert_called_once_with(engine)
    session.begin.assert_called_once_with()
    session.__exit__.assert_called_once()
    engine.dispose.assert_called_once_with()


@pytest.mark.parametrize("missing", [False, True])
def test_f7_product_probe_follows_pinned_document_record(monkeypatch, capsys, frozen_session, missing):
    from datetime import datetime, timezone
    from app import eval_corpus
    from app.models import EvaluationResolution, RagDocument

    manifest = {"epoch_id": "epoch", "documents": [
        {"document_id": 7, "source": "verified-resolution", "doc_key": "resolution-11"},
        {"document_id": 8, "source": "past-analysis", "doc_key": "analysis-12"}]}
    epoch = {"id": "epoch", "manifest": manifest}
    pin = series.digest(manifest)
    doc = RagDocument(id=7, doc_key="resolution-11", incident_id=12, meta={"resolution_record_id": 11})
    resolution = EvaluationResolution(id=11, incident_id=12, run_id="training-run", receipt_hash="a" * 64,
                                      verified_at=datetime(2026, 12, 9, tzinfo=timezone.utc))
    records = {(RagDocument, 7): doc, (EvaluationResolution, 11): None if missing else resolution}
    frozen_session.get.side_effect = lambda model, key: records[model, key]
    monkeypatch.setattr(eval_corpus, "epoch_state", lambda _: epoch)
    monkeypatch.setattr(eval_corpus, "manifest_matches", lambda *_: True)
    monkeypatch.setattr(sys, "argv", ["-", pin])
    if missing:
        with pytest.raises(ValueError, match="resolution record"):
            exec(copytest.FROZEN_RESOLUTIONS, {})
    else:
        exec(copytest.FROZEN_RESOLUTIONS, {})
        assert json.loads(capsys.readouterr().out) == [
            {"doc_key": doc.doc_key, "incident_id": 12, "run_id": "training-run", "receipt_hash": "a" * 64}]


def test_f7_lock_timeout_exits_before_trial(tmp_path, monkeypatch, frozen_session):
    from sqlalchemy.exc import OperationalError

    h = Harness(tmp_path)
    assert h.manager.execute_column("C1") == "awaiting_f7"
    spec = tmp_path / "spec.json"
    publish_json(spec, h.spec)
    monkeypatch.setattr(sys, "argv", ["copytest", "--spec", str(spec), "--out", str(h.out), "--column", "C1"])
    fence = MagicMock()
    monkeypatch.setattr(copytest, "host_fence", lambda: fence)
    monkeypatch.setattr(copytest, "Product", lambda _: h)
    monkeypatch.setattr(copytest, "load_registry", lambda _: h.registry)
    monkeypatch.setattr(copytest, "freeze_inputs", lambda *_: h.inputs)
    monkeypatch.setattr(copytest, "k", lambda *_: json.dumps(
        {"metadata": {"labels": {"app.kubernetes.io/part-of": copytest.COPY_SYSTEM}}}))
    factory = Mock()
    monkeypatch.setattr(copytest, "CopyTest", factory)

    statements = []
    def execute(statement, *args):
        statements.append(str(statement))
        if "pg_advisory_xact_lock_shared" in str(statement):
            error = Exception("canceling statement due to lock timeout")
            error.sqlstate = "55P03"
            raise OperationalError(str(statement), {}, error)
    frozen_session.execute.side_effect = execute

    def probe(script, *args):
        if script == series.CORPUS_DOCUMENTS:
            return h.docs
        assert script == copytest.FROZEN_RESOLUTIONS
        with redirect_stdout(StringIO()) as output, monkeypatch.context() as local:
            local.setattr(sys, "argv", ["-", *args])
            exec(script, {})
        return json.loads(output.getvalue())
    h.probe = probe
    with pytest.raises(SystemExit, match=r"timed out \(lock\) before trial dispatch"):
        copytest.main()
    assert statements == ["SET TRANSACTION READ ONLY", "SET LOCAL lock_timeout = '10s'",
                          "SET LOCAL statement_timeout = '30s'", "SELECT pg_advisory_xact_lock_shared(:key)"]
    assert frozen_session.begin.return_value.__exit__.call_args.args[0] is OperationalError
    frozen_session.get.assert_not_called()
    factory.assert_not_called()
    fence.__exit__.assert_called_once()
    assert not list((h.out / "copy-test-C1").iterdir())
    assert series.read(h.manager.file) == h.manager.state


@pytest.mark.parametrize("evidence", ["ledger", "directory"])
def test_carry_refuses_unbound_b2_in_incomplete_column(tmp_path, evidence):
    h = Harness(tmp_path)
    h.spec = frozen_abba_spec(h)
    h.reopen()
    assert h.manager.execute_column("C1") == "awaiting_f7"
    del h.manager.state["b2_order"]
    source = h.out
    if evidence == "ledger":
        h.manager.state["attempts"].append({"column": "C1", "phase": "B2", "slot_id": "B2-C1d-1"})
    else:
        (source / "B2-C1d-1-attempt-1").mkdir()
    h.manager.save()
    before = h.manager.file.read_bytes()
    h.redeploy("fixed")
    with pytest.raises(ValueError, match="cannot amend B2 order after a B2 attempt"):
        h.manager.execute_column("C1", carry_from=source)
    assert (source / "series.json").read_bytes() == before
    assert "carried_from" not in h.manager.state


@pytest.mark.parametrize("offset", [series.DEFAULT_OFFSETS["fault"] + 1, series.DEFAULT_OFFSETS["fault"]])
def test_binding_compares_merged_timing_before_first_attempt(tmp_path, offset):
    h = Harness(tmp_path)
    h.spec["slot_timing"] = {"B2-C3d-2": {"fault": offset}}
    h.reopen()
    if offset != series.DEFAULT_OFFSETS["fault"]:
        with pytest.raises(ValueError, match="C3d B2 arms have different timing"):
            h.manager.execute_column("C1")
        assert "b2_order" not in h.manager.state and h.manager.state["attempts"] == []
        assert h.events == []
    else:
        assert h.manager.execute_column("C1") == "awaiting_f7"


@pytest.mark.parametrize("evidence", ["directory", "guard", "both"])
def test_column_report_identifies_all_b2_attempts(tmp_path, evidence):
    h = Harness(tmp_path)
    assert h.manager.execute_column("C1") == "awaiting_f7"
    h.f7("C1")
    h.failure = {"invalid_reason": "invalid fixture"}
    run = h.manager._run_slot

    def stop_on_second(slot):
        if slot["order"] == 2:
            path = h.out / "B2-C1d-2-attempt-1"
            if evidence in ("directory", "both"):
                path.mkdir()
            if evidence in ("guard", "both"):
                publish_json(extract.staged_artifact(path), {})
            raise SystemExit
        run(slot)

    h.manager._run_slot = stop_on_second
    with pytest.raises(SystemExit):
        h.manager.execute_column("C1")
    state = series.read(h.manager.file)
    build = state["columns"]["C1"]["build"]
    # Distinguish the per-column build from the directory-wide fallback.
    freeze = series.read(h.manager.freeze_file)
    freeze["inputs"]["images"] = {"api": {"image": "fallback"}}
    publish_json(h.manager.freeze_file, freeze)
    extract._column_report(h.out, state)
    report = series.read(h.out / "metrics.json")
    runs = [r for r in report["runs"] if r["phase"] == "B2"]
    assert [(r["slot_id"], r["attempt"], r["valid"], r["rag"], r["build"]) for r in runs] == [
        ("B2-C1d-1", 1, False, "off", build), ("B2-C1d-1", 2, True, "off", build)]
    interrupted, = report["interrupted_attempts"]
    assert (interrupted["slot_id"], interrupted["attempt"], interrupted["rag"], interrupted["build"]) == (
        "B2-C1d-2", 1, "on", build)
    markdown = (h.out / "metrics.md").read_text()
    assert markdown.count("| B2-C1d-2 | 1 | on |") == 1
    assert "| api | old |" in markdown


@pytest.fixture
def stopped_b1(tmp_path):
    h = Harness(tmp_path)
    from . import eval_settings_profile as profile

    deployment = Deployment()
    saved = profile.capture(deployment.kube, deployment, deployment.targets)
    profile.transition(deployment.kube, deployment, saved, "evaluation")
    h.spec = {**frozen_abba_spec(h), "evaluation_settings_baseline": saved["evaluation_settings_baseline"],
              "images": saved["images"]}
    h.reopen()
    publish_json(h.manager.profile_file, saved)
    h.deployment = deployment
    h.runtime_settings = deployment.runtime_settings
    h.manager.kube = deployment.kube
    h.manager.execute("0")

    def interrupted(case, rag, path, **kwargs):
        if case.name == "C1":
            h.failure = {"invalid_reason": series.SAFETY_STOP}
        return h.run(case, rag, path, **kwargs)

    h.manager.run = interrupted
    h.evaluation_idle = lambda: False
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        h.manager.execute_column("C1")
    h.evaluation_idle = lambda: True
    h.manager.run = h.run
    return h


def test_clear_safety_stop_continues_at_b1_attempt_two(stopped_b1, monkeypatch):
    h = stopped_b1
    spec_path = h.out.parent / "spec.json"
    publish_json(spec_path, h.spec)
    monkeypatch.setattr(series, "host_fence", nullcontext)
    monkeypatch.setattr(series, "load_registry", lambda _: h.registry)
    monkeypatch.setattr(series, "Product", lambda _: h)
    monkeypatch.setattr(series, "k", h.deployment.kube)
    constructor = series.Series

    def cli(*flags):
        with monkeypatch.context() as local:
            local.setattr(sys, "argv", ["series", "--spec", str(spec_path), "--out", str(h.out), *flags])
            local.setattr(series, "Series", lambda *args, **kwargs: constructor(
                *args, **kwargs, absent=h.manager.absent, check=h.manager.check, preflight=lambda *_: (h.inputs, {}), clock=h.clock.time))
            series.main()

    def check_clear_refusal(message):
        before = h.manager.file.read_bytes(), h.deployment.config.encode(), h.deployment.loaded.encode()
        h.deployment.commands.clear()
        with pytest.raises((RuntimeError, ValueError), match=message):
            cli("--clear-safety-stop")
        assert (h.manager.file.read_bytes(), h.deployment.config.encode(), h.deployment.loaded.encode()) == before
        assert all(cmd[0] == "get" for cmd in h.deployment.commands)

    (h.out / "B1-C1-1-attempt-1-diagnosis").mkdir()
    h.events.clear()
    check_clear_refusal("baseline restoration must already be verified")
    with pytest.raises(RuntimeError, match="^operator_safety_stop$"):
        cli("--column", "C1")
    before = series.read(h.manager.file)
    assert before["settings_restore"]["verification"]["profile"] == "baseline"
    assert h.deployment.loaded == h.deployment.raw
    check_clear_refusal("evaluation profile is not serving")
    profile = h.manager._settings_profile()
    h.deployment.config = profile["evaluation"]
    check_clear_refusal("evaluation profile is not serving")
    series.transition(h.manager.kube, h, profile, "evaluation")
    h.deployment.commands.clear()
    cli("--clear-safety-stop")
    assert all(cmd[0] == "get" for cmd in h.deployment.commands)
    assert h.events == []
    cleared = series.read(h.manager.file)
    assert cleared["settings_restore"] == before["settings_restore"]
    assert not {"blocked", "status", "error"} & cleared.keys()
    assert cleared["attempts"] == before["attempts"]
    assert cleared["columns"]["C1"]["completed"] == ["control", "epoch", "A"]
    assert cleared["audit"] == [{"kind": "safety_stop_cleared", "at": h.clock.time(),
                                "stopped_attempt": "B1-C1-1-attempt-1", "reason": series.SAFETY_STOP}]
    h.reopen()
    h.finish("C1")
    assert [r["directory"] for r in h.manager.state["attempts"]] == [
        "A-C1c-1-attempt-1", "B1-C1-1-attempt-1", "B1-C1-1-attempt-2", "B2-C1d-1-attempt-1", "B2-C1d-2-attempt-1"]
    assert h.events == [("run", "C1", False, "off", 19, "epoch"), ("freeze", "epoch"),
                        ("run", "C1d", False, "off", 19, "epoch"), ("run", "C1d", False, "on", 19, "epoch")]
    extract._column_report(h.out, h.manager.state)
    assert series.read(h.out / "metrics.json")["audit"] == [{**cleared["audit"][0], "evidence_root": str(h.out)}]
    assert "safety_stop_cleared" in (h.out / "metrics.md").read_text()


@pytest.mark.parametrize("reason", ["other_block", "product_defect", "marker", "valid", "receipt", "unsettled",
                                    "unindexed", "images", "freeze", "unverified_restore", "pending_invalidation"])
def test_clear_safety_stop_refusals_preserve_state(stopped_b1, reason):
    h = stopped_b1
    state = h.manager.state
    state["settings_restore"] = {"status": "verified", "verification": {"profile": "baseline"}}
    last = state["attempts"][-1]
    path = h.out / last["directory"] / "liveprobe.json"
    if reason == "other_block":
        state["blocked"] = "corpus_pin_mismatch"
    elif reason == "product_defect":
        state["status"] = "product_defect"
    elif reason == "marker":
        (h.out / "SAFETY_STOP").touch()
    elif reason == "valid":
        last["valid"] = True
    elif reason == "receipt":
        publish_json(path, {**series.read(path), "invalid_reason": "other"})
    elif reason == "unsettled":
        publish_json(path, {**series.read(path), "settled": False})
    elif reason == "unindexed":
        (h.out / "B1-C1-1-attempt-2").mkdir()
    elif reason == "images":
        h.inputs["images"] = {"api": {"image": "different"}}
    elif reason == "freeze":
        state["columns"]["C1"]["freeze_hash"] = "other"
    elif reason == "pending_invalidation":
        last["status"] = "invalidation_pending"
    else:
        state["settings_restore"] = {"status": "verified"}
    h.manager.save()
    before = h.manager.file.read_bytes()
    h.deployment.commands.clear()
    with pytest.raises((RuntimeError, ValueError)):
        h.manager.clear_safety_stop()
    assert h.manager.file.read_bytes() == before
    assert all(cmd[0] == "get" for cmd in h.deployment.commands)


@pytest.mark.parametrize("number", [3, 4])
def test_settlement_detects_unindexed_legacy_slot(tmp_path, number):
    h = Harness(tmp_path)
    h.evaluation_idle = lambda: True
    path = h.out / f"B2-C1d-{number}-attempt-12"
    (h.out / (path.name + "-diagnosis")).mkdir()
    h.manager._verify_settlement()
    path.mkdir()
    with pytest.raises(RuntimeError, match=path.name):
        h.manager._verify_settlement()


@pytest.mark.parametrize("root", ["copy-test", "copy-test-C1"])
def test_settlement_verifies_each_copy_attempt(tmp_path, root):
    h = Harness(tmp_path)
    h.evaluation_idle = lambda: True
    copy = h.out / root
    attempt = copy / "attempt-12"
    attempt.mkdir(parents=True)
    (copy / "attempt-12-diagnosis").mkdir()
    publish_json(copy / "results.json", {"settled": True, "attempt": 13})
    for receipt in (None, {"settled": False, "cleaned_at": 10}, {"cleaned_at": 10, "trials": []}):
        if receipt:
            publish_json(attempt / "results.json", receipt)
        with pytest.raises(RuntimeError, match=f"{root}/attempt-12"):
            h.manager._verify_settlement()
    publish_json(attempt / "results.json", {"settled": True})
    h.manager._verify_settlement()


def runner_release(root, version):
    paths = {}
    for key in ("source", "execution", "qa"):
        checkout = root / version / key
        script = checkout / "scripts/liveprobe-application-runner.py"
        worker = checkout / "liveprobe/application_runner/worker.py"
        for path in (script, worker):
            path.parent.mkdir(parents=True)
            path.write_text(f"# synthetic {version} {key} {path.name}\n")
        paths[key] = str(script)
        paths[key + "_worker"] = str(worker)
    return paths


@pytest.fixture
def archived_r2(tmp_path, monkeypatch):
    """Fixed public inputs for the old R2/F7 boundary. All receipts are made in scratch."""
    from .eval_settings_profile import capture, expected_profile
    from .scenario_registry import load_registry

    h = Harness(tmp_path)
    h.checkpoint_data = series.read(Path(__file__).parent / "testdata/c1-b2-26.28.json")
    h.out = tmp_path / "series-r4"
    h.out.mkdir()
    def put(relative, value):
        path = h.out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        publish_json(path, value)
        return columns.file_hash(path)

    sealed = PUBLISHED_SEALED_DIGESTS.copy()
    h.sealed = sealed
    monkeypatch.setattr(columns, "sealed_definition_hash", lambda: series.digest(sealed))
    h.registry = load_registry(["evaluation.compound.cases_d"])
    deployment = Deployment()
    profile = capture(deployment.kube, deployment, deployment.targets)
    deployments = {role: role for role in sorted(preflight.REQUIRED_IMAGES)} | preflight.SERVING_DEPLOYMENTS
    targets = {key: {"namespace": "liveprobe-system", "selector": "app=" + name,
                     "container": deployment.containers.get(name, key)}
               for key, name in deployments.items()}
    profile["images"] = {key: targets[key] for key in preflight.RUNTIME_ROLES}
    put("profile-state.json", profile)
    h.spec = {**h.spec, "seed": h.checkpoint_data["seed"], "images": targets, "evaluation_settings_baseline": profile["evaluation_settings_baseline"],
              "fixture_images": {key: "registry.shop.internal/shopfront/" + key.removeprefix("shop-") + "@sha256:" + "a"*64 for key in ("shop-stock", "shop-order")},
              "runner_releases": runner_release(tmp_path, "26.28")}
    baseline = profile["evaluation_settings_baseline"]
    h.inputs.update(images={role: {"image": "sha256:" + "7"*64, "worker_settings":
                          deployment.worker if role == "application_worker" else None} for role in targets},
                    runner_releases=preflight.runner_set(h.spec["runner_releases"]),
                    config_hash=baseline["evaluation_config_hash"], settings_hash="f" * 64, settings={},
                    evaluation_profile=expected_profile(baseline), required_sources=[],
                    log_shipper={"script_sha256": "c" * 64})
    put("source-spec.json", h.spec)
    put("freeze.json", {"inputs": h.inputs})
    put("prices.json", h.inputs["prices"])
    put("phase-zero-proofs.json", {"freeze_hash": series.digest(h.inputs), "checks": dict.fromkeys(series.SMOKES, True),
                                   "cleaned_at": 1})
    h.epoch = h.spec["epoch_id"]
    cleaned = 1000
    entry = {"epoch": h.epoch, "completed": list(STEPS[:5]), "revision": 2, "control_attempt": 1,
             "build": h.inputs["images"], "freeze_hash": series.digest(h.inputs), "training_receipts": {}}
    state = {"spec_hash": series.digest(h.spec), "column_spec_hash": columns.spec_group(h.spec),
             "active_column": "C1", "completed": ["0"], "columns": {"C1": entry}, "attempts": [],
             "control_fingerprints": {}, "epoch": h.epoch, "cleaned_at": cleaned, "b2_order": ["off", "on"]}
    for index, case in enumerate(("C1d", "C2d", "C3d", "C1d-r2")):
        revised = case.endswith("-r2")
        harness = columns.R2_HARNESS if revised else columns.R1_HARNESS
        control = {"revision": 2 if revised else 1, "scenario": case[:3], "seed": h.spec["seed"] + index % 3,
                   "rag": "off", "settled": True, "marks": {"cleaned": 10}, "positive_control": {"grade": {"verified": True}}}
        sha = put(f"control-{case}/liveprobe.json", control)
        binding = {"control_sha256": sha, "harness_sha256": harness}
        put(f"control-{case}/compatibility.json", binding)
        state["control_fingerprints"][case] = harness
        if case == "C1d":
            monkeypatch.setattr(series, "R1_CONTROL", sha)
        if revised:
            for module in (series, columns, copytest):
                monkeypatch.setattr(module, "R2_BINDING", binding)
            monkeypatch.setattr(columns, "R2_CONTROL", sha)
            entry["control_binding"] = binding

    for attempt in h.checkpoint_data["training_attempts"]:
        phase, number = attempt["phase"], attempt["attempt"]
        valid, iid = attempt["valid"], attempt["incident_id"]
        slot = next(series.slots(phase, h.spec["seed"]))
        name = f"{slot['slot_id']}-attempt-{number}"
        row = {**slot, "attempt": number, "directory": name, "valid": valid, "column": "C1", "build": entry["build"],
               "invalid_reason": None if valid else series.SAFETY_STOP}
        state["attempts"].append(row)
        receipt = {"id": str(iid), "kind": "code", "container": "stock", "image": h.spec["fixture_images"]["shop-stock"],
                   "image_digest": "sha256:" + "a"*64, "patch_sha256": "b"*64,
                   "resource": {"namespace": "dev", "kind": "Deployment", "name": "shop-stock", "uid": str(iid)}}
        run = {**slot, "run_id": str(iid), "settled": True, "engine": {"incident_id": iid}, "marks": {"cleaned": 100},
               "invalid_reason": row["invalid_reason"], "resolution": {"verified": valid, "receipts": [receipt]},
               "product": {"has_analysis": True}}
        put(f"{name}/liveprobe.json", run)
        if valid:
            entry["training_receipts"][str(iid)] = series.digest([receipt])
            for source in ("past-analysis", "verified-resolution"):
                h.docs.append({"incident_id": iid, "doc_key": f"{source}-{iid}", "source": source, "text": "Public example"})
            h.resolutions.append({"incident_id": iid, "doc_key": h.docs[-1]["doc_key"], "run_id": str(iid),
                                  "receipt_hash": series.digest(submission_receipts([receipt]))})
    h.manifest = h.cli("corpus-epoch", "freeze")
    h.events.clear()
    manifest = entry["manifest_hash"] = state["manifest_hash"] = series.digest(h.manifest)
    put("corpus-manifest-C1.json", h.manifest)
    monkeypatch.setattr(series, "R1_DOCUMENTS", put("corpus-documents-C1.json", h.docs))
    put("series.json", state)
    reproduction = columns.reproduction_binding(h.out, state, h.spec)
    put("reproduction-C1d-r2/attempt-1/reproduction.json", {**reproduction, "attempt": 1, "run_id": "reproduction",
        "settled": True, "reproduced": True, "observation": {"symptoms": {"reproduced": True}}, "cleaned_at": 200})
    entry["reproduction_attempt"] = 1
    trial = {"case": "C1d", "status": "pass", "trial": 1, "cleaned_at": 300}
    crash = put("copy-test-C1/attempt-1/results.json", {"manifest_hash": manifest, "cases": {"C1d": "rejected"},
                                                        "trials": [trial], "cleaned_at": 300, "settled": False})
    monkeypatch.setattr(columns, "R1_CRASH", crash)
    first = columns.replaced_attempt(h.out / "copy-test-C1/attempt-1/results.json")
    entry["replacement_inputs"] = columns.replacement_inputs(h.out, state["attempts"])
    monkeypatch.setattr(columns, "R2_INPUTS", series.digest(entry["replacement_inputs"]))
    identities = columns.expected_copy_trials(h.out, "C1")
    grade = {"completed_at": 400, "required_checks": {"business": ["supplier_orders"], "persisting": ["seeded_load"]},
             "windows": [{"seconds": sec, "started_at": 400 + sec, "due_at": 400 + sec,
                          "load": {"passed": True, "available": True, "late_count": 0}, "business": {"supplier_orders": False},
                          "persisting": {"seeded_load": True}, "check_observed_at": {"business": {"supplier_orders": 400 + sec}}}
                         for sec in columns.WINDOWS]}
    trials = [{**identity, "case": "C1d", "revision": 2, "trial": n, "cleaned_at": cleaned, "grade": grade,
               "status": "inconclusive" if n in (7, 8) else "fail"} for n, identity in enumerate(identities, 1)]
    batch = {"revision": 2, "manifest_hash": manifest, "planned_trials": len(trials), "trials": trials,
             "settled": True, "cases": {"C1d": "excluded"}, "cleaned_at": cleaned}
    monkeypatch.setattr(columns, "R2_BATCH", put("copy-test-C1/attempt-2/results.json", batch))
    summary = {**batch, "attempt": 2, "trials": first["trials"] + trials,
               "replaced_attempts": [{"attempt": 1, "revision": 1, **first["replacement"]}]}
    sha = put("copy-test-C1/results.json", summary)
    for module in (columns, copytest):
        monkeypatch.setattr(module, "R2_F7", sha)
    put("series.json", state)
    h.evaluation_idle = lambda: True
    h.clock.now = cleaned
    h.construct = lambda **kw: series.Series(h.spec, h.out, h.registry, h, check=lambda *_: h.inputs, kube=Mock(),
                                              run=h.run, absent=Mock(), clock=h.clock.time, sleep=h.clock.sleep, **kw)
    monkeypatch.setattr(copytest, "freeze_inputs", lambda *_: h.inputs)
    monkeypatch.setattr(copytest, "k", lambda *_: json.dumps(
        {"metadata": {"labels": {"app.kubernetes.io/part-of": copytest.COPY_SYSTEM}}}))
    h.manager = h.construct()
    return h


@pytest.fixture
def stopped_checkpoint(retry_checkpoint, monkeypatch):
    h = retry_checkpoint
    h.retry()
    for n in (7, 8):
        target = h.out / f"copy-test-C1/attempt-3/C1d-{n:03d}/results.json"
        clock_audit.record(h.out, target, "valid", "fixture clock", reviewed(h.out, target))
    h.failure = {"invalid_reason": series.SAFETY_STOP}
    monkeypatch.setattr(h.manager, "_restore_baseline", lambda: {"status": "verified", "verification": {"profile": "baseline"}})
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        h.manager.execute_column("C1")
    target = h.out / "B2-C1d-1-attempt-1/liveprobe.json"
    clock_audit.record(h.out, target, "invalid", "fixture clock", reviewed(h.out, target))
    (h.out / "SAFETY_STOP").touch()
    h.events.clear()
    return h


@pytest.fixture
def archived_c1(archived_r2):
    """Rewind only the scratch copy to the original Closing-46 checkpoint."""
    import shutil
    h = archived_r2
    state = h.manager.state
    if state["columns"]["C1"].get("revision") == 2:
        for relative in ("control-C1d-r2", columns.REPRODUCTION_DIR, "copy-test-C1/attempt-2"):
            shutil.rmtree(h.out / relative)
        entry = state["columns"]["C1"]
        for key in ("revision", "control_attempt", "control_binding", "replacement_inputs", "reproduction_attempt"):
            entry.pop(key, None)
        state["control_fingerprints"].pop("C1d-r2")
        pending = {"attempt": 1, "settled": False, "manifest_hash": entry["manifest_hash"]}
        publish_json(h.out / "copy-test-C1/results.json", pending)
        state["cleaned_at"] = h.clock.now
        h.manager.save()
    return h


def supply_reproduction(h):
    receipt = h.out / columns.REPRODUCTION_DIR / "attempt-1/reproduction.json"
    binding = columns.reproduction_binding(h.out, h.manager.state, h.spec)
    proof = {**binding, "attempt": 1, "reproduced": True, "observation": {"symptoms": {"reproduced": True}},
             "run_id": "stub-reproduction", "settled": True, "cleaned_at": h.clock.now + 45}
    receipt.parent.mkdir(parents=True)
    publish_json(receipt, proof)
    return proof


@pytest.mark.parametrize("defect", ["missing", "failed", "seed", "revision", "manifest_hash", "freeze_hash",
                                    "definition_sha256", "cleaned_at", "journal"])
def test_reproduction_required_before_migration(archived_c1, defect):
    h = archived_c1
    before = [(h.out / p).read_bytes() for p in ("series.json", "copy-test-C1/results.json")]
    if defect != "missing":
        proof = supply_reproduction(h)
        path = h.out / columns.REPRODUCTION_DIR / "attempt-1/reproduction.json"
        if defect == "journal":
            (path.parent / "fault-journal.json").touch()
        else:
            proof["reproduced" if defect == "failed" else defect] = None
            publish_json(path, proof)
    with pytest.raises(ValueError, match="reproduction"):
        h.manager.execute_column("C1")
    assert before == [(h.out / p).read_bytes() for p in ("series.json", "copy-test-C1/results.json")]
    assert not h.events and not (h.out / "control-C1d-r2").exists()


def test_replaced_column_walk(archived_c1, monkeypatch):
    from types import SimpleNamespace

    h = archived_c1
    root = h.out / "copy-test-C1"
    proof = supply_reproduction(h)
    assert columns.confirmed_cleanup(h.out, h.manager.state) == proof["cleaned_at"]
    raw = (root / "attempt-1/results.json").read_bytes()
    assert h.manager.execute_column("C1") == "awaiting_f7"
    assert h.clock.now == proof["cleaned_at"] + series.GAP
    previous = series.read(root / "results.json")
    assert previous["replacement"] == {"trial": 1, "verdict": "pass", "replaced_by": 2,
                                       "not_run": list(range(2, 10)), "reason": "fixture isolation gap was not met"}
    assert previous["settled"] and series._copy_attempt_settled(root / "attempt-1/results.json")
    assert h.manager.execute_column("C1") == "awaiting_f7"
    assert [e[0:4] for e in h.events] == [("run", "C1d", True, "off")]
    times = []
    def dispatch(self, case, trial, task, result, results, *args):
        from . import case_d_fixtures as fixtures
        objects, _ = case.fixture(copytest.COPY_NAMESPACE, h.spec["fixture_images"])
        stock = next(row for row in objects if row["kind"] == "Deployment" and row["metadata"]["name"] == "shop-stock")
        env = fixtures._container(stock)["env"]
        ref = next(item["valueFrom"]["configMapKeyRef"] for item in env if item["name"] == fixtures.POOL_ENV)
        for receipt in trial.get("receipts", []):
            patch, = copytest._patch_for_replay(None, receipt, {}, stock)
            assert patch["path"] == "/spec/template/spec/containers/0/image"
            fixtures._container(stock)["image"] = patch["value"]
        assert ref == {"name": fixtures.POOL_MAP, "key": fixtures.POOL_KEY}
        times.append(self.clock())
        assert self.out.name == "attempt-2" and case.revision == 2
        result.update(status="fail", cleaned_at=self.clock())
        results["cleaned_at"] = self.clock()
    runner = copytest.CopyTest
    monkeypatch.setattr(runner, "_run_trial", dispatch)
    monkeypatch.setattr(copytest, "CopyTest", lambda out, **kw: runner(out, fixture=Mock(), clock=h.clock.time,
                                                                        sleep=h.clock.sleep))
    monkeypatch.setattr(copytest, "_literal", lambda *_: None)
    args = SimpleNamespace(column="C1", out=h.out, retry_inconclusive=False, literal_timeout=1)
    with monkeypatch.context() as drift:
        drift.setitem(h.sealed, "reference_hooks_ab.py", "0" * 64)
        with pytest.raises(ValueError, match="control binding differs"):
            copytest._execute(args, h.spec, h.registry, [h.registry["C1d"]], h, h.manager.state)
        assert not (root / "attempt-2").exists()
    copytest._execute(args, h.spec, h.registry, [h.registry["C1d"]], h, h.manager.state)
    assert len(times) == 9 and times[0] >= h.manager.state["cleaned_at"] + series.GAP
    assert all(b - a >= series.GAP for a, b in zip(times, times[1:]))
    batch = series.read(root / "attempt-2/results.json")
    assert [t["kind"] for t in batch["trials"]] == ["standalone", "sequence", "standalone", "sequence", "union",
                                                    *["literal"] * 4]
    assert (root / "attempt-1/results.json").read_bytes() == raw
    with monkeypatch.context() as local:
        wrong = {**batch, "revision": 1}
        local.setattr(series, "read", lambda p, read=series.read: wrong if p == root / "results.json" else read(p))
        local.setattr(h.manager, "_block", Mock(side_effect=ValueError("revision differs")))
        with pytest.raises(ValueError, match="revision differs"):
            h.manager._b2_cases("C1")
        h.manager._block.assert_called_once_with("copy-test case revision differs")
    run_slot = h.manager._run_slot
    def verify_dispatch(slot):
        with monkeypatch.context() as drift:
            drift.setitem(h.sealed, "answer_keys_d.json", "0" * 64)
            with pytest.raises(ValueError, match="control binding differs"):
                run_slot(slot)
        run_slot(slot)
    monkeypatch.setattr(h.manager, "_run_slot", verify_dispatch)
    assert h.manager.execute_column("C1") is None
    assert [e[:4] for e in h.events] == [("run", "C1d", True, "off"), ("run", "C1d", False, "off"),
                                          ("run", "C1d", False, "on")]
    extract._column_report(h.out, h.manager.state)
    report = series.read(h.out / "metrics.json")
    copy, = report["copy_tests"]
    assert [(a["revision"], a["verdict"]) for a in copy["attempts"]] == [(1, "pass"), (2, "eligible")]
    assert [(r["slot_id"], r["rag"], r["revision"]) for r in report["runs"] if r["phase"] == "B2"] == [
        ("B2-C1d-1", "off", 2), ("B2-C1d-2", "on", 2)]
    assert {c["control"] for c in report["controls"]} == {"control-C1d", "control-C1d-r2", "control-C2d", "control-C3d"}
    print("reproduction-C1d-r2 -> 360 s -> control-C1d-r2 -> F7 attempt 2 (9 trials) -> B2-C1d-1 off -> B2-C1d-2 on")
    for next_column in ("C2", "C3"):
        with pytest.raises(ValueError, match="--out .*series-next --carry-columns-from .*series-r4"):
            h.manager.execute_column(next_column)
    source = h.out
    h.spec = {**h.spec, "smoke_proofs": str(source.parent / "new-smoke.json")}
    h.redeploy("26.28")
    # Stub product preflight only. Keep build, smoke proof, carry and control checks real.
    from dataclasses import replace
    h.registry = {name: replace(h.registry[name], remedy_preflight=Mock()) if name.endswith("d") else always(name)
                  for name in h.registry}
    h.manager.registry = h.registry
    monkeypatch.setattr(h.manager, "_column_epoch", Mock(side_effect=SystemExit))
    h.events.clear()
    with pytest.raises(SystemExit):
        h.manager.execute_column("C2", carry_from=source)
    carried = h.manager.state["columns"]["C1"]
    assert carried["source_dir"] == str(source) and carried["revision"] == 2
    assert [e[:4] for e in h.events] == [("run", "C2d", True, "off")]
    assert (h.out / "control-C2d/compatibility.json").exists()
    print("26.28 new directory -> carried completed C1 revision 2 -> fresh control-C2d")


@pytest.mark.parametrize("tamper", ["ready", "journal", "receipt", "pin", "definition", "control", "documents"])
def test_replacement_refuses_changed_archive(archived_c1, monkeypatch, tamper):
    h = archived_c1
    supply_reproduction(h)
    attempt = h.out / "copy-test-C1/attempt-1"
    if tamper in ("ready", "journal"):
        (attempt / ("ready.json" if tamper == "ready" else "fault-journal.json")).touch()
        assert not series._copy_attempt_settled(attempt / "results.json")
    elif tamper == "receipt":
        row = series.read(attempt / "results.json")
        row["trials"][0].pop("cleaned_at")
        publish_json(attempt / "results.json", row)
    elif tamper == "definition":
        monkeypatch.setattr(series, "definition_fingerprint", lambda _: "different source")
    elif tamper == "pin":
        h.epoch = "other-epoch"
    else:
        path = (h.out / "control-C1d/compatibility.json" if tamper == "control" else h.out / "corpus-documents-C1.json")
        path.unlink()
        publish_json(path, {})
    with pytest.raises((ValueError, RuntimeError)):
        h.manager._resume_column_control("C1", h.manager.state["columns"]["C1"])
    assert not h.events


@pytest.mark.parametrize("cleanup_fails", [False, True])
@pytest.mark.parametrize("interrupt", [False, "injection", "before_write", "before_create"])
def test_replacement_reproduction_command(archived_c1, monkeypatch, cleanup_fails, interrupt):
    import signal
    from evaluation.harness import fence
    from . import bench_d, fair_run

    h = archived_c1
    base = h.out / columns.REPRODUCTION_DIR
    directory = base / "attempt-1"
    monkeypatch.setattr(fence, "host_fence", nullcontext)
    monkeypatch.setattr(copytest, "Product", lambda _: h)
    gap = series.wait_gap
    monkeypatch.setattr(series, "wait_gap", lambda cleaned, **kw: gap(cleaned, clock=h.clock.time, sleep=h.clock.sleep))
    monkeypatch.setattr(bench_d, "time", h.clock)
    from .node_log_guard import node_log_guard
    def check_logs(**kwargs):
        if interrupt == "before_write":
            assert (directory / "fault-journal.json").is_file()
            signal.raise_signal(signal.SIGTERM)
    monkeypatch.setattr(copytest, "live_node_log_guard", lambda out: node_log_guard(out, check=check_logs))
    def confirm_absent(*args):
        if interrupt in ("before_write", "before_create") and (directory / "fault-journal.json").exists() and cleanup_fails:
            raise RuntimeError("cleanup absence unconfirmed")
    absence = Mock(side_effect=confirm_absent)
    monkeypatch.setattr(fair_run, "absence", absence)
    def observe(ctx, seconds):
        assert ctx.namespace == copytest.COPY_NAMESPACE and ctx.seed == h.spec["seed"]
        assert ctx.fixture_images == h.spec["fixture_images"] and ctx.definition.revision == 2
        assert (directory / "fault-journal.json").exists()
        assert seconds == h.spec.get("observe_seconds", 300)
        assert interrupt != "before_write"
        ctx.fixture_created = interrupt != "before_create"
        if interrupt:
            assert signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, signal.SIG_IGN)
            signal.raise_signal(signal.SIGTERM)
        return {"symptoms": {"reproduced": True}}
    monkeypatch.setattr(fair_run, "_fault", observe)
    def clean(ctx):
        assert interrupt != "before_write"
        assert (directory / "fault-journal.json").exists()
        if interrupt:
            signal.raise_signal(signal.SIGTERM)
        if cleanup_fails:
            raise RuntimeError("cleanup")
    monkeypatch.setattr(fair_run, "_clean_fixture", clean)
    argv = ["C1d", "--copy-series", str(h.out), "--out", str(base)]
    if cleanup_fails:
        with pytest.raises(RuntimeError, match="cleanup"):
            bench_d.main(argv)
        assert (directory / "fault-journal.json").exists()
        with pytest.raises(ValueError, match="journal|unsettled"):
            bench_d.main(argv)
        with pytest.raises(ValueError, match="reproduction"):
            h.manager.execute_column("C1")
        assert not (base / "attempt-2").exists() and not h.events
    elif interrupt:
        with pytest.raises(fair_run.SafetyStop):
            bench_d.main(argv)
        first_path = directory / "reproduction.json"
        first = series.read(first_path)
        saved = first_path.read_bytes()
        assert first["settled"] and first["reproduced"] is False
        if interrupt in ("before_write", "before_create"):
            assert first["cleanup_evidence"] == "absence_confirmed_before_fixture_write"
            assert absence.call_count == 2
        with pytest.raises(ValueError, match="successful bound reproduction"):
            h.manager.execute_column("C1")
        directory = base / "attempt-2"
        interrupt = False
        bench_d.main(argv)
        second = series.read(directory / "reproduction.json")
        assert second["reproduced"] and second["cleaned_at"] == first["cleaned_at"] + series.GAP
        assert first_path.read_bytes() == saved
        assert h.manager.execute_column("C1") == "awaiting_f7"
        assert h.clock.now == second["cleaned_at"] + series.GAP
        assert h.manager.state["columns"]["C1"]["reproduction_attempt"] == 2
        assert not (directory / "fault-journal.json").exists()
    else:
        bench_d.main(argv)
        proof = series.read(directory / "reproduction.json")
        assert proof["reproduced"] and proof["settled"] and proof["cleaned_at"] > 0
        assert not (directory / "fault-journal.json").exists()


def test_changed_sealed_definition_refuses_after_control(archived_c1, monkeypatch):
    h = archived_c1
    supply_reproduction(h)
    assert h.manager.execute_column("C1") == "awaiting_f7"
    h.sealed["answer_keys_d.json"] = "0" * 64
    with pytest.raises(ValueError, match="control binding differs"):
        h.manager.execute_column("C1")
    assert len(h.events) == 1


def test_f7_summary_hiding_later_attempt(tmp_path):
    h = Harness(tmp_path)
    assert h.manager.execute_column("C1") == "awaiting_f7"
    h.f7("C1")
    later = h.out / "copy-test-C1/attempt-2"
    later.mkdir()
    with pytest.raises(ValueError, match="directories differ"):
        h.manager.execute_column("C1")
    assert later.is_dir() and not any(e[:3] == ("run", "C1d", False) for e in h.events)


@pytest.mark.parametrize("legacy", ["control", "F7"])
def test_row_mode_refuses_revision_change(tmp_path, legacy):
    from dataclasses import replace
    h = Harness(tmp_path)
    h.registry["C1d"] = replace(h.registry["C1d"], revision=2)
    slot = "control-C1d" if legacy == "control" else "control-C1d-r2"
    (h.out / slot).mkdir()
    (h.out / "copy-test").mkdir()
    publish_json(h.out / slot / "liveprobe.json", {"revision": 1 if legacy == "control" else 2})
    publish_json(h.out / "copy-test/results.json", {"case_revisions": {"C1d": 2 if legacy == "control" else 1}})
    with pytest.raises(ValueError, match="row-mode B2"):
        h.manager._b2_cases()

def test_reproduction_legacy_history_and_latest_cleanup(archived_c1):
    h = archived_c1
    proof = supply_reproduction(h)
    base = h.out / columns.REPRODUCTION_DIR
    receipt = base / "attempt-1/reproduction.json"
    receipt.rename(base / "reproduction.json")
    receipt.parent.rmdir()
    second = base / "attempt-2/reproduction.json"
    second.parent.mkdir()
    failed = {**proof, "attempt": 2, "run_id": "interrupted", "reproduced": False, "cleaned_at": proof["cleaned_at"] + 450}
    publish_json(second, failed)
    assert columns.confirmed_cleanup(h.out, h.manager.state) == failed["cleaned_at"]
    assert h.manager.execute_column("C1") == "awaiting_f7"
    assert h.manager.state["columns"]["C1"]["reproduction_attempt"] == 1
    assert h.clock.time() == failed["cleaned_at"] + series.GAP

@pytest.mark.parametrize("interrupted", [False, True])
def test_insufficient_control_resumes_with_numbered_passing_attempt(archived_c1, interrupted):
    h = archived_c1
    proof = supply_reproduction(h)
    base = h.out / "control-C1d-r2"

    def insufficient(case, rag, path, **kwargs):
        row = h.run(case, rag, path, **kwargs)
        if path != base:
            return row
        window = {"seconds": 300, "passed": False, "persisting": {"load": True},
                  "business": {"pool_available": False, "reservation_volume": True},
                  "observation_insufficient": {"business": {"pool_available": "insufficient_coverage"}}}
        row.update(invalid_reason="observation_insufficient",
                   positive_control={"grade": {"verified": False, "windows": [window]}})
        publish_json(path / "liveprobe.json", row)
        return row

    h.manager.run = insufficient
    resumed = h.manager
    if interrupted:
        gap = h.manager._gap
        def stop_at_retry():
            if h.manager.state.get("invalid_controls"):
                raise SystemExit
            gap()
        h.manager._gap = stop_at_retry
        with pytest.raises(SystemExit):
            h.manager.execute_column("C1")
        assert "blocked" not in h.manager.state and not (base / "compatibility.json").exists()
        original = (base / "liveprobe.json").read_bytes()
        assert len(h.events) == 1
        # A later reproduction cleanup is also part of the retry's isolation floor.
        later = h.out / columns.REPRODUCTION_DIR / "attempt-2"
        later.mkdir()
        h.clock.sleep(100)
        cleaned = h.clock.now
        publish_json(later / "reproduction.json", {**proof, "attempt": 2, "run_id": "later", "cleaned_at": cleaned})
        resumed = series.Series(h.spec, h.out, h.registry, h, check=lambda *_: h.inputs, kube=Mock(),
                                run=h.run, absent=Mock(), clock=h.clock.time, sleep=h.clock.sleep)
    else:
        cleaned = proof["cleaned_at"] + series.GAP
    assert resumed.execute_column("C1") == "awaiting_f7"
    assert h.clock.now == cleaned + series.GAP
    entry = resumed.state["columns"]["C1"]
    second = h.out / "control-C1d-r2-attempt-2"
    assert entry["control_attempt"] == 2 and entry["control_binding"] == series.read(second / "compatibility.json")
    assert entry["invalid_controls"] == [columns.file_hash(base / "liveprobe.json")]
    if interrupted:
        assert (base / "liveprobe.json").read_bytes() == original
    assert not (base / "compatibility.json").exists()
    columns.verify_revision_control(h.out, "C1", entry, h.spec["seed"], 2)
    assert resumed.execute_column("C1") == "awaiting_f7" and len(h.events) == 2
    extract._column_report(h.out, resumed.state)
    controls = {c["control"]: c for c in series.read(h.out / "metrics.json")["controls"]}
    assert controls[base.name]["invalid_reason"] == "observation_insufficient"
    assert controls[second.name]["positive_control"]["grade"]["verified"]


def reviewed(root, target):
    receipt = series.read(target)
    return {"target": target.relative_to(root).as_posix(), "target_sha256": columns.file_hash(target),
            **({"run_id": receipt["run_id"]} if receipt.get("run_id") else {}), "host": [], "guest": []}


@pytest.mark.parametrize("first,second", [
    ("copy-test-C1/attempt-3/C1d-007/results.json", "copy-test-C1/attempt-3/C1d-008/results.json"),
    ("B2-C1d-1-attempt-1/liveprobe.json", "B2-C1d-2-attempt-1/liveprobe.json")])
def test_clock_audit_refuses_other_reviewed_receipt(tmp_path, first, second):
    for relative in (first, second):
        target = tmp_path / relative
        target.parent.mkdir(parents=True)
        publish_json(target, {"run_id": relative})
    for evidence in (reviewed(tmp_path, tmp_path / first), {**reviewed(tmp_path, target), "run_id": first},
                     {**reviewed(tmp_path, target), "target_sha256": "stale"}, {"run_id": second}):
        with pytest.raises(ValueError, match="reviewed evidence"):
            clock_audit.record(tmp_path, target, "valid", "review completed", evidence)
    assert not (tmp_path / "clock-audit").exists()


def test_clock_audit_cli_binds_each_target_version(tmp_path, monkeypatch):
    target = tmp_path / "B2-C1d-1-attempt-1/liveprobe.json"
    target.parent.mkdir()
    publish_json(target, {"settled": True})
    evidence = tmp_path / "clock-events.json"
    publish_json(evidence, reviewed(tmp_path, target))
    monkeypatch.setattr(sys, "argv", ["clock_audit", "record", "--out", str(tmp_path),
                                      "--target", str(target.relative_to(tmp_path)), "--decision", "valid",
                                      "--reason", "no overlap", "--evidence", str(evidence)])
    clock_audit.main()
    first, = (tmp_path / "clock-audit").iterdir()
    row = series.read(first)
    assert row == {"target": str(target.relative_to(tmp_path)), "target_sha256": columns.file_hash(target),
                   "recorded_at": row["recorded_at"], "reason": "no overlap", "decision": "valid",
                   "evidence": series.read(evidence)}
    original = target.read_bytes()
    target.write_bytes(original + b" ")
    assert clock_audit.lookup(tmp_path, target) is None
    clock_audit.record(tmp_path, target, "invalid", "step during observation", {**reviewed(tmp_path, target), "guest": [4.03]})
    assert clock_audit.lookup(tmp_path, target) == "invalid"
    target.write_bytes(original)
    assert clock_audit.lookup(tmp_path, target) == "valid"
    with pytest.raises(FileExistsError):
        clock_audit.record(tmp_path, target, "invalid", "duplicate", reviewed(tmp_path, target))


@pytest.fixture
def retry_checkpoint(archived_r2, monkeypatch):
    from types import SimpleNamespace
    h = archived_r2
    root = h.out / "copy-test-C1"
    entry = h.manager.state["columns"]["C1"]
    previous = series.read(root / "results.json")
    h.clock.now = previous["cleaned_at"]
    assert columns.definition_fingerprint(2) == columns.R2_HARNESS
    assert h.manager.execute_column("C1") == "awaiting_f7"
    assert entry["control_binding"] == columns.R2_BINDING
    h.trial7_status = "fail"
    calls = []
    nonces = set()
    original = copytest.CopyTest
    def dispatch(self, case, trial, task, row, results, *args):
        calls.append(row["trial"])
        assert task.parent == self.out and task.is_file()
        assert row["kind"] == "literal"
        def respond(_):
            ready = series.read(self.out / "ready.json")
            assert ready["task"] == str(task) and ready["ready_id"] not in nonces
            nonces.add(ready["ready_id"])
            publish_json(Path(ready["completion"]), {"task": ready["ready_id"], "status": "completed",
                                                     "completed_at": self.clock(), "receipts": []})
        context = SimpleNamespace(check_stop=lambda: None, clock=self.clock, sleep=respond)
        copytest._ops_task(self.out, task, context, timeout=1, journal={})
        (self.out / "fault-journal.json").unlink()
        row.update(status=h.trial7_status if row["trial"] == 7 else "fail", cleaned_at=self.clock(),
                   run_id=f"{self.out.name}-{row['trial']}")
        if row["status"] == "fail":
            row["grade"] = series.read(root / "attempt-2/results.json")["trials"][0]["grade"]
        results["cleaned_at"] = self.clock()
    monkeypatch.setattr(original, "_run_trial", dispatch)
    monkeypatch.setattr(copytest, "CopyTest", lambda out, **kw: original(out, fixture=Mock(), clock=h.clock.time,
                                                                         sleep=h.clock.sleep))
    args = SimpleNamespace(column="C1", out=h.out, retry_inconclusive=True, literal_timeout=1)
    def retry():
        copytest._execute(args, h.spec, h.registry, [h.registry["C1d"]], h, h.manager.state)
    h.retry = retry
    h.calls = calls
    return h


@pytest.mark.parametrize("status,decision,verdict", [
    ("fail", "valid", "eligible"), ("pass", "valid", "rejected"), ("inconclusive", "valid", "excluded"),
    ("pass", "invalid", "excluded"), ("fail", "invalid", "excluded")])
def test_trial_retry_walk(retry_checkpoint, monkeypatch, status, decision, verdict):
    h = retry_checkpoint
    h.trial7_status = status
    root = h.out / "copy-test-C1"
    entry = h.manager.state["columns"]["C1"]
    calls, retry = h.calls, h.retry
    # Terminate after the cleaned batch was published, before the root replacement.
    def interrupt(path, value):
        if path == root / "results.json" and value.get("settled"):
            raise KeyboardInterrupt
        publish_json(path, value)
    with monkeypatch.context() as patch:
        patch.setattr(columns, "publish_json", interrupt)
        with pytest.raises(KeyboardInterrupt):
            retry()
    assert series.read(root / "results.json")["settled"] is False
    attempt = root / "attempt-3"
    for name in ("fault-journal.json", "ready.json"):
        marker = attempt / name
        marker.touch()
        with pytest.raises(ValueError):
            retry()
        marker.unlink()
    numbered = attempt / "results.json"
    saved = numbered.read_bytes()
    for change in ({"control_binding": {}}, {"trials": []}, {"cleaned_at": 1}, {"settled": False}):
        publish_json(numbered, {**json.loads(saved), **change})
        with pytest.raises(ValueError):
            retry()
        assert series.read(root / "results.json")["settled"] is False
    numbered.write_bytes(saved)
    retry()
    assert calls == [7, 8]
    assert series.read(root / "results.json")["cases"] == {"C1d": "pending_audit"}
    assert h.manager.execute_column("C1") == "pending_audit" and not h.events
    assert columns.file_hash(root / columns.R2_SUMMARY_ARCHIVE) == columns.R2_F7
    assert columns.file_hash(h.out / "control-C1d-r2/liveprobe.json") == columns.R2_CONTROL
    def audit(target, decision):
        return clock_audit.record(h.out, target, decision, "checked graded intervals", reviewed(h.out, target))
    target = attempt / "C1d-007/results.json"
    record = audit(target, decision)
    with pytest.raises(FileExistsError):
        audit(target, decision)
    original_record = record.read_bytes()
    publish_json(record, {**series.read(record), "target_sha256": "changed"})
    audit(attempt / "C1d-008/results.json", "valid")
    assert h.manager.execute_column("C1") == "pending_audit"
    record.write_bytes(original_record)
    assert series.read(target)["status"] == status
    prior = series.read(root / "attempt-2/results.json")["trials"]
    batch = series.read(root / "attempt-3/results.json")
    assert batch["control_binding"] == entry["control_binding"]
    assert sorted(p.name for p in (root / "attempt-3").glob("*.task.txt")) == ["C1d-007.task.txt", "C1d-008.task.txt"]
    for old, trial in zip(prior, batch["trials"], strict=True):
        if old["status"] == "fail":
            assert trial == columns.carry_proof(old)
            assert len(trial["carry_check"]) == 2
        else:
            assert trial["harness_sha256"] == columns.R2_HARNESS
            assert all(trial[k] == old[k] for k in ("trial", "kind", "doc_key", "receipt_ids", "incident_id"))
    if verdict == "rejected":
        with pytest.raises(RuntimeError, match="must be replaced"):
            h.manager.execute_column("C1")
    elif verdict == "excluded":
        assert h.manager.execute_column("C1") == "awaiting_f7"
        assert columns.copy_evidence(h.out, "C1")[0] == "excluded"
        calls.clear()
        retry()
        assert calls == [7]
        assert columns.copy_evidence(h.out, "C1")[0] == "pending_audit"
    else:
        assert h.manager.execute_column("C1") == "pending_audit"
        assert columns.copy_evidence(h.out, "C1")[0] == "eligible"
        for slot, number, decision in [(1, 1, "invalid"), (1, 2, "valid"), (2, 1, "invalid"), (2, 2, "valid")]:
            name = f"B2-C1d-{slot}-attempt-{number}"
            assert h.manager.state["awaiting_clock_audit"] == name
            assert entry["completed"] == list(STEPS[:-1])
            assert h.manager.execute_column("C1") == "pending_audit"
            receipt = h.out / name / "liveprobe.json"
            raw = receipt.read_bytes()
            record = audit(receipt, decision)
            h.manager.execute_column("C1")
            assert receipt.read_bytes() == raw
            indexed = next(row for row in h.manager.state["attempts"] if row["directory"] == name)
            assert indexed["valid"] == (decision == "valid")
        assert [e[3] for e in h.events] == ["off", "off", "on", "on"]
        assert entry["completed"] == list(STEPS)
        assert len([key for key in entry["evidence_sha256"] if key.startswith("clock-audit/")]) == 6
        monkeypatch.setattr(columns, "definition_fingerprint", lambda _: "newer harness")
        def carry():
            return columns.completed_prefix(h.out, series.effective_spec(h.spec), series.slots, series.checked_spec)
        assert carry()["C1"]["source_dir"] == str(h.out)
        record.unlink()
        with pytest.raises(ValueError, match="B2 clock audit"):
            carry()


@pytest.mark.parametrize("defect", ["late_load", "insufficient_only", "late_start", "boundary_only", "missing_stamp", "insufficient_supplier", "timeout"])
def test_trial_retry_carry_requires_two_definitive_windows(archived_r2, defect):
    batch = series.read(archived_r2.out / "copy-test-C1/attempt-2/results.json")["trials"]
    assert set(columns.retry_carries(batch)) == {1, 2, 3, 4, 5, 6, 9}
    w = batch[0]["grade"]["windows"][1]
    if defect == "late_load":
        w["load"]["late_count"] = 1
    elif defect == "insufficient_only":
        w["business"] = {key: key != "pool_available" for key in w["business"]}
    elif defect == "boundary_only":
        w["business"]["supplier_orders"] = True
    elif defect == "insufficient_supplier":
        w["observation_insufficient"] = {"business": {"supplier_orders": "insufficient_coverage"}}
    elif defect == "missing_stamp":
        del w["check_observed_at"]["business"]["supplier_orders"]
    elif defect == "timeout":
        w["check_observed_at"]["business"]["supplier_orders"] = w["due_at"] + columns.WINDOW_LENGTH_SECONDS + .01
    else:
        w["started_at"] = w["due_at"] + columns.WINDOW_LENGTH_SECONDS + .01
    assert set(columns.retry_carries(batch)) == {2, 3, 4, 5, 6, 9}


@pytest.mark.parametrize("defect", ["summary", "inconclusives", "archive", "b2_dir", "b2_attempt", "fingerprint",
                                    "third_harness", "revision", "control", "pin"])
def test_trial_retry_refuses_other_checkpoints(archived_r2, monkeypatch, defect):
    h = archived_r2
    entry = h.manager.state["columns"]["C1"]
    root = h.out / "copy-test-C1"
    if defect == "summary":
        (root / "results.json").write_bytes((root / "results.json").read_bytes() + b" ")
    elif defect == "inconclusives":
        batch = series.read(root / "attempt-2/results.json")
        batch["trials"][0]["status"] = "inconclusive"
        publish_json(root / "attempt-2/results.json", batch)
    elif defect == "archive":
        (root / "attempt-2/results.json").write_text("{}")
    elif defect == "b2_dir":
        (h.out / "B2-C1d-1-attempt-1").mkdir()
    elif defect == "b2_attempt":
        h.manager.state["attempts"].append({"phase": "B2"})
    elif defect == "fingerprint":
        monkeypatch.setitem(h.sealed, "answer_keys.json", "a" * 64)
    elif defect == "third_harness":
        entry["control_binding"]["harness_sha256"] = "b" * 64
    elif defect == "revision":
        entry["revision"] = 1
    elif defect == "control":
        entry["control_binding"]["control_sha256"] = "c" * 64
    else:
        h.epoch = "other"
    with pytest.raises((ValueError, RuntimeError)):
        from types import SimpleNamespace
        copytest._execute(SimpleNamespace(column="C1", out=h.out, retry_inconclusive=True, literal_timeout=1),
                          h.spec, h.registry, [h.registry["C1d"]], h, h.manager.state)
    assert not h.events and not (root / "attempt-3").exists()


def recovery_cli(h, monkeypatch):
    from evaluation.harness import fence

    constructor = series.Series
    h.absent = Mock()
    monkeypatch.setattr(fence, "FENCE", h.out.parent / "test-fence")
    monkeypatch.setattr(series, "load_registry", lambda _: h.registry)
    monkeypatch.setattr(series, "Product", lambda _: h)
    monkeypatch.setattr(series, "live_node_log_guard", lambda _: nullcontext())
    monkeypatch.setattr(series, "Series", lambda *args, **kwargs: constructor(
        *args, **kwargs, run=h.run, absent=h.absent, check=h.manager.check, preflight=lambda *a, **kw: (h.manager.check(*a, **kw), {}), clock=h.clock.time, sleep=h.clock.sleep))
    monkeypatch.setattr(constructor, "_restore_baseline", lambda _: {"status": "verified",
                                                                    "verification": {"profile": "baseline"}})
    monkeypatch.setattr(series, "verify_state", Mock(side_effect=lambda *a: {"profile": a[-1]}))
    monkeypatch.setattr(series, "transition", Mock())
    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["series", "--out", str(h.out), "--spec", str(h.out / "source-spec.json"), *args])
        series.main()
    return cli


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_stopped_copy_cli_recovers_only_cleaned_summary(retry_checkpoint, monkeypatch, signum):
    h = retry_checkpoint
    root = h.out / "copy-test-C1"
    monkeypatch.setattr(sys, "argv", ["copytest", "--out", str(h.out), "--spec", str(h.out / "source-spec.json"),
                                      "--column", "C1", "--retry-inconclusive"])
    monkeypatch.setattr(copytest, "host_fence", nullcontext)
    monkeypatch.setattr(copytest, "load_registry", lambda _: h.registry)
    monkeypatch.setattr(copytest, "Product", lambda _: h)
    monkeypatch.setattr(copytest, "Series", lambda *args, **kwargs: series.Series(*args, **kwargs, absent=Mock()))
    monkeypatch.setattr(series.Series, "_restore_baseline", lambda _: {"status": "verified",
                                                                      "verification": {"profile": "baseline"}})

    def interrupt(path, value):
        if path == root / "results.json" and value.get("settled"):
            signal.raise_signal(signum)
        publish_json(path, value)
    with monkeypatch.context() as patch:
        patch.setattr(columns, "publish_json", interrupt)
        with pytest.raises(series.SafetyStop):
            copytest.main()
    assert h.calls == [7, 8]
    assert series.read(root / "results.json")["settled"] is False
    state = h.manager.file.read_bytes()
    assert json.loads(state)["blocked"] == series.SAFETY_STOP
    monkeypatch.setattr(copytest, "_execute", Mock(side_effect=AssertionError("fixture dispatch during recovery")))
    attempt = root / "attempt-3"
    for name in ("fault-journal.json", "ready.json"):
        marker = attempt / name
        marker.touch()
        with pytest.raises(ValueError):
            copytest.main()
        marker.unlink()
    saved = (attempt / "results.json").read_bytes()
    for change in ({"control_binding": {}}, {"trials": []}, {"cleaned_at": 1}, {"settled": False}):
        publish_json(attempt / "results.json", {**json.loads(saved), **change})
        with pytest.raises(ValueError):
            copytest.main()
        assert not series.read(root / "results.json")["settled"]
    (attempt / "results.json").write_bytes(saved)
    copytest.main()
    assert series.read(root / "results.json")["cases"] == {"C1d": "pending_audit"}
    assert h.calls == [7, 8] and h.manager.file.read_bytes() == state
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        copytest.main()
    copytest._execute.assert_not_called()
    cli = recovery_cli(h, monkeypatch)
    cli("--clear-safety-stop")
    cli("--column", "C1")
    assert h.calls == [7, 8] and not h.events
    for trial in (7, 8):
        target = attempt / f"C1d-{trial:03d}/results.json"
        clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    cli("--column", "C1")
    assert h.calls == [7, 8] and [event[3] for event in h.events] == ["off"]



@pytest.mark.parametrize("flag", [True, False], ids=["stop-file", "stopped-receipt"])
def test_b2_stop_precedes_audit_through_cli(retry_checkpoint, monkeypatch, flag):
    h = retry_checkpoint
    h.retry()
    for number in (7, 8):
        target = h.out / f"copy-test-C1/attempt-3/C1d-{number:03d}/results.json"
        clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    constructor = series.Series
    original = []
    marker = h.out / "SAFETY_STOP"
    def run(case, rag, path, **kwargs):
        if not h.events:
            if flag:
                marker.touch()
            else:
                h.failure = {"invalid_reason": series.SAFETY_STOP}
        row = h.run(case, rag, path, **kwargs)
        original.append((path / "liveprobe.json").read_bytes())
        return row
    monkeypatch.setattr(series, "host_fence", nullcontext)
    monkeypatch.setattr(series, "load_registry", lambda _: h.registry)
    monkeypatch.setattr(series, "Product", lambda _: h)
    monkeypatch.setattr(series, "live_node_log_guard", lambda _: nullcontext())
    monkeypatch.setattr(series, "Series", lambda *args, **kwargs: constructor(
        *args, **kwargs, run=run, absent=Mock(), check=h.manager.check, preflight=lambda *a, **kw: (h.manager.check(*a, **kw), {}), clock=h.clock.time, sleep=h.clock.sleep))
    restore = Mock(return_value={"status": "verified", "verification": {"profile": "baseline"}})
    monkeypatch.setattr(constructor, "_restore_baseline", restore)
    monkeypatch.setattr(series, "verify_state", Mock(side_effect=lambda *a: {"profile": a[-1]}))
    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["series", "--out", str(h.out), "--spec", str(h.out / "source-spec.json"), *args])
        series.main()
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C1")
    state = series.read(h.manager.file)
    stopped = state["attempts"][-1]
    target = h.out / stopped["directory"] / "liveprobe.json"
    assert stopped["directory"] == "B2-C1d-1-attempt-1"
    assert not stopped["valid"] and stopped["invalid_reason"] == state["blocked"] == series.SAFETY_STOP
    assert stopped["status"] == "invalidation_confirmed"
    assert target.read_bytes() == original[0]
    assert state["status"] == "safety_stop" and state["settings_restore"] == restore.return_value
    restore.assert_called_once()
    assert [e[3] for e in h.events] == ["off"]
    marker.unlink(missing_ok=True)
    cli("--clear-safety-stop")
    cli("--column", "C1")
    assert len(h.events) == 1
    clock_audit.record(h.out, target, "valid", "reviewed stopped run", reviewed(h.out, target))
    cli("--column", "C1")
    assert [e[3] for e in h.events] == ["off", "off"]
    assert series.read(h.manager.file)["attempts"][-1]["clock_audit_sha256"]
    assert target.read_bytes() == original[0]


def test_f7_attempt_metrics_after_completion_and_carry(retry_checkpoint):
    h = retry_checkpoint
    h.retry()
    for trial, decision in ((7, "invalid"), (8, "valid")):
        target = h.out / f"copy-test-C1/attempt-3/C1d-{trial:03d}/results.json"
        clock_audit.record(h.out, target, decision, "reviewed", reviewed(h.out, target))
    h.retry()
    assert h.calls == [7, 8, 7]
    target = h.out / "copy-test-C1/attempt-4/C1d-007/results.json"
    clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    for slot in (1, 2):
        assert h.manager.execute_column("C1") == "pending_audit"
        target = h.out / f"B2-C1d-{slot}-attempt-1/liveprobe.json"
        clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    h.manager.execute_column("C1")
    def report():
        extract._column_report(h.out, h.manager.state)
        copy = next(c for c in series.read(h.out / "metrics.json")["copy_tests"] if c["column"] == "C1")
        assert [(r["raw_verdict"], r["audit_verdict"], r["trials_run"]) for r in copy["attempts"][2:]] == [
            ("eligible", "excluded", 2), ("eligible", "eligible", 1)]
        md = (h.out / "metrics.md").read_text()
        assert "Raw verdict | Audit-applied verdict | Trials run" in md
        assert "| eligible | excluded | 2 |" in md and "| eligible | eligible | 1 |" in md
    report()
    source = h.out
    h.spec = {**h.spec, "smoke_proofs": str(source.parent / "new-smoke.json")}
    h.redeploy("26.28")
    # Stop at the first new C2 step after the real carry has been persisted.
    h.manager._column_control = Mock(side_effect=SystemExit)
    with pytest.raises(SystemExit):
        h.manager.execute_column("C2", carry_from=source)
    assert h.manager.state["columns"]["C1"]["source_dir"] == str(source)
    report()


@pytest.fixture
def paused_off(retry_checkpoint, monkeypatch):
    h = retry_checkpoint
    h.retry()
    for trial in (7, 8):
        target = h.out / f"copy-test-C1/attempt-3/C1d-{trial:03d}/results.json"
        clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    cli = recovery_cli(h, monkeypatch)
    cli("--column", "C1")
    name = series.read(h.manager.file)["awaiting_clock_audit"]
    assert name == "B2-C1d-1-attempt-1"
    return h, cli, h.out / name / "liveprobe.json"


def test_clear_unindexed_b2_audit_pause(paused_off):
    h, cli, target = paused_off
    marker = h.out / "SAFETY_STOP"
    marker.touch()
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C1")
    stopped = h.manager.file.read_bytes()
    assert json.loads(stopped)["attempts"][-1]["phase"] == "B1"
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--clear-safety-stop")
    marker.unlink()
    raw = target.read_bytes()
    target.write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="pause receipt differs"):
        cli("--clear-safety-stop")
    target.write_bytes(raw)
    assert h.manager.file.read_bytes() == stopped
    cli("--clear-safety-stop")
    cli("--column", "C1")
    assert [e[3] for e in h.events] == ["off"]
    assert series.read(h.manager.file)["awaiting_clock_audit"] == target.parent.name
    clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    cli("--column", "C1")
    assert [e[3] for e in h.events] == ["off", "on"]


@pytest.mark.parametrize("separate_block", [False, True])
def test_lost_clock_invalidation_response_retries_off_through_cli(paused_off, monkeypatch, separate_block):
    h, cli, target = paused_off
    audit = clock_audit.record(h.out, target, "invalid", "step overlapped off", reviewed(h.out, target))
    original = h.cli
    marked = []
    def mark_then_disconnect(command, *args):
        response = original(command, *args)
        if command == "mark-run":
            marked.append(response["run_id"])
            if len(marked) == 1:
                raise OSError("lost mark-run acknowledgement")
        return response
    monkeypatch.setattr(h, "cli", mark_then_disconnect)
    with pytest.raises(RuntimeError, match="awaiting clock-audit invalidation confirmation"):
        cli("--column", "C1")
    pending = series.read(h.manager.file)
    assert pending["attempts"][-1]["status"] == "invalidation_pending"
    for path in (target, audit):
        raw = path.read_bytes()
        path.write_bytes(raw + b" ")
        with pytest.raises(ValueError, match="invalidation evidence differs"):
            cli("--column", "C1")
        path.write_bytes(raw)
    with monkeypatch.context() as missing_ack:
        missing_ack.setattr(h, "cli", lambda *args: {"run_id": "other", "invalid": True})
        with pytest.raises(RuntimeError, match="not confirmed"):
            cli("--column", "C1")
    assert series.read(h.manager.file) == pending and len(h.events) == 1
    if separate_block:
        pending["blocked"] = pending["columns"]["C1"]["blocked"] = "separate operator block"
        publish_json(h.manager.file, pending)
        with pytest.raises(RuntimeError, match="separate operator block"):
            cli("--column", "C1")
        assert series.read(h.manager.file)["blocked"] == "separate operator block" and len(h.events) == 1
        return
    cli("--column", "C1")
    state = series.read(h.manager.file)
    assert "blocked" not in state and "blocked" not in state["columns"]["C1"]
    assert state["attempts"][-1]["status"] == "invalidation_confirmed"
    assert marked == [series.read(target)["run_id"]] * 2
    assert [e[3] for e in h.events] == ["off", "off"]
    cli("--column", "C1")
    assert len(h.events) == 2
    retry = h.out / state["awaiting_clock_audit"] / "liveprobe.json"
    assert retry.parent.name == "B2-C1d-1-attempt-2"
    clock_audit.record(h.out, retry, "valid", "reviewed", reviewed(h.out, retry))
    cli("--column", "C1")
    assert [e[3] for e in h.events] == ["off", "off", "on"]


def test_training_slots_pass_and_record_spec_cap(tmp_path):
    h = Harness(tmp_path)
    h.spec["run_cap_seconds"] = 14300
    h.reopen()
    run = Mock(wraps=h.run)
    h.manager.run = run
    assert h.manager.execute_column("C1") == "awaiting_f7"
    assert [c.kwargs["run_cap"] for c in run.call_args_list if not c.kwargs.get("control")] == [14300, 14300]
    assert [row["run_cap_seconds"] for row in h.manager.state["attempts"]] == [14300, 14300]


def test_stop_between_valid_off_and_on_requires_original_audit_and_absence(paused_off, monkeypatch):
    h, cli, target = paused_off
    audit = clock_audit.record(h.out, target, "valid", "reviewed off", reviewed(h.out, target))
    # Raise the stop at the first gap before on. No on fixture has been created.
    original = h.clock.sleep
    def stop(seconds):
        (h.out / "SAFETY_STOP").touch()
        original(seconds)
    monkeypatch.setattr(h.clock, "sleep", stop)
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C1")
    state = series.read(h.manager.file)
    assert state["attempts"][-1]["valid"] and "awaiting_clock_audit" not in state
    next_dir = h.out / "B2-C1d-2-attempt-1"
    assert not next_dir.exists()
    assert state["b2_slot_wait"]["next"] == next_dir.name
    monkeypatch.setattr(h.clock, "sleep", original)
    (h.out / "SAFETY_STOP").unlink()
    for path in (target, audit):
        raw = path.read_bytes()
        path.write_bytes(raw + b" ")
        with pytest.raises(ValueError):
            cli("--clear-safety-stop")
        path.write_bytes(raw)
    original_state = h.manager.file.read_bytes()
    altered = json.loads(original_state)
    altered["columns"]["C1"]["f7_sha256"] = {}
    publish_json(h.manager.file, altered)
    with pytest.raises(ValueError, match="F7 binding"):
        cli("--clear-safety-stop")
    h.manager.file.write_bytes(original_state)
    next_dir.mkdir()
    with pytest.raises(ValueError, match="between-slot"):
        cli("--clear-safety-stop")
    next_dir.rmdir()
    cli("--clear-safety-stop")
    cli("--column", "C1")
    assert [e[3] for e in h.events] == ["off", "on"]
    resumed = series.read(h.manager.file)
    assert resumed["attempts"] == state["attempts"] and resumed["awaiting_clock_audit"] == next_dir.name


@pytest.mark.parametrize("decision", ["valid", "invalid", "invalid-lost-ack"])
def test_stranded_b2_terminal_depends_on_clock_audit(retry_checkpoint, monkeypatch, decision):
    h = retry_checkpoint
    h.retry()
    for trial in (7, 8):
        target = h.out / f"copy-test-C1/attempt-3/C1d-{trial:03d}/results.json"
        clock_audit.record(h.out, target, "valid", "reviewed F7", reviewed(h.out, target))
    h.failure = {"invalid_reason": series.LIVEPROBE_STRANDED, "rounds": [
        {"stranded_questions": [{"question_id": 33, "reason_code": "authority_boundary"}],
         "denials": [{"id": 17, "reason": "ownership"}]}]}
    cli = recovery_cli(h, monkeypatch)
    cli("--column", "C1")
    target = h.out / "B2-C1d-1-attempt-1/liveprobe.json"
    raw = target.read_bytes()
    assert json.loads(raw)["rounds"][-1]["denials"][0]["id"] == 17
    clock_audit.record(h.out, target, decision.split("-")[0], "reviewed B2", reviewed(h.out, target))
    if decision == "valid":
        with pytest.raises(RuntimeError, match=series.LIVEPROBE_STRANDED):
            cli("--column", "C1")
        assert [e[3] for e in h.events] == ["off"]
        assert series.read(h.manager.file)["attempts"][-1]["invalid_reason"] == series.LIVEPROBE_STRANDED
    else:
        if decision.endswith("lost-ack"):
            original = h.cli
            def lose_ack(command, *args):
                result = original(command, *args)
                if command == "mark-run":
                    raise OSError("lost response")
                return result
            with monkeypatch.context() as patch:
                patch.setattr(h, "cli", lose_ack)
                with pytest.raises(RuntimeError, match="awaiting clock-audit invalidation"):
                    cli("--column", "C1")
        cli("--column", "C1")
        state = series.read(h.manager.file)
        assert state["attempts"][-1]["invalid_reason"] == "clock_audit_invalid"
        assert state["awaiting_clock_audit"] == "B2-C1d-1-attempt-2"
        assert [e[3] for e in h.events] == ["off", "off"]
    assert target.read_bytes() == raw

def test_r2_control_modules_match_base_without_sealed_input(monkeypatch):
    monkeypatch.setattr(columns, "sealed_definition_hash", lambda: series.digest(PUBLISHED_SEALED_DIGESTS))
    assert columns.definition_fingerprint(2) == columns.R2_HARNESS
    paths = ["evaluation/compound/" + name for name in columns.CONTROL_MODULES]
    assert len(paths) == 17
    subprocess.run(["git", "diff", "--quiet", "0a493cb", "--", *paths], check=True)


@pytest.fixture
def new_b2_build(stopped_checkpoint, monkeypatch):
    h = stopped_checkpoint
    h.active_paths = h.spec["runner_releases"].copy()
    original_run = subprocess.run
    def launchctl(cmd, *args, **kwargs):
        if cmd[:2] == ["launchctl", "print"]:
            for key, (label, role) in preflight.RUNNER_AGENTS.items():
                if cmd[2].endswith("/local.liveprobe." + label):
                    script = Path(h.active_paths[key])
                    argv = ["/usr/bin/python3", str(script), "run", "--repo-root", str(script.parents[1]), "--role", role]
                    if role == "cluster":
                        argv[:1] = ["/usr/bin/sandbox-exec", "-f", "/test/sandbox.sb", "/usr/bin/python3", "-IB"]
                    output = "\tprogram = " + argv[0] + "\n\targuments = {\n" + "".join("\t\t" + a + "\n" for a in argv) + "\t}\n"
                    return subprocess.CompletedProcess(cmd, 0, output + f"\tstate = running\n\tpid = {os.getpid()}\n")
            raise AssertionError("unexpected runner LaunchAgent")
        return original_run(cmd, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", launchctl)
    stage = h.out / columns.B2_BUILD_DIR
    stage.mkdir()
    spec = series.read(h.out / "source-spec.json")
    for role, digit in (("api", "8"), ("application_api", "a"), ("application_worker", "b")):
        h.inputs["images"][role]["image"] = "sha256:" + digit * 64
        spec["images"][role]["expected_digest"] = h.inputs["images"][role]["image"]
    spec["smoke_proofs"] = str(stage / "phase-zero-proofs.json")
    publish_json(stage / "source-spec.json", spec)
    publish_json(stage / "freeze.json", {"inputs": h.inputs, "phase_zero": {"test": True}})
    publish_json(stage / "profile-state.json", {"images": spec["images"],
                                               "evaluation_settings_baseline": spec["evaluation_settings_baseline"]})
    h.clock.now = series.read(h.out / "series.json")["cleaned_at"] + 20
    publish_json(Path(spec["smoke_proofs"]), {"checks": dict.fromkeys(series.SMOKES, True),
                 "cleaned_at": h.clock.now, "freeze_hash": series.digest(h.inputs)})
    # Use the real Pod/owner and digest checks against a local Kubernetes read model.
    h.serving_objects = {}
    h.serving_pods = {}
    def controller(kind, name):
        return {"apiVersion": "apps/v1", "kind": kind, "name": name, "uid": name + "-uid", "controller": True}
    for role, target in spec["images"].items():
        name = target["selector"].removeprefix("app=")
        namespace = target["namespace"]
        replica = name + "-rs"
        meta = {"name": name, "uid": name + "-uid", "namespace": namespace}
        h.serving_objects["deployment", name] = {"metadata": meta, "spec": {"selector": {"matchLabels": {"app": name}}}}
        h.serving_objects["replicaset", replica] = {"metadata": {"name": replica, "uid": replica + "-uid",
            "namespace": namespace, "ownerReferences": [controller("Deployment", name)]}}
        container = {"name": target["container"], "env": []}
        h.serving_pods[role] = {"metadata": {"name": replica + "-pod", "namespace": namespace, "labels": {"app": name},
                                             "ownerReferences": [controller("ReplicaSet", replica)]},
                                "spec": {"containers": [container]}, "status": {"containerStatuses": [
                                    {"name": container["name"], "ready": True, "imageID": h.inputs["images"][role]["image"]}]}}
    def kube(flag, namespace, get, kind, *args):
        assert (flag, namespace, get) == ("-n", "liveprobe-system", "get")
        if kind == "pods":
            key, value = args[1].split("=")
            return json.dumps({"items": [pod for pod in h.serving_pods.values() if pod["metadata"]["labels"].get(key) == value]})
        return json.dumps(h.serving_objects[kind, args[0]])
    monkeypatch.setattr(series, "k", kube)
    def runtime(role, *_):
        return {"config_hash": "a" * 64} if role == "api" else {
            "ready": True, "settings_digest": h.inputs["images"][role]["worker_settings"]}
    def check(candidate, kube, product, *, verify_serving=False):
        if not verify_serving:
            return h.inputs
        targets = {role: candidate["images"][role] for role in preflight.SERVING_DEPLOYMENTS}
        images, _ = preflight.inspect_pods(kube, targets, Mock(runtime_settings=runtime), verify_serving=True)
        return {**h.inputs, "images": h.inputs["images"] | images}
    h.manager = Mock(check=check)
    h.run = Mock(wraps=h.run)
    cli = recovery_cli(h, monkeypatch)
    (h.out / "SAFETY_STOP").unlink()
    return h, cli


def test_continue_b2_on_new_build_and_carry(new_b2_build, monkeypatch):
    h, cli = new_b2_build
    state_path = h.out / "series.json"
    old = series.read(state_path)
    entry = old["columns"]["C1"]
    protected = dict(entry["replacement_inputs"], **entry["f7_sha256"])
    stopped = old["attempts"][-1]
    protected[stopped["directory"] + "/liveprobe.json"] = stopped["stopped_receipt_sha256"]
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C1")
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cleared = series.read(state_path)
    assert "awaiting_clock_audit" not in cleared
    with pytest.raises(ValueError, match="rebind"):
        cli("--column", "C1")
    cli("--rebind-c1-b2")
    rebound = series.read(state_path)
    binding = rebound["columns"]["C1"]["b2_build"]
    assert binding["old_build"] == entry["build"] and binding["new_build"] == h.inputs["images"]
    assert binding["at"] == h.clock.time() and binding["by"] and binding["files"] == columns.b2_build_files(h.out)
    assert rebound["columns"]["C1"] == {**cleared["columns"]["C1"], "b2_build": binding}
    assert rebound["attempts"] == cleared["attempts"]
    assert rebound["attempts"][:-1] == old["attempts"][:-1]
    assert rebound["epoch"] == old["epoch"] and rebound["manifest_hash"] == old["manifest_hash"]
    cli("--column", "C1")
    off = "B2-C1d-1-attempt-2"
    on = "B2-C1d-2-attempt-1"
    assert series.read(state_path)["awaiting_clock_audit"] == off
    def approve(name):
        target = h.out / name / "liveprobe.json"
        clock_audit.record(h.out, target, "valid", "reviewed clock", reviewed(h.out, target))
    approve(off)
    def stop_between_slots(seconds):
        (h.out / "SAFETY_STOP").touch()
        h.clock.now += seconds
    with monkeypatch.context() as patch:
        patch.setattr(h.clock, "sleep", stop_between_slots)
        with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
            cli("--column", "C1")
    waiting = series.read(state_path)
    assert waiting["b2_slot_wait"]["next"] == on
    assert waiting["attempts"][-1]["build"] == binding["new_build"]
    (h.out / "SAFETY_STOP").unlink()
    cli("--clear-safety-stop")
    boundary = series.read(state_path)
    mixed = series.read(state_path)
    mixed["attempts"][-1]["build"] = entry["build"]
    publish_json(state_path, mixed)
    with pytest.raises(ValueError, match="build binding"):
        cli("--column", "C1")
    assert not (h.out / on).exists()
    publish_json(state_path, boundary)
    cli("--column", "C1")
    assert series.read(state_path)["awaiting_clock_audit"] == on
    approve(on)
    cli("--column", "C1")
    done = series.read(state_path)
    assert [r["directory"] for r in done["attempts"][-2:]] == [off, on]
    assert all(r["run_cap_seconds"] == 10800 and r["build"] == binding["new_build"] for r in done["attempts"][-2:])
    assert [c.kwargs["run_cap"] for c in h.run.call_args_list] == [10800, 10800]
    extract._column_report(h.out, done)
    report = series.read(h.out / "metrics.json")
    b2 = [r for r in report["runs"] if r["phase"] == "B2"]
    assert [r["build"] for r in b2] == [entry["build"], binding["new_build"], binding["new_build"]]
    assert {p: columns.file_hash(h.out / p) for p in protected} == protected
    assert_c2_carry(h, monkeypatch, binding)
    done["attempts"][-2]["build"] = entry["build"]
    publish_json(state_path, done)
    with pytest.raises(ValueError, match="build binding"):
        columns.completed_prefix(h.out, series.effective_spec(h.spec), series.slots, series.checked_spec)


@pytest.mark.parametrize("defect", ["before_f7", "mid_slot", "audit", "valid_off", "audit_hash", "training",
                                    "control", "f7", "epoch", "documents", "proof", "freeze", "live_image"])
def test_refuse_c1_build_rebind(new_b2_build, defect):
    h, cli = new_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    path = h.out / "series.json"
    state = series.read(path)
    entry = state["columns"]["C1"]
    stage = h.out / columns.B2_BUILD_DIR
    if defect == "before_f7":
        entry["completed"].remove("F7")
    elif defect == "mid_slot":
        (h.out / "B2-C1d-1-attempt-2").mkdir()
    elif defect == "audit":
        state["awaiting_clock_audit"] = "B2-C1d-1-attempt-2"
    elif defect == "valid_off":
        state["attempts"][-1]["valid"] = True
    elif defect == "audit_hash":
        state["attempts"][-1]["clock_audit_sha256"] = {}
    elif defect == "training":
        entry["training_receipts"] = {}
    elif defect == "control":
        entry["control_binding"] = {}
    elif defect == "f7":
        entry["f7_sha256"] = {}
    elif defect == "epoch":
        h.epoch += "-changed"
    elif defect == "documents":
        h.docs = []
    elif defect == "proof":
        proof = series.read(stage / "phase-zero-proofs.json")
        proof["checks"]["rag_on"] = False
        publish_json(stage / "phase-zero-proofs.json", proof)
    elif defect == "freeze":
        publish_json(stage / "freeze.json", series.read(h.out / "freeze.json"))
    elif defect == "live_image":
        h.serving_pods["api"]["status"]["containerStatuses"][0]["imageID"] = "sha256:" + "9" * 64
    publish_json(path, state)
    with pytest.raises((ValueError, RuntimeError)):
        cli("--rebind-c1-b2")
    refused = series.read(path)
    restore = refused["settings_restore"]
    assert restore["status"] == "verified" and restore["verification"]["profile"] == "baseline"
    assert refused == {**state, "settings_restore": restore} and not h.events

@pytest.mark.parametrize("field,role", [("selector", "api"), ("namespace", "application_worker"),
                                        ("container", "application_api"), ("selector", "alloy")])
def test_b2_rebind_rejects_retargeted_role(new_b2_build, field, role):
    h, cli = new_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    path = h.out / columns.B2_BUILD_DIR / "source-spec.json"
    spec = series.read(path)
    spec["images"][role][field] += "-decoy"
    publish_json(path, spec)
    with pytest.raises(ValueError, match="image targets differ"):
        cli("--rebind-c1-b2")
    assert not h.events


@pytest.mark.parametrize("role", ["api", "application_api", "application_worker"])
@pytest.mark.parametrize("resume", [False, True])
def test_b2_checks_serving_deployment_for_each_proved_pod(new_b2_build, role, resume):
    from copy import deepcopy

    h, cli = new_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    if resume:
        cli("--rebind-c1-b2")
    pod = h.serving_pods[role]
    decoy = deepcopy(pod)
    decoy["metadata"]["name"] = "decoy-pod"
    rs_ref, = decoy["metadata"]["ownerReferences"]
    rs = deepcopy(h.serving_objects["replicaset", rs_ref["name"]])
    rs_ref.update(name="decoy-rs", uid="decoy-rs-uid")
    rs["metadata"].update(name=rs_ref["name"], uid=rs_ref["uid"])
    rs["metadata"]["ownerReferences"][0].update(name="decoy", uid="decoy-uid")
    dep = deepcopy(h.serving_objects["deployment", preflight.SERVING_DEPLOYMENTS[role]])
    dep["metadata"].update(name="decoy", uid="decoy-uid")
    h.serving_objects["deployment", "decoy"] = dep
    h.serving_objects["replicaset", "decoy-rs"] = rs
    h.serving_pods["decoy"] = decoy
    # Both Pods match the original selector. Only the decoy carries the proposed image.
    pod["status"]["containerStatuses"][0]["imageID"] = series.read(h.out / "freeze.json")["inputs"]["images"][role]["image"]
    with pytest.raises(RuntimeError, match="outside serving Deployment"):
        cli(*(["--column", "C1"] if resume else ["--rebind-c1-b2"]))
    assert not h.events and not (h.out / "B2-C1d-1-attempt-2").exists()


@pytest.mark.parametrize("arm", ["off", "on"])
def test_rebound_b2_stop_during_clock_invalid_retry_gap(new_b2_build, monkeypatch, arm):
    h, cli = new_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    cli("--column", "C1")
    state_file = h.out / "series.json"
    def audit(decision):
        directory = series.read(state_file)["awaiting_clock_audit"]
        target = h.out / directory / "liveprobe.json"
        audit_path = clock_audit.record(h.out, target, decision, "reviewed clock", reviewed(h.out, target))
        return directory, target, audit_path
    if arm == "on":
        audit("valid")
        cli("--column", "C1")
    directory, target, audit_path = audit("invalid")
    marker = h.out / "SAFETY_STOP"
    def stop(seconds):
        marker.touch()
        h.clock.now += seconds
    with monkeypatch.context() as patch:
        patch.setattr(h.clock, "sleep", stop)
        with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
            cli("--column", "C1")
    next_name = "B2-C1d-1-attempt-3" if arm == "off" else "B2-C1d-2-attempt-2"
    state = series.read(state_file)
    assert state["b2_slot_wait"] == {"previous": directory, "next": next_name, "receipt_sha256": columns.file_hash(target),
                                     "clock_audit_sha256": {str(audit_path.relative_to(h.out)): columns.file_hash(audit_path)}}
    assert state["settings_restore"]["status"] == "verified" and "awaiting_clock_audit" not in state
    assert state["attempts"][-1]["invalid_reason"] == "clock_audit_invalid"
    marker.unlink()
    for path in (target, audit_path):
        raw = path.read_bytes()
        path.write_bytes(raw + b" ")
        with pytest.raises(ValueError):
            cli("--clear-safety-stop")
        path.write_bytes(raw)
    next_dir = h.out / next_name
    next_dir.mkdir()
    with pytest.raises(ValueError, match="between-slot"):
        cli("--clear-safety-stop")
    next_dir.rmdir()
    calls = h.run.call_count
    cli("--clear-safety-stop")
    cli("--column", "C1")
    assert h.run.call_count == calls + 1 and h.run.call_args.args[1:3] == (arm, next_dir)
    resumed = series.read(state_file)
    assert resumed["awaiting_clock_audit"] == next_name and resumed["attempts"] == state["attempts"]

@pytest.mark.parametrize("damage", ["replicaset_uid", "deployment_uid", "deployment_selector"])
def test_b2_proof_rejects_replaced_controller_or_different_deployment_selector(new_b2_build, damage):
    h, cli = new_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    name = preflight.SERVING_DEPLOYMENTS["api"]
    if damage == "deployment_selector":
        h.serving_objects["deployment", name]["spec"]["selector"]["matchLabels"]["track"] = "serving"
    elif damage == "deployment_uid":
        h.serving_objects["deployment", name]["metadata"]["uid"] += "-replaced"
    else:
        h.serving_objects["replicaset", name + "-rs"]["metadata"]["uid"] += "-replaced"
    with pytest.raises(RuntimeError, match="serving Deployment"):
        cli("--rebind-c1-b2")
    assert not h.events


def assert_c2_carry(h, monkeypatch, binding, *, through_c3=False):
    # Invoke the normal handoff with a fresh local Phase 0. Stop here at C2's F7 gate.
    dest = h.out.parent / "next-series"
    spec_path = dest.parent / "next-spec.json"
    proof_path = dest.parent / "next-proofs.json"
    stage = next(iter(binding["files"])).split("/")[0]
    next_spec = {**series.read(h.out / stage / "source-spec.json"), "smoke_proofs": str(proof_path)}
    publish_json(spec_path, next_spec)
    h.inputs = {**h.inputs, "general_documents": []}
    publish_json(proof_path, {"checks": dict.fromkeys(series.SMOKES, True), "cleaned_at": h.clock.time(),
                              "freeze_hash": series.digest(h.inputs)})
    registry = {case: always(case) for cases in series.CASES.values() for case in cases}
    with monkeypatch.context() as patch:
        patch.setattr(series, "load_registry", lambda _: registry)
        patch.setattr(sys, "argv", ["series", "--out", str(dest), "--spec", str(spec_path),
                                    "--column", "C2", "--carry-columns-from", str(h.out)])
        series.main()
        if through_c3:
            source = h.out
            h.out = dest
            h.f7("C2")
            h.out = source
            patch.setattr(sys, "argv", ["series", "--out", str(dest), "--spec", str(spec_path), "--column", "C2"])
            series.main()
            final = dest.parent / "third-series"
            patch.setattr(sys, "argv", ["series", "--out", str(final), "--spec", str(spec_path),
                                        "--column", "C3", "--carry-columns-from", str(dest)])
            series.main()
            three = series.read(final / "series.json")["columns"]
            assert three["C1"]["b2_build"] == binding and three["C2"]["source_dir"] == str(dest)
            assert three["C3"]["completed"] == list(STEPS[:5])
    carried = series.read(dest / "series.json")["columns"]
    assert carried["C1"]["b2_build"] == binding and carried["C1"]["source_dir"] == str(h.out)
    assert carried["C2"]["completed"] == list(STEPS if through_c3 else STEPS[:5])

def test_stop_after_final_on_audit_completes_c1_and_carries(new_b2_build, monkeypatch):
    h, cli = new_b2_build
    state_path = h.out / "series.json"
    marker = h.out / "SAFETY_STOP"
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    artifacts = []
    for arm in ("off", "on"):
        cli("--column", "C1")
        name = series.read(state_path)["awaiting_clock_audit"]
        target = h.out / name / "liveprobe.json"
        assert series.read(target)["rag"] == arm
        audit = clock_audit.record(h.out, target, "valid", "reviewed clock", reviewed(h.out, target))
        artifacts.extend((target, audit))

    def stop_at_absence(case, namespace):
        assert case.name == "C1d" and namespace == series.NS
        marker.touch()
        h.absent.side_effect = None
    h.absent.side_effect = stop_at_absence
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C1")
    stopped = series.read(state_path)
    assert stopped["status"] == "safety_stop" and stopped["settings_restore"]["status"] == "verified"
    assert stopped["columns"]["C1"]["completed"] == list(STEPS[:-1])
    assert [(r["rag"], r["valid"]) for r in stopped["attempts"][-2:]] == [("off", True), ("on", True)]
    assert "awaiting_clock_audit" not in stopped and "b2_slot_wait" not in stopped
    marker.unlink()
    for path in artifacts:
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        with pytest.raises(ValueError):
            cli("--clear-safety-stop")
        path.write_bytes(original)
    for key in ("f7_sha256", "build"):
        altered = series.read(state_path)
        altered["columns"]["C1"][key] = {}
        publish_json(state_path, altered)
        with pytest.raises(ValueError):
            cli("--clear-safety-stop")
        publish_json(state_path, stopped)
    for extra_name in ("B2-C1d-2-attempt-2", "B1-C1-1-attempt-3"):
        extra = h.out / extra_name
        extra.mkdir()
        publish_json(extra / "liveprobe.json", series.read(target))
        with pytest.raises(ValueError, match="completion checkpoint"):
            cli("--clear-safety-stop")
        (extra / "liveprobe.json").unlink()
        extra.rmdir()
    assert series.read(state_path) == stopped
    cli("--clear-safety-stop")
    cli("--column", "C1")
    done = series.read(state_path)
    assert done["audit"][-1]["stopped_attempt"] == "after " + name
    assert done["attempts"] == stopped["attempts"] and h.run.call_count == 2
    assert done["columns"]["C1"]["completed"] == list(STEPS)
    for path in artifacts:
        assert done["columns"]["C1"]["evidence_sha256"][str(path.relative_to(h.out))] == columns.file_hash(path)
    assert_c2_carry(h, monkeypatch, done["columns"]["C1"]["b2_build"])


@pytest.fixture
def capped_b2_build(new_b2_build, monkeypatch):
    """Recreate the 26.28 terminal, unindexed valid clock decision and later ops settlement."""
    h, cli = new_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    state_path = h.out / "series.json"
    state = series.read(state_path)
    binding = state["columns"]["C1"]["b2_build"]
    for key in ("old_runner_releases", "new_runner_releases"):
        del binding[key]
    publish_json(state_path, state)
    previous = h.out / columns.B2_BUILD_DIR
    capped = h.checkpoint_data["off_attempt_2"]
    with monkeypatch.context() as patch:
        patch.setattr(series, "B2_RUN_CAP_SECONDS", capped["run_cap_seconds"])
        h.failure = capped["receipt"]
        h.clock.now = h.failure["marks"]["injection"]
        with pytest.raises(RuntimeError, match=series.UNRECOVERED_WITHIN_CAP):
            cli("--column", "C1")
    state = series.read(state_path)
    target = h.out / state["attempts"][-1]["directory"] / "liveprobe.json"
    clock_audit.record(h.out, target, capped["clock_decision"], "fixture clock", reviewed(h.out, target))
    checked = {**capped["cleanup"], "run_id": series.read(target)["run_id"],
               "original_receipt_sha256": columns.file_hash(target)}
    (h.out / "operator-c1").mkdir()
    publish_json(h.out / "operator-c1/after-cap-b2-off-2.json", checked)
    h.events.clear()
    h.run.reset_mock()
    stage = h.out / columns.b2_stage(1)
    stage.mkdir()
    spec = series.read(previous / "source-spec.json")
    h.inputs = series.read(previous / "freeze.json")["inputs"]
    for role, digit in zip(preflight.SERVING_DEPLOYMENTS, "123"):
        image = "sha256:" + digit * 64
        h.inputs["images"][role]["image"] = spec["images"][role]["expected_digest"] = image
    spec["runner_releases"] = runner_release(h.out.parent, "26.29")
    h.active_paths = spec["runner_releases"].copy()
    h.inputs["runner_releases"] = preflight.runner_set(spec["runner_releases"])
    spec["smoke_proofs"] = str(stage / "phase-zero-proofs.json")
    publish_json(stage / "source-spec.json", spec)
    publish_json(stage / "freeze.json", {"inputs": h.inputs})
    profile = series.read(h.out / "profile-state.json")
    profile["images"] = {role: spec["images"][role] for role in profile["images"]}
    publish_json(stage / "profile-state.json", profile)
    h.clock.now = columns.operator_cleanup(h.out, state["attempts"][-1])["cleaned_at"] + 30
    publish_json(Path(spec["smoke_proofs"]), {"checks": dict.fromkeys(series.SMOKES, True),
                 "cleaned_at": h.clock.now, "freeze_hash": series.digest(h.inputs)})
    def check(candidate, *args, **kwargs):
        return {**h.inputs, "runner_releases": preflight.runner_set(candidate["runner_releases"])}
    h.no_workload_guards = True
    h.idle_report = {"idle": True}
    original_run = subprocess.run
    def simulated_run(cmd, *args, **kwargs):
        if cmd[0] == series.IDLE_CHECK:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(h.idle_report))
        return original_run(cmd, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", simulated_run)
    h.manager = Mock(check=check)
    monkeypatch.setattr(series, "inspect_pods", lambda *args, **kwargs: (h.inputs["images"], {}))
    series.verify_state.side_effect = lambda kube, product, profile, mode: {"profile": mode, "config_hash": mode}
    return h, cli


def test_capped_b2_rebind_and_carry(capped_b2_build, monkeypatch):
    h, cli = capped_b2_build
    path = h.out / "series.json"
    before = series.read(path)
    entry = before["columns"]["C1"]
    row = before["attempts"][-1]
    old_receipt = (h.out / row["directory"] / "liveprobe.json").read_bytes()
    assert before["settings_restore"]["status"] == "pending"
    assert not json.loads(old_receipt)["settled"] and row["run_cap_seconds"] == 5400
    with pytest.raises(ValueError):
        cli("--rebind-c1-b2")
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cleared = series.read(path)
    failed = cleared["attempts"][-1]
    assert failed == {**row, **{k: failed[k] for k in ("receipt_sha256", "clock_audit_sha256", "operator_cleanup")}}
    assert failed["valid"] is False and failed["outcome"] == "unrecovered_within_cap"
    assert cleared["audit"][-1]["cap_invalidation"] == before["cap_invalidation"]
    assert failed["clock_audit_sha256"] and failed["operator_cleanup"] == columns.operator_cleanup(h.out, failed)
    assert cleared["settings_restore"]["verification"] == {"profile": "baseline", "config_hash": "baseline"}
    assert series.verify_state.call_args.args[-1] == "baseline"
    with pytest.raises(ValueError, match="rebind"):
        cli("--column", "C1")
    cli("--rebind-c1-b2")
    rebound = series.read(path)
    binding = rebound["columns"]["C1"]["b2_build"]
    assert rebound["columns"]["C1"]["b2_build_history"] == [entry["b2_build"]]
    old = series.read(h.out / columns.B2_BUILD_DIR / "freeze.json")["inputs"]
    assert binding["old_build"] == old["images"] and binding["old_runner_releases"] == old["runner_releases"]
    assert binding["new_runner_releases"] == h.inputs["runner_releases"] != binding["old_runner_releases"]
    assert rebound["attempts"][:-1] == before["attempts"][:-1]
    assert {k: rebound["columns"]["C1"][k] for k in entry if k not in ("blocked", "b2_build")} == {
        k: v for k, v in entry.items() if k not in ("blocked", "b2_build")}
    for name in ("B2-C1d-1-attempt-3", "B2-C1d-2-attempt-1"):
        cli("--column", "C1")
        assert series.read(path)["awaiting_clock_audit"] == name
        target = h.out / name / "liveprobe.json"
        clock_audit.record(h.out, target, "valid", "reviewed clock", reviewed(h.out, target))
    cli("--column", "C1")
    done = series.read(path)
    assert [c.kwargs["run_cap"] for c in h.run.call_args_list] == [10800, 10800]
    for arm in done["attempts"][-2:]:
        assert arm["valid"] and arm["build"] == binding["new_build"] and arm["run_cap_seconds"] == 10800
        assert arm["runner_releases"] == binding["new_runner_releases"]
    assert done["attempts"][:-2] == rebound["attempts"]
    assert (h.out / row["directory"] / "liveprobe.json").read_bytes() == old_receipt
    with monkeypatch.context() as drift:
        drift.setitem(h.active_paths, "execution", h.spec["runner_releases"]["execution"])
        with pytest.raises(RuntimeError, match="active runner releases"):
            assert_c2_carry(h, monkeypatch, binding)
        assert not (h.out.parent / "next-series/series.json").exists()
    assert_c2_carry(h, monkeypatch, binding, through_c3=True)
    done["attempts"][-1]["runner_releases"] = binding["old_runner_releases"]
    publish_json(path, done)
    with pytest.raises(ValueError, match="runner release"):
        cli("--column", "C1")


@pytest.mark.parametrize("damage", ["receipt", "audit", "audit_hash", "cleanup", "journal", "fixture", "reservation",
                                    "baseline", "mid_run", "invalidation", "pin", "runner_roles", "timing", "busy", "workload_guard", "dispatch"])
def test_refuse_unverified_product_defect_clear(capped_b2_build, damage):
    h, cli = capped_b2_build
    path = h.out / "series.json"
    state = series.read(path)
    row = state["attempts"][-1]
    receipt = h.out / row["directory"] / "liveprobe.json"
    stage_spec = h.out / columns.b2_stage(1) / "source-spec.json"
    if damage == "receipt":
        receipt.write_bytes(receipt.read_bytes() + b" ")
    elif damage == "audit":
        key, = (h.out / "clock-audit").glob(row["directory"] + "_*")
        key.unlink()
    elif damage == "audit_hash":
        row["clock_audit_sha256"] = {}
    elif damage == "cleanup":
        (h.out / "operator-c1/after-cap-b2-off-2.json").unlink()
    elif damage == "journal":
        receipt.with_name("fault-journal.json").touch()
    elif damage == "fixture":
        h.absent.side_effect = RuntimeError("fixture present")
    elif damage == "reservation":
        h.evaluation_idle = lambda: False
    elif damage == "busy":
        h.idle_report["idle"] = False
    elif damage == "workload_guard":
        h.no_workload_guards = False
    elif damage == "baseline":
        series.verify_state.side_effect = RuntimeError("baseline is not serving")
    elif damage == "mid_run":
        (h.out / "B2-C1d-1-attempt-3").mkdir()
    elif damage == "dispatch":
        receipt.with_name("ready.json").touch()
    elif damage == "invalidation":
        state["cap_invalidation"]["confirmed"] = False
    elif damage == "pin":
        Path(series.read(stage_spec)["runner_releases"]["qa"]).write_text("changed")
    else:
        spec = series.read(stage_spec)
        if damage == "runner_roles":
            del spec["runner_releases"]["qa"]
        else:
            spec["timeout_seconds"] = spec.get("timeout_seconds", 3600) + 1
        publish_json(stage_spec, spec)
    publish_json(path, state)
    with pytest.raises((ValueError, RuntimeError, FileNotFoundError)):
        cli("--clear-safety-stop", "--prepare-c1-b2-build")
    assert series.read(path) == state and not h.events


@pytest.mark.parametrize("drift_type", ["worker_bytes", "qa_checkout"])
def test_runner_drift_between_b2_arms_prevents_on_dispatch(capped_b2_build, monkeypatch, drift_type):
    h, cli = capped_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    cli("--column", "C1")
    target = h.out / "B2-C1d-1-attempt-3/liveprobe.json"
    clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    spec = series.read(h.out / columns.b2_stage(1) / "source-spec.json")
    def drift(seconds):
        if drift_type == "qa_checkout":
            h.active_paths["qa"] = h.spec["runner_releases"]["qa"]
            assert preflight.runner_set(spec["runner_releases"]) == h.inputs["runner_releases"]
        else:
            Path(spec["runner_releases"]["execution_worker"]).write_text("a different runner")
        h.clock.now += seconds
    monkeypatch.setattr(h.clock, "sleep", drift)
    with pytest.raises(RuntimeError, match="runner releases"):
        cli("--column", "C1")
    assert series.read(h.out / "series.json")["attempts"][-1]["valid"] is True
    assert h.run.call_count == 1 and not (h.out / "B2-C1d-2-attempt-1").exists()


@pytest.mark.parametrize("damage", ["cleanup", "journal", "reservation", "proof", "runner"])
def test_rebind_rechecks_product_defect_clear(capped_b2_build, damage):
    h, cli = capped_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    path = h.out / "series.json"
    cleared = series.read(path)
    stage = h.out / columns.b2_stage(1)
    if damage == "cleanup":
        cleanup = h.out / cleared["attempts"][-1]["operator_cleanup"]["path"]
        publish_json(cleanup, {**series.read(cleanup), "verified_at": "2026-12-11T05:00:00+09:00"})
    elif damage == "journal":
        (h.out / cleared["attempts"][-1]["directory"] / "fault-journal.json").touch()
    elif damage == "reservation":
        h.evaluation_idle = lambda: False
    elif damage == "proof":
        publish_json(stage / "phase-zero-proofs.json", {"checks": {}, "freeze_hash": "other"})
    else:
        spec = series.read(stage / "source-spec.json")
        Path(spec["runner_releases"]["source"]).write_text("changed")
    with pytest.raises((ValueError, RuntimeError)):
        cli("--rebind-c1-b2")
    assert series.read(path) == cleared and not h.events


def test_product_defect_clear_reads_serving_baseline(capped_b2_build, monkeypatch):
    from .eval_settings_profile import verify_state

    h, cli = capped_b2_build
    deployment = Deployment()
    stage = h.out / columns.b2_stage(1) / "profile-state.json"
    profile = series.read(stage)
    profile["configmap_uid"] = "config-uid"
    publish_json(stage, profile)
    deployment.config = profile["baseline"]
    deployment.worker = profile["evaluation_settings_baseline"]["application_worker_hash"]
    monkeypatch.setattr(series, "k", deployment.kube)
    monkeypatch.setattr(h, "runtime_settings", deployment.runtime_settings, raising=False)
    monkeypatch.setattr(series, "verify_state", verify_state)
    path = h.out / "series.json"
    before = path.read_bytes()
    deployment.loaded = profile["evaluation"]
    with pytest.raises(RuntimeError, match="running API"):
        cli("--clear-safety-stop", "--prepare-c1-b2-build")
    assert path.read_bytes() == before
    deployment.loaded = profile["baseline"]
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    verified = series.read(path)["settings_restore"]["verification"]
    assert verified["config_hash"] == profile["evaluation_settings_baseline"]["config_hash"]
    assert verified["application_worker_hash"] == deployment.worker and verified["profile"] == "baseline"
    assert deployment.commands and all(args[0] == "get" for args in deployment.commands)


@pytest.mark.parametrize("terminal", [series.UNRECOVERED_WITHIN_CAP, series.LIVEPROBE_STRANDED])
def test_rebind_with_settled_product_failure(capped_b2_build, terminal):
    h, cli = capped_b2_build
    path = h.out / "series.json"
    state = series.read(path)
    row = state["attempts"][-1]
    target = h.out / row["directory"] / "liveprobe.json"
    result = series.read(target)
    result.update(settled=True, cleanup_error=None, outcome=terminal, invalid_reason=terminal)
    result["marks"]["cleaned"] = h.clock.time()
    publish_json(target, result)
    clock_audit.record(h.out, target, "valid", "reviewed settled receipt", reviewed(h.out, target))
    hashes = {}
    assert clock_audit.lookup(h.out, target, hashes) == "valid"
    row["clock_audit_sha256"] = hashes
    if terminal == series.LIVEPROBE_STRANDED:
        row.pop("outcome")
        row["invalid_reason"] = terminal
        state.pop("cap_invalidation")
        state["status"] = "error"
        state["blocked"] = state["columns"]["C1"]["blocked"] = f"{row['directory']}: {terminal}"
    publish_json(path, state)
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    assert "operator_cleanup" not in series.read(path)["attempts"][-1]
    cli("--column", "C1")
    assert series.read(path)["awaiting_clock_audit"] == "B2-C1d-1-attempt-3"


def test_index_existing_90_minute_receipt_on_legacy_binding(new_b2_build):
    h, cli = new_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    path = h.out / "series.json"
    state = series.read(path)
    binding = state["columns"]["C1"]["b2_build"]
    for key in ("old_runner_releases", "new_runner_releases"):
        del binding[key]
    publish_json(path, state)
    cli("--column", "C1")
    paused = series.read(path)
    target = h.out / paused["awaiting_clock_audit"] / "liveprobe.json"
    receipt = series.read(target)
    receipt["marks"].update(injection=h.clock.time() - 5400, deadline=h.clock.time())
    publish_json(target, receipt)
    paused["awaiting_receipt_sha256"] = columns.file_hash(target)
    publish_json(path, paused)
    clock_audit.record(h.out, target, "valid", "reviewed historical off", reviewed(h.out, target))
    with pytest.raises(RuntimeError, match="different run caps"):
        cli("--column", "C1")
    indexed = series.read(path)
    assert indexed["attempts"][-1]["directory"] == "B2-C1d-1-attempt-2"
    assert indexed["attempts"][-1]["run_cap_seconds"] == 5400
    assert not (h.out / "B2-C1d-2-attempt-1").exists() and h.run.call_count == 1


@pytest.mark.parametrize("stop,restore_fails", [(False, False), (True, False), (False, True)])
def test_rebind_arms_restore_before_apply(capped_b2_build, monkeypatch, stop, restore_fails):
    from .eval_settings_profile import transition, verify_state

    h, cli = capped_b2_build
    deployment = Deployment()
    monkeypatch.setattr(series, "k", deployment.kube)
    monkeypatch.setattr(h, "runtime_settings", deployment.runtime_settings, raising=False)
    monkeypatch.setattr(series, "verify_state", verify_state)
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    path = h.out / "series.json"
    cleared = series.read(path)
    profile = series.read(h.out / columns.b2_stage(1) / "profile-state.json")
    calls = []
    def change(kube, product, staged, mode):
        assert staged == profile
        assert series.read(path)["settings_restore"] == {"status": "pending", "rebind": True}
        calls.append(mode)
        if mode == "baseline" and restore_fails:
            raise RuntimeError("restore unavailable")
        transition(kube, product, staged, mode)
        if mode == "evaluation":
            if stop:
                raise KeyboardInterrupt
            h.active_paths["qa"] = h.spec["runner_releases"]["qa"]
    monkeypatch.setattr(series, "transition", change)
    with pytest.raises(KeyboardInterrupt if stop else RuntimeError):
        cli("--rebind-c1-b2")
    failed = series.read(path)
    assert calls == ["evaluation", "baseline"]
    assert failed["pending_b2_build"] == cleared["pending_b2_build"] and failed["columns"] == cleared["columns"]
    if restore_fails:
        assert failed["settings_restore"]["status"] == "pending" and failed["settings_restore"]["rebind"]
        assert deployment.loaded == profile["evaluation"]
        monkeypatch.setattr(series, "transition", transition)
        with pytest.raises(ValueError, match="rebind"):
            cli("--column", "C1")
    assert deployment.loaded == profile["baseline"]
    assert series.read(path)["settings_restore"]["verification"] == verify_state(deployment.kube, h, profile, "baseline")


def test_exhausted_off_budget_preserves_terminal_and_binding(capped_b2_build):
    h, cli = capped_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    h.failure = {"outcome": series.UNRECOVERED_WITHIN_CAP, "marks": {"injection": h.clock.now,
                 "deadline": h.clock.now + 10800, "cleaned": h.clock.now + 10800}}
    cli("--column", "C1")
    path = h.out / "series.json"
    target = h.out / series.read(path)["awaiting_clock_audit"] / "liveprobe.json"
    clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    with pytest.raises(RuntimeError, match="unrecovered_within_cap"):
        cli("--column", "C1")
    assert series.read(path)["status"] == "product_defect"
    before = path.read_bytes()
    for args in (("--clear-safety-stop", "--prepare-c1-b2-build"), ("--rebind-c1-b2",)):
        with pytest.raises(ValueError, match="attempt limit"):
            cli(*args)
        assert path.read_bytes() == before and h.run.call_count == 1


def _stage_next_b2_build(h, index, digits):
    previous = h.out / columns.b2_stage(index - 1)
    stage = h.out / columns.b2_stage(index)
    stage.mkdir()
    spec = series.read(previous / "source-spec.json")
    h.inputs = series.read(previous / "freeze.json")["inputs"]
    for role, digit in zip(preflight.SERVING_DEPLOYMENTS, digits):
        image = "sha256:" + digit * 64
        h.inputs["images"][role]["image"] = spec["images"][role]["expected_digest"] = image
    spec["smoke_proofs"] = str(stage / "phase-zero-proofs.json")
    publish_json(stage / "source-spec.json", spec)
    publish_json(stage / "freeze.json", {"inputs": h.inputs})
    profile = series.read(previous / "profile-state.json")
    profile["images"] = {role: spec["images"][role] for role in profile["images"]}
    publish_json(stage / "profile-state.json", profile)
    h.clock.now += 400
    publish_json(Path(spec["smoke_proofs"]), {"checks": dict.fromkeys(series.SMOKES, True),
                 "cleaned_at": h.clock.now, "freeze_hash": series.digest(h.inputs)})
    return spec


@pytest.mark.parametrize("fourth_audit", ["valid", "invalid"])
def test_owner_grant_after_stopped_off_rebinds_attempt_four(capped_b2_build, monkeypatch, fourth_audit):
    """The live 26.29 shape: an existing binding, off attempt 3 stopped by the operator, then one owner grant.

    With an invalid attempt-4 audit (the live 26.30 shape), --index-only indexes it and stops before attempt 5, and the
    prepared clear rebinds attempt 5 to a newer build (closing-53)."""
    h, cli = capped_b2_build
    path = h.out / "series.json"
    reason = "owner approved one more off attempt after product fix closing-52p"
    with pytest.raises(ValueError, match="requires C1 stopped|attempts remain"):
        cli("--grant-c1-b2-attempt", "--grant-reason", reason)
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    with pytest.raises(ValueError, match="requires C1 stopped|precede the prepared clear"):
        cli("--grant-c1-b2-attempt", "--grant-reason", reason)
    cli("--rebind-c1-b2")
    h.failure = {"invalid_reason": series.SAFETY_STOP}
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C1")
    state = series.read(path)
    assert (state["status"], state["awaiting_clock_audit"]) == ("safety_stop", "B2-C1d-1-attempt-3")
    # The live series-r4 row (2026-12-11): attempt 3 is already indexed, stopped, and not yet audited.
    row = state["attempts"][-1]
    assert (row["directory"], row["valid"], row["status"], row["invalid_reason"], row["run_cap_seconds"]) == (
        "B2-C1d-1-attempt-3", False, "invalidation_confirmed", series.SAFETY_STOP, 10800)
    assert row["stopped_receipt_sha256"] and "clock_audit_sha256" not in row and "receipt_sha256" not in row
    target = h.out / "B2-C1d-1-attempt-3/liveprobe.json"
    clock_audit.record(h.out, target, "invalid", "operator safety stop", reviewed(h.out, target))
    _stage_next_b2_build(h, 2, "456")
    with pytest.raises(ValueError, match="too short|10-500"):
        cli("--grant-c1-b2-attempt", "--grant-reason", "short")
    with pytest.raises(ValueError, match="attempt limit"):
        cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--grant-c1-b2-attempt", "--grant-reason", reason)
    grant, = series.read(path)["b2_attempt_grants"]
    assert (grant["slot_id"], grant["after_attempt"], grant["reason"]) == ("B2-C1d-1", "B2-C1d-1-attempt-3", reason)
    granted = path.read_bytes()
    with pytest.raises(ValueError, match="already recorded"):
        cli("--grant-c1-b2-attempt", "--grant-reason", reason)
    assert path.read_bytes() == granted
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    state = series.read(path)
    assert state.get("pending_b2_build") is None and len(state["columns"]["C1"]["b2_build_history"]) == 2
    assert state["attempts"][-1]["clock_audit_sha256"] and "awaiting_clock_audit" not in state
    h.failure = {"outcome": series.UNRECOVERED_WITHIN_CAP, "marks": {"injection": h.clock.now,
                 "deadline": h.clock.now + 10800, "cleaned": h.clock.now + 10800}}
    cli("--column", "C1")
    state = series.read(path)
    assert state["awaiting_clock_audit"] == "B2-C1d-1-attempt-4"
    receipt = series.read(h.out / "B2-C1d-1-attempt-4/liveprobe.json")
    assert receipt["marks"]["deadline"] - receipt["marks"]["injection"] == 10800
    target = h.out / "B2-C1d-1-attempt-4/liveprobe.json"
    if fourth_audit == "valid":
        # No further grant: the single owner-approved extension is spent.
        clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
        with pytest.raises(RuntimeError, match="unrecovered_within_cap"):
            cli("--column", "C1")
        with pytest.raises(ValueError, match="already recorded"):
            cli("--grant-c1-b2-attempt", "--grant-reason", reason)
        with pytest.raises(ValueError, match="attempt limit"):
            cli("--clear-safety-stop", "--prepare-c1-b2-build")
        return
    clock_audit.record(h.out, target, "invalid", "clock step inside a grading window", reviewed(h.out, target))
    paused = path.read_bytes()
    with pytest.raises(ValueError, match="safety-stopped"):
        cli("--clear-safety-stop", "--prepare-c1-b2-build")
    assert path.read_bytes() == paused
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C1", "--index-only")
    state = series.read(path)
    row = state["attempts"][-1]
    assert (row["directory"], row["invalid_reason"], row["status"], row["valid"]) == (
        "B2-C1d-1-attempt-4", "clock_audit_invalid", "invalidation_confirmed", False)
    assert row["clock_audit_sha256"] and "awaiting_clock_audit" not in state
    assert (state["status"], state["blocked"], state["b2_slot_wait"]["next"]) == (
        "safety_stop", series.SAFETY_STOP, "B2-C1d-1-attempt-5")
    assert not (h.out / "B2-C1d-1-attempt-5").exists()
    with pytest.raises(ValueError, match="already recorded"):
        cli("--grant-c1-b2-attempt", "--grant-reason", reason)
    # Without a newer staged build the clear refuses and changes nothing.
    stopped = path.read_bytes()
    with pytest.raises((ValueError, FileNotFoundError)):
        cli("--clear-safety-stop", "--prepare-c1-b2-build")
    assert path.read_bytes() == stopped
    h.clock.now = series.read(target)["marks"]["cleaned"] + 60  # The new build is staged after the cap cleanup.
    _stage_next_b2_build(h, 3, "789")
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    state = series.read(path)
    assert state["pending_b2_build"] and "b2_slot_wait" not in state
    cli("--rebind-c1-b2")
    state = series.read(path)
    assert state.get("pending_b2_build") is None and len(state["columns"]["C1"]["b2_build_history"]) == 3
    assert list(state["columns"]["C1"]["b2_build"]["retained_attempts"])[-1] == "B2-C1d-1-attempt-4"
    pin = {"epoch_id": state["epoch"], "manifest_hash": state["manifest_hash"], "started_at": h.clock.now}
    h.failure = {"outcome": series.UNRECOVERED_WITHIN_CAP, "corpus_pin": pin,
                 "rag_validation": {"valid": True, "errors": []}, "marks": {"injection": h.clock.now + 900,
                 "deadline": h.clock.now + 900 + 10800, "cleaned": h.clock.now + 900 + 10800}}
    cli("--column", "C1")
    state = series.read(path)
    assert state["awaiting_clock_audit"] == "B2-C1d-1-attempt-5"
    fifth = series.read(h.out / "B2-C1d-1-attempt-5/liveprobe.json")
    assert fifth["marks"]["deadline"] - fifth["marks"]["injection"] == 10800
    # Owner rule (2026-12-11): an audited cap outcome is the arm's measured result, and the on arm follows.
    with pytest.raises(ValueError, match="10-500"):
        cli("--allow-c1-b2-measured-failure", "--grant-reason", "short")
    cli("--allow-c1-b2-measured-failure", "--grant-reason", "owner: report C1 with both arms even if off fails")
    with pytest.raises(ValueError, match="recorded once"):
        cli("--allow-c1-b2-measured-failure", "--grant-reason", "owner: report C1 with both arms even if off fails")
    target = h.out / "B2-C1d-1-attempt-5/liveprobe.json"
    clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    h.clock.now = fifth["marks"]["cleaned"] + 60
    h.failure = {"outcome": series.UNRECOVERED_WITHIN_CAP, "corpus_pin": pin,
                 "rag_validation": {"valid": True, "errors": []}, "marks": {"injection": h.clock.now + 900,
                 "deadline": h.clock.now + 900 + 10800, "cleaned": h.clock.now + 900 + 10800}}
    cli("--column", "C1")
    state = series.read(path)
    off = next(row for row in state["attempts"] if row["directory"] == "B2-C1d-1-attempt-5")
    assert (off["valid"], off["outcome"], off["measured_failure"], off["invalid_reason"]) == (
        True, series.UNRECOVERED_WITHIN_CAP, True, None)
    assert state.get("status") != "product_defect" and "cap_invalidation" not in state
    assert state["awaiting_clock_audit"] == "B2-C1d-2-attempt-1"
    on = series.read(h.out / "B2-C1d-2-attempt-1/liveprobe.json")
    assert on["rag"] == "on" and on["marks"]["deadline"] - on["marks"]["injection"] == 10800
    target = h.out / "B2-C1d-2-attempt-1/liveprobe.json"
    clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    h.clock.now = on["marks"]["cleaned"] + 60
    cli("--column", "C1")
    state = series.read(path)
    on_row = next(row for row in state["attempts"] if row["directory"] == "B2-C1d-2-attempt-1")
    assert on_row["valid"] is True and on_row["measured_failure"] is True
    assert state["columns"]["C1"]["completed"] == list(series.STEPS)


RECOVERED_GRADE = {"windows": [{"seconds": seconds, "passed": True, "observed_at": 1000 + seconds}
                               for seconds in common_grader.WINDOWS]}


@pytest.mark.parametrize("change", [
    {"activity_verification": "pending"}, {"liveprobe_grade": RECOVERED_GRADE}, {"rag_validation": None},
    {"rag_validation": {"valid": False, "errors": ["retrieval_failed"]}}, {"settled": False}, {"cleanup_error": "stuck"},
    {"invalid_reason": "clock_audit_invalid"}, {"outcome": None}, {"corpus_pin": None},
    {"corpus_pin": {"epoch_id": "epoch", "manifest_hash": "other"}}])
def test_measured_failure_rule_accepts_only_a_plain_cap_outcome(change):
    """The owner rule never turns an unverified, invalid or recovered receipt into a measured result (closing-53)."""
    receipt = {"outcome": series.UNRECOVERED_WITHIN_CAP, "invalid_reason": series.UNRECOVERED_WITHIN_CAP, "settled": True,
               "cleanup_error": None, "rag_validation": {"valid": True, "errors": []},
               "corpus_pin": {"epoch_id": "epoch", "manifest_hash": "manifest"},
               "liveprobe_grade": {"windows": [{**window, "passed": False} for window in RECOVERED_GRADE["windows"]]}}

    def allowed(row, *, rule=True, **slot):
        owner = Mock(state={"b2_measured_failure_rule": {"reason": "owner"} if rule else None,
                            "epoch": "epoch", "manifest_hash": "manifest"})
        return series.Series._measured_failure_allowed(owner, {"column": "C1", "phase": "B2", **slot}, row)
    assert allowed(receipt)
    assert not allowed({**receipt, **change})
    assert not allowed(receipt, rule=False)
    assert allowed(receipt, column="C2") and allowed(receipt, column="C3")  # closing-54: every column
    assert not allowed(receipt, column="C9") and not allowed(receipt, phase="B1")


def test_c2_b2_audit_is_opt_in_and_pauses_each_arm(tmp_path, monkeypatch):
    """Closing-54: a later column's B2 runs can pause for the clock audit exactly like C1's; without the opt-in they do not."""
    h = Harness(tmp_path)
    h.finish("C1")
    monkeypatch.setattr(series, "require_host_fence", lambda: None)
    assert h.manager.execute_column("C2") == "awaiting_f7"
    h.f7("C2")
    with pytest.raises(ValueError, match="C2 or C3"):
        series.enable_b2_audit(h.out, h.spec, "C1", "owner: audit B2 like C1 (closing-54)")
    record = series.enable_b2_audit(h.out, h.spec, "C2", "owner: audit C2 B2 like C1 (closing-54)")
    assert record["column"] == "C2"
    with pytest.raises(ValueError, match="already enabled"):
        series.enable_b2_audit(h.out, h.spec, "C2", "owner: audit C2 B2 like C1 (closing-54)")
    h.reopen()
    h.manager.execute_column("C2")
    state = series.read(h.out / "series.json")
    assert state["awaiting_clock_audit"] == "B2-C2d-1-attempt-1"
    assert not (h.out / "B2-C2d-2-attempt-1").exists()
    with pytest.raises(ValueError, match="already enabled|already started"):
        series.enable_b2_audit(h.out, h.spec, "C2", "owner: audit C2 B2 like C1 again")
    target = h.out / "B2-C2d-1-attempt-1/liveprobe.json"
    clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    h.reopen()
    h.manager.execute_column("C2")
    state = series.read(h.out / "series.json")
    off, = [row for row in state["attempts"] if row["slot_id"] == "B2-C2d-1"]
    assert off["valid"] is True and off["clock_audit_sha256"]
    assert state["awaiting_clock_audit"] == "B2-C2d-2-attempt-1"
    target = h.out / "B2-C2d-2-attempt-1/liveprobe.json"
    clock_audit.record(h.out, target, "valid", "reviewed", reviewed(h.out, target))
    h.reopen()
    h.manager.execute_column("C2")
    state = series.read(h.out / "series.json")
    assert state["columns"]["C2"]["completed"] == list(STEPS)
    on, = [row for row in state["attempts"] if row["slot_id"] == "B2-C2d-2"]
    assert on["valid"] is True and on["clock_audit_sha256"]
    assert any(key.startswith("clock-audit/") for key in state["columns"]["C2"]["evidence_sha256"])
    # C3 was not opted in: its B2 runs without pausing.
    h.finish("C3")
    state = series.read(h.out / "series.json")
    assert state["columns"]["C3"]["completed"] == list(STEPS) and "awaiting_clock_audit" not in state


def test_a_cap_outcome_is_never_reported_as_a_recovery():
    recovered = {"liveprobe_grade": RECOVERED_GRADE, "marks": {"injection": 100}}
    assert extract.classify(recovered) == "auto"
    assert extract._durations(recovered)["injection_to_graded_recovery_s"] > 0
    capped = {**recovered, "outcome": series.UNRECOVERED_WITHIN_CAP, "resolution": {"grade": RECOVERED_GRADE}}
    assert extract.classify(capped) == "unrecovered within cap"
    assert extract._durations(capped)["injection_to_graded_recovery_s"] is None
    assert extract._durations(capped)["injection_to_final_graded_recovery_s"] is None


def test_mixed_cap_completion_and_carry_refused(tmp_path):
    h = Harness(tmp_path)
    h.finish("C1")
    state = h.manager.state
    off = state["attempts"][-2]
    off["run_cap_seconds"] = 5400
    receipt_path = h.out / off["directory"] / "liveprobe.json"
    receipt = series.read(receipt_path)
    receipt["marks"]["deadline"] = receipt["marks"]["injection"] + 5400
    publish_json(receipt_path, receipt)
    state["columns"]["C1"]["evidence_sha256"][str(receipt_path.relative_to(h.out))] = columns.file_hash(receipt_path)
    h.manager.save()
    with pytest.raises(ValueError, match="different run caps"):
        columns.completed_prefix(h.out, series.effective_spec(h.spec), series.slots, series.checked_spec)
    state["columns"]["C1"]["completed"].pop()
    h.manager.save()
    with pytest.raises(RuntimeError, match="different run caps"):
        h.manager.execute_column("C1")
    assert "B2" not in state["columns"]["C1"]["completed"]


def test_staged_preflight_requires_active_runner(capped_b2_build, monkeypatch):
    h, _ = capped_b2_build
    stage = h.out / columns.b2_stage(1)
    (stage / "freeze.json").unlink()
    h.active_paths["source"] = h.spec["runner_releases"]["source"]
    registry = {case: always(case) for cases in series.CASES.values() for case in cases}
    monkeypatch.setattr(series, "load_registry", lambda _: registry)
    monkeypatch.setattr(sys, "argv", ["series", "--out", str(stage), "--spec", str(stage / "source-spec.json"),
                                      "--phase", "0", "--preflight-only"])
    with pytest.raises(RuntimeError, match="active runner releases"):
        series.main()
    assert not (stage / "freeze.json").exists()


@pytest.mark.parametrize("fault", ["waiting", "no_pid", "dead_pid", "timeout", "read_error"])
def test_on_resumes_after_transient_qa_read(capped_b2_build, monkeypatch, fault):
    h, cli = capped_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    cli("--column", "C1")
    off = h.out / "B2-C1d-1-attempt-3/liveprobe.json"
    clock_audit.record(h.out, off, "valid", "reviewed", reviewed(h.out, off))
    path = h.out / "series.json"
    binding = series.read(path)["columns"]["C1"]["b2_build"]
    on = "B2-C1d-2-attempt-1"
    original = subprocess.run
    injected = False

    def read_agent(cmd, *args, **kwargs):
        nonlocal injected
        result = original(cmd, *args, **kwargs)
        if (not injected and cmd[:2] == ["launchctl", "print"] and cmd[2].endswith(".qa-worker")
                and series.read(path)["attempts"][-1]["directory"] == off.parent.name):
            injected = True
            if fault == "timeout":
                raise subprocess.TimeoutExpired(cmd, 10)
            if fault == "read_error":
                raise subprocess.CalledProcessError(1, cmd)
            if fault == "waiting":
                result.stdout = result.stdout.replace("state = running", "state = waiting")
            elif fault == "no_pid":
                result.stdout = result.stdout.replace(f"\tpid = {os.getpid()}\n", "")
            else:
                result.stdout = result.stdout.replace(f"pid = {os.getpid()}", "pid = 123456")
        return result

    real_kill = os.kill
    def check_pid(pid, sig):
        if pid == 123456:
            assert sig == 0
            raise ProcessLookupError(errno.ESRCH, "no such process")
        return real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", check_pid)
    monkeypatch.setattr(subprocess, "run", read_agent)
    with pytest.raises(series.RetryableRead, match="qa runner"):
        cli("--column", "C1")
    held = series.read(path)
    assert injected and held["status"] == "retryable_error"
    assert not held.get("blocked") and not held["columns"]["C1"].get("blocked")
    assert held["attempts"][-1]["valid"] and not (h.out / on).exists() and h.run.call_count == 1
    cli("--column", "C1")
    resumed = series.read(path)
    assert resumed["attempts"] == held["attempts"] and resumed["awaiting_clock_audit"] == on
    assert resumed["columns"]["C1"]["b2_build"] == binding and h.run.call_count == 2


def test_ops_fallback_rechecks_pending_after_rebind_releases_fence(capped_b2_build, monkeypatch):
    from evaluation.harness.fence import host_fence

    h, cli = capped_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    path = h.out / "series.json"
    assert series.read(path)["pending_b2_build"]
    with host_fence(), pytest.raises(RuntimeError, match="host fence is held"):
        cli("--restore-pending-c1-b2")
    cli("--rebind-c1-b2")
    committed = path.read_bytes()
    series.transition.reset_mock()
    series.verify_state.reset_mock()
    monkeypatch.setattr(series, "load_registry", Mock(side_effect=AssertionError))
    cli("--restore-pending-c1-b2")
    series.transition.assert_not_called()
    series.verify_state.assert_not_called()
    assert path.read_bytes() == committed


@pytest.mark.parametrize("fail_verify", [True, False])
def test_ops_fallback_holds_fence_through_baseline_readback(capped_b2_build, monkeypatch, fail_verify):
    from evaluation.harness.fence import host_fence

    h, cli = capped_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    path = h.out / "series.json"
    prepared = series.read(path)
    staged = series.read(h.out / columns.b2_stage(1) / "profile-state.json")
    calls = []
    def check(staged_profile, mode):
        assert staged_profile == staged and mode == "baseline"
        assert series.read(path)["settings_restore"] == {"status": "pending", "rebind": True}
        with pytest.raises(RuntimeError, match="host fence is held"), host_fence():
            pytest.fail("rebind acquired the fence during recovery")
        calls.append(mode)
    def verify(kube, product, profile, mode):
        check(profile, mode)
        if fail_verify:
            raise RuntimeError("serving baseline unverified")
        return {"profile": mode}
    monkeypatch.setattr(series, "transition", lambda k, p, profile, mode: check(profile, mode))
    monkeypatch.setattr(series, "verify_state", verify)
    if fail_verify:
        with pytest.raises(RuntimeError, match="serving baseline unverified"):
            cli("--restore-pending-c1-b2")
    else:
        cli("--restore-pending-c1-b2")
    after = series.read(path)
    assert calls == ["baseline", "baseline"] and after["pending_b2_build"] == prepared["pending_b2_build"]
    assert after["settings_restore"]["status"] == ("pending" if fail_verify else "verified")


@pytest.mark.parametrize("on_cap,missing_marks,invalid_reason", [
    (5400, (), None), (10800, (), None), (5400, ("deadline",), None),
    (5400, ("injection", "deadline"), None), (5400, ("deadline",), "observation_insufficient"),
    (5400, ("injection", "deadline"), "observation_insufficient"),
])
def test_row_b2_checks_existing_on_cap_before_index(tmp_path, monkeypatch, on_cap, missing_marks, invalid_reason):
    h = Harness(tmp_path)
    for phase in ("0", "A", "B1", "freeze"):
        h.manager.execute(phase)
    state = h.manager.state
    (h.out / "copy-test").mkdir()
    publish_json(h.out / "copy-test/results.json", {"settled": True, "manifest_hash": state["manifest_hash"],
                 "cleaned_at": h.clock.now, "cases": {"C1d": "eligible", "C2d": "excluded", "C3d": "excluded"}})
    for slot in list(series.slots("B2", h.spec["seed"]))[:2]:
        name = slot["slot_id"] + "-attempt-1"
        directory = h.out / name
        cap = 5400 if slot["rag"] == "off" else on_cap
        row = h.run(h.registry["C1d"], slot["rag"], directory, seed=slot["seed"], run_cap=cap)
        if slot["rag"] == "off":
            state["attempts"].append({**slot, "valid": True, "directory": name, "attempt": 1, "run_cap_seconds": 5400})
        else:
            on = directory / "liveprobe.json"
            for key in missing_marks:
                del row["marks"][key]
            if invalid_reason:
                row["invalid_reason"] = invalid_reason
        publish_json(directory / "liveprobe.json", row)
    h.manager.save()
    publish_json(h.out / "source-spec.json", h.spec)
    h.run = Mock(side_effect=AssertionError)
    cli = recovery_cli(h, monkeypatch)
    original = on.read_bytes()
    if on_cap == 5400 and not missing_marks:
        cli("--phase", "B2")
        final = series.read(h.out / "series.json")
        assert final["completed"][-1] == "B2" and final["attempts"][-1]["run_cap_seconds"] == on_cap
    else:
        with pytest.raises((ValueError, RuntimeError), match="different run caps|unverified B2 run cap"):
            cli("--phase", "B2")
        final = series.read(h.out / "series.json")
        assert final["blocked"] and final["completed"] == state["completed"] and final["attempts"] == state["attempts"]
    assert on.read_bytes() == original
    h.run.assert_not_called()


@pytest.mark.parametrize("result", ["matching", "sandbox_exec", "framework", "other_interpreter", "wrong_pid",
                                    "wrong_uid", "wrong_script", "wrong_role", "pid_query_failed",
                                    "argv_query_failed", "truncated", "zombie", "dead"])
def test_restricted_runner_pid_requires_matching_process(tmp_path, monkeypatch, result):
    import ctypes
    import struct

    pid, uid = 4567, os.getuid()
    role = "cluster" if result == "sandbox_exec" else "qa"
    version = tmp_path / "Python.framework/Versions/3.12"
    interpreter = version / "bin/python3.12"
    binary = version / "Resources/Python.app/Contents/MacOS/Python"
    for path in (interpreter, binary):
        path.parent.mkdir(parents=True)
        path.touch()
    python = tmp_path / "python"
    python.symlink_to(interpreter)
    payload = [str(python), "/release path/scripts/liveprobe-application-runner.py",
               "run", "--repo-root", "/release path", "--role", role]
    args = ["/usr/bin/sandbox-exec", "-f", "/sandbox.sb", *payload] if role == "cluster" else payload
    output = (f"\tstate = running\n\tpid = {pid}\n\tprogram = {args[0]}\n\targuments = {{\n"
              + "".join("\t\t" + arg + "\n" for arg in args) + "\t}\n")
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, output)))

    def pidinfo(reported_pid, flavor, arg, ptr, size):
        assert (reported_pid, flavor, size) == (pid, 13, 64)
        info = ctypes.cast(ptr, ctypes.POINTER(preflight._ProcBSDShortInfo)).contents
        info.pid = 123 if result == "wrong_pid" else pid
        info.uid = uid + 1 if result == "wrong_uid" else uid
        info.status = 5 if result == "zombie" else 2
        return 0 if result == "pid_query_failed" else size

    def procargs(mib, count, buffer, length, new, newlen):
        assert list(mib) == [1, 49, pid] and count == 3 and new is None
        actual = payload.copy()
        if result in ("framework", "sandbox_exec"):
            actual[0] = str(binary)
        elif result == "other_interpreter":
            actual[0] = "/bin/sh"
        elif result == "wrong_script":
            actual[1] = actual[1].replace("/release path/", "/old/")
        elif result == "wrong_role":
            actual[-1] = "source"
        raw = struct.pack("=i", len(actual)) + b"/executable\0\0" + b"\0".join(map(os.fsencode, actual))
        if result != "truncated":
            raw += b"\0extra data beyond argv\0"
        ctypes.memmove(buffer, raw, len(raw))
        ctypes.cast(length, ctypes.POINTER(ctypes.c_size_t))[0] = len(raw)
        return -1 if result == "argv_query_failed" else 0

    lib = Mock()
    lib.proc_pidinfo.side_effect = pidinfo
    lib.sysctl.side_effect = procargs
    monkeypatch.setattr(ctypes, "CDLL", Mock(return_value=lib))
    error = errno.ESRCH if result == "dead" else errno.EPERM
    kill = Mock(side_effect=OSError(error, os.strerror(error)))
    monkeypatch.setattr(os, "kill", kill)
    if result in ("matching", "sandbox_exec", "framework"):
        assert preflight._running_agent_args("service", role) == args
    else:
        with pytest.raises(series.RetryableRead, match="cannot confirm live PID"):
            preflight._running_agent_args("service", role)
    kill.assert_called_once_with(pid, 0)
    if result == "dead":
        lib.proc_pidinfo.assert_not_called()
    if result in ("dead", "zombie", "wrong_uid", "wrong_pid", "pid_query_failed"):
        lib.sysctl.assert_not_called()


@pytest.mark.parametrize("decision", ["valid", "invalid"])
def test_audited_pre_injection_on_failure_dispatches_next_on(capped_b2_build, decision):
    from dataclasses import replace
    from .remedy_contract import require_remedy_api

    h, cli = capped_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    cli("--column", "C1")
    off = h.out / "B2-C1d-1-attempt-3/liveprobe.json"
    clock_audit.record(h.out, off, "valid", "reviewed off", reviewed(h.out, off))
    target = h.out / "B2-C1d-2-attempt-1/liveprobe.json"
    unavailable = Mock()
    unavailable.cli.return_value = {}
    def run(case, rag, directory, **opts):
        if directory == target.parent:
            assert rag == "on"
            opts["product"] = unavailable
            return series.run_live(replace(case, remedy_preflight=require_remedy_api), rag, directory, **opts)
        return Harness.run(h, case, rag, directory, **opts)
    h.run.side_effect = run
    cli("--column", "C1")
    unavailable.cli.assert_called_once_with("apply-remedy", "--action", "capabilities")
    failed = series.read(target)
    assert failed["settled"] and set(failed["marks"]) == {"cleaned"}
    assert failed["invalid_reason"] == "product CLI lacks a required evaluation remedy capability"
    sha = columns.file_hash(target)
    cli("--column", "C1")
    path = h.out / "series.json"
    paused = series.read(path)
    assert paused["awaiting_clock_audit"] == target.parent.name and paused["awaiting_receipt_sha256"] == sha
    assert h.run.call_count == 2
    audit = clock_audit.record(h.out, target, decision, "reviewed failed preflight", reviewed(h.out, target))
    cli("--column", "C1")
    resumed = series.read(path)
    invalid = resumed["attempts"][-1]
    assert resumed["attempts"][:-1] == paused["attempts"] and not invalid["valid"]
    assert invalid["directory"] == target.parent.name and columns.file_hash(target) == sha
    assert invalid["invalid_reason"] == (failed["invalid_reason"] if decision == "valid" else "clock_audit_invalid")
    assert invalid["clock_audit_sha256"] == {str(audit.relative_to(h.out)): columns.file_hash(audit)}
    assert resumed["awaiting_clock_audit"] == "B2-C1d-2-attempt-2" and h.run.call_count == 3
    on = series.read(h.out / resumed["awaiting_clock_audit"] / "liveprobe.json")
    assert on["rag"] == "on" and on["marks"]["deadline"] - on["marks"]["injection"] == 10800


@pytest.fixture
def directory_pre_injection_failure(capped_b2_build, monkeypatch):
    """Run the fair runner against a local reservation and an empty fixture namespace."""
    from dataclasses import replace
    from . import fair_run, remedy_contract

    h, cli = capped_b2_build
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    cli("--column", "C1")
    off = h.out / "B2-C1d-1-attempt-3/liveprobe.json"
    clock_audit.record(h.out, off, "valid", "reviewed off", reviewed(h.out, off))

    target = h.out / "B2-C1d-2-attempt-1/liveprobe.json"
    reservations = set()
    monkeypatch.setattr(h, "evaluation_idle", lambda: not reservations)
    product = Mock()
    product.probe.side_effect = lambda script, owner, kind: {"owner": owner, "present": owner in reservations,
                                                              "incidents": []}
    def product_cli(command, flag, value, *args, **kwargs):
        if (command, flag, value) == (remedy_contract.COMMAND, "--action", "capabilities"):
            return {"version": 1, "capabilities": remedy_contract.CAPABILITIES}
        assert (command, flag) == ("settle", "--case")
        reservations.remove(value)
        return {"settled": True}
    product.cli.side_effect = product_cli
    driver = Mock(_cap_fence_started=False)
    monkeypatch.setattr(fair_run.arm, "CompoundDriver", lambda **kw: driver)
    monkeypatch.setattr(fair_run, "absence", h.absent)
    monkeypatch.setattr(fair_run.arm, "k", lambda *a, **kw: '{"items":[]}')
    monkeypatch.setattr(fair_run.arm, "cleanup", Mock())

    def fail(stage):
        def reserve(workload, resources, *, owner):
            if stage == "reservation":
                raise fair_run.arm.ReservationRefused("evaluation reservation refused")
            reservations.add(owner)
            return owner
        driver.reserve.side_effect = reserve
        def run(case, rag, directory, **opts):
            if directory != target.parent:
                return Harness.run(h, case, rag, directory, **opts)
            fixture = replace(case, reservation=lambda ns: ([], []), fixture=lambda *args: ([], []),
                              setup=Mock(side_effect=RuntimeError("fixture setup interrupted")))
            opts.update(product=product, clock=h.clock.time, sleep=h.clock.sleep)
            return series.run_live(fixture, rag, directory, **opts)
        h.run.side_effect = run
        cli("--column", "C1")
        receipt = series.read(target)
        assert receipt["run_id"] and receipt["settled"] and set(receipt["marks"]) == {"start", "cleaned"}
        assert receipt["invalid_reason"] == ("evaluation reservation refused" if stage == "reservation"
                                             else "fixture setup interrupted")
        assert not reservations and not target.with_name("fault-journal.json").exists()
        assert series.read(h.out / "series.json")["awaiting_clock_audit"] == target.parent.name
        return target
    return h, cli, fail, reservations


@pytest.mark.parametrize("stage", ["reservation", "fixture_setup"])
@pytest.mark.parametrize("decision", ["valid", "invalid"])
def test_settled_pre_injection_failure_retries_on_after_audit(directory_pre_injection_failure, stage, decision):
    h, cli, fail, _ = directory_pre_injection_failure
    target = fail(stage)
    original = target.read_bytes()
    path = h.out / "series.json"
    paused = series.read(path)
    cli("--column", "C1")
    assert series.read(path)["attempts"] == paused["attempts"] and h.run.call_count == 2
    audit = clock_audit.record(h.out, target, decision, "reviewed failed setup", reviewed(h.out, target))
    cli("--column", "C1")
    resumed = series.read(path)
    invalid = resumed["attempts"][-1]
    assert target.read_bytes() == original and resumed["attempts"][:-1] == paused["attempts"]
    assert invalid["directory"] == target.parent.name and invalid["valid"] is False
    expected = json.loads(original)["invalid_reason"] if decision == "valid" else "clock_audit_invalid"
    assert invalid["invalid_reason"] == expected
    assert invalid["clock_audit_sha256"] == {str(audit.relative_to(h.out)): columns.file_hash(audit)}
    assert resumed["awaiting_clock_audit"] == "B2-C1d-2-attempt-2" and h.run.call_count == 3
    assert h.run.call_args.kwargs["run_cap"] == 10800


@pytest.mark.parametrize("damage", ["journal", "fixture", "reservation", "unverified_idle", "run_id", "seed",
                                    "scenario", "rag", "failure_reason", "unsettled", "cleanup_error",
                                    "missing_start", "missing_cleaned", "injection_only", "deadline_only", "engine"])
def test_pre_injection_retry_requires_identity_and_cleanup(directory_pre_injection_failure, monkeypatch, damage):
    h, cli, fail, reservations = directory_pre_injection_failure
    target = fail("reservation")
    path = h.out / "series.json"
    paused = series.read(path)
    row = series.read(target)
    if damage == "journal":
        target.with_name("fault-journal.json").touch()
    elif damage == "fixture":
        h.absent.side_effect = RuntimeError("fixture present")
    elif damage == "reservation":
        reservations.add("conflicting owner")
    elif damage == "unverified_idle":
        monkeypatch.setattr(h, "evaluation_idle", Mock(side_effect=TimeoutError("idle read failed")))
    else:
        if damage == "run_id":
            row.pop("run_id")
        elif damage in ("seed", "scenario", "rag", "engine"):
            row[damage] = {"seed": -1, "scenario": "C2d", "rag": "off", "engine": {}}[damage]
        elif damage == "failure_reason":
            row.pop("invalid_reason")
        elif damage == "unsettled":
            row["settled"] = False
        elif damage == "cleanup_error":
            row["cleanup_error"] = "release unverified"
        elif damage.startswith("missing_"):
            del row["marks"][damage.removeprefix("missing_")]
        else:
            row["marks"][damage.removesuffix("_only")] = h.clock.now
        publish_json(target, row)
        paused["awaiting_receipt_sha256"] = columns.file_hash(target)
        publish_json(path, paused)
    audit = clock_audit.record(h.out, target, "valid", "reviewed setup", reviewed(h.out, target))
    with pytest.raises((ValueError, RuntimeError)):
        cli("--column", "C1")
    held = series.read(path)
    assert held["attempts"] == paused["attempts"] and audit.is_file()
    assert held["awaiting_clock_audit"] == target.parent.name
    assert not (h.out / "B2-C1d-2-attempt-2").exists() and h.run.call_count == 2
    if damage == "reservation":
        reservations.clear()
        cli("--column", "C1")
        resumed = series.read(path)
        assert resumed["awaiting_clock_audit"] == "B2-C1d-2-attempt-2"
        assert resumed["attempts"][-1]["valid"] is False and h.run.call_count == 3


@pytest.mark.parametrize("drift", [None, "image", "settings", "runner"])
def test_real_freeze_on_audited_reservation_refusal(directory_pre_injection_failure, monkeypatch, drift):
    h, cli, fail, reservations = directory_pre_injection_failure
    target = fail("reservation")
    path = h.out / "series.json"
    checkpoint = series.read(path)
    audit = clock_audit.record(h.out, target, "valid", "reviewed reservation refusal", reviewed(h.out, target))
    original = (target.read_bytes(), audit.read_bytes())
    reservations.add("conflicting owner")

    # Feed the real freeze and serving-pod verifier the staged release's observations.
    for role, pod in h.serving_pods.items():
        pod["status"]["containerStatuses"][0]["imageID"] = h.inputs["images"][role]["image"]
    api = {key: h.inputs[key] for key in ("config_hash", "settings_hash", "settings", "evaluation_profile",
                                          "general_documents", "required_sources", "prices")}
    def runtime(role, *_):
        if role == "api":
            return {**api, "idle": h.evaluation_idle(), "provider": "codex_cli", "past_analysis_enabled": True,
                    "namespaces": [series.NS]}
        assert role == "application_worker"
        return {"ready": True, "settings_digest": h.inputs["images"][role]["worker_settings"]}
    monkeypatch.setattr(h, "runtime_settings", runtime, raising=False)
    get = series.k
    def kube(*args, **kwargs):
        if args[2] == "exec":
            assert kwargs["input"] == preflight.POD_AUTH
            return ""
        return get(*args, **kwargs)
    monkeypatch.setattr(series, "k", kube)
    monkeypatch.setattr(preflight, "log_shipper_inputs", lambda: h.inputs["log_shipper"])
    h.manager.check = partial(preflight.freeze_inputs, auth=lambda: True)
    if drift == "image":
        h.serving_pods["api"]["status"]["containerStatuses"][0]["imageID"] = "sha256:" + "9" * 64
    elif drift == "settings":
        api["settings_hash"] = "8" * 64
    elif drift == "runner":
        h.active_paths["qa"] = h.spec["runner_releases"]["qa"]

    if drift:
        reason = "active runner releases" if drift == "runner" else "frozen product settings, images"
        with pytest.raises(RuntimeError, match=reason):
            cli("--column", "C1")
        held = series.read(path)
        assert held["blocked"] == held["columns"]["C1"]["blocked"]
    else:
        with pytest.raises(series.RetryableRead, match="evaluation is not idle"):
            cli("--column", "C1")
        held = series.read(path)
        assert held["status"] == "retryable_error" and "blocked" not in held
        assert held["columns"] == checkpoint["columns"]
    assert held["attempts"] == checkpoint["attempts"]
    assert held["awaiting_clock_audit"] == target.parent.name
    assert held["awaiting_receipt_sha256"] == checkpoint["awaiting_receipt_sha256"]
    assert (target.read_bytes(), audit.read_bytes()) == original
    next_on = "B2-C1d-2-attempt-2"
    assert h.run.call_count == 2 and not (h.out / next_on).exists()
    if drift is None:
        reservations.clear()
        cli("--column", "C1")
        resumed = series.read(path)
        assert resumed["awaiting_clock_audit"] == next_on and h.run.call_count == 3
        assert resumed["attempts"][:-1] == checkpoint["attempts"]
        failed = resumed["attempts"][-1]
        assert failed["directory"] == target.parent.name and failed["valid"] is False
        assert failed["clock_audit_sha256"] == {str(audit.relative_to(h.out)): columns.file_hash(audit)}
        assert (target.read_bytes(), audit.read_bytes()) == original and h.run.call_args.kwargs["run_cap"] == 10800
