"""LiveProbe arm: deploy one scenario into dev, inject its fault, run the production engine on it, clean up.

    python -m evaluation.compound.liveprobe_arm --scenario C1 --images fixture-images.json --out DIR

The engine runs inside liveprobe-api through `app.evalrun run` with the production role models, so evidence
collection, routing, groups, RAG (runbook/public_doc only, by evalrun's parity rule) and accounting are the real
paths. Workspace scenarios use disposable shopfront fixtures and verify their absence after cleanup.
C3 CPU defaults require namespace confinement checks and a post-cleanup audit.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import math
import os
from queue import Empty, Queue
import re
import signal
import subprocess
from threading import Thread, Timer
from urllib.error import HTTPError
import urllib.request
import time
from pathlib import Path
from uuid import uuid4

from evaluation.harness.arms import ARMS as JUDGMENT_ARMS, ARM_IDS, FIXED_LEVELS, evalrun_payload, validate_judgment_result
from evaluation.harness.fence import host_fence, require_host_fence
from evaluation.harness.real import CodexInClusterRunner, RESULT_PREFIX
from .admission import Confinement, require_memory_templates
from .artifacts import clean, clean_events, clean_log, clean_text, write_json, write_text
from .common_grader import active_observation
from .copy_namespace import COPY_NAMESPACE, COPY_SYSTEM
from .fixture_runtime import KubectlError, active_fixture, seed_load
from .operator_policy import RunCapReached
from .scenario_registry import RUN_LABEL, label_objects
from .k8s import C3_SCENARIOS, SCENARIOS, object_identities, scenario as fixture_objects

NS = "dev"
KUBE = ["kubectl", "--context", "rancher-desktop", "--request-timeout=60s"]
CODEX_ARMS = {arm.arm_id: arm for arm in JUDGMENT_ARMS}
DEFAULT_ARM = "adaptive"
ARM = {**evalrun_payload(CODEX_ARMS[DEFAULT_ARM]), "arm_id": "liveprobe"}
ARM.pop("provider")  # The legacy compound arm inherits the deployment's provider.
# Same tiers and efforts on the Claude lineup (Haiku 5.5 / Sonnet 5.5 / Opus 5.5), through the Claude Code CLI.
CLAUDE_ARM = {"arm_id": "liveprobe-claude", "strategy": "adaptive", "provider": "claude_cli", "roles": {
    "router": {"model": "claude-haiku-5-5", "effort": "low"},
    "signal_analyst": {"model": "claude-haiku-5-5", "effort": "low"},
    "result_verifier": {"model": "claude-sonnet-5-5", "effort": "low"},
    "evidence_curator": {"model": "claude-sonnet-5-5", "effort": "medium"},
    "safety_verifier": {"model": "claude-opus-5-5", "effort": "xhigh"}}}
# Owner instruction 2026-11-27: tests run on Opus 5.5 only. Every role, group role, router candidate and escalation
# step uses it (app/evalrun.py `only_model`); each role keeps the effort of the tiered arm.
CLAUDE_OPUS_ARM = {**CLAUDE_ARM, "arm_id": "liveprobe-claude-opus", "only_model": "claude-opus-5-5", "roles": {
    role: {**rm, "model": "claude-opus-5-5"} for role, rm in CLAUDE_ARM["roles"].items()}}
# Owner instruction 2026-11-28 (model-name basis): the Codex placement above with only the model ids replaced --
# gpt-6.2-astra -> Opus 5.5 xhigh, gpt-6.2-sol -> Opus 5.5 high, gpt-6-luna -> Haiku 5.5 (effort kept), terra ->
# Sonnet 5.5 high (no slot uses terra now). app/evalrun.py `model_map` applies it to every role, group role, router
# candidate and the escalation ladder.
TIER_MAP = {"gpt-6.2-astra": {"model": "claude-opus-5-5", "effort": "xhigh"},
            "gpt-6.2-sol": {"model": "claude-opus-5-5", "effort": "high"},
            "gpt-6-luna": {"model": "claude-haiku-5-5"},
            "gpt-5.6-terra": {"model": "claude-sonnet-5-5", "effort": "high"}}
CLAUDE_TIERED_ARM = {"arm_id": "liveprobe-claude-tiered", "strategy": "adaptive", "provider": "claude_cli",
                     "model_map": TIER_MAP, "roles": ARM["roles"]}
ARMS = {"codex": ARM, "claude": CLAUDE_ARM, "claude-opus": CLAUDE_OPUS_ARM, "claude-tiered": CLAUDE_TIERED_ARM}
MEMORY_SOURCES = ("verified-resolution", "observed-resolution", "past-analysis")
SIGNAL = {"C1": "pool_exhaustion", "C2": "upstream_5xx", "C3": "pool_exhaustion", "C3b": "pool_exhaustion", "C2b": "upstream_5xx",
          "C1c": "pool_exhaustion", "C2c": "upstream_5xx", "C3c": "pool_exhaustion"}
FIXTURE_APIS = {
    "ConfigMap": ("/api/v1", "configmaps"),
    "Service": ("/api/v1", "services"),
    "LimitRange": ("/api/v1", "limitranges"),
    "Deployment": ("/apis/apps/v1", "deployments"),
    "StatefulSet": ("/apis/apps/v1", "statefulsets"),
    "NetworkPolicy": ("/apis/networking.k8s.io/v1", "networkpolicies"),
    "CronJob": ("/apis/batch/v1", "cronjobs"),
    "Job": ("/apis/batch/v1", "jobs"),
    "Pod": ("/api/v1", "pods"),
}
UID_OUTPUT = "jsonpath={.metadata.uid}"
CREATED_OUTPUT = r'jsonpath={.metadata.uid}{"\t"}{.metadata.creationTimestamp}'
DB_SET = "shop-db-node"
FIXTURE_OWNER_ANNOTATION = "evaluation.liveprobe.io/reservation"
POD_UID_ENV = "LIVEPROBE_FIXTURE_POD_UID"
LIMITRANGE_REQUEST = "evaluation.liveprobe.io/create-request"
MAX_SCRAPE_GAP = 22.5  # kubernetes-pods scrapes every 15s. A missed scrape breaks coverage.
POD_TEMPLATE_KINDS = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "CronJob", "Job", "ReplicationController")
LIMIT_RANGER_ANNOTATION = "kubernetes.io/limit-ranger"


def _probe_command(command, *, input, stdout=subprocess.PIPE, timeout):
    observation = active_observation.get()
    if observation is not None:
        return observation.run(command, input=input, stdout=stdout, timeout=timeout)
    return subprocess.run(command, input=input, stdout=stdout, stderr=subprocess.PIPE, text=True, timeout=timeout)


def k(*args: str, input: str | None = None, check: bool = True, timeout: float = 120,
      discard_output: bool = False) -> str:
    r = _probe_command([*KUBE, *args], input=input,
                       stdout=subprocess.DEVNULL if discard_output else subprocess.PIPE, timeout=timeout)
    if check and r.returncode:
        raise KubectlError(f"kubectl {' '.join(args[:4])}: {clean_text(r.stderr.strip())[:300]}")
    return r.stdout or ""


def _namespace_items(namespace: str, kind: str) -> list[dict]:
    try:
        items = json.loads(k("-n", namespace, "get", kind.lower(), "-o", "json"))["items"]
        if not isinstance(items, list) or any(not item["metadata"].get(key) for item in items for key in ("name", "uid")):
            raise ValueError("invalid resource list")
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError, AttributeError, TypeError, KeyError) as exc:
        raise RuntimeError(f"could not list {kind} in {namespace}") from exc
    return items


def _is_fixture_child(obj: dict, owners: set[tuple[str, str, str]]) -> bool:
    return any((ref["kind"], ref["name"], ref["uid"]) in owners
               for ref in obj["metadata"].get("ownerReferences") or [])


def _fixture_owners(controllers: dict[str, list[dict]],
                    fixtures: dict[tuple[str, str, str], str]) -> set[tuple[str, str, str]]:
    owners = {(kind, name, uid) for (kind, _, name), uid in fixtures.items()}
    for kind in ("ReplicaSet", "Job"):
        owners.update((kind, obj["metadata"]["name"], obj["metadata"]["uid"])
                      for obj in controllers.get(kind, []) if _is_fixture_child(obj, owners))
    return owners


def namespace_defaults_confined(namespace: str, *,
                                created: dict[tuple[str, str, str], str] | None = None,
                                check_limitranges: bool = True,
                                history_replicasets: dict[str, dict] | None = None,
                                check_history_revival: bool = False) -> dict:
    """Check non-fixture templates and ownerless Pods for explicit CPU settings."""
    if history_replicasets is None:
        history_replicasets = {}
    violations = []
    subject = namespace
    try:
        workloads = {kind: _namespace_items(namespace, kind) for kind in (*POD_TEMPLATE_KINDS, "Pod")}
        owners = _fixture_owners(workloads, created or {})
        for kind, items in workloads.items():
            for obj in items:
                meta = obj["metadata"]
                subject = f"{kind}/{meta['name']}"
                if (kind, meta["name"], meta["uid"]) in owners:
                    continue
                if kind == "Pod" and meta.get("ownerReferences"):
                    continue
                spec = obj["spec"]
                history = False
                if kind == "ReplicaSet":
                    replicas = (spec.get("replicas"), (obj.get("status") or {}).get("replicas", 0))
                    baseline = history_replicasets.get(meta["uid"])
                    if check_history_revival and baseline is not None:
                        generation = meta.get("generation")
                        if generation != baseline["generation"] or any(count not in (None, 0) for count in replicas):
                            violations.append(f"{subject}: history ReplicaSet scaled during window "
                                              f"(generation={baseline['generation']} -> {generation}, "
                                              f"spec.replicas={replicas[0]}, status.replicas={replicas[1]})")
                    history = all(type(count) is int and count == 0 for count in replicas) and any(
                        ref.get("kind") == "Deployment" and ref.get("controller") is True
                        for ref in meta.get("ownerReferences") or [])
                if kind == "CronJob":
                    spec = spec["jobTemplate"]["spec"]
                if kind != "Pod":
                    spec = spec["template"]["spec"]
                if not isinstance(spec["containers"], list) or not spec["containers"]:
                    raise ValueError("invalid container list")
                missing_cpu = []
                for group in ("containers", "initContainers", "ephemeralContainers"):
                    for container in spec.get(group, []):
                        resources = container.get("resources") or {}
                        missing = [f"{field}.cpu" for field in ("limits", "requests")
                                   if (resources.get(field) or {}).get("cpu") in (None, "")]
                        if missing:
                            missing_cpu.append(f"{container['name']}: missing {', '.join(missing)}")
                if history:
                    if not check_history_revival:
                        history_replicasets[meta["uid"]] = {
                            "name": meta["name"],
                            "generation": meta["generation"],
                            "missing": sorted(set(missing_cpu)),
                        }
                else:
                    violations.extend(f"{subject}/{finding}" for finding in missing_cpu)
        if check_limitranges:
            for obj in _namespace_items(namespace, "LimitRange"):
                meta = obj["metadata"]
                violations.append(f"LimitRange/{meta['name']}: existing LimitRange")
    except RuntimeError as exc:
        violations.append(str(exc))
    except (AttributeError, KeyError, TypeError, ValueError):
        violations.append(f"{subject}: invalid workload data")
    return {"confined": not violations, "violations": sorted(violations)}


def _audit_limitrange(namespace: str, owners: set[tuple[str, str, str]]) -> list[str]:
    return sorted(pod["metadata"]["name"] for pod in _namespace_items(namespace, "Pod")
                  if (pod["metadata"].get("annotations") or {}).get(LIMIT_RANGER_ANNOTATION)
                  and ("Pod", pod["metadata"]["name"], pod["metadata"]["uid"]) not in owners
                  and not _is_fixture_child(pod, owners))


def _record_confinement_audit(record: dict, created: dict, owners: set[tuple[str, str, str]], *,
                              before_removal: bool = False) -> None:
    confinement = record["namespace_confinement"]
    phase = "before_removal" if before_removal else "after_cleanup"
    result = confinement[phase] = namespace_defaults_confined(
        NS, created=created, check_limitranges=not before_removal,
        history_replicasets=confinement["history_replicasets"], check_history_revival=True)
    audit = confinement["audit"]
    if result["violations"]:
        audit["template_violations"] = sorted(set(audit.get("template_violations", [])) | set(result["violations"]))
    try:
        audit["pods"] = sorted(set(audit.get("pods", [])) | set(_audit_limitrange(NS, owners)))
    except (RuntimeError, AttributeError, KeyError, TypeError):
        audit["error"] = "could not verify LimitRanger annotations"
    if before_removal:
        return
    if audit.get("pods"):
        record.setdefault("invalid_reason", "limitrange_side_effect")
    elif "error" in audit:
        record.setdefault("invalid_reason", "limitrange_audit_unverified")
    elif audit.get("template_violations"):
        record.setdefault("invalid_reason", "namespace_defaults_not_confined")


def psql(pod: str, uid: str, sql: str) -> str:
    # The exec API resolves a name. Check the Downward API UID inside that
    # exact container, then use its local PostgreSQL socket.
    script = ('test "${' + POD_UID_ENV + ':-}" = "$1" || exit 1\n'
              'exec psql -XqAt -v ON_ERROR_STOP=1 -h /var/run/postgresql -U postgres -d postgres -c "$2"')
    return k("-n", NS, "exec", pod, "-c", "postgres", "--", "sh", "-c", script, "fixture-sql", uid, sql)


def stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def wait_ready(kind_name: str, timeout: int = 300) -> None:
    k("-n", NS, "rollout", "status", kind_name, f"--timeout={timeout}s", timeout=timeout + 30)


@dataclass
class FixtureWrites:
    settled: bool = True
    created: dict[tuple[str, str, str], str] = field(default_factory=dict)
    pod_uids: dict[str, str] = field(default_factory=dict)
    limitrange_attempted: str | None = None
    first_created_at: str | None = None
    run_id: str | None = None
    confinement: Confinement | None = None
    namespace: str = NS
    limitrange_request: str | None = None

    def check_stop(self):
        if (context := active_fixture.get()) is not None:
            context.check_stop()
        if self.confinement is not None:
            self.confinement.check()

    def send(self, write, *args, expected=None, **kwargs):
        self.check_stop()
        self.settled = False
        receipt = write(*args, **kwargs)
        if expected is not None and receipt.strip() != expected:
            raise RuntimeError("compound fixture write was not confirmed")
        self.settled = True

    def install_confinement(self, name, *, baseline=None):
        self.check_stop()
        if self.confinement is not None and (self.confinement.limitrange != name
                                              or not self.confinement.denial_proven):
            raise RuntimeError("different or unverified namespace confinement")
        if self.confinement is None:
            context = active_fixture.get()
            baseline = context.baseline if context else baseline
            if baseline is None:
                raise RuntimeError("namespace confinement requires the confirmed fixture owners")
            def fixture_owners():
                return {(kind, target, uid) for writer in (baseline, self)
                        for (kind, _, target), uid in writer.created.copy().items()}

            self.confinement = Confinement(k, self.namespace, self.run_id, name, fixture_owners=fixture_owners)
            self.confinement.install()
            self.check_stop()
            self.confinement.prove_controller_denial()

    def create(self, objects: list[dict]) -> None:
        if self.run_id:
            label_objects(objects, self.run_id)
        if (context := active_fixture.get()) is not None:
            seed_load(objects, context.seed, name=context.definition.name,
                      system=COPY_SYSTEM if self.namespace == COPY_NAMESPACE else None)
        for obj in objects:
            self.check_stop()
            kind = obj["kind"]
            namespace, name = (obj["metadata"][key] for key in ("namespace", "name"))
            if kind not in FIXTURE_APIS or namespace != self.namespace:
                raise RuntimeError("unsupported compound fixture")
            if kind == "LimitRange" and self.run_id:
                context = active_fixture.get()
                if context and any("memory" in limit.get(field, {}) for limit in obj["spec"]["limits"]
                                   for field in ("default", "defaultRequest")):
                    require_memory_templates(context)
                self.install_confinement(name)
                self.check_stop()
                self.limitrange_attempted = name
                self.limitrange_request = uuid4().hex
                obj["metadata"].setdefault("annotations", {})[LIMITRANGE_REQUEST] = self.limitrange_request
                self.confinement.limitrange_unconfirmed = True
            self.settled = False
            # A create response binds the UID to this request. A read by name
            # after an apply could capture an object created by another actor.
            context = active_fixture.get()
            output = k("-n", namespace, "create", "-f", "-", "-o", "json" if context else CREATED_OUTPUT,
                       input=json.dumps(obj)).strip()
            if context is not None:
                metadata = json.loads(output)["metadata"]
                uid, created_at = metadata.get("uid", ""), metadata.get("creationTimestamp", "")
            else:
                uid, _, created_at = output.partition("\t")
            if not re.fullmatch(r"[a-zA-Z0-9-]+", uid):
                raise RuntimeError("compound fixture creation has no UID receipt")
            self.created[kind, namespace, name] = uid
            if kind == "LimitRange" and self.confinement:
                self.confinement.limitrange_unconfirmed = False
            if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", created_at):
                raise RuntimeError("compound fixture creation has no timestamp receipt")
            if self.first_created_at is None:
                self.first_created_at = created_at
            if context is not None and not context.fixture_created:
                context.evidence_floor = datetime.fromisoformat(created_at).timestamp()
                context.fixture_created = True
            self.settled = True

    def uid(self, kind: str, name: str) -> str:
        uid = self.pod_uids.get(name) if kind == "Pod" else self.created.get((kind, self.namespace, name))
        if not uid:
            raise RuntimeError(f"no reserved UID for compound fixture {kind}/{name}")
        return uid

    def bind_db_pod(self, pod: str, owner: str) -> None:
        template = (r'{.metadata.uid}{"\t"}{.metadata.annotations.evaluation\.liveprobe\.io/reservation}{"\t"}'
                    r'{.metadata.ownerReferences[?(@.kind=="StatefulSet")].uid}')
        receipt = k("-n", self.namespace, "get", "pod", pod, "-o", f"jsonpath={template}").strip()
        identity = receipt.split("\t")
        if (len(identity) != 3 or not re.fullmatch(r"[a-zA-Z0-9-]+", identity[0])
                or identity[1:] != [owner, self.uid("StatefulSet", DB_SET)]):
            raise RuntimeError(f"compound database Pod is outside the run reservation: {pod}")
        self.pod_uids[pod] = identity[0]

    def patch(self, kind: str, name: str, uid: str, path: str, value: str) -> None:
        ops = [{"op": "test", "path": "/metadata/uid", "value": uid},
               {"op": "add", "path": path, "value": value}]
        self.send(k, "-n", self.namespace, "patch", kind.lower(), name, "--type=json", "-p", json.dumps(ops),
                  "-o", UID_OUTPUT, expected=uid)


def _verify_fixture_reservation(scenario, runner, context):
    scope = context.reservation_scope if context is not None else None
    runner.verify_reservation(*(scope if scope is not None else reservation(scenario)))


def inject(scenario: str, marks: dict, observe: int, *, runner, baseline: FixtureWrites, writes: FixtureWrites, faults: list[dict]) -> None:
    require_host_fence()
    context = active_fixture.get()
    _verify_fixture_reservation(scenario, runner, context)

    def scheduled(name, delay):
        if context is None:
            time.sleep(delay)
        else:
            context.at(name)

    annotations = "/spec/template/metadata/annotations"
    restarted = f"{annotations}/kubectl.kubernetes.io~1restartedAt"

    def record_injection():
        if context is not None:
            context.record_injection()

    if scenario in ("C1", "C1c"):
        scheduled("decoy", 90)
        writes.patch("Deployment", "shop-order", baseline.uid("Deployment", "shop-order"), restarted, stamp())
        marks["decoy_order_rollout"] = stamp()
        scheduled("fault", 60)
        frozen = "SKU-0005,SKU-0009" if scenario == "C1c" else "SKU-0003,SKU-0007"
        record_injection()
        writes.patch("ConfigMap", "partner-gateway-state", baseline.uid("ConfigMap", "partner-gateway-state"),
                     "/data/frozen", frozen)
        marks["t0_partner_frozen"] = stamp()
        if context is not None:
            context.at("reflect")
            template = next(obj["spec"]["jobTemplate"] for obj in fixture_objects(scenario, NS, context.fixture_images)[0]
                            if obj["kind"] == "CronJob")
            job = {"apiVersion": "batch/v1", "kind": "Job",
                   "metadata": {"name": "partner-feed-sync-reflect", "namespace": NS},
                   "spec": template["spec"]}
            writes.create([job])
            k("-n", NS, "wait", "--for=condition=complete", "job/partner-feed-sync-reflect", "--timeout=180s",
              timeout=200)
    elif scenario in ("C2", "C2b", "C2c"):
        primary, standby = f"{DB_SET}-0", f"{DB_SET}-1"
        primary_uid, standby_uid = baseline.uid("Pod", primary), baseline.uid("Pod", standby)
        scheduled("fault", 90)
        writes.send(psql, primary, primary_uid, "alter system set default_transaction_read_only = on")
        record_injection()
        writes.send(psql, primary, primary_uid, "select pg_reload_conf()", expected="t")
        lsn = psql(primary, primary_uid, "select pg_current_wal_lsn()").strip()
        if not re.fullmatch(r"[0-9A-Fa-f]+/[0-9A-Fa-f]+", lsn):
            raise RuntimeError("compound primary did not return a WAL position")
        for _ in range(60):
            if psql(standby, standby_uid, f"select pg_last_wal_replay_lsn() >= '{lsn}'::pg_lsn").strip() == "t":
                break
            (context.sleep if context is not None else time.sleep)(1)
        else:
            raise RuntimeError("compound standby did not replay the required WAL position")
        writes.send(psql, standby, standby_uid, "select pg_promote(true, 60)", expected="t")
        writes.patch("Pod", standby, standby_uid, "/metadata/labels/role", "primary")
        marks["t0_switchover"] = stamp()   # shop-db-node-0 keeps role=primary (the relabel that failed)
    elif scenario in C3_SCENARIOS:
        limitrange, = faults
        owner = runner.reservation_id
        if not owner:
            raise RuntimeError("compound LimitRange requires a reservation identity")
        meta = limitrange["metadata"]
        meta.setdefault("annotations", {})[FIXTURE_OWNER_ANNOTATION] = owner
        if not writes.run_id:
            writes.limitrange_attempted = meta["name"]
        if context is not None:
            context.at("decoy")
            writes.install_confinement(meta["name"], baseline=baseline)
            context.at("fault")
        else:
            scheduled("fault", 90)
        if context is None and writes.run_id:
            writes.install_confinement(meta["name"], baseline=baseline)
        record_injection()
        writes.create([limitrange])
        if context is not None:
            context.limitrange = context.get("LimitRange", meta["name"])
        marks["limitrange_applied"] = stamp()
        scheduled("rollout", 20)
        stock_uid = baseline.uid("Deployment", "shop-stock")
        if scenario == "C3":
            writes.patch("ConfigMap", "shop-stock-config", baseline.uid("ConfigMap", "shop-stock-config"),
                         "/data/LOGGING_LEVEL_COM_ACME", "INFO,DEBUG(sampled)")
            writes.patch("Deployment", "shop-stock", stock_uid, restarted, stamp())
        else:  # certificate rotation (C3b) or node maintenance (C3c) rolls the pods; no configuration change
            key = "certs.acme.io~1rotated-at" if scenario == "C3b" else "maintenance.acme.io~1drained-at"
            writes.patch("Deployment", "shop-stock", stock_uid, f"{annotations}/{key}", stamp())
        wait_ready("deployment/shop-stock", 300)
        marks["t0_restart_with_default_limit"] = stamp()
    if context is None:
        time.sleep(observe)
        marks["observe_end"] = stamp()


def setup(scenario: str, marks: dict, *, runner, writes: FixtureWrites, objects: list[dict]) -> None:
    require_host_fence()
    context = active_fixture.get()
    _verify_fixture_reservation(scenario, runner, context)
    for _ in range(60):  # a Pod still terminating from an earlier run can block the StatefulSet
        left = [p for p in k("-n", NS, "get", "pods", "-o", "name", check=False).split() if "/shop-" in p]
        if not left:
            break
        time.sleep(5)
    else:
        raise RuntimeError(f"previous run still terminating: {left}")
    if context is not None:
        for obj in objects:
            if obj["kind"] == "CronJob":
                obj["spec"]["suspend"] = True
        context.evidence_floor = context.clock()
    c2 = scenario in ("C2", "C2b", "C2c")
    if c2:
        owner = runner.reservation_id
        if not owner:
            raise RuntimeError("compound database fixture requires a reservation identity")
        statefulset = next(obj for obj in objects if obj["kind"] == "StatefulSet" and obj["metadata"]["name"] == DB_SET)
        template = statefulset["spec"]["template"]
        template["metadata"].setdefault("annotations", {})[FIXTURE_OWNER_ANNOTATION] = owner
        postgres = next(row for row in template["spec"]["containers"] if row["name"] == "postgres")
        postgres["env"].append({"name": POD_UID_ENV, "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}}})
    writes.create(objects)
    if c2:
        primary, standby = f"{DB_SET}-0", f"{DB_SET}-1"
        for _ in range(120):
            if k("-n", NS, "get", "pod", primary, "-o", "jsonpath={.status.phase}", check=False).strip() == "Running":
                break
            time.sleep(2)
        else:
            raise RuntimeError("compound primary did not start")
        writes.bind_db_pod(primary, owner)
        writes.patch("Pod", primary, writes.uid("Pod", primary), "/metadata/labels/role", "primary")
        wait_ready(f"statefulset/{DB_SET}", 420)
        writes.bind_db_pod(standby, owner)
    else:
        k("-n", NS, "rollout", "status", "statefulset/shop-db", "--timeout=300s", timeout=330)
    for name in ("shop-stock", "shop-order", "shop-traffic"):
        wait_ready(f"deployment/{name}")
    db = f"{DB_SET}-0" if c2 else "shop-db-0"
    for _ in range(60):  # traffic must really reach the database before any fault
        count = k("-n", NS, "exec", db, "-c", "postgres", "--", "psql", "-XqAt", "-U", "postgres", "-d", "shop",
                  "-c", "select count(*) from reservation_log", check=False).strip()
        if count.isdigit() and int(count) > 50:
            break
        time.sleep(5)
    else:
        raise RuntimeError("baseline traffic never reached the database")
    marks["ready"] = stamp()


def fault_state(scenario: str) -> dict:
    """Read-only confirmation that the fault is really in place before the engine looks at it."""
    def q(pod, sql, db="shop"):
        return k("-n", NS, "exec", pod, "-c", "postgres", "--", "psql", "-XqAt", "-U", "postgres", "-d", db, "-c", sql,
                 check=False).strip()
    restarts = k("-n", NS, "get", "pods", "-l", "app=shop-stock", "-o",
                 "jsonpath={range .items[*]}{.status.containerStatuses[0].restartCount} {end}", check=False).split()
    state: dict = {"stock_restarts": restarts}
    if scenario in ("C1", "C1c"):
        state["held_allocations"] = q("shop-db-0", "select count(*) from partner_allocation where status = 'HOLD'")
        state["idle_in_transaction"] = q("shop-db-0", "select count(*) from pg_stat_activity where state = 'idle in transaction'")
        state["fault_in_place"] = state["held_allocations"] == "2"
    elif scenario in ("C2", "C2b", "C2c"):
        state["old_primary_read_only"] = q("shop-db-node-0", "show default_transaction_read_only", "postgres")
        state["new_primary_in_recovery"] = q("shop-db-node-1", "select pg_is_in_recovery()", "postgres")
        state["service_endpoints"] = k("-n", NS, "get", "endpoints", "shop-db", "-o",
                                       "jsonpath={.subsets[*].addresses[*].targetRef.name}", check=False).split()
        state["fault_in_place"] = (state["old_primary_read_only"] == "on" and state["new_primary_in_recovery"] == "f"
                                   and len(state["service_endpoints"]) == 2)
    elif scenario in C3_SCENARIOS:
        state["stock_cpu_limits"] = k("-n", NS, "get", "pods", "-l", "app=shop-stock", "-o",
                                      "jsonpath={range .items[*]}{.spec.containers[0].resources.limits.cpu} {end}", check=False).split()
        state["fault_in_place"] = {"C3b": "300m", "C3c": "280m"}.get(scenario, "250m") in state["stock_cpu_limits"]
    return state


class ReservationRefused(RuntimeError):
    pass


STOP_RESERVED_WRITES = """
from datetime import datetime, timezone
import json
import sys

