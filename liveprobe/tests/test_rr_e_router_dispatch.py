"""Bind the routing card to evidence delivered by a real classifier call."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from app import db
from app.flowgraph import build_flow, collection_key
from app.llm.base import LLMResult, Usage
from app.models import AgentRun, Incident, RoutingDecision, RunEvent, WorkflowRun
from test_application_runtime_integration import MemorySession
from test_premature_handoff import engine, pair


class RoutingSession(MemorySession):
    def add(self, row):
        if isinstance(row, (AgentRun, RoutingDecision, RunEvent, WorkflowRun)) and row.created_at is None:
            row.created_at = datetime.now(timezone.utc)
        super().add(row)

    def execute(self, statement):
        return [(row,) for row in self.scalars(statement)]


def test_engine_oom_precheck_routes_on_the_initial_collection_and_binds_its_card(monkeypatch):
    initial, followup = pair()
    ended = (initial.items[0].collected_at - timedelta(seconds=30)).isoformat()
    for bundle in (initial, followup):
        bundle.pods[0]["containers"][0].update(last_terminated_reason="OOMKilled", last_exit_code=137,
                                              last_terminated_at=ended)
        bundle.events = [{"reason": "OOMKilling", "type": "Warning", "last": ended}]
        next(row for row in bundle.items if row.source == "pod_status").payload = deepcopy(bundle.pods)
    followup.pods[0]["containers"][0]["restart_count"] += 1
    next(row for row in followup.items if row.source == "pod_status").payload = deepcopy(followup.pods)
    initial.logs = ["initial classifier log"]
    initial.add("loki", "delivery", {"lines": initial.logs}, collected_at=initial.items[0].collected_at)
    followup.logs = []

    runner = engine(monkeypatch, [initial, followup])
    monkeypatch.setattr(runner, "_run_decision", lambda *_: None)
    monkeypatch.setattr(runner, "_request_readings", lambda *_: None)
    prompts = []

    def complete(role, prompt, schema, model, effort, timeout):
        prompts.append(prompt)
        return LLMResult("", {"level": "NORMAL", "confidence": .99,
                              "rationale": "Review E7_error_logs and E99_unknown."}, Usage(1, 2))

    runner.provider.complete = complete
    now = datetime.now(timezone.utc)
    inc = Incident(id=1, namespace="dev", workload="delivery", fingerprint="dev/delivery", status="open",
                   title="OOM dispatch", signal_reasons=["TargetWorkloadOOMKilled"], signal_count=1,
                   created_at=now, updated_at=now, handoff={})
    session = RoutingSession(inc)
    monkeypatch.setattr(db, "session", session.session)
    runner.process(inc.id)

    assert len(prompts) == 1, [(row.kind, row.detail) for row in session.rows if isinstance(row, RunEvent)]
    [prompt] = prompts
    assert "initial classifier log" in prompt
    [run] = [row for row in session.rows if isinstance(row, WorkflowRun)]
    [observation] = run.snapshot["observations"]
    assert observation["phase"] == "pre_group"
    initial_key = collection_key([], run.snapshot["collection"])
    assert initial_key != collection_key([], observation["collection"])
    started, finished = [row.detail for row in session.rows if isinstance(row, RunEvent)
                         and row.kind in ("agent_started", "agent_finished") and row.detail["role"] == "router"]
    assert started["call_id"] and started["call_id"] == finished["call_id"]
    assert started["dispatch"]["collection_key"] == initial_key
    assert "E7_error_logs" in started["dispatch"]["evidence_refs"]
    flow = build_flow(session, inc.id, items=[])
    [card] = [node["card"] for node in flow["nodes"] if node["id"] == "router"]
    [classifier] = [step for step in card["steps"] if step["key"] == "llm"]
    assert classifier["refs"] == ["E7_error_logs"]
    assert classifier["items_ko"][0].startswith("E7_error_logs ·")
