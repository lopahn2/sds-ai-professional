"""Credential redaction applied to anything that is logged, stored, sent to an LLM or returned."""
from __future__ import annotations

import json
import re
from typing import Any

_ASSIGNMENT_PATTERNS: list[tuple[re.Pattern, str]] = [
    # PEM private keys (multi-line)
    (re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----', re.S),
     '[REDACTED_PRIVATE_KEY]'),
    # Serialized JSON can contain a second, escaped JSON object in its message.
    (re.compile(r'(\b(?:password|passwd|pwd|secret|client_secret|api[_-]?key|apikey|auth[_-]?token'
                r'|(?:access|refresh|id)_token|token|openai_api_key|anthropic_api_key|claude_code_oauth_token'
                r'|x-api-key)(?:\\")?\s*[:=]\s*\\")(?:[^"\\]|\\[^"])*(\\")', re.I),
     r'\1[REDACTED]\2'),
    (re.compile(r"(\b(?:password|passwd|pwd|secret|client_secret|api[_-]?key|apikey|(?:auth[_-]?)?token"
                r"|(?:access|refresh|id)_token|openai_api_key|anthropic_api_key|claude_code_oauth_token"
                r"|x-api-key)[\"']?\s*[:=]\s*)'(?:[^'\\]|\\.)*'", re.I), r"\1'[REDACTED]'"),
    # JSON-style token fields
    (re.compile(r'("?(?:access_token|refresh_token|id_token|api_key|OPENAI_API_KEY|ANTHROPIC_API_KEY'
                r'|CLAUDE_CODE_OAUTH_TOKEN|x-api-key)"?\s*[:=]\s*)"(?:[^"\\]|\\.)*"', re.I),
     r'\1"[REDACTED]"'),
    (re.compile(r'((?:access_token|refresh_token|id_token|ANTHROPIC_API_KEY|CLAUDE_CODE_OAUTH_TOKEN|x-api-key)'
                r'\s*[:=]\s*)[^\s,;&"]+', re.I), r'\1[REDACTED]'),
    # Generic secret-bearing assignments in logs / event messages (password=..., "secret": "...")
    (re.compile(r'("?\b(?:password|passwd|pwd|secret|client_secret|api[_-]?key|apikey|token|auth[_-]?token)"?'
                r'\s*[:=]\s*)"(?:[^"\\]|\\.)*"', re.I), r'\1"[REDACTED]"'),
    (re.compile(r'(\b(?:password|passwd|pwd|secret|client_secret|api[_-]?key|apikey|token|auth[_-]?token)'
                r'\s*[:=]\s*)(?!\[REDACTED)[^\s,;&"\'}\]]+', re.I), r'\1[REDACTED]'),
]
_VALUE_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    # Credentials embedded in URLs / DSNs: scheme://user:pass@host
    (re.compile(r'(\b[a-z][a-z0-9+.\-]*://[^:/\s@]+:)[^@\s/]+@', re.I), r'\1[REDACTED]@'),
    # Scan inside identifiers and URL path components. Keep support for short
    # standalone sk- values without matching an ordinary name like task-deployment.
    (re.compile(r'sk-[A-Za-z0-9_-]{17,}|(?:sk-(?:proj-|svcacct-|ant-)|\bsk-)[A-Za-z0-9_-]{8,}'),
     '[REDACTED_KEY]'),
    (re.compile(r'ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}'), '[REDACTED_KEY]'),
    (re.compile(r'xox[abpr]-[A-Za-z0-9-]{20,}'), '[REDACTED_KEY]'),
    # AWS access key ids
    (re.compile(r'(?:AKIA|ASIA)[0-9A-Z]{16}'), '[REDACTED_KEY]'),
    # JWTs
    (re.compile(r'eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}'), '[REDACTED_JWT]'),
    # Bearer / Basic authorization headers
    (re.compile(r'(Bearer\s+)[A-Za-z0-9._\-~+/=]{8,}', re.I), r'\1[REDACTED]'),
    (re.compile(r'(Basic\s+)[A-Za-z0-9+/=]{8,}', re.I), r'\1[REDACTED]'),
)

# Never store the literal names of token fields either: API/DB/log searches for these
# strings are used as a leak check, so we normalise them.
_NAMES = re.compile(r'(access|refresh|id)_token', re.I)
_NAME_REPLACEMENT = r'\1-tok'