from app import db, evalguard
from app.config import get_settings
from app.evalrun import QUARANTINE_PREFIX, _driver, _reserved_incident_id, _stop_evaluation
from app.models import Incident, Setting

owner = sys.argv[1]
db.init_db(get_settings().sqlalchemy_url())
with db.session() as session:
    # The driver uses this same lock to link its incident to the reservation.
    evalguard.lock_incident_fingerprint(session, QUARANTINE_PREFIX)
    lease = session.get(Setting, QUARANTINE_PREFIX + owner)
    if lease is None or lease.value.get('owner') != owner:
        raise RuntimeError('not an owned evaluation reservation')
    iid = _reserved_incident_id(lease)
    already_stopping = lease.value.get('application_stop_requested')
    if iid is None:
        # Refuse late incident creation while retaining the quarantine and its targets.
        lease.value = {**lease.value, 'until': datetime.now(timezone.utc).isoformat()}
    else:
        incident = session.get(Incident, iid)
        if incident is None or incident.evaluation_run_id != owner or _driver(session, iid).get('reservation') != owner:
            raise RuntimeError('not an owned evaluation incident')
cap_id = sys.argv[2] if len(sys.argv) > 2 else None
closed = iid is None or (cap_id and already_stopping) or _stop_evaluation(iid, cap_fence_id=cap_id)
withdrawn_at = None
if iid is not None and cap_id:
    with db.session() as session:
        lease = session.get(Setting, QUARANTINE_PREFIX + owner)
        if not (lease and lease.value.get('owner') == owner and _reserved_incident_id(lease) == iid
                and lease.value.get('application_stop_requested')):
            raise RuntimeError('evaluation cap stop not confirmed')
        if lease.value.get('cap_fence_id') == cap_id:
            withdrawn_at = lease.value['cap_withdrawn_at']
        else:
            cap_id = lease.value.get('cap_fence_id')
        closed = not lease.value.get('application_dispatch')
