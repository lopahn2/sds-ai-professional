"""Bounded, read-only workload discovery for incident evidence."""
from __future__ import annotations

import ipaddress
import re
import time
from dataclasses import dataclass, field
from datetime import datetime

from . import k8s as K
from .evidence_depth import _endpoint_rows, _hosts
from .flows import _wl_name

MAX_NAMESPACES = 4
MAX_TARGETS = 16
MAX_PODS = 32
MAX_RESTARTS = 8
MAX_CONFIGMAPS = 4
MAX_FLOWS = 5000
MAX_SERVICE_READS = 8
# Closing-76: callers known only from their own configuration (see discover).
MAX_CONFIG_CALLERS = 3
MAX_CALLER_PODS = 2
MAX_CALLER_CANDIDATES = 64
MAX_CALLER_CONFIG_READS = 8
# A candidate's ConfigMap is read only while a full read timeout (k8s.read_configmap: 8 s) remains before the deadline.
CALLER_CONFIG_MARGIN = 8
# CA bundles the platform mounts into every Pod. They never name a Service.
INJECTED_CONFIGMAPS = frozenset({"kube-root-ca.crt", "openshift-service-ca.crt", "istio-ca-root-cert"})
POD_READS = {"list_pods", "list_replicasets", "list_jobs"}
SYSTEM_LABEL = "app.kubernetes.io/part-of"
NAME = re.compile(r"[a-z0-9](?:[-.a-z0-9]{0,251}[a-z0-9])?")
QUALIFIED_SERVICE = re.compile(
    r"(?<![a-z0-9.-])(?:[a-z0-9-]+\.)?([a-z0-9-]+)\.([a-z0-9-]+)\.svc(?:\.[a-z0-9.-]+)?\b", re.I)


def valid_name(value):
    return isinstance(value, str) and NAME.fullmatch(value) is not None


def metadata(obj):
    return obj.get("metadata") or {}


def labels(obj):
    return metadata(obj).get("labels") or {}


def template(obj):
    return (obj.get("spec") or {}).get("template") or {}


def app_of(obj):
    return labels(obj).get("app") or labels(obj).get("app.kubernetes.io/name")


def pod_identity(pod):
    return _wl_name(pod).partition("/")[2]


@dataclass(frozen=True)
class RunScope:
    created_at: datetime
    uids: frozenset[str] = frozenset()
    # (namespace, name, uid, key) of ConfigMap data keys the evaluation reservation declares mutable.
    config_keys: frozenset[tuple[str, str, str, str]] = frozenset()
    # False: the evaluation runs on services that were already up, so there is no creation receipt. Their Pods are
    # older than the incident and are still the ones under test (closing-88).
    fixture: bool = True

    @classmethod
    def from_incident(cls, incident):
        if not incident or not getattr(incident, "evaluation_run_id", None):
            return None
        handoff = incident.handoff or {}
        created = K.parse_ts(handoff.get("evaluation_fixture_created_at"))
        rows = handoff.get("evaluation_reservation", [])
        # Older incidents have no creation receipt. Their incident time is a safe lower bound.
        return cls(created or K.parse_ts(incident.created_at), frozenset(row["uid"] for row in rows if row.get("uid")),
                   reserved_config_keys(rows, getattr(incident, "namespace", None)),
                   bool(handoff.get("evaluation_fixture_created_at")))


def reserved_config_keys(rows, namespace) -> frozenset[tuple[str, str, str, str]]:
    """Top-level ConfigMap data keys named by reservation fields such as `/data/key` or `data.key`."""
    keys = set()
    for row in rows or ():
        if not isinstance(row, dict) or row.get("kind") != "ConfigMap" or not row.get("name"):
            continue
        for field in row.get("fields") or ():
            if not isinstance(field, str) or not field.strip():
                continue
            path = field if field.startswith("/") else "/" + field.replace(".", "/")
            key = path.removeprefix("/data/")
            if key == path or not key or "/" in key:
                continue
            keys.add((row.get("namespace") or namespace or "", row["name"], row.get("uid") or "",
                      key.replace("~1", "/").replace("~0", "~")))
    return frozenset(keys)


