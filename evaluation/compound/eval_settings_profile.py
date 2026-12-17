"""Capture, apply and restore the Phase 0 evaluation settings.

Autonomy limits also set the product's evaluation driver deadline and loop
window. The runtime ledger has a shared cost ceiling, a provider-attempt
limit, and a time ceiling (including quota waits). Size that ledger for four
workflow windows while retaining each workflow's own calls, cost and deadline.
"""

import argparse
from decimal import Decimal, DecimalException
import json
import math
import os
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired

import yaml

from liveprobe.app.config import AppConfig, current_lineup
from liveprobe.app.evaluation_settings import config_fingerprint, profile_limits

from .operator_policy import DEFAULT_RUN_CAP_SECONDS

WORKFLOW_DEADLINE_S = 3600
WORKFLOW_COST_FACTOR = 5
INCIDENT_WINDOWS = DEFAULT_RUN_CAP_SECONDS // WORKFLOW_DEADLINE_S
CONTROL_NAMESPACE = "liveprobe-system"
CONFIG_KEY = "config.yaml"
CONFIG_PATH = PurePosixPath("/etc/liveprobe") / CONFIG_KEY
CORE_DEPLOYMENT = "liveprobe-api"
CONFIG_CONSUMERS = {
    CORE_DEPLOYMENT: "api",
    "liveprobe-application-model-worker": "model-worker",
    "liveprobe-application-api": "api",
}


def baseline_profile(cfg):
    return {
        "same_cause_limit": cfg.autonomy.same_cause_limit,
        "max_cost_usd": cfg.workflows.max_cost_usd,
        "max_agent_calls": cfg.workflows.max_agent_calls,
        "incident_max_cost_usd": cfg.workflows.incident_max_cost_usd,
        "incident_max_attempts": cfg.workflows.incident_max_attempts,
    }


def expected_profile(baseline):
    budget = baseline["max_cost_usd"]
    calls = baseline["max_agent_calls"]
    same_cause = baseline["same_cause_limit"]
    levels = {"NORMAL", "COMPLEX"}
    if (set(budget) != levels or set(calls) != levels or type(same_cause) is not int or not 1 <= same_cause <= 5
            or any(type(n) is not int or n <= 0 for n in calls.values())
            or any(type(n) not in (int, float) or not math.isfinite(n) or n <= 0 for n in budget.values())):
        raise ValueError("invalid baseline limits")
    cost = {level: float(Decimal(str(amount)) * WORKFLOW_COST_FACTOR)
            for level, amount in budget.items()}
    incident_cost = float(Decimal(str(max(cost.values()))) * INCIDENT_WINDOWS)
    return {
        "autonomy": {"max_loops": 10, "max_minutes": 240, "same_cause_limit": same_cause},
        "workflows": {"deadline_s": WORKFLOW_DEADLINE_S, "max_cost_usd": cost,
                      "max_agent_calls": calls,
                      "incident_max_cost_usd": max(incident_cost, baseline.get("incident_max_cost_usd") or 0),
                      "incident_max_attempts": max(2 * INCIDENT_WINDOWS * max(calls.values()),
                                                   baseline.get("incident_max_attempts") or 0),
                      "incident_deadline_s": DEFAULT_RUN_CAP_SECONDS},
    }


def verify_profile(spec, live):
    try:
        expected = expected_profile(spec["evaluation_settings_baseline"])
    except (KeyError, TypeError, ValueError, DecimalException) as exc:
        raise RuntimeError("evaluation_settings_baseline is missing or invalid") from exc
    for section, settings in expected.items():
        for key, value in settings.items():
            if live.get(section, {}).get(key) != value:
                raise RuntimeError(f"evaluation settings profile mismatch: {section}.{key}")
    return expected


def verify_runtime_profile(spec, api, worker_digest):
    expected = verify_profile(spec, api.get("evaluation_profile", {}))
    baseline = spec["evaluation_settings_baseline"]
    if baseline.get("evaluation_config_hash") != api["config_hash"]:
        raise RuntimeError("running API evaluation config differs from the captured evaluation config")
    if baseline.get("application_worker_hash") != worker_digest:
        raise RuntimeError("running Application model worker settings differ from the captured baseline")
    return expected


def _config(raw):
    return AppConfig.model_validate(current_lineup(yaml.safe_load(raw) or {}))


def _render(raw, baseline):
    data = yaml.safe_load(raw) or {}
    for section, values in expected_profile(baseline).items():
        data[section] = {**(data.get(section) or {}), **values}
    return yaml.safe_dump(data, sort_keys=False)


