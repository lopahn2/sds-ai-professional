"""Verify whole-file SQL risk and re-investigation through the public Application API."""

import pytest

from test_core_support import PREFIX
from test_rr_f_round_two import answer, approve, post, qa_release, release_api, restore


ORDERS_SOURCE = '''def process_orders(cursor, clean=False):
    if clean:
        cursor.execute("DELETE FROM obsolete_orders")
    cursor.execute("SELECT id FROM orders")
'''
ORDERS_PATCHED = ORDERS_SOURCE.replace('clean=False', 'clean=True').replace('SELECT id', 'SELECT id, status')


@pytest.mark.parametrize('path,old,new', [
    ('src/orders.py', ORDERS_SOURCE, ORDERS_PATCHED),
    ('db/migration/up.sql', 'TRUNCATE TABLE obsolete_orders;\nSELECT id FROM orders;\n',
     'TRUNCATE TABLE obsolete_orders;\nSELECT id, status FROM orders;\n'),
    ('src/orders.py', ORDERS_SOURCE,
     'def process_orders(cursor):\n    cursor.execute("SELECT id, status FROM orders")\n'),
    ('src/orders.py', 'def process_orders(cursor):\n    cursor.execute("SELECT id FROM orders")\n', ORDERS_SOURCE),
], ids=['enabled-delete-with-changed-select', 'unchanged-migration-truncate', 'old-version-only', 'new-version-only'])
def test_changed_file_with_destructive_sql_blocks_public_approval(release_api, path, old, new):
    h, _, claim, _ = release_api
    incident = qa_release(release_api, old, new, path=path)
    release = h.detail(incident)['data']['release']
    risk = release['risk']
    assert risk['assessment'] == 'complete'
    assert risk['destructive'] is True and risk['approval_blocked'] is True
    assert risk['changed_files'][0]['destructive'] is True
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


def test_v4_risk_requires_reassessment_for_public_approval(release_api):
    h, _, claim, _ = release_api
    legacy = {'schema': 'prd-risk/v4', 'assessment': 'complete', 'destructive': False, 'approval_blocked': False,
              'changed_files': [{'file': 'src/orders.py', 'kind': 'code'}]}
    incident = qa_release(release_api, ORDERS_SOURCE, ORDERS_PATCHED, path='src/orders.py', legacy_risk=legacy)
    assert approve(h, incident, status=409)['code'] == 'risk_assessment_incomplete'
    assert claim('cluster', 'deploy') is None


@pytest.mark.parametrize('stored_confirmation', [False, True], ids=['no-stored-evidence', 'bound-stored-evidence'])
def test_opaque_destructive_release_asks_only_when_bound_restore_confirmation_is_missing(release_api, stored_confirmation):
    h, control, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n',
                          'DELETE FROM obsolete_orders;\nCALL reconcile_orders();\n')
    evidence = restore(h, incident)
    if stored_confirmation:
        with control.store.transaction() as session:
            row = control.get(session, incident)
            release = row.document['data']['release']
            control.data(row, 'release', {**release, 'approval': {'restore_evidence': evidence}})
    detail = h.detail(incident)
    assert detail['state'] == 'awaiting_prd_approval'
    release = detail['data']['release']
    risk = release['risk']
    assert risk['assessment'] == 'complete'
    assert risk['destructive'] is True and risk['approval_blocked'] is True
    assert risk['block_code'] == 'destructive_change_evidence_missing'
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    if stored_confirmation:
        assert 'application_question' not in detail['data']
        assert claim('cluster', 'deploy') is None
        return

    question = detail['data']['application_question']
    assert question['state'] == 'open' and question['code'] == risk['block_code']
    assert question['round'] == detail['data'].get('round', 1)
    assert question['release_id'] == release['release_id'] and question['plan_sha256'] == release['plan_sha256']
    path = f'{PREFIX}/incidents/{incident}/supplements'
    rejected = post(h.client, path, answer(question, plan_sha256='0' * 64), status=409)
    assert rejected['code'] == 'application_question_stale'
    submitted = answer(question)
    result = post(h.client, path, submitted)
    assert result['state'] == 'collecting' and result['supplement']['applied_round'] == 2
    assert post(h.client, path, submitted) == result
    data = h.detail(incident)['data']
    assert data['round'] == 2 and len(data['rounds']) == len(data['supplements']) == 1
    assert data['rounds'][0]['application_question'] == {**question, 'state': 'answered'}
    assert 'application_question' not in data and 'release' not in data
    assert claim('cluster', 'collect')['incident_id'] == incident
    assert claim('cluster', 'collect') is None and claim('cluster', 'deploy') is None
