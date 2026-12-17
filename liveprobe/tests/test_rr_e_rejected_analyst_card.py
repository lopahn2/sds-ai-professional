"""Display both citation-check failures when SIMPLE ends before independent verification."""
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

from app import db, router
from app.config import AppConfig, Settings
from app.engine import Engine
from app.evidence import Bundle
from app.flowgraph import build_flow
from app.llm.base import LLMResult, Usage
from app.models import RunEvent
from test_application_runtime_integration import answer, incident
from test_rr_e_router_dispatch import RoutingSession


def test_two_rejected_simple_analyst_calls_show_each_quote_and_reason_on_the_stage_card(monkeypatch, tmp_path):
    attempts = [
        ("E2_pods", "invented first excerpt", "quote not found in cited source", "인용한 원문을 찾지 못했습니다."),
        ("E99_uncollected", "invented retry excerpt", "unknown ref", "수집되지 않은 근거"),
    ]
    pending = iter(attempts)

    def complete(role, prompt, schema, model, effort, timeout):
        assert role == "signal_analyst"
        ref, quote, _, _ = next(pending)
        output = answer()
        output["evidence"] = [{"ref": ref, "quote": quote, "supports": "OOMKilled"}]
        return LLMResult("", output, Usage(1, 2))

    inc = incident("analyzing")
    session = RoutingSession(inc)
    monkeypatch.setattr(db, "session", session.session)
    cfg = AppConfig()
    engine = Engine(cfg, Settings(background=False), None, SimpleNamespace(name="offline", complete=complete), None)
    bundle = Bundle("dev", "svc", pods=[{"reason": "OOMKilled"}])
    decision = router.Decision("SIMPLE", router.WORKFLOW["SIMPLE"], {}, "Synthetic", .99, "rules",
                               policy=router.score_models("SIMPLE", cfg))
    engine._record_decision(inc.id, decision)
    engine._run_decision(inc.id, decision, bundle, {"workload": inc.workload, "signals": inc.signal_reasons}, "adaptive", {})

    assert inc.status == "handed_off"
    calls = [row.detail for row in session.rows if isinstance(row, RunEvent) and row.kind == "agent_finished"]
    assert [call["role"] for call in calls] == ["signal_analyst", "signal_analyst"]
    assert calls[0]["call_id"] != calls[1]["call_id"]

    flow = build_flow(session, inc.id, items=[])
    assert all(node["type"] != "verify" for node in flow["nodes"])
    [analyst] = [node for node in flow["nodes"] if (node.get("card") or {}).get("claims")]
    assert analyst["role"] == "signal_analyst" and analyst["call_id"] == calls[1]["call_id"]
    claims = analyst["card"]["claims"]
    assert claims["verified_quote_count"] == 0
    for row, call, (ref, quote, reason, localized) in zip(claims["rows"], calls, attempts, strict=True):
        assert row["call_id"] == call["call_id"] and row["agent_run_id"] == call["agent_run_id"]
        assert not row["accepted"] and reason in row["reason_raw"]
        assert row["failed_quotes"] == [{"ref": ref, "quote": quote, "why": localized}]

    payload = tmp_path / "analyst-graph.json"
    payload.write_text(json.dumps(flow))
    test = Path(__file__).resolve().parents[2] / "dashboard/tests/rr-e-rejected-analyst-card.test.ts"
    result = subprocess.run(["node", str(test), str(payload)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
