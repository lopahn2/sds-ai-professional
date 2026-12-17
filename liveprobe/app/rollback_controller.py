"""Dedicated, image-only, previous-revision rollback boundary.

The API may request only a workload name; a separate ServiceAccount owns the Deployment patch.
A rollback is allowed only for a Deployment the operator labelled as managed, only to the images
recorded in the newest older ReplicaSet that this Deployment owns, and only when nothing else in
the pod template differs. The admission webhook checks the same rules again on the API server side.
"""
from __future__ import annotations

import copy
import json
import os
import re
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

from . import rollback_grant
from .kube_transport import MutationTransport
from .rollback_grant import InvalidGrant

MANAGED_LABEL = ("liveprobe.io/managed", "true")
SYSTEM_LABEL = "app.kubernetes.io/part-of"
CONTROLLER_USER = "system:serviceaccount:liveprobe-system:rollback-controller"
CALLER_USER = "system:serviceaccount:liveprobe-system:liveprobe"
AUDIENCE = "liveprobe-rollback"


class Rejected(Exception):
    pass


def namespaces(env=None):
    env = env if env is not None else os.environ
    result = {n.strip() for n in env.get("ROLLBACK_NAMESPACES", "").split(",") if n.strip()}
    if not result or any(not re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", n) for n in result):
        raise Rejected("invalid rollback namespaces")
    return result


def require_managed(deployment):
    """The operator opts a workload in with labels; anything else is never rolled back."""
    labels = (deployment.get("metadata") or {}).get("labels") or {}
    if labels.get(MANAGED_LABEL[0]) != MANAGED_LABEL[1] or not (labels.get(SYSTEM_LABEL) or "").strip():
        raise Rejected("Deployment is not labelled as managed")


def _template(obj):
    template = copy.deepcopy(obj["spec"]["template"])
    metadata = template.get("metadata") or {}
    (metadata.get("labels") or {}).pop("pod-template-hash", None)
    metadata.pop("creationTimestamp", None)
    return template


def _revision(obj):
    try:
        return int(obj["metadata"]["annotations"]["deployment.kubernetes.io/revision"])
    except (KeyError, TypeError, ValueError) as exc:
        raise Rejected("missing or invalid revision provenance") from exc


def _images(template):
    containers = template["spec"]["containers"]
    if not containers:
        raise Rejected("unexpected container layout")
    return [container["image"] for container in containers]


def _without_images(template):
    result = copy.deepcopy(template)
    for container in result["spec"]["containers"]:
        container.pop("image", None)
    return result


def _only_images_changed(before, after):
    if _images(before) == _images(after):
        raise Rejected("rollback images are unchanged")
    if _without_images(before) != _without_images(after):
        raise Rejected("rollback may change only container images")


def previous_revision(deployment, replicasets):
    """The newest older ReplicaSet this Deployment owns whose template differs from the current one."""
    uid, name = deployment["metadata"].get("uid"), deployment["metadata"]["name"]
    if not uid:
        raise Rejected("missing Deployment identity")
    current, current_revision = _template(deployment), _revision(deployment)
    owned = [rs for rs in replicasets if any(
        o.get("uid") == uid and o.get("kind") == "Deployment" and
        o.get("name") == name and o.get("controller") is True
        for o in rs["metadata"].get("ownerReferences") or [])]
    for rs in sorted((rs for rs in owned if _revision(rs) < current_revision), key=_revision, reverse=True):
        if _template(rs) != current:
            return rs
    raise Rejected("no owned previous revision with a different template")


def plan_undo(deployment, replicasets, name):
    """Return a compare-and-swap patch only if the previous revision differs in container images alone."""
    if deployment["metadata"]["name"] != name:
        raise Rejected("target identity mismatch")
    require_managed(deployment)
    resource_version = deployment["metadata"].get("resourceVersion")
    if not resource_version:
        raise Rejected("missing Deployment identity")
    rs = previous_revision(deployment, replicasets)
    current, previous = _template(deployment), _template(rs)
    _only_images_changed(current, previous)
    ops = [{"op": "test", "path": "/metadata/resourceVersion", "value": resource_version}]
    for index, (old, new) in enumerate(zip(_images(current), _images(previous), strict=True)):
        if old != new:
            path = f"/spec/template/spec/containers/{index}/image"
            ops += [{"op": "test", "path": path, "value": old}, {"op": "replace", "path": path, "value": new}]
    return ops, _revision(rs), rs["metadata"]["name"], _images(previous)


def validate_admission(review, replicasets_for):
    req = review.get("request") or {}
    uid = req.get("uid")
    response = {"uid": uid, "allowed": False, "status": {"message": "rollback admission rejected"}}
    try:
        if (req.get("userInfo") or {}).get("username") != CONTROLLER_USER:
            raise Rejected("not the rollback controller")
        if req.get("namespace") not in namespaces() or req.get("operation") != "UPDATE":
            raise Rejected("wrong namespace or operation")
        resource = req.get("resource") or {}
        if resource.get("group") != "apps" or resource.get("resource") != "deployments":
            raise Rejected("not a Deployment update")
        name = req.get("name")
        old, new = req["oldObject"], req["object"]
        require_managed(old)
        if old["metadata"]["uid"] != new["metadata"]["uid"] or old["metadata"]["name"] != name:
            raise Rejected("Deployment identity changed")
        if old["spec"].get("selector") != new["spec"].get("selector"):
            raise Rejected("selector changed")
        spec_old, spec_new = copy.deepcopy(old["spec"]), copy.deepcopy(new["spec"])
        _only_images_changed(_template(old), _template(new))
        previous = previous_revision(old, replicasets_for(req["namespace"]))
        if _images(_template(previous)) != _images(_template(new)):
            raise Rejected("images differ from the previous revision")
        spec_old["template"], spec_new["template"] = _without_images(spec_old["template"]), _without_images(spec_new["template"])
        if spec_old != spec_new:
            raise Rejected("non-image Deployment spec changed")
        if any(old["metadata"].get(key) != new["metadata"].get(key)
               for key in ("labels", "annotations", "ownerReferences", "finalizers")):
            raise Rejected("Deployment metadata changed")
        response = {"uid": uid, "allowed": True}
    except (Rejected, KeyError, IndexError, TypeError, AttributeError):
        pass  # Fail closed; do not echo request content (may contain credentials).
    return {"apiVersion": "admission.k8s.io/v1", "kind": "AdmissionReview", "response": response}


def authenticate(auth, header):
    if not header or not header.startswith("Bearer ") or len(header) > 8192:
        raise Rejected("rollback caller not authorized")
    token = header[7:]
    if not token or any(ch.isspace() for ch in token):
        raise Rejected("rollback caller not authorized")
    # The apiserver verifies signature, expiry and dedicated projected audience.
    review = auth.create_token_review({"apiVersion": "authentication.k8s.io/v1",
                                       "kind": "TokenReview", "spec": {"token": token,
                                       "audiences": [AUDIENCE]}})
    status = review.status
    if (not status.authenticated or status.error or
            status.user.username != CALLER_USER or
            AUDIENCE not in (status.audiences or [])):
        raise Rejected("rollback caller not authorized")


def list_replicasets(apps, api_client, namespace):
    return [api_client.sanitize_for_serialization(rs) for rs in
            apps.list_namespaced_replica_set(namespace, _request_timeout=4).items]


def undo_json(apps, api_client, name, expected_revision, expected_source, namespace):
    if namespace not in namespaces():
        raise Rejected("namespace not allowlisted")
    dep = api_client.sanitize_for_serialization(apps.read_namespaced_deployment(name, namespace))
    ops, revision, rs_name, images = plan_undo(dep, list_replicasets(apps, api_client, namespace), name)
    if _revision(dep) != expected_revision or rs_name != expected_source:
        raise Rejected("approved revision provenance changed")
    MutationTransport.install(getattr(apps, "api_client", None), single_attempt=False)
    apps.patch_namespaced_deployment(name, namespace, ops)
    return {"to_revision": revision, "to_replicaset": rs_name, "to_images": images,
            "before": {"revision": _revision(dep), "images": _images(_template(dep))}}


class Handler(BaseHTTPRequestHandler):
    apps: ClassVar[Any] = None
    api_client: ClassVar[Any] = None
    auth: ClassVar[Any] = None
    grant_key: ClassVar[bytes] = b""

    def log_message(self, format: str, *args: Any) -> None:
        pass  # Never log URLs or request bodies.

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            path = self.path.split("?", 1)[0]  # kube-apiserver appends ?timeout= to webhook calls
            limit = 128 * 1024 if path == "/validate" else 2048
            if size < 1 or size > limit:
                raise Rejected("invalid request size")
            body = json.loads(self.rfile.read(size))
            if path == "/validate" and getattr(self.server, "server_port", None) == 8443:
                result = validate_admission(
                    body, lambda namespace: list_replicasets(self.apps, self.api_client, namespace))
                status = 200
            elif self.path == "/undo" and getattr(self.server, "server_port", None) == 8443:
                authenticate(self.auth, self.headers.get("Authorization"))
                rollback_grant.verify(self.grant_key, body)
                result = undo_json(self.apps, self.api_client, body["name"],
                                   body["expected_revision"], body["expected_source"], namespace=body["namespace"])
                status = 200
            else:
                raise Rejected("unknown route")
        except (Rejected, InvalidGrant) as exc:
            result, status = {"error": str(exc)}, 403
        except (ValueError, TypeError):
            result, status = {"error": "rollback denied"}, 403
        except Exception:
            result, status = {"error": "rollback unavailable"}, 503
        payload = json.dumps(result).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main():
    from kubernetes import client, config
    namespaces()  # refuse to start without an explicit namespace list
    config.load_incluster_config()
    Handler.apps = client.AppsV1Api()
    Handler.api_client = client.ApiClient()
    MutationTransport.install(Handler.apps.api_client, single_attempt=False)
    Handler.auth = client.AuthenticationV1Api()
    Handler.grant_key = rollback_grant.load_key()
    secured = ThreadingHTTPServer(("0.0.0.0", 8443), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/var/run/rollback-tls/tls.crt", "/var/run/rollback-tls/tls.key")
    secured.socket = context.wrap_socket(secured.socket, server_side=True)
    secured.serve_forever()


if __name__ == "__main__":
    main()
