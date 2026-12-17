"""Route a retried classifier and a later rule failure through the same stage graph."""
from datetime import datetime, timezone

from app import db
from app.evidence import Bundle
from app.flowgraph import build_flow
from app.interpret import incident_items
from app.llm.base import LLMResult, Usage
from app.models import Incident, RoutingDecision, RunEvent
from test_premature_handoff import engine, healthy
from test_rr_e_router_dispatch import RoutingSession


def test_decision_binds_the_accepted_classifier_call_and_leaves_rule_failure_unattributed(monkeypatch):
    initial = healthy()
    initial.logs = ["ERROR request failed"]
    initial.add("loki", "delivery", {"lines": initial.logs})
    unavailable = Bundle("dev", "delivery")
    unavailable.add("deployment", "dev/Deployment/delivery", error="service unavailable")
    worker = engine(monkeypatch, [initial, initial, unavailable])
    monkeypatch.setattr(worker, "_request_readings", lambda *_: None)
    now = datetime.now(timezone.utc)
    inc = Incident(id=1, namespace="dev", workload="delivery", fingerprint="dev/delivery", status="open",
                   title="Classifier retry", signal_reasons=["ApplicationException"], signal_count=1,
                   created_at=now, updated_at=now, handoff={})
    session = RoutingSession(inc)
    monkeypatch.setattr(db, "session", session.session)
    responses = [
        {"level": "NORMAL", "confidence": .1, "rationale": "Rejected E1_deployment."},
        {"level": "COMPLEX", "confidence": .98, "rationale": "Accepted E7_error_logs."},
    ]

    def complete(role, prompt, schema, model, effort, timeout):
        assert role == "router"
        return LLMResult("", responses.pop(0), Usage(1, 2))

    worker.provider.complete = complete
    worker.process(inc.id)

    assert not responses
    selected, rule_failure = [row for row in session.rows if isinstance(row, RoutingDecision)]
    assert (selected.decided_by, rule_failure.decided_by) == ("rules+llm", "router_failure")
    first, retry = [row.detail["call_id"] for row in session.rows if isinstance(row, RunEvent)
                    and row.kind == "agent_started" and row.detail["role"] == "router"]
    assert selected.policy["classifier_dispatch"] == {"call_id": retry}
    assert first != retry and "classifier_dispatch" not in rule_failure.policy

    flow = build_flow(session, inc.id, items=[])
    nodes = {node["id"]: node for node in flow["nodes"]}
    card = nodes["router"]["card"]
    assert card["llm"]["rationale_raw"] == "Accepted E7_error_logs."
    [opinion] = [step for step in card["steps"] if step["key"] == "llm"]
    assert opinion["refs"] == ["E7_error_logs"]
    decision = nodes[f"group:{rule_failure.id}"]["card"]["decision"]
    [no_opinion] = [step for step in decision["steps"] if step["key"] == "llm"]
    assert no_opinion["detail_ko"] == "AI 분류 의견 미기록"
    assert not no_opinion["items_ko"] and not no_opinion.get("refs")

    readings = {row["id"]: row["raw"] for row in incident_items(session, inc.id)
                if row["id"].startswith("routing:")}
    assert readings == {f"routing:{selected.id}:llm": "Accepted E7_error_logs."}