@dataclass
class Namespace:
    apps: set[str] = field(default_factory=set)
    objects: set[str] = field(default_factory=set)
    pod_patterns: set[str] = field(default_factory=set)
    pods: dict[str, dict] = field(default_factory=dict)
    services: set[str] = field(default_factory=set)
    uids: set[str] = field(default_factory=set)
    alert_apps: dict[str, dict[str, datetime | None]] = field(default_factory=dict)
    alert_services: dict[str, dict[str, datetime | None]] = field(default_factory=dict)
    # Closing-76: Pods of callers known only from their own configuration. They are not part of the scope above;
    # only the related-log source reads them, with a query of their own.
    caller_pods: set[str] = field(default_factory=set)


@dataclass
class Relations:
    namespaces: dict[str, Namespace]
    errors: list[str] = field(default_factory=list)
    read_errors: dict[tuple[str | None, str], str] = field(default_factory=dict)
    callers: set[tuple[str, str]] = field(default_factory=set)
    flows: list = field(default_factory=list)
    truncated: bool = False
    run: RunScope | None = None
    node_uids: set[str] = field(default_factory=set)

    @classmethod
    def seed(cls, namespace, workload, run=None):
        return cls({namespace: Namespace(apps={workload}, objects={workload})}, run=run)

    def scope(self, namespace):
        if namespace in self.namespaces:
            return self.namespaces[namespace]
        if len(self.namespaces) >= MAX_NAMESPACES or not valid_name(namespace):
            self.truncated = True
            return None
        scope = Namespace()
        self.namespaces[namespace] = scope
        return scope

    def add_pod(self, scope, name, pod=None):
        if not valid_name(name):
            return
        if name not in scope.pods and sum(len(s.pods) for s in self.namespaces.values()) >= MAX_PODS:
            self.truncated = True
            return
        if pod or name not in scope.pods:
            spec, status = ((pod or {}).get(k) or {} for k in ("spec", "status"))
            md = metadata(pod or {})
            containers = [c for key in ("containerStatuses", "initContainerStatuses", "ephemeralContainerStatuses")
                          for c in status.get(key) or []]
            scope.pods[name] = {
                "node": spec.get("nodeName"),
                "uid": md.get("uid"),
                "created": K.parse_ts(md.get("creationTimestamp")),
                "ip": status.get("podIP"),
                "containers": {c.get("name") for key in ("containers", "initContainers", "ephemeralContainers")
                               for c in spec.get(key) or []} | {c.get("name") for c in containers},
                "container_ids": {identity.rsplit("://", 1)[-1] for c in containers
                                  for identity in (c.get("containerID"), ((c.get("lastState") or {})
                                                   .get("terminated") or {}).get("containerID")) if identity},
                "previous": sorted({c["name"] for key in ("containerStatuses", "initContainerStatuses",
                                                            "ephemeralContainerStatuses")
                                    for c in status.get(key) or [] if valid_name(c.get("name"))
                                    and (c.get("restartCount") or (c.get("lastState") or {}).get("terminated"))}
                                   )[:MAX_RESTARTS],
            }
            self.add_uid(scope, md)
            self.add_alert_identity(scope.alert_apps, app_of(pod or {}), md)
            for owner in md.get("ownerReferences") or []:
                self.add_uid(scope, owner)
        kind, _, owner = _wl_name(pod).partition("/") if pod else ("Pod", "/", name)
        if valid_name(owner) and self.add_object(scope, owner):
            if owner != name:
                suffix = {"Deployment": r"-[a-z0-9]+-[a-z0-9]+", "StatefulSet": r"-[0-9]+"}.get(
                    kind, r"-[a-z0-9]+")
                scope.pod_patterns.add(owner + suffix)

    def add_object(self, scope, name):
        if not valid_name(name):
            return False
        if name not in scope.objects and sum(len(s.objects) for s in self.namespaces.values()) >= MAX_TARGETS:
            self.truncated = True
            return False
        scope.objects.add(name)
        return True

    @staticmethod
    def add_uid(scope, obj):
        if isinstance(uid := obj.get("uid"), str) and re.fullmatch(r"[A-Za-z0-9-]{1,128}", uid):
            scope.uids.add(uid)

    @staticmethod
    def add_alert_identity(targets, name, obj):
        uid = obj.get("uid")
        if valid_name(name) and isinstance(uid, str) and re.fullmatch(r"[A-Za-z0-9-]{1,128}", uid):
            targets.setdefault(name, {})[uid] = K.parse_ts(obj.get("creationTimestamp"))

    def nodes(self):
        return {p["node"] for scope in self.namespaces.values() for p in scope.pods.values()
                if valid_name(p.get("node"))}

    def view(self):
        return [{"namespace": ns, "workloads": sorted(scope.objects), "services": sorted(scope.services),
                 "pods": sorted(scope.pods), "callers": sorted(name for n, name in self.callers if n == ns),
                 **({"caller_pods": sorted(scope.caller_pods)} if scope.caller_pods else {})}
                for ns, scope in self.namespaces.items()]

    def errors_for(self, source, namespace=None):
        if source == "workload_relations":
            return self.errors
        if source in {"loki", "code_refs"}:
            methods = POD_READS | {"get_deployment", "get_statefulset", "list_services", "get_service",
                                   "get_endpoints", "evidence_endpoint_slices", "read_configmap", "list_cronjobs"}
        elif source == "hubble_flows":
            methods = POD_READS | {"get_deployment", "get_statefulset", "list_services"}
        else:
            methods = None
        return list(dict.fromkeys(error for (ns, method), error in self.read_errors.items()
                                  if (namespace is None or namespace == ns)
                                  and (method != "get_node" or source in {"k8s_event", "retained_events"})
                                  and (methods is None or method in methods)))


