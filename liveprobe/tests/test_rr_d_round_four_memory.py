from dataclasses import replace

import pytest
from sqlalchemy import select

from app import db, resolution_memory as memory
from app.models import Action, RagDocument
from app.rag_ingest import Document, index_documents
from conftest import needs_db
from test_rr_d_memory import Embed, SIGNATURE, START, engine, seed_incident


def _record_action(s, iid, action_type):
    action = Action(incident_id=iid, type=action_type, target='dev/Deployment/inventory',
                    params={}, policy_mode='auto', status='succeeded', executed=True)
    s.add(action)
    s.flush()
    return action.id


@needs_db
@pytest.mark.parametrize('proof', ['none', 'earlier_restart', 'latest_pvc_restore', 'wrong_incident'])
def test_memory_uses_recorded_recovery_action_or_latest_success_before_mapping(db_url, proof):
    with db.session() as s:
        incident = seed_incident(s, 1, status='resolved', handoff={'signature': SIGNATURE})
        restart = _record_action(s, 1, 'rollout_restart')
        pvc_restore = _record_action(s, 1, 'pvc_reference_restore')
        if proof == 'wrong_incident':
            seed_incident(s, 2)
            wrong_action = _record_action(s, 2, 'rollout_restart')
        else:
            wrong_action = None
        if proof != 'none':
            incident.handoff = {**incident.handoff, 'observed_recovery': {'applied_action_id': {
                'earlier_restart': restart, 'latest_pvc_restore': pvc_restore, 'wrong_incident': wrong_action,
            }[proof]}}

        analysis = memory.analysis_document(s, incident)
        observed = memory.observed_resolution_documents(s)

    assert analysis.meta['action_type'] == 'pvc_reference_restore'
    assert 'typed Kubernetes action pvc_reference_restore -> succeeded' in analysis.text
    if proof == 'earlier_restart':
        assert analysis.meta['confirmation'] == 'auto_fix_observed'
        assert [doc.meta['action_type'] for doc in observed] == ['rollout_restart']
    else:
        assert analysis.meta['confirmation'] == 'unconfirmed'
        assert observed == []


@needs_db
def test_previous_index_cannot_offer_misattributed_recovery_as_precedent(db_url):
    with db.session() as s:
        incident = seed_incident(s, 1, status='resolved', handoff={'signature': SIGNATURE})
        _record_action(s, 1, 'rollout_restart')
        _record_action(s, 1, 'pvc_reference_restore')
        analysis = memory.analysis_document(s, incident)
        meta = {**analysis.meta, 'confirmation': 'auto_fix_observed', 'memory_format': 4}
        stale_analysis = replace(analysis, meta=meta, text=analysis.text.replace(
            'confirmation: unconfirmed', 'confirmation: auto_fix_observed'))
        stale_observation = Document(key='observed-1.md', title='Observed resolution 1', kind='past_incident',
            source='observed-resolution', license='internal', source_uri='incident://1', incident_id=1,
            text=memory.observed_memory_text(incident, 'rollout_restart', SIGNATURE),
            meta={'closed_at': incident.closed_at.isoformat(), 'signature': SIGNATURE, 'action_type': 'rollout_restart'})
        assert index_documents(s, Embed(), [stale_analysis, stale_observation]).documents == 2

    hits = []
    engine()._memory_precedent(SIGNATURE, hits, iid=99, created_at=START)
    assert hits == []
    with db.session() as s:
        refreshed = memory.analysis_documents(s)
        assert [doc.meta['confirmation'] for doc in refreshed] == ['unconfirmed']
        assert index_documents(s, Embed(), refreshed).documents == 1
        refreshed_meta = s.scalar(select(RagDocument).where(RagDocument.doc_key == stale_analysis.key)).meta
        assert refreshed_meta['memory_format'] == memory.ANALYSIS_MEMORY_FORMAT
