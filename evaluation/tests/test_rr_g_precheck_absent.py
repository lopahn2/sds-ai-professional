from contextlib import nullcontext
import json
import subprocess

import pytest

from evaluation.harness import precheck
from evaluation.tests.test_rr_g_round4_harness import cluster_reads, legacy_declarations, p18_http


@pytest.fixture
def p18_states():
    return {}


@pytest.fixture
def pod_names():
    return {}


@pytest.fixture
def fake_kubectl(monkeypatch, p18_states, pod_names):
    http_calls = p18_http(monkeypatch, p18_states)
    http = precheck.subprocess.run
    objects = legacy_declarations()
    read = cluster_reads(objects, set())
    failures = {}
    queries = []

    def run(argv, **kwargs):
        assert argv[:3] == ["kubectl", "--context", precheck.CONTEXT]
        if argv[3] == "-n":
            return http(argv, **kwargs)
        assert argv[3] == "--request-timeout=20s"
        args = tuple(argv[4:])
        queries.append(args)
        read_key = args[:6] if args[4:5] == ("-l",) else args[:5]
        if read_key in failures:
            stderr = failures[read_key]
            if stderr is None:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return subprocess.CompletedProcess(argv, 1, "", stderr)
        if args[4:5] == ("-l",) and args[6:] == ("-o", "name"):
            names = pod_names.get((args[1], args[5]), []) if args[3] == "pods" else []
            return subprocess.CompletedProcess(argv, 0, "".join(f"pod/{name}\n" for name in names), "")
        return subprocess.CompletedProcess(argv, 0, read(*args), "")

    monkeypatch.setattr(precheck.subprocess, "run", run)
    return failures, queries, http_calls, objects


def not_found(kind, name="member"):
    resource = "deployments.apps" if kind == "deployment" else "services"
    return f'Error from server (NotFound): {resource} "{name}" not found\n'


def mark_absent(failures):
    for kind in ("deployment", "service"):
        failures["-n", "dev", "get", kind, "member"] = not_found(kind)


def test_both_not_found_target_without_pods_is_listed_as_absent(tmp_path, fake_kubectl, capsys):
    failures, queries, http_calls, _ = fake_kubectl
    mark_absent(failures)

    precheck.precheck([tmp_path], check_processes=lambda: None)

    assert capsys.readouterr().out == "absent targets: dev/member\n"
    assert failures.keys() <= {args[:5] for args in queries}
    pod_selectors = {args[5] for args in queries if args[:5] == ("-n", "dev", "get", "pods", "-l")}
    assert "app=member" in pod_selectors
    assert any(args[:5] == ("-n", "dev", "get", "pods", "-o") for args in queries)
    assert all(service != "member" for service, _, _ in http_calls)


def test_absent_target_with_orphan_pod_and_active_p18_fault_refuses(
        tmp_path, fake_kubectl, pod_names, p18_states, capsys):
    failures, _, _, _ = fake_kubectl
    mark_absent(failures)
    pod_names["dev", "app=member"] = ["member-b"]
    p18_states["member-b"] = (200, {"active": [{"kind": "latency"}], "release_active": []})

    with pytest.raises(RuntimeError, match="absent target has Pods: dev/member"):
        precheck.precheck([tmp_path], check_processes=lambda: None)

    assert not capsys.readouterr().out


def test_absent_target_with_failed_pod_list_refuses(tmp_path, fake_kubectl, capsys):
    failures, _, _, _ = fake_kubectl
    mark_absent(failures)
    failures["-n", "dev", "get", "pods", "-l", "app=member"] = (
        "Error from server (Forbidden): access denied\n"
    )

    with pytest.raises(RuntimeError, match="Kubernetes read failed during upgrade precheck"):
        precheck.precheck([tmp_path], check_processes=lambda: None)

    assert not capsys.readouterr().out


@pytest.mark.parametrize("kind", ["deployment", "service"])
def test_one_missing_resource_refuses_upgrade(tmp_path, fake_kubectl, capsys, kind):
    failures, queries, http_calls, _ = fake_kubectl
    failures["-n", "dev", "get", kind, "member"] = not_found(kind)

    with pytest.raises(RuntimeError, match=rf"incomplete legacy evaluation target: dev/member \(missing {kind.title()}\)"):
        precheck.precheck([tmp_path], check_processes=lambda: None)

    assert {("-n", "dev", "get", resource, "member") for resource in ("deployment", "service")} <= {
        args[:5] for args in queries
    }
    assert any(service == "member" for service, _, _ in http_calls)
    assert not capsys.readouterr().out


@pytest.mark.parametrize("missing", ["deployment", "service"])
def test_healthy_drift_does_not_excuse_a_missing_resource(tmp_path, fake_kubectl, missing):
    failures, _, _, objects = fake_kubectl
    failures["-n", "dev", "get", missing, "member"] = not_found(missing)
    if missing == "deployment":
        objects["dev", "Service", "member"]["spec"]["selector"] = {"app": "wrong"}
    else:
        container = objects["dev", "Deployment", "member"]["spec"]["template"]["spec"]["containers"][0]
        container["image"] = "wrong"

    with pytest.raises(RuntimeError, match="incomplete legacy evaluation target: dev/member"):
        precheck.precheck([tmp_path], check_processes=lambda: None)


