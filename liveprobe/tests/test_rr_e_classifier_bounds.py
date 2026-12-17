"""Keep complete evidence values at the classifier boundary and bind only delivered refs."""
from datetime import datetime, timezone
import json

import pytest

from app import db
from app.evidence import compact_summary
from app.flowgraph import build_flow
from app.incidents import PROXY_LDS_REJECTED
from app.llm.base import LLMResult, Usage
from app.models import AuditLog, Incident, RunEvent, WorkflowRun
from test_premature_handoff import engine, healthy
from test_rr_e_proxy_dispatch import ProxySession


@pytest.mark.parametrize("enriched", [False, True], ids=["body-omitted", "proxy-body-preserved"])
def test_classifier_boundary_sends_complete_json_and_only_links_delivered_bodies(monkeypatch, enriched):
    bundle = healthy()
    large_key = "metric_" + "x" * 900
    bundle.metrics[large_key] = "synthetic metric"
    bundle.logs = ['proxy failed with a quoted "E9_config" key in this text']
    bundle.add("loki", "delivery", {"lines": bundle.logs})
    bundle.add("alertmanager", "delivery", bundle.metrics)
    bundle.deployment.update(E9_config="nested deployment metadata", detail={7: ""})
    delimiter = '"E6_metrics": '
    legacy = json.dumps(compact_summary(bundle), default=str)
    bundle.deployment["detail"][7] = "d" * (6000 - legacy.index(delimiter) - len(delimiter))
    assert json.dumps(compact_summary(bundle), default=str)[:6000].endswith(delimiter)

    worker = engine(monkeypatch, [bundle])
    monkeypatch.setattr(worker, "_run_decision", lambda *_: None)
    monkeypatch.setattr(worker, "_request_readings", lambda *_: None)
    now = datetime.now(timezone.utc)
    inc = Incident(id=1, namespace="dev", workload="delivery", fingerprint="dev/delivery", status="open",
                   title="Proxy listener rejection", signal_reasons=[PROXY_LDS_REJECTED], signal_count=1,
                   created_at=now, updated_at=now, handoff={})
    audit = AuditLog(id=2, incident_id=inc.id, event="signal_observed", ts=now,
                     detail={"reason": PROXY_LDS_REJECTED, "signal": {"detail": {
                         "pod": "delivery-pod", "pod_uid": "stable-pod-uid", "route_impact_observed": None,
                     }}})
    session = ProxySession(inc, *([audit] if enriched else []))
    monkeypatch.setattr(db, "session", session.session)
    prompts = []

    def complete(role, prompt, *args):
        assert role == "router"
        prompts.append(prompt)
        return LLMResult("", {"level": "COMPLEX", "confidence": .98,
                              "rationale": "Review E6_metrics, E7_error_logs, and E9_config."}, Usage(1, 2))

    worker.provider.complete = complete
    worker.process(inc.id)
    [prompt] = prompts
    summary = prompt.split("\nEvidence summary:\n", 1)[1].split("\nRule engine proposal: ", 1)[0]
    delivered = json.loads(summary)
    assert len(summary) <= 6000
    assert len(json.dumps(delivered["E1_deployment"])) <= 800
    assert delivered["E1_deployment"]["E9_config"] == "nested deployment metadata" and "E9_config" not in delivered
    assert delivered["E7_error_logs"] == bundle.logs
    assert ("E6_metrics" in delivered) is enriched
    if enriched:
        assert delivered["E6_metrics"] == {"envoy_listener_rejection": {
            "pod": "delivery-pod", "pod_uid": "stable-pod-uid", "route_impact_observed": None, "received_at": now.isoformat()}}

    [started] = [row.detail for row in session.rows if isinstance(row, RunEvent)
                 and row.kind == "agent_started" and row.detail["role"] == "router"]
    dispatch = started["dispatch"]
    assert dispatch["evidence_refs"] == [key for key in delivered if key.startswith("E")]
    [workflow] = [row for row in session.rows if isinstance(row, WorkflowRun)]
    frozen = workflow.snapshot.get("routing_collections", {}).get(dispatch["collection_key"], workflow.snapshot["collection"])
    assert frozen["metrics"][large_key] == "synthetic metric"

    flow = build_flow(session, inc.id, items=[])
    card = next(node["card"] for node in flow["nodes"] if node["id"] == "router")
    classifier = next(step for step in card["steps"] if step["key"] == "llm")
    assert classifier["refs"] == (["E6_metrics"] if enriched else []) + ["E7_error_logs"]
