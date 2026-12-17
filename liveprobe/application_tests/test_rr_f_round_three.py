"""Approval and operator question regressions from the third package F review."""
from contextlib import contextmanager
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app.application.storage import Job
from app.config import AppConfig, get_settings
from app.unified import UnifiedService
from app.unified_api import unified_router
from test_core_analysis import SyntheticTransport
from test_core_support import HUMAN, PREFIX
from test_rr_f_investigation import calls, harness
from test_rr_f_round_two import answer, approve, post, qa_release, release_api, restore


@pytest.mark.parametrize('path,old,new', [
    ('db/migration/up.sql', '/*\nDELETE FROM orders;\n*/\n', 'DELETE FROM orders;\n'),
    ('src/orders.py',
     'def clean(cursor):\n    cursor.execute("""\n        DELETE FROM orders\n        WHERE id = 12\n    """)\n',
     'def clean(cursor):\n    cursor.execute("""\n        DELETE FROM orders\n        WHERE id = 15\n    """)\n'),
], ids=['comment-activated-delete', 'embedded-where-only'])
def test_parsed_statement_change_blocks_public_approval_without_restore(release_api, path, old, new):
    h, _, claim, _ = release_api
    incident = qa_release(release_api, old, new, path=path)
    risk = h.detail(incident)['data']['release']['risk']
    assert risk['assessment'] == 'complete'
    assert risk['destructive'] is True and risk['approval_blocked'] is True
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


@pytest.mark.parametrize('statement', [
    'cursor.execute(f"DELETE FROM orders WHERE id = {cutoff}")',
    'cursor.execute("DELETE FROM orders WHERE id = ?", (cutoff,))',
], ids=['interpolation', 'bound-parameter'])
def test_opaque_embedded_sql_requires_restore_evidence_at_public_approval(release_api, statement):
    h, _, claim, _ = release_api
    old = f'def clean(cursor):\n    cutoff = 12\n    {statement}\n'
    incident = qa_release(release_api, old, old.replace('12', '15'), path='src/orders.py')
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


def test_previous_statement_assessment_requires_recheck_before_public_approval(release_api):
    h, _, claim, _ = release_api
    path = 'src/orders.py'
    old = 'def clean(cursor):\n    cursor.execute("""DELETE FROM orders\nWHERE id = 12""")\n'
    previous_risk = {'schema': 'prd-risk/v3', 'assessment': 'complete', 'destructive': False, 'approval_blocked': False,
                     'changed_files': [{'file': path, 'kind': 'code'}]}
    incident = qa_release(release_api, old, old.replace('12', '15'), path=path, legacy_risk=previous_risk)
    assert approve(h, incident, status=409)['code'] == 'risk_assessment_incomplete'
    assert claim('cluster', 'deploy') is None


@pytest.mark.parametrize('linked', [False, True], ids=['native', 'linked'])
def test_detail_question_answers_once_and_refuses_previous_release(release_api, monkeypatch, linked):
    h, _, claim, _ = release_api
    old, new = 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n'
    origin = {'installation_id': 'synthetic-installation', 'incident_id': 17,
              'action_id': 'synthetic-code-action', 'request_sha256': 'a' * 64} if linked else None
    incident = qa_release(release_api, old, new, origin=origin)
    native_detail = f'{PREFIX}/incidents/{incident}'

    def exercise(client, path, *, linked_detail=False):
        def detail():
            response = client.get(path + ('/detail' if linked_detail else ''), headers=HUMAN)
            assert response.status_code == 200, response.json()
            return response.json()['application'] if linked_detail else response.json()

        first = detail()['data']
        question = first['application_question']
        assert question['state'] == 'open' and question['round'] == 1
        assert question['code'] == 'destructive_change_evidence_missing'
        assert (question['release_id'], question['plan_sha256']) == tuple(
            first['release'][key] for key in ('release_id', 'plan_sha256'))
        result = post(client, path + '/supplements', answer(question))
        assert result['supplement']['applied_round'] == 2
        assert post(client, path + '/supplements', answer(question)) == result
        assert 'application_question' not in detail()['data']
        qa_release(release_api, old, new, incident=incident, release_id='release-two')
        second = detail()['data']
        assert second['round'] == 2 and len(second['rounds']) == len(second['supplements']) == 1
        assert second['rounds'][0]['release']['valid'] is False
        assert second['application_question']['release_id'] == 'release-two'
        assert second['application_question']['question_id'] != question['question_id']
        rejected = post(client, path + '/supplements', answer(question, request_id='stale-answer'), status=409)
        assert rejected.get('detail', rejected)['code'] == 'application_question_stale'
        assert detail()['data']['round'] == 2
        assert claim('cluster', 'collect') is None

    if linked:
        monkeypatch.delenv('LIVEPROBE_LOCAL_READ_KEY_FILE', raising=False)
        link = SimpleNamespace(**origin, application_id=incident, state='linked')

        @contextmanager
        def core_session():
            # The Core link row is the fixture boundary. Detail and fingerprint checks are real.
            yield SimpleNamespace(scalar=lambda _: link, expunge=lambda _: None)

        coordinator = UnifiedService(h.app, origin['installation_id'], session_factory=core_session)
        monkeypatch.setattr(coordinator, 'summary', lambda _: {'linked': True})
        server = FastAPI()
        server.dependency_overrides[get_settings] = lambda: SimpleNamespace(allowed_hosts=['testserver'])
        server.include_router(unified_router({'unified': coordinator}))
        with TestClient(server, headers={'X-LiveProbe-Client': 'dashboard'}) as client:
            exercise(client, '/api/incidents/17/code-action', linked_detail=True)
    else:
        exercise(h.client, native_detail)


def test_expired_pinned_evidence_opens_question_and_queues_exactly_one_collection():
    provider = SyntheticTransport()
    with harness(provider) as (h, _, worker):
        incident = h.seed_source()
        assert h.detail(incident)['state'] == 'analysis_queued'
        h.now += h.settings.evidence_max_age_seconds + 1
        assert worker.run_once()
        assert not calls(provider)
        detail = h.detail(incident)
        assert detail['state'] == 'awaiting_operator'
        question = detail['data']['application_question']
        assert question['code'] == 'evidence_quality_or_freshness_insufficient'
        assert question['state'] == 'open' and question['round'] == 1
        path = f'{PREFIX}/incidents/{incident}/supplements'
        accepted = post(h.client, path, answer(question))
        assert accepted['supplement']['applied_round'] == 2
        assert post(h.client, path, answer(question)) == accepted
        collect = h.claim(['collect'])
        assert collect['incident_id'] == incident and 'purpose' not in collect['payload']
        assert h.claim(['collect', 'source', 'test_build', 'deploy']) is None
        assert not calls(provider)


def test_paused_environment_refuses_answer_without_changing_release_round_or_queue(release_api, monkeypatch):
    h, control, _, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    path = f'{PREFIX}/incidents/{incident}/supplements'
    paused = AppConfig(target_namespaces=['prd'], historical_namespaces=['dev', 'stg'])
    monkeypatch.setattr('app.config.get_app_config', lambda: paused)

    def snapshot():
        with control.store.read() as session:
            jobs = [(job.id, job.status, job.payload) for job in session.scalars(
                select(Job).where(Job.incident_id == incident).order_by(Job.id))]
        return h.detail(incident), jobs, control.events(incident)

    before = snapshot()
    question = before[0]['data']['application_question']
    rejected = post(h.client, path, answer(question), status=409)
    assert rejected['code'] == 'environment_paused'
    assert snapshot() == before