def _mounted_configmap(kube, deployment, container):
    consumer = f"deployment/{deployment} container {container}"
    try:
        result = json.loads(kube("-n", CONTROL_NAMESPACE, "get", "deployment", deployment, "-o", "json"))
        spec = result["spec"]["template"]["spec"]
    except (RuntimeError, OSError, TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"could not inspect {consumer} for {CONFIG_PATH}") from exc

    mounts = [(PurePosixPath(mount["mountPath"]), mount)
              for candidate in spec["containers"] if candidate["name"] == container
              for mount in candidate.get("volumeMounts", [])]
    covering = [(path, mount) for path, mount in mounts if path == CONFIG_PATH or path in CONFIG_PATH.parents]
    if covering:
        # A more specific mount hides the corresponding file in a parent mount.
        path, mount = max(covering, key=lambda entry: len(entry[0].parts))
        source = next((volume.get("configMap") for volume in spec.get("volumes", [])
                       if volume["name"] == mount["name"]), None)
        if source and source.get("name") and not mount.get("subPathExpr"):
            projected_path = PurePosixPath(mount.get("subPath", "")) / CONFIG_PATH.relative_to(path)
            items = source.get("items") or [{"key": CONFIG_KEY, "path": CONFIG_KEY}]
            if any(item["key"] == CONFIG_KEY and PurePosixPath(item["path"]) == projected_path for item in items):
                return source["name"]
    raise RuntimeError(f"{consumer} does not mount ConfigMap key {CONFIG_KEY} at {CONFIG_PATH}")


def _evaluation_configmap(kube, expected=None):
    names = {deployment: _mounted_configmap(kube, deployment, container)
             for deployment, container in CONFIG_CONSUMERS.items()}
    name = expected if expected is not None else names[CORE_DEPLOYMENT]
    if any(mounted != name for mounted in names.values()):
        requirement = f"the captured ConfigMap {expected}" if expected is not None else "the same ConfigMap"
        details = ", ".join(f"deployment/{deployment} uses {mounted}" for deployment, mounted in names.items())
        raise RuntimeError(f"evaluation workloads must mount {requirement}: {details}")
    return name


def _captured_configmap(kube, state):
    name = state.get("configmap_name")
    if not isinstance(name, str) or not name:
        raise RuntimeError("recovery file is missing the captured ConfigMap name. "
                           "Reconcile the baseline before capturing a new recovery file.")
    return _evaluation_configmap(kube, name)


def _configmap(kube, name):
    try:
        result = json.loads(kube("-n", CONTROL_NAMESPACE, "get", "configmap", name, "-o", "json"))
        return result["metadata"]["uid"], result["data"][CONFIG_KEY]
    except (RuntimeError, OSError, TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"could not read ConfigMap {name} with {CONFIG_KEY} data") from exc


def _runtime(kube, product, targets):
    from .preflight import inspect_pods

    _, runtime = inspect_pods(kube, targets, product)
    return runtime["api"], runtime["application_worker"]["settings_digest"]


def capture(kube, product, targets):
    from .preflight import RUNTIME_ROLES

    images = {role: targets[role] for role in RUNTIME_ROLES}
    if images["api"]["namespace"] != CONTROL_NAMESPACE:
        raise RuntimeError("evaluation profile target must be the LiveProbe API namespace")
    name = _evaluation_configmap(kube)
    uid, raw = _configmap(kube, name)
    cfg = _config(raw)
    api, worker = _runtime(kube, product, images)
    if api.get("idle") is not True:
        raise RuntimeError("evaluation must be idle before capturing the baseline")
    baseline_hash = config_fingerprint(cfg)
    if api["config_hash"] != baseline_hash or api.get("evaluation_profile") != profile_limits(cfg):
        raise RuntimeError(f"running API does not match the baseline config in ConfigMap {name}")
    baseline = baseline_profile(cfg)
    rendered = _render(raw, baseline)
    baseline.update(config_hash=baseline_hash, evaluation_config_hash=config_fingerprint(_config(rendered)),
                    application_worker_hash=worker)
    return {"configmap_name": name, "configmap_uid": uid, "images": images, "baseline": raw, "evaluation": rendered,
            "evaluation_settings_baseline": baseline}


def _verify_runtime(state, mode, api, worker):
    if mode == "evaluation":
        verify_runtime_profile(state, api, worker)
    else:
        baseline = state["evaluation_settings_baseline"]
        expected_limits = profile_limits(_config(state["baseline"]))
        if api["config_hash"] != baseline["config_hash"] or api.get("evaluation_profile") != expected_limits:
            raise RuntimeError("running API does not match the captured baseline config")
        if worker != baseline["application_worker_hash"]:
            raise RuntimeError("running Application model worker settings differ from the captured baseline")
    return {"profile": mode, "config_hash": api["config_hash"], "evaluation_profile": api["evaluation_profile"],
            "application_worker_hash": worker}


