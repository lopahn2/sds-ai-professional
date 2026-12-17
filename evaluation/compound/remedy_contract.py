"""Client for a structured evaluation remedy submitted to the product CLI.

Prepare reads scope and submission JSON from stdin. Its receipt binds the run
and operation to approval_sha256, supplies hba_targets keyed by service where
requested, and pins patch_sha256 and source_digest for code. A code submission
names a service whose Deployment UID is pinned by the prepare scope. Approve uses
--operation and --sha256. Status returns the run/operation identity, terminal
settled flag, completed_at in epoch seconds, and confirmed write receipts.
Each ordered Application stage attests its stage, job_id, receipt_id, ok and
source_digest. The last three stages and the code write share patch_sha256 and
the digest-pinned image. The product's end command fences new writes on stop.
"""

import hashlib
import json
import math
import re

from .receipts import Remediation, ordered
from .resolution_submission import _kubernetes_fields

COMMAND = "apply-remedy"
CAPABILITIES = ("reserved_plan", "reserved_application_patch", "post_run_reference")


def require_remedy_api(product):
    try:
        response = product.cli(COMMAND, "--action", "capabilities")
    except (RuntimeError, ValueError, OSError) as exc:
        raise RuntimeError("product CLI lacks the structured evaluation remedy API") from exc
    if response.get("version") != 1 or not set(CAPABILITIES) <= set(response.get("capabilities", ())):
        raise RuntimeError("product CLI lacks a required evaluation remedy capability")


def _checked_identity(reply, run_id, operation_id):
    if reply.get("run_id") != run_id or reply.get("operation_id") != operation_id:
        raise RuntimeError("evaluation remedy response does not match the prepared operation")


def _operation(operation):
    from liveprobe.app.evalrun import _operation_fields

    op = {key: value for key, value in operation.items() if value is not None}
    for key in ("patch", "manifest"):
        if f"{key}_json" in op:
            op[key] = json.loads(op.pop(f"{key}_json"))
    if isinstance(op.get("patch"), list):
        op["patch"] = [step for step in op["patch"] if step["op"] != "test"]
    return op, set(_operation_fields(op) or ())


def _target(resource):
    return tuple(resource.get(key) for key in ("kind", "namespace", "name", "uid"))


def _hba(step, resource):
    from liveprobe.app.dependency_hba import rule_line

    rule = step["rule"]
    line, _, _ = rule_line(rule, client_cidr=rule["address"])
    return _target(resource), line, step.get("position", 1)


def _confirm_control_effects(submission, receipts, *, prepared=None):
    if not receipts:
        raise RuntimeError("positive control is missing confirmed product writes")
    prepared = prepared or {}
    operations = [_operation(op) for op in submission["operations"]]
    actual = []
    hba = []
    for row in receipts:
        if row["kind"] == "kubernetes":
            if isinstance(row.get("fields"), dict):
                if len(actual) >= len(operations):
                    raise RuntimeError("unexpected Kubernetes effect")
                op, expected_paths = operations[len(actual)]
                fields = row["fields"]
                if (_target(op)[:3] != _target(row["resource"])[:3]
                        or not fields or any(not any(path == allowed or path.startswith(allowed + "/")
                                                     for allowed in expected_paths) for path in fields)):
                    raise RuntimeError("confirmed Kubernetes fields differ from the approved operation")
                approved = dict(op)
                if approved["op"] == "restart" and "restart_token" not in approved:
                    from liveprobe.app.eval_resolution import _is_timestamp

                    token = next(iter(fields.values()))
                    if not _is_timestamp(token):
                        raise RuntimeError("confirmed restart lacks a timestamp")
                    approved["restart_token"] = token
                if fields != _kubernetes_fields({"operation": approved, "fields": list(fields)}):
                    raise RuntimeError("confirmed Kubernetes values differ from the approved operation")
                actual.append((op, expected_paths))
                continue
            op, _ = _operation(row["operation"])
            if _target(op)[:3] != _target(row["resource"])[:3]:
                raise RuntimeError("confirmed operation target differs from its receipt")
            if op["op"] == "restart" and not row["operation"].get("restart_token"):
                raise RuntimeError("confirmed restart lacks a timestamp")
            # The product can supply a generated timestamp if approval left it unspecified.
            if len(actual) < len(operations) and "restart_token" not in operations[len(actual)][0]:
                op.pop("restart_token", None)
            actual.append((op, set(row.get("fields") or ())))
        elif row["kind"] == "hba":
            hba.append(_hba(row, row["resource"]))
        else:
            raise RuntimeError("unexpected code receipt for a plan")
    expected_hba = []
    for step in submission["dependency_steps"]:
        if step["type"] == "hba_rule":
            resource = step.get("resource") or prepared.get("hba_targets", {}).get(step.get("service"), {})
            if not all(_target(resource)):
                raise RuntimeError("approved HBA rule has no bound target")
            expected_hba.append(_hba(step, resource))
    if operations != actual or expected_hba != hba:
        raise RuntimeError("positive control receipts differ from approved operations, fields, values or rules")


def _digest(value):
    result = value.removeprefix("sha256:") if isinstance(value, str) else ""
    if not re.fullmatch(r"[0-9a-f]{64}", result):
        raise RuntimeError("invalid Application digest in remedy attestation")
    return result


