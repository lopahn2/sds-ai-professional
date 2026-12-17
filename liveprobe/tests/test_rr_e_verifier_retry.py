"""Keep independent review indexes and each verifier's own quote evidence."""
from app.claims_ko import claim_table
from app.workflows import AgentCall, build_simple_graph
from test_agent_groups import RAG, SUMMARY, good
from test_rr_e_evidence import claims_fixture


def test_successful_retry_keeps_first_verifiers_own_rejected_quote_on_card():
    primary = claims_fixture()
    verdicts = [{"index": 1, "verdict": "contradicted", "reason": "second claim disagrees"},
                {"index": 0, "verdict": "supported", "reason": "first claim supported"}]
    passed = good(root_cause_candidates=[], candidate_verdicts=verdicts, verdict="supported",
                  evidence=primary["evidence"])
    own = {"cause": "verifier-only diagnosis", "confidence": .7, "evidence_refs": ["E2_pods"]}
    bad_quote = {"ref": "E2_pods", "quote": "invented verifier-only readiness",
                 "supports": own["cause"]}
    rejected = {**passed, "root_cause_candidates": [own], "evidence": [*passed["evidence"], bad_quote]}
    calls = iter(enumerate([primary, rejected, passed], 1))

    def agent(*_):
        run_id, output = next(calls)
        return AgentCall(True, output, run_id)

    state = {"incident": {"workload": "inventory"}, "features": {}, "evidence": SUMMARY, "rag": RAG}
    handoff = build_simple_graph(agent).invoke(state)["handoff"]
    table = claim_table(handoff)
    first = [row for row in table["rows"] if row["agent_run_id"] == 2]
    assert [(row["candidate_source"], row["index"], row["verdict"]) for row in first] == [
        ("reviewed", 0, "supported"), ("reviewed", 1, "refuted"), ("own", 0, "unconfirmed"),
    ]
    assert first[-1]["cause_raw"] == own["cause"] and "quote not found in cited source" in first[-1]["reason_raw"]
    assert not any(row["accepted"] for row in first)
    assert any(row["agent_run_id"] == 3 for row in table["rows"])
    assert [entry["quote"] for entry in table["forged"]] == [bad_quote["quote"]]
