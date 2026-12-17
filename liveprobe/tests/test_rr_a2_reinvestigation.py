"""API and workflow acceptance for one read-only round, including mixed quota failures."""
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, select

from app import db, engine as E, reinvestigation as RI, remediation_plans as RP
from app.config import AppConfig, Settings
from app.evidence import freeze_collection
from app.llm.base import LLMError, LLMResult, Usage
from app.llm.codex_pool import Account, CodexPoolProvider
from app.models import (Action, Evidence, Incident, OperatorCommand, OperatorMessage, OperatorQuestion, RemediationPlan,
                        Setting, WorkflowRun)
from app.router import CRITICAL_SOURCES
from conftest import needs_db
from test_application_runtime_integration import MemorySession
from test_remediation_plans import output
from test_rr_a1_execution import offline_store  # noqa: F401
from test_rr_a2_evidence import RAW_QUESTION, bundle

pytestmark = pytest.mark.autonomy


@pytest.fixture
def serialized_offline_store(offline_store):
    # SQLite ignores SELECT FOR UPDATE. Serialize ledger writes as PostgreSQL does.
    event.listen(db.engine(), "begin", lambda connection: connection.exec_driver_sql("BEGIN IMMEDIATE"))


def good_result():
    return LLMResult("", {"summary": "synthetic fresh observation", "evidence": [],
                          "root_cause_candidates": [], "counter_evidence": [], "confidence": .9,
                          "next_action": "handoff", "recommended_steps": [], "action": None,
                          "verdict": "not_applicable", "candidate_verdicts": []}, Usage(7, 1))


@pytest.mark.parametrize("body", ["다시 조사해 주세요", "재조사", "다시 분석", "Investigate again", "re-run"])
def test_explicit_positive_chat_triggers_reinvestigation(body):
    assert RI.chat_trigger(body)


@pytest.mark.parametrize("body", ["다시 조사하지 마", "다시 조사 말고 메모만", "don't investigate again",
                                  "do not re-run", "안 해도 돼, 재조사", "추가 정보입니다"])
def test_negated_or_unrelated_chat_does_not_trigger(body):
    assert not RI.chat_trigger(body)


def provider_for_mode(mode):
    if mode == "account_auth_then_quota":
        primary = Mock(name="primary", complete=Mock(side_effect=LLMError("auth", "synthetic")))
        spare = Mock(name="spare", complete=Mock(side_effect=LLMError("quota", "synthetic", usage=Usage(7, 1))))
        provider = CodexPoolProvider([Account("primary", primary), Account("spare", spare)], clock=lambda: 0)
    else:
        calls = []

        def complete(role, prompt, *_args):
            already_called = any(name == role for name, _ in calls)
            calls.append((role, prompt))
            if mode == "invalid_output_then_quota" and not already_called:
                return LLMResult("", {}, Usage(7, 1))
            if mode == "ok":
                result = good_result()
                if role == "safety_verifier":
                    result.data["evidence"] = [{"ref": "E3_service", "quote": "svc-id", "supports": "service identity"}]
                return result
            kind = mode if mode in {"budget", "auth"} else "quota"
            raise LLMError(kind, "synthetic", usage=Usage(7, 1))

        provider = Mock(name="offline", complete=Mock(side_effect=complete), next_available_in=lambda: 300)
        provider.name = "offline"
        provider.manages_provider_attempts = False
        provider.capture_events = None
        provider.observed_calls = calls

    return provider


