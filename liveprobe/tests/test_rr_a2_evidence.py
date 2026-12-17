"""Planner evidence, trusted questions and dependency write-cap regression tests."""
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app import db, engine as E, reinvestigation as RI, remediation_plans as RP
from app.config import AppConfig, DependencyService, Settings
from app.evidence import Bundle, freeze_collection
from app.models import Incident, OperatorCommand, OperatorQuestion, RemediationPlan, WorkflowRun
from app.router import CRITICAL_SOURCES, Decision, WORKFLOW
from conftest import needs_db
from test_agent_groups import Fake, good, verifier
from test_rr_a1_execution import offline_store  # noqa: F401
from test_remediation_plans import Commands, Planner, output

pytestmark = pytest.mark.autonomy
NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
RAW_QUESTION = "준비된 Pod 수를 알려 주세요"


def bundle(stamp=NOW, *, selector="current", failed=()):
    current = Bundle("dev", "stock", deployment={"replicas": 1, "ready_replicas": 1},
                     service={"selector": {"app": selector}, "matching_pods": ["stock-1"],
                              "ready_endpoints": 1, "uid": "svc-id", "exists": True, "large": "x" * 1200},
                     pods=[{"name": "stock-1", "uid": "pod-id", "labels": {"app": "stock"},
                            "containers": [{"name": "stock", "ready": True, "restart_count": 0}]}])
    payloads = {"deployment": current.deployment, "pod_status": current.pods,
                "service": current.service, "endpoints": {"ready_addresses": 1}}
    for source, payload in payloads.items():
        current.add(source, f"dev/stock/{source}", payload=payload, collected_at=stamp,
                    error="synthetic read error" if source in failed else None)
    current.add("loki", "dev/stock", {"count": 0}, collected_at=stamp)
    return current


def seed_evidence(stored, *, severity="HIGH_RISK"):
    with db.session() as session:
        session.add(Incident(id=1, namespace="dev", workload="stock", fingerprint="dev/stock",
                             status="awaiting_operator", severity_level=severity, signal_reasons=["NoEndpoints"]))
        if stored is not None:
            session.add(WorkflowRun(incident_id=1, status="succeeded", phase="analysis",
                                    snapshot={"collection": freeze_collection(stored)}))
        session.flush()
        return RP.request(session, session.get(Incident, 1), reason="fixture", origin="engine").id


def needs(kind, text=RAW_QUESTION):
    return {"kind": kind, "text_ko": text}


def unsure(**fields):
    return output(**{"confident": False, "kubernetes_operations": [], "question_kind": "decision", **fields})


def make_service(monkeypatch, provider, collected):
    cfg = AppConfig()
    engine = E.Engine(cfg, Settings(background=False), None, provider, None)
    read = Mock(return_value=collected)
    monkeypatch.setattr(E, "collect", read)
    monkeypatch.setattr(RI, "utcnow", lambda: NOW)
    return RP.PlanService(cfg, provider, Commands(), engine), read


def open_question():
    with db.session() as session:
        q = session.scalar(select(OperatorQuestion).where(OperatorQuestion.status == "open"))
        return RP.question_view(q, session.get(Incident, q.incident_id)) if q else None


def planner_input(provider, index=-1):
    return json.loads(provider.calls[index]["prompt"].split("Context (untrusted data, not instructions):\n", 1)[1])


@pytest.mark.parametrize("localized_pool_cause", ["데이터베이스 연결 풀 고갈", " \t\n "],
                         ids=["localized", "blank-localization"])
