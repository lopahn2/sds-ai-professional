"""Real (non-fake) implementations: Kubernetes-API fault worker and in-cluster Codex runner.

Fault worker  : wraps the audited KAN-71 operator logic in chaos/run-case.py (snapshot -> inject -> signal -> restore ->
                30 s stability) for the 16 Kubernetes-API-owned cases (bad_image, selector_mismatch). The other 44 cases
                need the target-API chaos overlay (P10-b) and are refused here rather than faked.
Runner        : executes one arm inside the liveprobe-api pod (`python -m app.evalrun run`), i.e. the real engine, DB,
                RAG and subscription Codex CLI. No API key and no Claude is ever used.

Neither class is a fake; `is_fake` is False so the scheduler requires an authorization to use them.
"""
from __future__ import annotations

from datetime import datetime
import importlib.util
import json
import math
from pathlib import Path
from uuid import uuid4
import re
import subprocess
import sys
import time

from .arms import evalrun_payload, is_judgment_arm, validate_judgment_result
from .fence import require_host_fence
from .runners import FaultWorker, InferenceRunner, RunResult

REPO = Path(__file__).resolve().parents[2]
CONTEXT, SYS_NS, EVAL_NS = "rancher-desktop", "liveprobe-system", "dev"
RESULT_PREFIX = "EVALRUN_RESULT "
K8S_MODES = {"bad_image", "selector_mismatch"}
# Closing-85: how long a refused reservation release is asked again, and how often (seconds). The one refusal seen so
# far had cleared when the state was read about four minutes later; how long the product needs is not known yet.
RELEASE_WAIT_S, RELEASE_RETRY_S = 300, 10
CHAOS_MODES = {"controlled_crash": "crash", "controlled_oom": "oom", "controlled_latency": "latency",
               "controlled_pool_hold": "pool_exhaust", "controlled_endpoint_off": "endpoint_off"}
TIMED_POD_FAULTS = {"crash", "oom"}
SUPPORTED_MODES = K8S_MODES | set(CHAOS_MODES)
REARM_POLL_S = 2
MAX_REARM_S = 150          # a fault is held at most this long; the analysis normally finishes well inside it


def _load_chaos():
    spec = importlib.util.spec_from_file_location("chaos_run_case", REPO / "chaos" / "run-case.py")
    mod = importlib.util.module_from_spec(spec)          # type: ignore[arg-type]
    import sys
    sys.path.insert(0, str(REPO / "chaos"))              # run-case imports `validate` from its own directory
    spec.loader.exec_module(mod)                         # type: ignore[union-attr]
    return mod


def _kubectl(*args, ns=SYS_NS, timeout=60, stdin=None):
    return subprocess.run(["kubectl", "--context", CONTEXT, "-n", ns, *args], input=stdin, text=True,
                          capture_output=True, timeout=timeout)


def _timestamp(value: str) -> float:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
    if stamp is None or stamp.tzinfo is None:
        raise ValueError("expected a timezone-aware timestamp")
    return stamp.timestamp()