def setup_lane(monkeypatch, mode, *, healthy=False, level="HIGH_RISK", legacy=False):
    now = datetime.now(timezone.utc)
    clock = [now]
    monkeypatch.setattr(RI, "utcnow", lambda: clock[0])
    old = bundle(now - timedelta(seconds=301), selector="frozen-e3")
    with db.session() as session:
        inc = Incident(id=1803, namespace="dev", workload="stock", fingerprint="dev/stock",
                       status="awaiting_operator", severity_level=level, signal_reasons=["NoEndpoints"],
                       status_reason=RP.question_text("planner_failed"))
        session.add(inc)
        run = WorkflowRun(incident_id=1803, status="succeeded", phase="analysis",
                          snapshot={"collection": freeze_collection(old), "incident_runtime": {
                              "provider_attempts": 2, "charged_usd": .01,
                          }, "role_attempts": [{"role": role, "final_kind": "quota_wait",
                                                "attempt_errors": [{"kind": "quota_wait"}]}
                                               for role in ("evidence_curator", "safety_verifier")]})
        session.add(run)
        for index in range(16):
            session.add(Evidence(incident_id=1803, source="service", target=f"old-{index}",
                                 payload={"selector": "stale-row"}, collected_at=now - timedelta(minutes=8)))
        q = OperatorQuestion(incident_id=1803, reason_code="planner_failed", status="open",
                             question_ko=RAW_QUESTION if legacy else RP.question_text("planner_failed"))
        session.add(q)
        session.flush()
        qid = q.id

    provider = provider_for_mode(mode)

    cfg = AppConfig()
    cfg.llm.timeout_s = 1
    cfg.workflows.deadline_s = 30
    cfg.recovery.observation_interval_s = .1
    if mode == "quota_then_group_stop":
        cfg.workflows.max_cost_usd["NORMAL"] = .02  # Admit the log summarizer, but stop the Kubernetes analyst.
    runner = E.Engine(cfg, Settings(background=False, quota_recheck_s=300), None, provider, None)
    runner._propose_and_run = Mock(side_effect=AssertionError("typed action proposed during read-only round"))
    runner._guard_new_change = Mock(side_effect=AssertionError("change guard called during read-only round"))

    def collect(*args, **kwargs):
        current = bundle(datetime.now(timezone.utc), selector="fresh-e3")
        current.deployment["available_replicas"] = 1
        if not healthy:
            current.service["ready_endpoints"] = 0
            current.service["matching_pods"] = []
            current.service["pods_labeled_app_eq_service"] = True
        return current

    read = Mock(side_effect=collect)
    monkeypatch.setattr(E, "collect", read)
    service = RP.PlanService(cfg, provider, None, runner)
    return service, qid, clock, read


def api_client(monkeypatch, service):
    from app import main
    from app.auth import require_user

    monkeypatch.setitem(main.STATE, "plans", service)
    monkeypatch.setitem(main.app.dependency_overrides, require_user, lambda: "operator")
    return TestClient(main.app)


def rows():
    with db.session() as session:
        inc = session.get(Incident, 1803)
        return inc, RI.reinvestigation_runs(session, inc.id), list(session.scalars(select(OperatorQuestion).order_by(OperatorQuestion.id)))


def wait_for_dispatch(service):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        with service._dispatch_lock:
            if not service._dispatching:
                return
        sleep(.01)
    pytest.fail("background dispatch did not finish")


def assert_no_writes(service):
    service.engine._propose_and_run.assert_not_called()
    service.engine._guard_new_change.assert_not_called()
    with db.session() as session:
        assert session.scalar(select(Action)) is None
        assert session.scalar(select(OperatorCommand)) is None


@needs_db
@pytest.mark.parametrize("healthy", [True, False])
def test_1803_reinvestigate_uses_fresh_refs_and_one_read_only_round(db_url, monkeypatch, healthy):
    service, qid, _, read = setup_lane(monkeypatch, "ok", healthy=healthy, legacy=True)
    client = api_client(monkeypatch, service)
    request = {"question_id": qid, "request_id": "same-button-request"}
    result = client.post("/api/incidents/1803/reinvestigate", json=request)
    assert result.status_code == 202, result.text
    duplicate = client.post("/api/incidents/1803/reinvestigate", json=request)
    assert duplicate.json()["run_id"] == result.json()["run_id"]
    late_chat = client.post("/api/incidents/1803/messages",
                            json={"body": "다시 조사", "question_id": qid, "client_message_id": "late-chat"})
    assert late_chat.json()["intent"] == "note"
    inc, runs, _ = rows()
    assert len(runs) == 1 and runs[0].snapshot["reinvestigation"]
    calls = service.provider.observed_calls
    assert [role for role, _ in calls] == ["evidence_curator", "safety_verifier"]
    assert all("E3_service" in prompt and "fresh-e3" in prompt and "frozen-e3" not in prompt for _, prompt in calls)
    assert read.call_count == (2 if healthy else 1)
    assert_no_writes(service)
    with db.session() as session:
        plan = session.scalar(select(RemediationPlan))
        if healthy:
            assert inc.status in {"resolved", "recovery_review"} and inc.handoff["observed_recovery"]
            assert plan is None
        else:
            assert inc.status == "awaiting_operator"
            assert (plan.origin, plan.status) == ("reinvestigate", "planning")


