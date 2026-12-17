import hashlib
import json
import sys

import pytest

from evaluation.compound import liveprobe_arm
from evaluation.harness import fence, precheck
from evaluation.harness.cases import Catalog, REPO
from evaluation.harness.runners import FaultWorker, InferenceRunner, RunResult
from evaluation.harness.scheduler import PROTOCOL_FILE, run_campaign


def authorization():
    return {"approved_by": "fixture", "protocol_sha256": hashlib.sha256((REPO / PROTOCOL_FILE).read_bytes()).hexdigest()}


class Runner(InferenceRunner):
    def __init__(self, events, settled):
        self.events, self.settled = events, settled

    def check_revision(self):
        self.events.append("revision")

    def reserve(self, workloads, resources):
        self.events.append("reserve")
        assert workloads == ["dev/inventory"]
        return "owner"

    def release(self):
        self.events.append("release")

    def run(self, arm, public_case):
        self.events.append("run")
        return RunResult(True, 0.1, {"settled": self.settled, "outcome": {
            "kind": "recovered_after_approval", "verified": True, "approval_requested": True}})


class Worker(FaultWorker):
    def __init__(self, events, health):
        self.events, self.health = events, health

    def reservation(self, case):
        return ["dev/inventory"], [{"kind": "Service", "namespace": "dev", "name": "inventory", "fields": ["/spec/selector"]}]

    def begin_case(self, case, store, owner, resources, *, runner):
        self.events.append("journal")
        self.journal = store / "fault-journal.json"
        self.journal.write_text("{}")

    def finish_case(self):
        self.journal.unlink()

    def abandon_case(self):
        self.events.append("abandon")

    def inject(self, case):
        self.events.append("inject")

    def restore_baseline(self, case):
        self.events.append("restore")
        return True, {"ok": True}

    def verify_outcome(self, case):
        return self.health


@pytest.mark.parametrize("proof", [
    {"status": "unhealthy", "original_requests": [{"status": 503}]},
    {"status": "unobserved"},
    None,
])
def test_approved_recovery_requires_independent_health_in_ledger(tmp_path, monkeypatch, proof):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    events = []
    store = tmp_path / "store"
    result = run_campaign(store, Catalog(), Runner(events, True), Worker(events, proof),
                          cost_ceiling_usd=100, dry_run=False, authorization=authorization(),
                          case_ids=["F4-01"], arm_ids=["adaptive"])
    assert not result.stopped
    done = next(row for row in map(json.loads, (store / "progress.jsonl").read_text().splitlines())
                if row["kind"] == "done")
    assert events == ["revision", "reserve", "journal", "inject", "run", "restore", "release"]
    assert done["output"]["outcome"]["verified"] is False
    assert done["output"]["runner_outcome"]["verified"] is True


@pytest.mark.parametrize("settled", [False, None])
def test_unsettled_write_retains_quarantine_journal_and_lock(tmp_path, monkeypatch, settled):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    events = []
    store = tmp_path / "store"
    result = run_campaign(store, Catalog(), Runner(events, settled), Worker(events, None),
                          cost_ceiling_usd=100, dry_run=False, authorization=authorization(),
                          case_ids=["F4-01"], arm_ids=["adaptive"])
    assert result.stopped and result.reason == "invalid_unsettled_write"
    assert events == ["revision", "reserve", "journal", "inject", "run", "abandon"]
    assert (store / "fault-journal.json").exists()
    quarantine = json.loads((store / "baseline-quarantine.json").read_text())
    assert quarantine["reason"] == "invalid_unsettled_write"
    done = next(row for row in map(json.loads, (store / "progress.jsonl").read_text().splitlines())
                if row["kind"] == "done")
    assert done["status"] == "failed" and done["output"]["settled"] is False


def test_compound_refuses_held_fence_before_revision_or_setup(tmp_path, monkeypatch, compound_images_file):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C1", "--out", str(tmp_path / "new"), "--images", str(compound_images_file)])
    monkeypatch.setattr(liveprobe_arm, "setup", lambda *args: pytest.fail("setup reached"))
    monkeypatch.setattr(liveprobe_arm.CompoundDriver, "check_revision", lambda self: pytest.fail("revision read reached"))
    with fence.host_fence():
        with pytest.raises(RuntimeError, match="host fence is held"):
            liveprobe_arm.main()


