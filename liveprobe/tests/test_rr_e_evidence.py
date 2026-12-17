"""Regression coverage for collection-bound summaries and server-checked claims."""
from datetime import datetime, timedelta, timezone
import threading
from types import SimpleNamespace

import pytest

from app.agent_groups import EvidenceStore, GroupController, check_citations, finalize
from app.claims_ko import claim_table
from app.config import AppConfig
from app.evidence import Bundle, freeze_collection
from app.flowgraph import collection_rows, evidence_overview, latest_collection, source_labels
from app.interpret import Interpreter, InterpretWorker, digest_lines
from app.models import WorkflowRun
from app.workflows import AgentCall, build_high_risk_graph, build_simple_graph
from test_agent_groups import SUMMARY, RAG, good


def claims_fixture():
    second = {"cause": "connection refused", "confidence": .9, "evidence_refs": ["E7_error_logs"]}
    primary = good(root_cause_candidates=[good()["root_cause_candidates"][0], second])
    primary["evidence"].append({"ref": "E7_error_logs", "quote": "connection refused", "supports": second["cause"]})
    return primary


@pytest.mark.parametrize("refute_top", [False, True], ids=["some-refuted", "all-refuted"])
def test_finalize_preserves_refuted_claims_with_reordered_verdicts(refute_top):
    store = EvidenceStore(SUMMARY, RAG)
    primary = claims_fixture()
    verdicts = [{"index": 1, "verdict": "contradicted", "reason": "second reason"},
                {"index": 0, "verdict": "contradicted" if refute_top else "supported", "reason": "first reason"}]
    review = good(root_cause_candidates=[], evidence=primary["evidence"],
                  verdict="contradicted" if refute_top else "supported", candidate_verdicts=verdicts)
    ctl = GroupController("NORMAL", AppConfig(), lambda *_: pytest.fail("unexpected model call"))
    state = {"primary_role": "k8s_analyst", "msgs": {"k8s_analyst": primary, "group_verifier": review},
             "reports": {"k8s_analyst": check_citations(store, primary), "group_verifier": check_citations(store, review)}}
    result = finalize(ctl, store, state)["result"]
    assert len(result["root_cause_candidates"]) == (0 if refute_top else 1)
    assert len(result["verification"]["claims"]) == 2
    first, second = claim_table(result)["rows"]
    assert "first reason" in first["reason_raw"] and first["accepted"] is not refute_top
    assert "second reason" in second["reason_raw"] and second["verdict"] == "refuted" and not second["accepted"]


def test_simple_preserves_first_rejected_call_and_high_risk_preserves_refuted_claim():
    primary = good()
    forged = good(evidence=[{"ref": "E2_pods", "quote": "fabricated metric", "supports": "OOMKilled"}])
    review = good(root_cause_candidates=[], verdict="contradicted",
                  candidate_verdicts=[{"index": 0, "verdict": "contradicted", "reason": "independent disagreement"}])
    calls = iter(enumerate([forged, primary, review], 1))

    def agent(*_):
        run_id, output = next(calls)
        return AgentCall(True, output, run_id)

    state = {"incident": {"workload": "inventory"}, "features": {}, "evidence": SUMMARY, "rag": RAG}
    result = build_simple_graph(agent).invoke(state)["handoff"]
    assert [row["agent_run_id"] for row in result["claim_checks"]] == [1, 3, 2]
    table = claim_table(result)
    assert [row["accepted"] for row in table["rows"]] == [False, False, False]
    assert table["forged"][0]["quote"] == "fabricated metric"
    calls = iter(enumerate([primary, review], 1))
    high = build_high_risk_graph(agent).invoke(state)["handoff"]
    assert high["verification"]["claims"][0]["verdict"] == "refuted"


def test_digest_rejects_an_entire_mixed_line_and_error_refs():
    error_row = SimpleNamespace(source="loki", payload=None, error="unavailable")
    valid_row = SimpleNamespace(source="deployment", payload={"replicas": 1}, error=None)
    known = source_labels([error_row, valid_row], {"findings": []}, with_content=True)
    assert set(known) == {"E1", "E1_deployment"}
    lines = [{"text_ko": "현재 배포 정보를 확인했습니다.", "refs": refs}
             for refs in [["E1_deployment"], ["E1_deployment"], ["E1_deployment", "E7_error_logs"]]]
    assert len(digest_lines(lines, known)) == 2


def test_latest_reobservation_replaces_fault_on_card_and_in_digest():
    from app.service_health import service_state

    start = datetime(2030, 1, 1, tzinfo=timezone.utc)
    old = Bundle("dev", "order", deployment={"replicas": 1}, logs=["error: original fault"],
                 findings=[{"kind": "db_pool_state", "active": 5, "max": 5}])
    healthy = Bundle("dev", "order", deployment={"replicas": 1},
                     pods=[{"name": "order", "containers": [{"ready": True}]}],
                     service={"ready_endpoints": 1, "matched_ready_pods": ["order"]})
    assert service_state(healthy.service) == "ready"
    old.add("loki", "order", {"lines": old.logs}, collected_at=start)
    healthy.add("pod_status", "order", healthy.pods, collected_at=start + timedelta(minutes=2))
    rows = [SimpleNamespace(id=i, **item.__dict__) for i, item in enumerate(old.items + healthy.items, 1)]
    run = SimpleNamespace(created_at=start, snapshot={"collection": freeze_collection(old),
        "observations": [{"phase": "verify", "collection": freeze_collection(healthy)}]})

    class Session:
        def execute(self, query):
            assert query.column_descriptions[0]["entity"] is WorkflowRun
            return [(run,)]

        def scalar(self, query):
            return None

    session, incident = Session(), SimpleNamespace(id=1)
    selected = latest_collection(session, 1)
    assert collection_rows(selected, rows) == rows[1:]
    assert set(source_labels(collection_rows(selected, rows), selected)) == {"E2", "E2_pods"}
    overview = evidence_overview(session, incident, [], rows)
    assert overview["verdict"]["state"] == "currently_healthy" and not overview["findings"]


