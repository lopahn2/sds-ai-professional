"""Closing-83: the evidence block of a group needs a budget of its own, larger than the store's general default.

Seen 2026-12-16 (C4, both arms can meet it): a container restart before detection filled the log sources. The
coordinator and the verifier read every source within the general 12,000 characters, so LiveProbe's own findings were cut
in the middle and the source excerpt shrank to a fifth; none of the lines the analysts cited was left. The verifier could
not confirm them, the final candidate lost the defect's location, and no code action followed. In the runs that had
recovered, the log sources were empty and the same budget showed the findings whole.
"""
from unittest.mock import Mock

import pytest

from app import router
from app.agent_groups import ALL_E, GROUP_DOCUMENT_CHARS, GROUP_EVIDENCE_CHARS, EvidenceStore
from app.evidence import Bundle
from app.evidence_logs import SOURCE_REFS

FINDING = "UNIQUE-FINDING-ROW"
LINE = "UNIQUE-SOURCE-LINE"
DEFAULT = EvidenceStore({}).view_chars


def _observation(logs: bool):
    # Sizes follow the observation that was seen: findings near 1,700 characters, a source excerpt near 6,800, and log
    # sources that are empty before a restart and hold 1,000 to 8,800 characters each after it.
    findings = [{"kind": "finding", "row": n, "note": "f" * 130} for n in range(10)]
    findings[5]["marker"] = FINDING  # A row in the middle: the first thing a cut removes.
    sources = {
        "E1_deployment": {"spec": "d" * 1900}, "E2_pods": [{"name": "svc-1", "state": "p" * 1250}],
        "E3_service": {"endpoints": "s" * 290}, "E5_recent_events": [{"reason": "e" * (880 if logs else 0)}],
        "E6_metrics": {"series": "m" * 430}, "E7_error_logs": ["x" * 6300] if logs else [],
        "E8_code_refs": {"refs": "c" * 530}, "E8_node": ["n" * 8700] if logs else [],
        "E10_findings": findings, "E11_dependencies": {"edges": "g" * 640},
        "E12_source": {"head": "a" * 1150, "located": LINE, "tail": "b" * 5550},
    }
    sizes = (3800, 950, 2000, 1600, 3300, 1700)
    for ref, size in zip(SOURCE_REFS.values(), sizes):
        sources[ref] = ["r" * size] if logs else []
    return sources


def test_the_general_budget_shows_the_findings_only_while_the_log_sources_are_empty():
    assert DEFAULT == 12000 < GROUP_EVIDENCE_CHARS
    quiet = EvidenceStore(_observation(logs=False)).view(ALL_E)
    assert FINDING in quiet and LINE in quiet and len(quiet) <= DEFAULT
    busy = EvidenceStore(_observation(logs=True)).view(ALL_E)
    assert FINDING not in busy and LINE not in busy and len(busy) <= DEFAULT


def test_the_group_budget_keeps_the_findings_whole_and_the_cited_source_line_readable():
    sources = _observation(logs=True)
    store = EvidenceStore(sources, view_chars=GROUP_EVIDENCE_CHARS, rag_chars=GROUP_DOCUMENT_CHARS)
    view = store.view(ALL_E)
    assert len(view) <= GROUP_EVIDENCE_CHARS
    assert store.text("E10_findings") in view  # LiveProbe's own findings are not abridged.
    assert FINDING in view and LINE in view
    # Every source is still present, and a quiet observation is shown in full.
    assert all(key + "\n" in view for key in sources if sources[key])
    quiet = _observation(logs=False)
    whole = EvidenceStore(quiet, view_chars=GROUP_EVIDENCE_CHARS).view(ALL_E)
    assert all(EvidenceStore(quiet).text(key) in whole for key in quiet if quiet[key])


def test_an_observation_that_fits_the_general_budget_is_shown_the_same_under_both():
    quiet = _observation(logs=False)
    small = {"E1_deployment": {"name": "svc", "replicas": 1}, "E2_pods": [{"name": "svc-1", "ready": True}],
             "E10_findings": [{"kind": "finding", "line": 7}], "E12_source": {"file": "A.java", "excerpt": "x" * 3000}}
    for sources in (small, {}):
        for keys in (ALL_E, ("E1", "E2", "E10", "E12"), ("E7", "E10", "E12")):
            assert (EvidenceStore(sources).view(keys)
                    == EvidenceStore(sources, view_chars=GROUP_EVIDENCE_CHARS).view(keys))
    # The quiet observation does not fit 12,000 (its source excerpt is cut there), so only the larger budget shows all.
    assert EvidenceStore(quiet).view(ALL_E) != EvidenceStore(quiet, view_chars=GROUP_EVIDENCE_CHARS).view(ALL_E)


def test_documents_still_follow_the_evidence_within_their_own_allowance():
    sources = _observation(logs=True)
    hits = [{"ref": f"R{n}", "source": f"doc-{n}.md", "locator": f"s{n}", "content": f"doc{n} " + "y" * 900 + f" end{n}"}
            for n in range(1, 4)]
    plain = EvidenceStore(sources, [], view_chars=GROUP_EVIDENCE_CHARS, rag_chars=GROUP_DOCUMENT_CHARS).view(ALL_E)
    both = EvidenceStore(sources, hits, view_chars=GROUP_EVIDENCE_CHARS, rag_chars=GROUP_DOCUMENT_CHARS).view(ALL_E)
    assert both.startswith(plain + "\n[R1] source=doc-1.md")
    assert len(both) <= GROUP_EVIDENCE_CHARS + 1 + GROUP_DOCUMENT_CHARS
    assert all(f"end{n}" in both for n in range(1, 4))


def test_group_run_builds_its_store_with_the_group_budget(monkeypatch):
    from app import engine as engine_module

    seen = {}

    class Stop(Exception):
        pass

    def store(summary, hits=None, **options):
        seen.update(options, hits=hits)
        raise Stop

    monkeypatch.setattr(engine_module, "EvidenceStore", store)
    runner = Mock()
    runner._retrieve_workflow_memory.return_value = ([], [], [], None)
    decision = router.Decision("NORMAL", router.WORKFLOW["NORMAL"], {}, "test", 1.0, "rules")
    with pytest.raises(Stop):
        engine_module.Engine._run_group(runner, 1, decision, Bundle("dev", "inventory"), {})
    assert seen == {"view_chars": GROUP_EVIDENCE_CHARS, "rag_chars": GROUP_DOCUMENT_CHARS, "hits": []}
    assert GROUP_EVIDENCE_CHARS == 24000
