"""Closing-81: retrieved documents must not shorten the raw evidence a group role can re-read.

Seen 2026-12-16 (C4, RAG on): the coordinator and the verifier read every source within one fixed budget that the
retrieved documents shared. With documents the source excerpt lost the lines the conclusion cited, and the verifier
answered `insufficient`. The same incident without documents showed them.
"""
from unittest.mock import Mock

import pytest

from app import router
from app.agent_groups import ALL_E, GROUP_DOCUMENT_CHARS, EvidenceStore
from app.analysis_context import bounded_view, rag_usage
from app.evidence import Bundle

MARK = "UNIQUE-MIDDLE-LINE"


def _sources():
    # A long source whose decisive line sits in the middle, next to several shorter ones.
    long_source = {"head": "a" * 900, "middle": MARK, "tail": "b" * 900}
    return {"E1_deployment": {"name": "svc", "replicas": 1}, "E2_pods": [{"name": "svc-1", "ready": True}],
            "E7_error_logs": ["2026-01-01T00:00:00Z error one", "2026-01-01T00:01:00Z error two"],
            "E10_findings": [{"kind": "finding", "line": 7}], "E12_source": long_source}


def _hits(count=4, size=700):
    return [{"ref": f"R{n}", "source": f"doc-{n}.md", "locator": f"s{n}", "content": f"doc{n} " + "x" * size + f" end{n}"}
            for n in range(1, count + 1)]


def _rag(hits):
    return {hit["ref"]: hit for hit in hits}


def test_evidence_part_is_identical_with_and_without_documents():
    sources, hits = _sources(), _hits()
    alone = bounded_view(sources, {}, [], 2300)
    assert MARK in alone  # The evidence fits its budget when nothing else takes a share.
    shared = bounded_view(sources, _rag(hits), [], 2300)
    assert MARK not in shared and len(shared) <= 2300  # The old shared budget: the documents cut the source.
    separate = bounded_view(sources, _rag(hits), [], 2300, rag_limit=4000)
    assert separate.startswith(alone + "\n")
    documents = separate[len(alone) + 1:]
    assert len(documents) <= 4000 + 2300 - len(alone)
    assert all(f"[R{n}]" in documents and f"end{n}" in documents for n in range(1, 5))


def test_no_documents_gives_the_same_view_whatever_the_allowance():
    sources = _sources()
    for limit in (0, 40, 400, 2300, 12000):
        assert bounded_view(sources, {}, [], limit, rag_limit=4000) == bounded_view(sources, {}, [], limit)
    assert bounded_view({}, {}, [], 100, rag_limit=4000) == bounded_view({}, {}, [], 100) == "관측 근거 없음"
    errors = [{"source": "pods", "error": "timeout"}]
    assert bounded_view(sources, {}, errors, 2300, rag_limit=4000) == bounded_view(sources, {}, errors, 2300)


def test_documents_stay_within_their_own_allowance_and_evidence_within_its_own():
    sources, hits = _sources(), _hits(count=5, size=3000)
    alone = bounded_view(sources, {}, [], 1500)
    view = bounded_view(sources, _rag(hits), [], 1500, rag_limit=1000)
    assert view.startswith(alone + "\n") and len(alone) <= 1500
    documents = view[len(alone) + 1:]
    assert len(alone) >= 1490 and len(documents) <= 1000 + 1500 - len(alone)  # The evidence fills its own budget here.
    # Every document keeps its header, its start and its end, as the shared layout did.
    assert all(f"[R{n}] source=doc-{n}.md" in documents and f"doc{n} " in documents and f"end{n}" in documents
               for n in range(1, 6))
    assert rag_usage(hits, view, {})["delivered"] == ["R1", "R2", "R3", "R4", "R5"]


GOLDEN_SOURCES = {"E1_deployment": {"name": "svc", "replicas": 2}, "E7_error_logs": ["b late", "a early"],
                  "E12_source": {"text": "0123456789" * 12}}
GOLDEN_WHOLE = ('E1_deployment\n{"name": "svc", "replicas": 2}\nE7_error_logs\n["a early", "b late"]\nE12_source\n'
                '{"text": "' + "0123456789" * 12 + '"}')
