"""One bounded read-only inquiry while retaining the exact deployed source and original case evidence."""
from datetime import datetime, timezone
import json
import re
from sqlalchemy import select

from .qa_release import open_application_question
from .safety import scrub, sha
from .storage import Incident, Job

PURPOSE = 'review_evidence'
EXHAUSTED = 'additional_observation_exhausted'
SOURCE_BATCH_LIMIT = 4
SOURCE_ATTEMPT_LIMIT = 24
_SOURCE_TIME = r'(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)(?:[.,](\d+))?(Z|[+-]\d\d:\d\d)'
_LOG_TIME = re.compile(r'^\[?(' + _SOURCE_TIME + r')\]?\s+')
_LOG_SOURCE = re.compile(r'^Log source: pod=[\w.-]+ container=[\w.-]+ attempt=([0-9a-f]{64})\n')
_PREVIOUS_CONTAINER = re.compile(r'^Previous terminated container: pod=[\w.-]+ container=[\w.-]+ finished_at=\S+\n')
_FAULT = re.compile(r'\b(?:error|\w+Exception|traceback)\b', re.I)


def read_source(control, session, incident, requests, role):
    """Resolve a model request to reads of the attempt's already verified snapshot."""
    from ..source_investigation import read_file
    data = incident.document['data']
    source, lease = data['source_snapshot'], data['analysis_lease']
    receipts = lease['source_reads']
    settings = control.settings
    if not 1 <= len(requests) <= settings.source_batch_limit:
        raise ValueError('source_read_request_invalid')
    if len(receipts) + len(requests) > settings.source_attempt_limit:
        raise ValueError('source_read_budget_exhausted')
    reads = []
    seen = {item['ref'] for item in receipts}
    for request in requests:
        read = read_file(source, request['path'], request['start_line'], request['end_line'],
                         line_limit=settings.source_read_line_limit, char_limit=settings.source_read_char_limit)
        ref = f"source:{read['path']}:{read['start_line']}-{read['end_line']}"
        if ref in seen:
            raise ValueError('source_read_already_supplied')
        seen.add(ref)
        reads.append({**read, 'ref': ref})
    new_receipts = [{key: value for key, value in read.items() if key != 'excerpt'} for read in reads]
    control.data(incident, 'analysis_lease', {**lease, 'source_reads': [*receipts, *new_receipts]})
    for receipt in new_receipts:
        control.event(session, incident, 'source_read', {**receipt, 'phase': 'read_file', 'role': role,
                      'round': lease['round']})
    return reads


def queue(control, session, incident):
    data = incident.document['data']
    if data.get('evidence_inquiry') or data.get('release') or data.get('patch_revisions'):
        return False
    lease = data.get('analysis_lease') or {}
    deadline = lease.get('inquiry_until', lease.get('until', 0))
    if deadline <= control.clock():
        return False
    review = ((data.get('analysis') or {}).get('roles') or [{}])[-1]
    result = review.get('result') or {}
    question = next((str(s) for s in result.get('unresolved') or [] if isinstance(s, str) and s.strip()), None)
    if not question:
        question = '같은 배포 버전의 새 로그나 이벤트에서 현재 원인 후보를 구별할 수 있습니까?'
    question = str(scrub(question))[:500]
    review_data = {'call_id': review.get('call_id'), 'role': review.get('role'), 'question': question,
                   'deadline': deadline, 'state': 'waiting'}
    control.data(incident, 'evidence_inquiry', review_data)
    control.transition(session, incident, 'collecting', {'reason_ko': '원인을 구별할 추가 관측을 기다립니다.'})
    # Evidence is gathered only for the case and dependencies allowed by its catalog.
    since = datetime.fromtimestamp(control.clock() - 900, timezone.utc).isoformat().replace('+00:00', 'Z')
    job = control.enqueue(session, incident, 'collect', {'purpose': PURPOSE,
        'environment': incident.document['environment'], 'service': incident.document['service'],
        'since': since, 'catalog_sha256': control.catalog.sha256})
    control.data(incident, 'evidence_inquiry', {**review_data, 'job_id': job.id})
    control.event(session, incident, 'investigation_started',
        {'job_id': job.id, 'role': review.get('role'), 'request_ko': question, 'call_id': review.get('call_id')})
    return True


def expire(control, session):
    rows = session.scalars(select(Incident).where(Incident.state == 'collecting',
        Incident.document['data']['evidence_inquiry']['deadline'].as_float() <= control.clock()))
    for incident in rows:
        if control.environment_paused(incident.document.get('environment')):
            continue
        inquiry = incident.document['data']['evidence_inquiry']
        job = session.get(Job, inquiry.get('job_id'))
        if job and job.status in ('leased', 'queued'):
            job.status = 'cancelled'
        finish(control, session, incident, inquiry, [], '추가 수집 기한 안에 새 근거가 도착하지 않았습니다.')


def finish(control, session, incident, inquiry, refs, message):
    control.data(incident, 'evidence_inquiry', {**inquiry, 'evidence_refs': refs, 'result_ko': message,
                 'state': 'reviewing' if refs else 'exhausted'})
    control.event(session, incident, 'investigation_finished', {'job_id': inquiry['job_id'],
        'call_id': inquiry.get('call_id'), 'reason_ko': message, 'evidence_refs': refs})
    if refs:
        control.transition(session, incident, 'analysis_queued')
    else:
        open_application_question(control, session, incident, EXHAUSTED)


