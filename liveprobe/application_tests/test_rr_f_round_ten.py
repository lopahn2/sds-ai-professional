"""Cover round-ten restore inputs and late JVM logs at their public boundaries."""

from pathlib import Path

import pytest

from liveprobe.application_runner.executor import Executor
from liveprobe.application_runner.profiles import Registry, digest
from test_core_analysis import SyntheticTransport
from test_core_support import HUMAN, PREFIX
from test_rr_f_investigation import TeamTransport, calls, harness, source_with_order_java
from test_rr_f_round_two import answer, approve, post, qa_release, release_api, restore


@pytest.mark.parametrize('url, marker', [
    ('https://backup.invalid/order?versionId=17&X-Amz-Signature=fixture-signed-url', 'fixture-signed-url'),
    ('https://backup.invalid/order?%73ig=fixture-sig', 'fixture-sig'),
    ('https://backup.invalid/order?token=fixture-query-token', 'fixture-query-token'),
    ('https://fixture-url-user@backup.invalid/order', 'fixture-url-user'),
], ids=['presigned', 'encoded-sig', 'token', 'userinfo'])
def test_public_restore_check_and_answer_redact_url_components(release_api, url, marker):
    h, control, claim, report = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    path = f'{PREFIX}/incidents/{incident}'
    question = h.detail(incident)['data']['application_question']
    unsafe_note = f'복원 시험 기록을 확인했습니다. ({url})'

    # The same URL is disallowed as the reference, where redaction would change the identity.
    rejected = approve(h, incident, status=422, restore_evidence=restore(h, incident, backup_ref=url))
    assert rejected['code'] == 'restore_evidence_invalid' and marker not in str(rejected)
    assert claim('cluster', 'deploy') is None and claim('cluster', 'collect') is None

    worker = h.app.state.worker
    provider = worker.provider = SyntheticTransport()
    expected_url = ('https://[정제]@backup.invalid/order' if '@' in url
                    else 'https://backup.invalid/order?[정제]')
    expected_note = f'복원 시험 기록을 확인했습니다. ({expected_url})'
    accepted = post(h.client, path + '/supplements', answer(question, note_ko=unsafe_note))
    assert accepted['supplement']['note_ko'] == expected_note and accepted['supplement']['applied_round'] == 2
    for suffix in ('', '/release', '?view=stage', '/events'):
        response = h.client.get(path + suffix, headers=HUMAN)
        assert response.status_code == 200 and marker not in response.text
    with control.store.read() as session:
        row = control.get(session, incident)
        assert row.document['data']['rounds'][0]['release'].get('approval') is None
        assert marker not in str(row.document)
    report('cluster', claim('cluster', 'collect'), h.collect())
    report('source', claim('source', 'source'), h.source())
    assert worker.run_once() and provider.calls
    assert all(expected_note in call['prompt'] and marker not in call['prompt'] for call in provider.calls)


def test_public_question_answer_uses_shared_redactor_before_the_model():
    provider = SyntheticTransport(citations=False)
    with harness(provider) as (h, control, worker):
        incident = h.seed_source()
        assert worker.run_once()
        question = h.detail(incident)['data']['application_question']
        path = f'{PREFIX}/incidents/{incident}'
        marker = 'Zml4dHVyZS1vbmx5'
        note = f'복원 시험 기록 Basic {marker} 확인했습니다.'
        redacted = '복원 시험 기록 Basic [REDACTED] 확인했습니다.'
        result = post(h.client, path + '/supplements', answer(question, note_ko=note))
        assert result['supplement']['note_ko'] == redacted
        with control.store.read() as session:
            assert marker not in str(control.get(session, incident).document)
        assert marker not in str(h.detail(incident))

        provider.calls.clear()
        provider.citations = True
        assert h.report(h.claim(['collect']), h.collect()).status_code == 200
        assert h.report(h.claim(['source']), h.source()).status_code == 200
        assert worker.run_once() and provider.calls
        assert all(redacted in call['prompt'] and marker not in call['prompt'] for call in provider.calls)


def test_real_collector_keeps_late_suffixless_jvm_location_for_specialist(tmp_path, monkeypatch):
    first = (
        'java.lang.IllegalStateException: order failed\n'
        '\tat inventory.Order.receipt(Order.java:4) ~[!/:0.1.0]\n'
    )
    late = (
        'AppFaultRuntime$WorkerPoolExhausted: worker capacity exhausted\n'
        '\tat inventory.Order.reserve(Order.java:3) ~[!/:0.1.0]\n'
        'Caused by: inventory.Overloaded: capacity exhausted\n'
        '\tat inventory.Order.deadline(Order.java:5)\n'
    )
    pod_log = first + 'INFO completed unrelated request\n' * 80 + late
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
        assert 'WorkerPoolExhausted' not in collection['logs'][0]['text']
        first_log = next(row for row in collection['evidence'] if row['source'] == 'pod_log')
        monkeypatch.setattr('test_core_analysis.CITATIONS', [
            {'ref': first_log['id'], 'quote': first.splitlines()[0]},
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
        stage = h.client.get(f'{PREFIX}/incidents/{incident}?view=stage', headers=HUMAN)
        assert stage.status_code == 200
        assert stage.json()['data']['exception_frames'] == [
            {'type': 'AppFaultRuntime$WorkerPoolExhausted', 'frame': 'inventory.Order.reserve(Order.java:3)'},
            {'type': 'java.lang.IllegalStateException', 'frame': 'inventory.Order.receipt(Order.java:4)'},
        ]