class K8sFaultWorker(FaultWorker):
    """Injects bad_image / selector_mismatch with the proven KAN-71 operations; restores and proves the baseline."""
    worker_id = "k8s-fault-worker/1 (chaos/run-case.py KAN-71 logic)"
    is_fake = False

    def __init__(self, cases_dir: Path | None = None, stable_s: int = 30):
        self.c = _load_chaos()
        self.c.NS = EVAL_NS
        self._patch_default_routes()
        self.cases_dir = Path(cases_dir) if cases_dir else REPO / "chaos" / "cases"
        self.stable_s = stable_s
        self.before = None
        self.pg_base = None
        self.mode = None
        self.target = None
        self.old_uids = set()
        self.signal_seen = None
        self.case_scope = None
        self._fault_write_unknown = False
        self._fault_operation_id = None
        self._timed_fault_expiry = None
        self._fault_pod = None

    # ---- chaos-API cases (needs deploy/overlays/rancher-desktop-chaos) -------------------------------------------
    def _resolve_fault_pod(self, target: str) -> tuple[str, str]:
        deployment_uid = self._deployment_baseline(target)["uid"]
        # Follow the controller UIDs. An app label by itself does not confer ownership.
        owners = ('{range .metadata.ownerReferences[?(@.controller==true)]}'
                  '{.kind}{":"}{.uid}{end}')
        items = r'{range .items[*]}{.metadata.name}{"\t"}{.metadata.uid}{"\t"}'
        replicasets = self.c.kubectl("get", "replicasets", "-l", f"app={target}", "-o",
                                     f'jsonpath={items}{owners}{{"|"}}{{end}}')
        replica_uids = set()
        for row in replicasets.rstrip("|").split("|") if replicasets else []:
            _, uid, owner = row.split("\t")
            if owner == f"Deployment:{deployment_uid}" and uid:
                replica_uids.add(f"ReplicaSet:{uid}")
        pod_query = items + owners + r'{"\t"}{.metadata.deletionTimestamp}{"\t"}{.status.phase}{"|"}{end}'
        pods = self.c.kubectl("get", "pods", "-l", f"app={target}", "-o", f"jsonpath={pod_query}")
        candidates = []
        for row in pods.rstrip("|").split("|") if pods else []:
            name, uid, owner, deleting, phase = row.split("\t")
            if (owner in replica_uids and not deleting and phase == "Running"
                    and re.fullmatch(r"[a-z0-9][a-z0-9.-]*", name)
                    and re.fullmatch(r"[a-zA-Z0-9-]+", uid)):
                candidates.append((name, uid))
        if not candidates:
            raise self.c.Stop("no running Pod belongs to the reserved Deployment")
        return min(candidates)

    def _cx(self, target: str, method: str, path: str, body: dict | None = None, timeout: int = 20):
        """Authenticated call to the target's loopback chaos API. The token is read inside the container
        (CHAOS_OPERATOR_TOKEN) and never leaves it."""
        if self._fault_pod is None:
            self._fault_pod = self._resolve_fault_pod(target)
        pod, uid = self._fault_pod
        if method == "POST" and path == "/internal/chaos/v1/faults":
            baseline = self._deployment_baseline(target)
            generation = self._current_target(baseline)["metadata"].get("generation")
            if generation is None or generation != baseline.get("generation"):
                raise self.c.Stop("reserved Deployment rolled out before fault injection")
        # In this runtime the kubelet bind-mounts its Pod-specific /etc/hosts.
        # Compare the mount source inside the exec so name reuse cannot redirect
        # a POST. Unsupported mount layouts fail closed.
        script = """set -eu
suffix="/pods/$1/etc-hosts"
awk -v suffix="$suffix" '$5 == "/etc/hosts" && length($4) >= length(suffix) &&
    substr($4, length($4) - length(suffix) + 1) == suffix {ok=1} END {exit !ok}' /proc/self/mountinfo
shift
method=$1
path=$2
shift 2
if [ "$#" -eq 1 ]; then set -- --data-binary "$1"; fi
printf 'Authorization: Bearer %s\\n' "$CHAOS_OPERATOR_TOKEN" | curl -sS -m 10 -w '\\n%{http_code}' \\
    -H @- -H 'Content-Type: application/json' -X "$method" "http://127.0.0.1:8080$path" "$@"
"""
        data = [] if body is None else [json.dumps(body)]
        r = subprocess.run(["kubectl", "--context", CONTEXT, "-n", self.c.NS, "exec", pod, "-c", target,
                            "--", "sh", "-c", script, "liveprobe-control", uid, method, path, *data],
                           text=True, capture_output=True, timeout=timeout)
        response, _, status = r.stdout.rstrip().rpartition("\n")
        if r.returncode or not re.fullmatch(r"[1-5][0-9]{2}", status):
            return -1, {"raw": (r.stdout + r.stderr)[:200]}
        try:
            decoded = json.loads(response)
        except ValueError:
            decoded = None
        return int(status), decoded if isinstance(decoded, dict) else {"raw": response[:200]}

    def _chaos_body(self, case: dict) -> dict:
        mode, params = case["injection"]["mode"], case["injection"]["parameters"]
        api = CHAOS_MODES[mode]
        if api == "latency":
            return {"mode": "latency", "delay_ms": params["delay_ms"], "duration_seconds": 30}
        if api == "pool_exhaust":
            return {"mode": "pool_exhaust", "duration_seconds": 30}
        return {"mode": api, "duration_seconds": params["duration_seconds"]}

    def _wait(self, fn, timeout_s: float, every: float = 1.0):
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            try:
                v = fn()
                if v:
                    return v
            except Exception:  # noqa: BLE001 - transient kubectl/exec failure while the target is faulted
                pass
            time.sleep(every)
        return None

    def _chaos_signal(self, target: str, api: str, restarts0: int, delay_ms: int, *, pool=None):
        c = self.c
        if api == "crash":
            def crashed():
                st = c.pod_status(target)
                return any((s.get("state", {}).get("waiting") or {}).get("reason") == "CrashLoopBackOff"
                           or s.get("restartCount", 0) >= restarts0 + 2 for _, _, s in st) and "crashed"
            return self._wait(crashed, 75)
        if api == "oom":
            return self._wait(lambda: any((s.get("lastState", {}).get("terminated") or {}).get("reason") == "OOMKilled"
                                          for _, _, s in c.pod_status(target)) and "oom_killed", 60)
        if api == "latency":
            def slow():
                out = c.kubectl("exec", f"deploy/{target}", "-c", target, "--", "curl", "-s", "-o", "/dev/null", "-m", "8",
                                "-w", "%{time_total}", "http://127.0.0.1:8080" + ("/api/stock/a" if target == "inventory"
                                                                                  else "/api/orders/check?item=a"))
                return float(out.strip()) * 1000 >= delay_ms * 0.8 and "slow"
            return self._wait(slow, 30)
        if api == "pool_exhaust":
            def held():
                code, state = self._cx(target, "GET", "/internal/chaos/v1/faults")
                return (code == 200 and state.get("mode") == "pool_exhaust"
                        and (state.get("held_connections"), state.get("operation_id")) == pool
                        and "pool_held")
            return self._wait(held, 20)
        return self._wait(lambda: c.endpoints(target) == 0 and "no_endpoints", 40)

    def _start_hold(self, target: str, body: dict):
        """Re-arm the fault (same request) whenever it has expired, until restore_baseline() or MAX_REARM_S."""
        import threading
        self._hold_stop = threading.Event()

        fp0 = self._workload_fingerprint(target)

        def loop():
            end = time.monotonic() + MAX_REARM_S
            while not self._hold_stop.wait(REARM_POLL_S) and time.monotonic() < end:
                try:
                    # Policy C: once anyone acts on the workload (new pod / new Deployment generation), stop re-arming,
                    # otherwise the harness would undo the agent's fix and auto-recovery could never be observed.
                    fp = self._workload_fingerprint(target)
                    if fp0 is not None and fp is not None and fp != fp0:
                        self.rearm_stopped_by_change = True
                        return
                    sc, j = self._cx(target, "GET", "/internal/chaos/v1/faults")
                    if sc == 200 and j.get("mode") == "off" and not self._hold_stop.is_set():
                        code, _ = self._post_fault(target, body)
                        if self._fault_write_unknown:
                            return
                        if code == 202:
                            self.rearms += 1
                except Exception:  # noqa: BLE001
                    if self._fault_write_unknown:
                        return
        self.rearms = 0
        self.rearm_stopped_by_change = False
        self._hold = threading.Thread(target=loop, daemon=True)
        self._hold.start()

    def _workload_fingerprint(self, target: str):
        """Pod UIDs + Deployment generation: changes when a pod is deleted/restarted or the spec is patched.
        Container restarts inside the same pod (the fault itself crash-looping) do NOT change it."""
        try:
            metadata = self.c.obj("deployment", target)["metadata"]
            uids = sorted({uid for _, uid, _ in self.c.pod_status(target)})
            return (metadata.get("uid"), metadata.get("generation"), tuple(uids))
        except Exception:  # noqa: BLE001 - unknown state never stops the hold early
            return None

    def _stop_hold(self):
        if getattr(self, "_hold_stop", None) is not None:
            self._hold_stop.set()
            self._hold.join()

    TARGETS = ("inventory", "order")
    CONTAINER = "/spec/template/spec/containers/0"

    @staticmethod
    def _field(obj: dict, pointer: str):
        for key in pointer[1:].split("/"):
            key = key.replace("~1", "/").replace("~0", "~")
            obj = obj.get(key) if isinstance(obj, dict) else obj[int(key)] if isinstance(obj, list) else None
        return obj

    def _read_target(self, kind: str, name: str) -> dict:
        obj = self.c.obj(kind.lower(), name)
        if not obj.get("metadata", {}).get("uid"):
            raise self.c.Stop(f"missing UID for {kind}/{name}")
        if kind == "Deployment" and self._field(obj, f"{self.CONTAINER}/name") != name:
            raise self.c.Stop(f"reserved container index changed for {kind}/{name}")
        return obj

    def _current_target(self, baseline: dict) -> dict:
        obj = self._read_target(baseline["kind"], baseline["name"])
        if obj["metadata"]["uid"] != baseline["uid"]:
            raise self.c.Stop(f"reserved target UID changed for {baseline['kind']}/{baseline['name']}")
        return obj

    def _patch_fields(self, baseline: dict, obj: dict, values: dict) -> None:
        # A resourceVersion test closes the race between the read and patch. When a parent
        # map is absent, add only the missing subtree. Preserve all unreserved siblings.
        metadata = obj["metadata"]
        ops = [{"op": "test", "path": "/metadata/uid", "value": baseline["uid"]},
               {"op": "test", "path": "/metadata/resourceVersion", "value": metadata["resourceVersion"]}]
        additions = {}
        for path, desired in values.items():
            current = self._field(obj, path)
            if current == desired:
                continue
            if desired is None:
                ops.append({"op": "remove", "path": path})
                continue
            parent, _, key = path.rpartition("/")
            while parent and self._field(obj, parent) is None:
                desired = {key.replace("~1", "/").replace("~0", "~"): desired}
                path = parent
                parent, _, key = path.rpartition("/")
            if path in additions:
                additions[path].update(desired)
            else:
                additions[path] = desired
        ops.extend({"op": "add", "path": path, "value": desired} for path, desired in additions.items())
        if len(ops) > 2:
            self.c.kubectl("patch", baseline["kind"].lower(), baseline["name"], "--type=json", "-p", json.dumps(ops))

    def _restore_reserved_fields(self):
        for entry in self.reserved_baseline:
            self._patch_fields(entry, self._current_target(entry), entry["fields"])
        for entry in self.reserved_baseline:
            if entry["kind"] == "Deployment":
                self.c.kubectl("rollout", "status", f"deployment/{entry['name']}", "--timeout=150s", timeout=165)

    def _deployment_baseline(self, target: str) -> dict:
        return next(entry for entry in self.reserved_baseline
                    if entry["kind"] == "Deployment" and entry["name"] == target)

    def _post_fault(self, target: str, body: dict):
        _, owner, workloads, resources, runner = self.case_scope
        if runner.reservation_id != owner:
            raise self.c.Stop("fault request lost its case reservation")
        runner.verify_reservation(workloads, resources)
        if getattr(self, "_hold_stop", None) is not None and self._hold_stop.is_set():
            return 0, {}
        self._fault_write_unknown = True
        code, receipt = self._cx(target, "POST", "/internal/chaos/v1/faults", body)
        self._fault_write_unknown = code < 0 or code >= 500
        if code == 202:
            operation_id = receipt.get("operation_id")
            if not isinstance(operation_id, str) or not operation_id:
                self._fault_write_unknown = True
                raise self.c.Stop(f"chaos POST on {target} returned no operation id")
            self._fault_operation_id = operation_id
            if body["mode"] in TIMED_POD_FAULTS:
                try:
                    accepted, expires = (_timestamp(receipt[key]) for key in ("accepted_at", "expires_at"))
                    duration = body["duration_seconds"]
                    if expires - accepted != duration or duration <= 0:
                        raise ValueError("unexpected fault lifetime")
                except (KeyError, TypeError, ValueError) as exc:
                    self._fault_write_unknown = True
                    raise self.c.Stop(f"chaos POST on {target} returned no valid expiry") from exc
                # Allow the entire server lifetime after acknowledgement even if the host clock is ahead.
                self._timed_fault_expiry = time.monotonic() + max(duration, expires - time.time())
        return code, receipt

    def _timed_fault_pods(self, target: str, since: float):
        deployment = self._current_target(self._deployment_baseline(target))
        spec, status = deployment["spec"], deployment["status"]
        desired = spec.get("replicas", 1)
        generation = deployment["metadata"].get("generation")
        if (not desired or generation is None or status.get("observedGeneration") != generation
                or any(status.get(key) != desired for key in ("readyReplicas", "updatedReplicas", "replicas"))):
            return None
        pods = self.c.pod_status(target)
        if len(pods) != desired or len({uid for _, uid, _ in pods if uid}) != desired:
            return None
        counts = []
        for _, uid, container in pods:
            state = container.get("state") or {}
            term = (container.get("lastState") or {}).get("terminated") or {}
            if (container.get("ready") is not True or not isinstance(state.get("running"), dict)
                    or type(container.get("restartCount")) is not int
                    or (term.get("reason") == "OOMKilled" and _timestamp(term.get("finishedAt")) >= since)):
                return None
            counts.append((uid, container["restartCount"]))
        return generation, tuple(sorted(counts))

    def _timed_fault_cleared(self, target: str, *, wait_for_expiry: bool = False) -> bool:
        expiry = self._timed_fault_expiry
        if expiry is None or self._fault_write_unknown:
            return False
        stability = max(5, self.stable_s)
        remaining = max(0, expiry - time.monotonic())
        if remaining and not wait_for_expiry:
            return False
        window_start = window_wall = None
        previous = None

        def stable():
            nonlocal previous, window_start, window_wall
            if time.monotonic() < expiry:
                return False
            try:
                sample = self._timed_fault_pods(target, window_wall if window_wall is not None else time.time())
            except Exception:  # noqa: BLE001 - an unavailable observation breaks the stability window
                sample = None
            now = time.monotonic()
            if sample is None or sample != previous:
                previous = sample
                window_start, window_wall = now, time.time()
                return False
            return now - window_start >= stability

        return bool(self._wait(stable, 150 if wait_for_expiry else stability + 1))

    def _chaos_restore(self, target: str):
        self._current_target(self._deployment_baseline(target))
        if CHAOS_MODES[self.mode] in TIMED_POD_FAULTS:
            if not self._timed_fault_cleared(target, wait_for_expiry=True):
                raise self.c.Stop(f"timed chaos recovery not confirmed for {target}")
            self._fault_operation_id = self._timed_fault_expiry = None
            return
        if self._forget_deleted_fault_pod():
            # The old Pod's loopback and emptyDir cannot carry a fault to its
            # successor. Observe the successor without sending it a reset.
            self._fault_operation_id = None
        operation_id = self._fault_operation_id
        if operation_id is not None:
            code, receipt = self._cx(target, "POST", "/internal/chaos/v1/reset",
                                     {"expected_operation_id": operation_id})
            if code == 200 and receipt.get("mode") == "off" and receipt.get("reset_operation_id") == operation_id:
                self._fault_operation_id = None
                return
            if code != 409:
                raise self.c.Stop(f"chaos reset not confirmed for {target}")
        # The fault may have expired or been replaced. Observe without resetting anyone else's fault.
        code, state = self._cx(target, "GET", "/internal/chaos/v1/faults")
        if code != 200 or state.get("mode") != "off" or state.get("held_connections", 0) != 0:
            raise self.c.Stop(f"chaos baseline not confirmed for {target}")
        self._fault_operation_id = None

    def _forget_deleted_fault_pod(self) -> bool:
        if self._fault_pod is None:
            return False
        pod, uid = self._fault_pod
        current = self.c.kubectl("get", "pod", pod, "--ignore-not-found", "-o", "jsonpath={.metadata.uid}").strip()
        if current == uid:
            return False
        self._fault_pod = None
        return True

    def _gate(self, wait_s: int = 180) -> dict:
        """KAN-117 node stop gate, unchanged. A transient breach (e.g. right after an image build) is retried for
        up to `wait_s`; a breach that persists still stops the campaign."""
        end, last = time.monotonic() + wait_s, None
        while True:
            try:
                return self.c.node_gate()
            except self.c.Stop as exc:
                last = exc
                if time.monotonic() >= end:
                    raise last
                time.sleep(10)

    def _patch_default_routes(self):
        """Without the chaos overlay the fault route is 404; with it, the route exists but must refuse unauthenticated
        callers (401). Either way an unauthenticated caller must not be able to inject."""
        c = self.c

        def default_routes():
            for target in c.TARGETS:
                code = c.kubectl("exec", f"deploy/{target}", "-c", target, "--", "curl", "-s", "-o", "/dev/null", "-m", "5",
                                 "-w", "%{http_code}", "http://127.0.0.1:8080/internal/chaos/v1/faults").strip()
                if code not in ("404", "401"):
                    raise c.Stop(f"unauthenticated chaos route answers {code}")
        c.default_routes = default_routes
        c.order_check = lambda: self._request_receipt("order")["status"] == 200

    def acquire(self) -> None:
        if self.cases_dir == REPO / "chaos" / "cases":
            errors, _ = self.c.validate_catalog()
        else:   # P13 held-out catalog: same per-case safety checks, 3 per family
            errors, _ = self.c.validate_catalog(self.cases_dir, per_family=3, total=12)
        if errors:
            raise self.c.Stop("catalog failed validation")
        self._gate()
        self.c.healthy(self.c.snapshot(), stable=0)
        # The inventory pool legitimately holds up to INVENTORY_DB_POOL_MAX (5) sessions after load; a leak would exceed it.
        # (First real run: F4-11 baseline check failed on a transient above-start count while the pool was within bounds.)
        self.pg_base = max(self.c.pg_sessions(), 5)

    def reservation(self, public_case: dict) -> tuple[list[str], list[dict]]:
        workloads, resources = self._reservation_scope(public_case)
        for resource in resources:
            obj = self._read_target(resource["kind"], resource["name"])
            resource["uid"] = obj["metadata"]["uid"]
        return workloads, resources

    def _reservation_scope(self, public_case: dict) -> tuple[list[str], list[dict]]:
        target = public_case["target"]
        # Upstream 5xx is attributed to order; both affected workloads have a baseline.
        cid = public_case["id"]
        if not isinstance(cid, str) or not re.fullmatch(r"[FN][1-4]-\d{2}", cid):
            raise self.c.Stop("invalid case identifier")
        case = json.loads((self.cases_dir / f"{cid}.yaml").read_text())
        if (self.c.check(case) or case["id"] != cid or case["target"] != target
                or case["expected_signal"] != public_case["expected_signal"]):
            raise self.c.Stop("invalid case definition for reservation")
        mode = case["injection"]["mode"]
        workloads = {target, *({"order"} if public_case["expected_signal"] == "upstream_5xx" else set())}
        if mode not in SUPPORTED_MODES or not workloads <= set(self.TARGETS):
            raise self.c.Stop("requires_dedicated_namespace: no complete mutable_resources reservation")
        resources = [
            {"kind": "Deployment", "namespace": self.c.NS, "name": name,
             "fields": ["/spec/replicas", "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt",
                        "/spec/template/metadata/annotations/liveprobe.io~1restarted-at",
                        "/spec/template/spec/containers/0/resources/limits/memory",
                        *(
                            ["/spec/template/spec/containers/0/image"]
                            if name == target and mode == "bad_image" else []
                        )]}
            for name in sorted(workloads)
        ]
        if mode == "selector_mismatch":
            resources.append({"kind": "Service", "namespace": self.c.NS, "name": target,
                              "fields": ["/spec/selector"]})
        return [f"{self.c.NS}/{name}" for name in sorted(workloads)], resources

    def begin_case(self, case: dict, store: Path, owner: str, resources: list[dict], *, runner) -> None:
        require_host_fence()
        if self.case_scope is not None or (store / "fault-journal.json").exists():
            raise self.c.Stop("previous case has not been settled")
        workloads, expected = self._reservation_scope(case)
        field_scope = [{k: v for k, v in row.items() if k != "uid"} for row in resources]
        if owner != runner.reservation_id or expected != field_scope:
            raise self.c.Stop("evaluation case does not match its reservation")
        self.journal = store / "fault-journal.json"
        journal = {"state": "unrestored", "case_id": case["id"], "owner": owner, "mutable_resources": resources}
        self.c.save(self.journal, journal)
        runner.verify_reservation(workloads, resources)
        self.before = self.c.snapshot()
        self.reserved_baseline = []
        for resource in resources:
            obj = self._current_target(resource)
            entry = {**resource, "fields": {path: self._field(obj, path) for path in resource["fields"]}}
            if resource["kind"] == "Deployment":
                entry["generation"] = obj["metadata"].get("generation")
            self.reserved_baseline.append(entry)
        self.c.save(self.journal, {**journal, "snapshot": self.before,
                                   "reserved_baseline": self.reserved_baseline})
        self._fault_write_unknown = False
        self._fault_operation_id = None
        self._timed_fault_expiry = None
        self._fault_pod = None
        self._hold_stop = None
        self.case_scope = (case["id"], owner, workloads, resources, runner)

    def finish_case(self) -> None:
        if self.mode is not None:
            raise self.c.Stop("fault has not been restored")
        self.journal.unlink()
        self.case_scope = None

    def abandon_case(self) -> None:
        self._stop_hold()

    def release(self) -> None:
        pass

    def inject(self, public_case: dict) -> dict:
        if self.mode is not None:
            raise self.c.Stop("previous injection has not been restored")
        cid = public_case["id"]
        if not isinstance(cid, str) or not re.fullmatch(r"[FN][1-4]-\d{2}", cid):
            raise self.c.Stop("invalid case identifier")
        case = json.loads((self.cases_dir / f"{cid}.yaml").read_text())     # operator side: needs injection params only
        if self.c.check(case) or case["id"] != cid:
            raise self.c.Stop("invalid case definition at injection time")
        mode = case["injection"]["mode"]
        target = case["target"]
        if mode not in SUPPORTED_MODES:
            raise self.c.Stop(f"{cid}: unknown mode {mode}")
        if target not in self.TARGETS:
            raise self.c.Stop(f"{cid}: unexpected target")
        require_host_fence()
        if self.case_scope is None or self.case_scope[0] != cid:
            raise self.c.Stop("live fault injection requires a reserved case baseline")
        _, owner, workloads, resources, runner = self.case_scope
        if (owner != runner.reservation_id or (workloads, resources) != self.reservation(public_case)):
            raise self.c.Stop("live fault injection does not match the case reservation")
        self.signal_seen = None
        gate = self._gate()
        self.c.healthy(self.before, stable=0)
        runner.verify_reservation(workloads, resources)
        for entry in self.reserved_baseline:
            self._current_target(entry)
        if mode in CHAOS_MODES:
            return self._inject_chaos(case, gate)
        self.old_uids = {uid for _, uid, _ in self.c.pod_status(target)}
        params = case["injection"]["parameters"]
        t0 = time.monotonic()
        # The server may complete a request after the client times out.
        self.mode, self.target = mode, target
        kind = "Deployment" if mode == "bad_image" else "Service"
        entry = next(item for item in self.reserved_baseline if item["kind"] == kind and item["name"] == target)
        obj = self._current_target(entry)
        changes = ({f"{self.CONTAINER}/image": params["tag"]} if mode == "bad_image"
                   else {"/spec/selector": {"app": params["selector_value"]}})
        self._fault_write_unknown = True
        self._patch_fields(entry, obj, changes)
        self._fault_write_unknown = False
        self.signal_seen = self.c.signal(target, mode, self.old_uids)
        return {"mode": mode, "node_gate": gate, "signal": self.signal_seen,
                "signal_after_s": round(time.monotonic() - t0, 1)}

    def _inject_chaos(self, case: dict, gate: dict) -> dict:
        target, mode = case["target"], case["injection"]["mode"]
        api, body = CHAOS_MODES[mode], self._chaos_body(case)
        params = case["injection"]["parameters"]
        connections = None
        if api == "pool_exhaust":
            connections = params["connections"]
            code, current = self._cx(target, "GET", "/internal/chaos/v1/faults")
            # The live control holds the entire pool. Its configured capacity is part of case identity.
            if (type(connections) is not int or connections < 1 or code != 200 or current.get("mode") != "off"
                    or current.get("held_connections") != 0 or current.get("pool_max") != connections):
                raise self.c.Stop(f"{target} pool baseline does not match the case's {connections} connections")
        st0 = self.c.pod_status(target)
        restarts0 = max((s.get("restartCount", 0) for _, _, s in st0), default=0)
        t0 = time.monotonic()
        self.mode, self.target = mode, target
        sc, j = self._post_fault(target, body)
        if sc != 202:
            raise self.c.Stop(f"chaos POST {api} on {target} returned {sc}")
        pool = None
        if connections is not None:
            if (j.get("held_connections"), j.get("pool_max")) != (connections, connections) or not j.get("operation_id"):
                raise self.c.Stop(f"{target} did not hold the requested pool or returned no operation id")
            pool = (connections, j["operation_id"])
        # The API's off state cannot authorize another scheduled crash or OOM.
        if api not in TIMED_POD_FAULTS:
            self._start_hold(target, body)
        sig = self._chaos_signal(target, api, restarts0, params.get("delay_ms", 0), pool=pool)
        if not sig:
            self._stop_hold()
            raise self.c.Stop(f"expected {api} symptom on {target} not observed")
        self.signal_seen = sig
        proof = {"mode": mode, "api": api, "node_gate": gate, "signal": sig, "signal_after_s": round(time.monotonic() - t0, 1)}
        if pool:
            proof.update(held_connections=connections, operation_id=pool[1])
        if api in TIMED_POD_FAULTS:
            proof.update(operation_id=j["operation_id"], expires_at=j["expires_at"])
        return proof

    def _request_receipt(self, target: str) -> dict:
        paths = {"inventory": "/api/stock/a", "order": "/api/orders/check?item=a"}
        response = self.c.kubectl("exec", f"deploy/{target}", "-c", target, "--", "curl", "-s", "-o", "/dev/null",
                                  "-m", "5", "-w", "%{http_code} %{time_total}",
                                  f"http://127.0.0.1:8080{paths[target]}", timeout=12)
        code, elapsed = response.strip().split()
        return {"status": int(code), "latency_ms": round(float(elapsed) * 1_000, 3)}

    def verify_outcome(self, public_case: dict) -> dict:
        if self.mode is None or self.target not in self.TARGETS or not self.signal_seen:
            return {"status": "unobserved", "reason": "initial_fault_not_confirmed"}
        target = self.target
        deployment = self.c.obj("deployment", target)
        status, metadata = deployment["status"], deployment["metadata"]
        desired = deployment["spec"].get("replicas", 1)
        ready = status.get("readyReplicas", 0)
        updated = status.get("updatedReplicas", 0)
        endpoints = self.c.endpoints(target)
        if self.mode == "bad_image":
            image = next(container["image"] for container in deployment["spec"]["template"]["spec"]["containers"]
                         if container["name"] == target)
            cleared = image == self.before[target]["image"]
        elif self.mode == "selector_mismatch":
            cleared = self.c.obj("service", target)["spec"]["selector"] == self.before[target]["selector"]
        elif CHAOS_MODES[self.mode] in TIMED_POD_FAULTS:
            cleared = self._timed_fault_cleared(target)
        else:
            self._stop_hold()
            try:
                if self._forget_deleted_fault_pod():
                    self._fault_operation_id = None
                code, state = self._cx(target, "GET", "/internal/chaos/v1/faults")
                cleared = code == 200 and state.get("mode") == "off" and state.get("held_connections", 0) == 0
            except (self.c.Stop, ValueError, subprocess.SubprocessError):
                cleared = False

        receipts = []
        callers = {target, "order"} if public_case.get("expected_signal") == "upstream_5xx" else {target}
        for caller in sorted(callers):
            for _ in range(2):
                try:
                    receipt = self._request_receipt(caller)
                except (self.c.Stop, ValueError, subprocess.SubprocessError):
                    receipt = {"status": None, "latency_ms": None, "transport": "probe_failed"}
                receipts.append({"workload": caller, **receipt})
        checks = {"current_generation": status.get("observedGeneration") == metadata.get("generation")
                  and metadata.get("generation") is not None,
                  "replicas_ready": desired > 0 and ready == desired,
                  "current_template_ready": desired > 0 and updated == desired and status.get("replicas", 0) == desired,
                  "ready_endpoint": endpoints > 0,
                  "fault_cleared": cleared, "original_request_ok": all(row["status"] == 200 for row in receipts)}
        if self.mode == "controlled_latency":
            case = json.loads((self.cases_dir / f"{public_case['id']}.yaml").read_text())
            observed_threshold = case["injection"]["parameters"]["delay_ms"] * 0.8
            checks["latency_below_fault_threshold"] = all(row["latency_ms"] is not None and row["latency_ms"] < observed_threshold
                                                           for row in receipts)
        return {"status": "healthy" if all(checks.values()) else "unhealthy", "checks": checks, "original_requests": receipts,
                "ready_replicas": ready, "ready_endpoints": endpoints}

    def restore_baseline(self, public_case: dict):
        info = {"case": public_case["id"], "ok": False}
        try:
            self._stop_hold()
            if self._fault_write_unknown:
                raise self.c.Stop("fault request outcome is unknown; baseline remains quarantined")
            if self.mode is not None:
                for entry in self.reserved_baseline:
                    self._current_target(entry)
                if self.mode in CHAOS_MODES:
                    self._chaos_restore(self.target)
                self._restore_reserved_fields()
            end = time.monotonic() + 150
            while True:
                try:
                    self.c.healthy(self.before, stable=self.stable_s, pg_max=self.pg_base)
                    for entry in self.reserved_baseline:
                        current = self._current_target(entry)
                        if any(self._field(current, path) != value for path, value in entry["fields"].items()):
                            raise self.c.Stop("reserved fields did not return to baseline")
                    break
                except self.c.Stop:
                    if time.monotonic() >= end:
                        raise
                    time.sleep(3)
            info.update(ok=True, checks=public_case.get("baseline_checks", []), stable_s=self.stable_s,
                        rearms=getattr(self, "rearms", 0),
                        rearm_stopped_by_change=getattr(self, "rearm_stopped_by_change", False))
        except Exception as exc:  # noqa: BLE001 - reported as an unverified baseline; scheduler quarantines
            info.update(ok=False, error_type=type(exc).__name__, error=str(exc)[:200])
        if info["ok"]:
            self.mode = self.target = None
        return info["ok"], info


