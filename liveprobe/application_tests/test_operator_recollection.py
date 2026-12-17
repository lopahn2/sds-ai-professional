import copy
import json

import pytest

from test_core_analysis import SyntheticTransport
from test_core_support import Harness, PREFIX, HUMAN, digest


@pytest.fixture
def case():
    h = Harness(SyntheticTransport())
    try:
        yield h
    finally:
        h.close()


def request_collection(h):
    sample = 'original request returned 500'
    signal = {'observed_at': '2020-02-03T10:20:30Z', 'sample': sample,
              'sha256': digest(sample), 'source': 'pod_log'}
    created = h.client.post(PREFIX + '/incidents', headers=HUMAN, json={
        'environment': 'dev', 'service': 'order', 'reason': '주문 조회 실패', 'signal': signal})
    assert created.status_code == 201
    incident = created.json()['id']
    assert h.report(h.claim(['collect']), h.collect()).status_code == 200
    assert h.report(h.claim(['source']), h.source()).status_code == 200
    assert h.app.state.worker.run_once()
    assert h.detail(incident)['state'] == 'test_build_queued'
    prior = h.detail(incident)['data']['collection']
    payload = {'request_id': 'recollect-one', 'note_ko': '현재 버전의 근거를 다시 수집합니다.', 'kind': 'revise'}
    response = h.client.post(PREFIX + '/incidents/' + incident + '/supplements', headers=HUMAN, json=payload)
    assert response.status_code == 200 and response.json()['state'] == 'collecting'
    job = h.claim(['collect'])
    quiet = h.collect()
    quiet['logs'] = []
    quiet['evidence'][0].update(source='deployment', text='Deployment ready replicas 1/1')
    return incident, job, quiet, prior


def test_quiet_recollection_preserves_historical_evidence_and_pins_current_source(case):
    h = case
    incident, job, result, previous = request_collection(h)
    assert h.report(job, result).status_code == 200
    assert h.report(job, result).status_code == 200
    saved = h.detail(incident)
    assert saved['state'] == 'source_pinning'
    collection = saved['data']['collection']
    assert collection['log_window'] == {'since': job['payload']['since'], 'log_batches': 0}
    assert not collection['logs']
    assert saved['data']['collection_history'] == [previous]
    source = h.claim(['source'])
    assert source['payload']['target'] == result['target']
    assert h.report(source, h.source()).status_code == 200
    assert h.claim(['source']) is None
    document = h.detail(incident)
    grounded = h.app.state.worker._evidence(document)
    assert grounded['E1-order'] == 'Deployment ready replicas 1/1'
    assert grounded['original:signal'] == 'original request returned 500'
    original = h.app.state.worker._original_signal(document)
    assert original['observed_at'].startswith('2020-02-03')
    changed = copy.deepcopy(document)
    changed['data']['signal']['sample'] = 'tampered'
    assert 'original:signal' not in h.app.state.worker._evidence(changed)


@pytest.mark.parametrize('mutation,reason', [
    ('missing_logs', 'collect_evidence_missing'), ('missing_evidence', 'collect_evidence_missing'),
    ('other_environment', 'collect_evidence_scope_invalid'), ('unanchored', 'collect_evidence_missing'),
])
def test_incomplete_or_unbound_quiet_report_does_not_queue_source(case, mutation, reason):
    h = case
    incident, job, report, previous = request_collection(h)
    if mutation == 'missing_logs':
        del report['logs']
    if mutation == 'missing_evidence':
        report['evidence'] = []
    if mutation == 'other_environment':
        report['evidence'][0]['environment'] = 'prd'
    if mutation == 'unanchored':
        report['evidence'][0]['source'] = 'pod_log'
    assert h.report(job, report).status_code == 200
    document = h.detail(incident)
    assert document['state'] == 'handoff'
    assert document['error']['code'] == reason
    assert document['data']['collection'] == previous
    assert h.claim(['source']) is None