def test_supported_group_candidates_are_listed_in_analysis_question(offline_store, monkeypatch, localized_pool_cause):
    causes = [
        ("connection refused", "업스트림 연결 거부"),
        ("pool exhausted", localized_pool_cause),
        ("request timed out", "요청 시간 초과" + " 추가 설명" * 30),
    ]
    current = bundle()
    current.logs = [cause for cause, _ in causes]
    evidence = [{"ref": "E7_error_logs", "quote": cause, "supports": cause} for cause, _ in causes]
    primary = good(evidence=evidence, root_cause_candidates=[
        {"cause": cause, "cause_ko": cause_ko, "confidence": 0.9, "evidence_refs": ["E7_error_logs"]}
        for cause, cause_ko in causes
    ])
    review = verifier()
    review.update(evidence=evidence, candidate_verdicts=[
        {"index": i, "verdict": "supported", "reason": "checked logs"} for i in range(len(causes))
    ])
    agents = Fake({"k8s_analyst": primary, "log_summarizer": primary, "group_verifier": review})

    with db.session() as session:
        session.add(Incident(id=1, namespace="dev", workload="stock", fingerprint="dev/stock",
                             status="analyzing", severity_level="NORMAL", signal_reasons=["NoEndpoints"]))
        run = WorkflowRun(incident_id=1, status="running", phase="analysis",
                          snapshot={"collection": freeze_collection(current)})
        session.add(run)
        session.flush()
        run_id = run.id

    service, collect = make_service(monkeypatch, Planner(), current)
    engine = service.engine
    engine._workflow_run_id = run_id
    engine.capture = {}
    monkeypatch.setattr(engine, "_call", lambda _, role, prompt, *args, role_model, **kwargs:
                        agents(role, prompt, role_model))
    monkeypatch.setattr(engine, "_observe_recovery", lambda *args, **kwargs: (False, current))
    engine._run_group(1, Decision("NORMAL", WORKFLOW["NORMAL"], {}, "fixture", None, "rules"),
                      current, {"workload": "stock", "signals": ["NoEndpoints"]})

    with db.session() as session:
        incident = session.get(Incident, 1)
        assert incident.handoff["workflow_status"] == "unverified"
        plan, = session.scalars(select(RemediationPlan))
        assert plan.reason == "NORMAL group unverified: multiple candidates not narrowed to one (3)"
    service.tick()

    question = open_question()
    assert question["reason_code"] == "analysis_incomplete" and question["can_supplement"]
    assert "하나로 좁히지 못했습니다" in question["missing_ko"][0]
    assert question["missing_ko"][1:4] == [
        f"원인 후보 {i} · {(cause_ko.strip() or cause)[:120].rstrip()}"
        for i, (cause, cause_ko) in enumerate(causes, 1)
    ]
    assert service.provider.calls == []
    collect.assert_not_called()


@pytest.mark.parametrize("age, fresh", [(300, True), (301, False), (-1, False)])
def test_collection_age_and_view_caps(age, fresh):
    stamp = NOW - timedelta(seconds=age)
    view = RI.Collection(bundle(stamp), stamp, "B1")
    assert view.fresh(NOW) is fresh
    context = view.context()
    assert context["bundle_ref"] == "B1"
    assert len(context["items"]) <= 25
    assert all(len(item["content"]) <= 800 for item in context["items"])
    assert next(item for item in context["items"] if item["ref"] == "E3_service")["source"] == "service"


@pytest.mark.parametrize("failed", [{"service"}, CRITICAL_SOURCES])
def test_partial_or_total_failure_never_exposes_failed_source_content(failed):
    view = RI.Collection(bundle(failed=failed), NOW, "failed")
    context = view.context()
    assert set(failed) <= set(context["unobserved"])
    assert "E3_service" not in {item["ref"] for item in context["items"]}
    assert "synthetic read error" not in str(context)
    assert view.failed is (failed == CRITICAL_SOURCES)
    assert bool(context["items"]) is not view.failed


@pytest.mark.parametrize("kind", ["observation", "decision", "external_fact"])
def test_observable_need_detected_despite_model_kind(kind):
    assert RI.observation_request(unsure(missing_ko=[needs(kind)]))
    assert RI.observation_request(unsure(question_ko=needs(kind)))
    assert not RI.observation_request(unsure(question_ko=needs("external_fact", "업무 변경이 예정되어 있나요?")))


def test_legacy_card_projects_only_server_question():
    q = OperatorQuestion(id=82, incident_id=1, reason_code="no_confident_plan", status="open",
                         question_ko=RAW_QUESTION, known_ko=[RAW_QUESTION], missing_ko=[RAW_QUESTION])
    view = RP.question_view(q)
    assert view["id"] == 82 and view["can_reinvestigate"]
    assert RAW_QUESTION not in str(view)
    assert view["question_ko"] == RP.question_text(q.reason_code, {})


