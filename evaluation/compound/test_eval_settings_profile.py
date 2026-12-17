"""Exercise profile changes without mutating a cluster."""

from contextlib import nullcontext
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
import signal
import sys
from unittest.mock import Mock

import pytest
import yaml

from evaluation.harness.fence import host_fence
from liveprobe.app.config import AppConfig, current_lineup

from . import copytest, eval_settings_profile as profile, fair_run, series
from .artifacts import write_json
from .copy_namespace import COPY_NAMESPACE
from .test_fair_harness import Clock, always


CONFIGMAP_NAME = "liveprobe-config-fair26-28826b2"
CORE_API = "liveprobe-api"
APPLICATION_WORKER = "liveprobe-application-model-worker"
APPLICATION_API = "liveprobe-application-api"


class Deployment:
    def __init__(self):
        self.raw = "# Exact original YAML must be restored.\nautonomy: {max_loops: 4, max_minutes: 50}\n"
        self.config = self.raw
        self.loaded = self.raw
        self.worker = "a" * 64
        self.fail_rollout = False
        self.api_unavailable = False
        self.idle = True
        self.commands = []
        self.containers = {CORE_API: "api", APPLICATION_WORKER: "model-worker", APPLICATION_API: "api"}
        self.config_sources = {name: {"name": CONFIGMAP_NAME} for name in self.containers}
        self.config_mounts = {name: {"name": "config", "mountPath": "/etc/liveprobe"} for name in self.containers}
        self.targets = {
            "api": {"namespace": "liveprobe-system", "selector": "app=liveprobe-api", "container": "api"},
            "application_worker": {"namespace": "liveprobe-system", "selector": "app=model", "container": "model-worker"},
        }

    def kube(self, *args, input=None, **kwargs):
        self.commands.append(args[2:])
        command = args[2:4]
        if command == ("get", "deployment"):
            assert args[:2] == ("-n", "liveprobe-system")
            name = args[4]
            mounts = [{"name": "application", "mountPath": "/etc/application"}]
            if name in self.config_mounts:
                mounts.append(self.config_mounts[name])
            spec = {
                "containers": [
                    {"name": "sidecar", "volumeMounts": [{"name": "application", "mountPath": "/etc/liveprobe"}]},
                    {"name": self.containers[name], "volumeMounts": mounts},
                ],
                "volumes": [
                    {"name": "application", "configMap": {"name": "liveprobe-application-config"}},
                    {"name": "config", "configMap": self.config_sources[name]},
                ],
            }
            return json.dumps({"spec": {"template": {"spec": spec}}})
        if command == ("get", "configmap"):
            assert args[4] == CONFIGMAP_NAME
            return json.dumps({"metadata": {"uid": "config-uid"}, "data": {"config.yaml": self.config}})
        if command == ("get", "pods"):
            name = "api" if args[5] == "app=liveprobe-api" else "model-worker"
            return json.dumps({"items": [{"metadata": {"name": name}, "status": {"containerStatuses": [
                {"name": name, "ready": True, "imageID": "repo@sha256:" + "f" * 64},
            ]}}]})
        if command == ("patch", "configmap"):
            assert args[4] == CONFIGMAP_NAME
            tests = json.loads(input)
            assert tests == [{"op": "test", "path": "/metadata/uid", "value": "config-uid"},
                             {"op": "test", "path": "/data/config.yaml", "value": self.config},
                             {"op": "replace", "path": "/data/config.yaml", "value": tests[-1]["value"]}]
            self.config = tests[-1]["value"]
        elif command == ("rollout", "status"):
            if self.fail_rollout:
                raise RuntimeError("rollout interrupted")
            self.loaded = self.config
            self.api_unavailable = False
        elif command != ("rollout", "restart"):
            pytest.fail(f"unexpected kubectl command {args}")
        return ""

    def runtime_settings(self, role, _namespace, _pod, _container):
        from liveprobe.app.evaluation_settings import config_fingerprint, profile_limits

        if role == "application_worker":
            return {"ready": True, "settings_digest": self.worker}
        if self.api_unavailable:
            raise RuntimeError("API process unavailable")
        cfg = AppConfig.model_validate(current_lineup(yaml.safe_load(self.loaded)))
        return {"evaluation_profile": profile_limits(cfg), "config_hash": config_fingerprint(cfg), "idle": self.idle}

    def evaluation_idle(self):
        return self.idle


def test_capture_rejects_a_stale_running_baseline():
    deployment = Deployment()
    deployment.config = "autonomy: {max_loops: 10}\n"
    with pytest.raises(RuntimeError, match="baseline config"):
        profile.capture(deployment.kube, deployment, deployment.targets)
    assert all(args[0] == "get" for args in deployment.commands)


