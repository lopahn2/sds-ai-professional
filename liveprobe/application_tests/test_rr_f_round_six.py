"""Round-six restore policy regressions through the public Application API."""
import pytest
from sqlalchemy import select

from app.application.storage import Job
from test_core_support import PREFIX
from test_rr_f_round_two import answer, approve, post, qa_release, release_api, restore


@pytest.mark.parametrize('statement', ['operations.update(command);', 'repository.deleteAll();'],
                         ids=['jdbc-operations-update', 'spring-data-delete-all'])
def test_java_branch_flip_requires_bound_restore_evidence(release_api, statement):
    h, control, _, _ = release_api
    old = ('class Orders {\n'
           '    void clean(JdbcOperations operations, OrderRepository repository, String command, boolean expired) {\n'
           f'        if (!expired) {{\n            {statement}\n        }}\n'
           '    }\n}\n')
    incident = qa_release(release_api, old, old.replace('if (!expired)', 'if (expired)'), path='src/Orders.java')
    data = h.detail(incident)['data']
    release = data['release']
    assert release['risk']['destructive'] is True
    question = data['application_question']
    assert question['code'] == 'destructive_change_evidence_missing'
    assert question['release_id'] == release['release_id'] and question['plan_sha256'] == release['plan_sha256']
    assert approve(h, incident, status=409)['code'] == question['code']
    with control.store.transaction() as session:
        assert session.scalar(select(Job.id).where(Job.incident_id == incident, Job.kind == 'deploy')) is None


def test_do_body_preserves_delete_label_and_public_answer_starts_one_round(release_api):
    h, _, claim, _ = release_api
    sql = """DO $$
BEGIN
    PERFORM length('--'); DELETE /* note */ FROM orders WHERE expired = true;
END;
$$;
"""
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', sql)
    data = h.detail(incident)['data']
    release = data['release']
    question = data['application_question']
    assert release['risk']['destructive'] is True
    assert 'DELETE … FROM' in release['risk']['changed_files'][0]['statements']
    assert question['round'] == data.get('round', 1) and question['state'] == 'open'
    assert question['release_id'] == release['release_id'] and question['plan_sha256'] == release['plan_sha256']
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'

    endpoint = f'{PREFIX}/incidents/{incident}/supplements'
    submitted = answer(question)
    result = post(h.client, endpoint, submitted)
    assert result['state'] == 'collecting' and result['supplement']['applied_round'] == 2
    assert post(h.client, endpoint, submitted) == result
    current = h.detail(incident)['data']
    assert current['round'] == 2 and len(current['rounds']) == len(current['supplements']) == 1
    assert 'application_question' not in current
    assert claim('cluster', 'collect')['incident_id'] == incident
    assert claim('cluster', 'collect') is None and claim('cluster', 'deploy') is None


def test_all_allowlisted_changes_can_approve_without_restore(release_api):
    h, _, _, _ = release_api
    paths = ('docs/examples.txt', 'tests/check.js', 'tests/helpers.py',
             'static/orders.css', 'static/orders.png', 'static/font.woff2')
    incident = qa_release(release_api, 'old\n', 'new\n', path='README.md',
                          other_changes={path: ('old\n', 'new\n') for path in paths})
    data = h.detail(incident)['data']
    assert data['release']['risk']['destructive'] is False
    assert 'application_question' not in data
    assert approve(h, incident)['state'] == 'prd_deploy_queued'


@pytest.mark.parametrize('unsafe_path', ['src/order.py', 'migrations/upgrade.sql', 'settings.properties', 'pom.xml'])
def test_one_file_outside_allowlist_requires_restore_for_entire_release(release_api, unsafe_path):
    h, _, claim, _ = release_api
    incident = qa_release(release_api, 'old\n', 'new\n', path='README.md',
                          other_changes={unsafe_path: ('old\n', 'new\n')})
    risk = h.detail(incident)['data']['release']['risk']
    assert {file['file']: file['destructive'] for file in risk['changed_files']} == {'README.md': False, unsafe_path: True}
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


def test_statement_labels_do_not_gate_approval_for_allowlisted_files(release_api):
    h, _, _, _ = release_api
    old = 'def sql_example():\n    return "DELETE FROM orders"\n'
    incident = qa_release(release_api, old, old.replace('sql_example', 'sample_text'), path='tests/tutorial.py')
    data = h.detail(incident)['data']
    risk = data['release']['risk']
    assert risk['changed_files'][0]['statements'] == ['DELETE … FROM']
    assert risk['destructive'] is False
    assert 'application_question' not in data
    assert approve(h, incident)['state'] == 'prd_deploy_queued'


def test_restore_evidence_does_not_replace_missing_rollback_plan(release_api):
    h, _, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'CALL cleanup();\n', rollback_ko=None)
    data = h.detail(incident)['data']
    assert data['release']['risk']['missing'] == ['rollback_unspecified']
    assert data['application_question']['state'] == 'open'
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert approve(h, incident, status=409, restore_evidence=restore(h, incident))['code'] == 'risk_picture_invalid'
    assert claim('cluster', 'deploy') is None


def test_v6_risk_cannot_authorize_release_under_the_new_policy(release_api):
    h, _, claim, _ = release_api
    path = 'src/Orders.java'
    old = 'class Orders {}\n'
    previous = {'schema': 'prd-risk/v6', 'assessment': 'complete', 'destructive': False, 'approval_blocked': False,
                'changed_files': [{'file': path, 'kind': 'code'}]}
    incident = qa_release(release_api, old, old.replace('{}', '{ int active; }'), path=path, legacy_risk=previous)
    assert approve(h, incident, status=409)['code'] == 'risk_assessment_incomplete'
    data = h.detail(incident)['data']
    question = data['application_question']
    assert question['code'] == 'risk_assessment_incomplete'
    assert question['release_id'] == data['release']['release_id']
    assert question['plan_sha256'] == data['release']['plan_sha256']
    result = post(h.client, f'{PREFIX}/incidents/{incident}/supplements', answer(question))
    assert result['supplement']['applied_round'] == 2
    assert claim('cluster', 'deploy') is None
