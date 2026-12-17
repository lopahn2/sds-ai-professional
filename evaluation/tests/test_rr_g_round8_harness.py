import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from evaluation.harness import fence, real
from evaluation.harness.cases import Catalog
from evaluation.harness.scheduler import run_campaign
from evaluation.tests.test_rr_g_harness import Worker, authorization


@pytest.mark.parametrize("race", ["clean", "foreign-owner", "rollout", "first-exec", "rearm"])
def test_single_harness_posts_only_to_the_original_reserved_pod(tmp_path, monkeypatch, race):
    worker = real.K8sFaultWorker()
    owner = "a" * 32
    worker.case_scope = ("F3-02", owner, [], [], SimpleNamespace(
        reservation_id=owner, verify_reservation=lambda *_: None))
    worker.reserved_baseline = [{"kind": "Deployment", "name": "inventory", "uid": "deployment-uid",
                                 "generation": 1, "fields": {}}]
    listed = []
    monkeypatch.setattr(worker, "_read_target", lambda *_: {
        "metadata": {"uid": "deployment-uid", "generation": 2 if race == "rollout" and listed else 1}})
    post_log = tmp_path / "posts"
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/sh\ncat >/dev/null\nprintf "%s\\n" "$ACTUAL_UID" >> "$POST_LOG"\n'
                    'printf \'{"operation_id":"case-owned"}\\n202\'\n')
    curl.chmod(0o700)

    def kubectl(*args):
        listed.append(args[1])
        assert args[0] == "get" and args[2:5] == ("-l", "app=inventory", "-o")
        assert ".ownerReferences" in args[-1] and ".metadata.uid" in args[-1]
        if args[1] == "replicasets":
            actual_owner = "replacement-deployment" if race == "foreign-owner" else "deployment-uid"
            return f"inventory-original\trs-original\tDeployment:{actual_owner}|inventory-new\trs-new\tDeployment:foreign-uid|"
        assert args[1] == "pods"
        return ("a-foreign\tforeign-pod-uid\tReplicaSet:rs-new\t\tRunning|"
                "inventory-pod\toriginal-pod-uid\tReplicaSet:rs-original\t\tRunning|")

    monkeypatch.setattr(worker.c, "kubectl", kubectl)
    execute = subprocess.run
    execs = []

    def exec_pod(argv, **kwargs):
        pod = argv[argv.index("exec") + 1]
        assert pod == "inventory-pod"
        shell = argv[argv.index("--") + 1:]
        assert shell[:2] == ["sh", "-c"] and shell[-3] == "POST"
        execs.append(pod)
        actual_uid = ("replacement-pod-uid" if race == "first-exec" or (race == "rearm" and len(execs) == 2)
                      else "original-pod-uid")
        mountinfo = tmp_path / "mountinfo"
        mountinfo.write_text(f"23 10 8:2 /var/lib/kubelet/pods/{actual_uid}/etc-hosts /etc/hosts rw - ext4 /dev/sda rw\n")
        shell[2] = shell[2].replace("/proc/self/mountinfo", str(mountinfo))
        env = {**os.environ, "ACTUAL_UID": actual_uid, "POST_LOG": str(post_log),
               "PATH": f"{tmp_path}:{os.environ['PATH']}", "CHAOS_OPERATOR_TOKEN": "synthetic"}
        return execute(shell, env=env, **kwargs)

    monkeypatch.setattr(real.subprocess, "run", exec_pod)
    body = {"mode": "latency"}
    if race in ("foreign-owner", "rollout"):
        reason = "no running Pod belongs to the reserved Deployment" if race == "foreign-owner" else "rolled out"
        with pytest.raises(worker.c.Stop, match=reason):
            worker._post_fault("inventory", body)
        assert not execs and not post_log.exists()
    else:
        code, _ = worker._post_fault("inventory", body)
        if race == "first-exec":
            assert code == -1 and not post_log.exists()
        else:
            assert code == 202
            if race == "rearm":
                code, _ = worker._post_fault("inventory", body)
                assert code == -1
            assert post_log.read_text().splitlines() == ["original-pod-uid"]
    assert listed == ["replicasets", "pods"]


