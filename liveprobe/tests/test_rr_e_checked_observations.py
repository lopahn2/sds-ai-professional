"""Round-two coverage for rejected verifier calls and non-empty observed evidence."""
from types import SimpleNamespace

from app.config import AppConfig
from app.evidence import Bundle, freeze_collection
from app.flowgraph import evidence_overview
from app.interpret import Interpreter
from app.workflows import AgentCall, build_simple_graph
from test_agent_groups import SUMMARY, RAG, good
from test_rr_e_evidence import claims_fixture


def test_simple_retains_the_rejected_verifier_attempt_without_its_own_candidates():
    primary = claims_fixture()
    verdicts = [{"index": 1, "verdict": "contradicted", "reason": "second claim disagrees"},
                {"index": 0, "verdict": "supported", "reason": "first claim supported"}]
    verified = good(root_cause_candidates=[], candidate_verdicts=verdicts, verdict="supported",
                    evidence=primary["evidence"])
    forged = {**verified, "evidence": [{"ref": "E2_pods", "quote": "invented readiness",
                                       "supports": primary["root_cause_candidates"][0]["cause"]}]}
    attempts = iter([primary, forged, verified])
    roles = []

    def agent(role, _):
        roles.append(role)
        return AgentCall(True, next(attempts), len(roles))

    state = {"incident": {"workload": "inventory"}, "features": {}, "evidence": SUMMARY, "rag": RAG}
    handoff = build_simple_graph(agent).invoke(state)["handoff"]
    assert roles == ["signal_analyst", "result_verifier", "result_verifier"]
    failed = [row for row in handoff["claim_checks"] if row["agent_run_id"] == 2]
    assert [row["index"] for row in failed] == [0, 1]
    first, second = failed
    assert first["cause"] == primary["root_cause_candidates"][0]["cause"]
    assert first["quotes"] == [{"ref": "E2_pods", "quote": "invented readiness", "verified": False, "unknown_ref": False}]
    assert any("quote not found in cited source" in reason for reason in first["reasons"])
    assert second["verdict"] == "refuted" and "second claim disagrees" in second["reasons"]
    assert all(not row["accepted"] for row in failed)


def test_digest_omits_empty_loki_and_unobserved_exception_refs_in_model_and_card(monkeypatch):
    from contextlib import nullcontext
    import json
    from app import db, runtime_budget
    from app.models import Evidence, Interpretation

    bundle = Bundle("dev", "order", deployment={"replicas": 1})
    bundle.add("deployment", "order", bundle.deployment)
    bundle.add("loki", "order", {"lines": [], "_query": {"start": "synthetic", "end": "synthetic"}})
    bundle.add("code_refs", "order", {"frames": [], "exceptions": [], "reason": "최근 예외 로그 미관측"})
    rows = [SimpleNamespace(id=i, **item.__dict__) for i, item in enumerate(bundle.items, 1)]
    saved = SimpleNamespace(created_at=None, snapshot={"collection": freeze_collection(bundle)})
    inc = SimpleNamespace(id=1, fingerprint="synthetic", namespace="dev", workload="order", signal_reasons=[])
    stored = []

    class Session:
        def execute(self, _):
            return [(saved,)]

        def get(self, *_):
            return inc

        def scalar(self, _):
            return next((row for row in stored if isinstance(row, Interpretation)), None)

        def scalars(self, query):
            return rows if query.column_descriptions[0]["entity"] is Evidence else []

        def add(self, row):
            row.id = len(stored) + 1
            stored.append(row)

        def flush(self):
            pass

    session = Session()
    monkeypatch.setattr(db, "session", lambda: nullcontext(session))
    monkeypatch.setattr(runtime_budget, "for_incident", lambda *_, **__: None)

    def complete(_, __, ___, prompt, *_args):
        payload = json.loads(prompt[prompt.index('{"workload"'):])
        assert payload["ALLOWED_REFS"] == ["E1_deployment"]
        assert [row["ref"] for row in payload["evidence"]] == ["E1_deployment"]
        lines = [{"text_ko": "현재 배포 상태의 복제본을 확인했습니다.", "refs": [ref]} for ref in
                 ["E1_deployment", "E1_deployment", "E1_deployment", "E7_error_logs", "E8_code_refs"]]
        return SimpleNamespace(data={"lines": lines}, usage=None, duration_ms=1, provider_attempts=1)

    monkeypatch.setattr(runtime_budget, "complete", complete)
    assert Interpreter(AppConfig(), SimpleNamespace()).digest(inc.id)
    digest = evidence_overview(session, inc, [], rows)["digest"]
    assert digest["state"] == "ready" and len(digest["lines"]) == 3
    assert all(line["refs"] == ["E1_deployment"] for line in digest["lines"])
