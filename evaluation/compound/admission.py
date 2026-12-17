"""Protect namespace-default faults with a fail-closed Pod admission policy."""

import json
import re
from threading import Event, Thread
import time
from uuid import uuid4

from .scenario_registry import RUN_LABEL

DENIAL = "compound namespace defaults: only current fixture Pods may be created"
TEMPLATE_KINDS = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "CronJob", "Job", "ReplicationController")
CONTROLLERS = {"ReplicaSet": "replicaset", "StatefulSet": "statefulset", "Job": "job",
               "Deployment": "deployment", "CronJob": "cronjob"}


def _controller_user(kind):
    return f"system:serviceaccount:kube-system:{CONTROLLERS[kind]}-controller"


def _owner_match(kind, identities):
    values = json.dumps(sorted(f"{name}/{uid}" for owner, name, uid in identities if owner == kind))
    if values == "[]":
        return "false"
    return (f'has(object.metadata.ownerReferences) && object.metadata.ownerReferences.exists(ref, '
            f'has(ref.controller) && ref.controller && ref.kind == "{kind}" && '
            f'(ref.name + "/" + ref.uid) in {values})')


def validations(run_id, owners):
    pod_owners = " || ".join(f'(request.userInfo.username == "{_controller_user(kind)}" && '
                             f'({_owner_match(kind, owners)}))' for kind in ("ReplicaSet", "StatefulSet", "Job"))
    return [
        {"expression": f'request.resource.resource != "pods" || (has(object.metadata.labels) && '
                       f'"{RUN_LABEL}" in object.metadata.labels && object.metadata.labels["{RUN_LABEL}"] == "{run_id}" '
                       f'&& ({pod_owners}))', "message": DENIAL},
        *({"expression": f'request.resource.resource != "{child}" || !({_owner_match(kind, owners)}) || '
                         f'request.userInfo.username == "{_controller_user(kind)}"', "message": DENIAL}
          for child, kind in (("replicasets", "Deployment"), ("jobs", "CronJob"))),
    ]


def require_memory_templates(context):
    objects = {kind: context.resource_list(kind, "") for kind in (*TEMPLATE_KINDS, "Pod")}
    owners = {(kind, name, uid) for (kind, _, name), uid in context.baseline.created.items()}

    def identity(kind, obj):
        metadata = obj["metadata"]
        return kind, metadata["name"], metadata["uid"]

    def fixture_child(obj):
        return any((ref["kind"], ref["name"], ref["uid"]) in owners
                   for ref in obj["metadata"].get("ownerReferences", ()))

    for kind in ("ReplicaSet", "Job"):
        owners.update(identity(kind, obj) for obj in objects[kind] if fixture_child(obj))
    missing = []
    for kind, rows in objects.items():
        for obj in rows:
            target = identity(kind, obj)
            if target in owners or kind == "Pod" and fixture_child(obj):
                continue
            spec = obj["spec"]
            if kind == "CronJob":
                spec = spec["jobTemplate"]["spec"]
            if kind != "Pod":
                spec = spec["template"]["spec"]
            for group in ("containers", "initContainers", "ephemeralContainers"):
                for container in spec.get(group, ()):
                    limits = container.get("resources", {}).get("limits") or {}
                    if not limits.get("memory"):
                        missing.append(f"{kind}/{target[1]}/{container['name']}")
    if missing:
        raise RuntimeError("namespace memory limits missing: " + ", ".join(sorted(missing)))
    if context.resource_list("LimitRange", ""):
        raise RuntimeError("namespace already has a LimitRange")