def test_normal_round_with_verified_restart_only_reaches_executor_in_ordinary_mode(serialized_offline_store, monkeypatch):
    service, qid, _, read = setup_lane(monkeypatch, "ok", level="NORMAL")
    runner, provider = service.engine, service.provider
    calls = []
    cause = "Service selector mismatch"
    evidence = [{"ref": "E3_service", "quote": '"selector": {"app": "fresh-e3"}', "supports": cause}]
    action = {"type": "rollout_restart", "target": "stock", "why": "Recycle the stuck service process"}

    def suggest(role, *_args):
        calls.append(role)
        result = good_result()
        if role == "log_summarizer":
            return result
        result.data.update(next_action="act", action=action, evidence=evidence, confidence=.99)
        if role == "group_verifier":
            result.data.update(verdict="supported", candidate_verdicts=[{"index": 0, "verdict": "supported", "reason": "Checked E3"}])
        else:
            result.data["root_cause_candidates"] = [{"cause": cause, "confidence": .99, "evidence_refs": ["E3_service"]}]
        return result

    provider.complete.side_effect = suggest
    claim = service.claim_reinvestigation(1803, qid, "normal", "operator")
    runner.reinvestigate(1803, "operator", "normal")
    inc, runs, _ = rows()
    assert claim["run_id"] == runs[0].id and runs[0].status == "succeeded"
    assert inc.handoff["workflow_status"] == "verified"
    assert "group_verifier" in calls and read.call_count == 1
    assert_no_writes(service)

    runner._guard_new_change.side_effect = None
    runner._guard_new_change.return_value = False
    runner._propose_and_run.side_effect = None
    runner._propose_and_run.return_value = True
    decision = E.R.Decision("NORMAL", E.R.WORKFLOW["NORMAL"], {}, "synthetic", None, "normal",
                            policy=E.R.score_models("NORMAL", runner.cfg))
    runner._run_decision(1803, decision, bundle(selector="fresh-e3"), {"workload": "stock", "signals": ["NoEndpoints"]},
                         "adaptive", {})
    runner._guard_new_change.assert_called_once()
    runner._propose_and_run.assert_called_once()
    assert runner._propose_and_run.call_args.args[2]["type"] == "rollout_restart"


@needs_db
def test_restart_reopens_original_question_without_read_or_replay(db_url, monkeypatch):
    service, qid, _, read = setup_lane(monkeypatch, "ok")
    claim = service.claim_reinvestigation(1803, qid, "crash", "operator")
    with db.session() as session:
        session.get(WorkflowRun, claim["run_id"]).phase = "reinvestigation_collecting"
    service.engine.recover_on_startup()
    inc, runs, questions = rows()
    assert inc.status == "awaiting_operator" and questions[0].status == "open" and questions[0].id == qid
    assert runs[0].status == "interrupted" and not service.engine._scheduled
    read.assert_not_called()


@pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])
def test_chat_answer_and_note_are_bound_deduplicated_and_applied(store, request, monkeypatch):
    request.getfixturevalue(store)
    service, qid, _, _ = setup_lane(monkeypatch, "ok", healthy=True)
    client = api_client(monkeypatch, service)
    negated = client.post("/api/incidents/1803/messages", json={
        "body": "다시 조사하지 마", "client_message_id": "unbound-negated",
    }).json()
    assert negated["intent"] == "note" and not rows()[1]
    answer = {"body": "Deployment를 재시작해 주세요", "question_id": qid, "client_message_id": "direction"}
    first = client.post("/api/incidents/1803/messages", json=answer)
    assert first.status_code == 202 and first.json()["intent"] == "question_answer"
    assert client.post("/api/incidents/1803/messages", json=answer).json() == first.json()
    late = client.post("/api/incidents/1803/messages", json={**answer, "client_message_id": "late"}).json()
    assert late["intent"] == "note"
    with db.session() as session:
        messages = list(session.scalars(select(OperatorMessage)))
        assert len(messages) == 3 and all(msg.applied_at is not None for msg in messages)
        plan = session.scalar(select(RemediationPlan))
        assert plan.origin == "answer" and plan.steps["answer"] == answer["body"]
        assert session.scalar(select(OperatorCommand)) is None
    import time

    service.engine._sleep = lambda _seconds: time.sleep(.11)
    service.provider.complete.side_effect = None
    service.provider.complete.return_value = LLMResult("", output(kubernetes_operations=[]), Usage(7, 1))
    service.tick()
    inc, _, _ = rows()
    assert inc.status in {"resolved", "recovery_review"} and inc.handoff["observed_recovery"]
    assert_no_writes(service)


