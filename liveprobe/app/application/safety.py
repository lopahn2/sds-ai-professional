"""기록/모델 입력 정제와 비밀 원문을 포함하지 않는 고정 오류."""
import hashlib
import json
from pathlib import PurePosixPath
import re

SENSITIVE_FIELDS = r'(?:password|passwd|token|api[_-]?key|secret|authorization|credential)'
SENSITIVE = re.compile(SENSITIVE_FIELDS, re.I)
ASSIGNMENT = re.compile(
    rf'''({SENSITIVE_FIELDS}\s*[=:]\s*)(?:"[^"\n]*"|'[^'\n]*'|[^\s,;]+)''', re.I,
)
BEARER = re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+')
DSN_PREFIX = r'\b(?:postgres(?:ql)?|mysql|redis)(?:\+[a-z]+)?://'
DSN = re.compile(DSN_PREFIX + r'[^\s]+', re.I)
REDACTED = '[정제됨]'
REDACTED_DSN = '[정제된 연결정보]'
REDACTION_MARKERS = f'(?:{re.escape(REDACTED)}|{re.escape(REDACTED_DSN)})'
ESCAPED_CHARACTER = r'\\(?:\r\n|[\s\S])'
BEARER_VALUE = r'[A-Za-z0-9._~+/=-]+'
SOURCE_SECRET = re.compile(
    rf'''{SENSITIVE_FIELDS}["']?\s*[=:]\s*(?!{REDACTION_MARKERS})(?P<assignment>'''
    rf'''(?:[rubf]{{1,2}})?(?:(?P<quote>"{{3}}|'{{3}}|`)(?:{ESCAPED_CHARACTER}|(?!(?P=quote))[^\\])*(?P=quote)'''
    rf'''|"(?:{ESCAPED_CHARACTER}|[^"\\\r\n])*"|'(?:{ESCAPED_CHARACTER}|[^'\\\r\n])*')'''
    rf'''|Bearer\s+{BEARER_VALUE}|[^\s,;#]+)'''
    rf'|\bBearer\s+(?P<bearer>{BEARER_VALUE})'
    rf'''|(?P<dsn>{DSN_PREFIX}[^\s"'`]+)''',
    re.I,
)
LINE_TEXT = re.compile(r'[^\r\n\v\f\x1c-\x1e\x85\u2028\u2029]+')


LANGUAGE_EXTENSIONS = frozenset({'.py', '.java', '.js'})
SAFE_EXTENSIONS = LANGUAGE_EXTENSIONS | {
    '.json', '.xml', '.properties', '.sql', '.html', '.css', '.lock', '.toml', '.md', '.txt',
}
BUILD_RECIPES = frozenset({'Dockerfile', 'Dockerfile.build', 'Dockerfile.campaign-runtime'})
SECRET_DIRECTORIES = frozenset({'secret', 'secrets', 'credentials'})
SECRET_STEMS = frozenset({
    'access_token', 'api_key', 'api_keys', 'client_secret', 'client_secrets', 'credential', 'credentials',
    'google_oauth', 'oauth_credentials', 'passwd', 'password', 'passwords', 'private_key', 'refresh_token',
    'secret', 'secrets', 'service_account', 'token', 'tokens',
})


def excluded_source_part(part, *, at_root):
    return part.startswith('.') or part in ('node_modules', '__pycache__') or (at_root and part == 'target')


def source_path_error(path):
    if not isinstance(path, str) or not path or '\\' in path or '\x00' in path:
        return 'unsafe_path'
    parts = path.split('/')
    if any(part in ('', '.', '..') for part in parts):
        return 'unsafe_path'
    if any(excluded_source_part(part, at_root=index == 0) for index, part in enumerate(parts)):
        return 'sensitive_or_unsafe_path'
    parsed = PurePosixPath(path)
    extension = parsed.suffix.lower()
    if extension not in SAFE_EXTENSIONS and parsed.name not in BUILD_RECIPES:
        return 'extension_not_allowed'
    if extension not in LANGUAGE_EXTENSIONS:
        directories = {part.lower() for part in parts[:-1]}
        stem = parsed.stem.lower().replace('-', '_')
        if (directories & SECRET_DIRECTORIES or stem in SECRET_STEMS
                or (extension == '.json' and stem.startswith('client_secret_'))
                or parsed.name.lower() in ('auth.json', 'dump.sql')
                or (parsed.name.lower() == 'key.toml' and 'private' in directories)):
            return 'sensitive_or_unsafe_path'
    return None


def safe_source_path(path):
    return source_path_error(path) is None


def test_file(test_id):
    """Canonical regression ID -> source-relative test file, never a command."""
    if not isinstance(test_id, str) or len(test_id) > 1000:
        return None
    if '::' in test_id:
        path, name = test_id.split('::', 1)
        if (not safe_source_path(path) or not name or any(ord(c) < 32 for c in name) or
            not ((path.startswith('tests/') and path.endswith('.py') and
                  re.fullmatch(r'[A-Za-z_]\w*(?:::[A-Za-z_]\w*)?', name)) or
                 (path.startswith('test/') and path.endswith('.js')))):
            return None
        return path
    if re.fullmatch(r'(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*#[A-Za-z_]\w*', test_id):
        path = 'src/test/java/' + test_id.split('#')[0].replace('.', '/') + '.java'
        return path if safe_source_path(path) else None
    return None


def scrub(value):
    if isinstance(value, str):
        text = ASSIGNMENT.sub(r'\1' + REDACTED, value)
        return DSN.sub(REDACTED_DSN, BEARER.sub('Bearer ' + REDACTED, text))[:100000]
    if isinstance(value, dict):
        counters = {'input_tokens', 'output_tokens', 'cached_input_tokens', 'reasoning_output_tokens'}
        return {str(k): (v if v is None or type(v) is int and v >= 0 else None) if k in counters
                else '[정제됨]' if SENSITIVE.search(str(k)) else scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value[:2000]]
    return value


def scrub_source_text(body):
    """Redact credentials in build source without truncating or moving lines."""
    def redact(match):
        group = match.lastgroup
        prefix = match.string[match.start():match.start(group)]
        marker = REDACTED_DSN if group == 'dsn' else REDACTED
        return prefix + LINE_TEXT.sub(marker, match[group])

    return SOURCE_SECRET.sub(redact, body)


def scrub_source(source):
    """Scrub source bodies while retaining their verified path-keyed metadata."""
    metadata = {'files', 'file_sha256'}
    result = scrub({key: value for key, value in source.items() if key not in metadata})
    if 'files' in source:
        result['files'] = {path: scrub_source_text(body) for path, body in source['files'].items()}
    if 'file_sha256' in source:
        result['file_sha256'] = dict(source['file_sha256'])
    return result


def sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def text_sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def fail(status, code, message='요청을 안전하게 처리할 수 없습니다.'):
    from fastapi import HTTPException

    raise HTTPException(status, detail={'code': code, 'message_ko': message})
