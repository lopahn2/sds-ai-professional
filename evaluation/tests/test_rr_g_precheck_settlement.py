import hashlib
import json
import subprocess

import pytest

from evaluation.harness import fence, precheck
from evaluation.harness.cases import REPO
from evaluation.tests.test_rr_g_precheck_absent import (
    fake_kubectl as base_fake_kubectl, not_found, p18_states, pod_names,
)
from evaluation.tests.test_rr_g_round4_harness import Clock


NS = "liveprobe-target"
CASE = "F4-11"
MANIFEST = "october-pilot"
WORKER = "k8s-fault-worker/1 (chaos/run-case.py KAN-71 logic)"
FAILED_BASELINE = {"ok": False, "error": "inventory DB sessions above baseline"}


@pytest.fixture
def fake_kubectl(base_fake_kubectl, monkeypatch):
    failures, queries, _, objects = base_fake_kubectl
    run = precheck.subprocess.run
    leftovers = {}

    def with_leftovers(argv, **kwargs):
        args = tuple(argv[4:])
        if args in leftovers:
            queries.append(args)
            return subprocess.CompletedProcess(argv, 0, leftovers[args], "")
        return run(argv, **kwargs)

    monkeypatch.setattr(precheck.subprocess, "run", with_leftovers)
    return failures, queries, objects, leftovers


def mark_absent(fake, target, namespace=NS, kinds=("deployment", "service")):
    for kind in kinds:
        fake[0]["-n", namespace, "get", kind, target] = not_found(kind, target)


def write_pilot(root, *rows, manifest_extra=None):
    root.mkdir(exist_ok=True)
    raw = (REPO / "chaos/cases/F4-11.yaml").read_bytes()
    manifest = {
        "manifest_id": MANIFEST,
        "fault_worker": WORKER,
        "mode": "real",
        "catalog": {"cases": {CASE: {"file_sha256": hashlib.sha256(raw).hexdigest()}}},
        **(manifest_extra or {}),
    }
    (root / "manifest.json").write_text(json.dumps(manifest))
    ledger = root / "progress.jsonl"
    ledger.write_text("".join(json.dumps({"manifest_id": MANIFEST, **row}) + "\n" for row in rows))
    return ledger


def attempt(attempt_no=1, *, case=CASE, arm="single_small", **done_fields):
    key = {"case_id": case, "arm_id": arm, "attempt": attempt_no}
    return ({"kind": "start", **key}, {"kind": "done", **key, **done_fields})


def stop(**fields):
    return {"kind": "stop", "case_id": CASE, "arm_id": "single_small",
            "reason": "baseline_restore_failed", **fields}


def check(root, *settlements):
    return precheck.precheck([root], check_processes=lambda: None, settled_ledgers=settlements)


def test_october_failure_and_attemptless_stop_settle_once(tmp_path, fake_kubectl, capsys):
    ledger = write_pilot(tmp_path, *attempt(baseline=FAILED_BASELINE), stop(),
                         *attempt(2, baseline={"ok": True}),
                         *attempt(arm="single_high", baseline={"ok": True}))
    before = ledger.read_bytes()
    mark_absent(fake_kubectl, "order")
    with pytest.raises(RuntimeError, match="evaluation ledger lacks baseline proof"):
        check(tmp_path)

    capsys.readouterr()
    check(tmp_path, (ledger, CASE, 1))

    assert capsys.readouterr().out.splitlines() == [
        "absent targets: liveprobe-target/order",
        f"settled legacy failure: {ledger} F4-11 1 — target absent",
    ]
    queries = fake_kubectl[1]
    for kind in ("pods", "statefulsets", "deployments", "replicasets"):
        assert ("-n", NS, "get", kind, "-l", "app=order", "-o", "name") in queries
    assert ledger.read_bytes() == before


def test_cli_accepts_repeatable_settlements(tmp_path, fake_kubectl, monkeypatch, capsys):
    ledger = write_pilot(tmp_path / "pilot:old", *attempt(baseline=FAILED_BASELINE),
                         *attempt(2, baseline={"ok": False, "error_type": "Stop"}))
    mark_absent(fake_kubectl, "order")
    monkeypatch.setattr(precheck, "REPO", tmp_path)
    monkeypatch.setattr(precheck, "_assert_no_legacy_process", lambda: None)
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    deployments = iter([
        {"uid": "api", "generation": 1},
        {"uid": "api", "generation": 2, "containers": [("api", "new")]},
    ])
    monkeypatch.setattr(precheck, "_api_deployment", lambda: next(deployments))
    monkeypatch.setattr(precheck, "_deploy_image", lambda *args: None)
    monkeypatch.setattr(precheck, "_verify_upgrade", lambda expected: None)

    assert precheck.main(["--output-root", str(ledger.parent), "--settled-ledger", f"{ledger}:{CASE}:1",
                          "--settled-ledger", f"{ledger}:{CASE}:2",
                          "--from-image", "old", "--image", "new"]) == 0
    output = capsys.readouterr().out
    assert f"settled legacy failure: {ledger} {CASE} 1 — target absent" in output
    assert f"settled legacy failure: {ledger} {CASE} 2 — target absent" in output
    assert "0014 evaluation upgrade precheck passed" in output