def test_capture_resolves_the_config_key_through_directory_and_subpath_mounts():
    deployment = Deployment()
    deployment.config_sources[APPLICATION_WORKER]["items"] = [{"key": "config.yaml", "path": "profile.yaml"}]
    deployment.config_mounts[APPLICATION_WORKER].update(mountPath="/etc/liveprobe/config.yaml", subPath="profile.yaml")
    deployment.config_sources[APPLICATION_API]["items"] = [{"key": "config.yaml", "path": "liveprobe/config.yaml"}]
    deployment.config_mounts[APPLICATION_API].update(mountPath="/etc")

    state = profile.capture(deployment.kube, deployment, deployment.targets)

    assert state["configmap_name"] == CONFIGMAP_NAME
    assert set(state["images"]) == {"api", "application_worker"}


def test_capture_rejects_differing_consumer_configmaps():
    deployment = Deployment()
    deployment.config_sources[APPLICATION_WORKER]["name"] = "different-worker-config"
    with pytest.raises(RuntimeError, match=f"{CORE_API}.*{CONFIGMAP_NAME}.*{APPLICATION_WORKER}.*different-worker-config"):
        profile.capture(deployment.kube, deployment, deployment.targets)
    assert all(args[:2] == ("get", "deployment") for args in deployment.commands)


@pytest.mark.parametrize("change", ["missing_mount", "different_key", "subpath_expr"])
def test_capture_rejects_missing_consumer_config_key(change):
    deployment = Deployment()
    if change == "missing_mount":
        del deployment.config_mounts[APPLICATION_API]
    elif change == "different_key":
        deployment.config_sources[APPLICATION_API]["items"] = [{"key": "unrelated.yaml", "path": "config.yaml"}]
    else:
        deployment.config_mounts[APPLICATION_API]["subPathExpr"] = "$(CONFIG_FILE)"
    with pytest.raises(RuntimeError, match=f"{APPLICATION_API}.*/etc/liveprobe/config.yaml"):
        profile.capture(deployment.kube, deployment, deployment.targets)
    assert all(args[:2] == ("get", "deployment") for args in deployment.commands)


@pytest.mark.parametrize("operation", ["apply", "restore", "verify"])
def test_profile_rejects_consumer_configmap_drift_before_using_the_configmap(operation):
    deployment = Deployment()
    state = profile.capture(deployment.kube, deployment, deployment.targets)
    deployment.commands.clear()
    for source in deployment.config_sources.values():
        source["name"] = "replacement-evaluation-config"
    with pytest.raises(RuntimeError, match=f"{CONFIGMAP_NAME}.*{CORE_API}.*replacement-evaluation-config"):
        if operation == "verify":
            profile.verify_state(deployment.kube, deployment, state, "baseline")
        else:
            profile.transition(deployment.kube, deployment, state, "evaluation" if operation == "apply" else "baseline")
    assert all(args[:2] == ("get", "deployment") for args in deployment.commands)


def test_transition_rechecks_configmap_mounts_after_runtime_probe():
    deployment = Deployment()
    state = profile.capture(deployment.kube, deployment, deployment.targets)
    deployment.commands.clear()
    runtime_settings = deployment.runtime_settings

    def runtime_with_drift(*args):
        deployment.config_sources[APPLICATION_WORKER]["name"] = "different-worker-config"
        return runtime_settings(*args)

    deployment.runtime_settings = runtime_with_drift
    with pytest.raises(RuntimeError, match=f"{APPLICATION_WORKER}.*different-worker-config"):
        profile.transition(deployment.kube, deployment, state, "evaluation")
    assert all(args[0] == "get" for args in deployment.commands)


def test_restore_refuses_legacy_state_without_a_pinned_configmap():
    deployment = Deployment()
    state = profile.capture(deployment.kube, deployment, deployment.targets)
    del state["configmap_name"]
    deployment.commands.clear()
    with pytest.raises(RuntimeError, match="recovery file.*ConfigMap name"):
        profile.transition(deployment.kube, deployment, state, "baseline")
    assert not deployment.commands