@needs_db
@pytest.mark.parametrize("mode, level, scheduled", [
    ("quota", "HIGH_RISK", True),
    ("budget", "HIGH_RISK", False),
    ("auth", "HIGH_RISK", False),
    ("account_auth_then_quota", "HIGH_RISK", False),
    ("invalid_output_then_quota", "HIGH_RISK", False),
    ("quota_then_group_stop", "NORMAL", False),
])
def test_real_round_only_schedules_pure_quota_wait(db_url, monkeypatch, mode, level, scheduled):
    service, qid, clock, read = setup_lane(monkeypatch, mode, level=level)
    service.claim_reinvestigation(1803, qid, mode, "operator")
    service.engine.reinvestigate(1803, "operator", mode)
    _, runs, questions = rows()
    assert len(runs) == 1 and read.call_count == 1
    snapshot = runs[0].snapshot
    assert snapshot["role_attempts"]
    recorded = {error["kind"] for row in snapshot["role_attempts"] for error in row["attempt_errors"]}
    if mode == "account_auth_then_quota":
        assert {"account_auth_failed", "account_limited"} <= recorded
    if mode == "invalid_output_then_quota":
        assert {"invalid_output", "quota_wait"} <= recorded
    if mode == "quota_then_group_stop":
        assert "group_stop" in snapshot["analysis_errors"] and "quota_wait" in recorded
    open_rows = [q for q in questions if q.status == "open"]
    assert len(open_rows) == 1
    q = open_rows[0]
    assert (q.retry_state == "scheduled") is scheduled
    assert q.reason_code == ("analysis_quota" if scheduled else "analysis_incomplete")
    if scheduled:
        assert q.retry_at == clock[0] + timedelta(seconds=300)
        clock[0] = q.retry_at - timedelta(microseconds=1)
        service.tick()
        assert read.call_count == 1
        clock[0] = q.retry_at
        read.side_effect = None
        read.return_value = bundle(failed=CRITICAL_SOURCES)
        service.tick()
        wait_for_dispatch(service)
        service.tick()
        assert read.call_count == 2
        _, runs, questions = rows()
        assert len(runs) == 2 and runs[-1].snapshot["trigger"] == "automatic"
        assert "role_attempts" not in runs[-1].snapshot
        assert [q.reason_code for q in questions if q.status == "open"] == ["observation_failed"]
    assert_no_writes(service)


@needs_db
def test_manual_reinvestigation_cancels_schedule_and_automatic_counter_is_capped(db_url, monkeypatch):
    service, qid, clock, _ = setup_lane(monkeypatch, "quota")
    service.claim_reinvestigation(1803, qid, "first", "operator")
    service.engine.reinvestigate(1803, "operator", "first")
    _, _, questions = rows()
    manual = questions[-1]
    service.claim_reinvestigation(1803, manual.id, "early", "operator")
    service.engine.reinvestigate(1803, "operator", "early")
    for _ in range(RI.MAX_AUTO_RUNS):
        _, _, questions = rows()
        clock[0] = questions[-1].retry_at
        assert service.tick_retries(None, service.owner) == 1
        wait_for_dispatch(service)
    _, runs, questions = rows()
    assert len(runs) == RI.MAX_AUTO_RUNS + 2
    assert questions[-1].retry_at is None and questions[-1].status == "open"
    assert next(q for q in questions if q.id == manual.id).retry_state == "cancelled"


def test_supplement_plan_uses_new_time_budget_under_the_same_incident_cap(monkeypatch):
    from app.runtime_budget import for_incident

    cfg = AppConfig()
    original = WorkflowRun(id=1, incident_id=1803, status="succeeded",
                           snapshot={"incident_runtime": {"started_at": 1, "charged_usd": 1.0,
                                                          "provider_attempts": 20}})
    memory = MemorySession(Incident(id=1803), original)
    monkeypatch.setattr(db, "session", memory.session)

    runtime = for_incident(cfg, 1803, plan_id=18)
    model = cfg.autonomy.remediation_planner.model
    span = runtime.reserve("remediation_planner", "supplement", model, 1)
    runtime.finish(*span, Usage(10, 10), None)
    assert original.snapshot["planner_runtime"]["18"]["provider_attempts"] == 1
    assert original.snapshot["incident_runtime"]["provider_attempts"] == 20
    assert original.snapshot["incident_runtime"]["charged_usd"] > 1


