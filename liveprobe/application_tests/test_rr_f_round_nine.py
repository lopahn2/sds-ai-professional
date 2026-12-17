"""Exercise round-nine restore evidence and JVM routing through Application entry points."""

from types import SimpleNamespace

import pytest

from app.application.qa_release import prd_restore_evidence
from app.application.storage import Job
from app.environments import RELEASE_PROTOCOL
import test_core_release as core_release
from test_core_support import HUMAN, PREFIX
from test_rr_f_investigation import TeamTransport, calls, harness, source_with_order_java
from test_rr_f_round_two import answer, approve, post, qa_release, release_api, restore


@pytest.mark.parametrize('field, value, marker', [
    ('backup_ref', 'https://backup-operator:fixture-credential@backup.invalid/order', 'fixture-credential'),
    ('backup_ref', 'https://fixture-operator@backup.invalid/order', 'fixture-operator'),
    ('backup_ref', 'https://backup.invalid/order?X-Amz-%53ignature=fixture-signature', 'fixture-signature'),
    ('backup_ref', 'https://backup.invalid/order?access%5Ftoken=fixture-query-token', 'fixture-query-token'),
    ('backup_ref', 'https://backup.invalid/order?key=fixture-key', 'fixture-key'),
    ('backup_ref', 'backups/sk-fixturecredential123456', 'sk-fixturecredential123456'),
    ('restore_check_ko', '복원 시험 결과에 pwd=fixture-password가 포함됩니다.', 'fixture-password'),
], ids=['userinfo', 'username', 'presigned-url', 'query-token', 'query-key', 'redacted-backup', 'redacted-restore-check'])
def test_restore_evidence_rejects_credentials_without_exposing_them(release_api, field, value, marker):
    h, control, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    evidence = restore(h, incident, **{field: value})
    rejected = approve(h, incident, status=422, restore_evidence=evidence)
    assert rejected['code'] == 'restore_evidence_invalid'
    assert marker not in str(rejected)
    path = f'{PREFIX}/incidents/{incident}'
    for suffix in ('', '/release', '?view=stage'):
        response = h.client.get(path + suffix, headers=HUMAN)
        assert response.status_code == 200 and marker not in response.text
    with control.store.read() as session:
        data = control.get(session, incident).document['data']
        assert data['release'].get('approval') is None and marker not in str(data)
        assert prd_restore_evidence(data['release'], evidence) is None
    assert claim('cluster', 'deploy') is None


def test_plain_backup_reference_is_stored_for_approval(release_api):
    h, _, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    reference = 'https://backup.invalid/orders/fixture-42'
    evidence = restore(h, incident, backup_ref=reference)
    approved = approve(h, incident, restore_evidence={**evidence, 'backup_ref': f' {reference} '})
    assert approved['state'] == 'prd_deploy_queued' and approved['approval']['restore_evidence'] == evidence
    assert h.detail(incident)['data']['release']['approval']['restore_evidence'] == evidence
    assert claim('cluster', 'deploy')['incident_id'] == incident


@pytest.fixture
def v2_release():
    fixture = core_release.CoreReleaseTests()
    fixture.setUp()
    try:
        incident = fixture.awaiting()
        yield fixture.h, incident, fixture.approval_body(incident)
    finally:
        fixture.doCleanups()


def test_saved_v2_release_restoration_question_is_bound_and_answerable(v2_release):
    h, incident, body = v2_release
    detail = h.detail(incident)
    release, question = (detail['data'][key] for key in ('release', 'application_question'))
    assert detail['state'] == 'awaiting_prd_approval' and release['protocol'] == RELEASE_PROTOCOL
    assert not release.get('qa')
    assert question['state'] == 'open' and question['code'] == 'destructive_change_evidence_missing'
    assert question['release_id'] == body['release_id'] and question['plan_sha256'] == body['plan_sha256']
    result = post(h.client, f'{PREFIX}/incidents/{incident}/supplements', answer(question))
    assert result['state'] == 'collecting' and result['supplement']['applied_round'] == 2
    assert h.claim(['collect'])['incident_id'] == incident
    assert h.claim(['deploy']) is None


