import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, rag_cli, resolution_memory as memory
from app.models import AgentRun, RagChunk, RagDocument
from app.rag_ingest import index_documents
from conftest import needs_db
from test_agent_groups import Fake, good, run, verifier
from test_rr_d_analysis_headers import SAFE, analysis_text
from test_rr_d_memory import Embed, VIEW, engine, seed_incident


SYNTHETIC_VALUE = 'qVz_XrLm-NsTpYuK' * 4


def test_analysis_screen_drops_long_single_class_tokens_at_forty_characters():
    body = analysis_text(f'Copied {SYNTHETIC_VALUE}.', [
        f'Inspect {SYNTHETIC_VALUE[:39]}',
        f'Inspect {SYNTHETIC_VALUE[:40]}',
        f'Inspect {"a" * 40}',
    ])
    assert 'cause (model output, unconfirmed): not recorded' in body
    assert memory.analysis_steps_of(body) == [f'Inspect {SYNTHETIC_VALUE[:39]}']


@needs_db
def test_digitless_urlsafe_value_is_removed_from_index_and_audited_by_ids(db_url, monkeypatch, capsys):
    cause = f'Copied {SYNTHETIC_VALUE}'
    step = f'Inspect {SYNTHETIC_VALUE[::-1]}'
    safe_steps = [
        SAFE,
        'Examine the inventory readiness history and compare it with the current observations. '
        'Check whether the recent configuration change coincides with the reported symptoms.',
        'Compare the current deployment with the previously observed deployment. '
        'Confirm whether both revisions show the same restart pattern under similar load.',
    ]
    with db.session() as s:
        incident = seed_incident(s, 1, handoff={
            'signature': [], 'root_cause_candidates': [{'cause': cause}],
            'recommended_steps': [*safe_steps, step],
        })
        closed_at = incident.closed_at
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
                   for value in (SYNTHETIC_VALUE, SYNTHETIC_VALUE[::-1]))
        legacy_text = doc.text.replace('not recorded\nverifier:', f'{cause}\nverifier:')
        legacy = replace(doc, text=f'{legacy_text}4. {step}\n', meta={**doc.meta, 'memory_format': 8})
        assert index_documents(s, Embed(), [legacy]).documents == 1
        row = s.scalar(select(RagDocument).where(RagDocument.doc_key == doc.key))
        assert memory.memory_candidate(row, closed_at) is None
        chunks = active_chunks(s)
        chunk_ids = [next(chunk.id for chunk in chunks if value in chunk.content)
                     for value in (SYNTHETIC_VALUE, SYNTHETIC_VALUE[::-1])]
        assert len(set(chunk_ids)) == 2
        document_id = row.id

    monkeypatch.setattr(rag_cli, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: db_url))
    monkeypatch.setattr(rag_cli, 'FastEmbedder', lambda *args: pytest.fail('Audit must not instantiate the embedder'))
    monkeypatch.setattr(sys, 'argv', ['rag_cli', 'audit-analyses'])
    rag_cli.main()
    assert json.loads(capsys.readouterr().out) == [
        {'document_id': document_id, 'incident_id': 1, 'chunk_ids': chunk_ids},
    ]
    with db.session() as s:
        assert index_documents(s, Embed(), memory.analysis_documents(s)).documents == 1
    rag_cli.main()
    assert json.loads(capsys.readouterr().out) == []


@needs_db
def test_verified_round_with_empty_steps_never_inherits_rejected_round_steps(db_url):
    rejected_step = 'Inspect memory usage from the earlier round'
    bad_verifier = verifier()
    bad_verifier['evidence'] = [
        {'ref': 'E2_pods', 'quote': 'The pod reported a synthetic exit code', 'supports': 'OOMKilled'},
    ]
    earlier_primary = good(recommended_steps=[rejected_step])
    rejected, _, _ = run('NORMAL', Fake({'k8s_analyst': earlier_primary, 'group_verifier': bad_verifier}))
    assert rejected['status'] == 'unverified'
    assert rejected['verification']['citations']['forged_quotes']
    assert rejected['recommended_steps'] == [rejected_step]
    latest_primary = good(recommended_steps=[])
    verified, _, _ = run('NORMAL', Fake({'k8s_analyst': latest_primary, 'group_verifier': verifier()}))
    assert verified['status'] == 'verified'
    assert verified['verification']['verdict'] == 'supported'
    assert verified['recommended_steps'] == []

    past_signature = ['oom_killed', 'feature:recent_rollout', 'signal:X']
    current_signature = ['oom_killed', 'feature:crashloop', 'signal:X']
    with db.session() as s:
        past = seed_incident(s, 1, age=45, handoff={
            'workflow_status': verified['status'], 'verification': verified['verification'],
            'root_cause_candidates': verified['root_cause_candidates'],
            'recommended_steps': verified['recommended_steps'],
            'signature': past_signature, 'signature_v2': past_signature,
        })
        for result, output in ((rejected, earlier_primary), (verified, latest_primary)):
            s.add(AgentRun(incident_id=past.id, role=result['primary_role'], provider='fake', model='test',
                           status='succeeded', output=output))
            s.flush()
        doc = memory.analysis_document(s, past)
        assert index_documents(s, Embed(), [doc]).documents == 1
        seed_incident(s, 2, handoff={'precedent': {'doc': doc.key}})
        seed_incident(s, 3, age=0, status='analyzing', closed=False)

    hits = []
    match = engine()._inherit_precedent(3, VIEW, current_signature, hits, signature_v2=current_signature)
    assert match['doc'] == doc.key and match['confirmation'] == 'verifier_supported'
    assert match['similarity'] == 0.33
    assert memory.precedent_checks(match, hits) is None
    with db.session() as s:
        chunks = list(s.scalars(select(RagChunk).where(RagChunk.doc == doc.key, RagChunk.retired_at.is_(None))))
        assert chunks and all(rejected_step not in chunk.content for chunk in chunks)
        assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == []


@needs_db
def test_handoff_steps_are_not_paired_with_a_standalone_verifier_verdict(db_url):
    with db.session() as s:
        past = seed_incident(s, 1, handoff={
            'root_cause_candidates': [{'cause': 'Pool saturation'}],
            'recommended_steps': [SAFE],
        })
        s.add(AgentRun(incident_id=past.id, role='group_verifier', provider='fake', model='test',
                       status='succeeded', output=verifier()))
        s.flush()
        doc = memory.analysis_document(s, past)
        assert 'verifier: none\n' in doc.text
        assert memory.analysis_steps_of(doc.text) == [SAFE]
