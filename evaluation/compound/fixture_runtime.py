"""Run-scoped fixture timing and read-only business probes."""

from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import random
from subprocess import CalledProcessError, TimeoutExpired
from threading import Event
import time

from .builtin_cases import ab_load_plan
from .common_grader import LOAD_APPEND_SLACK_SECONDS, ObservationTimeout
from .fixture.d_traffic import shoots
from .operator_policy import check_cap
from .scenario_registry import RUN_LABEL

active_fixture = ContextVar("compound_active_fixture", default=None)
TRAFFIC_CLOCK = "/tmp/compound-load-clock"
EARLY_LAUNCH_TOLERANCE_S = 0.25
DEFAULT_OFFSETS = {"decoy": 90, "fault": 150, "reflect": 155, "rollout": 180}
TRAFFIC_RESULTS = """
import json, sys
from pathlib import Path
since, until = map(float, sys.argv[1:3])
start, end = map(int, sys.argv[3:5])
clock, results = map(Path, sys.argv[5:])
if not clock.is_file() or not results.is_file():
    print("null")
else:
    rows = []
    errors = 0
    with results.open() as stream:
        for line in stream:
            if line.endswith("\\n"):
                row = json.loads(line)
                if start <= row[0] < end:
                    rows.append(row)
                if isinstance(row, list) and len(row) == 7:
                    finished, status = row[3], row[6]
                    if (type(finished) in (int, float) and since < finished <= until
                            and type(status) is int and (status == 0 or 500 <= status < 600)):
                        errors += 1
    print(json.dumps({"clock": json.loads(clock.read_text()), "rows": rows, "errors_5xx": errors}))
"""


class KubectlError(RuntimeError):
    """kubectl exited with nonzero status."""


QUERY_TRANSPORT_ERRORS = (OSError, TimeoutExpired, CalledProcessError, KubectlError)


class _TrafficPodNotUnique(RuntimeError):
    pass


def _assess_schedule(evidence, value, expected, seed, t0, start, end, window):
    load_clock = value.get("clock")
    malformed_clock = (not isinstance(load_clock, list) or len(load_clock) != 2 or type(load_clock[0]) is not int
                       or type(load_clock[1]) not in (int, float) or not -math.inf < load_clock[1] < math.inf)
    malformed_row = False
    observed = {}
    matched = set()
    duplicate = early = reversed_times = False
    late_count = row_count = 0
    max_lag = 0.0
    for row in value["rows"]:
        if not isinstance(row, list) or len(row) != 7:
            malformed_row = True
            continue
        tick, index, started, finished, channel, sku, status = row
        if (any(type(field) is not int for field in (tick, index, status))
                or any(type(stamp) not in (int, float) or not -math.inf < stamp < math.inf
                       for stamp in (started, finished))
                or not isinstance(channel, str) or not isinstance(sku, str)):
            malformed_row = True
            continue
        if tick >= start and (not window.quiet or tick < end):
            key = tick, index
            due = t0 + tick / 20
            duplicate |= key in observed
            early |= started < due - EARLY_LAUNCH_TOLERANCE_S
            late_count += started > due + 2
            max_lag = max(max_lag, started - due)
            reversed_times |= finished < started
            observed[key] = channel, sku
            if observed[key] == expected.get(key):
                matched.add(key)
            row_count += 1

    evidence.update(observed=len(observed), late_count=late_count, max_lag_s=max_lag,
                    missing_count=len(expected) - len(matched), extra_count=row_count - len(matched))
    if malformed_clock:
        return
    if load_clock != [seed, t0]:
        evidence.update(branch="clock_mismatch", available=True)
        return
    errors = value.get("errors_5xx")
    if malformed_row or type(errors) is not int or errors < 0:
        return
    evidence.update(available=True, errors_5xx=errors)
    if reversed_times:
        evidence["branch"] = "malformed"
    elif late_count:
        evidence["branch"] = "schedule_late"
    elif early:
        evidence["branch"] = "schedule_early"
    elif duplicate:
        evidence["branch"] = "duplicate"
    elif not expected or observed != expected:
        evidence["branch"] = "count_mismatch"
    else:
        evidence["passed"] = True
        del evidence["branch"]


