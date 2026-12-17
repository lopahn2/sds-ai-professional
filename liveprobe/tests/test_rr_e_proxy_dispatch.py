"""The classifier's alert-enriched evidence survives through the routing card."""
from datetime import datetime, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BinaryExpression, BindParameter
from sqlalchemy.sql.selectable import ScalarSelect

from app import db
from app.flowgraph import build_flow, collection_key
from app.incidents import PROXY_LDS_REJECTED
from app.llm.base import LLMResult, Usage
from app.models import AuditLog, Incident, RunEvent, WorkflowRun
from test_premature_handoff import engine, healthy
from test_rr_e_router_dispatch import RoutingSession


class ProxySession(RoutingSession):
    def json_value(self, expr, row):
        if getattr(expr, "table", None) is AuditLog.__table__ and expr.key == "detail":
            return row.detail
        if isinstance(expr, BinaryExpression) and expr.operator is operators.json_getitem_op:
            parent = self.json_value(expr.left, row)
            return parent.get(expr.right.value) if isinstance(parent, dict) else None
        raise ValueError(f"Unsupported audit JSON expression: {expr}")

    def match(self, expr, row):
        if isinstance(row, AuditLog) and isinstance(expr, BinaryExpression):
            if expr.operator is operators.in_op and isinstance(expr.right, ScalarSelect):
                query = expr.right.element
                [aggregate] = query.selected_columns
                [group] = query._group_by_clauses
                assert aggregate.name == "min" and list(aggregate.clauses)[0].compare(AuditLog.__table__.c.id)
                candidates = [candidate for candidate in self.rows if isinstance(candidate, AuditLog)
                              and all(self.match(condition, candidate) for condition in query._where_criteria)]
                grouped = {}
                for candidate in candidates:
                    key = self.json_value(group, candidate)
                    grouped[key] = min(grouped.get(key, candidate.id), candidate.id)
                return getattr(row, expr.left.key) in grouped.values()
            if (isinstance(expr.left, BinaryExpression) and expr.left.operator is operators.json_getitem_op
                    and isinstance(expr.right, BindParameter)):
                value = self.json_value(expr.left, row)
                # SQL comparisons with NULL do not match, including !=.
                return value is not None and expr.operator(value, expr.right.value)
        return super().match(expr, row)


def test_proxy_session_filters_and_groups_detector_audits():
    def audit(id, incident_id, event, source):
        detail = {"signal": {"detail": {"evidence": {"source": source}}}}
        return AuditLog(id=id, incident_id=incident_id, event=event, detail=detail)

    session = ProxySession(
        audit(7, 1, "signal_observed", "alert_history"),
        audit(2, 1, "signal_observed", "pod_logs"),
        audit(5, 1, "signal_observed", "pod_logs"),
        audit(3, 1, "signal_observed", "node_logs"),
        audit(4, 1, "signal_observed", "alert_history"),
        audit(1, 2, "signal_observed", "pod_logs"),
        audit(6, 1, "other_event", "node_logs"),
        audit(8, 1, "signal_observed", None),
    )
    source = AuditLog.detail["signal"]["detail"]["evidence"]["source"].as_string()
    observed = (AuditLog.incident_id == 1, AuditLog.event == "signal_observed")
    triggers = select(func.min(AuditLog.id)).where(*observed, source != "alert_history").group_by(source)
    query = select(AuditLog.id).where(*observed, or_(AuditLog.id.in_(triggers), source == "alert_history"))
    assert session.scalars(query.order_by(AuditLog.id)).all() == [2, 3, 4, 7]


def test_proxy_audit_enrichment_stores_classifier_collection_and_links_card(monkeypatch):
    runner = engine(monkeypatch, [healthy()])
    monkeypatch.setattr(runner, "_run_decision", lambda *_: None)
    now = datetime.now(timezone.utc)
    inc = Incident(id=1, namespace="dev", workload="delivery", fingerprint="dev/delivery", status="open",
                   title="Proxy listener rejection", signal_reasons=[PROXY_LDS_REJECTED], signal_count=1,
                   created_at=now, updated_at=now, handoff={})
    audit = AuditLog(id=2, incident_id=inc.id, event="signal_observed", ts=now,
                     detail={"reason": PROXY_LDS_REJECTED, "signal": {"detail": {
                         "pod": "delivery-pod", "pod_uid": "stable-pod-uid", "route_impact_observed": None,
                     }}})
    session = ProxySession(inc, audit)
    monkeypatch.setattr(db, "session", session.session)
    prompts = []

    def complete(role, prompt, schema, model, effort, timeout):
        assert role == "router"
        prompts.append(prompt)
        return LLMResult("", {"level": "COMPLEX", "confidence": .98,
                              "rationale": "E6_metrics shows the rejected listener. E99_unknown was not delivered."}, Usage(1, 2))

    runner.provider.complete = complete
    runner.process(inc.id)
    [prompt] = prompts
    assert '"envoy_listener_rejection": {"pod": "delivery-pod"' in prompt
    [workflow] = [row for row in session.rows if isinstance(row, WorkflowRun)]
    [started] = [row.detail for row in session.rows if isinstance(row, RunEvent)
                 and row.kind == "agent_started" and row.detail["role"] == "router"]
    key = started["dispatch"]["collection_key"]
    assert key != collection_key([], workflow.snapshot["collection"])
    actual = workflow.snapshot["routing_collections"][key]
    assert collection_key([], actual) == key
    assert actual["metrics"]["envoy_listener_rejection"]["pod_uid"] == "stable-pod-uid"
    assert "E6_metrics" in started["dispatch"]["evidence_refs"]

    flow = build_flow(session, inc.id, items=[])
    card = next(node["card"] for node in flow["nodes"] if node["id"] == "router")
    classifier = next(step for step in card["steps"] if step["key"] == "llm")
    assert classifier["refs"] == ["E6_metrics"]
    assert classifier["items_ko"] == ["E6_metrics · 지표(Alertmanager)"]
