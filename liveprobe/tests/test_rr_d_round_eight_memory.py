import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, rag_cli, resolution_memory as memory
from app.models import AgentRun, RagChunk, RagDocument
from app.rag import chunk_markdown
from app.rag_ingest import index_documents
from conftest import needs_db
from test_agent_groups import Fake, good, run, verifier
from test_rr_d_analysis_headers import SAFE, analysis_text
from test_rr_d_memory import Embed, START, VIEW, engine, seed_incident

SYNTHETIC_CAUSE_VALUE = 'k8Qz3Nw2_C4x-R7p' * 4
SYNTHETIC_STEP_VALUE = SYNTHETIC_CAUSE_VALUE[::-1]
LONG_WORD = 'electroencephalographically'


def test_analysis_screen_drops_prefixless_mixed_tokens_and_keeps_plain_words():
    body = analysis_text(f'Copied {SYNTHETIC_CAUSE_VALUE}.', [
        f'Inspect ({SYNTHETIC_STEP_VALUE})',
        f'Inspect {SYNTHETIC_STEP_VALUE[:32]}',
        f'Inspect {SYNTHETIC_STEP_VALUE[:31]}',
        f'Inspect {LONG_WORD}',
    ])
    chunks = chunk_markdown('analysis-1.md', body)
    assert 'cause (model output, unconfirmed): not recorded' in body
    assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == [
        f'Inspect {SYNTHETIC_STEP_VALUE[:31]}', f'Inspect {LONG_WORD}',
    ]


@needs_db
def test_prefixless_credentials_are_excluded_from_index_and_audited_by_chunk_id(db_url, monkeypatch, capsys):
    cause = f'Copied {SYNTHETIC_CAUSE_VALUE}'
    step = f'Inspect {SYNTHETIC_STEP_VALUE}'
    safe_steps = [
        SAFE,
        'Examine the inventory readiness history and compare it with the current observations. '
        'Check whether the recent configuration change coincides with the reported symptoms.',
        'Compare the current deployment with the previously observed deployment. '
        'Confirm whether both revisions show the same restart pattern under similar load.',
    ]
    clean_text = analysis_text(None, safe_steps)
    with db.session() as s:
        incident = seed_incident(s, 1, handoff={
            'signature': [], 'root_cause_candidates': [{'cause': cause}],
            'recommended_steps': [*safe_steps, step],
        })
        doc = memory.analysis_document(s, incident)
        assert index_documents(s, Embed(), [doc]).documents == 1

    def active_chunks(session):
        return list(session.scalars(select(RagChunk).where(
            RagChunk.doc == doc.key, RagChunk.retired_at.is_(None)).order_by(RagChunk.chunk_ix)))

    with db.session() as s:
        chunks = active_chunks(s)
        assert 'cause (model output, unconfirmed): not recorded' in chunks[0].content
        assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == safe_steps
        assert all(value not in ''.join(chunk.content for chunk in chunks)
                   for value in (SYNTHETIC_CAUSE_VALUE, SYNTHETIC_STEP_VALUE))
        legacy_text = clean_text.replace('not recorded\nverifier:', f'{cause}\nverifier:') + f'4. {step}\n'
        legacy = replace(doc, text=legacy_text, meta={**doc.meta, 'memory_format': 7})
        assert index_documents(s, Embed(), [legacy]).documents == 1
        document_id = s.scalar(select(RagDocument.id).where(RagDocument.doc_key == doc.key))
        chunks = active_chunks(s)
        affected = [next(chunk.id for chunk in chunks if value in chunk.content)
                    for value in (SYNTHETIC_CAUSE_VALUE, SYNTHETIC_STEP_VALUE)]
        assert len(set(affected)) == 2

    monkeypatch.setattr(rag_cli, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: db_url))
    monkeypatch.setattr(rag_cli, 'FastEmbedder', lambda *args: pytest.fail('Audit must not instantiate the embedder'))
    monkeypatch.setattr(sys, 'argv', ['rag_cli', 'audit-analyses'])
    rag_cli.main()
    assert json.loads(capsys.readouterr().out) == [
        {'document_id': document_id, 'incident_id': 1, 'chunk_ids': affected},
    ]
    with db.session() as s:
        assert [chunk.id for chunk in active_chunks(s)] == affected
        assert index_documents(s, Embed(), memory.analysis_documents(s)).documents == 1
    rag_cli.main()
    assert json.loads(capsys.readouterr().out) == []


@needs_db
def test_citation_rejected_supported_round_refreshes_and_cannot_be_inherited(db_url):
    bad_verifier = verifier()
    bad_verifier['evidence'] = [
        {'ref': 'E2_pods', 'quote': 'The pod reported a synthetic exit code', 'supports': 'OOMKilled'},
    ]
    rejected, _, _ = run('NORMAL', Fake({'group_verifier': bad_verifier}))
    assert rejected['status'] == 'unverified'
    assert rejected['verification']['verdict'] == 'supported'
    assert rejected['verification']['citations']['forged_quotes']
    assert rejected['recommended_steps']

    past_signature = ['oom_killed', 'feature:recent_rollout', 'signal:X']
    current_signature = ['oom_killed', 'feature:crashloop', 'signal:X']
    assert memory.similarity(current_signature, past_signature) == pytest.approx(1 / 3)
    with db.session() as s:
        past = seed_incident(s, 1, age=45, handoff={
            'workflow_status': rejected['status'], 'verification': rejected['verification'],
            'root_cause_candidates': rejected['root_cause_candidates'], 'recommended_steps': rejected['recommended_steps'],
            'signature': past_signature, 'signature_v2': past_signature,
        })
        # The group's failed verification can discard the handoff's candidates. The indexer also reads the role output.
        s.add(AgentRun(incident_id=past.id, role=rejected['primary_role'], provider='fake', model='test',
                       status='succeeded', output=good()))
        doc = memory.analysis_document(s, past)
        legacy = replace(doc, text=doc.text.replace('unconfirmed', 'verifier_supported'),
                         meta={**doc.meta, 'memory_format': 7, 'confirmation': 'verifier_supported'})
        assert index_documents(s, Embed(), [legacy]).documents == 1
        seed_incident(s, 2, handoff={'precedent': {'doc': doc.key}})
        seed_incident(s, 3, age=0, status='analyzing', closed=False)

    runner = engine()
    inherited_hits = []
    assert runner._inherit_precedent(3, VIEW, current_signature, inherited_hits,
                                     signature_v2=current_signature) is None
    assert inherited_hits == []

    with db.session() as s:
        assert index_documents(s, Embed(), memory.analysis_documents(s)).documents == 1

    inherited = runner._inherit_precedent(3, VIEW, current_signature, inherited_hits,
                                          signature_v2=current_signature)
    assert inherited is None
    assert inherited_hits == []
    assert memory.precedent_checks(inherited, inherited_hits) is None

    direct_hits = []
    runner._memory_precedent(past_signature, direct_hits, signature_v2=past_signature, iid=3, created_at=START)
    match = memory.precedent(direct_hits, past_signature, current_v2=past_signature)
    assert match['doc'] == doc.key and match['confirmation'] == 'unconfirmed'
    assert memory.precedent_checks(match, direct_hits) is None
