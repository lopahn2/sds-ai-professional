from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, resolution_memory as memory
from app.agent_groups import EvidenceStore, check_citations
from app.analysis_context import rag_usage
from app.config import AppConfig
from app.engine import Engine
from app.models import Action, Incident, RagChunk, RagDocument, RoutingDecision, Setting
from app.rag import chunk_markdown
from app.rag_ingest import index_documents
from conftest import needs_db

START = datetime(2026, 11, 29, 1, tzinfo=timezone.utc)
SIGNATURE = ['cpu_limit_binding', 'signal:X']
VIEW = {'namespace': 'dev', 'workload': 'inventory', 'created_at': START.isoformat()}


class Embed:
    def embed(self, texts):
        return [[1.0] + [0.0] * 383 for _ in texts]


def seed_incident(s, iid, *, status='handed_off', age=30, closed=True, handoff=None):
    created = START - timedelta(minutes=age)
    s.add(Incident(id=iid, fingerprint=f'rr-d/{iid}', status=status, namespace='dev', workload='inventory',
                   created_at=created, closed_at=created + timedelta(minutes=1) if closed else None,
                   handoff=handoff, signal_reasons=['X']))
    s.flush()
    return s.get(Incident, iid)


def engine():
    return Engine(AppConfig(), None, None, None, None)


UNSAFE = [
    'Synthetic token copied ' + 'ghp_' + 'A' * 36,
    'Check authorization ' + 'github_pat_' + 'B' * 60,
    'Pool pressure\n2026-11-29T09:01:02Z ERROR synthetic copied log',
    'Synthetic copied log: [WARN] lease expired',
    'Ground truth for F4-01 in the synthetic evaluation',
    'Copied setting value from /synthetic/config',
    'Command argument replicas=12345',
    'pool pressure ' + 'x' * 400 + ' --synthetic-flag',
]


@pytest.mark.parametrize('text', UNSAFE)
def test_past_analysis_screens_cause_and_steps_before_chunking(text):
    inc = SimpleNamespace(id=1, namespace='dev', workload='inventory', signal_reasons=['X'])
    body = memory.analysis_memory_text(inc, signature_tokens=SIGNATURE, analysis_tokens=SIGNATURE,
                                       confirmation='unconfirmed', level='NORMAL', cause=text, verdict=None,
                                       action_type=None, action_status=None, steps=[text, 'Check\n pool pressure'])
    chunks = chunk_markdown('analysis-1.md', body)
    assert 'cause (model output, unconfirmed): not recorded' in chunks[0].content
    assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == ['Check pool pressure']
    assert all('Synthetic' not in chunk.content and 'synthetic' not in chunk.content for chunk in chunks)


def test_best_memory_requires_actual_closure_for_all_sources():
    for source in memory.PRECEDENT_SOURCES:
        document = {'doc': 'one', 'source': source, 'signature': SIGNATURE, 'analysis_signature': SIGNATURE}
        assert memory.best_memory([document], SIGNATURE) is None
        assert memory.best_memory([{**document, 'closed_at': START.isoformat()}], SIGNATURE, created_at=START) is None
        row = SimpleNamespace(doc_key='one', kind='past_incident', source=source, incident_id=1,
                              meta={'closed_at': START.isoformat(), 'memory_format': memory.ANALYSIS_MEMORY_FORMAT})
        assert memory.memory_candidate(row, None) is None
        assert memory.memory_candidate(row, START + timedelta(minutes=1)) is None
        assert memory.memory_candidate(row, START)['closed_at'] == START.isoformat()


@needs_db
@pytest.mark.parametrize('rule', ['v2_threshold', 'kill_switch', 'resolution_only', 'empty_sources', 'visible_kind',
                                  'unclosed', 'after_start', 'self_reference'])
