import pytest
import yaml

from evaluation.harness import precheck
from evaluation.tests.test_rr_g_round4_harness import cluster_reads, legacy_declarations, p18_http


@pytest.mark.parametrize("namespace", ["liveprobe-target", "dev", "liveprobe-observability"])
def test_precheck_finds_family2_leftover_lease_without_journal(tmp_path, monkeypatch, namespace):
    """An unfinished or unrestored Family 2 transaction keeps its Lease; the precheck finds it in any namespace."""
    objects = legacy_declarations()
    read = cluster_reads(objects, set())
    p18_http(monkeypatch)

    def kubectl(*args):
        if args[:3] == ("get", "lease", "--all-namespaces"):
            return f"{namespace}/family2-exclusive-fault\n"
        return read(*args)

    assert not list(tmp_path.iterdir())
    with pytest.raises(RuntimeError, match="legacy Family 2 lease remains"):
        precheck.precheck([tmp_path], kubectl=kubectl, check_processes=lambda: None)


def test_precheck_accepts_overlay_rendered_prometheus_config_without_lease(tmp_path, monkeypatch):
    """The live overlay renders prometheus-config differently from the base; without a Lease that is not a leftover."""
    objects = legacy_declarations()
    data = objects["liveprobe-observability", "ConfigMap", "prometheus-config"]["data"]
    alerts = yaml.safe_load(data["alerts.yml"])
    target = next(rule for group in alerts["groups"] for rule in group["rules"]
                  if rule.get("alert") == "TargetWorkloadOOMKilled")
    target["for"] = "15s"
    data["alerts.yml"] = yaml.safe_dump(alerts)
    p18_http(monkeypatch)
    precheck.precheck([tmp_path], kubectl=cluster_reads(objects, set()), check_processes=lambda: None)


@pytest.mark.parametrize(("pod", "status", "body"), [
    (None, 200, None),
    ("inventory-b", 200, {"active": {"synthetic-fault": True}, "release_active": {}}),
    ("delivery-b", 200, {"active": [], "release_active": ["synthetic-release"]}),
    ("payment-b", 503, {"active": [], "release_active": []}),
    ("order-b", 200, {"active": []}),
])
def test_precheck_checks_runtime_chaos_on_each_p18_service(tmp_path, monkeypatch, pod, status, body):
    calls = p18_http(monkeypatch, {pod: (status, body)} if pod else None)
    kubectl = cluster_reads(legacy_declarations(), set())

    def check():
        precheck.precheck([tmp_path], kubectl=kubectl, check_processes=lambda: None)

    assert not list(tmp_path.iterdir())
    if pod:
        with pytest.raises(RuntimeError, match=rf"legacy P18 fault active or unverified for dev/.*/{pod}"):
            check()
    else:
        services = {"catalog", "delivery", "inventory", "member", "notification", "order", "payment"}
        check()
        assert {(service, name) for service, name, path in calls if path != "/internal/chaos/v1/faults"} == {
            (service, f"{service}-{suffix}") for service in services for suffix in ("a", "b")}
