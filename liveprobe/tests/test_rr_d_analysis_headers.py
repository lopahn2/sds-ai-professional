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

CAUSE_HEADER = 'x-liveprobe-local-read: synthetic-cause-marker'
STEP_HEADER = 'X-LiveProbe-Local-Read: synthetic-step-marker'
SAFE = 'Check the current pod readiness'


def analysis_text(cause, steps):
    return memory.analysis_memory_text(
        SimpleNamespace(id=1, namespace='dev', workload='inventory', signal_reasons=[]),
        signature_tokens=[], analysis_tokens=[], confirmation='unconfirmed', level='NORMAL', cause=cause,
        verdict=None, action_type=None, action_status=None, steps=steps,
    )


@pytest.mark.parametrize('name', ['x-liveprobe-local-read', 'X-LiveProbe-Trace', 'customAUTHHint',
    'X-Service-Token-Value', 'X-Secret-Marker', 'X-Monkey-Value', 'My-Session-Id', 'Trace-Cookie-Value'])
def test_credential_headers_are_screened_from_analysis_causes_and_steps(name):
    value = f'The response shows {name}: synthetic-header-value'
    text = analysis_text(value, [value, SAFE])
    chunks = chunk_markdown('analysis-1.md', text)
    assert all(name not in chunk.content and 'synthetic-header-value' not in chunk.content for chunk in chunks)
    assert 'cause (model output, unconfirmed): not recorded' in text
    assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == [SAFE]
    assert memory._analysis_line('Readiness: inspect the recorded probes', 100) == 'Readiness: inspect the recorded probes'


def legacy_text(clean):
    return clean.replace('not recorded\nverifier:', CAUSE_HEADER + '\nverifier:', 1).replace(
        f'1. {SAFE}', f'1. {STEP_HEADER}\n2. {SAFE}', 1)


def test_legacy_header_audit_marks_both_fields_across_chunk_boundaries():
    # Put the cause and step into separate chunks so missing either screen changes the result.
    clean = analysis_text(None, [SAFE])
    text = legacy_text(clean).replace(CAUSE_HEADER, 'Look at ' + 'a' * 245 + ' ' + CAUSE_HEADER)
    chunks = [SimpleNamespace(**vars(chunk), id=i)
              for i, chunk in enumerate(chunk_markdown('analysis-1.md', text), 1)]
    assert len(chunks) == 2 and CAUSE_HEADER in chunks[0].content and STEP_HEADER in chunks[1].content
    assert memory._unsafe_analysis_chunk_ids(chunks) == [1, 2]


@needs_db
def test_index_and_audit_exclude_liveprobe_credentials_in_cause_and_steps(db_url, monkeypatch, capsys):
    handoff = {'root_cause_candidates': [{'cause': CAUSE_HEADER}], 'recommended_steps': [STEP_HEADER, SAFE],
               'signature': []}
    with db.session() as s:
        doc = memory.analysis_document(s, seed_incident(s, 1, handoff=handoff))
        assert index_documents(s, Embed(), [doc]).documents == 1
    with db.session() as s:
        chunks = list(s.scalars(select(RagChunk).where(RagChunk.doc == doc.key).order_by(RagChunk.chunk_ix)))
        assert chunks and all('liveprobe-local-read' not in c.content.lower() and 'synthetic-' not in c.content
                              for c in chunks)
        assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == [SAFE]
        old = replace(doc, text=legacy_text(doc.text), meta={**doc.meta, 'memory_format': 3})
        assert index_documents(s, Embed(), [old]).documents == 1
    with db.session() as s:
        document_id = s.scalar(select(RagDocument.id).where(RagDocument.doc_key == doc.key))
        affected = list(s.scalars(select(RagChunk.id).where(RagChunk.doc == doc.key, RagChunk.retired_at.is_(None))
                                  .order_by(RagChunk.chunk_ix)))
        assert affected

    monkeypatch.setattr(rag_cli, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: db_url))
    monkeypatch.setattr(rag_cli, 'FastEmbedder', lambda *args: pytest.fail('Audit must not instantiate the embedder'))
    monkeypatch.setattr(sys, 'argv', ['rag_cli', 'audit-analyses'])
    rag_cli.main()
    output = capsys.readouterr().out
    assert json.loads(output) == [{'document_id': document_id, 'incident_id': 1, 'chunk_ids': affected}]
    assert 'liveprobe-local-read' not in output.lower() and 'synthetic-' not in output
    with db.session() as s:
        assert s.get(RagDocument, document_id).meta['memory_format'] == 3
        assert all(s.get(RagChunk, cid).retired_at is None for cid in affected)
        assert index_documents(s, Embed(), memory.analysis_documents(s)).documents == 1
    rag_cli.main()
    assert json.loads(capsys.readouterr().out) == []
