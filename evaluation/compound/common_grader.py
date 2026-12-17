"""Grade every remediation using the same two timed, independent windows."""

from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from copy import copy
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from enum import Enum
from functools import partial
from subprocess import TimeoutExpired
from threading import Event, Lock
import json
import math
import subprocess
import time

from liveprobe.app.eval_contract import WINDOW_LENGTH_SECONDS, WINDOWS

from .builtin_cases import continued_load
from .operator_policy import check_cap
from .scenario_registry import RUN_LABEL
SETTLE_TIMEOUT_SECONDS = 300
QUIET_SECONDS = 15
LOAD_APPEND_SLACK_SECONDS = 8
EARLY_WAKE_RETRY_MAX_S = 1.0


class InsufficientObservation(Enum):
    COVERAGE = "insufficient_coverage"
    BOUNDARY = "ambiguous_window_boundary"


class ObservationTimeout(TimeoutError):
    """The grader's observation budget expired or its workers were stopped."""


class _SettlementExpired(Exception):
    """The common settlement deadline expired before this observation completed."""


@dataclass(frozen=True)
class Window:
    seconds: int
    since: float
    until: float
    completed_at: float | None = None
    quiet: bool = False

    @property
    def deadline(self):
        return self.until + WINDOW_LENGTH_SECONDS - 1

    def remaining(self, clock):
        seconds = self.deadline - clock()
        if seconds <= 0:
            raise ObservationTimeout("grader observation deadline")
        return seconds


active_observation = ContextVar("grader_observation", default=None)


class ObservationStop(Event):
    def __init__(self, window, clock):
        super().__init__()
        self.window = window
        self.clock = clock
        self._launch_lock = Lock()

    def set(self):
        with self._launch_lock:
            super().set()

    def run(self, command, *, input, stdout, timeout):
        # Stop and process creation have a single order. Other checks can
        # launch or stop while this child is running.
        with self._launch_lock:
            if self.is_set():
                raise ObservationTimeout("grader observation stopped")
            self.window.remaining(self.clock)
            process = subprocess.Popen(command, stdin=subprocess.PIPE if input is not None else None,
                                       stdout=stdout, stderr=subprocess.PIPE, text=True)
        with process:
            try:
                output, error = process.communicate(input, timeout=min(timeout, self.window.remaining(self.clock)))
            except BaseException:
                process.kill()
                raise
        return subprocess.CompletedProcess(command, process.returncode, output, error)


def _current(context, kind, name):
    value = context.kube("-n", context.namespace, "get", kind, name, "--ignore-not-found", "-o", "json")
    return json.loads(value) if value.strip() else None


def _rollout(obj, kind):
    spec, status = obj["spec"], obj.get("status", {})
    desired = spec.get("replicas", 1)
    if status.get("observedGeneration", -1) < obj["metadata"]["generation"]:
        return False
    if kind == "Deployment":
        return all(status.get(field, 0) == desired for field in ("updatedReplicas", "replicas", "availableReplicas"))
    partition = spec.get("updateStrategy", {}).get("rollingUpdate", {}).get("partition", 0)
    return (status.get("readyReplicas", 0) == status.get("replicas", 0) == desired
            and status.get("updatedReplicas", 0) >= desired - partition
            and (partition > 0 or desired == 0 or status.get("currentRevision") == status.get("updateRevision")))


