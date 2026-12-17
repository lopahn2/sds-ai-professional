"""Preserve checked quotes that support neither an own nor a reviewed candidate."""
from collections import Counter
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


def test_successful_verifier_retry_keeps_unlinked_quotes_from_first_call_on_verification_card(monkeypatch, tmp_path):
    missing_ref = "E99_uncollected"
    invented = "invented excerpt with no linked cause"
    calls = Counter()

    def complete(role, prompt, schema, model, effort, timeout):
        calls[role] += 1
        output = answer()
        if role == "group_verifier":
            output["root_cause_candidates"] = []
            if calls[role] == 1:
                output["evidence"].extend([
                    {"ref": missing_ref, "quote": invented, "supports": "no matching candidate"},
                    {"ref": "E2_pods", "quote": "OOMKilled", "supports": "another unmatched statement"},
                ])
        return LLMResult("", output, Usage(1, 2))

    inc = incident("analyzing")
    session = RoutingSession(inc)
    monkeypatch.setattr(db, "session", session.session)
    cfg = AppConfig()
    engine = Engine(cfg, Settings(background=False), None, SimpleNamespace(name="offline", complete=complete), None)
    bundle = Bundle("dev", "svc", pods=[{"reason": "OOMKilled"}])
    monkeypatch.setattr(engine, "_observe_recovery", lambda *args, **kwargs: (False, bundle))
    decision = router.Decision("NORMAL", router.WORKFLOW["NORMAL"], {}, "Synthetic", .99, "rules")
    engine._record_decision(inc.id, decision)
    engine._run_decision(inc.id, decision, bundle, {"workload": inc.workload, "signals": inc.signal_reasons}, "adaptive", {})

    first, retry = [row.detail for row in session.rows if isinstance(row, RunEvent)
                    and row.kind == "agent_finished" and row.detail["role"] == "group_verifier"]
    assert first["call_id"] and retry["call_id"] and first["call_id"] != retry["call_id"]
    ledger = inc.handoff["claim_checks"]
    unlinked = [row for row in ledger if row["candidate_source"] == "unlinked"]
    assert [(row["call_id"], row["agent_run_id"], row["index"]) for row in unlinked] == [
        (first["call_id"], first["agent_run_id"], 1), (first["call_id"], first["agent_run_id"], 2)]
    rejected, checked = unlinked
    assert rejected["quotes"] == [{"ref": missing_ref, "quote": invented, "verified": False, "unknown_ref": True}]
    assert checked["quotes"] == [{"ref": "E2_pods", "quote": "OOMKilled", "verified": True, "unknown_ref": False}]
    assert all(not row["accepted"] and any("not found" in reason for reason in row["reasons"]) for row in unlinked)
    assert any(row["call_id"] == retry["call_id"] and row["verdict"] == "supported" for row in ledger)

    graph = build_flow(session, inc.id, items=[])
    [claims] = [node["card"]["claims"] for node in graph["nodes"] if (node.get("card") or {}).get("claims")]
    [failed_row, checked_row] = [row for row in claims["rows"] if row["candidate_source"] == "unlinked"]
    assert failed_row["call_id"] == checked_row["call_id"] == first["call_id"]
    assert failed_row["failed_quotes"] == [{"ref": missing_ref, "quote": invented, "why": "수집되지 않은 근거"}]
    assert checked_row["quotes"][0]["quote"] == "OOMKilled"
    assert claims["unknown_refs"] == [missing_ref]
    payload = tmp_path / "unlinked-claims.json"
    payload.write_text(json.dumps(claims))
    test = Path(__file__).resolve().parents[2] / "dashboard/tests/rr-e-unlinked-claims.test.ts"
    result = subprocess.run(["node", str(test), str(payload)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