def test_disabled_interpret_pipeline_never_reads_or_calls_provider(monkeypatch):
    from app import db

    def unexpected(*args, **kwargs):
        pytest.fail("disabled pipeline accessed storage or provider")

    cfg = AppConfig()
    cfg.assist.interpret_enabled = False
    interpreter = Interpreter(cfg, SimpleNamespace(complete=unexpected))
    monkeypatch.setattr(db, "session", unexpected)
    processed = threading.Event()
    original = interpreter.run

    def run(iid):
        try:
            return original(iid)
        finally:
            processed.set()

    monkeypatch.setattr(interpreter, "run", run)
    worker = InterpretWorker(interpreter)
    worker.request(42)
    worker.start()
    try:
        assert processed.wait(timeout=2)
    finally:
        worker.stop()
        worker._thread.join(timeout=2)


def test_routing_wait_marks_features_and_rules_done_without_a_final_level():
    from app.flowgraph import _G, _cards

    incident = SimpleNamespace(id=2, namespace="dev", workload="order", signal_reasons=[], system=None,
                               status="analyzing", signal_count=1, created_at=None, updated_at=None, handoff={})
    graph = _G()
    for key in ("signal", "evidence", "router", "outcome"):
        graph.node(key, key, key, 1, status="running")
    started = SimpleNamespace(kind="agent_started", seq=1, detail={"role": "router", "call_id": "route-first"})
    _cards(graph, incident, [], [], [started], [], [], [], [], [], routing_live=True)
    routing = next(node["card"] for node in graph.nodes if node["id"] == "router")
    assert routing["level"] is None
    assert [(s["key"], s["done"], s["running"]) for s in routing["steps"]] == [
        ("features", True, False), ("rule", True, False), ("llm", False, True),
        ("final", False, False), ("model", False, False)]
    finished = SimpleNamespace(kind="agent_finished", seq=2, detail=started.detail)
    _cards(graph, incident, [], [], [started, finished], [], [], [], [], [], routing_live=True)
    updated = next(node["card"] for node in graph.nodes if node["id"] == "router")
    assert updated["level"] is None and [step["done"] for step in updated["steps"]] == [True, True, True, False, False]


def test_router_opinion_shows_only_refs_from_its_collection_and_dispatch():
    from app.flowgraph import _G, _cards, collection_key

    at = datetime(2030, 1, 1, tzinfo=timezone.utc)
    bundle = Bundle("dev", "order")
    bundle.add("deployment", "order", {"replicas": 1}, collected_at=at)
    bundle.add("pod_status", "order", [{"name": "original"}], collected_at=at)
    followup = Bundle("dev", "order")
    followup.add("deployment", "order", {"replicas": 2}, collected_at=at + timedelta(seconds=5))
    followup.add("pod_status", "order", [], collected_at=at + timedelta(seconds=5))
    rows = [SimpleNamespace(id=i, **item.__dict__) for i, item in enumerate(bundle.items + followup.items, 1)]
    original = freeze_collection(bundle)
    saved = SimpleNamespace(created_at=at, snapshot={"collection": original,
        "observations": [{"phase": "pre_group", "collection": freeze_collection(followup)}]})

    class Session:
        def execute(self, query):
            return [(saved,)]

    incident = SimpleNamespace(id=2, namespace="dev", workload="order", signal_reasons=[], system=None,
                               status="analyzing", signal_count=1, created_at=at, updated_at=at, handoff={})
    graph = _G()
    for key in ("signal", "evidence", "router", "outcome"):
        graph.node(key, key, key, 1)
    output = {"level": "COMPLEX", "confidence": .8, "rationale": "E1_deployment E2_pods E99_unknown"}
    run = SimpleNamespace(id=7, role="router", status="succeeded", output=output, created_at=at)
    decision = SimpleNamespace(id=6, level="COMPLEX", decided_by="rules+llm", confidence=.8,
                               created_at=at + timedelta(seconds=10), rationale="classification", features={},
                               policy={"classifier_dispatch": {"call_id": "route-1"}})
    events = [
        SimpleNamespace(kind="agent_started", detail={"role": "router", "call_id": "route-1",
            "dispatch": {"evidence_refs": ["E2_pods"], "collection_key": collection_key([], original)}}),
        SimpleNamespace(kind="agent_finished", detail={"role": "router", "call_id": "route-1", "agent_run_id": 7,
                                                      "status": "succeeded"}),
    ]
    _cards(graph, incident, [decision], [run], events, [], [], [], [], [], routing_live=True,
           session=Session(), historical_evidence=rows)
    card = next(node["card"] for node in graph.nodes if node["id"] == "router")
    step = next(step for step in card["steps"] if step["key"] == "llm")
    assert step["refs"] == ["E2_pods"] and step["items_ko"][0].startswith("E2_pods ·")
