"""Round-five risk and operator-list regressions through public APIs."""
from contextlib import contextmanager
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.config import get_settings
from app.unified_api import unified_router
from test_core_analysis import SyntheticTransport
from test_core_support import HUMAN, PREFIX
from test_rr_f_investigation import harness
from test_rr_f_round_two import answer, approve, post, qa_release, release_api


def test_jdbc_branch_flip_with_commented_delete_blocks_public_approval(release_api):
    h, _, claim, _ = release_api
    old = '''class Orders {
    void clean(org.springframework.jdbc.core.JdbcTemplate jdbc, boolean expired) {
        if (!expired) {
            jdbc.update("DELETE /* note */ FROM orders WHERE expired = true");
        }
    }
}
'''
    incident = qa_release(release_api, old, old.replace('if (!expired)', 'if (expired)'), path='src/Orders.java')
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    detail = h.detail(incident)
    release = detail['data']['release']
    assert release['risk']['destructive'] is True
    assert release['risk']['changed_files'][0]['destructive'] is True
    assert 'DELETE … FROM' in release['risk']['changed_files'][0]['statements']
    assert detail['data']['application_question']['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


def test_do_body_with_commented_delete_opens_question_and_starts_one_round(release_api):
    h, _, claim, _ = release_api
    old = 'SELECT id FROM orders;\n'
    new = '''DO $$
BEGIN
    DELETE /* note */ FROM orders WHERE expired = true;
END;
$$;
'''
    incident = qa_release(release_api, old, new)
    detail = h.detail(incident)
    data = detail['data']
    release = data['release']
    assert release['risk']['assessment'] == 'complete'
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    question = data['application_question']
    assert question['state'] == 'open' and question['code'] == 'destructive_change_evidence_missing'
    assert release['risk']['destructive'] is True
    assert question['round'] == data.get('round', 1)
    assert question['release_id'] == release['release_id'] and question['plan_sha256'] == release['plan_sha256']
    path = f'{PREFIX}/incidents/{incident}/supplements'
    submitted = answer(question)
    result = post(h.client, path, submitted)
    assert result['state'] == 'collecting' and result['supplement']['applied_round'] == 2
    assert post(h.client, path, submitted) == result
    current = h.detail(incident)['data']
    assert current['round'] == 2 and len(current['rounds']) == len(current['supplements']) == 1
    assert 'application_question' not in current
    assert claim('cluster', 'collect')['incident_id'] == incident
    assert claim('cluster', 'collect') is None and claim('cluster', 'deploy') is None


def test_opaque_jdbc_update_holds_public_approval(release_api):
    h, _, claim, _ = release_api
    old = '''class Orders {
    void clean(org.springframework.jdbc.core.JdbcTemplate jdbc, String command, boolean expired) {
        if (!expired) {
            jdbc.update(command);
        }
    }
}
'''
    incident = qa_release(release_api, old, old.replace('if (!expired)', 'if (expired)'), path='src/Orders.java')
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


@pytest.mark.parametrize('statement', [
    'DELETE o -- note\nFROM orders AS o;',
    'UPDATE ONLY "order schema".orders /* note */ SET status = 0;',
    'DROP OWNED BY obsolete_orders;',
    'ALTER TABLE orders ALTER COLUMN created_at DROP DEFAULT;',
    'TRUNCATE /* note */ TABLE orders;',
], ids=['delete-alias', 'update-qualified-target', 'drop-owned', 'alter-drop', 'truncate'])
def test_lexical_destructive_sequences_require_restore_evidence(release_api, statement):
    h, _, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', statement + '\n')
    data = h.detail(incident)['data']
    assert data['release']['risk']['destructive'] is True
    assert data['application_question']['code'] == 'destructive_change_evidence_missing'
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


def test_destructive_keywords_inside_sql_comments_are_ignored(release_api):
    h, _, claim, _ = release_api
    comments = '-- DELETE FROM obsolete_orders;\n/* DROP TABLE orders; */\n'
    incident = qa_release(release_api, comments + 'SELECT id FROM orders;\n', comments + 'SELECT status FROM orders;\n')
    data = h.detail(incident)['data']
    assert data['release']['risk']['changed_files'][0]['statements'] == ['SELECT']
    assert data['release']['risk']['destructive'] is True
    assert data['application_question']['code'] == 'destructive_change_evidence_missing'
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


def test_v5_changed_file_risk_requires_reassessment(release_api):
    h, _, claim, _ = release_api
    old = 'class Orders { String sql = "DELETE /* note */ FROM orders"; }\n'
    path = 'src/Orders.java'
    previous = {'schema': 'prd-risk/v5', 'assessment': 'complete', 'destructive': False, 'approval_blocked': False,
                'changed_files': [{'file': path, 'kind': 'code'}]}
    incident = qa_release(release_api, old, old.replace('sql', 'cleanup'), path=path, legacy_risk=previous)
    assert approve(h, incident, status=409)['code'] == 'risk_assessment_incomplete'
    assert claim('cluster', 'deploy') is None


def test_open_operator_question_is_listed_in_waiting_and_in_progress(monkeypatch, tmp_path):
    with harness(SyntheticTransport(citations=False)) as (h, control, worker):
        incident = h.seed_source()
        assert worker.run_once()
        assert h.detail(incident)['data']['application_question']['state'] == 'open'

        waiting = h.client.get(f'{PREFIX}/incidents', params={'group': 'waiting_people'}, headers=HUMAN)
        assert waiting.status_code == 200
        assert [(row['id'], row['state']) for row in waiting.json()['incidents']] == [(incident, 'awaiting_operator')]
        assert waiting.json()['by_group']['waiting_people'] == 1

        @contextmanager
        def core_session():
            # The Core link lookup is empty for a standalone Application incident.
            yield SimpleNamespace(scalars=lambda _: [])

        key = 'synthetic-read-key-' + 'x' * 32
        key_file = tmp_path / 'read-key'
        key_file.write_text(key)
        key_file.chmod(0o600)
        monkeypatch.setenv('LIVEPROBE_LOCAL_READ_KEY_FILE', str(key_file))
        coordinator = SimpleNamespace(control=control, application=h.app, sessions=core_session)
        server = FastAPI()
        server.dependency_overrides[get_settings] = lambda: SimpleNamespace(allowed_hosts=['testserver'])
        server.include_router(unified_router({'unified': coordinator}))
        with TestClient(server, headers={'X-LiveProbe-Client': 'dashboard', 'X-LiveProbe-Local-Read': key}) as client:
            live = client.get('/api/unified/summaries', params={'group': 'live'})
        assert live.status_code == 200, live.json()
        assert live.json()['live'] and live.json()['total'] == 1
        assert [(row['id'], row['live_group']) for row in live.json()['incidents']] == [(incident, 'waiting_people')]