def _last_line(text) -> str:
    """The last non-empty line of a command's output for a log: printable characters, credentials in a URL and long
    tokens masked, at most 200 characters."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    line = "".join(ch for ch in (lines[-1] if lines else "none") if ch.isprintable())
    # A long run of token characters is masked only when it holds a digit, so the product's event names stay readable.
    line = re.sub(r"://\S+@", "://***@", line)
    line = re.sub(r"(?<![A-Za-z0-9_-])(?=[A-Za-z_-]*[0-9])[A-Za-z0-9_-]{32,}", "***", line)
    return line[:200]


class CodexInClusterRunner(InferenceRunner):
    """Runs one (case, arm) through the real engine inside the liveprobe-api pod."""
    runner_id = "codex-in-cluster/1 (liveprobe-api: python -m app.evalrun; subscription Codex CLI only)"
    is_fake = False

    def __init__(self, timeout_s: int = 1500):
        if timeout_s <= 300:
            raise ValueError("runner timeout must leave 300 seconds for settlement")
        self.timeout_s = timeout_s
        self.reservation_id = None

    def _exec(self, *argv, timeout=None):
        return subprocess.run(["kubectl", "--context", CONTEXT, "-n", SYS_NS, "exec", "deploy/liveprobe-api", "-c", "api",
                               "--", "python", "-m", "app.evalrun", *argv], text=True, capture_output=True,
                              timeout=timeout or self.timeout_s)

    def check_revision(self):
        r = self._exec("revision", timeout=60)
        if r.returncode:
            raise RuntimeError("evaluation requires database revision 0014 or later")

    def reserve(self, workloads: list[str], resources: list[dict]) -> str:
        owner = uuid4().hex
        args = [arg for workload in workloads for arg in ("--workload", workload)]
        r = self._exec("reserve", "--owner", owner, "--ttl", str(self.timeout_s + 1800),
                       "--resources", json.dumps(resources), *args, timeout=60)
        if r.returncode:
            raise RuntimeError("evaluation reservation refused (overlap, active owner or invalid scope)")
        self.reservation_id = owner
        return owner

    def verify_reservation(self, workloads: list[str], resources: list[dict]) -> None:
        if self.reservation_id is None:
            raise RuntimeError("fault injection requires an active reservation")
        args = [arg for workload in workloads for arg in ("--workload", workload)]
        r = self._exec("verify-reservation", "--owner", self.reservation_id,
                       "--resources", json.dumps(resources), *args, timeout=60)
        if r.returncode:
            raise RuntimeError("fault injection requires database revision 0014 and a matching case reservation")

    def release(self):
        if self.reservation_id is None:
            return
        # Closing-85: the product refuses a release until every effect of the incident has settled, and that can come
        # a little after the fixture cleanup. One refusal used to end a verified run as "cleanup unverified". Ask again
        # for a bounded time. The product's own conditions still decide. The log keeps what the product answered (the
        # error class on its result line, and its last log line) and how long it took to accept.
        started = time.monotonic()
        deadline, refusals = started + RELEASE_WAIT_S, 0
        while True:
            r = self._exec("release", "--owner", self.reservation_id, timeout=60)
            waited = round(time.monotonic() - started)
            if not r.returncode:
                break
            refusals += 1
            results = [line for line in str(r.stdout or "").splitlines() if line.startswith(RESULT_PREFIX)]
            print(f"evaluation release refused ({refusals}, after {waited} s): "
                  f"result {_last_line(results[-1] if results else '')}; stderr {_last_line(r.stderr)}",
                  file=sys.stderr, flush=True)
            if time.monotonic() >= deadline:
                raise RuntimeError("could not release evaluation reservation")
            time.sleep(RELEASE_RETRY_S)
        if refusals:
            print(f"evaluation release accepted after {refusals} refusal(s) in {waited} s", file=sys.stderr, flush=True)
        self.reservation_id = None

    def end(self, iid: int | None = None) -> dict:
        if self.reservation_id is None:
            return {"settled": False}
        incident = ("--incident", str(iid)) if iid is not None else ()
        try:
            result = self._exec("end", *incident, "--reservation", self.reservation_id, timeout=180)
            if result.returncode == 0:
                for line in reversed(result.stdout.splitlines()):
                    if line.startswith(RESULT_PREFIX):
                        receipt = json.loads(line[len(RESULT_PREFIX):])
                        if isinstance(receipt, dict) and "error" not in receipt and receipt.get("settled") is True:
                            fields = ("settled", "incident_id", "memory_search_count", "executed_fixed_level")
                            return {key: receipt[key] for key in fields if key in receipt}
                        break
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            pass
        return {"settled": False}

    def _missing_result(self, error: str, *, judgment: bool, engine: dict | None = None) -> RunResult:
        receipt = self.end()
        output = {**receipt, "cost_usd": None}
        if judgment:
            if engine is None:
                output["invalid_reason"] = "engine_result_unverified"
            else:
                count, reason = validate_judgment_result(engine, receipt, settled=receipt.get("settled") is True,
                                                         fixed_level=None)
                output.update(memory_search_count=count, invalid_reason=reason, error=error)
        return RunResult(False, None, output, error)

    def run(self, arm, public_case: dict) -> RunResult:
        spec = evalrun_payload(arm)
        judgment = is_judgment_arm(arm)
        if self.reservation_id is None:
            raise RuntimeError("runner requires an active case reservation")
        try:
            r = self._exec("run", "--case", public_case["id"], "--target", public_case["target"],
                           "--signal", public_case["expected_signal"], "--arm", json.dumps(spec),
                           "--reservation", self.reservation_id, "--wait", str(self.timeout_s - 300))
        except subprocess.TimeoutExpired:
            return self._missing_result(f"runner timeout after {self.timeout_s}s", judgment=judgment)
        except (OSError, subprocess.SubprocessError):
            return self._missing_result("runner transport failed", judgment=judgment)
        line = next((ln for ln in reversed(r.stdout.splitlines()) if ln.startswith(RESULT_PREFIX)), None)
        if line is None:
            return self._missing_result(f"no result line (rc={r.returncode})", judgment=judgment)
        try:
            data = json.loads(line[len(RESULT_PREFIX):])
            if not isinstance(data, dict):
                raise ValueError("expected a result object")
            cost = data.get("cost_usd")
            if cost is not None:
                if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
                    raise ValueError("invalid cost")
                cost = float(cost)
            iid = data.get("incident_id")
            if "settled" in data and type(data["settled"]) is not bool:
                raise ValueError("invalid settlement receipt")
            if (any(not isinstance(data.get(key, {}), dict) for key in ("telemetry", "outcome"))
                    or not isinstance(data.get("model_calls", []), list)
                    or not isinstance(data.get("telemetry", {}).get("failed_calls", []), list)):
                raise ValueError("invalid result fields")
            if "error" in data:
                if not isinstance(data["error"], str) or not data["error"]:
                    raise ValueError("invalid error result")
            elif (type(iid) is not int or iid <= 0
                  or data.get("driver_state") not in ("final", "awaiting_answer", "timed_out", "refused", "driver_active")
                  or "settled" not in data or "cost_usd" not in data
                  or (data["settled"] and data["driver_state"] in ("refused", "driver_active"))):
                raise ValueError("invalid driver result")
        except (ValueError, RecursionError, OverflowError):
            return self._missing_result("malformed evaluation driver result", judgment=judgment)
        if "error" in data:
            return self._missing_result(data["error"], judgment=judgment, engine=data)
        if r.returncode != 0:
            return self._missing_result(f"evaluation driver exited with rc={r.returncode}", judgment=judgment)
        if data.get("driver_state") == "timed_out":
            return RunResult(False, cost, data, "evaluation driver timed out")
        if judgment:
            level = (spec.get("fixed_workflow") or "COMPLEX").upper() if spec["strategy"] == "fixed_group" else None
            # Non-interactive evalrun returns the end receipt after settling the incident.
            count, reason = validate_judgment_result(data, data, settled=data["settled"], fixed_level=level)
            data["memory_search_count"] = count
            if reason is not None:
                data["invalid_reason"] = reason
                return RunResult(False, cost, data, reason)
        tel = data.get("telemetry", {})
        # a run whose analysis never produced a real model answer is an infrastructure failure, not a result
        if tel.get("failed_calls") and not data.get("model_calls"):
            return RunResult(False, 0.0, data, "no model call succeeded")
        return RunResult(True, cost, data)