def test_runtime_per_round_limits_share_incident_cost(monkeypatch):
    from app.runtime_budget import for_incident

    cfg = AppConfig()
    cfg.llm.timeout_s = 1
    original = WorkflowRun(id=1, incident_id=1803, status="succeeded",
                           snapshot={"incident_runtime": {"charged_usd": 1.0, "provider_attempts": 20}})
    round_run = WorkflowRun(id=2, incident_id=1803, status="running", snapshot={"reinvestigation": True})
    memory = MemorySession(Incident(id=1803), original, round_run)
    monkeypatch.setattr(db, "session", memory.session)
    runtime = for_incident(cfg, 1803, run_id=2, max_attempts=1)
    model = cfg.llm.roles["signal_analyst"].model
    span = runtime.reserve("signal_analyst", "fresh", model, 1)
    runtime.finish(*span, Usage(10, 10), None)
    assert round_run.snapshot["round_runtime"]["provider_attempts"] == 1
    assert original.snapshot["incident_runtime"]["provider_attempts"] == 20
    assert original.snapshot["incident_runtime"]["charged_usd"] > 1
    with pytest.raises(LLMError, match="budget"):
        runtime.reserve("signal_analyst", "fresh", model, 1)


@pytest.mark.parametrize("mode, level, expected", [
    ("quota", "HIGH_RISK", "analysis_quota"),
    ("budget", "HIGH_RISK", "analysis_incomplete"),
    ("auth", "HIGH_RISK", "analysis_incomplete"),
    ("account_auth_then_quota", "HIGH_RISK", "analysis_incomplete"),
    ("invalid_output_then_quota", "HIGH_RISK", "analysis_incomplete"),
    ("quota_then_group_stop", "NORMAL", "analysis_incomplete"),
])
def test_provider_and_pre_call_failures_recorded_by_real_analysis_round(monkeypatch, mode, level, expected):
    provider = provider_for_mode(mode)
    cfg = AppConfig()
    cfg.llm.timeout_s = 1
    cfg.workflows.deadline_s = 30
    if mode == "quota_then_group_stop":
        cfg.workflows.max_cost_usd["NORMAL"] = .02  # Admit the log summarizer, but stop the Kubernetes analyst.
    inc = Incident(id=1803, namespace="dev", workload="stock", status="analyzing", signal_reasons=["NoEndpoints"])
    run = WorkflowRun(id=4, incident_id=inc.id, status="running", snapshot={"reinvestigation": True})
    memory = MemorySession(inc, run)
    monkeypatch.setattr(db, "session", memory.session)
    from app.runtime_budget import for_incident

    runner = E.Engine(cfg, Settings(background=False, quota_recheck_s=300), None, provider, None)
    runner._workflow_run_id = run.id
    runner._incident_runtime = for_incident(cfg, inc.id, run_id=run.id)
    decision = E.R.Decision(level, E.R.WORKFLOW[level], {}, "synthetic", None, "reinvestigation",
                            policy=E.R.score_models(level, cfg))
    runner._run_decision(inc.id, decision, bundle(), {"workload": inc.workload, "signals": inc.signal_reasons},
                         "adaptive", {}, analysis_only=True)
    assert RI.retry_reason(run.snapshot) == expected
    observed_errors = {error["kind"] for row in run.snapshot["role_attempts"] for error in row["attempt_errors"]}
    if mode == "account_auth_then_quota":
        assert {"account_auth_failed", "account_limited"} <= observed_errors
    if mode == "invalid_output_then_quota":
        assert {"invalid_output", "quota_wait"} <= observed_errors
    if mode == "quota_then_group_stop":
        assert run.snapshot["analysis_errors"] == ["group_stop"]
        assert "quota_wait" in observed_errors
    assert not any(isinstance(row, (Action, OperatorCommand)) for row in memory.rows)


def test_retry_time_precedence_and_fallback():
    clock = datetime(2026, 11, 29, tzinfo=timezone.utc)
    reset = clock + timedelta(seconds=90)
    snapshot = {"role_attempts": [{"attempt_errors": [{"kind": "quota", "reset_at": reset.isoformat()}]}]}
    pool = Mock(next_available_in=lambda: 30)
    assert RI.next_retry(pool, clock, snapshot) == reset
    assert RI.next_retry(pool, clock, {}) == clock + timedelta(seconds=30)
    assert RI.next_retry(object(), clock, {}) == clock + timedelta(minutes=30)


