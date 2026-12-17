"""Read-only legacy evaluation audit and host fence for the 0014 upgrade."""
from __future__ import annotations

import argparse
import ast
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time
from types import SimpleNamespace

from evaluation.dev_rollout_case import VOLUME, VOLUME_NAME
from evaluation.jdbc_dev_manifest import POOL_CONFIG, POOL_KEY, POOL_READY

from .cases import REPO, case_pattern
from .fence import host_fence

CONTEXT = "rancher-desktop"
EVALUATION_PROCESS = (
    r"evaluation[./]harness( |$)|evaluation[./]harness[./]__main__"
    r"|evaluation[./]compound[./](liveprobe_arm|bench)"
    r"|(k8s_.*trial|k8s_dev_.*|matched_.*|calibrate_.*|oom_isolated_(launch|preflight))\.py"
    r"|evaluation\.(k8s_.*trial|k8s_dev_|matched_|calibrate_|oom_isolated_)"
    r"|(ki[0-9]{2}_[a-z_]+_fixture|ki10_product_access|kw07_node_pressure_fixture)\.py"
    r"|evaluation\.(ki[0-9]{2}_[a-z_]+_fixture|ki10_product_access|kw07_node_pressure_fixture)"
    r"|(run-case|p15-(live|hitm)-verify|p18-campaign-(run|supervise)|family2_(live|opaque|integration|transaction)|verify-inventory-chaos)\.py"
    r"|chaos/(inject|selftest)\.sh|eval-real\.sh|e2e-mvp0\.sh|python[^ ]* .*app\.evalrun run"
)
API_DEPLOYMENT = ("-n", "liveprobe-system", "deployment/liveprobe-api")
# P15's default outputs and the local evidence area used by the dev trials.
# The harness and compound CLIs require a store or out path from the caller.
LIVE_OUTPUT_ROOTS = (".e2e-tmp/revamp-p15/live10", ".e2e-tmp/revamp-p15/hitm", ".hermes/evidence")
WORKLOAD_STABILITY_S = 30
RECENT_CRASH_S = 120
LEGACY_FAULT_WORKER = "k8s-fault-worker/1 (chaos/run-case.py KAN-71 logic)"


class _KubernetesNotFound(RuntimeError):
    pass


