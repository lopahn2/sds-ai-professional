"""Store and index evaluation remedies graded against their ordered receipts."""

from __future__ import annotations

from base64 import b64decode
from datetime import datetime, timedelta, timezone
import json
import re

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .commands import pointer
from .eval_contract import CHECK_GROUPS, SHA256, WINDOW_LENGTH_SECONDS, WINDOWS, digest, json_text, normalize_receipts
from .eval_corpus import eligible_incident, epoch_state, lock_corpus, run_key
from .evalguard import hba_reservation_allows, reserved_fields_allow
from .models import EvaluationResolution, Incident
from .redact import _LOG_ASSIGNMENT, has_credential_material, redact, sensitive_key

_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,252}"
_CHECK_ID = r"[a-z0-9][a-z0-9_.:-]{0,63}"
_QUANTITY = r"[0-9]+(?:\.[0-9]+)?(?:[numkMGTEP]|[KMGTPE]i|[eE][+-]?[0-9]+)?"
_IMAGE = r"[A-Za-z0-9_.:/-]+(?:@sha256:[0-9a-f]{64})?"
_CONTAINER = "/spec/template/spec/containers/0"
_ANNOTATIONS = "/spec/template/metadata/annotations"
_SELECTOR = "/spec/selector"
_LABELS = "/metadata/labels"
_LABEL_VALUE = r"(?:[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?)?"

def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _timestamp(value, field):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.utcoffset() is not None:
            return stamp.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError(f"{field} must be an ISO timestamp with timezone")


def _is_timestamp(value):
    try:
        _timestamp(value, "restart time")
    except ValueError:
        return False
    return True


_IMAGE_FIELD = f"{_CONTAINER}/image"
_CPU_LIMIT = f"{_CONTAINER}/resources/limits/cpu"
_CPU_REQUEST = f"{_CONTAINER}/resources/requests/cpu"
_MEMORY_LIMIT = f"{_CONTAINER}/resources/limits/memory"
_RESTART_FIELDS = {
    f"{_ANNOTATIONS}/kubectl.kubernetes.io~1restartedAt": _is_timestamp,
    f"{_ANNOTATIONS}/liveprobe.io~1restarted-at": lambda value: (
        _is_timestamp(value) or _matches(r"command-[0-9]+", value)),
}
_RECEIPT_FIELDS = {
    "scale_replicas": ("Deployment", {"/spec/replicas": lambda value: type(value) is int and value >= 0}),
    "rollout_restart": ("Deployment", _RESTART_FIELDS),
    "rollout_undo": ("Deployment", {_IMAGE_FIELD: lambda value: _matches(_IMAGE, value)}),
    "set_memory_limit": ("Deployment", {_MEMORY_LIMIT: lambda value: _matches(_QUANTITY, value)}),
    "set_cpu_resources": ("Deployment", {key: lambda value: _matches(_QUANTITY, value)
                                         for key in (_CPU_LIMIT, _CPU_REQUEST)}),
    "service_selector": ("Service", {}),
    "pod_role": ("Pod", {}),
    "configmap_restore": ("ConfigMap", {}),
}
_KUBERNETES_FIELDS = {kind: {} for kind, _ in _RECEIPT_FIELDS.values()}
for _kind, _fields in _RECEIPT_FIELDS.values():
    _KUBERNETES_FIELDS[_kind].update(_fields)


def fixture_receipt_values(_kube, resources):
    """Keep the reservation entry point compatible with older runners."""
    return resources


def _credential_key(key):
    if key.startswith("/"):
        key = key.replace("~1", "/").replace("~0", "~")
    key_words = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", key)
    return (
        sensitive_key(re.sub(r"[./~]", "_", key_words))
        or any(sensitive_key(word) for word in re.split(r"[./_~\-]", key_words))
        or any(_LOG_ASSIGNMENT.fullmatch(part.strip() + "=") or part.upper() == "AWS_ACCESS_KEY_ID"
               for part in re.split(r"[./~]", key_words))
    )