def test_apply_and_interrupted_restore_verify_actual_process_settings():
    deployment = Deployment()
    state = json.loads(json.dumps(profile.capture(deployment.kube, deployment, deployment.targets)))
    assert state["configmap_name"] == CONFIGMAP_NAME
    applied = profile.transition(deployment.kube, deployment, state, "evaluation")
    assert applied["evaluation_profile"]["autonomy"]["max_loops"] == 10
    assert applied == profile.verify_state(deployment.kube, deployment, state, "evaluation")
    assert deployment.config != deployment.raw
    deployment.fail_rollout = True
    with pytest.raises(RuntimeError, match="rollout interrupted"):
        profile.transition(deployment.kube, deployment, state, "baseline")
    assert deployment.config == deployment.raw
    with pytest.raises(RuntimeError, match="baseline config"):
        profile.verify_state(deployment.kube, deployment, state, "baseline")
    deployment.fail_rollout = False
    checked = profile.transition(deployment.kube, deployment, state, "baseline")
    assert checked["evaluation_profile"]["autonomy"] == {"max_loops": 4, "max_minutes": 50, "same_cause_limit": 3}
    assert checked == profile.verify_state(deployment.kube, deployment, state, "baseline")
    assert sum(command[0] == "patch" for command in deployment.commands) == 2
    assert sum(command[:2] == ("rollout", "restart") for command in deployment.commands) == 3

    deployment.config = "autonomy: {max_loops: 7}\n"
    with pytest.raises(RuntimeError, match="ConfigMap changed"):
        profile.transition(deployment.kube, deployment, state, "baseline")
    assert deployment.config == "autonomy: {max_loops: 7}\n"


def test_restore_fences_a_retained_reservation_and_repairs_unready_rollout():
    deployment = Deployment()
    state = profile.capture(deployment.kube, deployment, deployment.targets)
    profile.transition(deployment.kube, deployment, state, "evaluation")
    deployment.api_unavailable = True
    deployment.idle = False
    with pytest.raises(RuntimeError, match="retained quarantine"):
        profile.transition(deployment.kube, deployment, state, "baseline")
    assert deployment.config == state["evaluation"]
    deployment.idle = True
    restored = profile.transition(deployment.kube, deployment, state, "baseline")
    assert restored["profile"] == "baseline" and deployment.config == deployment.raw
    deployment.idle = False
    assert profile.verify_state(deployment.kube, deployment, state, "baseline") == restored


def series_with_evaluation_profile(tmp_path, monkeypatch, case_name):
    deployment = Deployment()
    saved = profile.capture(deployment.kube, deployment, deployment.targets)
    profile.transition(deployment.kube, deployment, saved, "evaluation")
    write_json(tmp_path / "profile-state.json", saved)
    spec = {"evaluation_settings_baseline": saved["evaluation_settings_baseline"], "images": saved["images"]}
    case = always(case_name)
    clock = Clock()
    deployment.cli = Mock(side_effect=lambda command, *args: (
        {"run_id": args[1], "invalid": True} if command == "mark-run" else
        {"matches": True, "manifest_hash": "manifest"}))
    absent = Mock()
    manager = series.Series(spec, tmp_path, {case.name: case}, deployment, kube=deployment.kube,
                            absent=absent, clock=clock.time, sleep=clock.sleep)
    manager.state.update(completed=["0", "A", "B1", "freeze"] if case_name.endswith("d") else ["0"],
                         manifest_hash="manifest", epoch="epoch")
    manager.save()
    monkeypatch.setattr(manager, "_guard", lambda: {})
    if case_name.endswith("d"):
        monkeypatch.setattr(manager, "_b2_cases", lambda: {case.name})
    return manager, deployment, saved, absent


@pytest.mark.parametrize("outcome", ["complete", "product_defect", "safety_stop", "error"])
def test_series_terminal_paths_restore_and_verify_running_baseline(tmp_path, monkeypatch, outcome):
    manager, deployment, saved, absent = series_with_evaluation_profile(
        tmp_path, monkeypatch, "C1d" if outcome == "complete" else "C1c")
    verify = Mock(wraps=series.verify_state)
    monkeypatch.setattr(series, "verify_state", verify)
    phase = "B2" if outcome == "complete" else "A"
    if outcome == "complete":
        monkeypatch.setattr(manager, "_run_slot", Mock())
    elif outcome == "error":
        monkeypatch.setattr(manager, "_guard", Mock(side_effect=RuntimeError("synthetic guard failure")))
    else:
        def run(case, rag, path, **kwargs):
            path.mkdir()
            row = {"scenario": case.name, "rag": rag, "run_id": "run-1", "incident_id": 1,
                   "settled": True, "marks": {"cleaned": manager.clock()},
                   "invalid_reason": "operator_safety_stop" if outcome == "safety_stop" else None}
            if outcome == "product_defect":
                row["outcome"] = "unrecovered_within_cap"
            write_json(path / "liveprobe.json", row)
            return row
        manager.run = run
    if outcome == "complete":
        manager.execute(phase)
    else:
        with pytest.raises(RuntimeError):
            manager.execute(phase)
    assert manager.state["status"] == outcome
    assert manager.state["settings_restore"]["status"] == "verified"
    assert deployment.config == saved["baseline"] and deployment.loaded == saved["baseline"]
    assert profile.verify_state(deployment.kube, deployment, saved, "baseline")["profile"] == "baseline"
    verify.assert_called_once_with(deployment.kube, deployment, saved, "baseline")
    assert absent.called


