"""Round-seven release and worker regressions through the Application entry points."""
from dataclasses import replace

import pytest
from sqlalchemy import select

from app.application.storage import Job
from application_runner.source import snapshot, source_files
from test_core_support import HUMAN, IMAGE, PREFIX, digest
from test_rr_f_investigation import TeamTransport, calls, harness, source_with_order_java
from test_rr_f_round_two import approve, qa_release, release_api


def test_uncollected_yaml_datasource_requires_restore_through_public_approval(release_api, tmp_path):
    h, control, _, _ = release_api
    path = 'src/main/java/orders/OrderRules.java'
    old = 'package orders;\nclass OrderRules {}\n'
    files = {
        path: old,
        'tests/test_order.py': 'def test_order():\n    assert True\n',
        'src/main/resources/application.yaml': 'spring:\n  datasource:\n    url: jdbc:postgresql://fixture/orders\n',
    }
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
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert h.detail(incident)['data']['release']['risk']['destructive'] is True
    with control.store.read() as session:
        assert session.scalar(select(Job.id).where(Job.incident_id == incident, Job.kind == 'deploy')) is None


@pytest.mark.parametrize('path,kind', [
    ('test/order.js', 'test'),
    ('src/main/java/OrderRules_test.java', 'code'),
    ('src/main/js/order.spec.js', 'code'),
    ('tests/order.js', 'code'),
], ids=['profile-test-root', 'java-test-suffix', 'js-spec-suffix', 'unregistered-test-root'])
def test_public_approval_uses_profile_test_classification(release_api, path, kind):
    h, control, claim, _ = release_api
    control.catalog.profiles['order']['test_root'] = 'test'
    incident = qa_release(release_api, 'old\n', 'new\n', path=path)
    risk = h.detail(incident)['data']['release']['risk']
    assert risk['changed_files'][0]['kind'] == kind
    if kind == 'test':
        assert approve(h, incident)['state'] == 'prd_deploy_queued'
    else:
        assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
        assert claim('cluster', 'deploy') is None


def test_public_approval_refuses_a_v7_risk_computed_before_fail_closed_policy(release_api):
    h, _, claim, _ = release_api
    previous = {'schema': 'prd-risk/v7', 'assessment': 'complete', 'destructive': False, 'approval_blocked': False}
    incident = qa_release(release_api, 'old\n', 'new\n', path='src/orders.py', legacy_risk=previous)
    assert approve(h, incident, status=409)['code'] == 'risk_assessment_incomplete'
    assert claim('cluster', 'deploy') is None


@pytest.mark.parametrize('unified', [False, True], ids=['standalone', 'unified'])
def test_release_api_reports_direct_approval_path_for_current_installation(release_api, unified):
    h, control, _, _ = release_api
    assert control.settings.qa_required
    incident = qa_release(release_api, 'old\n', 'new\n', path='src/Orders.java')
    control.settings = replace(control.settings, unified_mode=unified)
    response = h.client.get(f'{PREFIX}/incidents/{incident}/release', headers=HUMAN)
    assert response.status_code == 200
    payload = response.json()
    assert not payload['release'].get('pull_request')
    assert payload['direct_prd_approval_available'] is False
    response = approve(h, incident, status=409, human_merge=False)
    assert response['code'] == 'pull_request_merge_unobserved'
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'


@pytest.mark.parametrize('different_application_frame', [True, False], ids=['independent-locations', 'same-location'])
def test_worker_routes_by_first_pinned_application_frame_in_each_jvm_trace(different_application_frame):
    provider = TeamTransport(['analyst', 'verifier'])
    spring = '\tat org.springframework.jdbc.core.JdbcTemplate.execute(JdbcTemplate.java:390)\n'
    reserve = '\tat inventory.Order.reserve(Order.java:3)\n'
    receipt = '\tat inventory.Order.receipt(Order.java:4)\n'
    trace = (
        'java.lang.IllegalStateException: first failure\n'
        + spring + '\tat java.base/java.lang.reflect.Method.invoke(Method.java:569)\n'
        + '\tat library.Order.retry(Order.java:20)\n' + reserve + receipt
        + 'Caused by: java.lang.IllegalArgumentException: first cause\n' + receipt
        + 'java.lang.IllegalStateException: second failure\n'
        + spring + '\tat sun.reflect.DelegatingMethodAccessorImpl.invoke(DelegatingMethodAccessorImpl.java:43)\n'
        + (receipt if different_application_frame else reserve)
    )
    with harness(provider) as (h, _, worker):
        incident = h.create()
        evidence = h.collect()
        evidence['evidence'].append({**evidence['evidence'][0], 'id': 'E2-order', 'text': trace})
        assert h.report(h.claim(['collect']), evidence).status_code == 200
        assert h.report(h.claim(['source']), source_with_order_java(h)).status_code == 200
        assert worker.run_once()
        assert ('specialist' in calls(provider)) is different_application_frame
        stage = h.client.get(f'{PREFIX}/incidents/{incident}?view=stage', headers=HUMAN)
        assert stage.status_code == 200
        expected = ['inventory.Order.reserve(Order.java:3)']
        if different_application_frame:
            expected.insert(0, 'inventory.Order.receipt(Order.java:4)')
        assert [row['frame'] for row in stage.json()['data']['exception_frames']] == expected