@pytest.mark.parametrize("other", ["attempt", "case", "arm", "stop", "open", "write"])
def test_another_failure_or_open_attempt_still_refuses(tmp_path, fake_kubectl, other):
    additional = {
        "attempt": attempt(2),
        "case": attempt(case="F4-09"),
        "arm": attempt(arm="single_high"),
        "stop": (stop(arm_id="single_high"),),
        "open": attempt(2)[:1],
        "write": (stop(reason="invalid_unsettled_write", attempt=1),),
    }
    ledger = write_pilot(tmp_path, *attempt(baseline=FAILED_BASELINE), stop(), *additional[other])
    mark_absent(fake_kubectl, "order")

    with pytest.raises(RuntimeError, match="baseline proof|restore failure|open attempts"):
        check(tmp_path, (ledger, CASE, 1))


def test_exact_option_must_match_failure_in_requested_ledger(tmp_path, fake_kubectl):
    ledger = write_pilot(tmp_path / "pilot", *attempt(baseline=FAILED_BASELINE))
    clean = write_pilot(tmp_path / "clean", *attempt(baseline={"ok": True}))
    mark_absent(fake_kubectl, "order")
    with pytest.raises(RuntimeError, match="evaluation ledger lacks baseline proof"):
        check(tmp_path, (clean, CASE, 1))
    with pytest.raises(RuntimeError, match="settlement matches no recorded restore failure"):
        check(tmp_path, (ledger, CASE, 1), (clean, CASE, 1))


@pytest.mark.parametrize("remaining", [("deployment", "service"), ("deployment",), ("service",)])
def test_present_or_partial_target_cannot_settle(tmp_path, fake_kubectl, remaining):
    ledger = write_pilot(tmp_path, *attempt(baseline=FAILED_BASELINE))
    mark_absent(fake_kubectl, "order",
                kinds=tuple(kind for kind in ("deployment", "service") if kind not in remaining))

    with pytest.raises(RuntimeError, match="settlement target is not absent: liveprobe-target/order"):
        check(tmp_path, (ledger, CASE, 1))


@pytest.mark.parametrize("kind", ["pods", "statefulsets", "deployments", "replicasets"])
def test_label_selected_leftovers_block_family2_and_settlement(tmp_path, fake_kubectl, kind):
    mark_absent(fake_kubectl, "inventory")
    fake_kubectl[3]["-n", NS, "get", kind, "-l", "app=inventory", "-o", "name"] = f"{kind}/leftover"

    with pytest.raises(RuntimeError, match=f"absent target has .*: {NS}/inventory"):
        check(tmp_path)

    ledger = write_pilot(tmp_path, *attempt(case="F4-01", baseline=FAILED_BASELINE))
    with pytest.raises(RuntimeError, match=f"absent target has .*: {NS}/inventory"):
        check(tmp_path, (ledger, "F4-01", 1))


def test_non_exact_not_found_and_failed_list_refuse(tmp_path, fake_kubectl):
    ledger = write_pilot(tmp_path, *attempt(baseline=FAILED_BASELINE))
    mark_absent(fake_kubectl, "order")
    failures = fake_kubectl[0]
    failures["-n", NS, "get", "service", "order"] = not_found("service", "inventory")
    with pytest.raises(RuntimeError, match="Kubernetes read failed"):
        check(tmp_path, (ledger, CASE, 1))

    mark_absent(fake_kubectl, "order")
    failures["-n", NS, "get", "statefulsets", "-l", "app=order"] = "Error from server (Forbidden)"
    with pytest.raises(RuntimeError, match="Kubernetes read failed"):
        check(tmp_path, (ledger, CASE, 1))


def test_explicit_namespace_uses_that_target(tmp_path, fake_kubectl):
    ledger = write_pilot(tmp_path, *attempt(namespace="dev", baseline=FAILED_BASELINE))
    mark_absent(fake_kubectl, "order")
    with pytest.raises(RuntimeError, match="settlement target is not absent: dev/order"):
        check(tmp_path, (ledger, CASE, 1))

    mark_absent(fake_kubectl, "order", namespace="dev")
    check(tmp_path, (ledger, CASE, 1))


def test_ambiguous_namespace_refuses_settlement(tmp_path, fake_kubectl):
    ledger = write_pilot(tmp_path, *attempt(baseline=FAILED_BASELINE), manifest_extra={"execution": {}})
    mark_absent(fake_kubectl, "order")
    with pytest.raises(RuntimeError, match="cannot resolve settlement target"):
        check(tmp_path, (ledger, CASE, 1))


def test_result_ledger_uses_recorded_target(tmp_path, fake_kubectl):
    ledger = tmp_path / "results.jsonl"
    ledger.write_text(json.dumps({"case": CASE, "attempt": 1, "namespace": NS, "target": "order",
                                  "baseline_restored": False}))
    mark_absent(fake_kubectl, "order")

    check(tmp_path, (ledger, CASE, 1))


