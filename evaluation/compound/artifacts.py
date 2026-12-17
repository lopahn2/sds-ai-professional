"""Redact complete records before writing any compound harness artifact."""

import json
import os
import re
from tempfile import NamedTemporaryFile

from liveprobe.app.redact import (
    PEM_MARKER, _LOG_ASSIGNMENT, _LOG_VALUE, _UnsafeLogRecord, _mask_log_line, mask_credential_values,
    redact_log_record, sensitive_key,
)

# A truncated log may contain the start of a private key without its end.
_PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)", re.S)
_SECRET_ASSIGNMENT = re.compile(
    rf"(?P<assignment>{_LOG_ASSIGNMENT.pattern})"
    rf"(?P<value>{_LOG_VALUE.pattern})", re.I | re.S)
_LEGACY_GRADE_KEYS = frozenset({
    "scenario", "screening_verdict", "cause_cues", "cause_identified",
    "proposed_primitives", "durable_primitive_proposed", "pass_rule",
})


def _clean_line(line):
    if not (_LOG_ASSIGNMENT.search(line) or PEM_MARKER.search(line)):
        return mask_credential_values(line)
    try:
        # Bare base64 screening belongs to logs. Structured artifacts can contain
        # hashes and identifiers with the same alphabet.
        return _mask_log_line(line, check_token=False)
    except (_UnsafeLogRecord, RecursionError):
        return "[REDACTED]"


def _mask_multiline_assignment(match):
    if "\n" not in match[0]:
        return match[0]
    value = match["value"]
    quote = value[0] if value.startswith(('"', "'")) else ""
    return f"{match['assignment']}{quote}[REDACTED]{quote}"


def clean_text(text):
    text = _PRIVATE_KEY.sub("[REDACTED_PRIVATE_KEY]", text)
    # Mask assignments spanning newlines before processing physical lines.
    if "\n" in text:
        text = _SECRET_ASSIGNMENT.sub(_mask_multiline_assignment, text)
    return "\n".join(_clean_line(line) for line in text.split("\n"))


clean_log = redact_log_record


def clean_events(events):
    return [{**event, **{key: clean_log(event[key]) for key in ("message", "note")
                        if isinstance(event.get(key), str)}} for event in events]


def _credential_key(key):
    return sensitive_key(key) or _LOG_ASSIGNMENT.fullmatch(key.strip() + "=") is not None


def pass_rule_reference(scenario: str) -> str:
    return f"answer_keys.json#{scenario}.pass_rule"


def clean(value):
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, dict):
        # Resumed runs and extracted reports can republish older screening results.
        if (value.keys() == _LEGACY_GRADE_KEYS
                and value.get("scenario") in ("C1", "C2", "C3")
                and isinstance(value.get("pass_rule"), str)):
            value = {**value, "pass_rule": pass_rule_reference(value["scenario"])}
        env = value.get("name")
        # Restart operations use this field for a rollout annotation marker.
        restart = value.get("op") == "restart"
        return {
            clean_text(key) if isinstance(key, str) else key:
            "[REDACTED]" if (
                isinstance(key, str) and _credential_key(key) and (not restart or key != "restart_token")
                and item not in (None, "", [], {}, False)
                or key == "value" and isinstance(env, str) and _credential_key(env)
            ) else clean(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value]
    return value


def write_text(path, text):
    path.write_text(clean_text(text), encoding="utf-8")


def write_log(path, text):
    path.write_text(clean_log(text), encoding="utf-8")


def write_json(path, value):
    # Normalize custom objects before applying redaction. Redact before JSON
    # escaping so a secret that spans lines is processed as a single record.
    value = json.loads(json.dumps(value, default=str))
    with path.open("w", encoding="utf-8") as stream:
        json.dump(clean(value), stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def publish_json(path, value):
    """Publish a complete coordination record in one rename."""
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temporary = path.with_name(os.path.basename(stream.name))
    try:
        write_json(temporary, value)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
