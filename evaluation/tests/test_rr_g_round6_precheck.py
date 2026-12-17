import pytest

from evaluation.harness import precheck
from evaluation.tests.test_rr_g_round4_harness import cluster_reads, legacy_declarations, p18_http


@pytest.mark.parametrize(("namespace", "service", "status", "state"), [
    ("dev", "inventory", 200, {"mode": "latency", "latency_delay_ms": 800, "held_connections": 0}),
    ("liveprobe-target", "order", 200, {"mode": "pool_exhaust", "latency_delay_ms": 0, "held_connections": 8}),
    ("dev", "order", 200, {"mode": "off", "latency_delay_ms": 0, "held_connections": 2}),
    ("dev", "inventory", 200, {"mode": "off", "latency_delay_ms": 90, "held_connections": 0}),
    ("dev", "inventory", 200, {"mode": "off"}),
    ("dev", "inventory", 503, {}),
])
def test_precheck_blocks_single_harness_fault_without_journal(tmp_path, monkeypatch, namespace, service, status, state):
    pod = f"{service}-b"
    calls = p18_http(monkeypatch, single_states={(namespace, pod): (status, state)})
    with pytest.raises(RuntimeError, match=f"legacy single-harness fault active or unverified for {namespace}/{service}/{pod}"):
        precheck.precheck([tmp_path], kubectl=cluster_reads(legacy_declarations(), set()), check_processes=lambda: None)
    assert (service, pod, "/internal/chaos/v1/faults") in calls
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("claim", "refused"), [
    ("lp-eval-kw03|lp-eval-kw03-unprovisioned", True),   # the injected fault is still in place
    ("lp-eval-kw03|", True),                             # Deployment present, claim unreadable
    ("lp-eval-kw03|lp-eval-kw03-ready", False),          # the prepared fixture at its baseline
    ("", False),                                         # fixture not provisioned
])
def test_precheck_blocks_only_an_injected_kw03_claim(tmp_path, monkeypatch, claim, refused):
    """The KW-03 fixture objects persist between runs; only a Deployment still pointing at the unprovisioned claim is a
    leftover."""
    read = cluster_reads(legacy_declarations(), set())
    p18_http(monkeypatch)

    def kubectl(*args):
        if args[:5] == ("-n", "dev", "get", "deployment", "lp-eval-kw03"):
            assert args[5:7] == ("--ignore-not-found", "-o") and "claimName" in args[-1]
            return claim
        return read(*args)

    if refused:
        with pytest.raises(RuntimeError, match="legacy KW-03 fault remains"):
            precheck.precheck([tmp_path], kubectl=kubectl, check_processes=lambda: None)
    else:
        precheck.precheck([tmp_path], kubectl=kubectl, check_processes=lambda: None)
    assert not list(tmp_path.iterdir())