@pytest.mark.parametrize("missing", [None, "deployment", "service"])
def test_active_p18_fault_refuses_for_present_or_partial_target(tmp_path, fake_kubectl, p18_states, missing):
    failures, queries, http_calls, _ = fake_kubectl
    if missing:
        failures["-n", "dev", "get", missing, "member"] = not_found(missing)
    p18_states["member-b"] = (200, {"active": [{"kind": "latency"}], "release_active": []})

    with pytest.raises(RuntimeError, match="legacy P18 fault active or unverified for dev/member/member-b"):
        precheck.precheck([tmp_path], check_processes=lambda: None)

    assert any(args[:5] == ("-n", "dev", "get", "pods", "-o") for args in queries)
    assert ("member", "member-b", "/api/chaos") in http_calls


@pytest.mark.parametrize("missing, failing", [("deployment", "service"), ("service", "deployment")])
@pytest.mark.parametrize("stderr", [
    "Error from server (Forbidden): access denied\n",
    "Error from server (Timeout): request timed out\n",
    "Error from server (NotFound): the server could not find the requested resource\n",
])
def test_not_found_does_not_hide_other_resource_read_failure(tmp_path, fake_kubectl, capsys, missing, failing, stderr):
    failures, queries, _, _ = fake_kubectl
    failures["-n", "dev", "get", missing, "member"] = not_found(missing)
    failures["-n", "dev", "get", failing, "member"] = stderr

    with pytest.raises(RuntimeError, match="Kubernetes read failed during upgrade precheck"):
        precheck.precheck([tmp_path], check_processes=lambda: None)

    assert failures.keys() <= {args[:5] for args in queries}
    assert not capsys.readouterr().out


@pytest.mark.parametrize(("stderr", "message"), [
    ('Error from server (Forbidden): deployments.apps "member" is forbidden\n',
     "Kubernetes read failed during upgrade precheck"),
    ("Error from server (Timeout): request timed out\n", "Kubernetes read failed during upgrade precheck"),
    ("Unable to connect to the server: context deadline exceeded\n", "Kubernetes read failed during upgrade precheck"),
    ('error: deployments.apps "member" not found\n', "Kubernetes read failed during upgrade precheck"),
    (not_found("deployment", "trade-member"), "Kubernetes read failed during upgrade precheck"),
    (not_found("service"), "Kubernetes read failed during upgrade precheck"),
    (not_found("deployment").rstrip() + " (unexpected detail)\n", "Kubernetes read failed during upgrade precheck"),
    (None, "TimeoutExpired"),
])
def test_other_kubectl_failures_refuse_upgrade(tmp_path, monkeypatch, fake_kubectl, capsys, stderr, message):
    failures, queries, _, _ = fake_kubectl
    failures["-n", "dev", "get", "deployment", "member"] = stderr
    monkeypatch.setattr(precheck, "REPO", tmp_path)
    monkeypatch.setattr(precheck, "host_fence", lambda **kwargs: nullcontext())
    monkeypatch.setattr(precheck, "_assert_no_legacy_process", lambda: None)

    assert precheck.main(["--from-image", "old", "--image", "new"]) == 1

    output = capsys.readouterr()
    assert output.err == f"0014 evaluation upgrade precheck refused: {message}\n"
    assert not output.out
    assert any(args[:5] == ("-n", "dev", "get", "service", "member") for args in queries)


def test_present_matching_target_passes(tmp_path, fake_kubectl, capsys):
    _, queries, http_calls, _ = fake_kubectl

    precheck.precheck([tmp_path], check_processes=lambda: None)

    assert any(args[:5] == ("-n", "dev", "get", "service", "member") for args in queries)
    assert any(service == "member" for service, _, _ in http_calls)
    assert not capsys.readouterr().out


def test_absence_does_not_hide_another_targets_drift(tmp_path, fake_kubectl):
    failures, _, _, objects = fake_kubectl
    mark_absent(failures)
    objects["dev", "Service", "payment"]["spec"]["selector"] = {"app": "wrong"}

    with pytest.raises(RuntimeError, match="Service selector.*dev/payment"):
        precheck.precheck([tmp_path], check_processes=lambda: None)


def test_absence_does_not_satisfy_recorded_baseline(tmp_path, fake_kubectl):
    failures, _, _, _ = fake_kubectl
    mark_absent(failures)
    (tmp_path / "fault-journal.json").write_text(json.dumps({
        "state": "restored", "snapshot": {"member": {"replicas": 1}},
    }))

    with pytest.raises(RuntimeError, match="unrecognized evaluation baseline"):
        precheck.precheck([tmp_path], check_processes=lambda: None)
