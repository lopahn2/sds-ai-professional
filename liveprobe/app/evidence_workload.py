"""Resolve the target's Kubernetes controller chain for read-only evidence."""
from __future__ import annotations

from .evidence_depth import probe_view
from .evidence_relations import metadata

OWNER_SOURCE = {kind: kind.lower() for kind in ("Deployment", "ReplicaSet", "StatefulSet", "DaemonSet", "Job", "CronJob")}
WORKLOAD_KINDS = frozenset({"Pod", *OWNER_SOURCE})
WORKLOAD_OWNERS_REF = "E32_workload_owners"
_STATUS_KEYS = {
    "ReplicaSet": ("replicas", "readyReplicas", "availableReplicas", "observedGeneration"),
    "StatefulSet": ("replicas", "readyReplicas", "availableReplicas", "currentReplicas", "updatedReplicas",
                    "currentRevision", "updateRevision", "observedGeneration"),
    "DaemonSet": ("currentNumberScheduled", "desiredNumberScheduled", "updatedNumberScheduled", "numberReady",
                  "numberAvailable", "numberUnavailable", "numberMisscheduled", "observedGeneration"),
    "Job": ("active", "ready", "succeeded", "failed", "startTime", "completionTime"),
    "CronJob": ("lastScheduleTime", "lastSuccessfulTime"),
}


def target_options(workload: str, observations, *, namespace: str | None = None) -> dict:
    """Use the audited incident target when its kind and name were recorded at intake."""
    for observation in observations:
        kind, _, name = (observation.get("object") or "").partition("/")
        if kind not in WORKLOAD_KINDS or name != workload:
            continue
        detail = (observation.get("signal") or {}).get("detail") or {}
        pod_name = detail.get("target_pod", detail.get("pod"))
        pod_uid = detail.get("target_pod_uid", detail.get("pod_uid"))
        source_namespace = (((detail.get("evidence") or {}).get("row") or {}).get("namespace"))
        if "target_pod" not in detail and namespace and source_namespace not in (None, namespace):
            pod_name, pod_uid = None, None
        if kind == "Pod" and pod_name != workload:
            pod_name, pod_uid = None, None
        return {"target_kind": kind, **({"target_pod_name": pod_name, "target_pod_uid": pod_uid}
                                        if pod_name and pod_uid else {})}
    return {}


def controller_ref(obj: dict) -> dict:
    refs = metadata(obj).get("ownerReferences") or []
    return next((ref for ref in refs if ref.get("controller") is True),
                refs[0] if len(refs) == 1 and "controller" not in refs[0] else {})


def matches_ref(ref: dict, kind: str, name: str) -> bool:
    return ref.get("kind") == kind and ref.get("name") == name


def matching_uid(ref: dict, obj: dict) -> bool:
    return not ref.get("uid") or ref["uid"] == metadata(obj).get("uid")


def infer_kind(pods: list[dict], workload: str) -> str | None:
    kinds = set()
    for pod in pods:
        ref = controller_ref(pod)
        if ref.get("name") == workload and ref.get("kind") in OWNER_SOURCE:
            kinds.add(ref["kind"])
    if not kinds:
        return "Deployment"
    return next(iter(kinds)) if len(kinds) == 1 else None


def pod_spec(pod: dict) -> dict:
    spec = pod.get("spec") or {}
    view = {key: spec[key] for key in ("nodeName", "restartPolicy", "serviceAccountName", "dnsPolicy") if key in spec}
    for key in ("containers", "initContainers"):
        if spec.get(key):
            view[key] = [{field: container[field] for field in ("name", "image", "resources") if field in container}
                         for container in spec[key]]
    return {**view, "probes": probe_view(pod)}


def owner_summary(kind: str, obj: dict) -> dict:
    md, spec, status = (obj.get(key) or {} for key in ("metadata", "spec", "status"))
    view = {key: status[key] for key in _STATUS_KEYS[kind] if key in status}
    if status.get("conditions"):
        view["conditions"] = [{key: row[key] for key in ("type", "status", "reason") if key in row}
                              for row in status["conditions"][:10]]
    return {"kind": kind, "name": md.get("name"), "uid": md.get("uid"), "status": view,
            "spec": {key: spec[key] for key in ("replicas", "parallelism", "completions", "schedule", "suspend")
                     if key in spec}}


def collect_owners(kube, bundle, pods: list[dict], pod_uid: str | None, *, name: str,
                   known_owner: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Return the target Pods and the verified controller objects, in child-to-parent order."""
    from .evidence import _resource_err

    ns, kind = bundle.namespace, bundle.workload_kind
    if kind == "Pod":
        return [pod for pod in pods if metadata(pod).get("name") == name
                and (not pod_uid or metadata(pod).get("uid") == pod_uid)], []

    def read(kind: str, name: str, refs: list[dict], obj: dict | None = None) -> dict | None:
        source = OWNER_SOURCE[kind]
        target = f"{ns}/{kind}/{name}"
        try:
            obj = obj or getattr(kube, f"get_{source}")(ns, name)
            if not obj:
                bundle.add(source, target, error=f"{kind} not found")
            elif refs and not any(matching_uid(ref, obj) for ref in refs):
                bundle.add(source, target, error=f"{kind} owner UID mismatch")
            else:
                bundle.add(source, target, owner_summary(kind, obj))
                return obj
        except Exception as exc:  # Keep the API response body out of evidence.
            bundle.add(source, target, error=_resource_err(exc))
        return None

    if kind == "CronJob":
        root = read(kind, name, [])
        if not root:
            return [], []
        try:
            jobs = kube.list_scheduled(ns, "Job")
        except Exception as exc:
            bundle.add("job", f"{ns}/CronJob/{name}", error=_resource_err(exc))
            return [], [root]
        own, owners = [], []
        for job in jobs:
            ref = controller_ref(job)
            if matches_ref(ref, kind, name) and matching_uid(ref, root):
                job_name = metadata(job).get("name")
                members = [pod for pod in pods if matches_ref(controller_ref(pod), "Job", job_name)
                           and matching_uid(controller_ref(pod), job)]
                if members and read("Job", job_name, [], job):
                    own.extend(members)
                    owners.append(job)
        return own, [*owners, root]

    own = [pod for pod in pods if matches_ref(controller_ref(pod), kind, name)]
    obj = read(kind, name, [controller_ref(pod) for pod in own], known_owner)
    if not obj:
        return own, []
    own = [pod for pod in own if matching_uid(controller_ref(pod), obj)]
    parent = controller_ref(obj)
    if kind == "Job" and parent.get("kind") == "CronJob" and parent.get("name"):
        if cronjob := read("CronJob", parent["name"], [parent]):
            return own, [obj, cronjob]
    return own, [obj]