def _field_value_allows(prefix, path, value):
    key = path.removeprefix(prefix + "/").replace("~1", "/").replace("~0", "~")
    key_pattern = (r"[A-Za-z0-9_.-]{1,253}" if prefix == "/data"
                   else r"(?:[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+")
    return (path == f"{prefix}/{pointer(key)}"
            and _matches(key_pattern, key)
            and not _credential_key(key)
            and (value is None or (isinstance(value, str) if prefix == "/data" else _matches(_LABEL_VALUE, value))))


def _kubernetes_value_allows(kind, static, path, value):
    if path in static:
        return value is None or static[path](value)
    prefix = {"Service": _SELECTOR, "Pod": _LABELS, "ConfigMap": "/data"}.get(kind)
    if prefix is None:
        return False
    if path == prefix:
        return value is None or (isinstance(value, dict) and all(
            item is not None and _field_value_allows(prefix, f"{prefix}/{pointer(key)}", item)
            for key, item in value.items()))
    return _field_value_allows(prefix, path, value)


def credential_value(value, *, inspect_encoded=False):
    """Detect explicit credential patterns in values and mapping keys."""
    if isinstance(value, dict):
        name = value.get("name")
        path = value.get("path")
        if inspect_encoded and "value" in value:
            if isinstance(name, str) and _credential_key(name):
                return True
            if isinstance(path, str) and path.startswith("/") and _credential_key(path):
                return True
        return any((isinstance(key, str) and (_credential_key(key) or credential_value(key)))
                   or credential_value(item, inspect_encoded=inspect_encoded) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(credential_value(item, inspect_encoded=inspect_encoded) for item in value)
    if not isinstance(value, str):
        return False
    if has_credential_material(value):
        return True
    if not inspect_encoded:
        return False
    # ConfigMap entries can contain JSON configuration or base64-encoded text.
    text = value.strip()
    if text.startswith(("{", "[", '"')):
        try:
            decoded = json.loads(text)
        except ValueError:
            return False
        return credential_value(decoded, inspect_encoded=True)
    encoded = "".join(text.split())
    if not encoded:
        return False
    try:
        decoded = b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True).decode()
    except ValueError:
        return False
    return credential_value(decoded, inspect_encoded=True)


def _check_receipt(receipt, reservation):
    action, resource, fields = (receipt[key] for key in ("type", "resource", "fields"))
    if not isinstance(resource, dict) or resource.keys() != {"kind", "namespace", "name", "uid"}:
        raise ValueError("receipt resource requires kind, namespace, name and uid")
    if not isinstance(action, str) or not all(_matches(_NAME, resource[key]) for key in resource):
        raise ValueError("receipt requires an action type and valid resource identifiers")
    if action == "hba_rule" and resource["kind"] == "Pod":
        from .dependency_hba import HbaRuleError, rule_line

        if fields.keys() != {"type", "database", "user", "address", "method"} or any(
                not isinstance(value, str) for value in fields.values()):
            raise ValueError("HBA receipt requires only the structured rule fields")
        try:
            # Validate the recorded rule syntax. Execution checks the registered client network separately.
            rule_line(fields, client_cidr=fields["address"])
        except HbaRuleError as exc:
            raise ValueError("HBA receipt has invalid rule fields") from exc
        if not hba_reservation_allows(reservation, {**resource, "pod": resource["name"]}):
            raise ValueError("HBA receipt is outside the incident reservation")
    elif action == "code_fix" and resource["kind"] == "Deployment":
        if (fields.keys() != {"image_digest", "patch_sha256"} or not _matches(SHA256, fields["patch_sha256"])
                or not _matches("sha256:" + SHA256, fields["image_digest"])):
            raise ValueError("code fix receipt requires an image digest and a patch diff or SHA-256")
        if not reserved_fields_allow(reservation, resource, [_IMAGE_FIELD], require_uid=True):
            raise ValueError("code fix receipt is outside the incident reservation")
    else:
        if action == "kubernetes" and resource["kind"] in _KUBERNETES_FIELDS:
            kind = resource["kind"]
            allowed = _KUBERNETES_FIELDS[kind]
        else:
            kind, allowed = _RECEIPT_FIELDS.get(action, (None, {}))
        if kind is None or resource["kind"] != kind:
            raise ValueError("receipt resource or fields are outside the action allowlist")
        if not reserved_fields_allow(reservation, resource, fields, require_uid=True):
            raise ValueError("receipt resource or fields are outside the incident reservation")
        if not all(_kubernetes_value_allows(kind, allowed, path, value) for path, value in fields.items()):
            raise ValueError("invalid receipt field or value")
    if credential_value(receipt, inspect_encoded=resource["kind"] == "ConfigMap"):
        raise ValueError("receipt contains credential material")