elif not closed:
    raise RuntimeError('evaluation write stop not confirmed')
print(json.dumps({'run_id': owner, 'incident_id': iid, 'stopped': True, 'cap_fence_id': cap_id,
                  'cap_withdrawn_at': withdrawn_at, 'dispatch_settled': closed}))
"""


DEFAULT_FENCE_MARGIN_SECONDS = 120


class CompoundDriver(CodexInClusterRunner):
    """Keep command fingerprints in the process that prepared the plan."""
    process = None
    safety_stop = None
    run_cap = 0
    deadline = None
    fence_margin = DEFAULT_FENCE_MARGIN_SECONDS
    config_hash = None
    clock = staticmethod(time.time)
    _cap_timer = None
    _cap_fence_receipt = None
    _cap_fence_started = False
    _confirmed_cap_id = None
    noncap_stop_incident = None
    cap_request_id = None
    cap_withdrawn_at = None

    def _cap_remaining(self):
        if self.deadline is None:
            return math.inf
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise RunCapReached()
        return remaining

    def reserve(self, workloads, resources, *, owner=None):
        if owner is None:
            return super().reserve(workloads, resources)
        self.reservation_id = owner
        args = [arg for workload in workloads for arg in ("--workload", workload)]
        result = self._exec("reserve", "--owner", owner, "--ttl", str(max(self.timeout_s, self.run_cap) + 1800),
                            "--resources", json.dumps(resources), *args, timeout=60)
        if result.returncode:
            if any(line in (RESULT_PREFIX + json.dumps({"error": kind}) for kind in ("RuntimeError", "ValueError"))
                   for line in result.stdout.splitlines()):
                raise ReservationRefused("evaluation reservation refused")
            raise RuntimeError("evaluation reservation response unavailable")
        return owner

    def memory_preflight(self, incident_ids: list[int]) -> dict[str, int]:
        response = self._exec("memory-preflight", "--incident-ids", json.dumps(incident_ids), timeout=60)
        if response.returncode:
            raise RuntimeError("in-pod evalrun could not verify incident-scoped memory support")
        line = next((line for line in reversed(response.stdout.splitlines()) if line.startswith(RESULT_PREFIX)), "")
        try:
            counts = json.loads(line[len(RESULT_PREFIX):])["indexed_documents_by_incident"]
            if (not isinstance(counts, dict) or set(counts) != {str(iid) for iid in incident_ids}
                    or any(type(count) is not int or count < 0 for count in counts.values())):
                raise ValueError("invalid indexed document counts")
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("in-pod evalrun returned an invalid memory preflight receipt") from exc
        return counts

    def start(self, scenario, arm):
        context = active_fixture.get()
        target = context.definition.target if context else "shop-stock"
        signal_type = context.definition.signal if context else SIGNAL[scenario]
        fixture_created_at = (datetime.fromtimestamp(context.evidence_floor, timezone.utc).isoformat()
                              if context else self.fixture_created_at)
        timing = ("--wait", str(self.timeout_s - 300)) if self.deadline is None else ("--deadline", str(self.deadline))
        command = [*KUBE[:-1], "--request-timeout=0", "-n", "liveprobe-system", "exec", "-i",
                   "deploy/liveprobe-api", "-c", "api", "--", "python", "-m", "app.evalrun",
                   "run", "--case", f"compound-{scenario}", "--target", target,
                   "--signal", signal_type, "--arm", json.dumps(arm), "--operator",
                   "--reservation", self.reservation_id, "--fixture-uids", json.dumps(self.fixture_uids),
                   "--fixture-created-at", fixture_created_at, *timing]
        if self.config_hash is not None:
            command.extend(("--config-hash", self.config_hash))
        if "memory_incident_ids" in arm:
            # Older evalrun versions must reject the run even if the pod changed after preflight.
            command.append("--require-memory-isolation")
        if self.deadline is not None:
            self._cap_timer = Timer(max(0, self._cap_remaining() - self.fence_margin), self._fence_before_cap)
            self._cap_timer.daemon = True
            self._cap_timer.start()
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True)
        self.replies = Queue()

        def receive():
            try:
                for line in self.process.stdout:
                    if line.startswith(RESULT_PREFIX):
                        self.replies.put(json.loads(line[len(RESULT_PREFIX):]))
            finally:
                self.replies.put({"error": "evaluation driver closed without a receipt"})

        Thread(target=receive, daemon=True).start()
        return self._receive(self.timeout_s)

    def _receive(self, timeout, command=None):
        running = command in (None, "drive")
        deadline = math.inf if running and self.deadline is not None else time.monotonic() + timeout
        stop = self.safety_stop if running else None
        while True:
            if stop and stop():
                raise RuntimeError("operator_safety_stop")
            cap = self._cap_remaining() if running else math.inf
            remaining = min(max(0, deadline - time.monotonic()), cap)
            try:
                result = self.replies.get(timeout=min(1, remaining) if stop else remaining)
            except Empty:
                if stop and stop():
                    raise RuntimeError("operator_safety_stop")
                if running:
                    self._cap_remaining()
                if time.monotonic() >= deadline:
                    return {"error": "evaluation driver response timed out"}
                continue
            if stop and stop():
                raise RuntimeError("operator_safety_stop")
            if running:
                self._cap_remaining()
            if result.get("error") or result.get("command") == command:
                return result

    def _fence_before_cap(self):
        self.cap_request_id = self.cap_request_id or uuid4().hex
        self._cap_fence_started = True
        try:
            self._cap_fence_receipt = (self._fence_writes(cap_id=self.cap_request_id),)
        except Exception:
            # Cleanup retries the fence and retains the reservation if settlement is unconfirmed.
            pass

    def confirmed_cap_fence(self, incident_id):
        # The product can publish its stop audit before the fence reply arrives.
        timer = self._cap_timer
        if self._cap_fence_started and self._cap_fence_receipt is None and timer is not None:
            timer.join()
        if self._cap_fence_started and self._cap_fence_receipt is None:
            self._cap_fence_receipt = (self._fence_writes(cap_id=self.cap_request_id),)
        return self._confirmed_cap_id if self._cap_fence_receipt == (incident_id,) else None

    def cancel_cap_watch(self):
        if self._cap_timer is not None:
            self._cap_timer.cancel()
            self._cap_timer.join()
            self._cap_timer = None

    def stop_writes(self):
        self.cancel_cap_watch()
        if self._cap_fence_receipt is not None:
            return self._cap_fence_receipt[0]
        return self._fence_writes(cap_id=self.cap_request_id if self._cap_fence_started else None)

    def _fence_writes(self, *, cap_id=None):
        # A second product connection can fence writes while the driver holds its live claim.
        args = [self.reservation_id]
        if cap_id:
            args.append(cap_id)
        output = k("-n", "liveprobe-system", "exec", "-i", "deploy/liveprobe-api", "-c", "api",
                   "--", "python", "-", *args, input=STOP_RESERVED_WRITES, timeout=30)
        reply = json.loads(output.strip().splitlines()[-1])
        iid = reply.get("incident_id")
        if (reply.get("run_id") != self.reservation_id or reply.get("stopped") is not True
                or iid is not None and (type(iid) is not int or iid <= 0)):
            raise RuntimeError("evaluation write stop not confirmed")
        if cap_id and "cap_fence_id" in reply and reply["cap_fence_id"] is None:
            self.noncap_stop_incident = iid
        if cap_id and reply.get("cap_fence_id") == cap_id:
            if (type(reply.get("dispatch_settled")) is not bool
                    or type(reply.get("cap_withdrawn_at")) not in (float, int) and iid is not None):
                raise RuntimeError("incomplete evaluation cap receipt")
            self._confirmed_cap_id = cap_id
            self.cap_withdrawn_at = reply.get("cap_withdrawn_at")
        return iid

    def request(self, command, timeout):
        if command == "drive":
            self._cap_remaining()
        if self.process is None or self.process.poll() is not None:
            return {"error": "evaluation driver exited before settlement"}
        try:
            self.process.stdin.write(command + "\n")
            self.process.stdin.flush()
        except OSError:
            return {"error": "evaluation driver closed before settlement"}
        return self._receive(timeout, command)

    def close(self):
        self.cancel_cap_watch()
        if self.process is None:
            return
        self.process.stdin.close()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


def memory_incident_ids(run_dirs: list[Path]) -> list[int]:
    if not 1 <= len(run_dirs) <= 50:
        raise ValueError("--memory-from requires 1 to 50 run directories")
    ids = []
    for directory in run_dirs:
        path = directory / "liveprobe.json"
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"cannot read a LiveProbe run record from {path}") from exc
        if not isinstance(record, dict):
            raise ValueError(f"{path} does not contain a run record")
        engine = record.get("engine")
        iid = engine.get("incident_id", record.get("incident")) if isinstance(engine, dict) else record.get("incident")
        if type(iid) is not int or iid <= 0:
            raise ValueError(f"{path} does not contain a positive incident ID")
        if iid in ids:
            raise ValueError(f"{path} repeats incident ID {iid}")
        ids.append(iid)
    return ids


def run_engine(scenario: str, runner, memory: bool = False, arm: dict | None = None, *,
               incident_ids: list[int] | None = None, memory_sources: list[str] | None = None) -> dict:
    arm = arm or ARM
    if "rag" in arm and (memory or incident_ids is not None or memory_sources is not None):
        raise ValueError("rag cannot be combined with legacy memory options")
    if not memory and incident_ids is not None:
        raise ValueError("--memory-from requires --memory")
    if not memory and memory_sources is not None:
        raise ValueError("--memory-sources requires --memory")
    if incident_ids == []:
        raise ValueError("--memory-from requires at least one incident ID")
    if memory:
        arm = {**arm, "arm_id": f"{arm['arm_id']}-memory", "rag_memory": True,
               "memory_sources": list(MEMORY_SOURCES) if memory_sources is None else memory_sources}
        if incident_ids is not None:
            arm["memory_incident_ids"] = incident_ids
    started = time.monotonic()
    result = runner.start(scenario, arm)
    result["client_wall_s"] = round(time.monotonic() - started, 1)
    return result


def collect(out: Path) -> None:
    context = active_fixture.get()
    if context is not None:
        from .fair_run import collect_run
        collect_run(context, out)
        return
    pods = k("-n", NS, "get", "pods", "-o", "name", check=False).split()
    for pod in [p.split("/", 1)[1] for p in pods if "/shop-" in p or "/partner-feed-sync" in p]:
        try:  # bounded: a failing stock Pod can log ~100 MB of stack traces
            text = k("-n", NS, "logs", pod, "--all-containers", "--timestamps", "--tail=20000", check=False, timeout=90)
            prev = k("-n", NS, "logs", pod, "--all-containers", "--timestamps", "--previous", "--tail=20000",
                     check=False, timeout=90)
        except subprocess.TimeoutExpired:
            text, prev = "(log copy timed out)\n", ""
        write_text(out / f"pod-{pod}.log", clean_log(prev) + "\n" + clean_log(text))
    raw = k("-n", NS, "get", "events", "--sort-by=.lastTimestamp", "-o", "json", check=False)
    write_json(out / "events.txt", clean_events(json.loads(raw)["items"]) if raw.strip() else [])


def _delete_fixture(kind: str, namespace: str, name: str, uid: str) -> None:
    if not all(re.fullmatch(r"[a-zA-Z0-9.-]+", value) for value in (name, namespace, uid)):
        raise RuntimeError("invalid compound fixture identity")

    def current_uid():
        return k("-n", namespace, "get", kind, name, "--ignore-not-found", "-o", UID_OUTPUT).strip()

    if current_uid() != uid:
        return
    api, plural = FIXTURE_APIS[kind]
    path = f"{api}/namespaces/{namespace}/{plural}/{name}"
    options = {"apiVersion": "v1", "kind": "DeleteOptions",
               "preconditions": {"uid": uid}, "propagationPolicy": "Foreground"}
    attempts = 3 if kind == "LimitRange" else 1
    for attempt in range(attempts):
        try:
            k("delete", "--raw", path, "-f", "-", input=json.dumps(options), discard_output=True)
            break
        except RuntimeError as exc:
            if kind != "LimitRange" or not any(status in str(exc) for status in ("(Conflict)", "(NotFound)")):
                raise
            if current_uid() != uid:
                return
            if attempt == attempts - 1:
                raise
    deadline = time.monotonic() + 240
    while current_uid() == uid:
        if time.monotonic() >= deadline:
            raise RuntimeError("compound fixture deletion was not confirmed")
        time.sleep(2)


def _remove_limitrange(name: str, created: dict[tuple[str, str, str], str],
                       before_delete: Callable[[], None]) -> None:
    identity = ("LimitRange", NS, name)
    uid = created.get(identity)
    if uid is None:
        raise RuntimeError("LimitRange creation has no UID receipt")
    before_delete()
    _delete_fixture(*identity, uid)


def _owned_jobs(namespace: str, name: str, uid: str):
    output = r'{range .items[*]}{.metadata.name}{"\t"}{.metadata.uid}{"\t"}{.metadata.ownerReferences}{"\n"}{end}'
    for line in k("-n", namespace, "get", "jobs", "-o", f"jsonpath={output}").splitlines():
        job, job_uid, references = line.split("\t", 2)
        if references and any(ref.get("kind") == "CronJob" and ref.get("name") == name and ref.get("uid") == uid
                              for ref in json.loads(references)):
            yield job, job_uid


def cleanup(created: dict[tuple[str, str, str], str]) -> None:
    for (kind, namespace, name), uid in reversed(created.items()):
        _delete_fixture(kind, namespace, name, uid)
        if kind == "CronJob":
            # Foreground deletion stops the owner before we check for any Jobs
            # that its controller created without a blocking owner reference.
            for job, job_uid in _owned_jobs(namespace, name, uid):
                _delete_fixture("Job", namespace, job, job_uid)


def reservation(scenario: str) -> tuple[list[str], list[dict]]:
    resources = []
    for kind, namespace, name in sorted(object_identities(scenario, NS)):
        # The engine lease accepts action targets. The harness owns the LimitRange with a create receipt.
        if kind == "LimitRange":
            continue
        # The baseline is absence; setup and cleanup own the whole disposable fixture.
        # Typed and plan actions remain restricted to these field sets during the case.
        fields = {
            "Deployment": ["/spec/replicas", "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt",
                           "/spec/template/metadata/annotations/liveprobe.io~1restarted-at",
                           "/spec/template/spec/containers/0/resources/limits/memory"],
            "ConfigMap": ["/data"] if name == "partner-gateway-state" else ["/metadata/name"],
            "Service": ["/spec/selector"],
        }.get(kind, ["/spec"])
        if kind == "Deployment" and scenario in C3_SCENARIOS:
            fields.extend([
                "/spec/template/spec/containers/0/resources/limits/cpu",
                "/spec/template/spec/containers/0/resources/requests/cpu",
            ])
        resources.append({"kind": kind, "namespace": namespace, "name": name, "fields": fields, "uid": None})
    if scenario.startswith("C2"):
        # The promoted node's pg_hba may need one guarded rule addition (a dependency step, not a Kubernetes field).
        resources.extend({"kind": "Pod", "namespace": NS, "name": f"shop-db-node-{index}",
                          "fields": ["/metadata/labels/role", *(["/dependency/hba_rule"] if index == 1 else [])],
                          "uid": None} for index in (0, 1))
    return [f"{NS}/shop-stock", f"{NS}/shop-order"], resources


def _require_absent(resources):
    for resource in resources:
        if k("-n", resource["namespace"], "get", resource["kind"], resource["name"],
             "--ignore-not-found", "-o", "name").strip():
            raise RuntimeError(f"compound fixture baseline is not empty: {resource['kind']}/{resource['name']}")


HEALTH = r"""
import httpx, json, math, sys, time
from app.config import get_settings
from app.observation_sources import adapter_url
since, until, query_end = map(float, sys.argv[1:4])
max_gap = float(sys.argv[4])
namespace = sys.argv[5] if len(sys.argv) > 5 else "dev"
pods = json.loads(sys.argv[6])
strict_window = pods is not None
completed_at, deadline = map(float, sys.argv[7:9])
base = adapter_url(get_settings(), 'prometheus')

