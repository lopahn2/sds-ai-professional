"""Collect confirmed writes and bind a resolution record to the graded receipt set."""

from dataclasses import dataclass
from hashlib import sha256
import math
import re

from liveprobe.app.eval_contract import CHECK_GROUPS, SHA256, WINDOWS, digest
from liveprobe.app.eval_resolution import credential_value

from .common_grader import verified
from .resolution_submission import submission_receipts


@dataclass(frozen=True)
class Remediation:
    completed_at: float
    receipts: tuple[dict, ...]


def ordered(receipts):
    result = []
    seen = set()
    for receipt in receipts:
        if receipt.get("credential_withheld"):
            raise RuntimeError("credential_withheld")
        if (not isinstance(receipt.get("id"), str) or not receipt["id"] or receipt["id"] in seen
                or type(receipt.get("at")) not in (int, float) or not math.isfinite(receipt["at"])):
            raise ValueError("invalid or duplicate contributing write receipt")
        resource = receipt.get("resource") or {}
        if not all(resource.get(field) for field in ("kind", "namespace", "name", "uid")):
            raise ValueError("write receipt has no confirmed resource identity")
        kind = receipt.get("kind")
        if kind == "hba":
            if not receipt.get("rule"):
                raise ValueError("HBA receipt has no rule fields")
        elif kind == "code":
            diff = receipt.get("diff")
            if credential_value(diff):
                raise RuntimeError("credential_withheld")
            if (not (diff or re.fullmatch(SHA256, receipt.get("patch_sha256", "")))
                    or not re.fullmatch("sha256:" + SHA256, receipt.get("image_digest", ""))):
                raise ValueError("code receipt has no patch or image digest")
        elif kind != "kubernetes" or not (receipt.get("operation") or
                                          isinstance(receipt.get("fields"), dict) and receipt["fields"]):
            raise ValueError("write receipt has no operation")
        seen.add(receipt["id"])
        # Attestation and resolution hashing use the original write evidence.
        result.append(receipt)
    return tuple(sorted(result, key=lambda receipt: receipt["at"]))


def remedy_receipt_metadata(row):
    """Project a confirmed write for a control or reference-assisted artifact."""
    entry = {key: row[key] for key in ("id", "kind", "status") if isinstance(row.get(key), str)}
    entry.update({key: row[key] for key in ("job_id", "runner_job_id") if type(row.get(key)) in (str, int)})
    entry.update({key: row[key] for key in ("at", "completed_at")
                  if type(row.get(key)) in (int, float) and math.isfinite(row[key])})
    resource = row["resource"]
    entry["resource"] = {key: resource[key] for key in ("kind", "namespace", "name", "uid")
                         if isinstance(resource.get(key), str)}
    for key in ("patch_sha256", "executed_patch_sha256"):
        value = row.get(key)
        if isinstance(value, str) and re.fullmatch(r"(?:sha256:)?" + SHA256, value):
            entry[key] = value
    if row["kind"] == "code" and "patch_sha256" not in entry and isinstance(row.get("diff"), str):
        entry["patch_sha256"] = sha256(row["diff"].encode()).hexdigest()

    operation = row.get("operation")
    if isinstance(operation, dict):
        if isinstance(operation.get("op"), str):
            entry["op"] = operation["op"]
    elif row["kind"] == "hba":
        entry["op"] = "hba_rule"
        operation = {key: row[key] for key in ("rule", "position") if key in row}
    else:
        operation = row.get("fields")
    if operation is not None:
        entry["operation_sha256"] = digest(operation)
    return entry


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _finite_number(value):
    return type(value) in (int, float) and -math.inf < value < math.inf


def _grade_window_metadata(window, required):
    metadata = {key: window[key] for key in ("due_at", "started_at", "observed_at")
                if _finite_number(window.get(key))}
    metadata["seconds"] = window["seconds"]
    if type(window.get("passed")) is bool:
        metadata["passed"] = window["passed"]
    observed_at = _mapping(window.get("check_observed_at"))
    times = metadata["check_observed_at"] = {}
    for group, checks in required.items():
        observations = _mapping(window.get(group))
        stamps = _mapping(observed_at.get(group))
        metadata[group] = {name: observations[name] for name in checks if type(observations.get(name)) is bool}
        times[group] = {name: stamps[name] for name in checks if _finite_number(stamps.get(name))}
        missing = _mapping(_mapping(window.get("observation_insufficient")).get(group))
        reasons = {name: missing[name] for name in checks if observations.get(name) is False
                   and missing.get(name) in ("insufficient_coverage", "ambiguous_window_boundary")}
        if reasons:
            metadata.setdefault("observation_insufficient", {})[group] = reasons
    load = _mapping(window.get("load"))
    load_flags = {key: load[key] for key in ("available", "passed") if type(load.get(key)) is bool}
    if load_flags:
        metadata["load"] = load_flags
    return metadata