def _required_checks(payload):
    groups = payload.get("required_checks")
    if not isinstance(groups, dict) or groups.keys() != set(CHECK_GROUPS):
        raise ValueError("required_checks must specify the business and persisting checks")
    required = {}
    for group, checks in groups.items():
        if not isinstance(checks, list) or not checks or not all(_matches(_CHECK_ID, name) for name in checks):
            raise ValueError("each required check group must contain valid check IDs")
        if any(credential_value(name) for name in checks):
            raise ValueError("check ID contains credential material")
        required[group] = set(checks)
        if len(required[group]) != len(checks):
            raise ValueError("duplicate required check in the case definition")
    return required


def _observed_checks(observations, required):
    if not isinstance(observations, dict) or observations.keys() != required.keys():
        raise ValueError("each grader window requires business and persisting observations")
    safe = {}
    for group, checks in observations.items():
        if not isinstance(checks, list):
            raise ValueError("grading check observations must be an array")
        seen = set()
        safe[group] = []
        for check in checks:
            if (not isinstance(check, dict) or not _matches(_CHECK_ID, check.get("id"))
                    or type(check.get("passed")) is not bool):
                raise ValueError("each grading check requires an ID and boolean result")
            name = check["id"]
            if name not in required[group]:
                raise ValueError("unexpected grading check in a grader window")
            if name in seen:
                raise ValueError("duplicate required check in a grader window")
            seen.add(name)
            safe[group].append({"id": name, "passed": check["passed"],
                                "observed_at": _timestamp(check.get("observed_at"), "check observed_at")})
        if seen != required[group]:
            raise ValueError("missing required check in a grader window")
    return safe


def _grade_windows(payload, inc, receipt_hash, now):
    windows = payload.get("grader_windows")
    if not isinstance(windows, list) or len(windows) != 2:
        raise ValueError("grader_windows must contain the +3 and +5 windows")
    completed = _timestamp(payload.get("remediation_completed_at"), "remediation_completed_at")
    created_at = inc.created_at.replace(tzinfo=inc.created_at.tzinfo or timezone.utc)
    if not created_at <= completed <= now:
        raise ValueError("remediation completion time must be within the run")
    required = _required_checks(payload)
    identifiers = {"run_id": inc.evaluation_run_id, "incident_id": inc.id, "receipt_hash": receipt_hash}
    safe_windows = []
    for seconds, window in zip(WINDOWS, windows):
        offset = seconds // 60
        if (not isinstance(window, dict) or type(window.get("offset_minutes")) is not int
                or window["offset_minutes"] != offset):
            raise ValueError("each grader window must carry its scheduled offset")
        if any(type(window.get(key)) is not type(value) or window[key] != value for key, value in identifiers.items()):
            raise ValueError("each grader window requires matching run ID, incident ID and receipt hash")
        started = _timestamp(window.get("started_at"), "started_at")
        stamp = _timestamp(window.get("observed_at"), "observed_at")
        due = completed + timedelta(seconds=seconds)
        deadline = due + timedelta(seconds=WINDOW_LENGTH_SECONDS)
        if not due <= started <= deadline:
            raise ValueError(f"the +{offset} grader window must start within {WINDOW_LENGTH_SECONDS} seconds of schedule")
        if not started <= stamp <= now or (safe_windows and started < previous_stamp):
            raise ValueError("grader windows must contain ordered start and observation times within the run")
        observations = _observed_checks(window.get("observations"), required)
        checks = [check for group in observations.values() for check in group]
        if stamp != max(check["observed_at"] for check in checks):
            raise ValueError("window observation time must match its last check observation")
        passed = all(check["passed"] and started <= check["observed_at"] <= deadline for check in checks)
        for check in checks:
            check["observed_at"] = check["observed_at"].isoformat()
        safe_windows.append({**identifiers, "offset_minutes": offset, "passed": passed,
                             "started_at": started.isoformat(), "observed_at": stamp.isoformat(),
                             "observations": observations,
                             "remediation_completed_at": completed.isoformat()})
        previous_stamp = stamp
    return safe_windows