@pytest.mark.parametrize("case", ["C3", "C3b", "C3c"])
@pytest.mark.parametrize("missing", ["requests", "limits"])
def test_c3_refuses_unconfined_defaults_before_reserve(tmp_path, monkeypatch, case, missing, compound_images_file):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    out = tmp_path / "new"
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", case, "--out", str(out), "--images", str(compound_images_file)])
    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", lambda **kw: pytest.fail("driver reached"))

    def kubectl(*args):
        assert args[:3] == ("-n", "dev", "get") and args[4:] == ("-o", "json")
        container = {"name": "worker", "resources": {"limits": {"cpu": "1"}, "requests": {"cpu": "200m"}}}
        del container["resources"][missing]["cpu"]
        pod = {"metadata": {"name": "outside", "uid": "outside-uid"}, "spec": {"containers": [container]}}
        return json.dumps({"items": [pod] if args[3] == "pod" else []})

    monkeypatch.setattr(liveprobe_arm, "k", kubectl)
    with pytest.raises(RuntimeError, match=rf"namespace_defaults_not_confined: Pod/outside/worker: missing {missing}\.cpu"):
        liveprobe_arm.main()
    assert not out.exists()


def test_precheck_stops_for_c3_leftover_without_incident_result_or_journal(tmp_path):
    def kubectl(*args):
        assert args[2] == "get"
        return "limitrange/namespace-defaults" if args[3:5] == ("LimitRange", "namespace-defaults") else ""

    with pytest.raises(RuntimeError, match="legacy compound object remains"):
        precheck.precheck([tmp_path], kubectl=kubectl, check_processes=lambda: None)


def test_precheck_stops_for_legacy_restore_failure_even_after_unlock(tmp_path, monkeypatch):
    monkeypatch.setattr(precheck, "_assert_no_compound_leftovers", lambda kubectl: None)
    monkeypatch.setattr(precheck, "_legacy_fields", lambda namespace, target, kubectl: {"image": "restored"})
    (tmp_path / "runner.lock").touch()
    (tmp_path / "results.jsonl").write_text('{"case":"F4-01","baseline_restored":false}\n')
    with pytest.raises(RuntimeError, match="recorded evaluation restore failure"):
        precheck.precheck([tmp_path], kubectl=lambda *args: "", check_processes=lambda: None)


def test_precheck_holds_fence_through_upgrade_command(tmp_path, monkeypatch):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    calls = []

    def check(roots, *, settled_ledgers=()):
        calls.append("precheck")
        with pytest.raises(RuntimeError, match="host fence is held"):
            with fence.host_fence():
                pytest.fail("evaluation could enter")

    def deploy(command, **kwargs):
        calls.append("deploy")
        assert command == ["deployment-fixture"]
        assert len(kwargs["pass_fds"]) == 1
        check([])
        return type("Completed", (), {"returncode": 0})()

    deployments = iter([
        {"uid": "api", "generation": 1},
        {"uid": "api", "generation": 2},
    ])
    monkeypatch.setattr(precheck, "_api_deployment", lambda: next(deployments))
    monkeypatch.setattr(precheck, "_verify_upgrade", lambda candidate: check([]))
    monkeypatch.setattr(precheck, "precheck", check)
    monkeypatch.setattr(precheck.subprocess, "run", deploy)
    assert precheck.main(["--", "deployment-fixture"]) == 0
    assert calls == ["precheck", "deploy", "precheck", "precheck"]


def test_compound_reserves_and_journals_before_setup(tmp_path, monkeypatch, compound_images_file):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    out = tmp_path / "run"
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C1", "--out", str(out), "--images", str(compound_images_file)])
    events = []

    class Driver:
        def __init__(self, **kwargs):
            pass

        def check_revision(self):
            events.append("revision")

        def reserve(self, workloads, resources):
            assert workloads == ["dev/shop-stock", "dev/shop-order"]
            assert resources
            events.append("reservation")
            return "fixture"

        def release(self):
            events.append("release")

        def close(self):
            pass

    def setup(*args, **kwargs):
        events.append("setup")
        raise RuntimeError("stop after observing safety checks")

    def check_baseline(resources):
        journal = out / "fault-journal.json"
        if "reservation" in events:
            assert json.loads(journal.read_text())["state"] == "unrestored"
        else:
            assert not journal.exists()
        events.append("check baseline")

    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", Driver)
    monkeypatch.setattr(liveprobe_arm, "_require_absent", check_baseline)
    monkeypatch.setattr(liveprobe_arm, "setup", setup)
    monkeypatch.setattr(liveprobe_arm, "cleanup", lambda *args: events.append("cleanup"))
    with pytest.raises(RuntimeError, match="stop after observing"):
        liveprobe_arm.main()
    assert events == ["revision", "check baseline", "reservation", "check baseline", "setup", "cleanup",
                      "check baseline", "release"]