# Mapping keys whose values are credentials regardless of their shape (nested payloads,
# Kubernetes object fragments, HTTP headers). Matched on the normalised key.
_SENSITIVE_KEY = re.compile(
    r'^(?:password|passwd|pwd|secret|client_secret|token|auth_token|access_token|refresh_token|id_token'
    r'|api_key|apikey|x_api_key|authorization|proxy_authorization|cookie|set_cookie|private_key'
    r'|openai_api_key|anthropic_api_key|claude_code_oauth_token|credentials?)$'
    r'|(?:_password|_passwd|_secret|_api_key|_private_key)$',
    re.I,
)
_REDACTED = "[REDACTED]"
PEM_MARKER = re.compile(r'-----(BEGIN|END) [A-Z0-9][A-Z0-9 -]*?-----', re.I)
_LOG_PREFIX = re.compile(
    r'(?i)^[ \t]*(?:(?:\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d[^ \t\r\n]*'
    r'|time="\d{4}-\d\d-\d\dT[^"\r\n]+"|[IWEF]\d{4} [^\]\r\n]+\]'
    r'|[A-Z][a-z]{2} +\d{1,2} +\d\d:\d\d:\d\d \S+ \S+:|(?:stdout|stderr) [FP]'
    r'|(?:trace|debug|info|warn(?:ing)?|error|fatal):?)[ \t]+)*')