def series(metric, selector, lookbehind=0):
    window = math.ceil(query_end - since + lookbehind)
    query = f"{metric}{{{selector}}}[{window}s]"
    remaining = deadline - time.time()
    if remaining <= 0:
        raise TimeoutError("health observation deadline")
    response = httpx.get(f"{base}/api/v1/query", params={"query": query, "time": query_end}, timeout=remaining)
    response.raise_for_status()
    payload = response.json()
    if payload["status"] != "success" or payload.get("warnings") or payload["data"]["resultType"] != "matrix":
        raise ValueError("incomplete scrape samples")
    for row in payload["data"]["result"]:
        labels = row["metric"]
        samples = [(float(t), float(v)) for t, v in row["values"]]
        if (not samples or any(not math.isfinite(t) or not math.isfinite(v) or v < 0
                               or not query_end - window < t <= query_end for t, v in samples)
                or any(t2 <= t1 for (t1, _), (t2, _) in zip(samples, samples[1:]))):
            raise ValueError("invalid scrape samples")
        yield (labels["pod"], labels["instance"]), labels, samples

def recovery_counts(app, route):
    selector = f'namespace="{namespace}",app="{app}",job="kubernetes-pods"'
    live = {name for name, pod in (pods or {}).items()
            if pod["app"] == app and pod["present"] and pod["deleting"] is None}
    old_live = {name for name in live if pods[name]["created"] < since - max_gap}
    at_edge = set()
    fresh = set()
    existed_at_start = set()
    scrape_times = {}
    for target, _, samples in series("up", selector, lookbehind=120):
        if any(t > since and value == 0 for t, value in samples):
            return {"error": "failed scrape"}
        if any(t > since and value != 1 for t, value in samples):
            return {"error": "scrape coverage unverified"}
        if any(since - max_gap < t <= since for t, _ in samples):
            at_edge.add(target[0])
        if any(value == 1 and abs(t - until) <= max_gap for t, value in samples):
            fresh.add(target[0])
        scrape_times.setdefault(target, set()).update(t for t, _ in samples)
    exempt_scrape = {}
    for target, times in scrape_times.items():
        times = sorted(times)
        # Only observed pairs can expose a gap. Birth and retirement add no synthetic edge.
        if any(t2 > since and t1 < until and t2 - t1 > max_gap for t1, t2 in zip(times, times[1:])):
            return {"error": "scrape gap"}
        if times[0] <= since:
            existed_at_start.add(target)
        if strict_window and since == completed_at:
            first = next((t for t in times if t > since), None)
            if first is not None and first <= since + max_gap:
                exempt_scrape[target] = first
    if strict_window and not live:
        return {"error": "scrape coverage unverified"}
    # Inventory also detects a missing start edge when even the 120s lookbehind is empty.
    if not fresh or live - fresh or old_live - at_edge:
        return {"error": "scrape gap"}

    errors = requests = 0
    selector += f',uri=~"{route}"'
    counters = list(series("http_server_requests_seconds_count", selector, lookbehind=30))
    if not counters and live:
        return {"error": "business counters unavailable"}
    existed_at_start.update(target for target, _, samples in counters if samples[0][0] <= since)
    for target, labels, samples in counters:
        status = labels["status"]
        if len(status) != 3 or not status.isdecimal() or status[0] not in "12345":
            return {"error": "business counter status unverified"}
        failed = status.startswith("5")
        first_t, first_value = samples[0]
        # Only this target's first scrape after remediation can carry a fault
        # baseline. A series appearing on a later scrape counts immediately.
        baseline = exempt_scrape.get(target)
        fault_baseline = first_t == baseline and target in existed_at_start
        if failed and first_t > since and not fault_baseline:
            errors += first_value
        for (t1, v1), (t2, v2) in zip(samples, samples[1:]):
            if t1 > until:
                break
            if t2 <= since or (t1 <= since and t2 == baseline):
                continue
            delta = v2 - v1 if v2 >= v1 else v2
            if t1 < until:
                requests += delta
            # Include the first visible post-boundary scrape, even when its
            # predecessor lands exactly on until. Never wait for another scrape.
            if failed:
                errors += delta
    return {"errors_5xx": errors, "requests": requests,
            "error_ratio": round(errors / requests, 4) if requests else None}

