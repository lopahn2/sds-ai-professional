import json
import re

import pytest

from evaluation.harness import fence, precheck
from evaluation.tests.test_rr_g_round4_harness import cluster_reads, legacy_declarations, p18_http, pod_row


@pytest.fixture
def cluster(monkeypatch, tmp_path):
    objects = legacy_declarations()
    p18_http(monkeypatch)
    monkeypatch.setattr(precheck, "REPO", tmp_path)
    monkeypatch.setattr(precheck, "_assert_no_legacy_process", lambda: None)
    monkeypatch.setattr(precheck, "_kubectl", cluster_reads(objects, set()))
    return objects


def test_accepts_drifted_release_with_healthy_workload(cluster):
    deployment = cluster["dev", "Deployment", "catalog"]
    spec = deployment["spec"]
    container, = spec["template"]["spec"]["containers"]
    container["image"] = "registry.example/catalog:application-release"
    container["resources"]["limits"]["memory"] = "2Gi"
    spec["replicas"] = 1
    spec["template"]["metadata"]["labels"]["release"] = "current"
    cluster["dev", "Service", "catalog"]["spec"]["selector"] = {"app": "catalog", "release": "current"}

    assert precheck.main(["--check-only"]) == 0


@pytest.mark.parametrize(("fault", "message"), [
    ("selector", "Service selector"),
    ("zero replicas", "Deployment is not fully rolled out"),
    ("stale generation", "Deployment is not fully rolled out"),
    ("no memory limit", "Deployment lacks a required memory limit"),
    ("no ready endpoints", "Service has no ready endpoints"),
    ("foreign Pod selected", "Service selector"),
    ("crashloop", "workload state active or unverified"),
    ("sidecar crashloop", "workload state active or unverified"),
    ("active chaos", "P18 fault active or unverified"),
])
def test_refuses_fault_leftovers_in_healthy_looking_release(cluster, monkeypatch, capsys, fault, message):
    deployment = cluster["dev", "Deployment", "catalog"]
    spec = deployment["spec"]
    if fault == "selector":
        cluster["dev", "Service", "catalog"]["spec"]["selector"] = {"app": "missing"}
    elif fault == "zero replicas":
        spec["replicas"] = 0
    elif fault == "stale generation":
        deployment["metadata"]["generation"] = 2
        deployment["status"] = {"observedGeneration": 1, "updatedReplicas": spec["replicas"],
                                "readyReplicas": spec["replicas"], "availableReplicas": spec["replicas"]}
    elif fault == "no memory limit":
        del spec["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]
    elif fault == "active chaos":
        p18_http(monkeypatch, {"catalog-a": (200, {"active": ["latency"], "release_active": []})})

    read = precheck._kubectl

    def kubectl(*args):
        if fault == "no ready endpoints" and args[:6] == (
                "-n", "dev", "get", "endpointslices", "-l", "kubernetes.io/service-name=catalog"):
            return "false|false|Pod|dev-catalog-a-uid|10.42.0.1"
        wire = read(*args)
        if args[:5] != ("-n", "dev", "get", "pods", "-o"):
            return wire
        labels = {"app": "catalog"}
        if fault == "foreign Pod selected":
            return wire + "\n" + pod_row("dev", "catalog", "foreign", labels, owner="foreign-rs")
        if fault in {"crashloop", "sidecar crashloop"}:
            broken = (pod_row("dev", "catalog", "a", labels, ready=False, waiting="CrashLoopBackOff")
                      if fault == "crashloop" else
                      pod_row("dev", "catalog", "a", labels, sidecar="proxy,false,3,,CrashLoopBackOff,,,,;"))
            return "\n".join(broken if row.startswith("catalog-a|") else row for row in wire.splitlines())
        return wire

    monkeypatch.setattr(precheck, "_kubectl", kubectl)
    assert precheck.main(["--check-only"]) == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("disabled", [True, False])
def test_chaos_404_requires_disabled_configuration(cluster, monkeypatch, capsys, disabled):
    p18_http(monkeypatch, {"catalog-a": (404, {})})
    read = precheck._kubectl

    def kubectl(*args):
        if args[:4] == ("-n", "dev", "exec", "catalog-a") and not disabled:
            return ""
        return read(*args)

    monkeypatch.setattr(precheck, "_kubectl", kubectl)
    assert precheck.main(["--check-only"]) == (0 if disabled else 1)
    if not disabled:
        assert "legacy P18 fault active or unverified for dev/catalog/catalog-a" in capsys.readouterr().err


@pytest.mark.parametrize("contents", ["{invalid", '{"baseline_restored":false}\n'])
def test_archive_is_scanned_only_when_passed(cluster, tmp_path, capsys, contents):
    archive = tmp_path / "docs" / "evidence"
    archive.mkdir(parents=True)
    (archive / "results.jsonl").write_text(contents)

    assert precheck.main(["--check-only"]) == 0
    assert precheck.main(["--check-only", "--output-root", str(archive)]) == 1
    assert str(archive / "results.jsonl") in capsys.readouterr().err


def test_live_default_root_ledger_failure_refuses(cluster, tmp_path, capsys):
    live = tmp_path / ".e2e-tmp" / "revamp-p15" / "live10"
    live.mkdir(parents=True)
    ledger = live / "results.jsonl"
    ledger.write_text(json.dumps({"case": "F4-01", "baseline_restored": False}) + "\n")

    assert precheck.main(["--check-only"]) == 1
    assert f"recorded evaluation restore failure: {ledger}" in capsys.readouterr().err


@pytest.mark.parametrize("malformed", [b"{invalid", b"\xff", b'{"value": NaN}'])
def test_invalid_json_in_second_explicit_root_refuses(cluster, tmp_path, capsys, malformed):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    path = second / "receipt.json"
    path.write_bytes(malformed)

    assert precheck.main(["--check-only", "--output-root", str(first), "--output-root", str(second)]) == 1
    assert f"unreadable or invalid evaluation evidence: {path}" in capsys.readouterr().err


def test_check_only_runs_full_audit_without_fence_or_deploy(cluster, monkeypatch, tmp_path, capsys):
    fence_path = tmp_path / "fence"
    fence_path.write_text("upgrade pending\n")
    monkeypatch.setattr(fence, "FENCE", fence_path)
    process_checks = []
    monkeypatch.setattr(precheck, "_assert_no_legacy_process", lambda: process_checks.append(True))

    def unexpected(*args, **kwargs):
        pytest.fail("check-only entered the deployment path")

    for name in ("host_fence", "_api_deployment", "_deploy_image", "_verify_upgrade"):
        monkeypatch.setattr(precheck, name, unexpected)
    assert precheck.main(["--check-only"]) == 0
    assert process_checks == [True]
    assert "0014 evaluation upgrade precheck passed" in capsys.readouterr().out
    assert precheck.main(["--check-only", "--", "deploy-command"]) == 1
    assert precheck.main(["--check-only", "--from-image", "old", "--image", "new"]) == 1
    assert fence_path.read_text() == "upgrade pending\n"


def test_process_check_does_not_match_precheck_itself():
    assert re.search(precheck.EVALUATION_PROCESS, "python -m evaluation.harness --real")
    assert re.search(precheck.EVALUATION_PROCESS, "python -m evaluation.harness.__main__ --real")
    assert re.search(precheck.EVALUATION_PROCESS, "python evaluation/harness/__main__.py --real")
    assert not re.search(precheck.EVALUATION_PROCESS, "python -B -m evaluation.harness.precheck --check-only")