class Confinement:
    def __init__(self, kube, namespace, run_id, limitrange, *, sleep=time.sleep, fixture_owners=None):
        if not re.fullmatch(r"[a-zA-Z0-9.-]+", namespace) or not re.fullmatch(r"[a-zA-Z0-9-]+", run_id):
            raise ValueError("invalid confinement identifiers")
        self.kube = kube
        self.namespace = namespace
        self.run_id = run_id
        self.limitrange = limitrange
        self.sleep = sleep
        self.name = f"compound-{uuid4().hex}"
        self.attempted = []
        self.denial_proven = False
        self.controller_denial_proven = False
        self.controller_uid = None
        self.controller_attempted = False
        self.fixture_owners = fixture_owners
        self.owners = set()
        self.stopping = Event()
        self.watch = None
        self.watch_error = None
        self.limitrange_unconfirmed = False

    def _owners(self):
        owners = set(self.fixture_owners())
        for kind, parent in (("ReplicaSet", "Deployment"), ("Job", "CronJob")):
            for obj in self._listed(kind, "-l", f"{RUN_LABEL}={self.run_id}"):
                m = obj["metadata"]
                if any(ref.get("controller") is True and ref["kind"] == parent
                       and (parent, ref["name"], ref["uid"]) in owners for ref in m.get("ownerReferences", [])):
                    owners.add((kind, m["name"], m["uid"]))
        return owners

    def _refresh(self):
        while not self.stopping.wait(1):
            try:
                owners = self._owners()
                if owners != self.owners:
                    body = {"spec": {"validations": validations(self.run_id, owners)}}
                    self.kube("patch", "ValidatingAdmissionPolicy", self.name, "--type=merge",
                              "-p", json.dumps(body), timeout=10)
                    self.owners = owners
            except (Exception, KeyboardInterrupt) as exc:
                self.watch_error = exc
                return

    def check(self):
        if self.watch_error:
            raise RuntimeError("fixture admission controller tracking failed") from self.watch_error

    def install(self):
        api = "admissionregistration.k8s.io/v1"
        meta = {"name": self.name, "labels": {RUN_LABEL: self.run_id}}
        if self.fixture_owners is not None:
            self.owners = self._owners()
        policy = {"apiVersion": api, "kind": "ValidatingAdmissionPolicy", "metadata": meta, "spec": {
            "failurePolicy": "Fail",
            "matchConstraints": {"resourceRules": [
                {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods"]},
                {"apiGroups": ["apps"], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"], "resources": ["replicasets"]},
                {"apiGroups": ["batch"], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"], "resources": ["jobs"]}]},
            "matchConditions": [{"name": "fixture-namespace",
                                 "expression": f'request.namespace == "{self.namespace}"'}],
            "validations": validations(self.run_id, self.owners),
        }}
        binding = {"apiVersion": api, "kind": "ValidatingAdmissionPolicyBinding", "metadata": meta,
                   "spec": {"policyName": self.name, "validationActions": ["Deny"]}}
        for obj in (policy, binding):
            self.attempted.append(obj["kind"])
            self.kube("create", "-f", "-", input=json.dumps(obj))
        probe = {"apiVersion": "v1", "kind": "Pod",
                 "metadata": {"namespace": self.namespace, "name": self.name, "labels": {RUN_LABEL: self.run_id}},
                 "spec": {"containers": [{"name": "pause", "image": "registry.k8s.io/pause:3.10"}]}}
        for _ in range(30):
            try:
                self.kube("-n", self.namespace, "create", "--dry-run=server", "-f", "-", input=json.dumps(probe))
            except RuntimeError as exc:
                if DENIAL in str(exc):
                    self.denial_proven = True
                    if self.fixture_owners is not None:
                        self.watch = Thread(target=self._refresh, daemon=True, name=self.name)
                        self.watch.start()
                    return
                raise
            self.sleep(1)
        raise RuntimeError("non-fixture Pod denial was not confirmed")

    def _listed(self, kind, *args):
        return json.loads(self.kube("-n", self.namespace, "get", kind, *args, "-o", "json"))["items"]

    def prove_controller_denial(self):
        if self.controller_denial_proven:
            return
        if not self.denial_proven:
            raise RuntimeError("cannot probe a controller before admission confinement")
        labels = {"app": self.name, RUN_LABEL: self.run_id}
        pod = {"containers": [{"name": "pause", "image": "registry.k8s.io/pause:3.10",
                               "resources": {"limits": {"memory": "32Mi"}}}]}
        obj = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {
            "name": self.name, "namespace": self.namespace, "labels": {RUN_LABEL: self.run_id}},
            "spec": {"replicas": 1, "selector": {"matchLabels": labels},
                     "template": {"metadata": {"labels": labels}, "spec": pod}}}
        self.controller_attempted = True
        try:
            created = json.loads(self.kube("-n", self.namespace, "create", "-f", "-", "-o", "json",
                                           input=json.dumps(obj)))
            self.controller_uid = created["metadata"]["uid"]
            for _ in range(30):
                if self._listed("pods", "-l", f"app={self.name}"):
                    raise RuntimeError("confinement allowed a non-fixture controller Pod")
                replicas = self._listed("replicasets", "-l", f"app={self.name}")
                uids = {replica["metadata"]["uid"] for replica in replicas
                        if any(ref["uid"] == self.controller_uid for ref in replica["metadata"].get("ownerReferences", ()))}
                if any(event.get("involvedObject", {}).get("uid") in uids and event.get("reason") == "FailedCreate"
                       and DENIAL in event.get("message", "") for event in self._listed("events")):
                    self.controller_denial_proven = True
                    return
                self.sleep(1)
            raise RuntimeError("controller Pod denial was not confirmed")
        finally:
            self._remove_controller_probe()

    def _remove_controller_probe(self):
        if not self.controller_attempted:
            return
        args = ("-n", self.namespace, "get", "deployment", self.name, "--ignore-not-found", "-o", "json")
        existing = self.kube(*args).strip()
        if existing:
            metadata = json.loads(existing)["metadata"]
            if metadata["uid"] != self.controller_uid and (self.controller_uid is not None
                    or metadata.get("labels", {}).get(RUN_LABEL) != self.run_id):
                raise RuntimeError("controller probe ownership changed")
            path = f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{self.name}"
            options = {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": {"uid": metadata["uid"]},
                       "propagationPolicy": "Foreground"}
            self.kube("delete", "--raw", path, "-f", "-", input=json.dumps(options))
            for _ in range(20):
                if not self.kube(*args).strip():
                    break
                self.sleep(1)
            else:
                raise RuntimeError("controller probe deletion was not confirmed")
        self.controller_attempted = False

    def remove(self):
        if not self.attempted:
            return
        if self.limitrange_unconfirmed:
            raise RuntimeError("LimitRange creation has no terminal UID receipt; confinement retained")
        if self.kube("-n", self.namespace, "get", "LimitRange", self.limitrange,
                     "--ignore-not-found", "-o", "name").strip():
            raise RuntimeError("limitrange_not_removed")
        self._remove_controller_probe()
        self.stopping.set()
        if self.watch:
            self.watch.join(timeout=35)
            if self.watch.is_alive():
                raise RuntimeError("fixture admission controller tracking did not stop")
        for kind in reversed(self.attempted):
            self.kube("delete", kind, self.name, "--ignore-not-found", "--wait=true")
        self.attempted.clear()