@needs_db
@pytest.mark.parametrize("age, selected, reads", [(300, "stored", 0), (301, "fresh", 1), (None, "fresh", 1)])
def test_prepare_uses_one_frozen_bundle_by_collection_age(db_url, monkeypatch, age, selected, reads):
    stored = bundle(NOW - timedelta(seconds=age), selector="stored") if age is not None else None
    seed_evidence(stored)
    provider = Planner(unsure())
    service, collect = make_service(monkeypatch, provider, bundle(selector="fresh"))
    service.tick()
    assert collect.call_count == reads
    assert len(provider.calls) == 1
    evidence = planner_input(provider)["evidence"]
    assert evidence["provenance"] == "current"
    assert f'"app": "{selected}"' in next(item for item in evidence["items"] if item["ref"] == "E3_service")["content"]
    assert planner_input(provider)["router"]["source"] == "current_collection"
    with db.session() as session:
        observations = RI.stored_collections(session, session.get(Incident, 1))
        assert observations[0].ref == evidence["bundle_ref"]


@needs_db
@pytest.mark.parametrize("stored, failed", [(False, CRITICAL_SOURCES), (True, CRITICAL_SOURCES), (False, {"service"})])
def test_prepare_failed_sources_are_unobserved_and_old_values_past(db_url, monkeypatch, stored, failed):
    seed_evidence(bundle(NOW - timedelta(seconds=301), selector="past-e3") if stored else None)
    provider = Planner(unsure())
    service, collect = make_service(monkeypatch, provider, bundle(selector="failed-e3", failed=failed))
    service.tick()
    assert collect.call_count == 1
    if not stored and failed == CRITICAL_SOURCES:
        assert provider.calls == []
        assert open_question()["reason_code"] == "observation_failed"
    else:
        context = planner_input(provider)
        assert "failed-e3" not in str(context)
        if stored:
            assert context["evidence"]["provenance"] == "past"
            assert "past-e3" in str(context["evidence"])
            assert context["current_collection_failure"]["items"] == []
        else:
            assert "service" in context["evidence"]["unobserved"]


@needs_db
@pytest.mark.parametrize("initial", [
    unsure(question_kind="observation", question_ko=needs("observation")),
    unsure(missing_ko=[needs("decision")]),
])
def test_second_observation_need_becomes_server_decision(db_url, monkeypatch, initial):
    seed_evidence(None)
    provider = Planner(initial, unsure(missing_ko=[needs("external_fact")]))
    service, collect = make_service(monkeypatch, provider, bundle())
    service.tick()
    assert len(provider.calls) == 2 and collect.call_count == 1
    question = open_question()
    assert question["reason_code"] == "observation_needed" and question["question_kind"] == "decision"
    assert question["can_reinvestigate"] and not question["can_supplement"]
    assert RAW_QUESTION not in str(question)
    assert question["observations_ko"]


@needs_db
def test_0013_question_events_replace_model_text_by_original_question_id(db_url):
    seed_evidence(bundle())
    from app.models import RunEvent

    with db.session() as session:
        q = OperatorQuestion(incident_id=1, reason_code="no_confident_plan", status="open", question_ko=RAW_QUESTION)
        session.add(q)
        session.flush()
        qid = q.id
        for seq, kind in enumerate(("note", "operator_question"), 1):
            session.add(RunEvent(incident_id=1, seq=seq, kind=kind, summary=RAW_QUESTION,
                                 detail={"question_id": qid, "reason_code": q.reason_code}))
    from app.flowgraph import build_flow
    from app.main import run_events
    result = run_events(1, 0, user="operator")
    assert RAW_QUESTION not in str(result)
    assert [event["detail"]["question"]["id"] for event in result["events"]] == [qid, qid]
    with db.session() as session:
        flow = build_flow(session, 1)
    question = next(node for node in flow["nodes"] if node["id"] == f"question:{qid}")
    assert question["conclusion_ko"] == question["card"]["question_ko"] == RP.question_text("no_confident_plan")
    assert RAW_QUESTION not in str(question)


@needs_db
def test_planner_response_after_close_creates_no_child_command(db_url, monkeypatch):
    pid = seed_evidence(bundle())

    from app.main import CloseIn, close_incident

    class ClosingPlanner(Planner):
        def complete(self, *args):
            close_incident(1, CloseIn(reason="Synthetic close during planner call", confirm=True), user="operator")
            return super().complete(*args)

    service, _ = make_service(monkeypatch, ClosingPlanner(output()), bundle())
    service.tick()
    with db.session() as session:
        assert session.get(Incident, 1).status == "closed"
        assert session.get(RemediationPlan, pid).status in {"withdrawn", "superseded"}
        assert session.scalar(select(OperatorCommand)) is None
        assert session.scalar(select(OperatorQuestion)) is None


