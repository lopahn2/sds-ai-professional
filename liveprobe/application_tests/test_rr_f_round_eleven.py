"""Verify structural URL redaction and late JVM traces at their public boundaries."""

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.config import get_settings
from app.unified_api import unified_router
from liveprobe.application_runner.detect import exception_sample
from liveprobe.application_runner.executor import Executor
from liveprobe.application_runner.profiles import Registry, digest
from test_core_analysis import SyntheticTransport
from test_core_support import HUMAN, PREFIX
from test_rr_f_investigation import TeamTransport, calls, harness, source_with_order_java
from test_rr_f_round_two import answer, approve, post, qa_release, release_api, restore


URL_NOTE = (
    '복원 시험 기록 '
    '(https://backup.invalid/order?authKey=fixture-auth#fixture-fragment) '
    'https://fixture-user:fixture-password@backup.invalid/order?X-Amz-Signature=fixture-signed '
    "https://backup.invalid/order?unfamiliar='fixture-unknown' "
    'https://backup.invalid/order/verified%20record 확인했습니다.'
)
SAFE_NOTE = (
    '복원 시험 기록 '
    '(https://backup.invalid/order?[정제]#[정제]) '
    'https://[정제]@backup.invalid/order?[정제] '
    'https://backup.invalid/order?[정제] '
    'https://backup.invalid/order/verified%20record 확인했습니다.'
)
MARKERS = ('fixture-auth', 'fixture-fragment', 'fixture-user', 'fixture-password', 'fixture-signed', 'fixture-unknown')


def assert_no_markers(value, markers=MARKERS):
    assert all(marker not in str(value) for marker in markers)


def assert_reads_clean(h, incident, markers=MARKERS):
    for suffix in ('', '/release', '?view=stage', '/events'):
        response = h.client.get(f'{PREFIX}/incidents/{incident}{suffix}', headers=HUMAN)
        assert response.status_code == 200
        assert_no_markers(response.text, markers)


@pytest.mark.parametrize('tamper', [False, True], ids=['matching-plan', 'changed-plan'])
def test_public_restore_check_stores_only_redacted_url_components(release_api, tamper):
    h, control, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    evidence = restore(h, incident, restore_check_ko=URL_NOTE)
    saved = {**evidence, 'restore_check_ko': SAFE_NOTE}
    approved = approve(h, incident, restore_evidence=evidence)
    assert approved['state'] == 'prd_deploy_queued'
    assert approved['approval']['restore_evidence'] == saved
    assert_no_markers(approved)
    assert h.detail(incident)['data']['release']['approval']['restore_evidence'] == saved
    assert_reads_clean(h, incident)
    with control.store.read() as session:
        document = control.get(session, incident).document
        assert document['data']['release']['approval']['restore_evidence'] == saved
        assert_no_markers(document)
    if tamper:
        with control.store.transaction() as session:
            row = control.get(session, incident)
            release = deepcopy(row.document['data']['release'])
            release['approval']['restore_evidence']['plan_sha256'] = '1' * 64
            control.data(row, 'release', release)
        assert claim('cluster', 'deploy') is None
    else:
        assert claim('cluster', 'deploy')['incident_id'] == incident


@pytest.mark.parametrize('ref', [
    'https://backup.invalid/order?authKey=fixture-reference',
    'https://backup.invalid/order?versionId=fixture-reference',
    'https://backup.invalid/order#fixture-reference',
    'https://fixture-reference@backup.invalid/order',
    'https://backup.invalid/order?',
    'https://backup.invalid/order#',
], ids=['auth-key', 'version-query', 'fragment', 'userinfo', 'empty-query', 'empty-fragment'])
def test_public_approval_rejects_backup_reference_components(release_api, ref):
    h, control, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    result = approve(h, incident, status=422, restore_evidence=restore(h, incident, backup_ref=ref))
    assert result['code'] == 'restore_evidence_invalid'
    assert_no_markers(result, ('fixture-reference',))
    with control.store.read() as session:
        document = control.get(session, incident).document
        assert document['data']['release'].get('approval') is None
        assert_no_markers(document, ('fixture-reference',))
    assert_reads_clean(h, incident, ('fixture-reference',))
    assert claim('cluster', 'deploy') is None