def test_legacy_approval_gate_requires_the_current_release_and_plan(v2_release):
    h, incident, body = v2_release
    control = h.app.state.control
    release = h.detail(incident)['data']['release']
    proof = body['restore_evidence']
    assert control.prd_approval_ready(release, SimpleNamespace(restore_evidence=None)) == 'destructive_change_evidence_missing'
    assert control.prd_approval_ready(release, SimpleNamespace(restore_evidence=proof)) is None
    assert control.prd_approval_ready({**release, 'approval': {'restore_evidence': proof}}) is None
    mismatched = {**proof, 'plan_sha256': 'e' * 64}
    release['approval'] = {'restore_evidence': mismatched}
    assert control.prd_approval_ready(release) == 'destructive_change_evidence_missing'


def test_runner_refuses_preupgrade_v2_deploy_without_restore_evidence(v2_release):
    h, incident, _ = v2_release
    control = h.app.state.control
    with control.store.transaction() as session:
        row = control.get(session, incident)
        release = row.document['data']['release']
        test = release['user_test']
        attempt = 'preupgrade-legacy-attempt'
        payload = {key: release[key] for key in ('protocol', 'release_id', 'artifact', 'artifact_sha256', 'plan_sha256')}
        payload.update(stage='prd', targets=release['targets']['prd'], authorization_kind='user_prd',
                       profile_id='order', attempt_id=attempt, idempotency_key=attempt)
        job = control.enqueue(session, row, 'deploy', payload)
        job.idempotency_key = attempt
        job_id = job.id
        release['approval'] = {'id': 'preupgrade-approval', 'subject': test['subject'], 'kind': 'human',
                               'user_test_id': test['id'], 'occurred_at': h.now, 'expires_at': test['expires_at'],
                               'artifact_sha256': release['artifact_sha256'], 'plan_sha256': release['plan_sha256'],
                               'invalidated': False, 'consumed_by_job_id': job_id}
        control.data(row, 'release', release)
        control.transition(session, row, 'prd_deploy_queued')
    assert h.claim(['deploy']) is None
    with control.store.read() as session:
        assert session.get(Job, job_id).status == 'cancelled'


def test_worker_calls_specialist_for_suffixless_jvm_exception_at_an_independent_location():
    provider = TeamTransport(['analyst', 'verifier'])
    trace = (
        'AppFaultRuntime$WorkerPoolExhausted: worker capacity exhausted\n'
        '\tat inventory.Order.reserve(Order.java:3) ~[!/:0.1.0]\n'
        'Caused by: inventory.Overloaded: capacity exhausted\n'
        '\tat inventory.Order.deadline(Order.java:5)\n'
        'java.lang.IllegalStateException: receipt unavailable\n'
        '\tat inventory.Order.receipt(Order.java:4)\n'
    )
    with harness(provider) as (h, _, worker):
        incident = h.create()
        evidence = h.collect()
        evidence['evidence'].append({**evidence['evidence'][0], 'id': 'E2-order', 'text': trace})
        assert h.report(h.claim(['collect']), evidence).status_code == 200
        assert h.report(h.claim(['source']), source_with_order_java(h)).status_code == 200
        assert worker.run_once()
        assert 'specialist' in calls(provider)
        stage = h.client.get(f'{PREFIX}/incidents/{incident}?view=stage', headers=HUMAN)
        assert stage.status_code == 200
        assert stage.json()['data']['exception_frames'] == [
            {'type': 'AppFaultRuntime$WorkerPoolExhausted', 'frame': 'inventory.Order.reserve(Order.java:3)'},
            {'type': 'java.lang.IllegalStateException', 'frame': 'inventory.Order.receipt(Order.java:4)'},
        ]