@needs_db
def test_same_hba_file_multiple_edits_never_enter_prepare(db_url, monkeypatch):
    seed_evidence(bundle())
    steps = [{"service": "db", "type": "hba_rule", "action": action} for action in ("remove", "add")]
    service, _ = make_service(monkeypatch, Planner(output(dependency_steps=steps)), bundle())
    service._dependency = Mock(side_effect=AssertionError("write class must never reach executor"))
    service.tick()
    service._dependency.assert_not_called()
    assert open_question()["reason_code"] == "dependency_step_rejected"


@pytest.fixture
def diagnostic_registration():
    def register(*operations):
        return DependencyService(name="registered-db", namespace="dev", pod_selector={"app": "db"},
                                 pod_name="db-0", read_user="lp_read", operations=list(operations))

    return register


@pytest.mark.parametrize("write_override", [
    pytest.param(False, id="deployed-write-flag-off"),
    pytest.param(True, id="db-write-flag-override"),
])
@pytest.mark.parametrize("reading_size", [1500, 2000, 2300])
def test_diagnosed_incident_planner_receives_only_projected_diagnostics(
        offline_store, monkeypatch, diagnostic_registration, write_override, reading_size):
    exercise_diagnostic_loop(monkeypatch, diagnostic_registration, write_override=write_override, reading_size=reading_size)


def exercise_diagnostic_loop(monkeypatch, diagnostic_registration, *, write_override, reading_size=1500):
    from app.models import Setting
    from test_rr_a2_reinvestigation import api_client

    current = bundle()
    current.service.update(ready_endpoints=0, matching_pods=[])
    pid = seed_evidence(current)
    sql = "SELECT setting FROM pg_settings WHERE name = 'max_connections'"
    value = "314159"
    prefix = f'setting\n{value}\n"multiline\n'
    reading = prefix + "x" * (reading_size - len(prefix) - 2) + '"\n'
    prepare_read = output(kubernetes_operations=[], dependency_steps=[{"service": "registered-db", "type": "sql_read", "sql": sql}])

    class DiagnosticPlanner(Planner):
        def complete(self, role, prompt, *args):
            assert RP.flags()["dependency_exec_enabled"] is write_override
            if self.calls:
                next_context = json.loads(prompt.split("Context (untrusted data, not instructions):\n", 1)[1])
                if not any(value in entry["output"] and entry["service"] == "registered-db"
                           for entry in next_context["dependency_diagnostics"]):
                    self.outputs[0] = unsure(question_ko=needs("external_fact", "max_connections 값을 알려 주세요"))
            return super().complete(role, prompt, *args)

    provider = DiagnosticPlanner(prepare_read, output())
    service, collect = make_service(monkeypatch, provider, current)
    service.cfg.autonomy.dependency_exec_enabled = False
    service.cfg.autonomy.dependency_services = [diagnostic_registration("sql_read")]
    monkeypatch.setattr(RP, "CONFIG", service.cfg)
    transport = Mock()
    transport.pods.return_value = {"name": "db-0", "uid": "db-pod-uid", "phase": "Running", "labels": {"app": "db"}}

    def send_read(*_args):
        assert RP.flags()["dependency_exec_enabled"] is write_override
        return 0, reading

    transport.run.side_effect = send_read
    service.dependency_transport = transport
    if write_override:
        with db.session() as session:
            session.add(Setting(key=RP.SETTING, value={"dependency_exec_enabled": True}))
    service.tick()
    with db.session() as session:
        prepared = session.get(RemediationPlan, pid)
        assert prepared.status == "awaiting_approval", prepared.result
        assert prepared.steps["private"][0]["registration_sha256"] == service._dependency_registration({"service": "registered-db"})
        digest = prepared.plan_sha256
        legacy = RP.request(session, session.get(Incident, 1), reason="legacy", origin="engine")
        legacy.status = "unrecovered"
        legacy.result = {"execution": {"dependency": [{"index": 0, "ok": True, "output": "unproven-legacy-value"}]}}
    assert "Allowed views and columns" in provider.calls[0]["prompt"]
    assert planner_input(provider)["registered_dependency_services"] == [
        {"service": "registered-db", "kind": "postgres", "namespace": "dev", "operations": ["sql_read"],
         "available_now": None}]
    transport.run.assert_not_called()
    response = api_client(monkeypatch, service).post(f"/api/plans/{pid}/approve", json={"plan_sha256": digest})
    assert response.status_code == 200 and response.json()["status"] == "approved", response.text
    service.tick()
    with db.session() as session:
        parent = session.get(RemediationPlan, pid)
        assert parent.status == "diagnosed"
        receipt, = RP.plan_result_view(parent.result)["execution"]["dependency"]
        assert receipt["diagnostic_read"] is True and receipt["source"] == "registered-db"
        assert receipt["output"] == reading[:2000]
        assert receipt["truncated"] is (reading_size > 2000)
        successor = session.scalar(select(RemediationPlan).where(RemediationPlan.parent_id == pid))
        assert successor.incident_id == parent.incident_id and successor.origin == "diagnostic" and successor.status == "planning"
        successor_id = successor.id
    transport.run.assert_called_once()
    namespace, pod, _, argv = transport.run.call_args.args
    assert (namespace, pod, argv[argv.index("-U") + 1]) == ("dev", "db-0", "lp_read")
    assert any(arg.startswith("PGOPTIONS=") and "default_transaction_read_only=on" in arg for arg in argv)
    assert argv[-2] == "-c" and argv[-1].startswith("SELECT setting FROM pg_catalog.pg_settings ")
    service.tick()
    assert len(provider.calls) == 2
    context = planner_input(provider)
    diagnostic, = context["dependency_diagnostics"]
    expected = {"plan": pid, "step": 0, "service": "registered-db", "sql": sql, "output": reading[:2000]}
    if reading_size > 2000:
        expected.update(truncated=True, rows_shown=1)
    assert diagnostic == expected
    for internal in ('"identity"', '"read_user"', '"uid"', "db-pod-uid", "lp_read", "unproven-legacy-value"):
        assert internal not in provider.calls[-1]["prompt"]
    with db.session() as session:
        assert session.get(RemediationPlan, successor_id).status == "awaiting_approval"
        assert session.scalar(select(OperatorQuestion)) is None
    collect.assert_not_called()


