import os
import subprocess

import pytest

from evaluation.harness import precheck
from evaluation.jdbc_dev_manifest import POOL_CONFIG, POOL_KEY
from evaluation.tests.test_rr_g_round4_harness import Clock, cluster_reads, legacy_declarations, p18_http, pod_row


@pytest.mark.parametrize("pool_value", ["4", "1", ""])
def test_upgrade_checks_matched_pool_baseline_without_journal(tmp_path, monkeypatch, pool_value):
    p18_http(monkeypatch)
    read = cluster_reads(legacy_declarations(), set())
    pool_reads = []

    def kubectl(*args):
        if args[:5] == ("-n", "dev", "get", "configmap", POOL_CONFIG):
            assert args[-1] == f'jsonpath={{.metadata.name}}{{"="}}{{.data.{POOL_KEY}}}'
            pool_reads.append(args)
            return f"{POOL_CONFIG}={pool_value}"
        return read(*args)

    assert not list(tmp_path.iterdir())
    kwargs = {"kubectl": kubectl, "check_processes": lambda: None}
    if pool_value == "4":
        precheck.precheck([tmp_path], **kwargs)
    else:
        with pytest.raises(RuntimeError, match=f"baseline differs for dev/ConfigMap/{POOL_CONFIG}"):
            precheck.precheck([tmp_path], **kwargs)
    assert len(pool_reads) == 1


def test_upgrade_finds_unrestored_matched_pool_journal_in_default_evidence(tmp_path, monkeypatch, capsys):
    p18_http(monkeypatch)
    directory = tmp_path / ".hermes" / "evidence" / "liveprobe-comparison-2026-11-23"
    directory.mkdir(parents=True)
    journal = directory / "dev-k8s-fault-active.json"
    journal.write_text(f'{{"target":"lp-eval-pool","configmap":"{POOL_CONFIG}"}}')
    monkeypatch.setattr(precheck, "REPO", tmp_path)
    monkeypatch.setattr(precheck, "_kubectl", cluster_reads(legacy_declarations(), set()))
    monkeypatch.setattr(precheck, "_assert_no_legacy_process", lambda: None)
    assert precheck.main(["--check-only"]) == 1
    assert "unrestored evaluation evidence" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["off", "crash", "oom"])
def test_upgrade_checks_durable_timed_intent_when_status_reports_off(tmp_path, monkeypatch, mode):
    execute = subprocess.run
    calls = p18_http(monkeypatch)
    read = cluster_reads(legacy_declarations(), set())
    state = tmp_path / "state"
    state.mkdir()
    if mode != "off":
        (state / "intent.json").write_text(f'{{"mode":"{mode}","expires_at_ms":9999999999999}}')

    def kubectl(*args):
        if args[:5] == ("-n", "dev", "exec", "inventory-b", "-c"):
            shell = args[7:]
            assert shell[:2] == ("sh", "-c")
            result = execute(shell, capture_output=True, text=True, env={**os.environ, "CHAOS_STATE_DIR": str(state)})
            assert not result.stdout
            if result.returncode:
                raise RuntimeError("Kubernetes read failed")
            return ""
        return read(*args)

    kwargs = {"kubectl": kubectl, "check_processes": lambda: None}
    if mode == "off":
        precheck.precheck([tmp_path], **kwargs)
    else:
        with pytest.raises(RuntimeError, match="legacy timed fault intent active or unverified for dev/inventory/inventory-b"):
            precheck.precheck([tmp_path], **kwargs)
    assert ("inventory", "inventory-b", "/internal/chaos/v1/faults") in calls
    assert ("inventory", "inventory-b", "/internal/chaos/v1/app-faults") in calls


@pytest.mark.parametrize("condition", ["stable", "restart", "replacement", "crash-loop", "recent-oom", "old-oom"])
def test_upgrade_requires_stable_workload_even_when_chaos_reports_off(tmp_path, monkeypatch, condition):
    p18_http(monkeypatch)
    monkeypatch.setattr(precheck, "WORKLOAD_STABILITY_S", 30)
    start = 1_800_000_000
    clock = Clock()
    clock.now = start
    monkeypatch.setattr(precheck, "time", clock)
    read = cluster_reads(legacy_declarations(), set())
    observations = []

    def kubectl(*args):
        # Check a P18-only workload as well as the single-harness targets covered by the intent test.
        if args[:5] == ("-n", "dev", "get", "pods", "-o"):
            observations.append(clock.time())
            restart = int(condition == "restart" and len(observations) > 1)
            uid = "replacement-uid" if condition == "replacement" and len(observations) > 1 else None
            waiting = "CrashLoopBackOff" if condition == "crash-loop" else ""
            last_reason = "OOMKilled" if condition in ("recent-oom", "old-oom") else ""
            finished = clock.stamp(start - (10 if condition == "recent-oom" else 200)) if last_reason else ""
            rows = read(*args).splitlines()
            # Leave payment-a, the ready endpoint in the fake, intact.
            return "\n".join(pod_row("dev", "payment", "b", {"app": "payment"}, uid=uid,
                                     count=restart, waiting=waiting, last_reason=last_reason, finished=finished)
                             if row.startswith("payment-b|") else row for row in rows)
        return read(*args)

    kwargs = {"kubectl": kubectl, "check_processes": lambda: None}
    if condition in ("stable", "old-oom"):
        precheck.precheck([tmp_path], **kwargs)
        assert observations == [start, start + 30]
    elif condition in ("restart", "replacement"):
        with pytest.raises(RuntimeError, match="workload pods or restarts changed for dev/payment"):
            precheck.precheck([tmp_path], **kwargs)
        assert observations == [start, start + 30]
    else:
        with pytest.raises(RuntimeError, match="workload state active or unverified for dev/payment"):
            precheck.precheck([tmp_path], **kwargs)
        assert observations == [start]
