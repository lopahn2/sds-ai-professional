"""Closing-56: the B2 build change (prepared clear, rebind, attempt grant) for C2 and C3, not only C1.

The fixture reproduces the live C2 shape of 2026-12-13 in scratch: C1 complete, C2 through an eligible F7 with audited
B2 runs and the measured-failure rule, off attempt 1 refused before the incident (clock audit valid), off attempt 2
stopped by the operator and still awaiting its clock audit, the baseline restored and verified."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from . import clock_audit, columns, extract, series
from .artifacts import publish_json
from .columns import STEPS
from .test_column_series import Harness, recovery_cli, reviewed
from .test_fair_harness import always


ROLES = ("api", "application_api", "application_worker", "dashboard")
REFUSED = "evaluation reservation refused"


def _audit(h, name, decision="valid"):
    target = h.out / name / "liveprobe.json"
    return clock_audit.record(h.out, target, decision, "reviewed clock", reviewed(h.out, target))


@pytest.fixture
def c2_stopped(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.spec.update(images={role: {"namespace": "liveprobe-system", "selector": "app=" + role, "container": role}
                          for role in ROLES},
                  runner_releases={"source": "/runners/rr/source.py"},
                  evaluation_settings_baseline={"evaluation_config_hash": "c" * 64})
    h.inputs.update(images={role: {"image": "sha256:" + "1" * 64, "worker_settings": "w" if role == "application_worker"
                                   else None} for role in ROLES},
                    runner_releases={"source": {"path": "/runners/rr/source.py", "sha256": "r" * 64}})
    h.evaluation_idle = lambda: True
    monkeypatch.setattr(series, "require_host_fence", lambda: None)
    h.runners = Mock()
    monkeypatch.setattr(series, "active_runner_releases", h.runners)
    h.reopen()
    publish_json(h.out / "profile-state.json", {"images": {role: h.spec["images"][role] for role in series.RUNTIME_ROLES},
                                                "evaluation_settings_baseline": h.spec["evaluation_settings_baseline"]})
    h.finish("C1")
    assert h.manager.execute_column("C2") == "awaiting_f7"
    h.f7("C2")
    series.enable_b2_audit(h.out, h.spec, "C2", "owner: audit both C2 B2 arms as in C1 (closing-54)")
    series.allow_c1_b2_measured_failure(h.out, h.spec, "owner 2026-12-11: an audited off cap is a measured failure")
    h.manager = Mock(check=lambda *a, **kw: h.inputs)
    cli = recovery_cli(h, monkeypatch)
    # Off attempt 1 is refused before any incident: no product run to invalidate.
    h.failure = {"invalid_reason": REFUSED, "engine": {}}
    assert cli("--column", "C2") is None
    state = series.read(h.out / "series.json")
    assert state["awaiting_clock_audit"] == "B2-C2d-1-attempt-1"
    _audit(h, "B2-C2d-1-attempt-1")
    h.failure = {"invalid_reason": series.SAFETY_STOP}
    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        cli("--column", "C2")
    state = series.read(h.out / "series.json")
    first, second = state["attempts"][-2:]
    assert (first["directory"], first["valid"], first["invalid_reason"]) == ("B2-C2d-1-attempt-1", False, REFUSED)
    assert "status" not in first and first["clock_audit_sha256"]
    assert (second["directory"], second["status"], second["invalid_reason"]) == (
        "B2-C2d-1-attempt-2", "invalidation_confirmed", series.SAFETY_STOP)
    assert second["stopped_receipt_sha256"] and "clock_audit_sha256" not in second
    assert (state["status"], state["blocked"], state["awaiting_clock_audit"]) == (
        "safety_stop", series.SAFETY_STOP, "B2-C2d-1-attempt-2")
    assert state["settings_restore"]["status"] == "verified" and state["columns"]["C2"].get("revision", 1) == 1
    h.old_build = state["columns"]["C2"]["build"]
    h.events.clear()
    h.run = Mock(wraps=h.run)
    return h, cli


def _stage(h, column="C2", index=0, digit="2", **changes):
    """Stage the fixed build the way ops does (closing-48): spec, freeze, profile state and the new smoke proof."""
    stage = h.out / columns.b2_stage(index, column)
    stage.mkdir()
    spec = series.read(h.out / "source-spec.json")
    inputs = json.loads(json.dumps(h.inputs))
    for role in ("api", "application_api", "application_worker"):
        inputs["images"][role]["image"] = spec["images"][role]["expected_digest"] = "sha256:" + digit * 64
        spec["images"][role]["expected_tag"] = f"liveprobe:fixed-{role}"
    spec["smoke_proofs"] = str(stage / "phase-zero-proofs.json")
    inputs.update(changes)
    publish_json(stage / "source-spec.json", spec)
    publish_json(stage / "freeze.json", {"inputs": inputs, "phase_zero": {"test": True}})
    publish_json(stage / "profile-state.json", {"images": {role: spec["images"][role] for role in series.RUNTIME_ROLES},
                                                "evaluation_settings_baseline": spec["evaluation_settings_baseline"]})
    h.clock.now += 60
    publish_json(Path(spec["smoke_proofs"]), {"checks": dict.fromkeys(series.SMOKES, True), "cleaned_at": h.clock.now,
                                              "freeze_hash": series.digest(inputs)})
    h.inputs = inputs  # Ops deployed the build: the live freeze now reads the new images.
    return stage


def _run_valid_arm(h, cli, name):
    cli("--column", "C2")
    state = series.read(h.out / "series.json")
    assert state["awaiting_clock_audit"] == name
    receipt = series.read(h.out / name / "liveprobe.json")
    assert receipt["marks"]["deadline"] - receipt["marks"]["injection"] == series.B2_RUN_CAP_SECONDS
    _audit(h, name)


@pytest.mark.parametrize("third", ["valid", "stopped"])
def test_c2_b2_continues_on_new_build_through_completion(c2_stopped, monkeypatch, third):
    h, cli = c2_stopped
    path = h.out / "series.json"
    reason = "owner 2026-12-13: one more C2 B2 off attempt on the fixed 26.32 build"
    with pytest.raises(ValueError, match="attempts remain"):
        cli("--grant-b2-attempt", "--grant-reason", reason)
    _audit(h, "B2-C2d-1-attempt-2", "invalid")
    stage = _stage(h)
    cli("--clear-safety-stop", "--prepare-b2-build")
    cleared = series.read(path)
    assert cleared["pending_b2_build"] and "awaiting_clock_audit" not in cleared and "blocked" not in cleared
    assert cleared["attempts"][-1]["clock_audit_sha256"] and cleared["audit"][-1]["stopped_attempt"] == "B2-C2d-1-attempt-2"
    with pytest.raises(ValueError, match="rebind-b2 before continuing C2"):
        cli("--column", "C2")
    with pytest.raises(ValueError, match="requires C2 stopped|precede the prepared clear"):
        cli("--grant-b2-attempt", "--grant-reason", reason)
    cli("--rebind-b2")
    rebound = series.read(path)
    binding = rebound["columns"]["C2"]["b2_build"]
    assert binding["old_build"] == h.old_build and binding["new_build"] == h.inputs["images"]
    assert binding["files"] == columns.b2_build_files(h.out, 0, "C2") and all(
        name.startswith("b2-build-C2/") for name in binding["files"])
    assert list(binding["retained_attempts"]) == ["B2-C2d-1-attempt-1", "B2-C2d-1-attempt-2"]
    assert rebound.get("pending_b2_build") is None and "settings_restore" not in rebound
    assert rebound["attempts"] == cleared["attempts"]
    assert not h.run.called
    if third == "stopped":
        h.failure = {"invalid_reason": series.SAFETY_STOP}
        with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
            cli("--column", "C2")
        stopped = series.read(path)
        assert stopped["attempts"][-1]["directory"] == "B2-C2d-1-attempt-3"
        assert stopped["attempts"][-1]["build"] == binding["new_build"]
        _audit(h, "B2-C2d-1-attempt-3", "valid")
        with pytest.raises(ValueError, match="10-500"):
            cli("--grant-b2-attempt", "--grant-reason", "short")
        cli("--grant-b2-attempt", "--grant-reason", reason)
        grant, = series.read(path)["b2_attempt_grants"]
        assert (grant["slot_id"], grant["after_attempt"]) == ("B2-C2d-1", "B2-C2d-1-attempt-3")
        with pytest.raises(ValueError, match="already recorded"):
            cli("--grant-b2-attempt", "--grant-reason", reason)
        cli("--clear-safety-stop")
        off = "B2-C2d-1-attempt-4"
    else:
        off = "B2-C2d-1-attempt-3"
    _run_valid_arm(h, cli, off)
    _run_valid_arm(h, cli, "B2-C2d-2-attempt-1")
    cli("--column", "C2")
    done = series.read(path)
    entry = done["columns"]["C2"]
    assert entry["completed"] == list(STEPS) and entry["b2_build"] == binding
    b2 = [row for row in done["attempts"] if row["phase"] == "B2" and row["column"] == "C2"]
    builds = [row["build"] == binding["new_build"] for row in b2]
    assert builds == [False, False] + [True] * (len(b2) - 2)
    assert all(row["runner_releases"] == binding["new_runner_releases"] for row in b2[2:])
    assert [(row["directory"], row["valid"]) for row in b2[-2:]] == [(off, True), ("B2-C2d-2-attempt-1", True)]
    for name, digest in binding["files"].items():
        assert entry["evidence_sha256"][name] == digest
    assert all(r["build"] == binding["new_build"] for r in b2[-2:])
    h.runners.assert_called_with(h.inputs["runner_releases"])
    # The report keeps each attempt's own build across the change.
    extract._column_report(h.out, done)
    report = series.read(h.out / "metrics.json")
    runs = {r["directory"]: r["build"] for r in report["runs"] if r.get("phase") == "B2" and r.get("column") == "C2"}
    assert runs["B2-C2d-1-attempt-1"] == h.old_build and runs[off] == runs["B2-C2d-2-attempt-1"] == binding["new_build"]
    # C3 continues on the new build only in a fresh directory that carries C1 and C2.
    with pytest.raises(ValueError, match="fresh directory"):
        cli("--column", "C3")
    prefix = columns.completed_prefix(h.out, series.effective_spec(series.read(stage / "source-spec.json")),
                                      series.slots, series.checked_spec)
    assert prefix["C2"]["b2_build"] == binding and prefix["C2"]["source_dir"] == str(h.out.resolve())
    damaged = series.read(path)
    damaged["attempts"][-1]["build"] = h.old_build
    publish_json(path, damaged)
    with pytest.raises(ValueError, match="build binding"):
        columns.completed_prefix(h.out, series.effective_spec(h.spec), series.slots, series.checked_spec)


def _refused(h, cli, args, match):
    path = h.out / "series.json"
    before = path.read_bytes()
    with pytest.raises((ValueError, RuntimeError, OSError), match=match):
        cli(*args)
    assert path.read_bytes() == before and not h.run.called


BOUNDARY = "active, audited C2 B2 boundary"
FREEZE = "non-image freeze inputs differ"


@pytest.mark.parametrize("defect,match", [
    ("pending_audit", "clock decision differs"), ("valid_prior", "only invalid prior off"),
    ("measured_prior", "only invalid prior off"), ("inactive_c1", "settled invalid safety-stop"),
    ("inactive_c3", "settled invalid safety-stop"), ("f7_excluded", BOUNDARY), ("not_audited", BOUNDARY),
    ("no_stage", "b2-build-C2/source-spec.json"), ("non_image_freeze", FREEZE),
    ("retargeted_spec", "C2 B2 image targets differ"), ("unchanged_images", FREEZE), ("f7_bytes", "C2 F7 evidence differs"),
    ("later_column", BOUNDARY)])
def test_c2_prepared_clear_fails_closed(c2_stopped, defect, match):
    h, cli = c2_stopped
    path = h.out / "series.json"
    if defect != "pending_audit":
        _audit(h, "B2-C2d-1-attempt-2", "invalid")
    if defect != "no_stage":
        stage = _stage(h, prices={"changed": 1} if defect == "non_image_freeze" else {})
    state = series.read(path)
    entry = state["columns"]["C2"]
    if defect == "valid_prior":
        state["attempts"][-2]["valid"] = True
    elif defect == "measured_prior":
        state["attempts"][-2].update(valid=True, measured_failure=True, outcome=series.UNRECOVERED_WITHIN_CAP)
    elif defect == "inactive_c1":
        state["active_column"] = "C1"
        state["columns"]["C1"]["blocked"] = series.SAFETY_STOP
    elif defect == "inactive_c3":
        state["active_column"] = "C3"
        state["columns"]["C3"] = {"completed": [], "blocked": series.SAFETY_STOP}
    elif defect == "later_column":
        state["columns"]["C3"] = {"completed": []}
    elif defect == "f7_excluded":
        entry["copy_verdict"] = "excluded"
    elif defect == "not_audited":
        state["b2_audit_columns"] = []
    elif defect == "retargeted_spec":
        spec = series.read(stage / "source-spec.json")
        spec["images"]["api"]["selector"] += "-decoy"
        publish_json(stage / "source-spec.json", spec)
    elif defect == "unchanged_images":
        freeze = series.read(stage / "freeze.json")
        freeze["inputs"]["images"] = h.old_build
        publish_json(stage / "freeze.json", freeze)
    elif defect == "f7_bytes":
        summary = h.out / "copy-test-C2/results.json"
        summary.write_bytes(summary.read_bytes() + b" ")
    publish_json(path, state)
    _refused(h, cli, ("--clear-safety-stop", "--prepare-b2-build"), match)
    assert "pending_b2_build" not in series.read(path)


def test_c2_rebind_requires_prepared_clear_and_rechecks(c2_stopped):
    h, cli = c2_stopped
    path = h.out / "series.json"
    _audit(h, "B2-C2d-1-attempt-2", "invalid")
    stage = _stage(h)
    _refused(h, cli, ("--rebind-b2",), "explicit prepared clear")
    cli("--clear-safety-stop", "--prepare-b2-build")
    # A profile or proof changed after the clear is refused and the staged baseline restored.
    profile = series.read(stage / "profile-state.json")
    profile["evaluation_settings_baseline"] = {"evaluation_config_hash": "d" * 64}
    original = (stage / "profile-state.json").read_bytes()
    publish_json(stage / "profile-state.json", profile)
    with pytest.raises(ValueError, match="staged settings profile changed"):
        cli("--rebind-b2")
    (stage / "profile-state.json").write_bytes(original)
    state = series.read(path)
    state["attempts"][-2]["valid"] = True
    publish_json(path, state)
    with pytest.raises(ValueError, match="only invalid prior off attempts"):
        cli("--rebind-b2")
    refused = series.read(path)
    assert refused["settings_restore"]["status"] == "verified" and refused["pending_b2_build"]
    assert "b2_build" not in refused["columns"]["C2"] and not h.run.called


def test_c2_old_flag_names_remain_aliases(c2_stopped):
    h, cli = c2_stopped
    _audit(h, "B2-C2d-1-attempt-2", "valid")
    _stage(h)
    cli("--clear-safety-stop", "--prepare-c1-b2-build")
    cli("--rebind-c1-b2")
    assert series.read(h.out / "series.json")["columns"]["C2"]["b2_build"]["files"] == columns.b2_build_files(h.out, 0, "C2")


def test_stage_names_keep_c1_and_add_later_columns():
    assert columns.B2_BUILD_DIR == columns.b2_stage(0) == columns.b2_stage(0, "C1") == "b2-build-C1"
    assert columns.b2_stage(3) == "b2-build-C1-4"
    assert columns.b2_stage(0, "C2") == "b2-build-C2" and columns.b2_stage(1, "C3") == "b2-build-C3-2"
    assert series.b2_off_slot("C2") == "B2-C2d-1"