def _confirm_application(submission, prepared, result, effects, target):
    patch = submission.get("patch") or {}
    diff = submission.get("diff") or (patch.get("diff") if isinstance(patch, dict) else patch)
    if not isinstance(diff, str) or not diff:
        raise RuntimeError("approved Application submission has no patch")
    digest = hashlib.sha256(diff.encode()).hexdigest()
    if _digest(prepared.get("patch_sha256")) != digest:
        raise RuntimeError("Application approval does not bind the submitted patch")
    source = _digest(prepared.get("source_digest"))
    if submission.get("source_digest") and _digest(submission["source_digest"]) != source:
        raise RuntimeError("Application approval does not bind the submitted source")
    stages = result.get("application_stages") or []
    if (any(not isinstance(stage, dict) for stage in stages)
            or [stage.get("stage") for stage in stages] != ["source", "test_build", "deploy", "verify"]):
        raise RuntimeError("evaluation remedy has no ordered Application pipeline attestations")
    job_id = stages[0].get("job_id")
    attestations = [stage.get("receipt_id") for stage in stages]
    if (not isinstance(job_id, str) or not job_id or prepared.get("job_id", job_id) != job_id
            or not all(isinstance(value, str) and value for value in attestations)
            or len(set(attestations)) != len(attestations)
            or any(stage.get("job_id") != job_id or stage.get("ok") is not True
                   or _digest(stage.get("source_digest")) != source for stage in stages)):
        raise RuntimeError("Application pipeline receipts do not attest the same job and source")
    image = stages[1].get("image")
    if (not isinstance(image, str) or "@sha256:" not in image
            or any(stage.get("image") != image or _digest(stage.get("patch_sha256")) != digest
                   for stage in stages[1:])):
        raise RuntimeError("Application pipeline receipts do not attest the same patch and image")
    if any(row["kind"] != "code" or _target(row["resource"]) != target
           or row.get("diff") != diff or row.get("job_id") != job_id
           or _digest(row.get("patch_sha256")) != digest or _digest(row.get("source_digest")) != source
           or row.get("image") != image or row["image_digest"] != image.partition("@")[2] for row in effects):
        raise RuntimeError("deployed code receipts differ from the approved patch or runner attestations")


def apply_remedy(context, mode, submission):
    if mode not in ("positive-control", "reference") or ((mode == "reference") != (context.incident_id is not None)):
        raise ValueError("evaluation remedy has no matching incident mode")
    context.check_stop()
    product = context.product
    runner = context.runner
    if product is None or runner is None or runner.reservation_id != context.run_id or not runner.fixture_uids:
        raise RuntimeError("evaluation remedy requires the active product reservation and fixture UIDs")
    started = context.clock()
    scope = {"run_id": context.run_id, "incident_id": context.incident_id, "namespace": context.namespace,
             "mode": mode, "workload": context.definition.target, "signal": context.definition.signal,
             "fixture_created_at": context.evidence_floor, "fixture_uids": runner.fixture_uids}
    targets = {_target(row) for row in scope["fixture_uids"]}
    application_target = None
    if submission["kind"] == "application_patch":
        service = submission.get("service")
        matches = [target for target in targets
                   if target[:3] == ("Deployment", context.namespace, service) and target[3]]
        if not isinstance(service, str) or not service or len(matches) != 1:
            raise RuntimeError("Application service has no unique reserved Deployment UID")
        application_target, = matches
    prepared = product.cli(COMMAND, "--action", "prepare", stdin=json.dumps({**scope, "submission": submission}))
    operation_id, digest = prepared.get("operation_id"), prepared.get("approval_sha256")
    if not isinstance(operation_id, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,128}", operation_id):
        raise RuntimeError("evaluation remedy has no operation ID")
    _checked_identity(prepared, context.run_id, operation_id)
    if (prepared.get("status") != "awaiting_approval" or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise RuntimeError("evaluation remedy did not reach product approval")

    def status():
        result = product.cli(COMMAND, "--action", "status", "--reservation", context.run_id,
                             "--operation", operation_id)
        _checked_identity(result, context.run_id, operation_id)
        return result

    # Preparation is non-mutating. The approval boundary starts an in-flight
    # operation even when its transport response cannot be read.
    context.check_stop()
    context.remedy_inflight = True
    try:
        product.cli(COMMAND, "--action", "approve", "--operation", operation_id, "--sha256", digest)
        until = started + runner.timeout_s
        while True:
            context.check_stop()
            result = status()
            context.check_stop()
            if result.get("settled") is True:
                context.remedy_inflight = False
                if result.get("status") != "succeeded":
                    raise RuntimeError("evaluation remedy did not settle successfully")
                break
            if context.clock() >= until:
                raise RuntimeError("evaluation remedy settlement timed out")
            context.sleep(min(5, until - context.clock()))
    except (Exception, KeyboardInterrupt):
        if context.remedy_inflight:
            args = ("--incident", context.incident_id) if context.incident_id is not None else ()
            try:
                ended = product.cli("end", "--reservation", context.run_id, *args)
                if ended.get("settled") is True and status().get("settled") is True:
                    context.remedy_inflight = False
            except Exception:
                # The outer runner keeps the reservation and fixture for recovery.
                pass
        raise

    completed = result.get("completed_at")
    if (type(completed) not in (int, float) or not math.isfinite(completed)
            or not started <= completed <= context.clock()):
        raise RuntimeError("evaluation remedy has no valid completion time")
    effects = ordered(result.get("receipts", ()))
    if not effects or any(not started <= row["at"] <= completed or _target(row["resource"]) not in targets
                          for row in effects):
        raise RuntimeError("evaluation remedy receipts do not match the reserved fixtures")
    if application_target is not None:
        _confirm_application(submission, prepared, result, effects, application_target)
    elif mode == "positive-control":
        _confirm_control_effects(submission, effects, prepared=prepared)
    return Remediation(completed, effects)
