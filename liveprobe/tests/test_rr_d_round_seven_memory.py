from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app import db, engine as engine_module, resolution_memory as memory, router
from app.evidence import Bundle
from app.models import Action, Incident, RagDocument, RoutingDecision
from app.rag_ingest import Document, index_documents
from conftest import needs_db
from test_rr_d_memory import Embed, SIGNATURE, START, VIEW, engine, seed_incident


@needs_db
def test_run_group_persists_actual_v2_for_index_and_later_direct_search(db_url, monkeypatch):
    stored = {'image_pull_failing': True}
    fresh = {'image_pull_failing': False}
    stored_v2 = memory.analysis_signature(SIGNATURE, stored)
    fresh_v2 = memory.analysis_signature(SIGNATURE, fresh)
    assert memory.similarity(stored_v2, fresh_v2) < memory.UNCONFIRMED_JACCARD
    with db.session() as s:
        seed_incident(s, 1, status='analyzing', age=45, closed=False)
        s.add(RoutingDecision(incident_id=1, level='NORMAL', workflow='test', rationale='test',
                              decided_by='rules', features=stored))
        seed_incident(s, 2, status='analyzing', age=0, closed=False)

    runner = engine()
    bundle = Bundle('dev', 'inventory', findings=[{'kind': 'cpu_limit_binding'}])
    monkeypatch.setattr(engine_module, 'run_group', Mock(return_value={
        'status': 'unverified', 'root_cause_candidates': [{'cause': 'CPU saturation'}],
    }))
    monkeypatch.setattr(runner, '_save_remediation', Mock())
    monkeypatch.setattr(runner, '_observe_recovery', Mock(return_value=(True, bundle)))
    decision = router.Decision('NORMAL', router.WORKFLOW['NORMAL'], fresh, 'Fresh observation', 1.0, 'rules')
    runner._run_group(1, decision, bundle, {**VIEW, 'signals': ['X']})

    with db.session() as s:
        incident = s.get(Incident, 1)
        assert incident.handoff['signature_v2'] == fresh_v2
        assert s.scalar(select(RoutingDecision).where(RoutingDecision.incident_id == 1)).features == stored
        incident.status, incident.closed_at = 'handed_off', incident.created_at + timedelta(minutes=1)
        assert index_documents(s, Embed(), memory.analysis_documents(s)).documents == 1
        indexed = s.scalar(select(RagDocument).where(RagDocument.doc_key == 'analysis-1.md'))
        assert indexed.meta['confirmation'] == 'unconfirmed'
        assert indexed.meta['analysis_signature'] == fresh_v2

    for current_v2, expected in ((stored_v2, []), (fresh_v2, ['analysis-1.md'])):
        hits = []
        runner._memory_precedent(SIGNATURE, hits, signature_v2=current_v2, iid=2, created_at=START)
        assert [hit['doc'] for hit in hits] == expected


@pytest.mark.parametrize('source,confirmation,allowed', [
    ('verified-resolution', None, True),
    ('observed-resolution', None, False),
    (memory.PAST_ANALYSIS, 'verifier_supported', True),
    (memory.PAST_ANALYSIS, 'auto_fix_observed', True),
    (memory.PAST_ANALYSIS, 'unconfirmed', False),
])
def test_only_verified_resolutions_and_confirmed_analyses_can_be_inherited(source, confirmation, allowed):
    document = {'doc': 'memory.md', 'source': source, 'confirmation': confirmation, 'kind': 'past_incident',
                'signature': SIGNATURE, 'analysis_signature': SIGNATURE, 'incident_id': 1,
                'closed_at': (START - timedelta(minutes=10)).isoformat()}
    assert memory.best_memory([document], SIGNATURE, created_at=START) == document
    previous = [{'incident_id': 2, 'memory': document}]
    assert bool(memory.inherited_precedent(previous, SIGNATURE, ['past_incident'], created_at=START)) is allowed


@needs_db
@pytest.mark.parametrize('resolution,supersedes', [
    ('verified', True), ('current_observation', True), ('stale_observation', False), ('excluded_kind', False),
    ('excluded_source', False),
])
def test_same_incident_resolution_excludes_analysis_from_direct_and_inherited_hits(db_url, resolution, supersedes):
    different_signature = ['storage_pool_exhausted', 'signal:Y']
    assert memory.similarity(SIGNATURE, different_signature) < memory.CONTINUED_JACCARD
    with db.session() as s:
        past = seed_incident(s, 1, status='closed' if resolution == 'verified' else 'resolved', age=45, handoff={
            'signature': SIGNATURE, 'root_cause_candidates': [{'cause': 'CPU saturation'}],
            'workflow_status': 'verified',
        })
        if resolution == 'verified':
            past.handoff = {**past.handoff, 'resolution': memory.resolution_record(
                'Pool pressure', ['Check pool capacity'], 'Capacity confirmed', 'operator', different_signature)}
            resolution_doc, = memory.resolution_documents(s)
        else:
            action = 'pvc_reference_restore' if resolution == 'stale_observation' else 'rollout_restart'
            s.add(Action(incident_id=1, type=action, target='dev/Deployment/inventory', params={},
                         policy_mode='auto', status='succeeded', executed=True))
            resolution_doc = Document(
                key='observed-1.md', title='Observed resolution 1', source='observed-resolution', license='internal',
                kind='past_incident',
                source_uri='incident://1', incident_id=1,
                text=memory.observed_memory_text(past, 'rollout_restart', different_signature),
                meta={'closed_at': past.closed_at.isoformat(), 'signature': different_signature,
                      'action_type': 'rollout_restart'},
            )
        analysis = memory.analysis_document(s, past)
        assert index_documents(s, Embed(), [analysis, resolution_doc]).documents == 2
        if resolution == 'excluded_kind':
            # Model a legacy misclassified row without asking the ingester to create one.
            s.scalar(select(RagDocument).where(RagDocument.doc_key == resolution_doc.key)).kind = 'eval_memory'
        seed_incident(s, 2, handoff={'precedent': {'doc': analysis.key}})
        seed_incident(s, 3, status='analyzing', age=0, closed=False)

    runner = engine()
    if resolution == 'excluded_source':
        runner.memory_sources = [memory.PAST_ANALYSIS]
    direct_hits = []
    runner._memory_precedent(SIGNATURE, direct_hits, iid=3, created_at=START)
    inherited_hits = []
    match = runner._inherit_precedent(3, VIEW, SIGNATURE, inherited_hits, signature_v2=SIGNATURE)
    expected_docs = set() if supersedes else {analysis.key}
    assert {hit['doc'] for hit in direct_hits} == {hit['doc'] for hit in inherited_hits} == expected_docs
    assert (match is None) is supersedes