@pytest.mark.parametrize("strategy", ["single", "fixed_group"])
def test_evaluation_reinvestigation_uses_saved_arm_and_skips_all_retrieval(serialized_offline_store, monkeypatch, strategy):
    from app import evalrun, resolution_memory
    from app.agent_groups import GROUP_ROLES
    from app.config import RoleModel
    from app.eval_retrieval import PATHS

    single = strategy == "single"
    service, qid, _, read = setup_lane(monkeypatch, "ok", level="HIGH_RISK" if single else "NORMAL")
    role = RoleModel(model="gpt-6.2-sol", effort="high")
    expected_roles = ("signal_analyst",) if single else GROUP_ROLES["NORMAL"]
    sealed = service.cfg.model_copy(deep=True)
    if not single:
        sealed.router.model_quality = {role.model: 1.0}
    for name in expected_roles:
        sealed.llm.roles[name] = role
    with db.session() as session:
        inc = session.get(Incident, 1803)
        inc.fingerprint = f"eval/case/{strategy}/1"
        inc.evaluation_run_id = "eval-round"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        original = session.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == inc.id))
        original.snapshot = {**original.snapshot, "execution": {"config": sealed.model_dump(mode="json")}}
        session.add(Setting(key=evalrun.DRIVER_PREFIX + str(inc.id), value={"arm": {
            "strategy": strategy, "rag": "off", "roles": {"signal_analyst": role.model_dump(mode="json")},
        }}))

    engine_operations = {name: Mock() for name in ("_rag", "_memory_precedent", "_inherit_precedent")}
    for name, operation in engine_operations.items():
        monkeypatch.setattr(service.engine, name, operation)
    reuse = Mock()
    monkeypatch.setattr(resolution_memory, "precedent", reuse)
    service.claim_reinvestigation(1803, qid, "saved-arm", "operator")
    assert service.tick_retries({1803}, "eval:eval-round:driver") == 1
    wait_for_dispatch(service)
    calls = [(name, model, effort) for (name, _, _, model, effort, _), _kwargs
             in service.provider.complete.call_args_list]
    if single:
        assert calls == [("signal_analyst", role.model, role.effort)]
    else:
        assert {name for name, _, _ in calls} == set(expected_roles)
        assert next(call for call in calls if call[0] == "k8s_analyst") == ("k8s_analyst", role.model, role.effort)
    for operation in (*engine_operations.values(), reuse):
        operation.assert_not_called()
    round_run, = rows()[1]
    assert round_run.status != "running"
    spans = round_run.snapshot["round_runtime"]["spans"]
    assert sorted(span["role"] for span in spans) == sorted(name for name, _, _ in calls)
    assert all(span["status"] == "succeeded" for span in spans)
    receipt = evalrun._end_receipt(1803, True)
    assert receipt["rag"] == "off" and receipt["rag_validation"]["valid"]
    assert {point: entry["attempts"] for point, entry in receipt["rag_retrieval"].items()} == dict.fromkeys(PATHS, 0)
    reached = {point for point, entry in receipt["rag_retrieval"].items() if entry["reached"]}
    assert reached == set(PATHS)
    assert read.call_count == 1
    assert_no_writes(service)