def _service_endpoints(context, service):
    name = service["metadata"]["name"]
    selector = service["spec"].get("selector") or {}
    if service["spec"].get("type") == "ExternalName":
        return True
    slices = context.resource_list("endpointslices", f"kubernetes.io/service-name={name}")
    if not selector:
        # A selectorless Service delegates endpoint management to its publisher.
        return bool(slices) and any(endpoint.get("addresses") and endpoint.get("conditions", {}).get("ready") is not False
                                    for item in slices for endpoint in item.get("endpoints", []))
    pods = context.resource_list("pods", ",".join(f"{k}={v}" for k, v in sorted(selector.items())))
    ports = service["spec"].get("ports", [])

    def target_ports(pod):
        pod_ports = {(port.get("name"), port.get("protocol", "TCP")): port["containerPort"]
                     for container in pod.get("spec", {}).get("containers", [])
                     for port in container.get("ports", [])}
        result = set()
        for port in ports:
            protocol = port.get("protocol", "TCP")
            target = port.get("targetPort", port["port"])
            resolved = pod_ports.get((target, protocol)) if isinstance(target, str) else target
            if resolved is not None:
                result.add((port.get("name") or "", protocol, resolved))
        return frozenset(result)

    publish_unready = service["spec"].get("publishNotReadyAddresses")
    expected = {(p["metadata"]["uid"], address["ip"], target_ports(p))
                for p in pods if not p["metadata"].get("deletionTimestamp")
                and p["metadata"].get("labels", {}).get(RUN_LABEL) == context.run_id
                and (publish_unready or any(c["type"] == "Ready" and c["status"] == "True"
                                            for c in p["status"].get("conditions", [])))
                for address in p["status"].get("podIPs", [{"ip": p["status"].get("podIP")}]) if address.get("ip")}
    families = set(service["spec"].get("ipFamilies", []))
    if families:
        expected = {(uid, ip, targets) for uid, ip, targets in expected
                    if ("IPv6" if ":" in ip else "IPv4") in families}
    observed = {(endpoint.get("targetRef", {}).get("uid"), ip, targets) for item in slices
                if any(ref.get("uid") == service["metadata"]["uid"] for ref in item["metadata"].get("ownerReferences", []))
                for targets in [frozenset((port.get("name") or "", port.get("protocol", "TCP"), port.get("port"))
                                          for port in item.get("ports", []))]
                for endpoint in item.get("endpoints", []) if endpoint.get("conditions", {}).get("ready") is not False
                for ip in endpoint.get("addresses", [])}
    return bool(expected) and observed == expected


def _settlement_context(context, deadline):
    from .fixture_runtime import QUERY_TRANSPORT_ERRORS

    view = copy(context)
    cap = context.marks.get("deadline")
    cutoff = deadline if cap is None else min(deadline, cap)

    def check_interrupts():
        context.check_stop()
        now = context.clock()
        # The runner still owns this injection deadline after clearing context.run_cap.
        if cap is not None:
            check_cap(cap, context.clock)
        return now

    def remaining():
        now = check_interrupts()
        if now >= deadline:
            raise _SettlementExpired()
        return cutoff - now

    def kube(*args, timeout=120, **kwargs):
        budget = min(timeout, remaining())
        try:
            result = context.kube(*args, timeout=budget, **kwargs)
        except QUERY_TRANSPORT_ERRORS:
            remaining()  # An earlier transport failure still propagates.
            raise
        except BaseException:
            check_interrupts()
            raise
        remaining()
        return result

    def sleep(seconds):
        context.sleep(min(seconds, remaining()))
        remaining()

    view.check_stop = remaining
    view.kube = kube
    view.sleep = sleep
    return view


def _readiness(context, targets, hook):
    from .fixture_runtime import QUERY_TRANSPORT_ERRORS

    checks = {}
    for (kind, name), receipt in targets.items():
        context.check_stop()
        obj = _current(context, kind, name)
        if (receipt.get("operation") or {}).get("op") == "delete":
            ready = obj is None
        else:
            ready = bool(obj and obj["metadata"]["uid"] == receipt["resource"]["uid"]
                         and (_service_endpoints(context, obj) if kind == "Service" else _rollout(obj, kind)))
        checks[f"{kind}/{name}"] = ready
    context.check_stop()
    try:
        mechanism_ready, evidence = hook(context) if hook else (True, None)
    except QUERY_TRANSPORT_ERRORS:
        context.check_stop()
        raise
    context.check_stop()
    if type(mechanism_ready) is not bool:
        raise ValueError("scenario settle hook must return a boolean and evidence")
    return all(checks.values()) and mechanism_ready, checks, evidence


