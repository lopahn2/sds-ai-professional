"""Wire contract shared by the evaluation harness and the product recorder."""

from __future__ import annotations

import hashlib
import json

from .redact import has_credential_material

WINDOWS = (180, 300)
WINDOW_LENGTH_SECONDS = 15
CHECK_GROUPS = ("business", "persisting")
SHA256 = r"[0-9a-f]{64}"
ACTIVE_PLANS = ("planning", "preparing", "awaiting_approval", "approved", "executing", "verifying")
ACTION_REJECTED = "action_rejected"
HANDOFF_CLAIMED = "handoff_claimed"
INCIDENT_REASSESSMENT_STARTED = "incident_reassessment_started"


def json_text(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(json_text(value).encode()).hexdigest()


def withhold_code_receipt(receipt: dict) -> dict:
    """Keep a confirmed write identifiable when its diff contains credentials."""
    if receipt.get("kind") == "code" and (receipt.get("credential_withheld")
                                         or has_credential_material(receipt.get("diff"))):
        return {**receipt, "diff": None, "credential_withheld": True}
    return receipt


def normalize_receipts(receipts: list) -> list:
    """Preserve write order and use one representation for code patches."""
    normalized = []
    for receipt in receipts:
        if not isinstance(receipt, dict) or receipt.keys() != {"type", "resource", "fields"}:
            raise ValueError("receipts require type, resource and fields")
        fields = receipt["fields"]
        if not isinstance(fields, dict) or not fields:
            raise ValueError("receipt fields must be a nonempty object")
        if receipt["type"] == "code_fix" and fields.keys() == {"image_digest", "patch_diff"}:
            diff = fields["patch_diff"]
            if not isinstance(diff, str) or not diff.strip():
                raise ValueError("code fix receipt requires a nonempty patch diff")
            fields = {"image_digest": fields["image_digest"], "patch_sha256": hashlib.sha256(diff.encode()).hexdigest()}
        normalized.append({**receipt, "fields": fields})
    return normalized