def close_review(control, session, incident, outcome, code=None):
    inquiry = (incident.document.get('data') or {}).get('evidence_inquiry') or {}
    if inquiry.get('state') != 'reviewing':
        return
    result = {'state': 'reviewed', 'review_outcome': outcome, 'review_finished_at': control.clock()}
    if code:
        result['review_code'] = code
    control.data(incident, 'evidence_inquiry', {**inquiry, **result})
    control.event(session, incident, 'investigation_reviewed', {
        'job_id': inquiry.get('job_id'), 'call_id': inquiry.get('call_id'),
        'evidence_refs': inquiry.get('evidence_refs', []), 'status': outcome, 'code': code,
    })


def fact_key(row):
    text = row['text']
    # A watch resourceVersion, a clock tick or a different evidence-row ID cannot buy a new model round.
    if row.get('source') in ('deployment', 'rollout'):
        try:
            item = json.loads(text)
        except (TypeError, ValueError):
            item = None
        if isinstance(item, dict):
            item.pop('resource_version', None)
            for condition in item.get('conditions') or []:
                if isinstance(condition, dict):
                    condition.pop('lastTransitionTime', None)
            text = item
    elif row.get('source') == 'k8s_event':
        event = event_body(text)
        if event:
            text = {k: v for k, v in event.items() if k not in ('count', 'lastTimestamp', 'eventTime', 'series')}
    elif row.get('source') == 'pod_log':
        scope, body = log_source(text)
        text = [scope, '\n'.join(_LOG_TIME.sub('', line) for line in body.splitlines())]
    return sha([row.get('environment'), row.get('service'), row.get('source'), text])


def log_source(text):
    body = _PREVIOUS_CONTAINER.sub('', text)
    source = _LOG_SOURCE.match(body)
    if source:
        return source[1], body[source.end():]
    return None, body


def event_body(text):
    try:
        event = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return event if isinstance(event, dict) else {}


def source_timestamp(value):
    """Keep source precision, including nanoseconds, separately from the UTC second."""
    match = re.fullmatch(_SOURCE_TIME, value) if isinstance(value, str) else None
    if not match:
        return None
    second, fraction, offset = match.groups()
    try:
        second = datetime.fromisoformat(second + offset.replace('Z', '+00:00')).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return second, fraction or ''


def provably_after(stamp, boundary):
    if stamp is None or boundary is None:
        return False
    second, fraction = stamp
    ready_second, ready_fraction = boundary
    if second != ready_second:
        return second > ready_second
    # A shorter readiness timestamp can have hidden digits. Only compare its recorded precision.
    precision = len(ready_fraction)
    return fraction[:precision].ljust(precision, '0') > ready_fraction


def fault_observation(row):
    """Return whether this row has a fault and the occurrence times visible in its source."""
    text = row['text']
    if row['source'] == 'k8s_event':
        event = event_body(text)
        if event.get('type') != 'Warning':
            return False, []
        stamps = [source_timestamp(event.get(k)) for k in ('lastTimestamp', 'eventTime', 'firstTimestamp')]
        series = event.get('series')
        if isinstance(series, dict):
            stamps.append(source_timestamp(series.get('lastObservedTime')))
        return True, stamps
    _, body = log_source(text)
    lines = body.splitlines()
    if row.get('quality') == 'truncated' and not body.endswith(('\n', '\r')):
        lines = lines[:-1]
    faults = []
    for line in lines:
        match = _LOG_TIME.match(line)
        if _FAULT.search(line[match.end():] if match else line):
            faults.append(source_timestamp(match[1]) if match else None)
    return bool(faults), faults


def accept(control, session, incident, job, target, logs, evidence, observed_at):
    data = incident.document['data']
    inquiry = data['evidence_inquiry']
    if inquiry.get('job_id') != job.id or inquiry.get('state') != 'waiting':
        return
    old = data['collection']
    if (inquiry['deadline'] <= control.clock() or
            any(target.get(k) != old['target'].get(k) for k in ('uid', 'image', 'template_sha256', 'container'))):
        finish(control, session, incident, inquiry, [], '수집 기한 또는 배포 버전이 달라 추가 근거를 연결할 수 없습니다.')
        return
    def observation_key(row, key):
        return sha([key, row['text'], row.get('quality')])

    facts = {fact_key(row) for row in old['evidence']}
    known = {observation_key(row, fact_key(row)): row for row in old['evidence'] if row.get('id')}
    delta, new_rows, latest_refs = [], [], []
    for row in evidence:
        key = fact_key(row)
        observation = observation_key(row, key)
        item = known.get(observation)
        if item is None:
            item = {**row, 'id': 'followup:' + observation}
            known[observation] = item
            new_rows.append(item)
        latest_refs.append(item['id'])
        if key not in facts:
            facts.add(key)
            delta.append(item['id'])

    # The latest window includes unchanged rows. Changed source text gets its own exact citation.
    previous_logs = {fact_key({**r, 'source': 'pod_log'}) for r in old['logs']}
    control.data(incident, 'collection', {**old, 'evidence': [*old['evidence'], *new_rows],
        'logs': [*old['logs'], *(r for r in logs if fact_key({**r, 'source': 'pod_log'}) not in previous_logs)],
        'followup_observed_at': observed_at, 'followup_evidence_refs': list(dict.fromkeys(latest_refs))})
    if not delta:
        finish(control, session, incident, inquiry, [], '동일한 배포에서 새 원인을 구별할 자료를 찾지 못했습니다.')
        return
    finish(control, session, incident, inquiry, delta, '새 관측을 분석·반론·독립 검증에 전달했습니다.')