def test_explicit_restore_failure_stop_with_attempt_can_settle(tmp_path, fake_kubectl):
    ledger = write_pilot(tmp_path, stop(attempt=1))
    mark_absent(fake_kubectl, "order")

    check(tmp_path, (ledger, CASE, 1))


@pytest.mark.parametrize("done_fields", [
    {"status": "interrupted", "error": "process ended before attempt closed; cost unknown, charged at reservation"},
    {"status": "interrupted", "baseline": FAILED_BASELINE},
    {"status": "failed"},
    {"status": "failed", "baseline": {"ok": False}},
    {"status": "failed", "baseline": {"ok": False, "error": "", "error_type": None}},
])
def test_settlement_requires_an_explicit_restore_failure(tmp_path, fake_kubectl, done_fields):
    ledger = write_pilot(tmp_path, *attempt(**done_fields))
    mark_absent(fake_kubectl, "order")

    with pytest.raises(RuntimeError, match="evaluation ledger lacks baseline proof"):
        check(tmp_path, (ledger, CASE, 1))


@pytest.mark.parametrize("record, message", [
    ({"restore": {"ok": False}}, "P15 result lacks baseline restore proof"),
    ({"mode": "real", "started_at": 0}, "P15 result lacks baseline restore proof"),
    ({"reason": "baseline_restore_failed"}, "recorded evaluation restore failure"),
    ({"status": "interrupted", "baseline_restored": False}, "recorded evaluation restore failure"),
])
def test_result_ledger_without_eligible_failure_refuses_settlement(tmp_path, fake_kubectl, record, message):
    ledger = tmp_path / "results.jsonl"
    ledger.write_text(json.dumps({"case": CASE, "attempt": 1, "namespace": NS, "target": "order", **record}))
    mark_absent(fake_kubectl, "order")

    with pytest.raises(RuntimeError, match=message):
        check(tmp_path, (ledger, CASE, 1))


@pytest.mark.parametrize("kind, target, message", [
    ("deployment", "inventory", f"absent target reappeared: {NS}/inventory"),
    ("service", "order", f"absent target reappeared: {NS}/order"),
    ("replicasets", "order", f"absent target has ReplicaSets: {NS}/order"),
])
def test_target_reappearing_during_stability_window_refuses(
        tmp_path, fake_kubectl, monkeypatch, capsys, kind, target, message):
    ledger = write_pilot(tmp_path, *attempt(baseline=FAILED_BASELINE))
    mark_absent(fake_kubectl, "inventory")
    mark_absent(fake_kubectl, "order")
    failures, _, _, leftovers = fake_kubectl

    class ReappearingTargetClock(Clock):
        def sleep(self, seconds):
            assert seconds == 30
            super().sleep(seconds)
            if kind == "replicasets":
                leftovers["-n", NS, "get", kind, "-l", f"app={target}", "-o", "name"] = "replicaset.apps/orphan"
            else:
                del failures["-n", NS, "get", kind, target]

    monkeypatch.setattr(precheck, "WORKLOAD_STABILITY_S", 30)
    monkeypatch.setattr(precheck, "time", ReappearingTargetClock())

    with pytest.raises(RuntimeError, match=message):
        check(tmp_path, (ledger, CASE, 1))

    assert "settled legacy failure" not in capsys.readouterr().out


@pytest.mark.parametrize("drift", [False, True])
def test_absent_family2_target_accepts_overlay_rendered_prometheus(tmp_path, fake_kubectl, capsys, drift):
    """Without a Family 2 Lease no transaction is pending; the overlay-rendered config is not compared with the base."""
    mark_absent(fake_kubectl, "inventory")
    _, queries, objects, _ = fake_kubectl
    if drift:
        objects["liveprobe-observability", "ConfigMap", "prometheus-config"]["data"]["alerts.yml"] += "\n# overlay"
    check(tmp_path)
    assert "absent targets: liveprobe-target/inventory" in capsys.readouterr().out
    assert ("get", "lease", "--all-namespaces", "-o", precheck.FAMILY2_LEASES) in queries
    assert not any("readinessProbe" in args[-1] and args[1:5] == (NS, "get", "deployment", "inventory")
                   for args in queries)


def test_present_family2_target_accepts_healthy_template_drift(tmp_path, fake_kubectl):
    fake_kubectl[2][NS, "Deployment", "inventory"]["spec"]["template"]["spec"]["volumes"] = [
        {"name": "leftover", "emptyDir": {}},
    ]
    check(tmp_path)


@pytest.mark.parametrize("namespace", [NS, "liveprobe-observability", "default"])
def test_family2_lease_in_any_namespace_refuses(tmp_path, fake_kubectl, namespace):
    mark_absent(fake_kubectl, "inventory")
    fake_kubectl[3]["get", "lease", "--all-namespaces", "-o", precheck.FAMILY2_LEASES] = (
        f"kube-system/other-lease\n{namespace}/family2-exclusive-fault\n"
    )
    with pytest.raises(RuntimeError, match=f"Family 2 lease remains: {namespace}/family2-exclusive-fault"):
        check(tmp_path)