def test_inherited_analysis_rechecks_current_document_policy(db_url, rule):
    features = {'image_pull_failing': True, 'oom_killed': True, 'latency_signal': True, 'crashloop': True}
    runner = engine()
    with db.session() as s:
        source_id = 3 if rule == 'self_reference' else 1
        inc = seed_incident(s, source_id, closed=rule != 'unclosed', age=0 if rule == 'after_start' else 45,
                            handoff={'signature': SIGNATURE, 'workflow_status': 'verified',
                                     'root_cause_candidates': [{'cause': 'Pool saturation'}]})
        if rule != 'v2_threshold':
            s.add(RoutingDecision(incident_id=source_id, level='NORMAL', workflow='test', rationale='test',
                                  decided_by='test', features=features))
        doc = memory.analysis_document(s, inc)
        index_documents(s, Embed(), [doc])
        seed_incident(s, 2, handoff={'precedent': {'doc': doc.key, 'signature': SIGNATURE, 'verified': True}})
        if source_id != 3:
            seed_incident(s, 3, status='analyzing', age=0, closed=False)
        s.add(RoutingDecision(incident_id=3, level='NORMAL', workflow='test', rationale='test',
                              decided_by='test', features=features))
        if rule == 'kill_switch':
            s.add(Setting(key=memory.SETTING_PAST_ANALYSIS, value={'enabled': False}))
        if rule == 'visible_kind':
            s.scalar(select(RagDocument).where(RagDocument.doc_key == doc.key)).kind = 'eval_memory'
    if rule == 'resolution_only':
        runner.memory_sources = list(memory.RESOLUTION_SOURCES)
    if rule == 'empty_sources':
        runner.memory_sources = []
    hits = []
    assert runner._inherit_precedent(3, VIEW, SIGNATURE, hits,
                                     signature_v2=memory.analysis_signature(SIGNATURE, features)) is None
    assert hits == []


@needs_db
def test_recovery_review_is_indexed_but_ineligible_and_legacy_analysis_waits_for_refresh(db_url):
    with db.session() as s:
        inc = seed_incident(s, 1, status='recovery_review', closed=False, handoff={
            'signature': SIGNATURE, 'root_cause_candidates': [{'cause': 'Pool saturation'}]})
        document = memory.analysis_documents(s)[0]
        assert document.meta['closed_at'] is None
        document.meta.pop('memory_format')
        document.meta['closed_at'] = inc.updated_at.isoformat()
        index_documents(s, Embed(), [document])
    runner = engine()
    hits = []
    runner._memory_precedent(SIGNATURE, hits, iid=99, created_at=START + timedelta(days=999))
    assert hits == []
    with db.session() as s:
        memory.analysis_documents(s)
        refreshed = s.scalar(select(RagDocument).where(RagDocument.doc_key == document.key))
        assert refreshed.meta['memory_format'] == memory.ANALYSIS_MEMORY_FORMAT
        assert refreshed.meta['closed_at'] is None


@needs_db
def test_clean_values_are_indexed_and_action_result_differs_from_confirmation(db_url):
    with db.session() as s:
        for iid, last in ((1, 'rolled_back'), (2, 'indeterminate')):
            inc = seed_incident(s, iid, status='resolved', handoff={
                'root_cause_candidates': [{'cause': UNSAFE[iid - 1]}],
                'recommended_steps': [*UNSAFE, 'Check deployment readiness'], 'signature': SIGNATURE})
            s.add(Action(incident_id=iid, type='rollout_restart', target='dev/Deployment/inventory',
                         params={}, policy_mode='auto', status='succeeded', executed=True))
            s.flush()
            s.add(Action(incident_id=iid, type='scale', target='dev/Deployment/inventory', params={},
                         policy_mode='auto', status=last, executed=True))
            s.flush()
            doc = memory.analysis_document(s, inc)
            assert doc.meta['confirmation'] == 'auto_fix_observed' and doc.meta['action_type'] == 'scale'
            index_documents(s, Embed(), [doc])
        assert [doc.meta['action_type'] for doc in memory.observed_resolution_documents(s)] == [
            'rollout_restart', 'rollout_restart']
        texts = {row.doc: row.content for row in s.scalars(select(RagChunk))}
        for iid, result in ((1, 'rolled_back'), (2, 'indeterminate')):
            content = texts[f'analysis-{iid}.md']
            assert f'-> {result}' in content
            assert 'Check deployment readiness' in content
            assert all(fragment not in content for fragment in ('ghp_', 'github_pat_', 'synthetic', 'F4-01', '12345'))


