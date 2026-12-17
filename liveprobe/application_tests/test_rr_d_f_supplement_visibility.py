"""Exercise the public supplement handler during a two-store hide."""
import pytest
from sqlalchemy import select

from app.application.qa_release import open_application_question
from app.application.storage import HiddenIncident, Job
from app.application.visibility import apply_locked
from app.models import Incident, utcnow
from test_console_release_acceptance import core_sessions
from test_core_support import Harness, HUMAN, PREFIX


@pytest.mark.parametrize('kind', ['revise', 'answer'])
def test_supplement_http_refuses_after_application_hide_commit(tmp_path, kind):
    h = Harness()
    try:
        incident_id = h.seed_source()
        control = h.app.state.control
        body = {'request_id': 'resume-handoff', 'kind': kind, 'note_ko': '새 근거를 수집합니다.'}
        batch = 'synthetic-hide'
        with core_sessions(tmp_path) as core:
            with core() as session:
                session.add(Incident(id=1, fingerprint='hide/order', namespace='dev', workload='order',
                                     status='handed_off', title='Synthetic handoff'))
            with control.store.transaction() as session:
                incident = control.get(session, incident_id)
                if kind == 'answer':
                    open_application_question(control, session, incident, 'additional_observation_exhausted')
                    question = incident.document['data']['application_question']
                    body.update({key: question[key] for key in ('question_id', 'round', 'release_id', 'plan_sha256')})
                else:
                    control.transition(session, incident, 'handoff')
                jobs = set(session.scalars(select(Job.id).where(Job.incident_id == incident_id)))
                apply_locked(session, 'hide', batch, [incident_id], 'retire', {})

            endpoint = f'{PREFIX}/incidents/{incident_id}/supplements'
            response = h.client.post(endpoint, headers=HUMAN, json=body)
            assert response.status_code == 409 and response.json()['code'] == 'incident_hidden'
            with core() as session:
                row = session.get(Incident, 1)
                assert row.hidden_at is None
                row.hidden_at, row.hidden_batch = utcnow(), batch
            with control.store.read() as session:
                data = control.get(session, incident_id).document['data']
                assert data.get('round', 1) == 1 and not data.get('supplements')
                assert set(session.scalars(select(Job.id).where(Job.incident_id == incident_id))) == jobs

            with control.store.transaction() as session:
                session.delete(session.get(HiddenIncident, incident_id))
            with core() as session:
                row = session.get(Incident, 1)
                row.hidden_at = row.hidden_batch = None
            response = h.client.post(endpoint, headers=HUMAN, json=body)
            assert response.status_code == 200 and response.json()['supplement']['applied_round'] == 2
            with control.store.read() as session:
                added = [job.kind for job in session.scalars(select(Job).where(Job.incident_id == incident_id))
                         if job.id not in jobs]
                assert added == ['collect']
    finally:
        h.close()


def test_a_question_stop_says_it_waits_for_the_operator_not_that_it_failed():
    # 2026-11-30 #1806: a stop into `awaiting_operator` read "실행 단계가 실패했습니다." although nothing failed.
    h = Harness()
    try:
        incident_id = h.seed_source()
        control = h.app.state.control
        with control.store.transaction() as session:
            incident = control.get(session, incident_id)
            open_application_question(control, session, incident, 'analysis_call_budget_exhausted')
        with control.store.read() as session:
            incident = control.get(session, incident_id)
            assert incident.state == 'awaiting_operator'
            assert incident.document['error']['message_ko'] == '진행하려면 운영자 답변이 필요합니다.'
        with control.store.transaction() as session:
            incident = control.get(session, incident_id)
            control.stop(session, incident, 'collect_failed', 'failed')
            assert incident.document['error']['message_ko'] == '실행 단계가 실패했습니다.'
    finally:
        h.close()
