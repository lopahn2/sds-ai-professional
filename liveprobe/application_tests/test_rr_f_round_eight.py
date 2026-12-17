"""Verify the restore policy and packaged JVM frames through Application APIs."""

import pytest
from sqlalchemy import select

from app.application.storage import Job
from application_runner.source import snapshot, source_files
from test_core_support import HUMAN, IMAGE, PREFIX, digest
from test_rr_f_investigation import TeamTransport, calls, harness, source_with_order_java
from test_rr_f_round_two import approve, qa_release, release_api


@pytest.mark.parametrize('has_datasource', [True, False], ids=['excluded-datasource', 'no-datasource'])
def test_database_none_code_release_requires_restore_through_public_approval(release_api, tmp_path, has_datasource):
    h, control, claim, _ = release_api
    control.catalog.profiles['order']['database'] = 'none'
    path = 'src/main/java/orders/OrderRules.java'
    old = 'package orders;\nclass OrderRules {}\n'
    files = {path: old, 'tests/test_order.py': 'def test_order():\n    assert True\n'}
    if has_datasource:
        files['src/main/resources/application.yaml'] = 'spring:\n  datasource:\n    url: jdbc:postgresql://fixture/orders\n'
    for name, body in files.items():
        destination = tmp_path / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(body)
    profile = {**control.catalog.profiles['order'], 'image_repository': 'local/order'}
    proof = {'profile_id': profile['id'], 'image': IMAGE, 'base_commit': 'a' * 40,
             'file_sha256': {name: digest(body) for name, body in source_files(tmp_path).items()}}
    pinned = snapshot(tmp_path, profile, IMAGE, proof)
    assert set(pinned['files']) == {path, 'tests/test_order.py'}
    incident = qa_release(release_api, old, old.replace('{}', '{ int active; }'), path=path,
                          source_result={'ok': True, 'source_snapshot': pinned})

    detail = h.detail(incident)
    assert detail['state'] == 'awaiting_prd_approval'
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    release, question = (detail['data'][key] for key in ('release', 'application_question'))
    assert question['state'] == 'open' and question['code'] == 'destructive_change_evidence_missing'
    assert question['release_id'] == release['release_id'] and question['plan_sha256'] == release['plan_sha256']
    assert claim('cluster', 'deploy') is None
    with control.store.read() as session:
        assert session.scalar(select(Job.id).where(Job.incident_id == incident, Job.kind == 'deploy')) is None


def test_public_approval_refuses_v8_risk_with_the_database_exception(release_api):
    h, _, claim, _ = release_api
    legacy = {'schema': 'prd-risk/v8', 'assessment': 'complete', 'missing': [], 'database_dependency': False,
              'destructive': False, 'approval_blocked': False, 'changed_files': [{'file': 'src/orders.py', 'kind': 'code'}]}
    incident = qa_release(release_api, 'limit = 1\n', 'limit = 2\n', path='src/orders.py', legacy_risk=legacy)
    assert approve(h, incident, status=409)['code'] == 'risk_assessment_incomplete'
    assert h.detail(incident)['data']['application_question']['code'] == 'risk_assessment_incomplete'
    assert claim('cluster', 'deploy') is None


@pytest.mark.parametrize('independent', [True, False], ids=['independent-locations', 'same-location'])
def test_worker_routes_packaged_jvm_frames_by_pinned_location(independent):
    provider = TeamTransport(['analyst', 'verifier'])
    first = 'inventory.Order.reserve(Order.java:3)'
    second = 'inventory.Order.receipt(Order.java:4)' if independent else first
    trace = (
        'java.lang.IllegalStateException: first failure\n'
        '\tat org.springframework.jdbc.core.JdbcTemplate.execute(JdbcTemplate.java:390) ~[spring-jdbc.jar:6.0]\n'
        '\tat library.Order.reserve(Order.java:20) ~[library.jar:1.0]\n'
        f'\tat {first} ~[!/:0.1.0]\n'
        'java.lang.IllegalStateException: second failure\n'
        '\tat library.Order.reserve(Order.java:31) ~[library.jar:1.0]\n'
        f'\tat {second} [!/:0.1.0]\n'
    )
    with harness(provider) as (h, _, worker):
        incident = h.create()
        evidence = h.collect()
        evidence['evidence'].append({**evidence['evidence'][0], 'id': 'E2-order', 'text': trace})
        assert h.report(h.claim(['collect']), evidence).status_code == 200
        assert h.report(h.claim(['source']), source_with_order_java(h)).status_code == 200
        assert worker.run_once()
        assert ('specialist' in calls(provider)) is independent
        stage = h.client.get(f'{PREFIX}/incidents/{incident}?view=stage', headers=HUMAN)
        assert stage.status_code == 200
        assert [row['frame'] for row in stage.json()['data']['exception_frames']] == sorted({first, second})
