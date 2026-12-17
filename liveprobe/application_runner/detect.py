"""등록 범위의 예외 감지와 최초 표본 보존. dry-run은 읽기도 하지 않는다."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
from .profiles import digest
from .worker import durable_write, redact
from .observations import bounded


_TIMESTAMP = re.compile(r'^\d{4}-\d\d-\d\dT\S+\s*')
_JVM_HEAD = re.compile(r'(?:.*?\s)??(?P<name>(?:[A-Za-z_$][\w$]*\.)*[A-Za-z_$][\w$]*)(?::.*)?')
_JVM_FRAME = re.compile(r'at\s+(?:[\w.$@+/-]+/)?(?P<location>[\w.$]+(?:\.<(?:cl)?init>)?\([^()]+\))(?:\s+~?\[[^\]]*\])?')
_JVM_FRAMEWORK_PREFIXES = ('org.springframework.', 'java.', 'javax.', 'jdk.', 'sun.', 'com.sun.')
_JVM_CHAIN = re.compile(r'\b(?:Caused by|Suppressed):')
_PYTHON_FRAME = re.compile(r'File "[^"]+", line \d+(?:, in [\w.<>]+)?')


def _log_line(line):
    return _TIMESTAMP.sub('', line).strip()


def _jvm_exception_head(line, following):
    head = _JVM_HEAD.fullmatch(line)
    return head and _JVM_FRAME.fullmatch(following) and not _JVM_CHAIN.search(line, 0, head.end('name') + 1)


def exception_sample(text):
    lines=text.splitlines()
    for i,line in enumerate(lines):
        tail='\n'.join(lines[i:i+30])
        trace='Traceback (most recent call last)' in line
        jvm = i + 1 < len(lines) and _jvm_exception_head(_log_line(line), _log_line(lines[i+1]))
        exception=bool(re.search(r'\b[\w.$]*(?:Exception|Error)\b',line))
        stack=bool(re.search(r'(?:File ".+", line \d+|\bat\s+[\w.$]+\(.+?:\d+\))',tail))
        if trace or jvm or ((exception or 'ERROR' in line) and stack):
            # Stop before unrelated access/INFO records so timing noise cannot
            # turn one open exception signature into repeated incident writes.
            block=[]
            for item in lines[i:i+30]:
                plain=re.sub(r'^\d{4}-\d\d-\d\dT[^\s]+\s*','',item)
                if block and re.match(r'(?:INFO\b|WARN\b|\{.*(?:"level"|"event"))',plain):break
                block.append(item)
            return bounded('\n'.join(block))[0]
    return None


_PEM_BEGIN, _PEM_END, _PEM_KEY = '-----BEGIN', '-----END', 'PRIVATE KEY-----'
_PEM_HEADER = 80  # "-----BEGIN ENCRYPTED PRIVATE KEY-----" and the like fit well within this


def _pem_marker(text, marker, start):
    """Next `marker ... PRIVATE KEY-----` header at or after `start`: (begin, end) or None. Linear in the text."""
    while True:
        at = text.find(marker, start)
        if at < 0:
            return None
        close = text.find(_PEM_KEY, at, at + _PEM_HEADER)
        if close >= 0 and '\n' not in text[at:close]:
            return at, close + len(_PEM_KEY)
        start = at + len(marker)


def strip_private_keys(text):
    """Remove every private-key block whole, taking BEGIN/END markers in the order they occur (several on one line
    included); a block without its END marker is removed to the end of the text."""
    out, at = [], 0
    while True:
        begin = _pem_marker(text, _PEM_BEGIN, at)
        if begin is None:
            out.append(text[at:])
            return ''.join(out)
        out.append(text[at:begin[0]])
        out.append('[정제]')
        end = _pem_marker(text, _PEM_END, begin[1])
        if end is None:
            return ''.join(out)
        at = end[1]


def window_samples(text, *, chunk_chars=30000, overlap_lines=30, budget_s=5.0, limit=4):
    """Exception samples from a whole log window with the same parser as the recent tail: private-key blocks are
    removed first, then whole lines (never cut before redaction) are grouped into chunks under `redact`'s cap and
    scanned newest first, overlapping so a trace on a boundary is whole in one chunk, within a time budget.
    Returns [(location key, sample)], distinct by location."""
    import time
    lines = strip_private_keys(text).splitlines()
    spans, start = [], 0
    while start < len(lines):
        end, size = start, 0
        while end < len(lines) and size + len(lines[end]) + 1 <= chunk_chars:
            size += len(lines[end]) + 1
            end += 1
        end = max(end, start + 1)
        spans.append((start, end))
        if end >= len(lines):
            break
        start = max(start + 1, end - overlap_lines)
    deadline = time.monotonic() + budget_s
    found, seen = [], set()
    for start, end in reversed(spans):
        if time.monotonic() > deadline or len(found) >= limit:
            break
        for key, sample in exception_sample_keys('\n'.join(lines[start:end])):
            if key not in seen and len(found) < limit:
                seen.add(key)
                found.append((key, sample))
    return found


def exception_samples(text):
    """Keep a bounded excerpt for each distinct exception location in a Pod log."""
    return [sample for _, sample in exception_sample_keys(text)]


def exception_sample_keys(text, limit=4):
    """(exception location key, bounded excerpt) for each distinct location, at most `limit`."""
    heads = []
    seen = set()
    lines = redact(text).splitlines()
    plain = [_log_line(line) for line in lines]
    for i, core in enumerate(plain):
        if not core or core.startswith(('{', 'at ', 'Caused by:', 'Suppressed:')):
            continue
        following = plain[i+1] if i+1 < len(lines) else ''
        if _jvm_exception_head(core, following):
            # Preserve the frames of this header without including another trace or an unrelated log record.
            end = i+2
            while end < min(i+18, len(lines)) and _JVM_FRAME.fullmatch(plain[end]):
                end += 1
            sample, _ = bounded('\n'.join(lines[i:end]))
            locations = [_JVM_FRAME.fullmatch(frame)['location'] for frame in plain[i+1:end]]
            key = next((frame for frame in locations if not frame.startswith(_JVM_FRAMEWORK_PREFIXES)), locations[0])
        elif re.search(r'Traceback \(most recent call last\)|(?:[\w$.]+(?:Exception|Error))(?=[:\s]|$)', core):
            sample = exception_sample('\n'.join(lines[i:i+18]))
            locations = _PYTHON_FRAME.findall(sample or '')
            key = locations[-1] if locations else core
        else:
            continue
        if sample and key not in seen:
            heads.append((key, sample))
            seen.add(key)
        if len(heads) == limit:
            break
    return heads


def signature(sample):
    clean=re.sub(r'(?m)^\d{4}-\d\d-\d\dT[^\s]+\s*','',sample)
    clean=re.sub(r'0x[0-9a-fA-F]+','<address>',clean)
    clean=re.sub(r'line \d+','line <n>',clean)
    return digest(clean.encode())


class Detector:
    def __init__(self,registry,kube,api,state_root):
        self.registry=registry;self.kube=kube;self.api=api;self.state_root=Path(state_root)

    def watch_once(self, checkpoints: Path, services: list[str], first_since: str) -> None:
        # Catalog environments reflect the control plane's current pause policy.
        # A failed lookup never advances a checkpoint for a service we did not check.
        active = self.api.active_environments()
        for environment in self.registry.catalog['environments']:
            if environment not in active:
                continue
            for service in services:
                if environment != 'dev' and service in self.registry.dev_only:
                    continue
                path = checkpoints / f'{environment}-{service}.json'
                since = json.loads(path.read_text())['since'] if path.exists() else first_since
                start = datetime.now(timezone.utc)
                try:
                    result = self.run(environment, [service], since)
                except (OSError, ValueError) as exc:
                    print(json.dumps({'environment': environment, 'service': service,
                                      'error': type(exc).__name__}), flush=True)
                    continue
                durable_write(path, {'since': (start - timedelta(seconds=3)).isoformat().replace('+00:00', 'Z'),
                                     'checked_at': datetime.now(timezone.utc).isoformat(),
                                     'reported': result['reported']})

    def run(self,environment,services,since,dry_run=False):
        services=sorted(set(services))
        for service in services:self.registry.target({'environment':environment,'service':service})
        if not services:raise ValueError('detection_targets_required')
        if not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z',since):raise ValueError('invalid_log_since')
        datetime.fromisoformat(since.replace('Z','+00:00'))
        if dry_run:return {'ok':True,'dry_run':True,'writes':0,'reported':0,'duplicates':0,'services':services,'environment':environment}
        self.state_root.mkdir(mode=0o700,parents=True,exist_ok=True)
        fd=os.open(self.state_root/'detect.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'a+') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            path=self.state_root/'signatures.json'
            if path.is_symlink():raise ValueError('detection_state_unsafe')
            state=json.loads(path.read_text()) if path.exists() else {}
            reported=duplicates=0
            for service in services:
                for row in self.kube.logs(environment,service,since):
                    # The detector polls from its own checkpoint every few seconds, so the recent tail covers it.
                    sample=exception_sample(row['text'])
                    if sample is None:continue
                    when=row['observed_at']
                    signal={'source':'pod_log','observed_at':when,'sample':sample,'sha256':digest(sample.encode())}
                    key=digest({'environment':environment,'service':service,'signature':signature(sample)})
                    if key in state:
                        duplicates+=1;continue
                    # Before the API write, durably suppress replay after a lost
                    # response. An unknown incident write requires operator lookup.
                    state[key]={'signal':signal,'incident_id':None,'write_outcome':'unknown'}
                    durable_write(path,state)
                    incident=self.api.post('/incidents',{'environment':environment,'service':service,
                        'reason':f'등록 서비스의 Pod 로그에서 애플리케이션 예외를 관측했습니다. 사건 서명 {signature(sample)[:16]}','signal':signal})
                    state[key].update(incident_id=incident.get('id'),write_outcome='written')
                    durable_write(path,state);reported+=1
            return {'ok':True,'dry_run':False,'reported':reported,'duplicates':duplicates}
