from dataclasses import replace
import json
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, rag_cli, resolution_memory as memory
from app.models import RagChunk, RagDocument
from app.rag import chunk_markdown
from app.rag_ingest import index_documents
from conftest import needs_db
from test_rr_d_memory import Embed, seed_incident

SLACK_TOKEN = 'xoxb-' + '111111111111-222222222222-' + 'A' * 24
UNSAFE = ['[inventory] ERROR connection refused (repeated 2 times)',
          '[inventory] connection refused', '[inventory previous container] connection refused',
          'ERROR connection refused', SLACK_TOKEN]
SAFE_STEP = 'Check whether the connection limit is reached'


def handoff(unsafe):
    return {'root_cause_candidates': [{'cause': unsafe}], 'recommended_steps': [unsafe, SAFE_STEP], 'signature': []}


@pytest.mark.parametrize('unsafe', UNSAFE)
def test_collector_lines_and_standalone_slack_tokens_are_screened_from_both_memory_fields(unsafe):
    text = memory.analysis_memory_text(
        SimpleNamespace(id=1, namespace='dev', workload='inventory', signal_reasons=[]),
        signature_tokens=[], analysis_tokens=[], confirmation='unconfirmed', level='NORMAL', cause=unsafe,
        verdict=None, action_type=None, action_status=None, steps=[unsafe, SAFE_STEP],
    )
    chunks = chunk_markdown('analysis-1.md', text)
    assert all(unsafe not in chunk.content for chunk in chunks)
    assert 'cause (model output, unconfirmed): not recorded' in text
    assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == [SAFE_STEP]


@needs_db
@pytest.mark.parametrize('unsafe', UNSAFE)
def test_indexed_analysis_chunks_exclude_collector_lines_and_slack_tokens(db_url, unsafe):
    with db.session() as s:
        doc = memory.analysis_document(s, seed_incident(s, 1, handoff=handoff(unsafe)))
        assert index_documents(s, Embed(), [doc]).documents == 1
    with db.session() as s:
        chunks = list(s.scalars(select(RagChunk).where(RagChunk.doc == doc.key).order_by(RagChunk.chunk_ix)))
        assert chunks and all(unsafe not in c.content for c in chunks)
        assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == [SAFE_STEP]


def legacy_text(doc, unsafe):
    header, _, tail = doc.text.partition('not recorded\nverifier:')
    capacity = 500 - len(f'[{doc.key}]\n')
    padding = capacity - len(header) % capacity - 4
    return header + 'z' * padding + ' ' + unsafe + '\nverifier:' + tail


def test_memory_audit_reassembles_unsafe_fields_across_chunk_boundaries():
    doc = SimpleNamespace(key='analysis-1.md', text=memory.analysis_memory_text(
        SimpleNamespace(id=1, namespace='dev', workload='inventory', signal_reasons=[]),
        signature_tokens=[], analysis_tokens=[], confirmation='unconfirmed', level='NORMAL', cause=SLACK_TOKEN,
        verdict=None, action_type=None, action_status=None, steps=[SAFE_STEP],
    ))
    chunks = [SimpleNamespace(**vars(chunk), id=i)
              for i, chunk in enumerate(chunk_markdown(doc.key, legacy_text(doc, SLACK_TOKEN)), 1)]
    assert len(chunks) == 2 and all('xoxb-' not in chunk.content for chunk in chunks)
    assert memory._unsafe_analysis_chunk_ids(chunks) == [1, 2]


@needs_db
def test_audit_analyses_reports_active_unsafe_chunks_by_id_without_writes_or_text(db_url, monkeypatch, capsys):
    with db.session() as s:
        doc = memory.analysis_document(s, seed_incident(s, 1, handoff=handoff(SLACK_TOKEN)))
        legacy = replace(doc, text=legacy_text(doc, SLACK_TOKEN), meta={**doc.meta, 'memory_format': 2})
        assert index_documents(s, Embed(), [legacy]).documents == 1
    with db.session() as s:
        row = s.scalar(select(RagDocument).where(RagDocument.doc_key == doc.key))
        document_id = row.id
        chunks = list(s.scalars(select(RagChunk).where(RagChunk.doc == doc.key).order_by(RagChunk.chunk_ix)))
        chunk_ids = [c.id for c in chunks]
        assert len(chunk_ids) == 2
        assert all('xoxb-' not in c.content for c in chunks)

    monkeypatch.setattr(rag_cli, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: db_url))
    monkeypatch.setattr(rag_cli, 'FastEmbedder', lambda *args: pytest.fail('Audit must not instantiate the embedder'))
    monkeypatch.setattr(sys, 'argv', ['rag_cli', 'audit-analyses'])
    rag_cli.main()
    output = capsys.readouterr().out
    assert SLACK_TOKEN not in output and 'xoxb-' not in output
    assert json.loads(output) == [{'document_id': document_id, 'incident_id': 1, 'chunk_ids': chunk_ids}]
    with db.session() as s:
        assert s.get(RagDocument, document_id).meta['memory_format'] == 2
        assert all(s.get(RagChunk, cid).retired_at is None for cid in chunk_ids)
        assert index_documents(s, Embed(), memory.analysis_documents(s)).documents == 1
    rag_cli.main()
    assert json.loads(capsys.readouterr().out) == []