@needs_db
@pytest.mark.parametrize("db_url", ["0013"], indirect=True)
def test_legacy_question_upgrade_hides_model_text_and_retains_button(db_url, monkeypatch):
    from sqlalchemy import text
    from app.flowgraph import _G, build_flow
    from app.main import get_incident, run_events
    from app.models import AgentRun

    missing = "모든 Pod의 상태를 확인해 주세요"
    legacy_output = output(summary_ko="조치 계획 작성 결과", confident=False, kubernetes_operations=[],
                           question_ko=RAW_QUESTION, missing_ko=[missing])
    legacy_output.pop("question_kind")
    with db.session() as session:
        session.execute(text("""
            INSERT INTO incidents (id, fingerprint, namespace, workload, status, severity_level, title,
                                   signal_count, signal_reasons, status_reason, created_at, updated_at)
            VALUES (1803, 'dev/stock', 'dev', 'stock', 'awaiting_operator', 'HIGH_RISK', 'Synthetic legacy incident',
                    1, '["NoEndpoints"]', :reason, now(), now())
        """), {"reason": "운영자 답변 대기: " + RAW_QUESTION})
        qid = session.scalar(text("""
            INSERT INTO operator_questions (incident_id, reason_code, known_ko, missing_ko, question_ko, status, created_at)
            VALUES (1803, 'no_confident_plan', '[]', jsonb_build_array(CAST(:missing AS text)), :question, 'open', now())
            RETURNING id
        """), {"question": RAW_QUESTION, "missing": missing})
        session.execute(text("""
            INSERT INTO run_events (incident_id, seq, kind, actor, summary, detail, created_at)
            VALUES (1803, 1, 'note', 'liveprobe', :question,
                    jsonb_build_object('question_id', CAST(:qid AS bigint), 'reason_code', 'no_confident_plan'), now())
        """), {"question": RAW_QUESTION, "qid": qid})
        session.add(AgentRun(incident_id=1803, role="remediation_planner", provider="fixture", model="fake",
                             status="succeeded", estimated_cost_usd=0, duration_ms=3,
                             output=legacy_output))
    db.run_migrations(db_url)

    with db.session() as session, monkeypatch.context() as patch:
        # E owns the stage conclusion. Supply its projection while testing the persisted 0013
        # row and A2's real question card and event API against the pinned base.
        node = _G.node

        def project_question(graph, nid, kind, *args, **kwargs):
            if nid == f"question:{qid}":
                kwargs["conclusion_ko"] = RP.question_view(session.get(OperatorQuestion, qid))["question_ko"]
            return node(graph, nid, kind, *args, **kwargs)

        patch.setattr(_G, "node", project_question)
        flow = build_flow(session, 1803)
    detail = get_incident(1803, user="operator")
    agent_run, = detail["agent_runs"]
    assert agent_run["output"]["summary_ko"] == "조치 계획 작성 결과"
    assert {"question_ko", "missing_ko"}.isdisjoint(agent_run["output"])
    server_text = RP.question_text("no_confident_plan")
    question_node = next(node for node in flow["nodes"] if node["id"] == f"question:{qid}")
    assert question_node["conclusion_ko"] == question_node["card"]["question_ko"] == server_text
    surfaces = [RP.listing(1803), flow, detail, run_events(1803, 0, user="operator")]
    assert all(server_text in str(surface) and RAW_QUESTION not in str(surface) and missing not in str(surface)
               for surface in surfaces)
    cfg = AppConfig()
    provider = provider_for_mode("ok")
    engine = E.Engine(cfg, Settings(background=False), None, provider, None)
    service = RP.PlanService(cfg, provider, None, engine)
    monkeypatch.setattr(E, "collect", Mock(return_value=bundle(failed=CRITICAL_SOURCES)))
    client = api_client(monkeypatch, service)
    response = client.post("/api/incidents/1803/reinvestigate", json={"question_id": qid, "request_id": "legacy-button"})
    assert response.status_code == 202, response.text
    assert rows()[1][0].snapshot["question_id"] == qid


@needs_db
def test_restart_reschedules_orphaned_retry_claim(db_url, monkeypatch):
    service, qid, clock, read = setup_lane(monkeypatch, "ok")
    with db.session() as session:
        q = session.get(OperatorQuestion, qid)
        q.retry_state = "claimed"
        q.retry_at = clock[0] + timedelta(minutes=15)
    service.engine.recover_on_startup()
    _, runs, questions = rows()
    assert not runs and questions[0].retry_state == "scheduled"
    assert service.tick_retries(None, service.owner) == 0
    read.assert_not_called()


