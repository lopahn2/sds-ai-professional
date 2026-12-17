from copy import deepcopy
import json
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from evaluation.harness import precheck
from evaluation.harness.cases import REPO
from evaluation.tests.test_rr_g_round4_harness import cluster_reads, legacy_declarations


@pytest.fixture(scope="module", params=["rancher-desktop", "rancher-desktop-chaos"])
def rancher_overlay(request):
    # Kustomize renders both shipped overlays locally. No API server is used.
    path = REPO / "deploy" / "overlays" / request.param
    rendered = subprocess.run(["kubectl", "kustomize", str(path)], capture_output=True, text=True, check=True)
    targets = {(obj["metadata"]["namespace"], obj["kind"], obj["metadata"]["name"]): obj
               for obj in yaml.safe_load_all(rendered.stdout)
               if obj and obj["kind"] in ("Deployment", "Service", "ConfigMap")
               and obj["metadata"].get("namespace") == "liveprobe-target"}
    return request.param.endswith("-chaos"), targets


@pytest.mark.parametrize("condition", ["clear", "fault", "app-fault", "404", "args", "pod-env", "template-drift"])
def test_upgrade_audits_rendered_rancher_profiles(tmp_path, monkeypatch, rancher_overlay, condition):
    chaos, targets = rancher_overlay
    targets = deepcopy(targets)
    namespace = "liveprobe-target"
    for service in ("order", "inventory"):
        targets[namespace, "Deployment", service]["spec"]["replicas"] = 2
    inventory = targets[namespace, "Deployment", "inventory"]["spec"]["template"]["spec"]
    order = targets[namespace, "Deployment", "order"]["spec"]["template"]["spec"]
    pod_specs = {service: deepcopy(targets[namespace, "Deployment", service]["spec"]["template"]["spec"])
                 for service in ("order", "inventory")}
    if condition == "template-drift":
        inventory["containers"][0]["readinessProbe"]["periodSeconds"] = 99
    if condition == "args":
        order["containers"][0]["args"] = ["--spring.profiles.active=chaos"]
    if condition == "pod-env":
        pod_specs["order"]["containers"][0].setdefault("env", []).append({"name": "SPRING_PROFILES_ACTIVE"})

    read = cluster_reads({**legacy_declarations(), **targets}, set())
    requests = []

    def kube(*args):
        if args[-1].startswith("go-template="):
            _, ns, verb, kind, name, output, query = args
            assert (ns, verb, output) == (namespace, "get", "-o")
            if kind == "configmap":
                assert "{{$key}}" in query and "{{$value}}" not in query
                return "\n".join(targets[ns, "ConfigMap", name]["data"])
            service = name.removesuffix("-a").removesuffix("-b")
            if kind == "pod":
                assert "range .spec.containers" in query
                spec = pod_specs[service]
            else:
                assert kind == "deployment" and "range .spec.template.spec.containers" in query
                spec = targets[ns, "Deployment", service]["spec"]["template"]["spec"]
            container = next(item for item in spec["containers"] if item["name"] == service)
            assert '.args' in query and '.command' in query and 'range .env' in query and '.value' not in query
            return "\n".join([
                "container", *(["override"] if container.get("args") or container.get("command") else []),
                *(f"config:{item['configMapRef']['name']}" for item in container.get("envFrom", [])),
                *(f"env:{item['name']}" for item in container.get("env", [])),
                *("override" for item in spec.get("volumes", []) if item["name"] == "chaos-state"),
            ])
        return read(*args)

    def http(argv, **kwargs):
        ns, verb, pod, _, service = argv[4:9]
        assert verb == "exec" and "GET" in argv and not {"POST", "DELETE"} & set(argv)
        status = 200
        body = {"active": [], "release_active": []}
        if "/internal/chaos/v1/faults" in argv:
            path = "/internal/chaos/v1/faults"
            body = {"mode": "off", "latency_delay_ms": 0, "held_connections": 0}
        elif service in ("order", "inventory"):
            path = "/internal/chaos/v1/app-faults"
        else:
            path = "/api/chaos"
        requests.append((ns, pod, path))
        if ns == namespace and not chaos:
            status, body = 404, {}
        if ns == namespace and service == "order":
            if condition == "fault" and path.endswith("/faults"):
                status, body = 200, {"mode": "latency", "latency_delay_ms": 300, "held_connections": 0}
            if condition == "app-fault":
                status, body = (200, {"active": [{"kind": "latency"}], "release_active": []}
                                if path.endswith("/app-faults") else
                                {"mode": "off", "latency_delay_ms": 0, "held_connections": 0})
            if condition in ("404", "args", "pod-env"):
                status, body = 404, {}
        stdout = (f"{json.dumps(body)}\n{status}\n0.1" if service in ("order", "inventory")
                  else json.dumps({"status": status, "body": body, "http_seconds": 0.1}))
        return SimpleNamespace(returncode=0, stdout=stdout)

    monkeypatch.setattr(precheck.subprocess, "run", http)
    monkeypatch.setattr(precheck, "WORKLOAD_STABILITY_S", 0)
    kwargs = {"kubectl": kube, "check_processes": lambda: None}
    if condition in ("fault", "args", "pod-env") or (chaos and condition == "404"):
        with pytest.raises(RuntimeError, match="legacy single-harness fault active or unverified"):
            precheck.precheck([tmp_path], **kwargs)
    elif condition == "app-fault":
        with pytest.raises(RuntimeError, match="legacy application fault active or unverified"):
            precheck.precheck([tmp_path], **kwargs)
    else:
        precheck.precheck([tmp_path], **kwargs)
        assert (namespace, "order-b", "/internal/chaos/v1/faults") in requests
        assert ((namespace, "order-b", "/internal/chaos/v1/app-faults") in requests) is chaos
    assert not list(tmp_path.iterdir())