def verify_state(kube, product, state, mode):
    name = _captured_configmap(kube, state)
    uid, raw = _configmap(kube, name)
    if uid != state["configmap_uid"] or raw != state[mode]:
        raise RuntimeError(f"ConfigMap {name} does not match the saved {mode} config")
    return _verify_runtime(state, mode, *_runtime(kube, product, state["images"]))


def transition(kube, product, state, mode):
    name = _captured_configmap(kube, state)
    uid, current = _configmap(kube, name)
    desired = state[mode]
    if uid != state["configmap_uid"] or current not in (state["baseline"], state["evaluation"]):
        raise RuntimeError(f"ConfigMap changed outside the captured baseline and evaluation profiles ({name})")
    try:
        api, worker = _runtime(kube, product, state["images"])
    except (RuntimeError, OSError, TimeoutExpired):
        if mode != "baseline":
            raise
        api, worker = {"idle": product.evaluation_idle()}, None
    if api.get("idle") is not True:
        raise RuntimeError("evaluation must be idle with no retained quarantine before changing the workload profile")
    baseline = state["evaluation_settings_baseline"]
    if mode == "evaluation" and (api["config_hash"] not in (baseline["config_hash"], baseline["evaluation_config_hash"])
                                 or worker != baseline["application_worker_hash"]):
        raise RuntimeError("running product settings changed since the baseline was captured")
    _captured_configmap(kube, state)
    if current == desired:
        expected_hash = baseline["evaluation_config_hash"] if mode == "evaluation" else baseline["config_hash"]
        if api.get("config_hash") == expected_hash:
            return _verify_runtime(state, mode, api, worker)
    else:
        # Bound the change to the captured ConfigMap and exact current config data.
        key = f"/data/{CONFIG_KEY}"
        patch = [{"op": "test", "path": "/metadata/uid", "value": uid},
                 {"op": "test", "path": key, "value": current}, {"op": "replace", "path": key, "value": desired}]
        kube("-n", CONTROL_NAMESPACE, "patch", "configmap", name, "--type=json", "--patch-file", "/dev/stdin",
             input=json.dumps(patch))
    # The profile changes Core autonomy and workflow limits. Application scoring uses unchanged settings.
    deployment = f"deployment/{CORE_DEPLOYMENT}"
    kube("-n", CONTROL_NAMESPACE, "rollout", "restart", deployment)
    kube("-n", CONTROL_NAMESPACE, "rollout", "status", deployment, "--timeout=10m", "--request-timeout=10m", timeout=620)
    return verify_state(kube, product, state, mode)


def _live(args):
    from evaluation.harness.fence import host_fence
    from .liveprobe_arm import k
    from .product_cli import Product

    product = Product(k)
    with host_fence():
        if args.capture:
            with args.capture.open(encoding="utf-8") as stream:
                spec = json.load(stream)
            state = capture(k, product, spec["images"])
            fd = os.open(args.state, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream)
            return {"evaluation_settings_baseline": state["evaluation_settings_baseline"]}
        with args.state.open(encoding="utf-8") as stream:
            state = json.load(stream)
        if args.verify_baseline:
            return verify_state(k, product, state, "baseline")
        return transition(k, product, state, "evaluation" if args.apply else "baseline")


def main():

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline_config", type=Path, nargs="?", help="render or inspect a local YAML file")
    parser.add_argument("--render-config", action="store_true")
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--capture", type=Path, metavar="SPEC", help="capture the running baseline and exact ConfigMap")
    commands.add_argument("--apply", action="store_true", help="apply the captured evaluation config and verify it")
    commands.add_argument("--restore", action="store_true", help="restore the captured baseline and verify it")
    commands.add_argument("--verify-baseline", action="store_true", help="check the running baseline without changing it")
    parser.add_argument("--state", type=Path, help="private recovery file written by --capture")
    args = parser.parse_args()
    if args.capture or args.apply or args.restore or args.verify_baseline:
        if args.state is None or args.baseline_config or args.render_config:
            parser.error("live profile commands require --state and take no local config arguments")
        print(json.dumps(_live(args), indent=2))
        return
    if args.baseline_config is None or args.state:
        parser.error("provide a local baseline config or a live profile command")
    data = args.baseline_config.read_text(encoding="utf-8")
    baseline = baseline_profile(_config(data))
    if args.render_config:
        print(_render(data, baseline), end="")
    else:
        print(json.dumps({"evaluation_settings_baseline": baseline}, indent=2))


if __name__ == "__main__":
    main()