@pytest.mark.parametrize("blocked_by", ["reservation", "fixture_journal", "resource_present", "verification"])
def test_series_restore_pending_resumes_once_isolation_clears(tmp_path, monkeypatch, blocked_by):
    manager, deployment, saved, absent = series_with_evaluation_profile(tmp_path, monkeypatch, "C1d")
    monkeypatch.setattr(manager, "_run_slot", Mock())
    if blocked_by == "reservation":
        deployment.idle = False
    elif blocked_by == "fixture_journal":
        journal = tmp_path / "active" / "fault-journal.json"
        journal.parent.mkdir()
        write_json(journal, {"state": "unrestored"})
    elif blocked_by == "resource_present":
        (tmp_path / "copy-test").mkdir()
        absent.side_effect = RuntimeError("fixture still present")
    else:
        original_verify = series.verify_state
        monkeypatch.setattr(series, "verify_state", Mock(side_effect=RuntimeError("runtime mismatch")))
    with pytest.raises(RuntimeError):
        manager.execute("B2")
    assert series.read(manager.file)["settings_restore"]["status"] == "pending"
    assert deployment.config == saved["baseline" if blocked_by == "verification" else "evaluation"]
    deployment.idle = True
    if blocked_by == "fixture_journal":
        journal.unlink()
    if blocked_by == "resource_present":
        absent.side_effect = None
    if blocked_by == "verification":
        monkeypatch.setattr(series, "verify_state", original_verify)
    resumed = series.Series(manager.spec, tmp_path, manager.registry, deployment, kube=deployment.kube,
                            absent=absent, clock=manager.clock, sleep=manager.sleep)
    assert resumed.state["settings_restore"]["status"] == "verified"
    assert deployment.loaded == saved["baseline"]
    if blocked_by == "resource_present":
        assert (manager.registry["C1d"], COPY_NAMESPACE) in [call.args for call in absent.call_args_list]
    count = len(deployment.commands)
    resumed.execute("B2")
    assert len(deployment.commands) == count


def test_product_defect_restores_pending_profile_before_raising_existing_block(tmp_path, monkeypatch):
    manager, deployment, saved, absent = series_with_evaluation_profile(tmp_path, monkeypatch, "C1c")
    deployment.idle = False

    def run(case, rag, path, **kwargs):
        path.mkdir()
        row = {"scenario": case.name, "rag": rag, "run_id": "run-1", "incident_id": 1, "settled": True,
               "marks": {"cleaned": manager.clock()}, "outcome": "unrecovered_within_cap"}
        write_json(path / "liveprobe.json", row)
        return row

    manager.run = run
    with pytest.raises(RuntimeError, match="unrecovered_within_cap"):
        manager.execute("A")
    assert series.read(manager.file)["settings_restore"]["status"] == "pending"
    assert deployment.config == saved["evaluation"]
    deployment.idle = True
    with pytest.raises(RuntimeError, match="unrecovered_within_cap"):
        series.Series(manager.spec, tmp_path, manager.registry, deployment, kube=deployment.kube,
                      absent=absent, clock=manager.clock, sleep=manager.sleep)
    assert series.read(manager.file)["settings_restore"]["status"] == "verified"
    assert deployment.loaded == saved["baseline"]


def test_safety_stop_with_unsettled_run_keeps_profile_pending_until_resume(tmp_path, monkeypatch):
    manager, deployment, saved, absent = series_with_evaluation_profile(tmp_path, monkeypatch, "C1c")
    record = {}

    def run(case, rag, path, **kwargs):
        path.mkdir()
        record.update(scenario=case.name, rag=rag, run_id="run-1", incident_id=1, settled=False,
                      marks={"cleaned": manager.clock()}, invalid_reason="operator_safety_stop")
        write_json(path / "liveprobe.json", record)
        return record

    manager.run = run
    with pytest.raises(RuntimeError, match="operator_safety_stop"):
        manager.execute("A")
    state = series.read(manager.file)
    assert state["status"] == "safety_stop" and state["settings_restore"]["status"] == "pending"
    assert deployment.config == saved["evaluation"]
    record["settled"] = True
    write_json(tmp_path / state["attempts"][-1]["directory"] / "liveprobe.json", record)
    with pytest.raises(RuntimeError, match="operator_safety_stop"):
        series.Series(manager.spec, tmp_path, manager.registry, deployment, kube=deployment.kube,
                      absent=absent, clock=manager.clock, sleep=manager.sleep)
    resumed = series.read(manager.file)
    assert resumed["status"] == "safety_stop" and resumed["settings_restore"]["status"] == "verified"
    assert deployment.loaded == saved["baseline"]