def test_initial_quiet_collection_reaches_analysis_with_observations_and_empty_window(case):
    h = case
    incident = h.create()
    job = h.claim(['collect'])
    result = h.collect()
    result['logs'] = []
    result['evidence'] = [
        {**result['evidence'][0], 'source': 'deployment'},
        {**result['evidence'][0], 'id': 'E2-order', 'source': 'rollout', 'text': 'Rollout complete'},
        {**result['evidence'][0], 'id': 'E3-order', 'source': 'k8s_event', 'text': 'Pod scheduled'},
    ]
    assert h.report(job, result).status_code == 200
    document = h.detail(incident)
    assert document['state'] == 'source_pinning'
    expected_window = {'since': job['payload']['since'], 'log_batches': 0,
                       'observed_at': result['observed_at'], 'status': 'empty'}
    assert document['data']['collection']['log_window'] == expected_window
    assert document['data']['collection']['evidence'] == result['evidence']
    source = h.claim(['source'])
    assert source['payload']['target'] == result['target']
    assert h.report(source, h.source()).status_code == 200
    provider = h.app.state.worker.provider
    assert isinstance(provider, SyntheticTransport) and provider.calls == []
    assert h.app.state.worker.run_once()
    assert provider.calls and provider.calls[0]['role'] == 'classifier'
    prompt = provider.calls[0]['prompt'].split('\nRole: classifier\n', 1)[1]
    context, _ = json.JSONDecoder().raw_decode(prompt)
    assert context['collection']['evidence'] == result['evidence']
    assert context['collection']['logs'] == []
    assert context['collection']['log_window'] == expected_window
    assert 'No Pod log lines were observed' in context['citation_guide']


def test_initial_collection_without_evidence_opens_operator_question(case):
    h = case
    incident = h.create()
    job = h.claim(['collect'])
    result = h.collect()
    result.update(logs=[], evidence=[])
    assert h.report(job, result).status_code == 200
    document = h.detail(incident)
    assert document['state'] == 'awaiting_operator'
    question = document['data']['application_question']
    assert question['state'] == 'open' and question['code'] == 'collect_evidence_missing'
    assert all(term in question['question_ko'] for term in ('Pod 로그', 'Kubernetes 관측', '재현 조건'))
    assert question['log_window'] == {'since': job['payload']['since'], 'log_batches': 0,
                                      'observed_at': result['observed_at'], 'status': 'empty'}
    assert h.detail(incident)['data']['application_question'] == question
    assert all(stage['state'] != 'handoff' for stage in document['stages'])
    assert h.claim(['source']) is None
    assert h.app.state.worker.provider.calls == []
    binding = {key: question[key] for key in ('question_id', 'round', 'release_id', 'plan_sha256')}
    answer = h.client.post(f'{PREFIX}/incidents/{incident}/supplements', headers=HUMAN,
        json={**binding, 'kind': 'answer', 'request_id': 'quiet-window-answer', 'note_ko': '주문 재현 조건을 확인했습니다.'})
    assert answer.status_code == 200 and answer.json()['state'] == 'collecting'
    recollect = h.claim(['collect'])
    evidence = {**h.collect()['evidence'][0], 'source': 'k8s_event', 'text': 'Pod scheduled'}
    assert h.report(recollect, dict(result, evidence=[evidence])).json()['state'] == 'source_pinning'


def test_existing_collect_handoff_can_be_retried_by_operator_without_erasing_it(case):
    h = case
    incident, job, quiet, previous = request_collection(h)
    incomplete = dict(quiet, evidence=[])
    assert h.report(job, incomplete).json()['state'] == 'handoff'
    detail_path = PREFIX + '/incidents/' + incident
    body = {'request_id': 'retry-after-handoff', 'kind': 'revise', 'note_ko': '현재 배포 관측을 다시 대조합니다.'}
    for _ in range(2):
        response = h.client.post(detail_path + '/supplements', headers=HUMAN, json=body)
        assert response.json()['supplement']['applied_round'] == 3
    retry = h.claim(['collect'])
    assert retry['id'] != job['id']
    assert h.claim(['collect']) is None
    assert h.report(retry, quiet).json()['state'] == 'source_pinning'
    saved = h.detail(incident)
    assert saved['data']['collection_history'] == [previous]
    assert [stage['details'].get('code') for stage in saved['stages'] if stage['state'] == 'handoff'] == ['collect_evidence_missing']
    assert not h.claim(['deploy'])


def test_original_request_attribution_uses_historical_collection_after_quiet_window():
    from app.application.current_version import original_check
    from app.application.qa_release import original_operation

    raw = '{"service":"catalog","environment":"dev","event":"http_access","method":"GET","uri":"/api/products","status":500}'
    older = {'logs': [{'service': 'catalog', 'environment': 'dev', 'text': raw}]}
    data = {'collection_history': [older], 'collection': {'logs': [], 'evidence': []}}
    document = {'data': data, 'service': 'catalog', 'environment': 'dev'}
    profile = {'verification': {'path': '/api/products', 'kind': 'catalog'}}
    op, error = original_check(document, profile)
    assert error is None and op['source'] == 'collection_history[0].logs'
    assert original_operation(document, profile)['source'] == op['source']
    newer = dict(document, environment='prd')
    assert original_check(newer, profile)[0] is None
    assert original_operation(newer, profile) is None