@pytest.mark.parametrize('kind', ['answer', 'revise'])
def test_public_supplement_keeps_redacted_notes_in_storage_and_model(kind, monkeypatch):
    provider = SyntheticTransport(citations=False)
    with harness(provider) as (h, control, worker):
        incident = h.seed_source()
        assert worker.run_once()
        detail = h.detail(incident)
        if kind == 'answer':
            body = answer(detail['data']['application_question'], note_ko=URL_NOTE)
            result = post(h.client, f'{PREFIX}/incidents/{incident}/supplements', body)
        else:
            body = {'kind': kind, 'request_id': 'revise-round-one', 'note_ko': URL_NOTE}
            # Use the unified supplement route as the linked code-action card does.
            monkeypatch.delenv('LIVEPROBE_LOCAL_READ_KEY_FILE', raising=False)
            backend = SimpleNamespace(application=h.app, control=control, linked_document=lambda _: detail)
            server = FastAPI()
            server.dependency_overrides[get_settings] = lambda: SimpleNamespace(allowed_hosts=['testserver'])
            server.include_router(unified_router({'unified': backend}))
            with TestClient(server, headers={'X-LiveProbe-Client': 'dashboard'}) as client:
                result = post(client, '/api/incidents/17/code-action/supplements', body)
        assert result['supplement']['note_ko'] == SAFE_NOTE
        assert result['supplement']['applied_round'] == 2
        assert_no_markers(result)
        assert_reads_clean(h, incident)
        with control.store.read() as session:
            document = control.get(session, incident).document
            data = document['data']
            assert data['operator_notes'][-1]['note_ko'] == SAFE_NOTE
            assert data['round_request']['note_ko'] == SAFE_NOTE
            assert_no_markers(document)

        provider.calls.clear()
        provider.citations = True
        assert h.report(h.claim(['collect']), h.collect()).status_code == 200
        assert h.report(h.claim(['source']), h.source()).status_code == 200
        assert worker.run_once() and provider.calls
        for call in provider.calls:
            assert SAFE_NOTE in call['prompt']
            assert_no_markers(call['prompt'])


def test_public_qa_rerun_stores_the_same_redacted_supplement_note(release_api):
    h, control, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    with control.store.transaction() as session:
        control.transition(session, control.get(session, incident), 'qa_failed')
    body = {'kind': 'rerun_qa', 'request_id': 'rerun-round-one', 'note_ko': URL_NOTE}
    result = post(h.client, f'{PREFIX}/incidents/{incident}/supplements', body)
    assert result['supplement']['note_ko'] == SAFE_NOTE
    assert result['supplement']['applied_as'] == 'qa_rerun'
    assert_no_markers(result)
    assert_reads_clean(h, incident)
    with control.store.read() as session:
        assert_no_markers(control.get(session, incident).document)
    assert claim('qa', 'qa')['incident_id'] == incident


def test_model_redacts_operator_notes_from_prior_versions():
    provider = SyntheticTransport()
    with harness(provider) as (h, control, worker):
        incident = h.seed_source()
        encoded = 'https%3A%2F%2Fbackup.invalid%2Forder%3Funknown%3Dfixture-encoded'
        with control.store.transaction() as session:
            row = control.get(session, incident)
            control.data(row, 'operator_notes', [{'note_ko': URL_NOTE}])
            control.data(row, 'round_request', {'round': 1, 'reason': 'operator_supplement',
                                                'note_ko': f'기록 {encoded}'})
        assert worker.run_once() and provider.calls
        for call in provider.calls:
            assert SAFE_NOTE in call['prompt']
            assert '기록 https://backup.invalid/order?[정제]' in call['prompt']
            assert_no_markers(call['prompt'], (*MARKERS, 'fixture-encoded'))