def long_analysis():
    signature = [f'{name}_' + 'x' * 65 for name in ('cpu', 'image', 'network', 'restart')]
    steps = [f'Check resource condition {i} ' + 'state conditions and observed recovery ' * 3
             + ('with a final distinctive observation' if i == 5 else 'against fresh evidence') for i in range(6)]
    return signature, steps


def test_multichunk_precedent_reconstructs_steps_and_cites_the_matching_chunk():
    signature, steps = long_analysis()
    inc = SimpleNamespace(id=1, namespace='dev', workload='inventory', signal_reasons=['X'])
    document = SimpleNamespace(id=1, source=memory.PAST_ANALYSIS, source_uri='incident://1',
                               license='internal', attribution=None)
    body = memory.analysis_memory_text(inc, signature_tokens=signature, analysis_tokens=signature,
                                       confirmation='verifier_supported', level='NORMAL', cause='Pool saturation',
                                       verdict='supported', action_type=None, action_status=None, steps=steps)
    raw_chunks = chunk_markdown('analysis-1.md', body)
    chunks = [SimpleNamespace(**vars(c), id=100 + i, locator=f'chunk-{i}') for i, c in enumerate(raw_chunks)]
    assert len(chunks) >= 3 and not any('analysis_signature: ' + ' '.join(signature) in c.content for c in chunks)
    session = SimpleNamespace(scalars=lambda statement: chunks)
    hits = Engine._memory_reference(session, document, {'signature': signature, 'analysis_signature': signature,
                                                       'confirmation': 'verifier_supported'}, 1)
    match = memory.precedent(hits, signature, current_v2=signature)
    assert match['ref'] == 'R1' and match['confirmation'] == 'verifier_supported'
    assert memory.precedent_checks(match, hits)['items'] == steps
    phrase = 'final distinctive observation'
    late = next(hit for hit in hits if phrase in hit['content'])
    assert late['chunk_id'] != hits[0]['chunk_id'] and phrase in chunks[late['chunk_id'] - 100].content
    store = EvidenceStore({}, hits)
    output = {'evidence': [{'ref': late['ref'], 'quote': phrase}]}
    assert check_citations(store, output).clean
    assert not check_citations(store, {'evidence': [{'ref': 'R1', 'quote': phrase}]}).clean
    assert rag_usage(hits, store.view(()), output)['cited'] == [late['ref']]


@needs_db
def test_indexed_multichunk_precedent_obeys_time_id_and_switch(db_url):
    signature, steps = long_analysis()
    with db.session() as s:
        inc = seed_incident(s, 1, handoff={'signature': signature, 'workflow_status': 'verified',
                            'root_cause_candidates': [{'cause': 'Pool saturation'}], 'recommended_steps': steps})
        index_documents(s, Embed(), [memory.analysis_document(s, inc)])
        seed_incident(s, 2, handoff={'precedent': {'doc': 'analysis-1.md'}})
        seed_incident(s, 3, status='analyzing', age=0, closed=False)
    runner = engine()
    hits = []
    runner._memory_precedent(signature, hits, iid=3, created_at=START)
    match = memory.precedent(hits, signature)
    assert match and memory.precedent_checks(match, hits)['items'] == steps
    inherited_hits = []
    inherited = runner._inherit_precedent(3, VIEW, signature, inherited_hits, signature_v2=signature)
    assert inherited and inherited['source'] == memory.PAST_ANALYSIS and inherited['confirmation'] == 'verifier_supported'
    assert memory.precedent_checks(inherited, inherited_hits)['items'] == steps
    last = next(hit for hit in hits if 'final distinctive observation' in hit['content'])
    with db.session() as s:
        assert s.get(RagChunk, last['chunk_id']).content == last['content']
    for iid, when in ((1, START), (3, START - timedelta(hours=1))):
        absent = []
        runner._memory_precedent(signature, absent, iid=iid, created_at=when)
        assert not absent
    with db.session() as s:
        s.add(Setting(key=memory.SETTING_PAST_ANALYSIS, value={'enabled': False}))
    disabled = []
    runner._memory_precedent(signature, disabled, iid=3, created_at=START)
    assert not disabled