_KEY_MATERIAL_MIN_LENGTH = 24
_KEY_MATERIAL_MASK = "[REDACTED_KEY_MATERIAL]"
_BASE64_TOKEN = re.compile(rf'[A-Za-z0-9+/=]{{{_KEY_MATERIAL_MIN_LENGTH},}}')
_BASE64_SYMBOL = re.compile(r'\+|=$')
_ASCII_DIGIT = re.compile(r'[0-9]')
_ASCII_UPPER = re.compile(r'[A-Z]')
_ASCII_LOWER = re.compile(r'[a-z]')
_LOG_WHITESPACE_CHARS = (
    " \t\n\r\v\f\x1c\x1d\x1e\x1f\x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
# Inspect the surrounding word for reference syntax, then match tokens within it.
_LOG_MATERIAL_WORD = re.compile(rf'[^{_LOG_WHITESPACE_CHARS}]{{{_KEY_MATERIAL_MIN_LENGTH},}}')
_KEY_MATERIAL_TRIM = _LOG_WHITESPACE_CHARS + """'"|,\\()[]{}<>;:!?"""
# A slash alone is ordinary syntax in a URL or a recognizable path.
_LOG_REFERENCE = re.compile(
    r'^(?:(?:path|url|uri|file|filename|doc_key|document_key|image)=)?(?:'
    r'[a-z][a-z0-9+.-]*://[A-Za-z0-9_.-]+(?::[0-9]+)?(?:/[A-Za-z0-9_.-]+)*/?'
    r'|/apis?/[a-z0-9_.-]+(?:/[a-z0-9_.-]+){2,}/?'
    r'|/?(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[a-z][a-z0-9]{0,7}'
    r'|[a-z0-9][a-z0-9_.:/-]*@sha256:[a-f0-9]{64})$',
)
# A short numeric logfmt value does not make the field name key material.
_LOG_NUMERIC_FIELD = re.compile(r'^[a-z][A-Za-z]*=[0-9]{1,9}$')
# Consume every JSON string so a colon inside a quoted value never counts as a member.
_JSON_STRING = r'"(?:[^"\\]|\\.)*"'
_JSON_STRING_OR_MEMBER = re.compile(rf'{_JSON_STRING}(?:[ \t\r\n]*:)?')
_LOG_HEADER_NAME = (r"authorization|proxy[_-]authorization|(?:set[_-])?cookie2?"
                    r"|x[_-](?:api[_-]?key|(?:[\w-]+[_-])?token)")
_LOG_ASSIGNMENT_NAME = (
    r"password|passwd|pgpassword|pwd|secret|client[_-]secret|api[_-]?key"
    r"|(?:access|refresh|id)[_-]token|(?:auth[_-]?)?token|private[_-]key|credentials?"
    r"|[\w-]+[_-](?:password|passwd|secret|api[_-]key|private[_-]key|token)"
)
_LOG_ASSIGNMENT_SEPARATOR = r"""(?:\\?["'])?\s*[:=]\s*"""
_LOG_ASSIGNMENT = re.compile(
    rf"\b(?:(?P<header>{_LOG_HEADER_NAME})|{_LOG_ASSIGNMENT_NAME}){_LOG_ASSIGNMENT_SEPARATOR}", re.I,
)
_LOG_VALUE_BODY = (
    r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\[REDACTED\]|\{[^\s{}"'\\]+\}|"""
    r"""(?:(?:Bearer|Basic)\s+)?[^\s,;&"'\[\]{}\\]+)"""
)
_LOG_VALUE_DELIMITER = r"[\s,;}&\]]"
_LOG_VALUE = re.compile(rf"{_LOG_VALUE_BODY}(?:$|(?={_LOG_VALUE_DELIMITER}))", re.I)


def has_credential_material(text: str | None) -> bool:
    """Detect explicit credential syntax in a string, including URL path components."""
    return isinstance(text, str) and (
        "[REDACTED" in text or PEM_MARKER.search(text) is not None or _LOG_ASSIGNMENT.search(text) is not None
        or any(pattern.search(text) for pattern, _ in _VALUE_PATTERNS)
    )


def mask_credential_values(text: str) -> str:
    """Replace known token and credential value formats in text."""
    for pattern, replacement in _VALUE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact(text: str | None) -> str | None:
    if text is None:
        return None
    for pattern, replacement in _ASSIGNMENT_PATTERNS:
        text = pattern.sub(replacement, text)
    return _NAMES.sub(_NAME_REPLACEMENT, mask_credential_values(text))


def _log_json(body: str) -> dict | list | None:
    if not body.startswith(("{", "[")):
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def _json_member_count(body: str) -> int:
    return sum(part.endswith(":") for part in _JSON_STRING_OR_MEMBER.findall(body))


class _UnsafeLogRecord(ValueError):
    """A line contains a PEM marker."""


def _mask_log_text(body: str) -> str:
    masked = []
    pos = 0
    while match := _LOG_ASSIGNMENT.search(body, pos):
        value = None if match["header"] else _LOG_VALUE.match(body, match.end())
        if value is None:
            # Mask the full suffix for headers and values without a safe delimiter.
            masked.extend((body[pos:match.end()], _REDACTED))
            pos = len(body)
            break
        raw = value.group()
        quote = raw[0] if raw.startswith(('"', "'")) else ""
        masked.extend((body[pos:match.end()], quote, _REDACTED, quote))
        pos = value.end()
    masked.append(body[pos:])
    return _NAMES.sub(_NAME_REPLACEMENT, mask_credential_values("".join(masked)))


def _mask_log_json(value: Any, *, check_token: bool = False) -> Any:
    if isinstance(value, dict):
        masked = {}
        for key, item in value.items():
            safe_key = _NAMES.sub(_NAME_REPLACEMENT, mask_credential_values(key))
            if check_token:
                safe_key = _mask_key_material(safe_key)
            masked[safe_key] = (_REDACTED if sensitive_key(key) or _LOG_ASSIGNMENT.fullmatch(key.strip() + "=")
                                else _mask_log_json(item, check_token=check_token))
        return masked
    if isinstance(value, list):
        return [_mask_log_json(item, check_token=check_token) for item in value]
    if isinstance(value, str):
        return _mask_log_line(value, check_token=check_token)
    return value


def _mask_material_word(match: re.Match) -> str:
    word = match[0]
    candidate = word.strip(_KEY_MATERIAL_TRIM)
    if _LOG_NUMERIC_FIELD.fullmatch(candidate):
        return word
    reference = _LOG_REFERENCE.fullmatch(candidate)

    def mask_token(match: re.Match) -> str:
        token = match[0]
        if (_BASE64_SYMBOL.search(token) or ("/" in token and reference is None)
                or (_ASCII_DIGIT.search(token) and _ASCII_UPPER.search(token) and _ASCII_LOWER.search(token))):
            return _KEY_MATERIAL_MASK
        return token

    return _BASE64_TOKEN.sub(mask_token, word)


def _mask_key_material(text: str) -> str:
    return _LOG_MATERIAL_WORD.sub(_mask_material_word, text)


def _mask_log_line(line: str, *, check_token: bool = True) -> str:
    if PEM_MARKER.search(line):
        raise _UnsafeLogRecord
    prefix = _LOG_PREFIX.match(line).group()
    body = line[len(prefix):]
    prefix = mask_credential_values(prefix)
    if check_token:
        prefix = _mask_key_material(prefix)
    value = _log_json(body)
    if value is not None:
        masked = _mask_log_json(value, check_token=check_token)
        safe_body = json.dumps(masked, ensure_ascii=False)
        # A parsed object can look unchanged even if the parser discarded duplicate members.
        if masked == value and _json_member_count(body) == _json_member_count(safe_body):
            safe_body = body
        return prefix + safe_body
    safe_body = _mask_log_text(body)
    return prefix + (_mask_key_material(safe_body) if check_token else safe_body)


def redact_log_record(text: str) -> str:
    """Filter and mask each physical log line before grouping, truncation or persistence."""
    safe = []
    for line in text.removesuffix("\n").split("\n"):
        try:
            safe.append(_mask_log_line(line.removesuffix("\r")))
        except (_UnsafeLogRecord, RecursionError):
            continue
    return "\n".join(safe)


def sensitive_key(key: str) -> bool:
    return bool(_SENSITIVE_KEY.search(key.strip().replace("-", "_")))


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and sensitive_key(k) and v not in (None, "", [], {}):
                out[redact(k)] = _REDACTED
            else:
                out[redact(k) if isinstance(k, str) else k] = redact_obj(v)
        return out
    if isinstance(obj, (list, tuple)):
        if (all(isinstance(v, str) for v in obj)
                and any(PEM_MARKER.search(v) for v in obj)):
            # Older bundles can contain a key split across stored log lines.
            return redact_log_record("\n".join(obj)).splitlines()
        return [redact_obj(v) for v in obj]
    return obj