@pytest.mark.parametrize('header, exception_type, method', [
    ('inventory.WorkerFault', 'inventory.WorkerFault', 'reserve'),
    ('inventory.Outer$Inner', 'inventory.Outer$Inner', 'reserve'),
    ('inventory.WorkerFault: capacity exhausted', 'inventory.WorkerFault', '<init>'),
    ('inventory.WorkerFault: capacity exhausted', 'inventory.WorkerFault', '<clinit>'),
], ids=['message-less-class', 'message-less-inner-class', 'constructor', 'class-initializer'])
def test_collection_keeps_late_jvm_headers_and_initializers_for_specialist(
    header, exception_type, method, tmp_path, monkeypatch,
):
    first_header = 'java.lang.IllegalStateException: order failed'
    first = first_header + '\n\tat inventory.Order.receipt(Order.java:4)\n'
    late_frame = f'inventory.Order.{method}(Order.java:3)'
    late = f'{header}\n\tat {late_frame} ~[!/:0.1.0]\n'
    signed_header = header + ' https://backup.invalid/order?X-Amz-Signature=fixture-late-url'
    repeats = "".join(first.replace('order failed', f'order failed {i}') for i in range(5))
    # Message-less headers must still be parsed when the earlier location fills the excerpt budget.
    late_log = late.replace(header, signed_header) if ': ' in header else late
    pod_log = repeats + 'INFO completed unrelated request\n' * 80 + late_log
    timestamp = '2030-03-17T17:46:40Z'
    monkeypatch.setattr('liveprobe.application_runner.observations.utc_now', lambda: timestamp)

    class PodTransport:
        def read(self, environment, service):
            return {'metadata': {'uid': service, 'resourceVersion': '10'},
                    'spec': {'template': {'spec': {'containers': [{'name': service, 'image': registry.images[service]}]}}}}

        def logs(self, environment, service, since, *, deployment, window=False):
            return [{'text': pod_log, 'observed_at': timestamp}] if service == 'order' else []

    root = Path(__file__).resolve().parents[2]
    registry = Registry(root)
    profiles = root / 'deploy/samsung/application-profiles.json'
    catalog = root / 'deploy/samsung/system-catalog.json'
    executor = Executor(registry, PodTransport(), object(), tmp_path, {})
    provider = TeamTransport(['analyst', 'verifier'])
    with harness(provider, profiles_file=str(profiles), catalog_file=str(catalog)) as (h, _, worker):
        worker.control.catalog.profiles['order']['java_package_prefixes'] = ['inventory.']
        incident = h.create()
        job = h.claim(['collect'])
        collection = executor.collect(job['payload'])
        assert late_frame not in collection['logs'][0]['text']
        assert 'fixture-late-url' not in json.dumps(collection)
        logs = [row for row in collection['evidence'] if row['source'] == 'pod_log']
        monkeypatch.setattr('test_core_analysis.CITATIONS', [
            {'ref': logs[0]['id'], 'quote': first_header},
            {'ref': 'source:src/main/java/inventory/Order.java', 'quote': 'void receipt() {}'},
        ])
        assert h.report(job, collection).status_code == 200
        source = source_with_order_java(h)
        profile = registry.profiles['order']
        source['source_snapshot'].update(base_image=registry.images['order'], profile_id=profile['id'],
                                         affected_services=profile['affected_services'])
        pinned = source['source_snapshot']
        pinned['id'] = digest({key: value for key, value in pinned.items() if key != 'id'})
        assert h.report(h.claim(['source']), source).json()['state'] == 'analysis_queued'
        assert worker.run_once()
        assert 'specialist' in calls(provider), h.detail(incident)['error']
        assert any(late_frame in row['text'] for row in logs)
        stage = h.client.get(f'{PREFIX}/incidents/{incident}?view=stage', headers=HUMAN)
        assert stage.status_code == 200
        assert stage.json()['data']['exception_frames'] == [
            {'type': exception_type, 'frame': late_frame},
            {'type': 'java.lang.IllegalStateException', 'frame': 'inventory.Order.receipt(Order.java:4)'},
        ]
    assert exception_sample(late) == late.rstrip()