def _measured_counts(sample):
    if not isinstance(sample, dict) or "error" in sample:
        return False
    for app in ("shop-stock", "shop-order"):
        row = sample.get(app)
        if not isinstance(row, dict) or "error" in row:
            return False
        for key in ("requests", "errors_5xx"):
            value = row.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                return False
    return True


@dataclass
class FixtureContext:
    definition: object
    kube: object
    namespace: str
    run_id: str
    seed: int
    timing: dict
    marks: dict
    clock: object = time.time
    sleep: object = time.sleep
    runner: object = None
    baseline: object = None
    writes: object = None
    evidence_floor: float = 0
    fixture_created: bool = False
    ready_at: float = 0
    limitrange: dict | None = None
    confinement: object = None
    milestones: dict = field(default_factory=dict)
    fixture_images: dict | None = None
    reservation_scope: tuple[list[str], list[dict]] | None = None
    product: object = None
    incident_id: int | None = None
    control: bool = False
    safety_stop: object = lambda: False
    load_identity: tuple | None = None
    load_plan: list | None = None
    grade_window: object = None
    load_checks: dict = field(default_factory=dict)
    observation_stop: Event | None = None
    remedy_inflight: bool = False
    run_cap: int | None = None
    metrics_diagnostics: dict | None = None

    def check_stop(self):
        if self.safety_stop():
            raise RuntimeError("operator_safety_stop")
        if self.run_cap is not None and "deadline" in self.marks:
            check_cap(self.marks["deadline"], self.clock)
        for writer in (self.baseline, self.writes):
            if writer and writer.confinement:
                writer.confinement.check()

    def record_injection(self):
        """Capture the host time just before dispatching the first fault write."""
        self.check_stop()
        if "injection" in self.marks:
            raise RuntimeError("fault injection clock was already started")
        self.marks["injection"] = self.clock()
        if self.run_cap is not None:
            self.marks["deadline"] = self.marks["injection"] + self.run_cap

    def at(self, name):
        due = self.ready_at + self.timing[name]
        self.sleep(max(0, due - self.clock()))
        self.check_stop()
        actual = self.clock()
        self.milestones[name] = {"due_at": due, "actual_at": actual}
        if actual - due > 5:
            raise RuntimeError(f"fault schedule missed {name}")

    def _traffic(self):
        pods = self.resource_list("pods", f"{RUN_LABEL}={self.run_id},app=shop-traffic")
        if not isinstance(pods, list):
            raise ValueError("invalid run load Pod list")
        running = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")
                   and pod.get("status", {}).get("phase") == "Running"]
        if len(running) != 1:
            raise _TrafficPodNotUnique("run load Pod is not uniquely running")
        return running[0]

    def traffic_pod(self):
        return self._traffic()["metadata"]["name"]

    @staticmethod
    def traffic_identity(pod):
        state = next((row for row in pod["status"].get("containerStatuses", ()) if row["name"] == "traffic"), {})
        if not state.get("containerID") or "running" not in state.get("state", {}):
            return None
        return pod["metadata"]["uid"], state["containerID"], state["restartCount"]

    def start_load(self):
        self.check_stop()
        pod = self._traffic()
        self.load_identity = self.traffic_identity(pod)
        if self.load_identity is None:
            raise RuntimeError("run load container identity unavailable at T0")
        container = next(row for row in pod["spec"]["containers"] if row["name"] == "traffic")
        self.load_plan = json.loads(next(row["value"] for row in container["env"] if row["name"] == "PLAN"))
        self.check_stop()
        output = self.kube("-n", self.namespace, "exec", pod["metadata"]["name"], "-c", "traffic", "--", "python", "-c",
                           "import json, os, sys, time; from pathlib import Path; "
                           "path = Path(sys.argv[1]); check = path.with_suffix('.new'); now = time.time(); "
                           "assert not path.exists(); check.write_text(json.dumps([int(sys.argv[2]), now])); "
                           "os.replace(check, path); print(now)", TRAFFIC_CLOCK, str(self.seed))
        self.milestones["t0"] = float(output)
        self.milestones["load_identity"] = self.load_identity

    def resource_list(self, kind, selector, **kwargs):
        return json.loads(self.kube("-n", self.namespace, "get", kind, "-l", selector, "-o", "json", **kwargs))["items"]

    def load_alive(self):
        if self.grade_window is not None:
            return self.load_window(self.grade_window)["passed"]
        return self.load_identity is not None and self.traffic_identity(self._traffic()) == self.load_identity

    def _load_pod(self):
        try:
            pod = self._traffic()
            if self.traffic_identity(pod) == self.load_identity:
                return pod, None
            return None, "identity_changed"
        except _TrafficPodNotUnique:
            return None, "pod_not_unique"
        except ObservationTimeout:
            raise
        except QUERY_TRANSPORT_ERRORS as exc:
            return None, f"pod_lookup_failed:{type(exc).__name__}"
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
            return None, f"pod_lookup_failed:{type(exc).__name__}"

    def load_window(self, window):
        """Cache completed observations only. Stops and caps propagate to the runner."""
        if window not in self.load_checks:
            self.load_checks[window] = self._load_window(window)
        return self.load_checks[window]

    def _load_window(self, window):
        evidence = {"available": False, "passed": False, "expected": 0, "observed": 0, "errors_5xx": 0,
                    "branch": "malformed"}
        if self.load_identity is None:
            evidence["branch"] = "identity_changed"
            return evidence
        t0 = self.milestones.get("t0")
        if type(t0) not in (int, float) or not -math.inf < t0 < math.inf:
            return evidence
        if window.since < t0:
            evidence.update(available=True, branch="clock_mismatch")
            return evidence
        start = math.floor((window.since - t0) * 20) + 1
        end = math.floor((window.until - t0) * 20) + 1
        # A later scheduled launch can finish inside the quiet window if it starts early.
        read_end = end + int(EARLY_LAUNCH_TOLERANCE_S * 20) if window.quiet else end
        rng = random.Random(self.seed)
        expected = {(tick, index): (channel, sku) for tick in range(end)
                    for index, channel, sku in shoots(self.load_plan, rng, tick) if tick >= start}
        evidence["expected"] = len(expected)
        pod, read_failure = self._load_pod()
        if pod is not None:
            # A launch may lag by 2s, I/O takes up to 5s, then allow 1s for append.
            self.sleep(max(0, window.until + LOAD_APPEND_SLACK_SECONDS - self.clock()))
            try:
                value = json.loads(self.kube("-n", self.namespace, "exec", pod["metadata"]["name"], "-c", "traffic", "--",
                                            "python", "-c", TRAFFIC_RESULTS, str(window.since), str(window.until),
                                            str(max(0, start - 200)), str(read_end),
                                            TRAFFIC_CLOCK, "/tmp/shop-traffic-schedule.jsonl"))
            except ObservationTimeout:
                raise
            except (OSError, TimeoutExpired, KubectlError) as exc:
                evidence["branch"] = f"exec_failed:{type(exc).__name__}"
                return evidence
            except (AttributeError, KeyError, TypeError, ValueError):
                return evidence  # Includes UnicodeDecodeError from the exec and malformed JSON.
            _, read_failure = self._load_pod()
            if isinstance(value, dict) and isinstance(value.get("rows"), list):
                _assess_schedule(evidence, value, expected, self.seed, t0, start, end, window)
        if read_failure:
            evidence.update(branch=read_failure, passed=False, errors_5xx=0,
                            available=read_failure in ("identity_changed", "pod_not_unique"))
        return evidence

    def config_value(self, name, key):
        return self.get("ConfigMap", name).get("data", {}).get(key)

    def get(self, kind, name):
        return json.loads(self.kube("-n", self.namespace, "get", kind, name, "-o", "json"))

    def same_limitrange(self):
        if self.limitrange is None:
            raise RuntimeError("fixture LimitRange has no baseline")
        current = self.get("LimitRange", self.limitrange["metadata"]["name"])
        return (current["metadata"]["uid"] == self.limitrange["metadata"]["uid"]
                and current["spec"] == self.limitrange["spec"])

    def sql(self, pod, statement, database="shop"):
        self.assert_pod(pod)
        return self.kube("-n", self.namespace, "exec", pod, "-c", "postgres", "--", "psql", "-XqAt",
                         "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", database, "-c", statement).strip()

    def assert_pod(self, pod):
        if self.get("Pod", pod)["metadata"].get("labels", {}).get(RUN_LABEL) != self.run_id:
            raise RuntimeError("probe Pod belongs to a different run")

    def writes_in_window(self, pod, window):
        value = self.sql(pod, f"select count(*) from reservation_log where at > to_timestamp({window.since:.3f}) "
                             f"and at <= to_timestamp({window.until:.3f})")
        return int(value) > 0

    def order_requests(self, channel, skus):
        script = """
import json, sys, urllib.error, urllib.parse, urllib.request
channel, *skus = sys.argv[1:]
statuses = []
for sku in skus:
    query = urllib.parse.urlencode(dict(channel=channel, sku=sku))
    try:
        req = urllib.request.Request(f"http://shop-order:8080/api/orders?{query}", method="POST")
        with urllib.request.urlopen(req, timeout=15) as response:
            statuses.append(response.status)
    except (urllib.error.URLError, TimeoutError):
        statuses.append(0)
print(json.dumps(statuses))
"""
        output = self.kube("-n", self.namespace, "exec", self.traffic_pod(), "--", "python", "-c", script,
                           channel, *skus)
        statuses = json.loads(output)
        return len(statuses) == len(skus) and all(status in (201, 202) for status in statuses)

    def observation_context(self, window, clock, stop=None):
        view = copy(self)
        view.grade_window = window
        view.load_checks = {}
        view.clock = clock
        view.observation_stop = stop if stop is not None else Event()

        def bounded_kube(*args, timeout=120, **kwargs):
            view.check_observation()
            return self.kube(*args, timeout=min(timeout, window.remaining(clock)), **kwargs)

        view.kube = bounded_kube
        return view

    def check_observation(self):
        try:
            self.check_stop()
        except BaseException:
            if self.observation_stop is not None:
                self.observation_stop.set()
            raise
        if self.observation_stop is not None and self.observation_stop.is_set():
            raise ObservationTimeout("grader observation stopped")

    def business_pods(self):
        from liveprobe.app.k8s import parse_ts

        items = self.resource_list("pods", f"{RUN_LABEL}={self.run_id},app in (shop-stock,shop-order)")
        current = {}
        for pod in items:
            meta = pod["metadata"]
            labels = meta["labels"]
            if labels.get(RUN_LABEL) != self.run_id or labels.get("app") not in ("shop-stock", "shop-order"):
                raise ValueError("unexpected business Pod in run inventory")
            created = parse_ts(meta.get("creationTimestamp"))
            if created is None or created.tzinfo is None:
                raise ValueError("missing business Pod creation time")
            current[meta["name"]] = dict(uid=meta["uid"], app=labels["app"], created=created.timestamp(),
                                         deleting=meta.get("deletionTimestamp"), present=True)
        if self.grade_window is not None:
            self.milestones.setdefault("grader_pods", {})[str(self.grade_window.until)] = current
        return current, items

    def metrics_window(self, window):
        from .liveprobe_arm import health, healthy_sample

        items = []
        scrape_failures = set()
        inventory_at = None
        try:
            facts, items = self.business_pods()
            inventory_at = self.clock()
            if facts:
                if self.metrics_diagnostics is not None:
                    self.metrics_diagnostics["facts"] = facts
                sample = health(max(window.since, self.evidence_floor), window.until, namespace=self.namespace,
                                strict_window=True, pods=facts, completed_at=window.completed_at,
                                deadline=window.deadline, before_exec=self.check_observation,
                                diagnostics=self.metrics_diagnostics)
                if self.metrics_diagnostics is not None:
                    self.metrics_diagnostics["sample"] = sample
                window.remaining(self.clock)
                if _measured_counts(sample):
                    return healthy_sample(sample), []
                if isinstance(sample, dict):
                    scrape_failures = {app for app, row in sample.items() if isinstance(row, dict)
                                       and row.get("error") in ("failed scrape", "scrape gap")}
        except (TimeoutExpired, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            if self.metrics_diagnostics is not None:
                self.metrics_diagnostics["read_exception"] = exc
            self.check_stop()  # Preserve safety stops independently of evidence availability.
        return None, self._window_pod_failures(window, items, scrape_failures, inventory_at)

    def _window_pod_failures(self, window, pods, scrape_failures, inventory_at):
        from liveprobe.app.k8s import parse_ts

        since = max(window.since, self.evidence_floor)
        failures = []
        for pod in pods:
            metadata, status = pod["metadata"], pod.get("status", {})
            uid = metadata["uid"]
            affected = metadata["labels"]["app"] in scrape_failures
            if scrape_failures and not affected:
                continue
            for condition in status.get("conditions", []):
                if affected and condition["type"] == "Ready" and condition["status"] == "False":
                    transition = parse_ts(condition.get("lastTransitionTime"))
                    # A late inventory read requires evidence that the Pod was already unready at cutoff.
                    if inventory_at <= window.until or (transition and transition.tzinfo
                                                        and transition.timestamp() <= window.until):
                        failures.append({"pod_uid": uid, "reason": "PodNotReady"})
            for container in status.get("containerStatuses", []):
                for key in ("state", "lastState"):
                    terminated = container.get(key, {}).get("terminated", {})
                    reason = terminated.get("reason", "Terminated")
                    # Keep the independent in-window OOM evidence on query failures and timeouts.
                    if not affected and reason != "OOMKilled":
                        continue
                    at = parse_ts(terminated.get("finishedAt"))
                    if at and at.tzinfo and since < at.timestamp() <= window.until:
                        failures.append({"pod_uid": uid, "container": container["name"],
                                         "reason": reason, "finished_at": at.isoformat()})
                if affected and container.get("restartCount", 0) > 0:
                    # The count alone cannot date the restart to this window.
                    state = container.get("state", {})
                    at = parse_ts((state.get("running") or state.get("terminated") or {}).get("startedAt"))
                    if at and at.tzinfo and since < at.timestamp() <= window.until:
                        failures.append({"pod_uid": uid, "container": container["name"], "reason": "Restarted",
                                         "started_at": at.isoformat()})
        return failures

    def clean_errors(self, window):
        healthy, failures = self.metrics_window(window)
        if self.load_window(window)["errors_5xx"]:
            return False
        if healthy is None and not failures:
            raise RuntimeError("common grader metrics unavailable")
        return healthy is True


def seed_load(objects, seed, *, name, system=None):
    for obj in objects:
        if obj["kind"] == "Deployment" and obj["metadata"]["name"] == "shop-traffic":
            container = obj["spec"]["template"]["spec"]["containers"][0]
            env = container.setdefault("env", [])
            env[:] = [item for item in env if item["name"] != "COMPOUND_LOAD_SEED"]
            env.append({"name": "COMPOUND_LOAD_SEED", "value": str(seed)})
            env_names = {row["name"] for row in env}
            if "COMPOUND_LOAD_WARMUP" not in env_names:
                from .k8s import LOADGEN

                if container.get("command") == ["python", "-c", LOADGEN]:
                    env.append({"name": "COMPOUND_LOAD_WARMUP", "value": "1"})
            if name in ("C3", "C3c"):
                plan = next(row for row in env if row["name"] == "PLAN")
                if "COMPOUND_LOAD_WARMUP_PLAN" not in env_names:
                    warmup_plan = json.loads(plan["value"])[:1]
                    env.append({"name": "COMPOUND_LOAD_WARMUP_PLAN", "value": json.dumps(warmup_plan)})
                plan["value"] = json.dumps(ab_load_plan(name))
            script = Path(__file__).with_name("fixture") / "d_traffic.py"
            container["command"] = ["python", "-c", script.read_text()]
        if system:
            obj["metadata"].setdefault("labels", {})["app.kubernetes.io/part-of"] = system
            _system_label(obj, system)
    return objects


def _system_label(node, system):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "app.kubernetes.io/part-of":
                node[key] = system
            else:
                _system_label(value, system)
    elif isinstance(node, list):
        for item in node:
            _system_label(item, system)
