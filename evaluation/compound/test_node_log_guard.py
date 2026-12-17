"""Offline lifecycle checks for the series and F7 node log guard."""

from functools import partial
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from . import copytest, node_log_guard, series
from .artifacts import write_json


RESTART = {"time": "2026-12-03T01:30:00Z", "node": "worker", "file": "docker.log",
           "age_seconds": 900, "gap_start": "2026-12-03T01:15:00Z", "gap_end": None}


def test_series_polls_during_slot_and_joins_running_check(tmp_path, caplog):
    calls = []
    polling = Event()

    def check(*, restarts, stop):
        calls.append(current_thread())
        if len(calls) == 1:
            restarts.append(dict(RESTART))
        else:
            polling.set()
            if not stop.wait(3):
                raise RuntimeError("slot failed to stop its guard")
            raise OSError("Loki read failed")

    def run(_, __, path, **_options):
        assert calls[0] is current_thread()
        assert not path.exists()
        staged = path.with_name(f"{path.name}.{node_log_guard.ARTIFACT}")
        assert series.read(staged)["node_store_gap"] == [RESTART]
        path.mkdir()
        assert polling.wait(3)
        return {"settled": True, "marks": {"cleaned": 10}}

    slot = next(series.slots("A", 0))
    case = SimpleNamespace(name=slot["scenario"])
    manager = series.Series({}, tmp_path, {case.name: case}, Mock(), run=run, check=lambda *_: {},
                            absent=Mock(), node_logs=partial(node_log_guard.node_log_guard, check=check, interval=0.05))
    write_json(manager.freeze_file, {"inputs": {}})

    manager._run_slot(slot)

    attempt, = manager.state["attempts"]
    assert attempt["valid"]
    path = tmp_path / attempt["directory"]
    report = series.read(path / node_log_guard.ARTIFACT)
    assert report["node_store_gap"] == [RESTART]
    assert [error["error"] for error in report["errors"]] == ["Loki read failed"]
    assert "Loki read failed" in caplog.text
    assert len(calls) == 2 and not calls[-1].is_alive()
    assert not path.with_name(f"{path.name}.{node_log_guard.ARTIFACT}").exists()


def test_series_rechecks_before_retry_and_next_slot(tmp_path):
    calls, stops = [], []

    def check(*, restarts, stop):
        assert not stops or stops[-1].is_set()
        stops.append(stop)
        calls.append("fresh")

    def run(case, _, path, **_options):
        assert calls[-1] == "fresh"
        path.mkdir()
        calls.append(case.name)
        return {"settled": True, "marks": {"cleaned": 10},
                "invalid_reason": "retry" if len(stops) == 1 else None}

    slots = list(series.slots("A", 0))[:2]
    cases = {slot["scenario"]: SimpleNamespace(name=slot["scenario"]) for slot in slots}
    manager = series.Series({}, tmp_path, cases, Mock(), run=run, check=lambda *_: {}, absent=Mock(),
                            clock=lambda: 10 + series.GAP, node_logs=partial(node_log_guard.node_log_guard, check=check))
    write_json(manager.freeze_file, {"inputs": {}})
    for slot in slots:
        manager._run_slot(slot)

    assert calls == ["fresh", slots[0]["scenario"], "fresh", slots[0]["scenario"], "fresh", slots[1]["scenario"]]
    assert all(stop.is_set() for stop in stops)
    for attempt in manager.state["attempts"]:
        report = series.read(tmp_path / attempt["directory"] / node_log_guard.ARTIFACT)
        assert report == {"node_store_gap": [], "errors": []}


def test_copy_trials_check_before_fixture_and_stop_on_cleanup_error(tmp_path, monkeypatch):
    starts = []
    background = []
    polling = [Event(), Event()]

    def check(*, restarts, stop):
        if current_thread() is main:
            assert not starts or starts[-1].is_set()
            starts.append(stop)
        elif not polling[len(starts) - 1].is_set():
            restarts.append(dict(RESTART))
            background.append(current_thread())
            polling[len(starts) - 1].set()

    def fixture(*_):
        assert len(starts) == fixture_calls.call_count
        return SimpleNamespace(run_id="fixture")

    main = current_thread()
    fixture_calls = Mock(side_effect=fixture)
    monkeypatch.setattr(copytest, "trial_specs", lambda *_: [{"kind": "union", "receipts": []}] * 2)
    monkeypatch.setattr(copytest.fair_run, "absence", Mock())
    monkeypatch.setattr(copytest.fair_run, "_fault", lambda *_: polling[len(starts) - 1].wait(3))
    monkeypatch.setattr(copytest.fair_run, "_clean_fixture", Mock(side_effect=[None, RuntimeError("cleanup failed")]))
    monkeypatch.setattr(copytest.common_grader, "settle", Mock(return_value={"at": 10}))
    monkeypatch.setattr(copytest.common_grader, "grade", Mock(return_value={"windows": [
        {"seconds": seconds, "passed": True} for seconds in copytest.common_grader.WINDOWS]}))
    monkeypatch.setattr(copytest, "wait_gap", Mock())
    out = tmp_path / "copy"
    runner = copytest.CopyTest(out, fixture=fixture_calls,
                               node_logs=partial(node_log_guard.node_log_guard, check=check, interval=0.02))

    with pytest.raises(RuntimeError, match="cleanup failed"):
        runner.run([SimpleNamespace(name="C1d")], [], [], manifest_hash="fake", cleaned_at=None, seed=1,
                   observe=0, timeout=60)

    assert len(starts) == len(background) == 2
    assert all(stop.is_set() for stop in starts) and all(not worker.is_alive() for worker in background)
    results = series.read(out / "results.json")
    assert not results["settled"]
    for trial in results["trials"]:
        assert trial["node_store_gap"] == [RESTART]
        path = out / f"C1d-{trial['trial']:03d}" / node_log_guard.ARTIFACT
        assert series.read(path)["node_store_gap"] == [RESTART]


def test_controls_use_the_same_precheck(tmp_path):
    checked = Event()
    stops = []

    def check(*, restarts, stop):
        assert not checked.is_set()
        stops.append(stop)
        checked.set()

    def run(case, _, path, **options):
        assert checked.is_set() and options["control"] is True
        checked.clear()
        path.mkdir()
        return {"settled": True, "marks": {"cleaned": 10}, "positive_control": {"grade": {"verified": True}}}

    cases = {name: SimpleNamespace(name=name) for name in series.CASES["B2"]}
    manager = series.Series({}, tmp_path, cases, Mock(), run=run, check=lambda *_: {},
                            clock=lambda: 10 + series.GAP, node_logs=partial(node_log_guard.node_log_guard, check=check))
    write_json(manager.freeze_file, {"inputs": {}})

    manager._controls()

    assert len(stops) == len(cases) and all(stop.is_set() for stop in stops)
    assert all((tmp_path / f"control-{case}" / node_log_guard.ARTIFACT).exists() for case in cases)


def test_precheck_preserves_staged_restart_evidence_when_retried(tmp_path):
    path = tmp_path / "control-C1d"
    staged = node_log_guard.staged_artifact(path)

    def stale(*, restarts, stop):
        restarts.append(dict(RESTART))

    with pytest.raises(RuntimeError, match="runner preparation failed"):
        with node_log_guard.node_log_guard(path, check=stale):
            raise RuntimeError("runner preparation failed")
    assert series.read(staged)["node_store_gap"] == [RESTART]

    with node_log_guard.node_log_guard(path, check=lambda **_: None):
        path.mkdir()

    assert series.read(path / node_log_guard.ARTIFACT)["node_store_gap"] == [RESTART]
    assert not staged.exists()