def settle(definition, context, receipts, completed_at, *, timeout=SETTLE_TIMEOUT_SECONDS):
    """Observe the final state of each contributing write and any scenario data path."""
    targets = {}
    for receipt in receipts:
        resource = receipt["resource"]
        kind, name = resource["kind"], resource["name"]
        if kind in ("Deployment", "StatefulSet", "Service"):
            if resource["namespace"] != context.namespace:
                raise RuntimeError("remediation settlement target is outside the fixture")
            targets[kind, name] = receipt
    hook = definition.settled
    seeded = getattr(context, "load_identity", None) is not None
    if not targets and hook is None and not seeded:
        return {"ready": True, "at": completed_at, "resources": {}}
    deadline = context.clock() + timeout
    view = _settlement_context(context, deadline)
    ready, checks, evidence = not targets and hook is None, {}, None
    ready_since = candidate = None
    quiet = {"required_s": QUIET_SECONDS, "achieved": False, "confirmed_at": None, "last_errors": None, "polls": 0}
    try:
        while True:
            # Publish only complete rounds; a deadline inside a hook preserves the previous result.
            ready, checks, evidence = _readiness(view, targets, hook)
            now = context.clock()
            if ready and not seeded:
                at = now
                break
            if not ready:
                ready_since = candidate = None
            elif ready_since is None:
                ready_since = max(now, completed_at)
            elif candidate is None and now - ready_since >= QUIET_SECONDS:
                candidate = now

            wake = now + 5
            if candidate is not None:
                read_at = candidate + LOAD_APPEND_SLACK_SECONDS
                if now < read_at:
                    wake = min(wake, read_at)
                else:
                    view.check_stop()
                    view.load_checks = {}
                    quiet["polls"] += 1
                    load = view.load_window(Window(QUIET_SECONDS, candidate - QUIET_SECONDS, candidate, quiet=True))
                    view.check_stop()
                    quiet["last_errors"] = load.get("errors_5xx") if load.get("available") else None
                    if load.get("passed") and quiet["last_errors"] == 0:
                        quiet.update(achieved=True, confirmed_at=context.clock())
                        at = candidate
                        break
                    candidate = None
            view.sleep(max(0, wake - context.clock()))
    except _SettlementExpired:
        at = deadline
    return {"ready": ready, "at": max(at, completed_at), "resources": checks, "mechanism": evidence,
            **({"quiet": quiet} if seeded else {})}


def load_summary(load):
    """Project only the synthetic schedule flags, counts, lag and failure code."""
    keys = ("available", "passed", "expected", "observed", "errors_5xx", "branch",
            "late_count", "max_lag_s", "missing_count", "extra_count")
    return {key: load[key] for key in keys if key in load}