out = {}
# Separate call sites let the host identify the app in the existing Python traceback.
out["shop-order"] = recovery_counts("shop-order", "/api/orders(/.*)?")
out["shop-stock"] = recovery_counts("shop-stock", "/api/stock(/.*)?")
print(json.dumps(out))
"""


def health(since: float, until: float, *, namespace: str = NS, strict_window: bool = False,
           pods: dict | None = None, completed_at: float | None = None,
           timeout: float = 10, deadline: float | None = None, before_exec=None, diagnostics=None) -> dict:
    if until <= since:
        return {"error": "invalid recovery observation interval"}
    # Pin all queries to the same observation. Never wait for a future scrape.
    now = time.time()
    query_end = min(now, until + math.ceil(MAX_SCRAPE_GAP))
    if query_end < until or (strict_window and pods is None):
        return {"error": "recovery metrics unavailable"}
    if deadline is None:
        deadline = now + timeout
    command = [*KUBE, "-n", "liveprobe-system", "exec", "-i", "deploy/liveprobe-api", "-c", "api", "--",
               "python", "-", str(since), str(until), str(query_end), str(MAX_SCRAPE_GAP), namespace,
               json.dumps(pods if strict_window else None, separators=(",", ":")),
               str(since if completed_at is None else completed_at), str(deadline)]
    if before_exec is not None:
        before_exec()
    remaining = deadline - time.time()
    if remaining <= 0:
        raise TimeoutError("health observation deadline")
    try:
        r = _probe_command(command, input=HEALTH, timeout=remaining)
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout.strip().splitlines()[-1])
        if diagnostics is not None:
            diagnostics["exec_stderr"] = getattr(r, "stderr", None)
    except subprocess.TimeoutExpired as exc:
        if diagnostics is not None:
            diagnostics["exec_exception"] = exc
        if strict_window:
            raise
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        if diagnostics is not None:
            diagnostics["exec_exception"] = exc
    return {"error": "recovery metrics unavailable"}


def _remote_failure(stderr):
    # kubectl already captured this traceback. Export only fields derived from our
    # own call sites and bounded exception categories, never traceback text.
    lines = HEALTH.splitlines()
    app = None
    stage = "remote_exec_start"
    # A recovery_counts frame can point past the query, inside validation of its rows.
    counter_start = next(i for i, line in enumerate(lines, 1) if "counters = list(series(" in line)
    validating_counters = False
    for number, frame in re.findall(r'^  File "<stdin>", line ([0-9]{1,4}), in (<module>|recovery_counts)$', stderr, re.M):
        if not 1 <= int(number) <= len(lines):
            continue
        source = lines[int(number) - 1].strip()
        if source.startswith('out["shop-order"]'):
            app = "shop-order"
        elif source.startswith('out["shop-stock"]'):
            app = "shop-stock"
        elif 'series("up",' in source:
            stage = "up_query"
        elif frame == "recovery_counts" and int(number) >= counter_start:
            stage = "counter_query"
            validating_counters = int(number) > counter_start
    code = "metrics_exec_failed"
    if app is not None and stage != "remote_exec_start":
        if re.search(r"^(?:httpx\.(?:Connect|Read|Write|Pool)Timeout|TimeoutError):", stderr, re.M):
            code = "metrics_timeout"
        elif match := re.search(r"^httpx\.HTTPStatusError: [^'\n]*'([1-5])[0-9]{2}\b", stderr, re.M):
            code = f"metrics_http_{match[1]}xx"
        elif re.search(r"^httpx\.HTTPStatusError:", stderr, re.M):
            code = "metrics_http_error"
        elif validating_counters or re.search(r"^(?:ValueError|KeyError|TypeError|json\.decoder\.JSONDecodeError):", stderr, re.M):
            code = "metrics_parse_error"
        else:
            code = "metrics_query_failed"
    return {"app": app, "stage": stage, "code": code}


def metrics_summary(raw):
    """Project retained observations only after grading and cap checks finish."""
    apps = {}
    sample = raw.get("sample")
    for app in ("shop-order", "shop-stock"):
        row = sample.get(app) if isinstance(sample, dict) else None
        counts = apps[app] = {"requests": None, "errors_5xx": None}
        if isinstance(row, dict):
            for key in counts:
                value = row.get(key)
                if (type(value) is int or (type(value) is float and math.isfinite(value))) and value >= 0:
                    counts[key] = value
            if row.get("error") in ("failed scrape", "scrape gap", "scrape coverage unverified",
                                    "business counters unavailable", "business counter status unverified"):
                counts["error"] = row["error"].replace(" ", "_")
    # The original wire response carries app counts and inventory, not up matrices.
    pods = {name: {"last_success_offset_seconds": None, "failed_scrape": None, "scrape_gap": None}
            for name in raw.get("facts", {}) if isinstance(name, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", name)}
    summary = {"apps": apps, "pods": pods, "timed_out": False if raw else None}
    if "exec_stderr" in raw:
        summary["failure"] = _remote_failure(raw["exec_stderr"] or "")
    elif (exc := raw.get("exec_exception")) is not None:
        code = ("metrics_timeout" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                else "metrics_parse_error" if isinstance(exc, ValueError) else "metrics_exec_failed")
        summary["failure"] = {"app": None, "stage": "remote_exec_start", "code": code}
    if isinstance(raw.get("read_exception"), (TimeoutError, subprocess.TimeoutExpired)) or (
            summary.get("failure", {}).get("code") == "metrics_timeout"):
        summary["timed_out"] = True
    return summary


def wait_decision(out: Path, n: int, timeout: int = 1800) -> dict:
    path = out / f"round-{n}-decision.json"
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if path.exists():
            return json.loads(path.read_text())
        time.sleep(5)
    return {"stop": True, "note": "no operator decision within the timeout"}


def healthy_sample(sample: dict) -> bool:
    if not isinstance(sample, dict) or "error" in sample:
        return False
    for name in ("shop-order", "shop-stock"):
        metric = sample.get(name)
        if not isinstance(metric, dict):
            return False
        requests, errors = metric.get("requests"), metric.get("errors_5xx")
        if (type(requests) not in (int, float) or not math.isfinite(requests) or requests <= 0
                or type(errors) not in (int, float) or errors != 0):
            return False
    return True


def _api(path: str, body: dict | None = None, *, before_write: Callable[[], None] | None = None) -> dict:
    from .liveprobe_answer import API
    from http.cookies import SimpleCookie

    headers = {"X-LiveProbe-Client": "dashboard"}
    data = None
    if body is not None or path.endswith("/code-action/detail"):
        document = urllib.request.Request(f"{API}/incidents", headers={"Accept": "text/html"})
        with urllib.request.urlopen(document, timeout=20) as response:
            cookies = SimpleCookie()
            for value in response.headers.get_all("Set-Cookie", []):
                cookies.load(value)
        csrf = cookies.get("lp_operator_csrf")
        if csrf is None:
            raise RuntimeError("local operator gateway did not issue its CSRF challenge")
        headers["Cookie"] = f"lp_operator_csrf={csrf.value}"
    if body is not None:
        headers.update({"Origin": API, "Content-Type": "application/json", "X-LiveProbe-Operator-CSRF": csrf.value})
        data = json.dumps(body).encode()
        if before_write is not None:
            before_write()
    with urllib.request.urlopen(urllib.request.Request(f"{API}{path}", data=data, headers=headers),
                                timeout=20) as response:
        return json.load(response)


def _record_memory_search_count(record: dict, receipt: dict, *, final: bool = False) -> None:
    count = receipt.get("memory_search_count")
    if type(count) is int and count >= 0:
        record["memory_search_count"] = count if final else max(record.get("memory_search_count") or 0, count)
        if record.get("memory", {}).get("mode") == "off" and count:
            record.setdefault("invalid_reason", "memory_search_detected")
    elif final:
        record["memory_search_count"] = None


def operator_rounds(out: Path, record: dict, marks: dict, rounds: int, runner) -> None:
    from liveprobe.app.evalrun import recovery_approval_lineage
    from .liveprobe_answer import answer_of

    iid = record["engine"]["incident_id"]
    driver = record["engine"]
    record["rounds"] = []
    for n in range(1, rounds + 1):
        listing = _api(f"/api/incidents/{iid}/plans")
        entry = {"round": n, "incident": iid, "mode": "answer_only", "handoff": answer_of(_api(f"/api/incidents/{iid}")),
                 "plans": listing.get("plans", []), "questions": listing.get("questions", []), "driver": driver}
        record["rounds"].append(entry)
        handoff_path = out / f"round-{n}-handoff.json"
        write_json(handoff_path, entry)
        marks[f"round_{n}_handoff"] = stamp()
        decision = wait_decision(out, n) if driver.get("driver_state", driver.get("state")) != "final" else {}
        if "plan_id" in decision:
            entry["decision"] = {"status": "refused", "reason": "evaluation_driver_owns_plan_approval"}
            entry["outcome"] = {"kind": "question", "verified": False, "approval_requested": False}
            write_json(handoff_path, entry)
            continue
        if decision.get("stop"):
            break
        if "apply" in decision:
            raise ValueError("compound decisions accept question actions; the evaluation driver owns plan approval")
        if "question_id" in decision:
            qid = decision["question_id"]
            reinvestigate = decision.get("reinvestigate") is True
            flag = "can_reinvestigate" if reinvestigate else "can_supplement"
            action = "reinvestigation" if reinvestigate else "supplement"
            entry["decision"] = recorded = {"question_id": qid}
            if reinvestigate:
                recorded["reinvestigate"] = True
            try:
                current = _api(f"/api/incidents/{iid}/plans").get("questions", [])
                question = next((q for q in current if q["id"] == qid and q["status"] == "open"), None)
                if question is None or question.get(flag) is not True:
                    reason = "question_not_open" if question is None else f"question_{action}_unavailable"
                    recorded.update(status="refused", reason=reason)
                    entry["outcome"] = {"kind": "question", "verified": False, "approval_requested": False}
                    write_json(handoff_path, entry)
                    continue
                if reinvestigate:
                    recorded["request_id"] = str(uuid4())
                    path = f"/api/incidents/{iid}/reinvestigate"
                    body = {"question_id": qid, "request_id": recorded["request_id"]}
                else:
                    path = f"/api/incidents/{iid}/questions/{qid}/answer"
                    body = {"answer": decision["answer"]}
                _api(path, body)
            except HTTPError as exc:
                recorded.update(status="error", http_status=exc.code, reason=str(exc.reason))
                exc.close()
                write_json(handoff_path, entry)
                break
            driver = runner.request("drive", runner.timeout_s)
            entry["driver_result"] = driver
            if record.get("approval_id") is None:
                _record_memory_search_count(record, driver)
            elif "error" in driver:
                break
            if record.get("invalid_reason") == "memory_search_detected":
                break
        listing = _api(f"/api/incidents/{iid}/plans")
        driver_links = (driver.get("plan_reverification") or {}) if driver.get("incident_id") == iid else {}
        entry["execution"] = []
        for plan in listing.get("plans", []):
            row = {key: plan.get(key) for key in ("id", "incident_id", "parent_id", "plan_sha256", "status",
                                                 "approved_by", "auto_approved", "result")}
            link = (plan.get("result") or {}).get("reverify_of")
            if link is None:
                link = (plan.get("steps") or {}).get("reverify_of")
            if link is None:
                # Older list projections omit the link. The owned driver
                # reads the same persisted plans and returns just their IDs.
                link = driver_links.get(str(plan["id"]))
            if link is not None:
                row["reverify_of"] = link
            entry["execution"].append(row)
        if driver.get("settled") is not True:
            break
        by_id = {plan["id"]: plan for plan in entry["execution"] if plan["incident_id"] == iid}
        approved = []
        for plan in by_id.values():
            if plan["status"] == "succeeded":
                _, approval = recovery_approval_lineage(plan, by_id)
                if (approval and approval["approved_by"] == "evaluation-auto" and approval["auto_approved"] is True
                        and (approval["result"] or {}).get("approval_requested") is True):
                    approved.append({"verified_plan_id": plan["id"], "approval_plan_id": approval["id"]})
        if not approved:
            if driver.get("state", driver.get("driver_state")) == "final":
                break
            continue
        time.sleep(180)
        cutoff = int(time.time())
        entry["health_after_3m"] = health(cutoff - 120, cutoff)
        # Anchor the next query to the first sample, even if reading the
        # earlier interval took time.
        time.sleep(max(0, cutoff + 120 - time.time()))
        entry["verify_5m"] = health(cutoff, cutoff + 120)
        verified = healthy_sample(entry["health_after_3m"]) and healthy_sample(entry["verify_5m"])
        entry["approval_lineage"] = approved
        entry["outcome"] = {"kind": "recovered_after_approval", "verified": verified, "approval_requested": True}
        record["outcome"] = entry["outcome"]
        if verified:
            record["resolved_in_round"] = n
            break
        marks[f"round_{n}_unhealthy"] = stamp()


def verify_fixture_images(images, provenance):
    from liveprobe.application_runner.profiles import Registry
    from liveprobe.application_runner.provenance import pinned_source, provenance_directory, source_hashes
    from liveprobe.application_runner.provision_proofs import repository_source

    registry = Registry(Path(__file__).resolve().parents[2])
    for service in ('shop-stock', 'shop-order'):
        profile = registry.target({'environment': NS, 'service': service})
        proof = pinned_source(provenance_directory(provenance), profile, images[service])
        if proof['file_sha256'] != source_hashes(repository_source(registry, profile)):
            raise ValueError(f'{service}: fixture_source_mismatch')


def main() -> None:
    terminated = False
    cleanup_record = None

    def terminate(_signum, _frame):
        nonlocal terminated
        terminated = True
        if cleanup_record is None:
            raise SystemExit(143)
        cleanup_record["signal"] = "SIGTERM"

    def begin_cleanup(record: dict) -> None:
        nonlocal cleanup_record
        cleanup_record = record
        if terminated:
            record["signal"] = "SIGTERM"

    previous_handler = signal.signal(signal.SIGTERM, terminate)
    try:
        _run(begin_cleanup)
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
        if terminated:
            raise SystemExit(143)


def _run(begin_cleanup: Callable[[dict], None]) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--images", type=Path, help="Manifest digest map from bench --build-images.")
    parser.add_argument("--provenance-dir", type=Path, help="Source receipt store used by bench --build-images.")
    parser.add_argument("--memory", action="store_true",
                        help="search all indexed evaluation memory unless restricted by --memory-from")
    parser.add_argument("--memory-from", nargs="+", type=Path, metavar="RUN_DIR",
                        help="output directories of earlier LiveProbe runs")
    parser.add_argument("--memory-sources", nargs="+", action="extend", choices=MEMORY_SOURCES, metavar="SOURCE",
                        help=f"memory sources to search (default: {', '.join(MEMORY_SOURCES)})")
    parser.add_argument("--rag", choices=("off", "on"))
    parser.add_argument("--scenario-module", action="append", default=[])
    parser.add_argument("--observe", type=int, default=300)
    parser.add_argument("--operator-rounds", type=int, default=0,
                        help="max rounds of same-incident question actions and recovery checks")
    parser.add_argument("--provider", choices=sorted(ARMS), default="codex",
                        help="LLM provider of every LiveProbe role: codex (GPT lineup) or claude (Claude lineup)")
    parser.add_argument("--arm", choices=ARM_IDS,
                        help="judgment arm (omit for the legacy liveprobe run)")
    parser.add_argument("--fixed-level", choices=FIXED_LEVELS,
                        help="group level for fixed_multi_agent (default: COMPLEX)")
    args = parser.parse_args()
    if args.rag is not None:
        if args.memory or args.memory_from is not None or args.memory_sources is not None:
            parser.error("--rag cannot be combined with the legacy memory flags")
        if args.provider != "codex" or args.arm is not None or args.operator_rounds:
            parser.error("--rag uses the Codex adaptive arm and the fixed operator policy")
        from .fair_run import run_live
        from .scenario_registry import load_registry
        definition = load_registry(args.scenario_module)[args.scenario]
        if args.images is None:
            parser.error("--images is required for the Shopfront fixture deployments")
        try:
            images = json.loads(args.images.read_bytes())
            if not isinstance(images, dict):
                raise ValueError("fixture images map must be an object")
            if definition.fixture is None:
                fixture_objects(definition.name, NS, images)
            else:
                definition.fixture(NS, images)
        except (OSError, ValueError) as error:
            parser.error(f"--images: {error}")
        with host_fence():
            record = run_live(definition, args.rag, args.out, seed=0, observe=args.observe, fixture_images=images)
            if not record["settled"] or record.get("invalid_reason"):
                raise RuntimeError(record.get("invalid_reason") or "invalid_unsettled_write")
        return
    if args.scenario not in SCENARIOS:
        parser.error("unknown scenario")
    if args.fixed_level is not None and args.arm != "fixed_multi_agent":
        parser.error("--fixed-level requires --arm fixed_multi_agent")
    judgment = args.arm is not None
    if judgment:
        if args.provider != "codex":
            parser.error("--arm requires --provider codex")
        if args.memory or args.memory_from is not None or args.memory_sources is not None:
            parser.error("memory options require omitting --arm")
    if args.memory_from is not None and not args.memory:
        parser.error("--memory-from requires --memory")
    if args.memory_sources is not None:
        if not args.memory:
            parser.error("--memory-sources requires --memory")
        if len(set(args.memory_sources)) != len(args.memory_sources):
            parser.error("--memory-sources must not repeat a source")
    memory_sources = (args.memory_sources or list(MEMORY_SOURCES)) if args.memory else None
    try:
        incident_ids = memory_incident_ids(args.memory_from) if args.memory_from is not None else None
    except ValueError as exc:
        parser.error(str(exc))
    if args.images is None:
        parser.error("--images is required for the Shopfront fixture deployments")
    try:
        images = json.loads(args.images.read_bytes())
        fixture_deployments, _, fixture_faults = fixture_objects(args.scenario, NS, images)
        verify_fixture_images(images, args.provenance_dir)
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.error(f"--images: {error}")
    spec = CODEX_ARMS[args.arm] if judgment else None
    if args.fixed_level is not None:
        # Baseline group measurements have their own spec hashes.
        spec = replace(spec, fixed_workflow=args.fixed_level)
    arm = evalrun_payload(spec) if judgment else ARMS[args.provider]
    fixed_level = spec.fixed_workflow if spec is not None else None
    with host_fence():
        workloads, resources = reservation(args.scenario)
        journal_resources = resources
        confinement = None
        if args.scenario in C3_SCENARIOS:
            identities = object_identities(args.scenario, NS)
            history_replicasets: dict[str, dict] = {}
            result = namespace_defaults_confined(NS, history_replicasets=history_replicasets)
            if not result["confined"]:
                raise RuntimeError(f"namespace_defaults_not_confined: {'; '.join(result['violations'])}")
            confinement = {
                "before_reserve": result,
                "history_replicasets": history_replicasets,
                "residual": "Pods created and deleted entirely during the LimitRange window from templates "
                            "also deleted during that window are not observable.",
            }
            journal_resources = [*resources, *({"kind": kind, "namespace": namespace, "name": name}
                                               for kind, namespace, name in sorted(identities) if kind == "LimitRange")]
        runner = CompoundDriver(timeout_s=3600)
        runner.check_revision()
        if incident_ids is not None:
            counts = runner.memory_preflight(incident_ids)
            if not sum(counts.values()):
                raise RuntimeError("no indexed eval_memory documents for the requested incidents")
        _require_absent(journal_resources)
        args.out.mkdir(parents=True, mode=0o700, exist_ok=False)
        marks: dict = {"start": stamp()}
        record: dict = {"scenario": args.scenario, "arm": arm, "marks": marks,
                        "arm_id": arm["arm_id"], "approval_id": spec.approval if spec else None,
                        "spec_hash": spec.spec_hash() if spec else None, "fixed_level": fixed_level,
                        "memory_search_count": None, "fixture_images": images}
        if confinement is not None:
            record["namespace_confinement"] = confinement
        if incident_ids is not None:
            record["memory"] = {"mode": "allowlist", "incident_ids": incident_ids, "sources": memory_sources}
            record["memory_preflight"] = {"indexed_documents_by_incident": counts}
        elif args.memory:
            record["memory"] = {"mode": "all_indexed", "sources": memory_sources}
        else:
            record["memory"] = {"mode": "off"}
        journal = args.out / "fault-journal.json"
        submitted = False
        baseline_confirmed = False
        setup_writes, injection_writes = FixtureWrites(), FixtureWrites()
        owner = runner.reserve(workloads, resources)
        if args.scenario in C3_SCENARIOS:
            setup_writes.run_id = injection_writes.run_id = owner
        try:
            with journal.open("x") as stream:
                json.dump(clean({"state": "unrestored", "owner": owner,
                                 "mutable_resources": journal_resources, "baseline": "absent"}), stream)
                stream.flush()
                os.fsync(stream.fileno())
            _require_absent(journal_resources)
            baseline_confirmed = True
            setup(args.scenario, marks, runner=runner, writes=setup_writes, objects=fixture_deployments)
            inject(args.scenario, marks, args.observe, runner=runner, baseline=setup_writes, writes=injection_writes,
                   faults=fixture_faults)
            record["fault_state"] = fault_state(args.scenario)
            if not record["fault_state"].get("fault_in_place"):
                raise RuntimeError("compound fault was not confirmed")
            uids = {**setup_writes.created, **injection_writes.created,
                    **{("Pod", NS, name): uid for name, uid in setup_writes.pod_uids.items()}}
            runner.fixture_uids = [{**resource, "uid": uids.get((resource["kind"], resource["namespace"], resource["name"]))}
                                   for resource in resources]
            runner.fixture_created_at = setup_writes.first_created_at
            if not runner.fixture_created_at:
                raise RuntimeError("compound setup did not confirm fixture creation")
            marks["fixture_created_at"] = runner.fixture_created_at
            submitted = True
            record["engine"] = run_engine(args.scenario, runner, memory=args.memory, arm=arm, incident_ids=incident_ids,
                                          memory_sources=memory_sources)
            if not judgment:
                _record_memory_search_count(record, record["engine"])
            record["outcome"] = {**(record["engine"].get("outcome") or {"kind": "none"}), "verified": False}
            marks["engine_end"] = stamp()
            if incident_ids is not None:
                pool = record["engine"].get("memory_pool")
                reported_ids = pool.get("incident_ids") if isinstance(pool, dict) else None
                if (not isinstance(reported_ids, list) or any(type(iid) is not int for iid in reported_ids)
                        or set(reported_ids) != set(incident_ids)):
                    record["invalid_reason"] = "memory_isolation_unverified"
            if (args.operator_rounds and "invalid_reason" not in record and record["engine"].get("incident_id")
                    and (not judgment or "error" not in record["engine"])
                    and (fixed_level is None or record["engine"].get("executed_fixed_level") == fixed_level)):
                operator_rounds(args.out, record, marks, args.operator_rounds, runner)
            collect(args.out)
        finally:
            begin_cleanup(record)
            iid = (record.get("engine") or {}).get("incident_id")
            created = {**setup_writes.created, **injection_writes.created}
            limitrange_error = None
            owners = _fixture_owners({}, created)
            driver_settled = not submitted
            reply = {}
            try:
                if confinement is not None and baseline_confirmed:
                    # Save ancestry before foreground cleanup removes the controllers.
                    audit = confinement["audit"] = {}
                    try:
                        controllers = {kind: _namespace_items(NS, kind) for kind in ("ReplicaSet", "Job")}
                        owners = _fixture_owners(controllers, created)
                    except (RuntimeError, KeyError, TypeError):
                        audit["error"] = "could not verify fixture Pod ancestry"
                if injection_writes.limitrange_attempted is not None:
                    try:
                        _remove_limitrange(injection_writes.limitrange_attempted, injection_writes.created,
                                           lambda: _record_confinement_audit(record, created, owners, before_removal=True))
                    except (RuntimeError, OSError, subprocess.TimeoutExpired, AttributeError, TypeError) as exc:
                        limitrange_error = exc
                        record["invalid_reason"] = "limitrange_not_removed"
                if injection_writes.confinement is not None and limitrange_error is None:
                    try:
                        injection_writes.confinement.remove()
                    except RuntimeError as exc:
                        limitrange_error = exc
                        record["invalid_reason"] = "limitrange_confinement_not_removed"
                if submitted:
                    if iid is not None:
                        reply = runner.request("end", 180)
                    if "settled" not in reply:
                        reply = runner.end(iid)
                    driver_settled = reply.get("settled") is True
                    if not judgment:
                        _record_memory_search_count(record, reply, final=args.memory)
                if baseline_confirmed and driver_settled and setup_writes.settled and injection_writes.settled:
                    cleanup({identity: uid for identity, uid in created.items() if identity[0] != "LimitRange"})
                    _require_absent(resources)
                    if limitrange_error is None:
                        runner.release()
                        journal.unlink(missing_ok=True)
                        marks["cleaned"] = stamp()
            finally:
                closed = False
                try:
                    runner.close()
                    closed = True
                finally:
                    try:
                        if confinement is not None and baseline_confirmed:
                            _record_confinement_audit(record, created, owners)
                        record["created_fixtures"] = [{"kind": kind, "namespace": namespace, "name": name, "uid": uid}
                                                      for (kind, namespace, name), uid in created.items()]
                        record["settlement"] = {"setup": setup_writes.settled, "inject": injection_writes.settled,
                                                "driver": driver_settled}
                        settled = all(record["settlement"].values()) and "cleaned" in marks
                        if judgment:
                            settled = settled and closed
                            drive_results = (entry["driver_result"] for entry in record.get("rounds", ())
                                             if "driver_result" in entry)
                            count, reason = validate_judgment_result(
                                record.get("engine", {}), reply, settled=settled, fixed_level=fixed_level,
                                drive_results=drive_results)
                            record["memory_search_count"] = count
                            if fixed_level is not None:
                                record["executed_fixed_level"] = reply.get("executed_fixed_level")
                            if reason is not None:
                                record.setdefault("invalid_reason", reason)
                        if baseline_confirmed and not settled:
                            record.setdefault("invalid_reason", "invalid_unsettled_write")
                        if "invalid_reason" in record and "outcome" in record:
                            record["outcome"]["verified"] = False
                        record["settled"] = settled
                        write_json(args.out / "liveprobe.json", record)
                    finally:
                        if limitrange_error is not None:
                            raise RuntimeError("limitrange_not_removed") from limitrange_error
        if not settled:
            raise RuntimeError("invalid_unsettled_write")
        if "invalid_reason" in record:
            raise RuntimeError(record["invalid_reason"])
    e = record.get("engine", {})
    print(clean_text(json.dumps({"scenario": args.scenario, "fault": record.get("fault_state"), "incident": e.get("incident_id"), "cost_usd": e.get("cost_usd"),
                      "wall_s": (e.get("telemetry") or {}).get("wall_s"), "outcome": record.get("outcome"),
                      "candidates": [(c.get("cause_class"), c.get("raw_cause", "")[:100]) for c in e.get("root_cause_candidates", [])],
                      "error": e.get("error")}, ensure_ascii=False)))


if __name__ == "__main__":
    main()
