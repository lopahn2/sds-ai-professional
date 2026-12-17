"""Bounded log observers that feed the normal incident signal intake."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import datetime

from . import evidence_logs as logs
from .config import AppConfig, Settings
from .database_detection import DatabaseReadUnavailable, activity_sample
from .evidence_depth import KUBELET_READ_ERROR, read_pod_log
from .evidence_relations import SYSTEM_LABEL, metadata, valid_name
from .incidents import Signal
from .k8s import parse_ts, pod_waiting_reasons
from .log_transport import (
    EXPLICIT_FAILED_PROBE, JSON_FAILED_PROBE, KLOG_FAILED_PROBE, ProbeIdentity,
    is_kubelet_container_log_housekeeping, is_log_transport_diagnostic,
    is_pod_log_reader_diagnostic, kubelet_error_result,
)
from .redact import redact_log_record

log = logging.getLogger(__name__)

STORES = {
    "pod_logs": "related_logs",
    "retained_events": "retained_events",
    "node_logs": "node_logs",
    "k3s_logs": "k3s_logs",
    "previous_container_logs": "previous_container_logs",
    "database_activity": "database_activity",
}
RUN_LABEL = "evaluation.liveprobe.io/run-id"
EXCLUDED_NAMESPACES = {"liveprobe-system", "liveprobe-observability", "liveprobe-copy-test"}
COPY_SYSTEM = "shopfront-copy-test"

NS = 1_000_000_000
RECENT_SECONDS = 45
INGEST_DELAY_SECONDS = 5
BASELINE_SECONDS = 15 * 60
POLL_SECONDS = 15
DB_POLL_SECONDS = 30
DB_POLL_BUDGET_SECONDS = 24
LOKI_LIMIT = 240
BASELINE_LIMIT = 1000
BASELINE_QUERIES_PER_POLL = 8
BASELINE_BUDGET_SECONDS = 8
MAX_BASELINE_BACKLOG_ROWS = 8 * LOKI_LIMIT
MAX_PREVIOUS_READS = 8
MAX_DATABASES_PER_POLL = 4
MAX_INVENTORY = 500
MAX_SEEN = 8192
MAX_SIGNALS_PER_POLL = 24

LEADING_LOG_PREFIX = (
    r"(?:[A-Z][a-z]{2} +[0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [A-Za-z0-9_.-]+ "
    r"(?:[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+ )?[A-Za-z0-9_.@/-]+(?:\[[0-9]+\])?: +"
    r"|\[?[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:[.,][0-9]+)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?\]?[ \t]+"
    r'|time="[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}'
    r'(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})"[ \t]+)'
)
KLOG_STAMP_START = r"[0-9]{4}[ \t]"
LEADING_RUNTIME_PREFIX = re.compile(rf"^{LEADING_LOG_PREFIX}(?=[IWEF]{KLOG_STAMP_START}|\{{)")
KLOG_ERROR = re.compile(rf"^[EF]{KLOG_STAMP_START}")
ERROR_PATTERN = (
    r"(?m)(?:\b[A-Za-z_][A-Za-z0-9_]*(?:Exception|Error|Fault)\b|^[EF][0-9]{4}\s"
    r"|(?i:\b(?:error|fatal|critical|panic|exception|segfault|oomkilled|failed to"
    r"|out of memory|connection refused|timed out)\b))"
)
ERROR = re.compile(ERROR_PATTERN)
ERROR_LEVELS = {"error", "fatal", "critical", "panic", "emergency", "alert", "err"}
QUIET_LEVELS = {"trace", "debug", "info", "notice", "warn", "warning"}
PLAIN_LEVEL = re.compile(
    r"""(?i)^(?:(?:level|severity)\s*[:=]\s*["']?|\[)?(?:trace|debug|info|notice|warn(?:ing)?)(?=$|[\s:\]"'])"""
)
JSON_PATTERN = ERROR_PATTERN + r'|(?i:"(?:level|severity)"\s*:\s*(?:"(?:err|alert|emergency)"|[56]0\b))'
RUNTIME_PATTERN = (
    JSON_PATTERN + rf"|^{LEADING_LOG_PREFIX}[EF]{KLOG_STAMP_START}|^{LEADING_LOG_PREFIX}?{KLOG_FAILED_PROBE}"
    + rf"|{JSON_FAILED_PROBE}|{EXPLICIT_FAILED_PROBE}"
)
VOLATILE = re.compile(
    r"(?i)\b(?:\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?"
    r"|[A-Z]{3}\s+\d{1,2}\s+\d\d:\d\d:\d\d|[EWI]\d{4}\s+\d\d:\d\d:\d\d(?:\.\d+)?)\b"
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    r"|\b(?:[0-9a-f]{12,}|0x[0-9a-f]+)\b"
    r"""|(\b(?:id|[a-z]+[_.-]?id|trace|span|request)[\"']?\s*[:=]\s*)[\"']?[\w.:-]+[\"']?"""
    r"|\d+(?:[.,]\d+)*"
)
CONTAINER_ID = re.compile(
    r"""(?i)(?:\b(?:containerd|docker|cri-o)://|/containers/|\bcontainer(?:[_.-]?id)?["']?\s*[:=]\s*["']?)"""
    r"([0-9a-f]{12,64})(?![a-z0-9])"
)
POD_REFERENCE = re.compile(
    r"""(?i)\bpod(?:[_.-]?name)?["']?(?:\s*[:=]\s*|\s+)["']?([a-z0-9.-]+)/([a-z0-9.-]+)"""
)
POD_NAME = re.compile(
    r"""(?i)\bpod(?:[_.-]?name)?["']?\s*[:=]\s*["']?([a-z0-9.-]+)(?![a-z0-9./-]|\s*[:=])"""
)
POD_QUOTED_NAME = re.compile(r"""(?i)\bpod\s+(["'])([a-z0-9.-]+)\1""")
POD_OBJECT = re.compile(r"""(?i)\bpod["']?\s*[:=]\s*(\{[^{}]*\})""")
POD_OBJECT_NAME = re.compile(r"""(?i)["']name["']\s*:\s*["']([a-z0-9.-]+)["']""")
POD_NAMESPACE = re.compile(
    r"""(?i)\b(?:pod[_.-]?)?namespace(?:[_.-]?name)?["']?\s*[:=]\s*["']?([^\s"'{};,]+)"""
)
RUNTIME_OBJECT = re.compile(r"(?i)\b(?:pod|container|sandbox)\b")
STATUS_KEYS = ("containerStatuses", "initContainerStatuses", "ephemeralContainerStatuses")


def signature(line: str) -> str:
    normal = VOLATILE.sub(lambda m: (m[1] or "") + "#", line.casefold())
    return hashlib.sha256(" ".join(normal.split()).encode()).hexdigest()[:24]


def _error_line(record: str, *, runtime: bool = False) -> str:
    return _record_error(record, runtime=runtime)[0]


def _record_error(record: str, *, runtime: bool) -> tuple[str, ProbeIdentity | None]:
    """Return the error text and any top-level prober identity."""
    probe_pod = None
    if runtime:
        message = LEADING_RUNTIME_PREFIX.sub("", record, count=1)
        error, probe_pod = kubelet_error_result(message)
        if error is not None:
            return error, probe_pod

    for line in record.split("\n"):
        prefix = LEADING_RUNTIME_PREFIX.match(line) if runtime else None
        message = line[prefix.end():] if prefix else logs.LEADING_TS.sub("", line, count=1).strip()
        if (is_log_transport_diagnostic(message) or PLAIN_LEVEL.match(message)
                or (not runtime and is_pod_log_reader_diagnostic(message))):
            continue
        fields = None
        detail = line
        level = ""
        if message.startswith("{"):
            try:
                fields = json.loads(message, strict=not runtime)
            except ValueError:
                fields = {}
            level = str(fields.get("level") or fields.get("severity") or "").lower()
            detail = str(fields.get("message") or fields.get("msg") or fields.get("log") or level)
        if runtime:
            operation = str(fields.get("msg") or detail) if fields is not None else message
            caller = str(fields.get("caller") or "") if fields else ""
            if is_kubelet_container_log_housekeeping(operation, caller=caller):
                continue
        if level in QUIET_LEVELS:
            continue
        if level in ERROR_LEVELS or level in {"50", "60"}:
            return detail, probe_pod
        if ERROR.search(line) or (prefix and KLOG_ERROR.match(message)):
            return line, probe_pod
    return "", None


def _statuses(pod):
    return [row for key in STATUS_KEYS for row in (pod.get("status") or {}).get(key) or []]


def _controller(obj):
    refs = metadata(obj).get("ownerReferences") or []
    return next((ref for ref in refs if ref.get("controller")), refs[0] if len(refs) == 1 else {})


@dataclass(frozen=True)
class PodTarget:
    namespace: str
    name: str
    uid: str
    created: datetime
    node: str | None
    kind: str
    workload: str
    owners: tuple
    fixture: str | None
    containers: frozenset
    container_ids: frozenset
    statuses: list
    waiting_reasons: frozenset
    phase: str | None
    status_reason: str | None

    @property
    def workload_key(self):
        return self.namespace, self.kind, self.workload, self.fixture

    def matches(self, stamp, labels):
        return (stamp >= logs._ns(self.created)
                and labels.get("namespace", self.namespace) == self.namespace
                and all(labels.get(key, self.uid) == self.uid for key in ("pod_uid", "uid"))
                and labels.get("run_id", self.fixture) == self.fixture)


def _targets(kube, namespace, *, deadline=None):
    def options():
        return {"limit": MAX_INVENTORY, **({"timeout": logs._timeout(deadline)} if deadline is not None else {})}

    pods = kube.list_pods(namespace, **options())
    replicasets = {}
    if any(_controller(pod).get("kind") == "ReplicaSet" for pod in pods):
        replicasets = {metadata(rs).get("uid"): rs for rs in kube.list_replicasets(namespace, **options())
                       if metadata(rs).get("uid")}
    targets = {}
    for pod in pods:
        md = metadata(pod)
        name, uid, labels = md.get("name"), md.get("uid"), md.get("labels") or {}
        created = parse_ts(md.get("creationTimestamp"))
        if (not valid_name(name) or not uid or not created or not created.tzinfo or md.get("deletionTimestamp")
                or md.get("namespace", namespace) != namespace or labels.get(SYSTEM_LABEL) == COPY_SYSTEM):
            continue
        spec = pod.get("spec") or {}
        status = pod.get("status") or {}
        statuses = _statuses(pod)
        containers = {container.get("name") for key in ("containers", "initContainers", "ephemeralContainers")
                      for container in spec.get(key) or []} | {row.get("name") for row in statuses}
        ids = {identity.rsplit("://", 1)[-1] for row in statuses for identity in (
            row.get("containerID"), ((row.get("lastState") or {}).get("terminated") or {}).get("containerID"))
               if isinstance(identity, str) and identity}
        controller = _controller(pod)
        owners = [controller]
        if controller.get("kind") == "ReplicaSet" and (rs := replicasets.get(controller.get("uid"))):
            owners.append(_controller(rs))
        refs = tuple((ref["kind"], ref["name"], ref["uid"]) for ref in owners
                     if ref.get("kind") and valid_name(ref.get("name")) and ref.get("uid"))
        kind, workload, _ = refs[-1] if refs else ("Pod", name, uid)
        targets[name] = PodTarget(namespace, name, uid, created, spec.get("nodeName"), kind, workload, refs,
                                  labels.get(RUN_LABEL), frozenset(containers), frozenset(ids), statuses,
                                  frozenset(pod_waiting_reasons(pod)), status.get("phase"), status.get("reason"))
    return targets


def _runtime_target(pods, stamp, labels, body, *, probe=None):
    namespaces = set(POD_NAMESPACE.findall(body))
    namespaces.update(labels[key] for key in ("namespace", "pod_namespace", "podNamespace") if labels.get(key))
    pod_refs = set(POD_REFERENCE.findall(body))
    namespaces.update(namespace for namespace, _ in pod_refs)
    if len(namespaces) > 1 or namespaces & EXCLUDED_NAMESPACES or labels.get("system") == COPY_SYSTEM:
        return None

    names = set(POD_NAME.findall(body)) | {name for _, name in pod_refs}
    names.update(name for _, name in POD_QUOTED_NAME.findall(body))
    names.update(name for obj in POD_OBJECT.findall(body) for name in POD_OBJECT_NAME.findall(obj))
    names.update(labels[key] for key in ("pod", "pod_name", "podName") if labels.get(key))
    uids = {labels[key] for key in ("pod_uid", "podUID", "uid") if labels.get(key)}
    if probe is not None:
        if probe.pod is not None:
            namespace, _, name = probe.pod.rpartition("/")
            names.add(name)
            if "/" in probe.pod:
                namespaces.add(namespace)
        if probe.uid is not None:
            uids.add(probe.uid)
    uids.update(logs._LOG_POD_UID.findall(body))
    uids.update(uid.replace("_", "-") for uid in logs._CGROUP_POD_UID.findall(body))
    container_ids = {identity.lower() for identity in CONTAINER_ID.findall(body)}
    container_ids.update(labels[key].rsplit("://", 1)[-1] for key in ("container_id", "containerID") if labels.get(key))
    tokens = set(re.findall(r"[A-Za-z0-9.-]+", body))
    # Treat bare immutable IDs as corroboration, even when another field names a Pod.
    uids.update(pod.uid for pod in pods if pod.uid in tokens)
    container_ids.update(identity for pod in pods for identity in pod.container_ids if identity in tokens)
    if not names and namespaces and RUNTIME_OBJECT.search(body):
        names = {pod.name for pod in pods if pod.name in tokens}
    if len(names) > 1 or len(uids) > 1:
        return None
    matched = []
    for pod in pods:
        if (not (uids or container_ids or (namespaces and names)) or not pod.matches(stamp, labels)
                or (namespaces and namespaces != {pod.namespace})
                or (names and names != {pod.name})
                or (labels.get("node") and labels["node"] != pod.node)
                or (uids and uids != {pod.uid})
                or any(not any(live.startswith(identity.lower()) for live in pod.container_ids)
                       for identity in container_ids)
                or (pod.fixture and labels.get("original_time_parsed") != "true")):
            continue
        matched.append(pod)
    return matched[0] if len(matched) == 1 else None


def _pod_query(namespace, pods=None):
    match = 'pod!=""' if pods is None else "pod=~" + logs._quote(logs._rx(pods))
    return f'{{namespace={logs._quote(namespace)}, {match}, source=""}} |~ {logs._quote(JSON_PATTERN)}'


def _pod_errors(pods, rows):
    received = set()
    for stamp, labels, body in rows:
        if not (pod := pods.get(labels.get("pod"))) or not pod.matches(stamp, labels):
            continue
        container = labels.get("container")
        if container not in pod.containers or labels.get("source") or labels.get("system") == COPY_SYSTEM:
            continue
        error = _error_line(body)
        if not error:
            continue
        safe = redact_log_record(body)
        key = pod.uid, container, stamp, safe
        if key not in received:
            received.add(key)
            yield pod, stamp, container, signature(redact_log_record(error)[:2000]), safe[:logs.LINE_CHARS]


class LogDetectors:
    def __init__(self, kube, cfg: AppConfig, settings: Settings, emit, watched_warning, executor_for=None):
        self.kube, self.cfg, self.settings, self.emit = kube, cfg, settings, emit
        self.watched_warning, self.executor_for = watched_warning, executor_for
        self.namespaces = tuple(ns for ns in cfg.target_namespaces if ns not in EXCLUDED_NAMESPACES)
        self.seen = {store: {} for store in STORES}
        self.bursts = {}
        self.baseline_cursor = None
        self.baseline_backlog = []
        self.db_alerts = {}
        self.database_cursor = 0
        self.started_at = 0
        self.status = {}
        self.emitted = Counter()
        self.failures = Counter()
        self.errors = {store: [] for store in STORES}

    def start(self, stop, status):
        self.status = status
        self.started_at = time.time_ns()
        for store in STORES:
            if getattr(self.cfg, "detect_" + store):
                threading.Thread(target=self._loop, args=(store, stop), name=f"detect_{store}", daemon=True).start()
            else:
                self.status[f"detect_{store}"] = {"state": "disabled"}

    def _loop(self, store, stop):
        interval = {"pod_logs": self.cfg.app_error_poll_interval_seconds, "database_activity": DB_POLL_SECONDS}.get(
            store, POLL_SECONDS)
        while not stop.is_set():
            self.poll_once(store)
            stop.wait(interval)

    def _error(self, store, scope, exc):
        error = f"{scope}: {type(exc).__name__}"
        self.errors[store].append(error)
        self.failures[store] += 1
        log.warning("detect_%s failed (%s)", store, error)

    def poll_once(self, store, *, now=None):
        name = f"detect_{store}"
        if not getattr(self.cfg, name):
            self.status[name] = {"state": "disabled"}
            return 0
        self.emitted[store] = 0
        self.errors[store] = []
        now = time.time_ns() if now is None else now
        end = now - INGEST_DELAY_SECONDS * NS
        start = end - RECENT_SECONDS * NS + 1
        seen = self.seen[store]
        self.seen[store] = {key: stamp for key, stamp in list(seen.items())[-MAX_SEEN:]
                            if stamp >= now - BASELINE_SECONDS * NS}
        try:
            if store == "database_activity":
                self._database_activity(now)
            elif store in {"node_logs", "k3s_logs"}:
                pods = []
                for namespace in self.namespaces:
                    try:
                        pods.extend(_targets(self.kube, namespace).values())
                    except Exception as exc:
                        self._error(store, namespace, exc)
                if not self.errors[store]:
                    self._runtime_logs(store, pods, start, end)
            elif store == "pod_logs":
                self._pod_logs(start, end)
            else:
                for namespace in self.namespaces:
                    try:
                        pods = _targets(self.kube, namespace)
                        if pods:
                            getattr(self, "_" + store)(namespace, pods, start, end)
                    except Exception as exc:
                        self._error(store, namespace, exc)
        except Exception as exc:
            self._error(store, "poll", exc)
        errors, emitted = self.errors[store], self.emitted[store]
        self.status[name] = {"state": "degraded" if errors else "running", "errors": errors[:8], "emitted": emitted,
                             "failures": self.failures[store]}
        return emitted

    def _query(self, store, query, start, end, *, limit=LOKI_LIMIT, deadline=None):
        rows = logs._query(self.settings, query, start, end,
                           time.monotonic() + 4 if deadline is None else deadline, limit=limit)
        if len(rows) == limit:
            self._error(store, "Loki row limit", OverflowError())
        return rows

    def _emit(self, store, pod, reason, row, stamp, *, restart=None, target=None, deadline=None):
        if self.emitted[store] >= MAX_SIGNALS_PER_POLL:
            if "signal limit: OverflowError" not in self.errors[store]:
                self._error(store, "signal limit", OverflowError())
            return False
        # A name may have been reused while Loki or PostgreSQL was queried.
        live = self.kube.get_pod(pod.namespace, pod.name, timeout=5 if deadline is None else logs._timeout(deadline))
        md = metadata(live or {})
        if (md.get("uid") != pod.uid or md.get("deletionTimestamp")
                or (md.get("labels") or {}).get(RUN_LABEL) != pod.fixture):
            return False
        if restart is not None and restart not in [_restart(row) for row in _statuses(live)]:
            return False
        if target is not None and target is not pod:
            timeout = 5 if deadline is None else logs._timeout(deadline)
            consumer = metadata(self.kube.get_pod(target.namespace, target.name, timeout=timeout) or {})
            if (consumer.get("uid") != target.uid or consumer.get("deletionTimestamp")
                    or (consumer.get("labels") or {}).get(RUN_LABEL)):
                return False
        namespace, kind, workload, _ = (target or pod).workload_key
        evidence = {"source": STORES[store], "row": {"at": logs._stamp(stamp), "namespace": pod.namespace,
                    "pod": pod.name, "pod_uid": pod.uid, **row}}
        detail = {"pod": pod.name, "pod_uid": pod.uid, "evidence": evidence}
        if target is not None and target is not pod:
            detail.update(target_pod=target.name, target_pod_uid=target.uid)
        if pod.fixture:
            detail["fixture_run"] = pod.fixture
        source = "app_log" if store == "pod_logs" else store
        self.emit(Signal(namespace, kind, workload, reason, source, detail))
        self.emitted[store] += 1
        return True

    def _pod_logs(self, start, end):
        store = "pod_logs"
        current = defaultdict(list)
        members = defaultdict(dict)
        inventoried = set()
        for namespace in self.namespaces:
            try:
                pods = _targets(self.kube, namespace)
                inventoried.add(namespace)
                if not pods:
                    continue
                for pod in pods.values():
                    members[pod.workload_key][pod.name] = pod
                recent = self._query(store, _pod_query(namespace), start, end)
                for error in _pod_errors(pods, recent):
                    current[error[0].workload_key].append(error)
            except Exception as exc:
                self._error(store, namespace, exc)

        cutoff = end - BASELINE_SECONDS * NS
        pending = defaultdict(deque)
        for workload, window_start, errors in self.baseline_backlog:
            if window_start < cutoff:
                continue
            if workload[0] in inventoried:
                pods = members[workload]
                errors = [(pod, stamp, container, digest, line) for observed, stamp, container, digest, line in errors
                          if (pod := pods.get(observed.name)) and pod.uid == observed.uid
                          and stamp >= logs._ns(pod.created) and container in pod.containers]
            if errors:
                pending[workload].append((window_start, errors))

        for workload, errors in current.items():
            windows = pending[workload]
            queued = {(row[0].uid, *row[1:]) for _, rows in windows for row in rows}
            # Keep the whole recent window for burst counts, but only queue it when it adds an observation.
            if any((row[0].uid, *row[1:]) not in queued for row in errors):
                windows.append((start, errors))

        # Advance across namespaces as well as workloads, even when a query fails or fills its row cap.
        order = sorted((ns, kind, name, fixture or "", fixture is not None)
                       for ns, kind, name, fixture in pending if ns in inventoried)
        offset = bisect_right(order, self.baseline_cursor) if self.baseline_cursor is not None else 0
        deadline = time.monotonic() + BASELINE_BUDGET_SECONDS
        for key in (order[offset:] + order[:offset])[:BASELINE_QUERIES_PER_POLL]:
            if time.monotonic() >= deadline:
                break
            self.baseline_cursor = key
            namespace, kind, name, fixture, has_fixture = key
            workload = namespace, kind, name, fixture if has_fixture else None
            pods = members[workload]
            window_start, errors = pending[workload][0]
            try:
                baseline = self._query(store, _pod_query(namespace, pods), window_start - BASELINE_SECONDS * NS,
                                       window_start - 1, limit=BASELINE_LIMIT, deadline=deadline)
                if len(baseline) < BASELINE_LIMIT:
                    self._detect_workload_errors(workload, errors, list(_pod_errors(pods, baseline)), window_start)
                pending[workload].popleft()
            except Exception as exc:
                self._error(store, f"{namespace}/{name}", exc)

        windows = [(workload, window_start, errors) for workload, batches in pending.items()
                   for window_start, errors in batches]
        self.baseline_backlog = []
        remaining = MAX_BASELINE_BACKLOG_ROWS
        for workload, window_start, errors in sorted(windows, key=lambda window: window[1]):
            if len(errors) > remaining:
                self._error(store, "baseline backlog row limit", OverflowError())
                break
            self.baseline_backlog.append((workload, window_start, errors))
            remaining -= len(errors)
        self.bursts = {key: stamp for key, stamp in self.bursts.items() if stamp >= cutoff}

    def _detect_workload_errors(self, workload, current, historical, start):
        store = "pod_logs"
        known = {digest for _, _, _, digest, _ in historical}
        # Seed signatures already present at process startup, including those
        # inside the overlapping recent window. They are not new observations.
        warm = [digest for _, stamp, _, digest, _ in current if stamp < self.started_at]
        known.update(warm)
        average = len(historical) * RECENT_SECONDS / BASELINE_SECONDS
        threshold = max(self.cfg.app_error_threshold, 3 * average)
        burst = len(current) >= threshold
        last_burst = self.bursts.get(workload, 0)
        burst_started = burst and last_burst < start and len(warm) < threshold
        seen = self.seen[store]
        emitted = False
        for pod, stamp, container, digest, sample in current:
            key = workload, digest
            first = key not in seen and digest not in known
            if stamp >= self.started_at and not emitted and (first or burst_started):
                row = {"container": container, "line": sample, "signature": digest,
                       "error_count": len(current), "baseline_count_per_window": round(average, 2),
                       "trigger": "new_signature" if first else "error_burst"}
                if not self._emit(store, pod, "ApplicationException", row, stamp):
                    continue
                emitted = True
            seen[key] = max(seen.get(key, 0), stamp)
            if burst:
                self.bursts[workload] = max(self.bursts.get(workload, 0), stamp)

    def _retained_events(self, namespace, pods, start, end):
        store = "retained_events"
        query = logs._selector(source="k8s_event", namespace=namespace) + ' | json | type="Warning"'
        owners = {}
        for pod in pods.values():
            for ref in pod.owners:
                if ref not in owners or owners[ref].created > pod.created:
                    owners[ref] = pod
        for stamp, labels, body in self._query(store, query, start, end):
            try:
                event = json.loads(body)
                kind, name, uid = (event[key] for key in ("kind", "name", "uid"))
            except (ValueError, KeyError, TypeError):
                self._error(store, "event record", ValueError())
                continue
            if not all(isinstance(value, str) for value in (kind, name, uid)) or labels.get("namespace") != namespace:
                continue
            pod = pods.get(name) if kind == "Pod" else owners.get((kind, name, uid))
            if not pod or stamp < logs._ns(pod.created) or (kind == "Pod" and pod.uid != uid):
                continue
            reason, message = event.get("reason"), str(event.get("msg") or "")
            if (event.get("type") != "Warning" or not isinstance(reason, str)
                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,79}", reason)
                    or (kind == "Pod" and self.watched_warning(reason, message, pod))):
                continue
            key = namespace, uid, reason
            if key not in self.seen[store]:
                row = {"kind": kind, "name": name, "uid": uid, "reason": reason,
                       "message": redact_log_record(message)[:logs.LINE_CHARS],
                       "count": event.get("count") if type(event.get("count")) is int else 1}
                if self._emit(store, pod, f"RetainedEvent/{reason}", row, stamp):
                    self.seen[store][key] = stamp

    def _runtime_logs(self, store, pods, start, end):
        if not pods:
            return
        source = "node" if store == "node_logs" else "k3s"
        query = logs._selector(source=source) + " |~ " + logs._quote(RUNTIME_PATTERN)
        for stamp, labels, body in self._query(store, query, start, end):
            if labels.get("source") != source:
                continue
            error, probe = _record_error(body, runtime=True)
            if not error:
                continue
            if probe and probe.confirmed_failure:
                pod = _runtime_target(pods, stamp, labels, "", probe=probe)
            else:
                pod = None
                if probe and probe.pod and all(valid_name(part) for part in probe.pod.split("/", 1)):
                    pod = _runtime_target(pods, stamp, labels, f'pod="{probe.pod}"')
                if pod is None:
                    pod = _runtime_target(pods, stamp, labels, body)
            if pod is None:
                continue
            safe = redact_log_record(body)
            digest = signature(redact_log_record(error)[:2000])
            key = pod.uid, digest
            seen = self.seen[store]
            if key in seen or self._emit(store, pod, "NodeRuntimeError" if source == "node" else "K3sRuntimeError",
                                         {"line": safe[:logs.LINE_CHARS], "signature": digest,
                                          **{key: labels[key] for key in ("node", "file") if labels.get(key)}}, stamp):
                seen[key] = max(seen.get(key, 0), stamp)

    def _previous_container_logs(self, namespace, pods, start, end):
        store = "previous_container_logs"
        seen = self.seen[store]
        candidates = []
        start = end - self.cfg.app_error_window_seconds * NS
        for pod in pods.values():
            for row in pod.statuses:
                if (restart := _restart(row)) and max(start, logs._ns(pod.created)) <= restart[2] <= end:
                    key = pod.uid, restart
                    if key not in seen:
                        candidates.append((pod, restart, key))
        if len(candidates) > MAX_PREVIOUS_READS:
            self._error(store, namespace, OverflowError())
        deadline = time.monotonic() + 8
        for pod, restart, key in sorted(candidates, key=lambda item: item[1][2])[:MAX_PREVIOUS_READS]:
            name, count, finished, _, started = restart
            lower = max(logs._ns(pod.created), started or 0)
            if time.monotonic() >= deadline:
                self._error(store, namespace, TimeoutError())
                break
            try:
                body = read_pod_log(self.kube, namespace, pod.name, pod.uid, deadline, container=name,
                                     previous=True, timestamps=True, tail_lines=80, limit_bytes=32_000)
                if KUBELET_READ_ERROR.search(body[:400]):
                    raise ValueError("previous container log unavailable")
                for raw in reversed(body.splitlines()):
                    timestamp, _, line = raw.partition(" ")
                    when = parse_ts(timestamp)
                    if (when and when.tzinfo and lower <= (stamp := logs._ns(when)) < finished + NS
                            and (error := _error_line(line))):
                        self._emit(store, pod, "PreviousContainerError",
                                   {"container": name, "restart_count": count, "signature": signature(error[:2000]),
                                    "line": line[:logs.LINE_CHARS]}, stamp, restart=restart)
                        break
                seen[key] = finished
            except Exception as exc:
                self._error(store, namespace, exc)

    def _database_activity(self, now):
        store = "database_activity"
        services = [s for s in self.cfg.autonomy.dependency_services if s.read_user and s.pod_name
                    and "sql_read" in s.operations and s.namespace not in EXCLUDED_NAMESPACES
                    and (s.namespace in self.namespaces or s.workloads)]
        if not services:
            return
        pods = {}
        deadline = time.monotonic() + DB_POLL_BUDGET_SECONDS
        slots = min(len(services), MAX_DATABASES_PER_POLL)
        for remaining in range(slots, 0, -1):
            now_monotonic = time.monotonic()
            if now_monotonic >= deadline:
                self._error(store, "poll deadline", TimeoutError())
                break
            service_deadline = now_monotonic + (deadline - now_monotonic) / remaining
            service = services[self.database_cursor % len(services)]
            self.database_cursor = (self.database_cursor + 1) % len(services)
            try:
                if service.namespace not in pods:
                    pods[service.namespace] = _targets(self.kube, service.namespace, deadline=service_deadline)
                if not (pod := pods[service.namespace].get(service.pod_name)):
                    continue
                self._sample_database(service, pod, now, pods, service_deadline)
            except Exception as exc:
                self._error(store, service.name, exc)

    def _sample_database(self, service, pod, now, pods, deadline):
        target = pod if pod.namespace in self.namespaces else self._database_consumer(service, pods, deadline)
        if target is None or (target is not pod and pod.fixture):
            return
        namespace, _, workload, _ = target.workload_key
        executor = self.executor_for(namespace, workload, service.name) if self.executor_for else None
        if executor is None:
            raise DatabaseReadUnavailable("diagnostic executor unavailable")
        row = activity_sample(executor, service, pod.uid, pod.created, deadline, fixture=bool(pod.fixture))
        active = set()
        if (row["idle_in_transaction"] or 0) >= 3:
            active.add("DatabaseIdleInTransaction")
        if row["connections"] * 100 >= 85 * row["max_connections"]:
            active.add("DatabaseConnectionSaturation")
        key = pod.uid, target.workload_key
        previous_key, previous = self.db_alerts.get(service.name, (None, set()))
        delivered = active & previous if key == previous_key else set()
        self.db_alerts[service.name] = key, delivered
        for reason in sorted(active - delivered):
            if self._emit("database_activity", pod, reason, row, now, target=target, deadline=deadline):
                delivered.add(reason)

    def _database_consumer(self, service, pods, deadline):
        # An external DB can open an incident for an explicitly registered live workload.
        for binding in sorted(service.workloads):
            namespace, _, name = binding.partition("/")
            if namespace not in self.namespaces:
                continue
            if namespace not in pods:
                pods[namespace] = _targets(self.kube, namespace, deadline=deadline)
            if linked := next((p for p in pods[namespace].values() if p.workload == name and not p.fixture), None):
                return linked
        return None


def _restart(row):
    term = (row.get("lastState") or {}).get("terminated") or {}
    finished = parse_ts(term.get("finishedAt"))
    started = parse_ts(term.get("startedAt"))
    name, count = row.get("name"), row.get("restartCount")
    if valid_name(name) and type(count) is int and count > 0 and finished and finished.tzinfo:
        return name, count, logs._ns(finished), term.get("containerID"), (
            logs._ns(started) if started and started.tzinfo else None)