def test_single_harness_does_not_reset_a_replacement_during_restore(monkeypatch):
    worker = real.K8sFaultWorker()
    worker.mode = "controlled_latency"
    worker._fault_pod = ("inventory-pod", "original-pod-uid")
    worker._fault_operation_id = "case-owned"
    worker.reserved_baseline = [{"kind": "Deployment", "name": "inventory", "uid": "deployment-uid"}]
    monkeypatch.setattr(worker, "_current_target", lambda _: {})

    def kubectl(*args):
        assert args == ("get", "pod", "inventory-pod", "--ignore-not-found", "-o", "jsonpath={.metadata.uid}")
        return "replacement-pod-uid"

    def chaos(target, method, path):
        assert (target, method, path) == ("inventory", "GET", "/internal/chaos/v1/faults")
        assert worker._fault_pod is None
        return 200, {"mode": "off", "held_connections": 0}

    monkeypatch.setattr(worker.c, "kubectl", kubectl)
    monkeypatch.setattr(worker, "_cx", chaos)
    worker._chaos_restore("inventory")
    assert worker._fault_operation_id is None


@pytest.mark.parametrize("receipt, exit_code", [
    ({"error": "LostReply", "settled": True}, 1),
    ({"incident_id": 42, "error": "LostReply", "settled": True}, 0),
    ({"driver_state": "final", "cost_usd": 0.1, "settled": True}, 0),
    ({"incident_id": 42, "driver_state": "final", "cost_usd": 0.1, "settled": True}, 1),
    ({"incident_id": 42, "driver_state": "final", "cost_usd": 0.1}, 0),
    ({"incident_id": 42, "driver_state": "driver_active", "cost_usd": 0.1, "settled": True}, 0),
])
@pytest.mark.parametrize("end_settled", [False, True])
def test_single_campaign_reconciles_unusable_receipt_before_baseline_restore(
        tmp_path, monkeypatch, receipt, exit_code, end_settled):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    events = []

    def exec_cli(command, *args, **kwargs):
        events.append(command)
        if command == "run":
            return SimpleNamespace(returncode=exit_code, stdout=real.RESULT_PREFIX + json.dumps(receipt))
        if command == "end":
            assert args == ("--reservation", runner.reservation_id)
            return SimpleNamespace(returncode=0, stdout=real.RESULT_PREFIX + json.dumps({"settled": end_settled}))
        assert command in ("revision", "reserve", "release")
        return SimpleNamespace(returncode=0, stdout="")

    runner = real.CodexInClusterRunner()
    monkeypatch.setattr(runner, "_exec", exec_cli)
    store = tmp_path / "store"
    result = run_campaign(store, Catalog(), runner, Worker(events, None), cost_ceiling_usd=100,
                          dry_run=False, authorization=authorization(), case_ids=["F4-01"], arm_ids=["adaptive"])
    assert result.stopped
    assert events == ["revision", "reserve", "journal", "inject", "run", "end"] + (
        ["restore", "release"] if end_settled else ["abandon"])
    assert (store / "fault-journal.json").exists() is not end_settled
    done = next(row for row in map(json.loads, (store / "progress.jsonl").read_text().splitlines()) if row["kind"] == "done")
    assert done["status"] == "failed" and done["output"]["settled"] is end_settled
    assert done["output"]["cost_usd"] is None