def run_pods(kube, namespace, run, *, read=None):
    """Find live Pods descending from reserved object UIDs, and from the fixture window when there is a fixture.

    Closing-88: an evaluation on standing services has no fixture. The creation-time filter then removed every Pod of
    a dependency that was already running, so the evidence showed a Service with no ready endpoint and no Pod."""
    if read is None:
        def read(method, *args):
            return getattr(kube, method)(*args)

    pods = read("list_pods", namespace) or []
    roots = set(run.uids)
    for method, args in (("list_replicasets", ()), ("list_scheduled", ("Job",))):
        if run.uids and hasattr(kube, method):
            roots.update(md["uid"] for obj in read(method, namespace, *args) or []
                         if (md := metadata(obj)).get("uid") and any(
                             ref.get("uid") in run.uids for ref in md.get("ownerReferences") or []))
    return [pod for pod in pods if not (md := metadata(pod)).get("deletionTimestamp")
            and (stamp := K.parse_ts(md.get("creationTimestamp")))
            and (stamp >= run.created_at or (bool(run.uids) and not run.fixture))
            and (not roots or md.get("uid") in roots
                 or any(ref.get("uid") in roots for ref in md.get("ownerReferences") or []))]


def _container_values(ns, templates, read):
    values, refs = [], {}
    for item in templates:
        spec = item.get("spec") or {}
        for container in (spec.get("containers") or []) + (spec.get("initContainers") or []):
            for env in container.get("env") or []:
                if isinstance(env.get("value"), str):
                    values.append(env["value"])
                ref = (env.get("valueFrom") or {}).get("configMapKeyRef") or {}
                if ref.get("name") and ref.get("key"):
                    keys = refs.setdefault(ref["name"], set())
                    if keys is not None:
                        keys.add(ref["key"])
            for source in container.get("envFrom") or []:
                name = (source.get("configMapRef") or {}).get("name")
                if name:
                    refs[name] = None
        for volume in spec.get("volumes") or []:
            projected = (volume.get("projected") or {}).get("sources") or []
            for source in [volume, *projected]:
                cm = source.get("configMap") or {}
                if cm.get("name"):
                    keys = {row["key"] for row in cm.get("items") or [] if row.get("key")}
                    existing = refs.setdefault(cm["name"], set())
                    refs[cm["name"]] = existing | keys if keys and existing is not None else None
    for name, keys in list(refs.items())[:MAX_CONFIGMAPS]:
        data = (read("read_configmap", ns, name) or {}).get("data") or {}
        values.extend(v for k, v in data.items() if isinstance(v, str) and (keys is None or k in keys))
    return values


