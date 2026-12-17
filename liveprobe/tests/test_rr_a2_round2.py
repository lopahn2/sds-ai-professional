"""Round-two regressions through the API, worker and collector with offline transports."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, select

from app import db, evidence, reinvestigation as RI, remediation_plans as RP
from app.config import AppConfig, Settings
from app.llm.base import LLMError
from app.models import Incident, OperatorCommand, OperatorMessage, RemediationPlan, RunControl, Setting
from conftest import family1_kube
from test_evidence import fake_http
from test_remediation_plans import Commands, Planner, output
from test_rr_a1_execution import bind_test_reservation, offline_store  # noqa: F401
from test_rr_a2_evidence import bundle, diagnostic_registration, make_service, needs, open_question, seed_evidence, unsure
from test_rr_a2_reinvestigation import api_client, good_result, rows, setup_lane

pytestmark = pytest.mark.autonomy


def test_chat_stop_rolls_back_with_message_and_same_id_can_retry(offline_store, monkeypatch):
    from app import main, runlog
    from app.auth import require_user

    with db.session() as session:
        session.add(Incident(id=1, namespace="dev", workload="stock", fingerprint="dev/stock", status="open"))
    monkeypatch.setitem(main.app.dependency_overrides, require_user, lambda: "operator")
    client = TestClient(main.app, raise_server_exceptions=False)
    path = "/api/incidents/1/messages"
    payload = {"body": "중단해 주세요.", "client_message_id": "atomic-stop"}
    attempted_states = []

    def abort_message_commit(session):
        if session.scalar(select(OperatorMessage)) is not None:
            control = session.get(RunControl, 1)
            attempted_states.append(control.state if control else None)
            raise RuntimeError("synthetic commit failure")

    event.listen(db._Session, "before_commit", abort_message_commit)
    try:
        assert client.post(path, json=payload).status_code == 500
    finally:
        event.remove(db._Session, "before_commit", abort_message_commit)
    assert attempted_states == ["stopping"]
    with db.session() as session:
        assert session.scalar(select(OperatorMessage)) is None
        assert session.get(RunControl, 1) is None
        assert session.get(Incident, 1).status == "open"

    def fail_feed(*_args):
        raise RuntimeError("synthetic feed failure after commit")

    with monkeypatch.context() as patch:
        patch.setattr(main.broker, "publish", fail_feed)
        assert client.post(path, json=payload).status_code == 500
    reply = client.post(path, json=payload)
    assert reply.status_code == 202 and reply.json()["intent"] == "stop"
    assert client.post(path, json=payload).json() == reply.json()
    assert runlog.control_state(1) == "stopping"
    with db.session() as session:
        messages = list(session.scalars(select(OperatorMessage)))
        assert len(messages) == 1 and messages[0].applied_at is not None
        assert session.get(Incident, 1).status == "handed_off"
    assert [row["kind"] for row in runlog.events_since(1)].count("stopped") == 1


def test_chat_for_question_already_claimed_stays_a_note(offline_store, monkeypatch):
    from app import main
    from app.commands import CommandService

    service, qid, _, read = setup_lane(monkeypatch, "ok")
    command_backend = SimpleNamespace(_dict=CommandService._dict, plan=Mock())
    monkeypatch.setitem(main.STATE, "commands", command_backend)
    service.claim_reinvestigation(1803, qid, "already-claimed", "operator")
    assert rows()[2][0].status == "reinvestigating"
    client = api_client(monkeypatch, service)
    payload = {"body": "Deployment를 재시작해 주세요", "question_id": qid, "client_message_id": "while-reinvestigating"}
    response = client.post("/api/incidents/1803/messages", json=payload)
    assert response.status_code == 202 and response.json()["intent"] == "note"
    assert client.post("/api/incidents/1803/messages", json=payload).json() == response.json()
    with db.session() as session:
        msg = session.scalar(select(OperatorMessage))
        assert msg.applied_at is not None and msg.intent_detail["question_id"] == qid
        assert session.scalar(select(OperatorCommand)) is None
        assert session.scalar(select(RemediationPlan)) is None
    assert len(rows()[1]) == 1
    command_backend.plan.assert_not_called()
    read.assert_not_called()


@pytest.mark.parametrize("crash", [False, True])
def test_evaluation_prepare_commits_approval_with_the_prepared_plan(offline_store, monkeypatch, crash):
    class SimulatedCrash(BaseException):
        pass

    pid = seed_evidence(bundle())
    with db.session() as session:
        inc = session.get(Incident, 1)
        inc.evaluation_run_id = "atomic-eval"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        inc.handoff = {"evaluation_reservation": [{"kind": "Deployment", "namespace": "dev", "name": "stock",
                                                    "fields": ["/spec/replicas"]}]}
        bind_test_reservation(session, inc)
    service, _ = make_service(monkeypatch, Planner(output()), bundle())
    approve = service.approve_prepared
    observed = []

    def approve_in_transaction(session, inc, plan):
        with db.session() as observer:
            observed.append((observer.get(RemediationPlan, pid).status, observer.get(OperatorCommand, plan.command_id).status))
        assert approve(session, inc, plan)
        assert plan.status == "approved"
        if crash:
            session.flush()
            raise SimulatedCrash()
        return True

    monkeypatch.setattr(service, "approve_prepared", approve_in_transaction)
    owner = "eval:atomic-eval:driver"
    if crash:
        with pytest.raises(SimulatedCrash):
            service.tick({1}, owner)
    else:
        service.tick({1}, owner)
    assert observed == [("preparing", "awaiting_confirmation")]
    with db.session() as session:
        plan = session.get(RemediationPlan, pid)
        child = session.get(OperatorCommand, plan.command_id)
        assert plan.status == ("preparing" if crash else "approved")
        assert child.status == ("awaiting_confirmation" if crash else "executing")
        assert (plan.plan_sha256 is None) is crash
        assert plan.auto_approved is not crash


def test_pause_during_dry_run_releases_claim_and_cancels_prepared_child(offline_store, monkeypatch):
    pid = seed_evidence(bundle())
    service, _ = make_service(monkeypatch, Planner(output()), bundle())

    class PauseAfterDryRun(Commands):
        def plan_given(self, cid, data):
            row = super().plan_given(cid, data)
            with db.session() as session:
                session.add(RunControl(incident_id=1, state="paused"))
            return row

    service.commands = PauseAfterDryRun()
    service.tick()
    with db.session() as session:
        plan = session.get(RemediationPlan, pid)
        assert plan.status == "planning" and plan.claimed_by is None and plan.plan_sha256 is None
        assert session.get(OperatorCommand, plan.command_id).status == "cancelled"


def test_ungrounded_curator_and_limited_verifier_do_not_schedule_retry(offline_store, monkeypatch):
    service, qid, _, _ = setup_lane(monkeypatch, "ok")

    def complete(role, *_args):
        if role == "safety_verifier":
            raise LLMError("quota", "synthetic account limit")
        result = good_result()
        result.data["root_cause_candidates"] = [{"cause": "selector mismatch", "confidence": .9, "evidence_refs": ["E3_service"]}]
        return result

    service.provider.complete.side_effect = complete
    service.claim_reinvestigation(1803, qid, "evidence-then-quota", "operator")
    service.engine.reinvestigate(1803, "operator", "evidence-then-quota")
    _, runs, questions = rows()
    curator, verifier = runs[0].snapshot["role_attempts"]
    assert curator["role"] == "evidence_curator" and curator["final_kind"] is None
    assert "evidence_failure" in {error["kind"] for error in curator["attempt_errors"]}
    assert verifier["role"] == "safety_verifier" and verifier["final_kind"] == "quota_wait"
    assert questions[-1].reason_code == "analysis_incomplete"
    assert questions[-1].retry_state is None and questions[-1].retry_at is None


def test_real_collector_keeps_kubelet_log_when_loki_fails(monkeypatch):
    kube = family1_kube()
    line = "ERROR synthetic-kubelet-fallback-318"
    for pod in kube.pods:
        pod["metadata"]["uid"] = f"{pod['metadata']['name']}-uid"
    kube.core = Mock()
    kube.core.read_namespaced_pod.side_effect = lambda name, _ns, **_kw: SimpleNamespace(
        metadata=SimpleNamespace(uid=f"{name}-uid"))
    kube.core.read_namespaced_pod_log.return_value = SimpleNamespace(data=line.encode(), close=lambda: None)
    monkeypatch.setattr(evidence.httpx, "get", fake_http(loki_ok=False))
    settings = Settings(prometheus_url="http://prom.test", loki_url="http://loki.test")
    collected = evidence.collect(kube, AppConfig(), settings, "dev", "inventory")
    assert any(row.source == "loki" and row.error for row in collected.items)
    assert any(row.source == "pod_log" and not row.error for row in collected.items)
    assert collected.logs == collected.pod_logs and collected.logs
    collection = RI.Collection(collected, RI.utcnow(), "fallback")
    assert collection.observed_bundle().logs == collected.logs
    context = collection.context()
    assert "loki" in context["unobserved"] and "pod_log" not in context["unobserved"]
    log = next(item for item in context["items"] if item["ref"] == "E7_error_logs")
    assert log["source"] == "pod_log" and line in log["content"]


@pytest.mark.parametrize("text", ["오늘 밤 배포가 승인되었는지 확인해 주세요", "Please confirm the approval status of tonight's deployment"])
def test_external_deployment_approval_keeps_supplement_available(offline_store, monkeypatch, text):
    seed_evidence(bundle())
    planner = Planner(unsure(question_kind="external_fact", question_ko=needs("external_fact", text)))
    service, collect = make_service(monkeypatch, planner, bundle())
    assert not RI.observation_request(planner.outputs[0])
    assert RI.observation_request(unsure(missing_ko=[needs("decision", "Pod의 현재 상태를 알려 주세요")]))
    service.tick()
    question = open_question()
    assert question["reason_code"] == "no_confident_plan" and question["can_supplement"]
    assert text not in question["question_ko"]
    assert len(planner.calls) == 1
    collect.assert_not_called()


@pytest.mark.parametrize("kind", ["sql_config", "session_terminate", "hba_rule"])
@pytest.mark.parametrize("write_override", [False, True])
def test_write_types_never_enter_dependency_preparation(offline_store, monkeypatch, diagnostic_registration, kind, write_override):
    seed_evidence(bundle())
    planner = Planner(output(kubernetes_operations=[], dependency_steps=[{"type": kind, "service": "registered-db"}]))
    service, _ = make_service(monkeypatch, planner, bundle())
    service.cfg.autonomy.dependency_exec_enabled = False
    registration = diagnostic_registration("sql_read", kind)
    service.cfg.autonomy.dependency_services = [registration]
    monkeypatch.setattr(RP, "CONFIG", service.cfg)
    with db.session() as session:
        session.add(Setting(key=RP.SETTING, value={"dependency_exec_enabled": write_override}))
    service._dependency = Mock(side_effect=AssertionError("dependency write reached the executor"))
    service.tick()
    assert kind in registration.operations
    assert len(planner.calls) == 1 and "Allowed views and columns" in planner.calls[0]["prompt"]
    service._dependency.assert_not_called()
    assert open_question()["reason_code"] == "dependency_step_rejected"


def test_registry_without_read_user_does_not_offer_sql_read(offline_store, monkeypatch):
    from app.config import DependencyService

    seed_evidence(bundle())
    provider = Planner(output(kubernetes_operations=[], dependency_steps=[{"type": "sql_read", "service": "db"}]))
    service, _ = make_service(monkeypatch, provider, bundle())
    service.cfg.autonomy.dependency_services = [DependencyService(name="db", namespace="dev", pod_selector={"app": "db"})]
    service._dependency = Mock(side_effect=AssertionError("missing read user must refuse before executor construction"))
    service.tick()
    assert '"registered_dependency_services": []' in provider.calls[0]["prompt"]
    assert "Allowed views and columns" not in provider.calls[0]["prompt"]
    service._dependency.assert_not_called()
    assert open_question()["reason_code"] == "dependency_step_rejected"


@pytest.mark.parametrize("blocker", ["safe_mode", "evaluation_deadline"])
def test_blocked_entry_reopens_already_claimed_round(offline_store, monkeypatch, blocker):
    service, qid, _, read = setup_lane(monkeypatch, "ok")
    if blocker == "evaluation_deadline":
        with db.session() as session:
            incident = session.get(Incident, 1803)
            incident.evaluation_run_id = "deadline-test"
            incident.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    service.claim_reinvestigation(1803, qid, "prior", "operator")
    if blocker == "safe_mode":
        monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "1")
    else:
        with db.session() as session:
            session.get(Incident, 1803).evaluation_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
    service.engine.reinvestigate(1803, "operator", "prior")
    client = api_client(monkeypatch, service)
    response = client.post("/api/incidents/1803/reinvestigate", json={"question_id": qid, "request_id": "blocked-entry"})
    assert response.status_code == 409
    inc, runs, questions = rows()
    assert inc.status == "awaiting_operator" and runs[0].status == "interrupted" and len(runs) == 1
    assert questions[0].id == qid and questions[0].status == "open"
    read.assert_not_called()
