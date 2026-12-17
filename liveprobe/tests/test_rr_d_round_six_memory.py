from dataclasses import replace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app import db, resolution_memory as memory, router
from app.evidence import Bundle
from app.models import RagChunk, RoutingDecision
from app.rag import chunk_markdown
from app.rag_ingest import index_documents
from conftest import needs_db
from test_rr_d_analysis_headers import SAFE, analysis_text
from test_rr_d_memory import Embed, SIGNATURE, START, VIEW, engine, seed_incident


@needs_db
def test_run_group_inheritance_uses_latest_v2_for_confirmed_analysis(db_url, monkeypatch):
    from app import engine as engine_module

    stored = {'image_pull_failing': True}
    latest = {'image_pull_failing': False, 'crashloop': True, 'oom_killed': True, 'latency_signal': True}
    with db.session() as s:
        previous = seed_incident(s, 1, age=45, handoff={
            'signature': SIGNATURE, 'workflow_status': 'verified',
            'root_cause_candidates': [{'cause': 'CPU saturation'}],
        })
        seed_incident(s, 2, handoff={'precedent': {'doc': 'analysis-1.md'}})
        seed_incident(s, 3, status='analyzing', age=0, closed=False)
        for iid in (1, 3):
            s.add(RoutingDecision(incident_id=iid, level='NORMAL', workflow='test', rationale='test',
                                  decided_by='rules', features=stored))
        document = memory.analysis_document(s, previous)
        assert document.meta['confirmation'] == 'verifier_supported'
        assert index_documents(s, Embed(), [document]).documents == 1

    stored_v2 = memory.analysis_signature(SIGNATURE, stored)
    latest_v2 = memory.analysis_signature(SIGNATURE, latest)
    previous_v2 = document.meta['analysis_signature']
    assert memory.similarity(stored_v2, previous_v2) == 1.0
    assert memory.similarity(latest_v2, previous_v2) == 0.2

    runner = engine()
    old_hits = []
    inherited = runner._inherit_precedent(3, VIEW, SIGNATURE, old_hits, signature_v2=stored_v2)
    assert inherited['doc'] == document.key and old_hits

    runner.capture = {}
    monkeypatch.setattr(engine_module, 'run_group', Mock(return_value={'status': 'handed_off'}))
    monkeypatch.setattr(runner, '_save_remediation', Mock())
    remember = Mock()
    monkeypatch.setattr(runner, '_remember_analysis', remember)
    bundle = Bundle('dev', 'inventory', findings=[{'kind': 'cpu_limit_binding'}])
    monkeypatch.setattr(runner, '_observe_recovery', Mock(return_value=(True, bundle)))
    decision = router.Decision('NORMAL', router.WORKFLOW['NORMAL'], latest, 'Fresh observation', 1.0, 'rules')
    runner._run_group(3, decision, bundle, {**VIEW, 'signals': ['X']})
    assert not runner.capture['store'].rag
    assert 'precedent' not in remember.call_args.args[2]


DISRUPTED_TOKEN = 'ghp_!' + 'Z' * 36


@pytest.mark.parametrize('cause,step', [
    (f'Copy {DISRUPTED_TOKEN}', f'Check {DISRUPTED_TOKEN}'),
    ('a' * 297 + ' C3zzz', 'a' * 197 + ' C3zzz'),
])
def test_analysis_screens_forbidden_patterns_created_by_cleaning(cause, step):
    body = analysis_text(cause, [step, SAFE])
    chunks = chunk_markdown('analysis-1.md', body)
    assert 'cause (model output, unconfirmed): not recorded' in body
    assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == [SAFE]


@needs_db
def test_index_refresh_removes_tokens_created_by_cleaning_from_active_chunks(db_url):
    with db.session() as s:
        incident = seed_incident(s, 1, handoff={
            'signature': SIGNATURE,
            'root_cause_candidates': [{'cause': f'Copy {DISRUPTED_TOKEN}'}],
            'recommended_steps': [f'Check {DISRUPTED_TOKEN}', SAFE],
        })
        document = memory.analysis_document(s, incident)
        active_token = DISRUPTED_TOKEN.replace('!', '')
        old = replace(document, meta={**document.meta, 'memory_format': 6}, text=analysis_text(
            None, [SAFE]).replace('not recorded\nverifier:', f'Copy {active_token}\nverifier:', 1).replace(
                f'1. {SAFE}', f'1. Check {active_token}\n2. {SAFE}', 1))
        assert index_documents(s, Embed(), [old]).documents == 1
    with db.session() as s:
        assert index_documents(s, Embed(), memory.analysis_documents(s)).documents == 1
    with db.session() as s:
        chunks = list(s.scalars(select(RagChunk).where(RagChunk.doc == document.key, RagChunk.retired_at.is_(None))
                                .order_by(RagChunk.chunk_ix)))
    assert chunks and all('ghp_' not in chunk.content for chunk in chunks)
    assert 'cause (model output, unconfirmed): not recorded' in chunks[0].content
    assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == [SAFE]
