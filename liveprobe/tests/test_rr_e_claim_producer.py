"""Trace claim checks from real group calls to the persisted hand-off and verification card."""
from collections import Counter
from types import SimpleNamespace

import pytest

from app import db, router
from app.claims_ko import claim_table
from app.config import AppConfig, Settings
from app.engine import Engine
from app.evidence import Bundle
from app.flowgraph import build_flow
from app.llm.base import LLMResult, Usage
from app.models import RunEvent, WorkflowRun
from app.agent_groups import GROUP_SCHEMA, GroupMessage
from test_application_runtime_integration import answer, incident
from test_rr_e_router_dispatch import RoutingSession


@pytest.mark.parametrize(("level", "primary", "reviewer"), [
    ("NORMAL", "k8s_analyst", "group_verifier"),
    ("COMPLEX", "cause_reasoner", "group_verifier"),
    ("SIMPLE", "signal_analyst", "result_verifier"),
    ("HIGH_RISK", "evidence_curator", "safety_verifier"),
])
def test_group_retry_keeps_original_citation_checks_with_logical_call_ids(monkeypatch, level, primary, reviewer):
    calls = Counter()
    false_quote = "synthetic quotation absent from the Pod data"

    def complete(role, prompt, schema, model, effort, timeout):
        calls[role] += 1
        output = answer()
        if role == primary and calls[role] == 1:
            output["evidence"][0]["quote"] = false_quote
        return LLMResult("", output, Usage(1, 2))

    inc = incident("analyzing")
    session = RoutingSession(inc)
    monkeypatch.setattr(db, "session", session.session)
    cfg = AppConfig()
    engine = Engine(cfg, Settings(background=False), None, SimpleNamespace(name="offline", complete=complete), None)
    bundle = Bundle("dev", "svc", pods=[{"reason": "OOMKilled"}])
    monkeypatch.setattr(engine, "_observe_recovery", lambda *args, **kwargs: (False, bundle))
    decision = router.Decision(level, router.WORKFLOW[level], {}, "Synthetic case", .99, "rules",
                               policy={"selected_model": cfg.llm.roles["signal_analyst"].model})
    engine._record_decision(inc.id, decision)
    engine._run_decision(inc.id, decision, bundle, {"workload": inc.workload, "signals": inc.signal_reasons}, "adaptive", {})

    events = [row.detail for row in session.rows if isinstance(row, RunEvent) and row.kind == "agent_finished"]
    attempts = [row for row in events if row["role"] == primary]
    first = attempts[0]
    assert first["call_id"]
    checks = inc.handoff["claim_checks"]
    [rejected] = [row for row in checks if row["agent_run_id"] == first["agent_run_id"]]
    assert rejected["call_id"] == first["call_id"] and rejected["round"] == 1
    assert not rejected["accepted"] and any("not found" in reason.lower() for reason in rejected["reasons"])
    assert [(q["quote"], q["verified"]) for q in rejected["quotes"]] == [(false_quote, False)]
    if level == "HIGH_RISK":
        assert len(attempts) == 1
        assert inc.handoff["verification"]["claims"][0]["call_id"] == first["call_id"]
        return
    _, retry = attempts
    [accepted] = [row for row in checks if row["agent_run_id"] == retry["agent_run_id"]]
    assert retry["call_id"] and retry["call_id"] != first["call_id"]
    assert accepted["call_id"] == retry["call_id"] and accepted["round"] == 1
    assert [(q["quote"], q["verified"]) for q in accepted["quotes"]] == [("OOMKilled", True)]
    assert inc.handoff["verification"]["claims"][0]["call_id"] == retry["call_id"]

    if level in ("NORMAL", "COMPLEX"):
        [review] = [row for row in events if row["role"] == reviewer]
        assert any(row["call_id"] == review["call_id"] and row["candidate_source"] == "reviewed" for row in checks)
        flow = build_flow(session, inc.id, items=[])
        [card] = [node["card"] for node in flow["nodes"] if (node.get("card") or {}).get("claims")]
        assert any(row["quote"] == false_quote for row in card["claims"]["forged"])
        table = claim_table(inc.handoff)
        assert [row["call_id"] for row in card["claims"]["rows"]] == [row["call_id"] for row in table["rows"]]


def test_cached_agent_call_carries_the_new_logical_id_and_original_run(monkeypatch):
    inc = incident("analyzing")
    workflow = WorkflowRun(id=7, incident_id=inc.id, status="running", snapshot={})
    session = RoutingSession(inc, workflow)
    monkeypatch.setattr(db, "session", session.session)
    invocations = []

    def complete(*args):
        invocations.append(args[0])
        return LLMResult("", answer(), Usage(1, 2))

    cfg = AppConfig()
    engine = Engine(cfg, Settings(background=False), None, SimpleNamespace(name="offline", complete=complete), None)
    engine._workflow_run_id = workflow.id
    role = "k8s_analyst"
    model = cfg.workflows.group_roles["openai"][role]
    fresh, reused = [engine._call(inc.id, role, "Synthetic case", GROUP_SCHEMA, GroupMessage, [], role_model=model)
                     for _ in range(2)]
    finished = [row.detail for row in session.rows if isinstance(row, RunEvent) and row.kind == "agent_finished"]
    assert invocations == [role] and finished[-1]["cached"]
    assert fresh.agent_run_id == reused.agent_run_id
    assert fresh.call_id != reused.call_id
    assert [fresh.call_id, reused.call_id] == [row["call_id"] for row in finished]