def unexpected_signal(_signum, _frame):
    raise KeyboardInterrupt("unhandled test signal")


def test_fair_run_records_signal_during_cleanup(tmp_path, monkeypatch):
    driver = Mock(process=None)
    driver.reserve.side_effect = lambda *_, owner: owner
    monkeypatch.setattr(fair_run.arm, "CompoundDriver", Mock(return_value=driver))
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_fault", lambda *_: {})
    monkeypatch.setattr(fair_run, "_owned_reservation", lambda *_: {"incidents": []})
    monkeypatch.setattr(fair_run, "_clean_fixture", lambda _: signal.raise_signal(signal.SIGTERM))
    case = replace(always(), fixture=lambda _: ([], []), reservation=lambda _: (["dev/shop-stock"], []),
                   positive_control=Mock(side_effect=RuntimeError("control failed")))
    out = tmp_path / "control"
    old_handler = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, unexpected_signal)
        row = fair_run.run_live(case, "off", out, seed=1, observe=0, control=True)
    finally:
        signal.signal(signal.SIGTERM, old_handler)
    assert row["invalid_reason"] == "operator_safety_stop"
    assert row["settled"] is False
    assert (out / "fault-journal.json").exists()


@pytest.mark.parametrize("entry_point", [series, copytest], ids=["series", "f7"])
@pytest.mark.parametrize("send_signal", [True, False], ids=["sigterm", "exception"])
def test_registry_load_failure_records_restore_before_work(tmp_path, monkeypatch, entry_point, send_signal):
    is_series = entry_point is series
    manager, deployment, saved, absent = series_with_evaluation_profile(
        tmp_path, monkeypatch, "C1c" if is_series else "C1d")
    module = "closing8_test_registry"
    missing = "closing8_test_missing_dependency"
    manager.spec["scenario_modules"] = [module]
    manager.state["spec_hash"] = series.digest(manager.spec)
    manager.save()
    spec_path = tmp_path / "spec.json"
    write_json(spec_path, manager.spec)
    interrupt = "os.kill(os.getpid(), signal.SIGTERM)" if send_signal else "pass"
    (tmp_path / f"{module}.py").write_text(
        f"import os, signal\ntry:\n    {interrupt}\nfinally:\n    import {missing}\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    argv = [entry_point.__name__, "--spec", str(spec_path), "--out", str(tmp_path)]
    if is_series:
        argv += ["--phase", "A"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(entry_point, "host_fence", partial(host_fence, tmp_path / "run.fence"))
    monkeypatch.setattr(entry_point, "Product", lambda _: deployment)
    monkeypatch.setattr(entry_point, "k", deployment.kube)
    work = Mock()
    if is_series:
        monkeypatch.setattr(series.Series, "_execute_phase", work)
    else:
        monkeypatch.setattr(copytest, "_execute", work)
    monkeypatch.setattr(entry_point, "Series", partial(series.Series, absent=absent))

    with pytest.raises(ModuleNotFoundError, match=missing):
        entry_point.main()

    stopped = series.read(manager.file)
    assert stopped["status"] == ("safety_stop" if send_signal else "error")
    assert stopped["blocked"] == (series.SAFETY_STOP if send_signal else f"No module named '{missing}'")
    assert stopped["settings_restore"] == {"status": "pending"}
    assert stopped["completed"] == manager.state["completed"] and stopped["attempts"] == []
    assert deployment.loaded == saved["evaluation"]
    work.assert_not_called()

    monkeypatch.setattr(entry_point, "load_registry", lambda _: {name: always(name) for name in series.CASES["B2"]})
    with pytest.raises(RuntimeError, match=stopped["blocked"]):
        entry_point.main()

    restored = series.read(manager.file)
    assert restored["settings_restore"]["status"] == "verified"
    assert deployment.loaded == saved["baseline"]
    absent.assert_called()
    work.assert_not_called()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_series_cli_records_signal_during_gap_and_restores_before_slots(tmp_path, monkeypatch, signum):
    manager, deployment, saved, absent = series_with_evaluation_profile(tmp_path, monkeypatch, "C1c")
    manager.state["cleaned_at"] = manager.clock()
    manager.save()
    spec_path = tmp_path / "spec.json"
    write_json(spec_path, manager.spec)
    monkeypatch.setattr(sys, "argv", ["series", "--spec", str(spec_path), "--out", str(tmp_path), "--phase", "A"])
    monkeypatch.setattr(series, "load_registry", lambda _: manager.registry)
    monkeypatch.setattr(series, "host_fence", nullcontext)

    def start_series(*_, startup, **_options):
        with startup(manager._record_startup_failure):
            pass
        return manager

    monkeypatch.setattr(series, "Series", Mock(side_effect=start_series))
    manager.run = Mock()
    manager.sleep = lambda _: signal.raise_signal(signum)
    old_handler = signal.getsignal(signum)
    try:
        # Fail as an exception on the original SIGTERM path, without terminating pytest.
        signal.signal(signum, unexpected_signal)
        with pytest.raises(KeyboardInterrupt):
            series.main()
    finally:
        signal.signal(signum, old_handler)
    manager.run.assert_not_called()
    interrupted = series.read(manager.file)
    assert interrupted["status"] == "safety_stop"
    assert interrupted["blocked"] == "operator_safety_stop"
    assert interrupted["settings_restore"]["status"] == "pending"
    assert deployment.loaded == saved["evaluation"]
    with pytest.raises(RuntimeError, match="operator_safety_stop"):
        type(manager)(manager.spec, tmp_path, manager.registry, deployment, kube=deployment.kube,
                      run=manager.run, absent=absent)
    assert series.read(manager.file)["settings_restore"]["status"] == "verified"
    assert deployment.loaded == saved["baseline"]
    manager.run.assert_not_called()


@pytest.mark.parametrize("interruption", ["unsettled_write", signal.SIGTERM, signal.SIGINT])
def test_copy_cli_keeps_restore_pending_until_settlement(tmp_path, monkeypatch, interruption):
    manager, deployment, saved, absent = series_with_evaluation_profile(tmp_path, monkeypatch, "C1d")
    spec_path = tmp_path / "spec.json"
    write_json(spec_path, manager.spec)
    write_json(manager.freeze_file, {"inputs": {}})
    definitions = {name: always(name) for name in series.CASES["B2"]}
    monkeypatch.setattr(sys, "argv", ["copytest", "--spec", str(spec_path), "--out", str(tmp_path)])
    monkeypatch.setattr(copytest, "load_registry", lambda _: definitions)
    monkeypatch.setattr(copytest, "host_fence", nullcontext)
    monkeypatch.setattr(copytest, "Product", lambda _: deployment)
    monkeypatch.setattr(copytest, "Series", lambda *args, **kwargs:
                        series.Series(*args, kube=deployment.kube, absent=absent), raising=False)
    monkeypatch.setattr(copytest, "freeze_inputs", lambda *_: {})
    monkeypatch.setattr(copytest, "k", lambda *args: json.dumps(
        {"metadata": {"labels": {"app.kubernetes.io/part-of": copytest.COPY_SYSTEM}}}))
    deployment.probe = Mock(return_value=[])
    journal = tmp_path / "copy-test" / "attempt-1" / "fault-journal.json"

    def run(*args, **kwargs):
        journal.parent.mkdir()
        write_json(journal, {"state": "unrestored"})
        if interruption == "unsettled_write":
            raise copytest.UnsettledCopy("copy write outcome unverified")
        signal.raise_signal(interruption)

    monkeypatch.setattr(copytest, "CopyTest", Mock(return_value=Mock(run=run)))
    if interruption == "unsettled_write":
        with pytest.raises(copytest.UnsettledCopy):
            copytest.main()
    else:
        old_handler = signal.getsignal(interruption)
        try:
            signal.signal(interruption, unexpected_signal)
            with pytest.raises(KeyboardInterrupt):
                copytest.main()
        finally:
            signal.signal(interruption, old_handler)
    state = series.read(manager.file)
    expected = "error" if interruption == "unsettled_write" else "safety_stop"
    assert state["status"] == expected and state["blocked"]
    assert state["settings_restore"]["status"] == "pending"
    assert deployment.loaded == saved["evaluation"]
    with pytest.raises(RuntimeError, match="unsettled fault journal"):
        copytest.main()
    journal.unlink()
    with pytest.raises(RuntimeError, match="copy fixture settlement remains unconfirmed"):
        copytest.main()
    assert deployment.loaded == saved["evaluation"]
    write_json(journal.parent / "results.json", {"settled": True})
    with pytest.raises(RuntimeError, match=state["blocked"]):
        copytest.main()
    assert series.read(manager.file)["settings_restore"]["status"] == "verified"
    assert deployment.loaded == saved["baseline"]


def test_copy_cli_signal_withdrawing_timed_out_literal_preserves_journal(tmp_path, monkeypatch):
    manager, deployment, saved, absent = series_with_evaluation_profile(tmp_path, monkeypatch, "C1d")
    spec_path = tmp_path / "spec.json"
    write_json(spec_path, manager.spec)
    monkeypatch.setattr(sys, "argv", ["copytest", "--spec", str(spec_path), "--out", str(tmp_path)])
    monkeypatch.setattr(copytest, "host_fence", nullcontext)
    monkeypatch.setattr(copytest, "load_registry", lambda _: {name: always(name) for name in series.CASES["B2"]})
    monkeypatch.setattr(copytest, "Product", lambda _: deployment)
    monkeypatch.setattr(copytest, "Series", lambda *args, **kwargs:
                        series.Series(*args, kube=deployment.kube, absent=absent))
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_fault", Mock())
    cleanup = Mock()
    monkeypatch.setattr(fair_run, "_clean_fixture", cleanup)
    doc = {"doc_key": "synthetic", "incident_id": 1, "source": "past-analysis", "text": "one step"}
    monkeypatch.setattr(copytest, "trial_specs", lambda *_: [{"kind": "literal", "document": doc}])
    out = tmp_path / "copy-test" / "attempt-1"
    journal = out / "fault-journal.json"
    ready = out / "ready.json"
    clock = Clock()
    case = manager.registry["C1d"]

    def execute(*_):
        runner = copytest.CopyTest(out, clock=clock.time, sleep=clock.sleep,
                                   fixture=lambda *args: copytest.build_context(*args))
        runner.run([case], [], [], manifest_hash="manifest", cleaned_at=None, seed=1, observe=0, timeout=5)

    monkeypatch.setattr(copytest, "_execute", Mock(side_effect=execute))
    unlink = Path.unlink
    dispatch = {}

    def signal_after_withdrawal(path, *args, **kwargs):
        if path == ready:
            dispatch.update(series.read(path))
            unlink(path, *args, **kwargs)
            signal.raise_signal(signal.SIGTERM)
            return
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", signal_after_withdrawal)
    old_handler = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, unexpected_signal)
        with pytest.raises((copytest.UnsettledCopy, KeyboardInterrupt)) as stopped:
            copytest.main()
    finally:
        signal.signal(signal.SIGTERM, old_handler)

    cleanup.assert_not_called()
    assert isinstance(stopped.value, copytest.UnsettledCopy)
    literal = series.read(journal)["literal_task"]
    assert literal["settled"] is False and literal["ready_id"] == dispatch["ready_id"]
    assert literal["completion"] == dispatch["completion"] and not ready.exists()
    assert series.read(out / "results.json")["settled"] is False
    state = series.read(manager.file)
    assert state["status"] == "error" and state["blocked"]
    assert state["settings_restore"]["status"] == "pending"

    with pytest.raises(RuntimeError, match="unsettled fault journal"):
        copytest.main()
    assert series.read(manager.file)["settings_restore"]["status"] == "pending"
    assert deployment.loaded == saved["evaluation"]
    copytest._execute.assert_called_once()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("during", ["spec", "state", "digest"])
def test_copy_cli_records_startup_signal_before_restore_or_trials(tmp_path, monkeypatch, signum, during):
    manager, deployment, saved, absent = series_with_evaluation_profile(tmp_path, monkeypatch, "C1d")
    spec_path = tmp_path / "spec.json"
    write_json(spec_path, manager.spec)
    monkeypatch.setattr(sys, "argv", ["copytest", "--spec", str(spec_path), "--out", str(tmp_path)])
    monkeypatch.setattr(copytest, "load_registry", lambda _: {name: always(name) for name in series.CASES["B2"]})
    monkeypatch.setattr(copytest, "host_fence", nullcontext)
    monkeypatch.setattr(copytest, "Product", lambda _: deployment)
    monkeypatch.setattr(copytest, "Series", lambda *args, **kwargs:
                        series.Series(*args, kube=deployment.kube, absent=absent))
    execute = Mock()
    monkeypatch.setattr(copytest, "_execute", execute)
    digest = copytest.digest

    def read(path):
        if path == {"spec": spec_path, "state": manager.file}.get(during):
            signal.raise_signal(signum)
        return series.read(path)

    def digest_with_signal(spec):
        signal.raise_signal(signum)
        return digest(spec)

    with monkeypatch.context() as startup:
        startup.setattr(copytest, "read", read)
        if during == "digest":
            startup.setattr(copytest, "digest", digest_with_signal)
        old_handler = signal.getsignal(signum)
        try:
            signal.signal(signum, unexpected_signal)
            with pytest.raises(KeyboardInterrupt):
                copytest.main()
        finally:
            signal.signal(signum, old_handler)
    state = series.read(manager.file)
    assert state["status"] == "safety_stop" and state["blocked"] == "operator_safety_stop"
    assert state["settings_restore"]["status"] == "verified"
    assert state["completed"] == ["0", "A", "B1", "freeze"]
    assert deployment.loaded == saved["baseline"]
    with pytest.raises(RuntimeError, match="operator_safety_stop"):
        copytest.main()
    assert series.read(manager.file)["settings_restore"]["status"] == "verified"
    assert deployment.loaded == saved["baseline"]
    execute.assert_not_called()


def test_b2_status_read_failure_resumes_with_valid_slots_preserved(tmp_path, monkeypatch):
    manager, deployment, saved, absent = series_with_evaluation_profile(tmp_path, monkeypatch, "C1d")
    manager.registry.update({name: always(name) for name in ("C2d", "C3d")})
    for name in series.CASES["B2"]:
        directory = tmp_path / f"control-{name}"
        directory.mkdir()
        write_json(directory / "liveprobe.json", {"scenario": name, "settled": True, "marks": {"cleaned": manager.clock()}})
    monkeypatch.delattr(manager, "_b2_cases")
    manager.state["cleaned_at"] = manager.clock()
    write_json(manager.freeze_file, {"inputs": {}})
    declaration = {"manifest_hash": "manifest", "settled": True, "cleaned_at": manager.clock(),
                   "cases": {"C1d": "eligible", "C2d": "excluded", "C3d": "excluded"}}
    copy_root = tmp_path / "copy-test"
    copy_root.mkdir()
    write_json(copy_root / "results.json", declaration)
    deployment.probe = Mock(return_value=[])
    statuses = iter([True, False, True])
    recorded_slots = []
    published = []

    def cli(*args):
        assert args == ("corpus-epoch", "status")
        if not next(statuses):
            raise RuntimeError("temporary status read failure")
        return {"matches": True, "manifest_hash": "manifest"}

    def run(case, rag, path, **kwargs):
        assert deployment.loaded == saved["evaluation"]
        recorded_slots.append(path.name)
        path.mkdir()
        row = {"scenario": case.name, "rag": rag, "settled": True, "marks": {"cleaned": manager.clock()},
               "corpus_pin": {"epoch_id": "epoch", "manifest_hash": "manifest"}}
        write_json(path / "liveprobe.json", row)
        published.append(row)
        return row

    deployment.cli = cli
    manager.run = run
    with pytest.raises(RuntimeError, match="temporary status read failure"):
        manager.execute("B2")
    checkpoint = series.read(manager.file)
    assert checkpoint["status"] == "retryable_error"
    assert "blocked" not in checkpoint
    assert [row["valid"] for row in checkpoint["attempts"]] == [True]
    assert checkpoint["settings_restore"]["status"] == "verified"
    assert deployment.loaded == saved["baseline"]
    resumed = series.Series(manager.spec, tmp_path, manager.registry, deployment, kube=deployment.kube,
                            absent=absent, run=run, check=lambda *_: {}, clock=manager.clock, sleep=manager.sleep)
    resumed.execute("B2")
    assert recorded_slots == ["B2-C1d-1-attempt-1", "B2-C1d-2-attempt-1"]
    assert series.read(tmp_path / recorded_slots[0] / "liveprobe.json") == published[0]
    assert [row["rag"] for row in published] == ["off", "on"]
    assert resumed.state["status"] == "complete"
    assert deployment.loaded == saved["baseline"]


@pytest.mark.parametrize("cleaned", [False, True])
def test_f7_stop_restores_before_fence_exit(tmp_path, monkeypatch, cleaned):
    manager, deployment, saved, _ = series_with_evaluation_profile(tmp_path, monkeypatch, "C1d")
    spec_path = tmp_path / "spec.json"
    write_json(spec_path, manager.spec)
    monkeypatch.setattr(sys, "argv", ["copytest", "--spec", str(spec_path), "--out", str(tmp_path)])
    monkeypatch.setattr(copytest, "load_registry", lambda _: {name: always(name) for name in series.CASES["B2"]})
    monkeypatch.setattr(copytest, "Product", lambda _: deployment)
    monkeypatch.setattr(copytest, "Series", lambda *args, **kwargs:
                        series.Series(*args, kube=deployment.kube, absent=Mock()))
    from contextlib import contextmanager
    @contextmanager
    def fence():
        try:
            yield
        finally:
            assert deployment.loaded == saved["baseline"]
            assert series.read(manager.file)["settings_restore"]["status"] == "verified"
    monkeypatch.setattr(copytest, "host_fence", fence)
    def stop(*_):
        if cleaned:
            path = tmp_path / "copy-test/attempt-1"
            path.mkdir(parents=True)
            write_json(path / "results.json", {"trials": [{"cleaned_at": 100}], "cleaned_at": 100})
        raise fair_run.SafetyStop(series.SAFETY_STOP)
    monkeypatch.setattr(copytest, "_execute", stop)
    with pytest.raises(fair_run.SafetyStop):
        copytest.main()