@pytest.mark.parametrize("state", ["final", "awaiting_answer"])
def test_single_runner_accepts_successful_incident_settlement_receipt(monkeypatch, state):
    runner = real.CodexInClusterRunner()
    runner.reservation_id = "a" * 32

    def exec_cli(command, *args, **kwargs):
        assert command == "run"
        receipt = {"incident_id": 42, "settled": True, "driver_state": state, "cost_usd": 0.1}
        return SimpleNamespace(returncode=0, stdout=real.RESULT_PREFIX + json.dumps(receipt))

    monkeypatch.setattr(runner, "_exec", exec_cli)
    result = runner.run(SimpleNamespace(arm_id="adaptive", strategy="adaptive", roles={}),
                        {"id": "F4-01", "target": "inventory", "expected_signal": "upstream_5xx"})
    assert result.ok and result.output["settled"] is True and result.cost_usd == 0.1


@pytest.mark.parametrize(("arm_id", "evidence", "invalid_reason"), [
    ("fixed_multi_agent", {"decided_by": "router_failure", "memory_search_count": 0}, "fixed_level_unverified"),
    ("fixed_multi_agent", {"executed_fixed_level": "SIMPLE", "memory_search_count": 0}, "fixed_level_unverified"),
    ("adaptive", {}, "memory_search_unverified"),
    ("adaptive", {"memory_search_count": False}, "memory_search_unverified"),
    ("single_small", {"memory_search_count": 0.0}, "memory_search_unverified"),
    ("single_small", {"memory_search_count": 1}, "memory_search_detected"),
    ("fixed_multi_agent", {"executed_fixed_level": "COMPLEX", "memory_search_count": 0}, None),
])
def test_harness_only_completes_settled_judgment_with_final_evidence(tmp_path, monkeypatch, arm_id, evidence, invalid_reason):
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    events = []

    def exec_cli(command, *args, **kwargs):
        events.append(command)
        if command == "run":
            receipt = {"incident_id": 42, "settled": True, "driver_state": "final", "cost_usd": 0.1, **evidence}
            return SimpleNamespace(returncode=0, stdout=real.RESULT_PREFIX + json.dumps(receipt))
        assert command in ("revision", "reserve", "release")
        return SimpleNamespace(returncode=0, stdout="")

    runner = real.CodexInClusterRunner()
    monkeypatch.setattr(runner, "_exec", exec_cli)
    store = tmp_path / "store"
    result = run_campaign(store, Catalog(), runner, Worker(events, None), cost_ceiling_usd=100,
                          dry_run=False, authorization=authorization(), case_ids=["F4-01"], arm_ids=[arm_id])

    assert events == ["revision", "reserve", "journal", "inject", "run", "restore", "release"]
    assert not (store / "fault-journal.json").exists()
    done = next(row for row in map(json.loads, (store / "progress.jsonl").read_text().splitlines()) if row["kind"] == "done")
    assert done["baseline"]["ok"] is True and done["cost_usd"] == 0.1
    assert done["output"].get("invalid_reason") == invalid_reason
    assert done["status"] == ("failed" if invalid_reason else "completed")
    assert result.tally["accepted_pairs"] == (0 if invalid_reason else 1)


@pytest.mark.parametrize("exit_code, receipt", [
    (0, {"error": "ReconciliationFailed", "settled": True}),
    (1, {"settled": True}),
])
def test_single_runner_rejects_unsuccessful_independent_settlement(monkeypatch, exit_code, receipt):
    runner = real.CodexInClusterRunner()
    runner.reservation_id = "a" * 32

    def exec_cli(command, *args, **kwargs):
        if command == "run":
            return SimpleNamespace(returncode=1, stdout="")
        assert (command, *args) == ("end", "--reservation", runner.reservation_id)
        return SimpleNamespace(returncode=exit_code, stdout=real.RESULT_PREFIX + json.dumps(receipt))

    monkeypatch.setattr(runner, "_exec", exec_cli)
    result = runner.run(SimpleNamespace(arm_id="adaptive", strategy="adaptive", roles={}),
                        {"id": "F4-01", "target": "inventory", "expected_signal": "no_endpoints"})
    assert not result.ok and result.output["settled"] is False