def _kubectl(*args, timeout=30):
    result = subprocess.run(["kubectl", "--context", CONTEXT, "--request-timeout=20s", *args],
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        if len(args) >= 5 and args[0] == "-n" and args[2] == "get":
            kind, name = args[3:5]
            resource = {"deployment": "deployments.apps", "service": "services"}.get(kind)
            if resource and result.stderr.removesuffix("\n") == (
                    f'Error from server (NotFound): {resource} "{name}" not found'):
                raise _KubernetesNotFound("Kubernetes read failed during upgrade precheck")
        raise RuntimeError("Kubernetes read failed during upgrade precheck")
    return result.stdout.strip()


def _assert_no_legacy_process():
    result = subprocess.run(["pgrep", "-f", EVALUATION_PROCESS], capture_output=True, text=True, timeout=10)
    if result.returncode != 1:
        raise RuntimeError("evaluation process is running or its absence could not be verified")


def _legacy_fields(namespace: str, target: str, kubectl) -> dict:
    container = f'.spec.template.spec.containers[?(@.name=="{target}")]'
    deployment_fields = {
        "uid": ".metadata.uid",
        "generation": ".metadata.generation",
        "observed": ".status.observedGeneration",
        "updated": ".status.updatedReplicas",
        "ready": ".status.readyReplicas",
        "available": ".status.availableReplicas",
        "replicas": ".spec.replicas",
        "image": container + ".image",
        "memory": container + ".resources.limits.memory",
        "restartedAt": r".spec.template.metadata.annotations.kubectl\.kubernetes\.io/restartedAt",
        "planRestartedAt": r".spec.template.metadata.annotations.liveprobe\.io/restarted-at",
    }
    query = r'{"|"}'.join(f"{{{path}}}" for path in deployment_fields.values())
    values = {}
    errors = []
    for kind, projection in (("deployment", query), ("service", "{.spec.selector}")):
        try:
            values[kind] = kubectl("-n", namespace, "get", kind, target, "-o", f"jsonpath={projection}")
        except _KubernetesNotFound:
            pass
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            errors.append(exc)
    if errors:
        raise errors[0]

    fields = {}
    if "deployment" in values:
        fields.update(zip(deployment_fields, values["deployment"].split("|"), strict=True))
        for key in ("generation", "observed", "updated", "ready", "available", "replicas"):
            fields[key] = int(fields[key] or 0)
        for key in ("memory", "restartedAt", "planRestartedAt"):
            fields[key] = fields[key] or None
    if "service" in values:
        fields["selector"] = json.loads(values["service"] or "{}")
    return fields


def _assert_no_target_workloads(namespace, name, labels, kubectl):
    selector = ",".join(f"{label}={value}" for label, value in sorted(labels.items()))
    for kind, description in (("pods", "Pods"), ("statefulsets", "StatefulSets"),
                              ("deployments", "Deployments"), ("replicasets", "ReplicaSets")):
        if kubectl("-n", namespace, "get", kind, "-l", selector, "-o", "name"):
            raise RuntimeError(f"absent target has {description}: {namespace}/{name}")


def _runner_constants(path: Path, *names):
    assignments = ast.parse(path.read_text()).body
    return tuple(next(ast.literal_eval(node.value) for node in assignments if isinstance(node, ast.Assign)
                      and any(isinstance(key, ast.Name) and key.id == name for key in node.targets))
                 for name in names)


def _target_requirements(root: Path, p18_targets) -> tuple[dict, set]:
    """Read case targets and the declared memory and absence requirements."""
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("upgrade precheck requires PyYAML from the LiveProbe Python environment") from exc

    try:
        legacy_ns, chaos_targets = _runner_constants(root / "chaos/run-case.py", "NS", "TARGETS")
        p15_targets = set()
        for directory in (root / "chaos/cases", root / "chaos/cases-new"):
            files = list(directory.glob(case_pattern(directory)))
            if not files:
                raise RuntimeError("legacy evaluation case catalog is missing")
            p15_targets.update(json.loads(path.read_text())["target"] for path in files)
        single_targets = {(ns, name) for ns in (legacy_ns, "dev") for name in chaos_targets}
        targets = p18_targets | single_targets | {(ns, name) for ns in (legacy_ns, "dev") for name in p15_targets}

        dev = json.loads((root / "deploy/environments/apps.json").read_text())["items"]
        specs = {(obj["metadata"]["namespace"], obj["kind"], obj["metadata"]["name"]): obj["spec"]
                 for obj in [*dev, *_target_manifest(root)] if obj["kind"] in ("Deployment", "Service")}
        requirements = {}
        for namespace, name in sorted(targets):
            containers = specs[namespace, "Deployment", name]["template"]["spec"]["containers"]
            container = next(row for row in containers if row["name"] == name)
            requirements[namespace, name] = {
                "selector": specs[namespace, "Service", name]["selector"],
                "memory_required": bool(container.get("resources", {}).get("limits", {}).get("memory")),
            }
        return requirements, single_targets
    except (KeyError, StopIteration, SyntaxError, yaml.YAMLError) as exc:
        raise RuntimeError("unable to read legacy evaluation targets and deployment declarations") from exc


def _assert_no_compound_leftovers(kubectl):
    from evaluation.compound.k8s import SCENARIOS, object_identities

    possible = set().union(*(object_identities(scenario, "dev") for scenario in SCENARIOS))
    for kind, namespace, name in sorted(possible):
        if kubectl("-n", namespace, "get", kind, name, "--ignore-not-found", "-o", "name"):
            raise RuntimeError(f"legacy compound object remains: {namespace}/{kind}/{name}")
    names = kubectl("-n", "dev", "get", "job,pod,replicaset", "-o", "name").splitlines()
    if any(name.split("/", 1)[-1].startswith(("shop-", "partner-feed-sync-")) for name in names):
        raise RuntimeError("legacy generated compound object remains")


def _target_manifest(root: Path):
    import yaml

    return [obj for obj in yaml.safe_load_all((root / "deploy/base/target/target.yaml").read_text()) if obj]


FAMILY2_LEASES = r'jsonpath={range .items[*]}{.metadata.namespace}{"/"}{.metadata.name}{"\n"}{end}'


def _assert_family2_baseline(root: Path, kubectl):
    transaction = runpy.run_path(str(root / "scripts/family2_transaction.py"))
    # The Family 2 protocol holds its Lease for the whole transaction and deliberately keeps it when a fault write is
    # uncertain or the rollback is incomplete ("Lease retained; manual recovery required"). A Lease in any namespace
    # therefore means an unfinished or unrestored transaction; no Lease anywhere means none is pending.
    for entry in kubectl("get", "lease", "--all-namespaces", "-o", FAMILY2_LEASES).splitlines():
        if entry.rsplit("/", 1)[-1] == transaction["LEASE"]:
            raise RuntimeError(f"legacy Family 2 lease remains: {entry}")
    for namespace, kind, name in transaction["OBJECTS"]:
        if kind not in ("deployment", "configmap"):
            raise RuntimeError("unsupported legacy Family 2 transaction target")
    # The Deployment is covered by the rollout, Pod and runtime fault checks. The Prometheus ConfigMap is not compared
    # with the repository base: the live overlay legitimately renders it differently (dev/prd scopes), so equality
    # only reports environment drift. Without a Lease no Family 2 write to it can be pending.


KW03_CLAIM = '{.metadata.name}{"|"}{.spec.template.spec.volumes[0].persistentVolumeClaim.claimName}'


def _assert_no_kw03_leftovers(kubectl):
    """KW-03 is a prepared, persistent dev fixture (`evaluation/k8s_dev_volume_fixture.py`): its Deployment, the ready
    and unprovisioned claims and the unprovisioned PV stay between runs. A run injects the fault by pointing the
    Deployment's claim at the unprovisioned PVC and restores it afterwards, so the only leftover is that claim."""
    # The name prefix tells "not provisioned" (empty output) apart from a Deployment whose claim cannot be read.
    found = kubectl("-n", "dev", "get", "deployment", VOLUME.workload, "--ignore-not-found", "-o", f"jsonpath={KW03_CLAIM}")
    if not found:
        return
    name, _, claim = found.partition("|")
    if name != VOLUME.workload or claim != VOLUME.healthy:
        raise RuntimeError(f"legacy KW-03 fault remains: dev/deployment/{VOLUME.workload} claims {claim or 'nothing'}")


def _assert_pool_baseline(kubectl):
    # The fixture is optional. Project just the declared, non-credential key.
    query = f'{{.metadata.name}}{{"="}}{{.data.{POOL_KEY}}}'
    current = kubectl("-n", "dev", "get", "configmap", POOL_CONFIG, "--ignore-not-found", "-o", f"jsonpath={query}")
    if current and current != f"{POOL_CONFIG}={POOL_READY[POOL_KEY]}":
        raise RuntimeError(f"legacy evaluation baseline differs for dev/ConfigMap/{POOL_CONFIG}")


def _profile_markers(namespace, kind, name, service, kubectl):
    spec = ".spec.template.spec" if kind == "deployment" else ".spec"
    # Only names and presence flags leave kubectl. Command/args, env values
    # and Secret data can contain credentials and are never emitted.
    query = ('{{range ' + spec + '.containers}}{{if eq .name "' + service + '"}}'
             'container{{"\\n"}}{{if or .command .args}}override{{"\\n"}}{{end}}'
             '{{range .env}}env:{{.name}}{{"\\n"}}{{end}}'
             '{{range .envFrom}}{{if or .prefix .secretRef (not .configMapRef)}}override{{"\\n"}}'
             '{{else}}config:{{.configMapRef.name}}{{"\\n"}}{{end}}{{end}}{{end}}{{end}}'
             '{{range ' + spec + '.volumes}}{{if eq .name "chaos-state"}}override{{"\\n"}}{{end}}{{end}}')
    return sorted(kubectl("-n", namespace, "get", kind, name, "-o", f"go-template={query}").splitlines())


def _default_profile(root, namespace, service, pod, kubectl):
    # The pinned base images use Spring's default profile with these declarations.
    # Other deployment shapes, including the enabled dev baseline, need a 200 receipt.
    if namespace != "liveprobe-target" or service not in ("order", "inventory"):
        return False
    objects = _target_manifest(root)
    deployment = next(obj for obj in objects if obj["kind"] == "Deployment" and obj["metadata"]["name"] == service)
    container = next(row for row in deployment["spec"]["template"]["spec"]["containers"] if row["name"] == service)
    config = f"{service}-config"
    markers = sorted(["container", f"config:{config}", *(f"env:{row['name']}" for row in container.get("env", []))])
    if any(_profile_markers(namespace, kind, name, service, kubectl) != markers
           for kind, name in (("deployment", service), ("pod", pod))):
        return False
    declared = next(obj["data"] for obj in objects if obj["kind"] == "ConfigMap" and obj["metadata"]["name"] == config)
    keys = '{{range $key, $value := .data}}{{$key}}{{"\\n"}}{{end}}'
    actual = kubectl("-n", namespace, "get", "configmap", config, "-o", f"go-template={keys}").splitlines()
    return sorted(actual) == sorted(declared)


def _controllers(owner_references, kind):
    return {ref["uid"] for ref in json.loads(owner_references or "[]")
            if ref["kind"] == kind and ref.get("controller") is True}


def _namespace_workloads(namespace, kubectl):
    # Project metadata and status only. Avoid container environment and status messages.
    owner_records = kubectl("-n", namespace, "get", "replicasets", "-o", (
        r'jsonpath={range .items[*]}{.metadata.uid}{"|"}{.metadata.ownerReferences}{"\n"}{end}'
    ))
    replica_sets = {uid: _controllers(owners, "Deployment")
                    for uid, owners in (row.split("|") for row in owner_records.splitlines())}
    container_fields = (
        r'{.name}{","}{.ready}{","}{.restartCount}{","}{.state.running.startedAt}{","}'
        r'{.state.waiting.reason}{","}{.state.terminated.reason}{","}{.lastState.terminated.reason}{","}'
        r'{.lastState.terminated.exitCode}{","}{.lastState.terminated.finishedAt}{";"}'
    )
    query = (
        r'{range .items[*]}{.metadata.name}{"|"}{.metadata.uid}{"|"}{.metadata.deletionTimestamp}{"|"}'
        r'{.status.phase}{"|"}{.status.conditions[?(@.type=="Ready")].status}{"|"}'
        r'{.metadata.labels}{"|"}{.metadata.ownerReferences}{"|"}'
        + '{range .status.containerStatuses[*]}' + container_fields + '{end}{"|"}'
        + '{range .status.initContainerStatuses[*]}' + container_fields + r'{end}{"\n"}{end}'
    )
    output = kubectl("-n", namespace, "get", "pods", "-o", f"jsonpath={query}")
    pods = {}
    for row in output.splitlines():
        name, uid, deletion, phase, ready, labels, owners, containers, init_containers = row.split("|")
        pods[name] = {
            "uid": uid, "deleting": bool(deletion), "phase": phase, "ready": ready == "True",
            "labels": json.loads(labels or "{}"), "owners": _controllers(owners, "ReplicaSet"),
            "containers": containers, "init_containers": init_containers,
        }
    return replica_sets, pods


def _matches_selector(pod, selector):
    return bool(selector) and all(pod["labels"].get(key) == value for key, value in selector.items())


def _container_restarts(statuses, recent_since, *, init=False):
    restarts = {}
    for status in statuses.rstrip(";").split(";") if statuses else ():
        name, ready, count, running, waiting, terminated, last_reason, exit_code, finished = status.split(",")
        healthy = (init and terminated == "Completed") or (ready == "true" and running and not terminated)
        if not name or name in restarts or not count.isdecimal() or waiting or not healthy:
            raise ValueError("unhealthy container")
        if last_reason in {"OOMKilled", "CrashLoopBackOff", "Error"} or exit_code not in {"", "0"}:
            finished_at = datetime.fromisoformat(finished.replace("Z", "+00:00"))
            if finished_at.tzinfo is None or finished_at.timestamp() >= recent_since:
                raise ValueError("recent container crash")
        restarts[name] = int(count)
    return restarts


def _assert_ready_endpoints(namespace, service, pod_uids, kubectl):
    query = (
        r'{range .items[*].endpoints[*]}{.conditions.ready}{"|"}{.conditions.terminating}{"|"}'
        r'{.targetRef.kind}{"|"}{.targetRef.uid}{"|"}{.addresses[0]}{"\n"}{end}'
    )
    output = kubectl("-n", namespace, "get", "endpointslices", "-l", f"kubernetes.io/service-name={service}",
                     "-o", f"jsonpath={query}")
    ready_uids = set()
    for row in output.splitlines():
        ready, terminating, kind, uid, address = row.split("|")
        if ready == "true" and terminating != "true":
            if kind != "Pod" or not address or uid not in pod_uids:
                raise RuntimeError(f"legacy Service has an unexpected ready endpoint for {namespace}/{service}")
            ready_uids.add(uid)
    if not ready_uids:
        raise RuntimeError(f"legacy Service has no ready endpoints for {namespace}/{service}")


def _workload_state(namespace, service, fields, requirement, namespace_state, kubectl, recent_since):
    replica_sets, pods = namespace_state
    uid = fields.get("uid")
    if uid:
        owners = {rs for rs, deployments in replica_sets.items() if uid in deployments}
        owned = {name: pod for name, pod in pods.items() if pod["owners"] & owners}
    else:
        owned = {name: pod for name, pod in pods.items() if _matches_selector(pod, requirement["selector"])}
    state = {}
    try:
        for name, pod in owned.items():
            # A terminating Pod is outside the ready set and its replacement is checked.
            if pod["deleting"]:
                continue
            containers = _container_restarts(pod["containers"], recent_since)
            init = _container_restarts(pod["init_containers"], recent_since, init=True)
            if not pod["uid"] or pod["phase"] != "Running" or not pod["ready"] or not containers:
                raise ValueError("unhealthy Pod")
            state[name] = pod["uid"], containers, init
    except ValueError as exc:
        raise RuntimeError(f"legacy workload state active or unverified for {namespace}/{service}") from exc

    if uid and "selector" in fields:
        selector = fields["selector"]
        selected = {name for name, pod in pods.items()
                    if not pod["deleting"] and _matches_selector(pod, selector)}
        if len(state) != fields["replicas"]:
            raise RuntimeError(f"legacy Deployment ready Pod count differs from desired replicas for {namespace}/{service}")
        if selected != state.keys():
            raise RuntimeError(f"legacy Service selector does not match the Deployment's ready Pods for {namespace}/{service}")
        _assert_ready_endpoints(namespace, service, {identity[0] for identity in state.values()}, kubectl)
    return state


def _assert_rollout(namespace, service, fields, requirement):
    if "uid" not in fields:
        return
    if (not fields["uid"] or fields["generation"] <= 0 or fields["observed"] != fields["generation"]
            or fields["replicas"] <= 0
            or any(fields[key] != fields["replicas"] for key in ("updated", "ready", "available"))):
        raise RuntimeError(f"legacy Deployment is not fully rolled out for {namespace}/{service}")
    if requirement["memory_required"] and not fields["memory"]:
        raise RuntimeError(f"legacy Deployment lacks a required memory limit for {namespace}/{service}")


def _assert_no_timed_intent(namespace, service, pod, kubectl):
    # Controllers report timed faults as off. The bootstrap guard uses this
    # durable file across restarts. Test for it without exporting its contents.
    script = ('set -eu\nstate=${CHAOS_STATE_DIR:?}\n'
              'test -d "$state" && test -x "$state" && '
              'test ! -e "$state/intent.json" && test ! -L "$state/intent.json"')
    try:
        kubectl("-n", namespace, "exec", pod, "-c", service, "--", "sh", "-c", script)
    except RuntimeError as exc:
        raise RuntimeError(f"legacy timed fault intent active or unverified for {namespace}/{service}/{pod}") from exc


def _chaos_disabled(root, namespace, service, pod, kubectl):
    if namespace == "liveprobe-target":
        return _default_profile(root, namespace, service, pod, kubectl)

    # A released image may omit the route. Verify its live configuration
    # without returning any environment values or writing into the Pod.
    script = (
        'case "${RELEASE_FAULTS:-}" in ""|"{}"|"[]") ;; *) exit 1;; esac\n'
        'case ",${SPRING_PROFILES_ACTIVE:-},${SPRING_PROFILES_INCLUDE:-}," in *,chaos,*) exit 1;; esac\n'
        'if [ -n "${CHAOS_STATE_DIR:-}" ]; then\n'
        '  test -x "$CHAOS_STATE_DIR" && test ! -e "$CHAOS_STATE_DIR/intent.json" && '
        'test ! -L "$CHAOS_STATE_DIR/intent.json" || exit 1\n'
        'fi\n'
        'if [ -n "${FAULT_STATE_DIR:-}" ]; then\n'
        '  test -x "$FAULT_STATE_DIR" && test ! -e "$FAULT_STATE_DIR/faults.json" && '
        'test ! -L "$FAULT_STATE_DIR/faults.json" || exit 1\n'
        'fi\nprintf disabled'
    )
    try:
        return kubectl("-n", namespace, "exec", pod, "-c", service, "--", "sh", "-c", script) == "disabled"
    except RuntimeError:
        return False


def _assert_no_runtime_faults(root, current, requirements, p18_targets, single_targets, kubectl):
    runner = runpy.run_path(str(root / "scripts/p18-campaign-run.py"))
    harness = runner["Harness"]

    class StatusReader(harness):
        def __init__(self, namespace, pod):
            self.args = SimpleNamespace(context=CONTEXT)
            self.ns = namespace
            self.pod = pod

        def active_pod(self, name):
            return self.pod

    def transport_ok(state):
        return state.get("transport_exit") == 0 and not state.get("error")

    recent_since = time.time() - RECENT_CRASH_S
    namespaces = sorted({namespace for namespace, _ in current})

    def sample(targets):
        workloads = {namespace: _namespace_workloads(namespace, kubectl) for namespace in namespaces}
        return {key: _workload_state(*key, fields, requirements[key], workloads[key[0]], kubectl, recent_since)
                for key, fields in targets.items()}

    initial = sample(current)
    sampled_at = time.monotonic()
    for (namespace, service), pods in initial.items():
        key = namespace, service
        for pod in pods:
            reader = StatusReader(namespace, pod)
            single = key in single_targets
            if single:
                state = reader.local(service, "/internal/chaos/v1/faults", method="GET")
                body = state.get("body")
                off = (state.get("status") == 200 and isinstance(body, dict) and body.get("mode") == "off"
                       and all(type(body.get(field)) is int and body[field] == 0
                               for field in ("held_connections", "latency_delay_ms")))
                disabled = (transport_ok(state) and state.get("status") == 404
                            and _chaos_disabled(root, namespace, service, pod, kubectl))
                if not disabled and not (transport_ok(state) and off):
                    raise RuntimeError(f"legacy single-harness fault active or unverified for {namespace}/{service}/{pod}")
                if disabled and key not in p18_targets:
                    continue
            if single or key in p18_targets:
                state = reader.chaos(service, method="GET")
                clear = transport_ok(state) and (
                    runner["chaos_clear"](state) or (state.get("status") == 404
                    and (disabled if single else _chaos_disabled(root, namespace, service, pod, kubectl))))
                if not clear:
                    source = "P18" if key in p18_targets else "application"
                    raise RuntimeError(f"legacy {source} fault active or unverified for {namespace}/{service}/{pod}")
            if single and not disabled:
                _assert_no_timed_intent(namespace, service, pod, kubectl)

    if not initial:
        return
    time.sleep(max(0, WORKLOAD_STABILITY_S - (time.monotonic() - sampled_at)))
    refreshed = {}
    for key, before in current.items():
        fields = _legacy_fields(*key, kubectl)
        _assert_rollout(*key, fields, requirements[key])
        if any(fields.get(field) != before.get(field) for field in ("uid", "generation", "selector")):
            raise RuntimeError(f"legacy workload changed during the precheck for {'/'.join(key)}")
        refreshed[key] = fields
    for key, after in sample(refreshed).items():
        if after != initial[key]:
            raise RuntimeError(f"legacy workload pods or restarts changed for {'/'.join(key)}")


def _assert_journal(path: Path, data, fields: dict, kubectl) -> None:
    if not isinstance(data, dict) or not (
        data.get("state") in ("restored", "settled") or data.get("baseline_restored") is True
    ):
        raise RuntimeError(f"unrestored evaluation evidence: {path}")
    snapshots = []
    if isinstance(data.get("snapshot"), dict):
        snapshots.append(data["snapshot"])
    if isinstance(data.get("spec_before"), dict):
        snapshots.append(data["spec_before"])
    if not snapshots and data.get("baseline") != "absent":
        raise RuntimeError(f"evaluation evidence has no recorded baseline: {path}")
    for snapshot in snapshots:
        for target, baseline in snapshot.items():
            if target not in fields or not isinstance(baseline, dict) or not baseline:
                raise RuntimeError(f"unrecognized evaluation baseline: {path}")
            if any(key not in fields[target] or fields[target][key] != value for key, value in baseline.items()):
                raise RuntimeError(f"live evaluation target differs from recorded baseline: {path}")
    if reserved := data.get("reserved_baseline"):
        from .real import K8sFaultWorker

        for row in reserved:
            kind, name = row["kind"], row["name"]
            if kind not in ("Deployment", "Service") or name not in K8sFaultWorker.TARGETS or row["namespace"] != "dev":
                raise RuntimeError(f"invalid recorded evaluation target: {path}")
            obj = json.loads(kubectl("-n", "dev", "get", kind, name, "-o", "json"))
            if obj["metadata"]["uid"] != row["uid"] or any(
                    K8sFaultWorker._field(obj, field) != value for field, value in row["fields"].items()):
                raise RuntimeError(f"live evaluation target differs from reserved baseline: {path}")
    if data.get("baseline") == "absent":
        resources = data.get("mutable_resources")
        if not isinstance(resources, list) or not resources:
            raise RuntimeError(f"evaluation evidence has no recorded targets: {path}")
        for obj in resources:
            kind, namespace, name = (obj[key] for key in ("kind", "namespace", "name"))
            if kind not in {"ConfigMap", "CronJob", "Deployment", "Job", "LimitRange", "NetworkPolicy", "Pod",
                            "Service", "StatefulSet"} or namespace != "dev" or not name or name.startswith("-"):
                raise RuntimeError(f"invalid recorded evaluation target: {path}")
            if kubectl("-n", namespace, "get", kind, name, "--ignore-not-found", "-o", "name"):
                raise RuntimeError(f"recorded disposable evaluation target remains: {path}")


def _settlement_target(path, case_id, row, start, reference_root):
    manifest_path = path.with_name("manifest.json")
    manifest = _evidence_json(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    records = (row, start, manifest, manifest.get("extra") or {})
    namespaces = {record["namespace"] for record in records if "namespace" in record}
    targets = {record["target"] for record in (row, start) if "target" in record}
    manifest_ids = {record["manifest_id"] for record in (row, start, manifest) if "manifest_id" in record}
    if len(manifest_ids) > 1:
        raise RuntimeError(f"settlement ledger row belongs to another manifest: {path}")
    for directory in ("cases", "cases-new"):
        case_file = reference_root / "chaos" / directory / f"{case_id}.yaml"
        if case_file.is_file():
            raw = case_file.read_bytes()
            pin = manifest.get("catalog", {}).get("cases", {}).get(case_id, {}).get("file_sha256")
            if pin and hashlib.sha256(raw).hexdigest() != pin:
                raise RuntimeError(f"settlement case differs from recorded manifest: {path} {case_id}")
            targets.add(json.loads(raw)["target"])
    # This worker inherited chaos/run-case.py's namespace before execution
    # fingerprints were recorded. Later versions reused the ID in dev.
    if (not namespaces and manifest.get("mode") == "real" and manifest.get("fault_worker") == LEGACY_FAULT_WORKER
            and "execution" not in manifest and row.get("manifest_id")
            and row["manifest_id"] == manifest.get("manifest_id")):
        namespace, = _runner_constants(reference_root / "chaos/run-case.py", "NS")
        namespaces.add(namespace)
    if len(namespaces) != 1 or len(targets) != 1:
        raise RuntimeError(f"cannot resolve settlement target: {path} {case_id}")
    return next(iter(namespaces)), next(iter(targets))


def _evidence_json(text):
    def reject_constant(value):
        raise json.JSONDecodeError("non-standard JSON constant", value, 0)

    return json.loads(text, parse_constant=reject_constant)


def _assert_ledger(path: Path, requested, absent, reference_root):
    open_attempts = set()
    starts = {}
    settled = set()
    previous = None
    with path.open(encoding="utf-8") as source:
        for line in source:
            row = _evidence_json(line)
            if not isinstance(row, dict):
                raise RuntimeError(f"invalid evaluation ledger row: {path}")
            kind = row.get("kind")
            baseline = row.get("baseline")
            restore = row.get("restore")
            reason = row.get("reason")
            failure = None
            if reason == "invalid_unsettled_write" or (
                    isinstance(baseline, dict) and baseline.get("reason") == "invalid_unsettled_write"):
                raise RuntimeError(f"recorded evaluation restore failure: {path}")
            if row.get("baseline_restored") is False or reason == "baseline_restore_failed":
                failure = "recorded evaluation restore failure"
            elif ("restore" in row or {"case", "target", "mode", "started_at"} <= row.keys()) and (
                    not isinstance(restore, dict) or restore.get("ok") is not True):
                failure = "P15 result lacks baseline restore proof"
            elif kind == "done" and (not isinstance(baseline, dict) or baseline.get("ok") is not True):
                failure = "evaluation ledger lacks baseline proof"

            start = {}
            if kind in ("start", "done"):
                key = tuple(row[k] for k in ("case_id", "arm_id", "attempt"))
                if kind == "start":
                    open_attempts.add(key)
                    starts[key] = row
                else:
                    open_attempts.discard(key)
                    start = starts.pop(key, {})
            if not failure:
                previous = None
                continue

            explicit_restore_failure = (
                row.get("baseline_restored") is False
                or (kind == "stop" and reason == "baseline_restore_failed")
                or (kind == "done" and isinstance(baseline, dict) and baseline.get("ok") is False
                    and any(isinstance(error, str) and error.strip()
                            for error in (baseline.get("error"), baseline.get("error_type"))))
            )
            if row.get("status") == "interrupted" or not explicit_restore_failure:
                raise RuntimeError(f"{failure}: {path}")

            case_id = row.get("case_id", row.get("case"))
            attempt = row.get("attempt")
            # The historical scheduler emitted this stop directly after the
            # failed done row, repeating its identity except for the attempt.
            if (kind == "stop" and reason == "baseline_restore_failed" and previous
                    and not {"namespace", "target"} & row.keys()
                    and case_id == previous["case_id"] and row.get("arm_id") == previous["arm_id"]
                    and row.get("manifest_id") == previous.get("manifest_id")
                    and ("attempt" not in row or (type(attempt) is int and attempt == previous["attempt"]))):
                previous = None
                continue
            receipt = case_id, attempt
            if type(attempt) is not int or receipt not in requested or receipt in settled:
                raise RuntimeError(f"{failure}: {path}")
            target = _settlement_target(path, case_id, row, start, reference_root)
            if target not in absent:
                raise RuntimeError(f"{failure}: {path}; settlement target is not absent: {'/'.join(target)}")
            settled.add(receipt)
            previous = row if kind == "done" else None
    if open_attempts:
        raise RuntimeError(f"evaluation ledger contains open attempts: {path}")
    return settled


def _assert_legacy_case_file(path: Path, row) -> None:
    if not isinstance(row, dict):
        return
    if "restoration" not in row and not {"id", "service", "started_at", "state"} <= row.keys():
        return
    if path.name == "progress.json":
        raise RuntimeError(f"P18 attempt has no result: {path}")
    restoration, drain = row.get("restoration"), row.get("drain")
    if not isinstance(restoration, dict) or restoration.get("verified") is not True:
        raise RuntimeError(f"P18 result lacks baseline restore proof: {path}")
    if not isinstance(drain, dict) or drain.get("verified") is not True:
        raise RuntimeError(f"P18 result lacks drain proof: {path}")


def _default_output_roots(repo):
    archive = (repo / "docs/evidence").resolve()
    for directory in LIVE_OUTPUT_ROOTS:
        root = repo / directory
        try:
            root.stat()
        except FileNotFoundError:
            continue
        if not root.resolve().is_relative_to(archive):
            yield root


def _assert_evidence(roots, fields, kubectl, settlements, absent, reference_root):
    scanned_ledgers = set()
    accepted = set()

    def walk_error(exc):
        raise RuntimeError("unable to inspect evaluation output folders") from exc

    for root in roots:
        if not root.is_dir():
            raise RuntimeError(f"evaluation output root is unavailable: {root}")
        for dirname, dirs, files in os.walk(root, onerror=walk_error):
            dirs.sort()
            names = set(files)
            for name in sorted(names):
                path = Path(dirname) / name
                try:
                    if path.suffix == ".json":
                        data = _evidence_json(path.read_text(encoding="utf-8"))
                        if name == "dev-k8s-fault-active.json":
                            raise RuntimeError(f"unrestored evaluation evidence: {path}")
                        if name in {"baseline-quarantine.json", "fault-journal.json"} or (
                                name == "active.json" and {"runner.lock", "results.jsonl"} & names):
                            _assert_journal(path, data, fields, kubectl)
                        elif name == "result.json" or (name == "progress.json" and "result.json" not in names):
                            _assert_legacy_case_file(path, data)
                    elif name == "results.jsonl" or (name == "progress.jsonl" and "manifest.json" in names):
                        ledger = path.resolve()
                        if ledger in scanned_ledgers:
                            continue
                        scanned_ledgers.add(ledger)
                        requested = settlements.get(ledger, {})
                        accepted.update((ledger, case, attempt) for case, attempt in
                                        _assert_ledger(ledger, requested, absent, reference_root))
                    elif path.suffix == ".jsonl":
                        with path.open(encoding="utf-8") as source:
                            for line in source:
                                _evidence_json(line)
                except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                    raise RuntimeError(f"unreadable or invalid evaluation evidence: {path}") from exc
    for ledger, requested in settlements.items():
        for (case, attempt), display_path in requested.items():
            if (ledger, case, attempt) not in accepted:
                raise RuntimeError(f"settlement matches no recorded restore failure: {display_path} {case} {attempt}")


def precheck(roots, *, kubectl=None, check_processes=None, reference_root=REPO, settled_ledgers=()):
    kubectl = kubectl or _kubectl
    settlements = {}
    for path, case, attempt in settled_ledgers:
        settlements.setdefault(Path(path).resolve(), {})[case, attempt] = path
    (check_processes or _assert_no_legacy_process)()
    _assert_no_compound_leftovers(kubectl)
    sandbox, = _runner_constants(reference_root / "scripts/p15-hitm-verify.py", "NS")
    if kubectl("get", "namespace", sandbox, "--ignore-not-found", "-o", "name"):
        raise RuntimeError(f"legacy P15 sandbox namespace remains: {sandbox}")
    p18_cases = runpy.run_path(str(reference_root / "scripts/p18-campaign-catalog.py"))["cases"]()
    p18_targets = {(row["namespace"], row["service"]) for row in p18_cases}
    requirements, single_targets = _target_requirements(reference_root, p18_targets)
    current = {}
    absent = set()
    missing = {}
    for (namespace, name), requirement in requirements.items():
        key = namespace, name
        fields = _legacy_fields(namespace, name, kubectl)
        if not fields:
            _assert_no_target_workloads(namespace, name, requirement["selector"], kubectl)
            absent.add(key)
            continue
        current[key] = fields
        if "uid" not in fields:
            missing[key] = "Deployment"
        elif "selector" not in fields:
            missing[key] = "Service"
    if absent:
        print("absent targets: " + ", ".join(f"{ns}/{name}" for ns, name in sorted(absent)), flush=True)
    journal_keys = {"image", "replicas", "memory", "restartedAt", "planRestartedAt", "selector"}
    journal_fields = {name: {key: value for key, value in fields.items() if key in journal_keys}
                      for (namespace, name), fields in current.items() if namespace == "dev"}
    _assert_evidence(roots, journal_fields, kubectl, settlements, absent, reference_root)
    _assert_pool_baseline(kubectl)
    for key, fields in current.items():
        _assert_rollout(*key, fields, requirements[key])
    _assert_family2_baseline(reference_root, kubectl)
    _assert_no_kw03_leftovers(kubectl)
    _assert_no_runtime_faults(reference_root, current, requirements, p18_targets, single_targets, kubectl)
    if missing:
        details = ", ".join(f"{ns}/{name} (missing {kind})" for (ns, name), kind in sorted(missing.items()))
        raise RuntimeError(f"incomplete legacy evaluation target: {details}")
    for namespace, name in sorted(absent):
        if _legacy_fields(namespace, name, kubectl):
            raise RuntimeError(f"absent target reappeared: {namespace}/{name}")
        _assert_no_target_workloads(namespace, name, requirements[namespace, name]["selector"], kubectl)
    for requested in settlements.values():
        for (case, attempt), path in requested.items():
            print(f"settled legacy failure: {path} {case} {attempt} — target absent", flush=True)


def _api_deployment():
    namespace_flag, namespace, resource = API_DEPLOYMENT
    output = "{.metadata.uid}{\"\\n\"}{.metadata.generation}{\"\\n\"}"
    output += "{range .spec.template.spec.containers[*]}{.name}{\"\\t\"}{.image}{\"\\n\"}{end}"
    uid, generation, *containers = _kubectl(namespace_flag, namespace, "get", resource,
                                            "-o", f"jsonpath={output}").splitlines()
    return {"uid": uid, "generation": int(generation),
            "containers": [tuple(container.split("\t", 1)) for container in containers]}


def _api_image(deployment):
    for i, (name, image) in enumerate(deployment["containers"]):
        if name == "api":
            return f"/spec/template/spec/containers/{i}/image", image
    raise RuntimeError("liveprobe-api container was not found")


def _deploy_image(before, previous, image):
    path, current = _api_image(before)
    if current == image:
        return
    if current != previous:
        raise RuntimeError("liveprobe-api image changed before upgrade")
    operations = [
        {"op": "test", "path": "/metadata/uid", "value": before["uid"]},
        {"op": "test", "path": "/metadata/generation", "value": before["generation"]},
        {"op": "test", "path": path, "value": previous},
        {"op": "replace", "path": path, "value": image},
    ]
    namespace_flag, namespace, resource = API_DEPLOYMENT
    _kubectl(namespace_flag, namespace, "patch", resource, "--type=json", "-p", json.dumps(operations))


def _verify_upgrade(expected):
    namespace_flag, namespace, resource = API_DEPLOYMENT
    _kubectl(namespace_flag, namespace, "rollout", "status", resource,
             "--timeout=600s", "--request-timeout=0", timeout=620)
    if _api_deployment() != expected:
        raise RuntimeError("liveprobe-api changed during upgrade verification")
    command = (namespace_flag, namespace, "exec", resource, "-c", "api", "--", "python")
    ready = _kubectl(*command, "-c",
                     "import urllib.request; print(urllib.request.urlopen("
                     "'http://127.0.0.1:8000/api/readyz', timeout=5).read().decode())")
    if json.loads(ready).get("status") != "ok":
        raise RuntimeError("new liveprobe-api is not ready")
    _kubectl(*command, "-m", "app.evalrun", "revision")
    if _api_deployment() != expected:
        raise RuntimeError("liveprobe-api changed after upgrade verification")


def _parse_settlement(value):
    parts = value.rsplit(":", 2)
    if (len(parts) != 3 or not parts[0] or not re.fullmatch(r"[a-zA-Z0-9][\w-]*", parts[1])
            or not re.fullmatch(r"[1-9][0-9]*", parts[2])):
        raise argparse.ArgumentTypeError("expected PATH:CASE_ID:ATTEMPT with a positive integer attempt")
    path, case, attempt = parts
    return path, case, int(attempt)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, action="append", default=[],
                        help="also inspect this evaluation output root (repeatable). "
                             f"Default roots when present: {', '.join(LIVE_OUTPUT_ROOTS)}")
    parser.add_argument("--check-only", action="store_true", help="audit without writing the fence or deploying")
    parser.add_argument("--settled-ledger", type=_parse_settlement, action="append", default=[],
                        metavar="PATH:CASE_ID:ATTEMPT",
                        help="re-verify a restore failure in a scanned ledger if its target is absent (repeatable)")
    parser.add_argument("--from-image", help="current liveprobe-api image to use in the patch precondition")
    parser.add_argument("--image", help="new liveprobe-api image")
    parser.add_argument("deploy", nargs=argparse.REMAINDER, help="deployment command after -- for a multi-resource upgrade")
    args = parser.parse_args(argv)
    command = args.deploy[1:] if args.deploy[:1] == ["--"] else args.deploy
    try:
        if args.check_only:
            if args.deploy or args.image is not None or args.from_image is not None:
                raise RuntimeError("--check-only cannot be combined with deployment options")
            precheck([*_default_output_roots(REPO), *args.output_root], settled_ledgers=args.settled_ledger)
            print("0014 evaluation upgrade precheck passed", flush=True)
            return 0
        if (bool(command) == bool(args.image) or bool(args.from_image) != bool(args.image)
                or (args.image and (args.image == args.from_image or not re.fullmatch(r"[a-zA-Z0-9][\w./:@-]*", args.image)))):
            raise RuntimeError("supply --check-only, --from-image and --image, or a deployment command after --")
        with host_fence(upgrade=True) as fence:
            precheck([*_default_output_roots(REPO), *args.output_root], settled_ledgers=args.settled_ledger)
            print("0014 evaluation upgrade precheck passed", flush=True)
            retry = bool(os.pread(fence, 1, 0))
            before = _api_deployment()
            os.pwrite(fence, b"upgrade pending\n", 0)
            os.fsync(fence)
            if command:
                if subprocess.run(command, pass_fds=(fence,)).returncode:
                    raise RuntimeError("deployment command failed")
            else:
                _deploy_image(before, args.from_image, args.image)
            candidate = _api_deployment()
            if (candidate["uid"] != before["uid"]
                    or (candidate["generation"] <= before["generation"] and not retry)
                    or (args.image and _api_image(candidate)[1] != args.image)):
                raise RuntimeError("deployment did not install the expected new liveprobe-api")
            _verify_upgrade(candidate)
            os.ftruncate(fence, 0)
            os.fsync(fence)
            print("0014 database revision and liveprobe-api readiness verified", flush=True)
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        print(f"0014 evaluation upgrade precheck refused: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