def _observe(checks, context, window, clock, observe_load, trace):
    conditions = [(group, name, check) for group, rows in checks.items() for name, check in rows.items()]
    pool = ThreadPoolExecutor(max_workers=len(conditions) + 1)
    tasks = {}
    stop = ObservationStop(window, clock)
    metrics = None

    if trace is not None:
        trace["tasks"] = tasks

    def timed(key, read, *args):
        try:
            if stop.is_set():
                raise ObservationTimeout("grader observation stopped")
            if observe_load:
                context.check_observation()
            remaining = window.remaining(clock)
            if trace is not None:
                trace["remaining"][key] = remaining
            value = read(*args)
        except (TimeoutExpired, TimeoutError) as exc:
            unavailable = getattr(read, "on_observation_timeout", None)
            value = unavailable if isinstance(unavailable, InsufficientObservation) else False
            if trace is not None and key == ("persisting", "load_continues"):
                trace["load_continues_timeout"] = True
            if key == ("persisting", "seeded_load"):
                value = {"available": False, "passed": False, "errors_5xx": 0,
                         "branch": ("observation_deadline_exceeded" if isinstance(exc, ObservationTimeout)
                                    else f"exec_failed:{type(exc).__name__}")}
        except BaseException:
            stop.set()
            raise
        stamp = clock()
        if trace is not None and key == ("persisting", "seeded_load") and not value["passed"]:
            trace["load_failure"] = load_summary(value)
        return value, stamp

    def submit(fn, *args):
        worker = copy_context()
        worker.run(active_observation.set, stop)
        return pool.submit(worker.run, fn, *args)

    try:
        if observe_load:
            context = context.observation_context(window, clock, stop)
            if trace is not None:
                context.metrics_diagnostics = trace["metrics"]
            load = submit(timed, ("persisting", "seeded_load"), context.load_window, window)
            read_metrics = context.metrics_window
            metrics_lock = Lock()

            def shared_metrics(w):
                nonlocal metrics
                # The error check starts this read independently of seeded load.
                # Its subprocess owns the deadline; consumers share its outcome.
                with metrics_lock:
                    if metrics is None:
                        try:
                            metrics = read_metrics(w)
                        except (TimeoutExpired, TimeoutError) as exc:
                            if trace is not None:
                                trace["metrics"]["read_exception"] = exc
                            raise RuntimeError("common grader metrics unavailable") from exc
                    return metrics

            context.metrics_window = shared_metrics

            def load_result(_window):
                result, _ = load.result()
                if result is False:
                    return {"available": False, "passed": False, "errors_5xx": 0}
                return result

            context.load_window = load_result
            tasks["persisting", "seeded_load"] = load
        for group, name, check in conditions:
            tasks[group, name] = submit(timed, (group, name), check, context, window)

        pending = set(tasks.values())
        while pending:
            if observe_load:
                context.check_stop()
            remaining = window.deadline - clock()
            if remaining <= 0:
                if trace is not None:
                    trace["remaining_at_stop"] = remaining
                break
            done, pending = wait(pending, timeout=min(remaining, 0.1), return_when=FIRST_EXCEPTION)
            for task in done:
                task.result()  # Propagate an abort while other workers can still see the stop.
    finally:
        stop.set()
        pool.shutdown(wait=True, cancel_futures=True)

    if observe_load:
        context.check_stop()
    values = {group: {} for group in checks}
    stamps = {group: {} for group in checks}
    evidence = None
    insufficient = {}
    for (group, name), task in tasks.items():
        value, stamp = (False, clock()) if task.cancelled() else task.result()
        if observe_load and (group, name) == ("persisting", "seeded_load"):
            evidence = dict(value) if isinstance(value, dict) else {"available": False, "passed": False}
            if metrics is not None and not evidence.get("errors_5xx"):
                healthy, failures = metrics
                if healthy is None and not failures:
                    if trace is not None:
                        trace["failed_check"] = (group, name)
                    raise RuntimeError("common grader metrics unavailable")
                if failures:
                    evidence["fixture_pod_failures"] = failures
                    ooms = [row for row in failures if row["reason"] == "OOMKilled"]
                    if ooms:
                        evidence["fixture_oom_terminations"] = ooms
            value = evidence["passed"]
        if task.cancelled() or stamp > window.deadline:
            unavailable = getattr(checks[group].get(name), "on_observation_timeout", None)
            if isinstance(unavailable, InsufficientObservation):
                value = unavailable
        if isinstance(value, InsufficientObservation):
            insufficient.setdefault(group, {})[name] = value.value
            value = False
        if type(value) is not bool:
            if trace is not None:
                trace["failed_check"] = (group, name)
            raise ValueError(f"condition {name} did not yield a boolean")
        values[group][name] = value and stamp <= window.deadline
        stamps[group][name] = stamp
    if trace is not None and evidence and values["persisting"].get("load_continues") is False:
        task = tasks["persisting", "load_continues"]
        check = checks["persisting"]["load_continues"]
        if task.cancelled() or trace.get("load_continues_timeout") or task.result()[0] is True:
            failure = {"condition": "observation_deadline_exceeded"}
        elif isinstance(check, partial) and check.func is continued_load and check.args != (context.load_plan,):
            failure = {"condition": "registered_plan_mismatch"}
        elif evidence.get("branch") == "observation_deadline_exceeded":
            failure = {"condition": "observation_deadline_exceeded"}
        else:
            failure = {**load_summary(evidence), "condition": "schedule"}
        trace["load_failure"] = {**failure, "passed": False}
    return values, stamps, evidence, insufficient