@pytest.mark.parametrize("rag,status", [("on", "recovery_review"), ("off", "resolved"), ("off", "handed_off")])
def test_evaluation_continuation_reopens_and_steers_the_existing_read_only_round(
        offline_store, monkeypatch, rag, status):
    from app import evalrun
    from app.models import AuditLog
    from test_rr_a1_execution import bind_test_reservation

    service, qid, _, _ = setup_lane(monkeypatch, "ok")
    with db.session() as session:
        incident = session.get(Incident, 1803)
        incident.status, incident.evaluation_run_id = status, "evaluation-run"
        incident.evaluation_deadline = datetime.now(timezone.utc) + timedelta(hours=4)
        incident.closed_at = datetime.now(timezone.utc)
        incident.handoff = {"workflow_status": "verified", "observed_recovery": {"old": True}}
        session.get(OperatorQuestion, qid).status = "answered"
        bind_test_reservation(session, incident)
        driver = session.get(Setting, evalrun.DRIVER_PREFIX + str(incident.id))
        driver.value = {**driver.value, "arm": {"rag": rag, "strategy": "adaptive"}}
        initial = session.scalar(select(WorkflowRun))
        initial.snapshot = {**initial.snapshot, "execution": {"config": service.cfg.model_dump(mode="json")}}

    configure = Mock()
    monkeypatch.setattr(evalrun, "configure_engine_retrieval", configure)
    client = api_client(monkeypatch, service)
    body = {"request_id": "evaluation-operator-1",
            "message": "The service has not recovered yet. Check previous-container logs."}
    response = client.post("/api/incidents/1803/reinvestigate", json=body)
    assert response.status_code == 202, response.text
    receipt = response.json()
    assert client.post("/api/incidents/1803/reinvestigate", json=body).json()["run_id"] == receipt["run_id"]
    assert client.post("/api/incidents/1803/reinvestigate", json={**body, "message": "changed"}).status_code == 409
    incident, runs, questions = rows()
    assert incident.status == "analyzing" and incident.closed_at is None
    assert incident.handoff == {"workflow_status": "unverified"}
    assert len(runs) == 1 and runs[0].snapshot["operator_hint"] == body["message"]
    assert questions[-1].answer == body["message"]
    with db.session() as session:
        claims = list(session.scalars(select(AuditLog).where(AuditLog.event == "reinvestigation_claimed")))
        assert [(claim.actor, claim.detail["run_id"]) for claim in claims] == [("operator", receipt["run_id"])]

    service.engine.reinvestigate(1803, "operator", body["request_id"])
    configure.assert_called_once()
    assert configure.call_args.args[1]["rag"] == rag
    assert service.provider.observed_calls
    assert all(body["message"] in prompt for _, prompt in service.provider.observed_calls)
    assert_no_writes(service)


@pytest.mark.parametrize("boundary", ["ordinary", "closed", "stopping", "paused", "unknown_write", "authority", "safe_mode"])
def test_evaluation_continuation_respects_existing_product_boundaries(offline_store, monkeypatch, boundary):
    from app.models import RunControl
    from test_rr_a1_execution import bind_test_reservation

    service, qid, _, _ = setup_lane(monkeypatch, "ok")
    with db.session() as session:
        incident = session.get(Incident, 1803)
        incident.status = "closed" if boundary == "closed" else "resolved"
        session.get(OperatorQuestion, qid).status = "answered"
        if boundary != "ordinary":
            incident.evaluation_run_id = "evaluation-run"
            incident.evaluation_deadline = datetime.now(timezone.utc) + timedelta(hours=4)
            bind_test_reservation(session, incident)
        if boundary in {"stopping", "paused"}:
            session.add(RunControl(incident_id=incident.id, state=boundary))
        if boundary == "unknown_write":
            incident.handoff = {"handoff_classification": {"unknown_write": True}}
        if boundary == "authority":
            incident.handoff = {"handoff_classification": {"class": "authority_boundary"}}
    if boundary == "safe_mode":
        monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "1")
    response = api_client(monkeypatch, service).post("/api/incidents/1803/reinvestigate", json={
        "request_id": "evaluation-operator-1", "message": "The service has not recovered yet.",
    })
    assert response.status_code == 409, response.text
    incident, runs, questions = rows()
    assert incident.status == ("closed" if boundary == "closed" else "resolved")
    assert not runs and len(questions) == 1


def test_incident_runtime_uses_evaluation_ledger_limits_beyond_one_workflow():
    from contextlib import contextmanager

    from app.runtime_budget import IncidentRuntime

    cfg = AppConfig(workflows={"deadline_s": 3600, "max_cost_usd": {"NORMAL": 6.5, "COMPLEX": 11.5},
                               "incident_deadline_s": 14400, "incident_max_cost_usd": 46,
                               "incident_max_attempts": 80})
    ledger = {"started_at": 250, "provider_attempts": 20, "charged_usd": 12}

    @contextmanager
    def storage():
        yield ledger

    now = [3851]
    runtime = IncidentRuntime(cfg, storage, clock=lambda: now[0])
    model = cfg.llm.roles["signal_analyst"].model
    span = runtime.reserve("signal_analyst", "follow-up", model, 1)
    runtime.finish(*span, Usage(10, 10), None)
    runtime.wait(1)
    assert ledger["provider_attempts"] == 21
    for field, value in [("provider_attempts", 80), ("charged_usd", 46)]:
        original, ledger[field] = ledger[field], value
        with pytest.raises(LLMError, match="budget"):
            runtime.reserve("signal_analyst", "follow-up", model, 1)
        ledger[field] = original
    now[0] = 14_650
    with pytest.raises(LLMError, match="budget"):
        runtime.reserve("signal_analyst", "follow-up", model, 1)
    with pytest.raises(LLMError, match="quota_wait"):
        runtime.wait(1)