GOLDEN_CUT = ('E1_deployment\n{"name": "svc", "replicas": 2}\nE7_error_logs\n[\n…생략…\n]\nE12_source\n'
              '{"text": "01234\n…생략…\n7890123456789"}')


def test_view_without_documents_matches_the_previous_code_byte_for_byte():
    # Literals produced by the code before this change (`git show main:liveprobe/app/analysis_context.py`).
    assert bounded_view(GOLDEN_SOURCES, {}, [], 12000, rag_limit=4000) == GOLDEN_WHOLE
    assert bounded_view(GOLDEN_SOURCES, {}, [], 120, rag_limit=4000) == GOLDEN_CUT
    assert bounded_view(GOLDEN_SOURCES, {}, [], 120) == GOLDEN_CUT


def test_a_short_evidence_set_lends_its_unused_room_to_the_documents():
    sources, hits = {"E1_deployment": {"name": "svc"}}, _hits(count=2, size=900)
    alone = bounded_view(sources, {}, [], 2300)
    cut = bounded_view(sources, _rag(hits), [], 2300, rag_limit=100)
    whole = "\n".join(f"[R{n}] source=doc-{n}.md 위치=s{n}\n" + hits[n - 1]["content"] for n in (1, 2))
    assert len(alone) < 100 and cut == alone + "\n" + whole  # 2,300 - 31 unused characters hold both documents.
    assert "…생략…" in bounded_view(sources, _rag(hits), [], 50, rag_limit=100)


def test_zero_allowance_leaves_the_documents_out_and_no_evidence_keeps_its_notice():
    sources, hits = _sources(), _hits()
    assert bounded_view(sources, _rag(hits), [], 2300, rag_limit=0) == bounded_view(sources, {}, [], 2300)
    only_documents = bounded_view({}, _rag(hits), [], 2300, rag_limit=4000)
    assert only_documents.startswith("관측 근거 없음\n[R1] source=doc-1.md")


def test_default_keeps_the_shared_budget():
    sources, hits = _sources(), _hits()
    view = bounded_view(sources, _rag(hits), [], 2300)
    assert len(view) <= 2300 and "[R1]" in view and "[R4]" in view
    store = EvidenceStore(sources, hits, view_chars=2300)
    assert store.rag_chars is None and store.view(ALL_E) == view


def test_store_with_an_allowance_shows_every_role_the_same_evidence_as_without_documents():
    sources, hits = _sources(), _hits()
    plain = EvidenceStore(sources, [], view_chars=2300, rag_chars=GROUP_DOCUMENT_CHARS)
    store = EvidenceStore(sources, hits, view_chars=2300, rag_chars=GROUP_DOCUMENT_CHARS)
    for keys in (ALL_E, ("E1", "E2", "E10", "E12"), ("E7", "E10", "E12")):
        without = plain.view(keys)
        assert store.view(keys, with_rag=False) == without
        with_documents = store.view(keys)
        assert with_documents.startswith(without + "\n[R1] source=doc-1.md")
        assert len(with_documents) <= max(len(without), 2300) + 1 + GROUP_DOCUMENT_CHARS
    assert MARK in store.view(ALL_E)
    assert store.view(ALL_E) is store.view(ALL_E)  # Still memoised.


def test_group_run_builds_its_store_with_the_document_allowance(monkeypatch):
    from app import engine as engine_module

    seen = {}

    class Stop(Exception):
        pass

    def store(summary, hits=None, **options):
        seen.update(options, hits=hits)
        raise Stop

    monkeypatch.setattr(engine_module, "EvidenceStore", store)
    runner = Mock()
    hits = [{"ref": "R1", "content": "body"}]
    runner._retrieve_workflow_memory.return_value = (hits, [], [], None)
    decision = router.Decision("NORMAL", router.WORKFLOW["NORMAL"], {}, "test", 1.0, "rules")
    with pytest.raises(Stop):
        engine_module.Engine._run_group(runner, 1, decision, Bundle("dev", "inventory"), {})
    assert seen["rag_chars"] == GROUP_DOCUMENT_CHARS == 4000 and seen["hits"] == hits