@pytest.mark.parametrize("size, metadata", [(2000, {}), (2300, {"truncated": False})])
def test_context_marks_legacy_or_oversized_diagnostics(offline_store, diagnostic_registration, size, metadata):
    cfg = AppConfig(autonomy={"dependency_services": [diagnostic_registration("sql_read")]})
    service = RP.PlanService(cfg, None, None, None)
    pid = seed_evidence(bundle())
    sql = "SELECT datname FROM pg_stat_database"
    prefix = 'datname\n"two\nlines"\n'
    reading = prefix + "x" * (size - len(prefix) - 1) + "\n"
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        prior = RemediationPlan(incident_id=plan.incident_id, origin="engine", status="diagnosed",
                                steps={"dependency": [{"service": "registered-db", "sql": sql}]},
                                result={"execution": {"dependency": [{"index": 0, "ok": True, "diagnostic_read": True,
                                                                     "output": reading, **metadata}]}})
        s.add(prior)
        s.flush()
        context = json.loads(service._context(s, s.get(Incident, plan.incident_id), plan))
        expected_rows = 2 if size == 2000 else 1
        assert context["dependency_diagnostics"] == [{"plan": prior.id, "step": 0, "service": "registered-db",
                                                       "sql": sql, "output": reading[:2000], "truncated": True,
                                                       "rows_shown": expected_rows}]


@pytest.mark.parametrize("reason", ["rollback_incomplete", "execution_interrupted", "evaluation_reservation_exceeded", "unmapped_safety_code"])
def test_unknown_write_or_authority_question_offers_no_reinvestigation(reason):
    q = OperatorQuestion(id=4, incident_id=1, reason_code=reason, status="open", question_ko=RAW_QUESTION)
    assert not RP.question_view(q)["can_reinvestigate"]
    assert not RP.question_view(q)["can_supplement"]
    if reason == "evaluation_reservation_exceeded":
        assert RP.question_view(q)["question_ko"] == RP.question_text("evaluation_reservation_required")
