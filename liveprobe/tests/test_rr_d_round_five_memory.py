from dataclasses import replace

import pytest
from sqlalchemy import select

from app import db, resolution_memory as memory
from app.models import Action, RagChunk
from app.rag_ingest import Document, index_documents
from conftest import needs_db
from test_rr_d_analysis_headers import SAFE, analysis_text
from test_rr_d_memory import Embed, SIGNATURE, START, engine, seed_incident


@needs_db
@pytest.mark.parametrize('valid_observation', [False, True])
def test_low_similarity_observation_overrides_analysis_only_with_current_recovery(db_url, valid_observation):
    different_signature = ['storage_pool_exhausted', 'signal:Y']
    with db.session() as s:
        incident = seed_incident(s, 1, status='resolved', handoff={
            'signature': SIGNATURE,
            'root_cause_candidates': [{'cause': 'Container memory pressure slowed deployment'}],
            'recommended_steps': [SAFE],
        })
        action_type = 'rollout_restart' if valid_observation else 'pvc_reference_restore'
        s.add(Action(incident_id=1, type=action_type, target='dev/Deployment/inventory', params={},
                     policy_mode='auto', status='succeeded', executed=True))
        analysis = memory.analysis_document(s, incident)
        stale = Document(key='observed-1.md', title='Observed resolution 1', kind='past_incident',
                         source='observed-resolution', license='internal', source_uri='incident://1',
                         incident_id=1, text=memory.observed_memory_text(incident, 'rollout_restart', different_signature),
                         meta={'closed_at': incident.closed_at.isoformat(), 'signature': different_signature,
                               'action_type': 'rollout_restart'})
        assert index_documents(s, Embed(), [stale, analysis]).documents == 2

    hits = []
    engine()._memory_precedent(SIGNATURE, hits, iid=99, created_at=START)
    if valid_observation:
        assert hits == []
    else:
        assert hits[0]['doc'] == analysis.key
        assert hits[0]['memory']['steps'] == [SAFE]
        assert memory.precedent(hits, SIGNATURE)['source'] == memory.PAST_ANALYSIS


@pytest.mark.parametrize('case_id', ['C1', 'C2', 'C3', 'c9', 'C10', 'C3b', 'F4-01', 'N2_02', 'Ｃ３', 'C3가'])
def test_compound_case_labels_are_screened_out_of_both_analysis_fields(case_id):
    content = analysis_text(f'Pool pressure in {case_id}', [f'Compare {case_id} with the replicas', SAFE])
    assert 'cause (model output, unconfirmed): not recorded' in content
    assert memory.analysis_steps_of(content) == [SAFE]
    assert case_id not in content


@needs_db
def test_persisted_analysis_chunks_exclude_bare_compound_case_ids(db_url):
    with db.session() as s:
        incident = seed_incident(s, 1, handoff={
            'signature': SIGNATURE,
            'root_cause_candidates': [{'cause': 'Pool pressure after the C3 change'}],
            'recommended_steps': ['Compare C1 with the replicas', 'Recheck C2 against the timeline', SAFE],
        })
        analysis = memory.analysis_document(s, incident)
        old = replace(analysis, meta={**analysis.meta, 'memory_format': 5}, text=analysis.text.replace(
            'unconfirmed): not recorded', 'unconfirmed): Pool pressure after the C3 change', 1).replace(
            f'1. {SAFE}', f'1. Compare C1 with the replicas\n2. Recheck C2 against the timeline\n3. {SAFE}', 1))
        assert index_documents(s, Embed(), [old]).documents == 1
    with db.session() as s:
        assert index_documents(s, Embed(), memory.analysis_documents(s)).documents == 1
    with db.session() as s:
        chunks = list(s.scalars(select(RagChunk).where(RagChunk.doc == analysis.key, RagChunk.retired_at.is_(None))
                                .order_by(RagChunk.chunk_ix)))
        assert chunks and all(case_id not in chunk.content for case_id in ('C1', 'C2', 'C3') for chunk in chunks)
        assert 'cause (model output, unconfirmed): not recorded' in chunks[0].content
        assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == [SAFE]