def remedy_grade_metadata(grade):
    """Keep the common grader's check IDs, booleans, and timing evidence."""
    metadata = {}
    if _finite_number(grade.get("completed_at")):
        metadata["completed_at"] = grade["completed_at"]
    if type(grade.get("verified")) is bool:
        metadata["verified"] = grade["verified"]
    required = {}
    groups = _mapping(grade.get("required_checks"))
    for group in CHECK_GROUPS:
        if isinstance(checks := groups.get(group), list):
            required[group] = [name for name in checks if isinstance(name, str)
                               and re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,63}", name)]
    if isinstance(grade.get("required_checks"), dict):
        metadata["required_checks"] = required
    if isinstance(windows := grade.get("windows"), list):
        metadata["windows"] = [_grade_window_metadata(window, required) for window in windows
                               if isinstance(window, dict) and type(window.get("seconds")) is int
                               and window["seconds"] in WINDOWS]

    if isinstance(settlement := grade.get("settlement"), dict):
        safe = metadata["settlement"] = {}
        if type(settlement.get("ready")) is bool:
            safe["ready"] = settlement["ready"]
        if _finite_number(settlement.get("at")):
            safe["at"] = settlement["at"]
        if isinstance(quiet := settlement.get("quiet"), dict):
            summary = safe["quiet"] = {}
            for key in ("required_s", "last_errors", "polls"):
                if type(quiet.get(key)) is int and quiet[key] >= 0:
                    summary[key] = quiet[key]
            if quiet.get("last_errors") is None:
                summary["last_errors"] = None
            if type(quiet.get("achieved")) is bool:
                summary["achieved"] = quiet["achieved"]
            if quiet.get("confirmed_at") is None or _finite_number(quiet["confirmed_at"]):
                summary["confirmed_at"] = quiet.get("confirmed_at")
        if isinstance(resources := settlement.get("resources"), dict):
            safe["resources"] = {identity: ready for identity, ready in resources.items()
                                 if type(ready) is bool and isinstance(identity, str)
                                 and re.fullmatch(r"[A-Za-z][A-Za-z0-9]*/[a-z0-9][-a-z0-9.]*", identity)}
    return metadata


def _resource(operation, uid):
    return {**{key: operation[key] for key in ("kind", "namespace", "name")}, "uid": uid}


def product_receipts(snapshot):
    rows = []
    for plan in snapshot["plans"]:
        execution = plan.get("execution") or {}
        rollback = plan.get("rollback") or {}
        cmd = plan.get("command") or {}
        if cmd.get("inflight") is not None or plan.get("unknown") or plan.get("status") == "reconciliation_required":
            raise RuntimeError("unknown remediation write outcome")
        for effect in execution.get("dependency", []):
            if effect.get("outcome") == "unknown" or effect.get("state") == "intent":
                raise RuntimeError("unknown dependency write outcome")
            index = effect["index"]
            restored = any(r.get("index") == index and r.get("ok") is True
                           for r in rollback.get("dependency", []))
            if (effect.get("step") != "hba_rule" or effect.get("outcome") != "applied"
                    or restored or (effect.get("restore") or {}).get("outcome") == "restored"):
                continue
            step = plan["dependency_steps"][index]
            # Dependency writes run before this plan's Kubernetes command.
            at = effect.get("at", min(plan["at"], cmd["at"]) if cmd.get("writes") else plan["at"])
            rows.append({"id": f"plan:{plan['id']}:hba:{index}", "kind": "hba", "at": at,
                         "resource": step["resource"], "rule": step.get("rule"),
                         "position": step.get("position")})
        rolled = {r["op_index"] for r in cmd.get("rollback", []) if r.get("ok") is True}
        for effect in cmd.get("writes", []):
            index = effect["op_index"]
            if index not in rolled:
                if effect.get("credential_withheld"):
                    raise RuntimeError("credential_withheld")
                delta = effect.get("admitted_delta")
                if effect.get("verified") is not True or not isinstance(delta, dict):
                    raise RuntimeError("confirmed remediation write delta unavailable")
                op = cmd["operations"][index]
                before = (cmd.get("before") or {}).get(str(index), {})
                uid = ((effect.get("after_identity") or {}).get("uid")
                       or (before.get("before_identity") or {}).get("uid"))
                rows.append({"id": f"command:{cmd['id']}:{index}", "kind": "kubernetes",
                             "at": effect.get("at", cmd["at"]), "resource": _resource(op, uid),
                             "operation": op, "fields": delta})
    for action in snapshot.get("actions", []):
        if action.get("status") == "indeterminate":
            raise RuntimeError("unknown typed action write outcome")
        confirmed = action.get("receipts") or ([action["receipt"]] if action.get("receipt") else [])
        if confirmed:
            rows.extend(confirmed)
        elif action.get("executed") and action.get("status") != "rolled_back":
            raise RuntimeError("typed action receipt unavailable")
    for job in snapshot["application_jobs"]:
        if job.get("write_outcome") == "unknown":
            raise RuntimeError("unknown Application write outcome")
        rows.extend(job.get("writes", []))
        if job.get("write_outcome") == "written" and not job.get("writes"):
            raise RuntimeError("Application deployment receipt unavailable")
    return ordered(rows)


def after_run(run_id, incident_id, receipts, initial_grade, *, apply_reference, grade, store, clock):
    live = ordered(receipts)
    result = initial_grade or {}
    reference_used = not verified(result)
    if reference_used:
        remedy = apply_reference()
        if not isinstance(remedy, Remediation):
            raise ValueError("reference remedy must return a Remediation")
        live = ordered((*live, *remedy.receipts))
        if not remedy.receipts or not max(row["at"] for row in live) <= remedy.completed_at <= clock():
            raise ValueError("reference remedy did not confirm completion and writes")
        result = grade(remedy.completed_at, live)
    if verified(result) and live and result["completed_at"] < max(row["at"] for row in live):
        raise ValueError("grader windows preceded a contributing write")
    payload = {
        "run_id": run_id, "incident_id": incident_id, "source": "operator" if reference_used else "liveprobe",
        "receipts": live, "grade": result, "verified": verified(result),
        "receipt_hash": digest(submission_receipts(live)),
    }
    if reference_used:
        # A reference-assisted grade cannot attest a product resolution.
        projected = tuple(remedy_receipt_metadata(row) for row in live)
        return {**payload, "receipts": projected,
                "grade": remedy_grade_metadata(result), "storage": None}
    return {**payload, "storage": store(payload)}