def _connection_targets(values, namespace, services, configured_namespaces):
    local = {metadata(s).get("name") for s in services}
    for value in values:
        for match in QUALIFIED_SERVICE.finditer(value.lower()):
            yield match[2], match[1]
        for host in sorted(_hosts(value)):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                parts = host.split(".")
                if len(parts) == 1 and host in local:
                    yield namespace, host
                elif len(parts) == 2 and (parts[1] in configured_namespaces or parts[1] == namespace):
                    yield parts[1], parts[0]
            else:
                for service in services:
                    spec = service.get("spec") or {}
                    if host in [spec.get("clusterIP"), *(spec.get("clusterIPs") or [])]:
                        yield namespace, metadata(service).get("name")


def discover(kube, cfg, ns, workload, flows, deadline, run=None, *, target=None):
    result = Relations.seed(ns, workload, run)
    inventory = {}
    examined_services = set()

    def read(method, *args):
        if time.monotonic() >= deadline:
            issue = "discovery: deadline"
        else:
            try:
                return getattr(kube, method)(*args)
            except Exception as exc:
                issue = f"{method}: {type(exc).__name__}"
        resource = f"list_{args[1].lower()}s" if method == "list_scheduled" else method
        namespace = None if method == "get_node" else args[0]
        result.read_errors.setdefault((namespace, resource), issue)
        if issue not in result.errors and len(result.errors) < 6:
            result.errors.append(issue)
        return None

    def pods_at(namespace):
        if namespace not in inventory:
            pods = run_pods(kube, namespace, run, read=read) if run else read("list_pods", namespace) or []
            inventory[namespace] = {metadata(p).get("name"): p for p in pods if not metadata(p).get("deletionTimestamp")}
        return inventory[namespace]

    def add_service(namespace, name, service=None):
        if not valid_name(name) or not valid_name(namespace):
            return
        if (namespace, name) in examined_services:
            return
        if (len(examined_services) >= MAX_SERVICE_READS
                or namespace not in result.namespaces and len(result.namespaces) >= MAX_NAMESPACES):
            result.truncated = True
            return
        examined_services.add((namespace, name))
        service = service or read("get_service", namespace, name)
        if not service:
            return
        scope = result.scope(namespace)
        if scope is None or not result.add_object(scope, name):
            return
        scope.services.add(name)
        if not run or not run.uids or metadata(service).get("uid") in run.uids:
            result.add_uid(scope, metadata(service))
            result.add_alert_identity(scope.alert_services, name, metadata(service))
        selector = (service.get("spec") or {}).get("selector") or {}
        pods = pods_at(namespace)
        matched = {n for n, p in pods.items() if K.labels_match(selector, labels(p))}
        # EndpointSlice targetRefs also work for Services without selectors and unready Pods.
        slices = read("evidence_endpoint_slices", namespace, name) if hasattr(kube, "evidence_endpoint_slices") else None
        for sl in slices or []:
            for endpoint in sl.get("endpoints") or []:
                ref = endpoint.get("targetRef") or {}
                live = pods.get(ref.get("name"))
                if (ref.get("kind") == "Pod" and ref.get("namespace", namespace) == namespace
                        and (not ref.get("uid") or ref.get("uid") == metadata(live or {}).get("uid"))):
                    matched.add(ref.get("name"))
        if slices is None:
            matched.update(row["pod"] for row in _endpoint_rows(read("get_endpoints", namespace, name))
                           if row["kind"] == "Pod")
        for pod_name in sorted(n for n in matched if valid_name(n))[:MAX_PODS]:
            if pod_name in pods or not run:
                result.add_pod(scope, pod_name, pods.get(pod_name))
        if not matched and valid_name(app_of(service)):
            scope.apps.add(app_of(service))

    scope = result.namespaces[ns]
    pods = pods_at(ns)
    target_kind, target_pods, target_controller, _ = target or ("Deployment", [], {}, False)
    if target is None:
        controller = deployment = read("get_deployment", ns, workload) or {}
        if not controller and hasattr(kube, "get_statefulset"):
            controller = read("get_statefulset", ns, workload) or {}
    else:
        controller = target_controller
        deployment = controller if target_kind == "Deployment" else {}
    if not run or not run.uids or metadata(controller).get("uid") in run.uids:
        result.add_uid(scope, metadata(controller))
        for app in {app_of(controller), app_of(template(controller))}:
            result.add_alert_identity(scope.alert_apps, app, metadata(controller))
    deployed = template(controller)
    selector = ((controller.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    if target is None:
        own = {name: p for name, p in pods.items() if valid_name(name) and (
            name == workload or app_of(p) == workload or pod_identity(p) == workload or K.labels_match(selector, labels(p)))}
    else:
        own = {name: p for target_pod in target_pods if valid_name(name := metadata(target_pod).get("name"))
               and (p := pods.get(name)) and metadata(p).get("uid") == metadata(target_pod).get("uid")}
    own_apps = {app_of(item) for item in (controller, deployed, *own.values())}
    scope.apps.update(sorted(a for a in own_apps if valid_name(a))[:MAX_TARGETS - 1])
    for name, pod in list(own.items())[:MAX_PODS]:
        result.add_pod(scope, name, pod)
    if deployment and metadata(deployment).get("name") == workload:
        scope.pod_patterns.add(workload + r"-[a-z0-9]+-[a-z0-9]+")
    elif controller and target_kind in ("Deployment", "StatefulSet"):
        scope.pod_patterns.add(workload + r"-[0-9]+")

    services = read("list_services", ns) or []
    by_name = {metadata(s).get("name"): s for s in services}
    own_services = {name for name, service in by_name.items() if valid_name(name) and (
        name == workload or any(K.labels_match((service.get("spec") or {}).get("selector") or {}, labels(p))
                                for p in own.values()))}
    for name in sorted(own_services)[:3]:
        add_service(ns, name, by_name[name])
    systems = {labels(p).get(SYSTEM_LABEL) for p in (controller, deployed, *own.values())}
    systems = sorted(s for s in systems if isinstance(s, str) and 0 < len(s) <= 63)[:2]

    # Prefer observed edges over configured fallback identities and reserve room for scheduled work.
    values = _container_values(ns, [deployed, *list(own.values())[:3]], read)
    for dep_ns, name in dict.fromkeys(_connection_targets(values, ns, services, cfg.target_namespaces)):
        add_service(dep_ns, name, by_name.get(name) if dep_ns == ns else None)
    literal_hosts = {host for value in values for host in _hosts(value)}
    for name, pod in pods.items():
        if name in literal_hosts or (pod.get("status") or {}).get("podIP") in literal_hosts:
            result.add_pod(scope, name, pod)

    own_endpoints = set(own) | {svc for svc in own_services} | {workload}
    own_endpoints.update((p.get("status") or {}).get("podIP") for p in own.values())
    own_endpoints.discard(None)
    own_ips = {ip for ip in own_endpoints if re.fullmatch(r"\d+(?:\.\d+){3}", ip)}
    for flow in reversed(flows[-MAX_FLOWS:]):
        service_ns, _, service_name = (flow.dst_service or "").partition("/")
        source_is_own = ((flow.src_ns == ns and flow.src_name in own_endpoints)
                         or (flow.src_ns is None and flow.src_name in own_ips))
        target_is_own = ((flow.dst_ns == ns and flow.dst_name in own_endpoints)
                         or (flow.dst_ns is None and flow.dst_name in own_ips)
                         or (service_ns == ns and service_name in own_services))
        source_is_own = source_is_own and _current_flow_pod(flow, "src", ns, own, strict=bool(run))
        target_is_own = target_is_own and _current_flow_pod(flow, "dst", ns, own, strict=bool(run))
        if not (source_is_own or target_is_own):
            continue
        peer_side = "dst" if source_is_own else "src"
        peer_ns, peer_name = getattr(flow, f"{peer_side}_ns"), getattr(flow, f"{peer_side}_name")
        if valid_name(peer_ns) and peer_ns in cfg.target_namespaces and peer_name in (peers := pods_at(peer_ns)):
            if not _current_flow_pod(flow, peer_side, peer_ns, peers, strict=bool(run)):
                continue
        elif run and peer_ns and peer_ns not in cfg.target_namespaces:
            continue
        result.flows.append(flow)
        if len(result.flows) >= MAX_FLOWS:
            break
        if source_is_own and valid_name(service_ns) and valid_name(service_name):
            add_service(service_ns, service_name, by_name.get(service_name) if service_ns == ns else None)
        if not valid_name(peer_ns) or not valid_name(peer_name) or (peer_ns == ns and peer_name in own_endpoints):
            continue
        peer_scope = result.scope(peer_ns)
        if peer_scope is None:
            continue
        peer_pods = pods_at(peer_ns)
        if re.fullmatch(r"\d+(?:\.\d+){3}", peer_name):
            peer_name = next((name for name, p in peer_pods.items()
                              if (p.get("status") or {}).get("podIP") == peer_name), None)
            if not peer_name:
                continue
        p = peer_pods.get(peer_name)
        if peer_name not in peer_scope.pods and (p or not run):
            result.add_pod(peer_scope, peer_name, p)
        if target_is_own and peer_name in peer_scope.pods:
            result.callers.add((peer_ns, pod_identity(p) if p else peer_name))

    def scheduled(obj, tpl):
        return labels(obj).get(SYSTEM_LABEL) in systems or labels(tpl).get(SYSTEM_LABEL) in systems

    if systems:
        jobs = read("list_scheduled", ns, "Job") or []
        crons = read("list_scheduled", ns, "CronJob") or []
        cron_names = set()
        for cron in crons:
            job = (cron.get("spec") or {}).get("jobTemplate") or {}
            name = metadata(cron).get("name")
            if (scheduled(cron, template(job)) or scheduled(job, template(job))) and result.add_object(scope, name):
                cron_names.add(name)
                scope.pod_patterns.add(name + r"-[0-9]+-[a-z0-9]+")
                if not run or not run.uids or metadata(cron).get("uid") in run.uids:
                    result.add_uid(scope, metadata(cron))
        job_names = set()
        for job in jobs:
            name = metadata(job).get("name")
            if (scheduled(job, template(job)) or K.owner_of(job, "CronJob") in cron_names) and result.add_object(scope, name):
                scope.pod_patterns.add(name + r"-[a-z0-9]+")
                job_names.add(name)
                if not run or not run.uids or metadata(job).get("uid") in run.uids:
                    result.add_uid(scope, metadata(job))
        for name, pod in pods.items():
            job_name = K.owner_of(pod, "Job")
            if job_name and (job_name in job_names or labels(pod).get(SYSTEM_LABEL) in systems):
                result.add_pod(scope, name, pod)

    configured_callers = {name for name, downstream in cfg.dependencies.items() if workload in downstream}
    for name in sorted(configured_callers | set(cfg.dependencies.get(workload, []))):
        if result.add_object(scope, name):
            scope.apps.add(name)
            if name in configured_callers:
                result.callers.add((ns, name))
            if name in by_name:
                add_service(ns, name, by_name[name])
            for pod_name, p in pods.items():
                if app_of(p) == name or pod_identity(p) == name:
                    result.add_pod(scope, pod_name, p)
    for database in related_databases(cfg, result, ns, workload):
        if database.pod_name and (db_scope := result.scope(database.namespace)) is not None:
            pod = pods_at(database.namespace).get(database.pod_name)
            if pod or not run:
                result.add_pod(db_scope, database.pod_name, pod)
    if hasattr(kube, "get_node"):
        node_scope = Namespace()
        for name in sorted(result.nodes()):
            result.add_uid(node_scope, metadata(read("get_node", name) or {}))
        result.node_uids = node_scope.uids

    # Closing-76: a workload whose own configuration names one of this workload's Services is a caller, even when no
    # network flow shows it and the static map does not list it. Only its name and up to MAX_CALLER_PODS of its Pod
    # names are recorded (Namespace.caller_pods). The related-log source reads those Pods with a bounded query of
    # their own, so the caller's log, the runtime record of what it sent and retried, is collected without changing
    # the scope that every other source reads. The step runs last, so it takes no time or room from the steps above.
    # Literal env values are checked for every candidate (no reads). ConfigMaps are read once each, within a small
    # budget and only while a full read timeout remains; a candidate's unreadable ConfigMap is not a relation error.
    config_reads = [MAX_CALLER_CONFIG_READS]
    config_cache = {}

    def candidate_config(method, *args):
        name = args[-1]
        if name in INJECTED_CONFIGMAPS:
            return None
        if name not in config_cache:
            if config_reads[0] <= 0 or deadline - time.monotonic() < CALLER_CONFIG_MARGIN:
                return None
            config_reads[0] -= 1
            try:
                config_cache[name] = getattr(kube, method)(*args)
            except Exception:  # noqa: BLE001
                config_cache[name] = None
        return config_cache[name]

    def names_own_service(pod, read_config):
        values = _container_values(ns, [pod], read_config)
        return any(target_ns == ns and name in own_services
                   for target_ns, name in _connection_targets(values, ns, services, cfg.target_namespaces))

    candidates = {}
    for pod_name, pod in pods.items():
        identity = pod_identity(pod)
        if (valid_name(pod_name) and valid_name(identity) and pod_name not in own and identity != workload
                and (ns, identity) not in result.callers
                and (identity in candidates or len(candidates) < MAX_CALLER_CANDIDATES)):
            candidates.setdefault(identity, []).append((pod_name, pod))
    found = [identity for identity in sorted(candidates)
             if own_services and names_own_service(candidates[identity][0][1], lambda *_: None)]
    for identity in sorted(candidates):
        if len(found) >= MAX_CONFIG_CALLERS or not own_services:
            break
        if identity not in found and names_own_service(candidates[identity][0][1], candidate_config):
            found.append(identity)
    for identity in found[:MAX_CONFIG_CALLERS]:
        result.callers.add((ns, identity))
        scope.caller_pods.update(pod_name for pod_name, _ in candidates[identity][:MAX_CALLER_PODS]
                                 if pod_name not in scope.pods)
    return result


def _current_flow_pod(flow, side, namespace, pods, *, strict):
    name, ns = getattr(flow, f"{side}_name"), getattr(flow, f"{side}_ns")
    ip, uid = getattr(flow, f"{side}_ip", None), getattr(flow, f"{side}_uid", None)
    candidates = [pods.get(name)] if ns == namespace else (
        [pod for pod in pods.values() if name and (pod.get("status") or {}).get("podIP") == name] if ns is None else [])
    for pod in filter(None, candidates):
        md = metadata(pod)
        created = K.parse_ts(md.get("creationTimestamp"))
        if (created is None and not strict) or (created and flow.ts >= created.timestamp()):
            if (not uid or uid == md.get("uid")) and (not ip or ip == (pod.get("status") or {}).get("podIP")):
                return True
    return False


def related_databases(cfg, relations, ns, workload):
    for service in cfg.autonomy.dependency_services:
        scope = relations.namespaces.get(service.namespace)
        if (f"{ns}/{workload}" in service.workloads or service.namespace == ns and workload in service.workloads
                or scope and (service.name in scope.services or service.name in scope.apps
                              or service.pod_name in scope.pods)):
            yield service