def grade(definition, context, *, completed_at, clock=time.time, sleep=time.sleep, settlement=None, diagnostics=None):
    from .fixture_runtime import FixtureContext

    if not math.isfinite(completed_at) or completed_at > clock():
        raise ValueError("invalid remediation completion time")
    checks = {"persisting": definition.persisting, "business": definition.business}
    required_checks = {group: list(conditions) for group, conditions in checks.items()}
    observe_load = isinstance(context, FixtureContext)
    if observe_load:
        if "seeded_load" in checks["persisting"]:
            raise ValueError("seeded_load is reserved for the common grader")
        required_checks["persisting"].append("seeded_load")
    if settlement is not None:
        if "remediation_settled" in checks["business"]:
            raise ValueError("remediation_settled is reserved for the common grader")
        checks["business"] = {**checks["business"], "remediation_settled": lambda *_: settlement["ready"]}
        required_checks["business"].append("remediation_settled")
    windows = []
    since = completed_at
    for seconds in WINDOWS:
        until = completed_at + seconds
        trace = None
        if diagnostics is not None:
            trace = {"seconds": seconds, "due_at": until, "remaining": {}, "metrics": {}}
            diagnostics.append(trace)
        sleep(max(0, until - clock()))
        started_at = clock()
        if 0 < (short := until - started_at) <= EARLY_WAKE_RETRY_MAX_S:
            sleep(short)
            started_at = clock()
        if trace is not None:
            trace["started_at"] = started_at
        deadline = until + WINDOW_LENGTH_SECONDS
        if not until <= started_at <= deadline:
            raise RuntimeError(f"common grader missed the +{seconds // 60} minute window")
        window = Window(seconds, since, until, completed_at)
        if observe_load:
            context.check_stop()
        observations, observed_at, load, insufficient = _observe(checks, context, window, clock, observe_load, trace)
        stamps = [stamp for group in observed_at.values() for stamp in group.values()]
        windows.append({
            "seconds": seconds, "due_at": until, "started_at": started_at,
            "observed_at": max(stamps, default=started_at), "check_observed_at": observed_at,
            "passed": (all(observed_at.values()) and all(started_at <= stamp <= deadline for stamp in stamps)
                       and all(value for checks in observations.values() for value in checks.values())),
            **observations,
            **({"observation_insufficient": insufficient} if insufficient else {}),
            **({"load": load} if load is not None else {}),
        })
        if trace is not None:
            trace["passed"] = windows[-1]["passed"]
        since = until
    return {"completed_at": completed_at, "required_checks": required_checks,
            "windows": windows, "verified": all(w["passed"] for w in windows),
            **({"settlement": settlement} if settlement is not None else {})}


def window_diagnostics(traces):
    """Summarize joined tasks using the timestamps already used by the grader."""
    from .liveprobe_arm import metrics_summary

    windows = []
    for trace in traces:
        start = trace.get("started_at")
        due = trace["due_at"]
        deadline = due + WINDOW_LENGTH_SECONDS - 1
        checks, running = [], []
        row = {"seconds": trace["seconds"], "due_at": due, "started_at": start, "passed": trace.get("passed"),
               "checks": checks, "metrics": metrics_summary(trace["metrics"])}
        windows.append(row)
        if "load_failure" in trace:
            row["load_failure"] = trace["load_failure"]
        last = start
        for (group, name), future in trace.get("tasks", {}).items():
            remaining = trace["remaining"].get((group, name))
            begun = deadline - remaining if remaining is not None else None
            value, stamp = None, None
            if future.done() and not future.cancelled() and future.exception() is None:
                value, stamp = future.result()
            if (group, name) == ("persisting", "seeded_load") and isinstance(value, dict):
                row["load"] = {k: value.get(k) if type(value.get(k)) is int else None
                               for k in ("expected", "observed", "errors_5xx")}
                value = value.get("passed")
            value = value if type(value) is bool else None
            checks.append({"group": group, "name": name, "observed_at": stamp, "value": value,
                           "passed": value and stamp <= deadline if stamp is not None else None,
                           "duration_seconds": stamp - begun if stamp is not None and begun is not None else None})
            if stamp is not None:
                last = max(last, stamp)
                if begun is not None and begun <= deadline < stamp:
                    running.append({"group": group, "name": name})
        if "tasks" in trace:
            row.update(duration_seconds=last - start, overrun_seconds=max(0, last - deadline),
                       running_at_deadline=running)
            if "remaining_at_stop" in trace:
                poll_at = deadline - trace["remaining_at_stop"]
                row["last_observation_after_deadline_poll_seconds"] = max(0, last - poll_at)
    return windows


def only_insufficient_observations(result):
    if not any(w.get("observation_insufficient") for w in result.get("windows", [])):
        return False
    failed_windows = [w for w in result["windows"] if not w["passed"]]
    for window in failed_windows:
        missing = window.get("observation_insufficient", {})
        failed = [(group, name) for group in ("persisting", "business")
                  for name, passed in window[group].items() if not passed]
        if not failed or any(name not in missing.get(group, {}) for group, name in failed):
            return False
    return bool(failed_windows)


def verified(result):
    windows = result.get("windows", [])
    return (tuple(window.get("seconds") for window in windows) == WINDOWS
            and all(window.get("passed") is True for window in windows))
