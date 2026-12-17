"""Exercise the classifier generation schema and provenance projection in the same run."""
from datetime import datetime, timezone
import json

from jsonschema import Draft202012Validator
import pytest

from app import db
from app.flowgraph import build_flow
from app.incidents import PROXY_LDS_REJECTED
from app.llm.base import LLMResult, Usage, strict_schema, validation_schema
from app.models import Incident, RunEvent
from test_premature_handoff import engine, healthy
from test_rr_e_router_dispatch import RoutingSession


@pytest.mark.parametrize("mode", ["structured", "legacy-bilingual"])
def test_classifier_card_links_only_delivered_refs_from_schema_and_both_rationales(monkeypatch, mode):
    bundle = healthy()
    bundle.logs = ["synthetic proxy failure"]
    bundle.add("loki", "delivery", {"lines": bundle.logs})
    bundle.deployment["E9_config"] = "nested key is not a delivered evidence ID"
    worker = engine(monkeypatch, [bundle])
    monkeypatch.setattr(worker, "_run_decision", lambda *_: None)
    monkeypatch.setattr(worker, "_request_readings", lambda *_: None)
    now = datetime.now(timezone.utc)
    inc = Incident(id=1, namespace="dev", workload="delivery", fingerprint="dev/delivery", status="open",
                   title="Classifier references", signal_reasons=[PROXY_LDS_REJECTED], signal_count=1,
                   created_at=now, updated_at=now, handoff={})
    session = RoutingSession(inc)
    monkeypatch.setattr(db, "session", session.session)

    def complete(role, prompt, schema, model, effort, timeout):
        assert role == "router" and "In evidence_refs" in prompt and "exact top-level evidence IDs" in prompt
        delivered = json.loads(prompt.split("\nEvidence summary:\n", 1)[1].split("\nRule engine proposal: ", 1)[0])
        assert {"E1_deployment", "E7_error_logs"} <= delivered.keys() and "E9_config" not in delivered
        output = {"level": "COMPLEX", "confidence": .98, "rationale": "A proxy listener failed.",
                  "rationale_ko": "프록시 리스너에 문제가 발생했습니다."}
        if mode == "structured":
            output["evidence_refs"] = ["E7_error_logs", "E9_config", "E7", "E99_unknown", "E7_error_logs"]
        else:
            output.update(rationale="Review E1_deployment and E9_config.",
                          rationale_ko="E7_error_logs에서 오류가 관측됐으며 E99_unknown은 확인되지 않았습니다.")
        generated = strict_schema(schema)
        assert "evidence_refs" in generated["required"]
        assert generated["properties"]["evidence_refs"] == {"type": "array", "items": {"type": "string"}}
        Draft202012Validator(generated if mode == "structured" else validation_schema(schema)).validate(output)
        return LLMResult("", output, Usage(1, 2))

    worker.provider.complete = complete
    worker.process(inc.id)
    [started] = [row.detail for row in session.rows if isinstance(row, RunEvent) and row.kind == "agent_started"]
    flow = build_flow(session, inc.id, items=[])
    [card] = [node["card"] for node in flow["nodes"] if node["id"] == "router"]
    [classifier] = [step for step in card["steps"] if step["key"] == "llm"]
    expected = ["E7_error_logs"] if mode == "structured" else ["E1_deployment", "E7_error_logs"]
    assert set(expected) <= set(started["dispatch"]["evidence_refs"])
    assert classifier["refs"] == expected
    assert [item.split(" · ")[0] for item in classifier["items_ko"]] == expected
