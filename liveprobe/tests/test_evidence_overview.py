"""근거 수집 card (2026-11-28): verdict, rule findings as a checklist, and a cited situation summary."""
import json

from conftest import needs_db
from app.findings_ko import findings_ko, verdict_ko
from test_p15_narrative import seed

POOL = {"kind": "db_pool_state", "active": 5, "max": 5, "pending": 12,
        "active_trend": {"never_released": True, "resets_to_minimum": 2}}
RESTART = {"kind": "recent_restart", "pod": "stock-1", "container": "app", "restart_count": 3,
           "last_terminated_reason": "Error", "last_exit_code": 137, "liveness_failures": 4}


def test_findings_read_as_a_checklist_most_severe_first():
    rows = findings_ko([RESTART, POOL, {"kind": "unknown_kind"}, POOL])
    assert [r["kind"] for r in rows] == ["db_pool_state", "recent_restart"]          # danger first, duplicate once
    pool, restart = rows
    assert pool["label_ko"] == "DB 커넥션 풀이 가득 찼습니다" and pool["severity"] == "danger"
    assert "사용 중 5/5" in pool["detail_ko"] and "대기 스레드 12" in pool["detail_ko"] and "반환되지 않음" in pool["detail_ko"]
    assert restart["label_ko"] == "liveness 실패로 컨테이너가 재시작됐습니다" and "liveness 실패 4회" in restart["detail_ko"]
    assert verdict_ko("fault_observed")["label_ko"] == "장애 관측 중" and verdict_ko("nonsense") is None


class DigestProvider:
    name = "codex_cli"

    def __init__(self, lines):
        self.calls, self.lines = [], lines

    def complete(self, role, prompt, schema, model, effort, timeout):
        from app.llm.base import LLMResult, Usage
        self.calls.append({"role": role, "prompt": prompt, "model": model, "effort": effort})
        return LLMResult(text="", data={"lines": self.lines}, usage=Usage(input_tokens=300, output_tokens=80), duration_ms=5)


def _overview(iid):
    from app import db
    from app.flowgraph import build_flow
    with db.session() as s:
        return next(n for n in build_flow(s, iid)["nodes"] if n["id"] == "evidence")["card"]


@needs_db
def test_evidence_card_carries_verdict_and_omits_mixed_citation_summary(db_url):
    from app import db
    from app.config import AppConfig
    from app.interpret import Interpreter
    from app.models import AgentRun, Interpretation, RoutingDecision
    iid = seed()
    with db.session() as s:
        rd = s.query(RoutingDecision).filter_by(incident_id=iid).first()
        rd.features = {**(rd.features or {}), "evidence_state": "fault_observed"}
    card = _overview(iid)
    assert card["verdict"]["label_ko"] == "장애 관측 중"
    assert card["digest"]["state"] in ("absent", "pending") and card["digest"]["lines"] == []
    good = [{"text_ko": "inventory Pod가 메모리 초과로 세 번 재시작했습니다.", "refs": ["E2_pods"]},
            {"text_ko": "Service에 준비된 연결 대상이 없습니다.", "refs": ["E3_service", "E99_invented"]},
            {"text_ko": "order 호출의 절반이 5xx로 실패합니다.", "refs": ["E6_metrics"]},
            {"text_ko": "english only line", "refs": ["E2_pods"]},
            {"text_ko": "근거 없는 줄입니다.", "refs": ["E77_none"]}]
    p = DigestProvider(good)
    assert Interpreter(AppConfig(), p).digest(iid) is True
    assert len(p.calls) == 1 and p.calls[0]["model"] == "gpt-6-luna" and "ALLOWED_REFS" in p.calls[0]["prompt"]
    assert Interpreter(AppConfig(), p).digest(iid) is False and len(p.calls) == 1    # once per collection
    card = _overview(iid)
    assert card["digest"] == {"state": "omitted", "lines": []}
    with db.session() as s:
        stored = s.query(Interpretation).filter(Interpretation.item_key.like("digest:%")).one()
        assert len(json.loads(stored.ko)) == 2
        assert s.get(AgentRun, stored.agent_run_id).role == "interpreter"


@needs_db
def test_too_few_valid_lines_are_not_shown_and_evaluation_gets_no_summary(db_url):
    from app import db
    from app.config import AppConfig
    from app.interpret import Interpreter
    from app.models import Incident
    iid = seed()
    p = DigestProvider([{"text_ko": "inventory Pod가 재시작했습니다.", "refs": ["E2_pods"]}])
    assert Interpreter(AppConfig(), p).digest(iid) is True
    assert _overview(iid)["digest"] == {"state": "omitted", "lines": []}
    other = seed()
    with db.session() as s:
        s.get(Incident, other).fingerprint = "eval/case/arm"
    assert Interpreter(AppConfig(), DigestProvider([])).digest(other) is False


def test_claim_table_reads_the_stored_verification():
    from app.claims_ko import claim_table
    handoff = {"root_cause_candidates": [
        {"index": 0, "cause": "pool pinned to old primary", "cause_ko": "풀 연결이 구 primary에 고정됐습니다.", "verifier": "supported",
         "confidence": 0.75, "evidence_refs": ["E7_error_logs"], "verified_quotes": [{"ref": "E7_error_logs", "quote": "sqlstate=25006"}]},
        {"index": 1, "cause": "callers retry", "verifier": "insufficient", "confidence": 0.3, "verified_quotes": []}],
        "verification": {"verdict": "supported", "candidate_verdicts": [{"index": 0, "verdict": "supported", "reason": "E7 shows it"},
                                                                       {"index": 1, "verdict": "insufficient", "reason": "no caller logs"}],
                         "citations": {"forged_quotes": [{"ref": "E2_pods", "quote": "made up", "why": "not in evidence"}],
                                       "unknown_refs": ["E99"], "verified_quotes": 1}}}
    table = claim_table(handoff, {"E7_error_logs": "로그(Loki)"})
    first, second = table["rows"]
    assert (first["verdict_ko"], first["accepted"], first["reason_raw"]) == ("지지", True, "E7 shows it")
    assert first["quotes"] == [{"ref": "E7_error_logs", "ref_ko": "로그(Loki)", "quote": "sqlstate=25006"}]
    assert (second["verdict_ko"], second["accepted"], second["cause_ko"]) == ("미확인", False, None)
    assert table["forged"][0]["why"] == "not in evidence" and table["unknown_refs"] == ["E99"]
    assert claim_table(None) is None