def record_resolution(s, payload: dict) -> EvaluationResolution:
    if not isinstance(payload, dict):
        raise ValueError("resolution must be a JSON object")
    run_id = payload.get("run_id")
    run_key(run_id)
    incident_id = payload.get("incident_id")
    if type(incident_id) is not int or incident_id <= 0:
        raise ValueError("incident_id must be a positive integer")
    lock_corpus(s)
    inc = s.get(Incident, incident_id, with_for_update=True)
    if inc is None or inc.evaluation_run_id != run_id or not inc.fingerprint.startswith("eval/"):
        raise ValueError("the incident must belong to the specified evaluation run")
    receipts = payload.get("receipts")
    if not isinstance(receipts, list):
        raise ValueError("receipts must be an ordered JSON array of receipt objects")
    safe_receipts = normalize_receipts(receipts)
    reservation = (inc.handoff or {}).get("evaluation_reservation") or []
    for receipt in safe_receipts:
        _check_receipt(receipt, reservation)
    receipt_hash = digest(safe_receipts)
    actor = payload.get("recorded_by")
    if not _matches(_NAME, actor):
        raise ValueError("recorded_by must be a valid actor identifier")
    now = datetime.now(timezone.utc)
    safe_windows = _grade_windows(payload, inc, receipt_hash, now)
    verified_at = datetime.fromisoformat(safe_windows[-1]["observed_at"]) if all(
        window["passed"] for window in safe_windows) else None
    stored = select(EvaluationResolution).where(
        EvaluationResolution.run_id == run_id, EvaluationResolution.receipt_hash == receipt_hash)
    existing = s.scalar(stored)
    if existing is None:
        if inc.status not in ("recovery_review", "resolved", "closed", "handed_off", "failed"):
            raise ValueError("the evaluation incident has not finished analysis")
        s.execute(insert(EvaluationResolution).values(
            run_id=run_id, incident_id=incident_id, receipt_hash=receipt_hash, receipts=safe_receipts,
            grader_windows=safe_windows, recorded_by=redact(actor.strip()), recorded_at=now, verified_at=verified_at,
        ).on_conflict_do_nothing(index_elements=["run_id", "receipt_hash"]))
        existing = s.scalars(stored).one()
    if existing.incident_id != incident_id or existing.grader_windows != safe_windows:
        raise ValueError("this run and receipt set already have a different resolution record")
    return existing


def verified_documents(s) -> list:
    """Materialize one searchable document per passing grader record."""
    from .rag_ingest import Document
    from .resolution_memory import memory_text, signature_from_evidence

    epoch = epoch_state(s)
    docs = []
    rows = s.execute(select(EvaluationResolution, Incident).join(Incident, Incident.id == EvaluationResolution.incident_id)
                     .where(EvaluationResolution.verified_at.is_not(None), eligible_incident(epoch)))
    for record, inc in rows:
        if any(receipt["resource"]["kind"] == "ConfigMap" and credential_value(receipt["fields"], inspect_encoded=True)
               for receipt in record.receipts):
            continue
        signature = (inc.handoff or {}).get("signature") or signature_from_evidence(s, inc)
        resolution = {"signature": signature, "steps": [json_text(receipt) for receipt in record.receipts],
                      "verification": "Both grader windows passed."}
        docs.append(Document(
            key=f"evaluation-resolution-{record.id}.md", title=f"Verified evaluation resolution {record.id}",
            kind="eval_memory", source="verified-resolution", license="internal", source_uri=f"incident://{inc.id}",
            text=memory_text(inc, resolution), incident_id=inc.id,
            meta={"resolution_record_id": record.id, "available_at": record.verified_at.isoformat(),
                  "signature": signature},
        ))
    return docs
