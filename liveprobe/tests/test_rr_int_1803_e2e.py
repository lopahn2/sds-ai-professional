"""Upgrade the original #1803 question and re-investigate from its dashboard card."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, text

from app import db, engine as engine_module, remediation_plans
from app.commands import CommandService
from app.config import AppConfig, Settings
from app.evidence import Bundle, freeze_collection
from app.models import Incident, OperatorQuestion, RemediationPlan, RunEvent, WorkflowRun
from conftest import ROOT
from test_p15_commands import MemoryKube
from test_rr_a2_reinvestigation import provider_for_mode
from test_rr_b_diagnostics import Transport
from test_typed_actions import ExecKube


MODEL_QUESTION = "준비된 Pod 수를 알려 주세요"
MODEL_MISSING = "모든 Pod의 상태를 확인해 주세요"


def collection(stamp, uid):
    namespace, workload = "dev", "inventory"
    pod = f"{workload}-aaa-1"
    bundle = Bundle(namespace, workload, deployment={"replicas": 1, "ready_replicas": 1, "available_replicas": 1},
                    service={"exists": True, "uid": uid, "selector": {"app": workload},
                             "matching_pods": [pod], "ready_endpoints": 1},
                    pods=[{"name": pod, "uid": "inventory-pod", "labels": {"app": workload},
                           "containers": [{"name": workload, "ready": True, "restart_count": 0}]}])
    for source, payload in (("deployment", bundle.deployment), ("pod_status", bundle.pods),
                            ("service", bundle.service), ("endpoints", {"ready_addresses": 1}),
                            ("loki", {"count": 0})):
        bundle.add(source, f"{namespace}/{workload}/{source}", payload, collected_at=stamp)
    return bundle


@pytest.mark.autonomy
@pytest.mark.parametrize("db_url", ["0013"], indirect=True)
def test_1803_upgraded_question_card_reinvestigates_to_verified_recovery(db_url, monkeypatch, operator_gateway):
    from app import main

    with db.session() as session:
        # Use the 0013 shape, before evaluation ownership, plan claims and question retries existed.
        session.execute(text("""
            INSERT INTO incidents (id, fingerprint, namespace, workload, status, severity_level, title,
                                   signal_count, signal_reasons, status_reason, created_at, updated_at)
            VALUES (1803, 'dev/inventory', 'dev', 'inventory', 'awaiting_operator', 'HIGH_RISK',
                    'inventory: NoEndpoints', 1, '["NoEndpoints"]', :reason, now(), now())
        """), {"reason": "운영자 답변 대기: " + MODEL_QUESTION})
        pid = session.scalar(text("""
            INSERT INTO remediation_plans (incident_id, origin, loop_index, status, result, auto_approved,
                                           created_at, updated_at)
            VALUES (1803, 'engine', 0, 'question', '{"question_code": "no_confident_plan"}', false, now(), now())
            RETURNING id
        """))
        qid = session.scalar(text("""
            INSERT INTO operator_questions (incident_id, plan_id, reason_code, known_ko, missing_ko, question_ko,
                                            status, created_at)
            VALUES (1803, :pid, 'no_confident_plan', '[]', jsonb_build_array(CAST(:missing AS text)), :question,
                    'open', now())
            RETURNING id
        """), {"pid": pid, "question": MODEL_QUESTION, "missing": MODEL_MISSING})
        # 0013 emitted operator_question, which its runlog allowlist persisted as a note.
        session.add(RunEvent(incident_id=1803, seq=1, kind="note", summary=MODEL_QUESTION,
                             detail={"question_id": qid, "reason_code": "no_confident_plan"}))
        old = collection(datetime.now(timezone.utc) - timedelta(minutes=6), "old-service-id")
        session.add(WorkflowRun(incident_id=1803, status="succeeded", phase="awaiting_operator",
                                reason="운영자 답변 대기: " + MODEL_QUESTION,
                                snapshot={"collection": freeze_collection(old)}))

    db.run_migrations(db_url)
    alembic_cfg = Config(str(ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT / "alembic"))
    head = ScriptDirectory.from_config(alembic_cfg).get_current_head()
    with db.session() as session:
        assert session.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == head
        assert session.get(Incident, 1803).status_reason == remediation_plans.question_text("no_confident_plan")
    cfg = AppConfig()
    cfg.recovery.observation_interval_s = .1
    monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "0")
    monkeypatch.setattr(remediation_plans, "CONFIG", cfg)
    kube, command_transport, dependency_transport = ExecKube(), MemoryKube(), Transport()
    provider = provider_for_mode("ok")
    runner = engine_module.Engine(cfg, Settings(background=False), kube, provider, None)
    runner.exec_kube = kube
    commands = CommandService(cfg, provider, command_transport)
    service = remediation_plans.PlanService(cfg, provider, commands, runner, dependency_transport=dependency_transport)
    monkeypatch.setitem(main.STATE, "plans", service)
    monkeypatch.setitem(main.STATE, "background_requested", False)
    collected = []

    def collect(kube_client, _cfg, _settings, namespace, workload, **_options):
        assert kube_client is kube and (namespace, workload) == ("dev", "inventory")
        if not collected:
            active = read_question()
            assert active["card"]["status"] == "reinvestigating" and active["card"]["id"] == qid
            assert active["status"] == "running" and active["conclusion_ko"] == "재조사 중"
        fresh = collection(datetime.now(timezone.utc), "svc-id-fresh")
        collected.append(fresh)
        return fresh

    collector = Mock(side_effect=collect)
    monkeypatch.setattr(engine_module, "collect", collector)
    client = TestClient(main.app, base_url="http://liveprobe.localhost", headers={"X-LiveProbe-Client": "dashboard"})
    narrative_path = "/api/incidents/1803/narrative"

    def read_question():
        response = client.get(narrative_path)
        assert response.status_code == 200, response.text
        assert MODEL_QUESTION not in response.text and MODEL_MISSING not in response.text
        node, = (node for node in response.json()["flow"]["nodes"] if node["type"] == "question")
        assert node["id"] == f"question:{qid}"
        return node

    node = read_question()
    card = node["card"]
    assert card["id"] == qid and card["plan_id"] == pid
    assert card["status"] == "open" and card["can_reinvestigate"] is True
    assert node["conclusion_ko"] == card["question_ko"] == remediation_plans.question_text("no_confident_plan")
    response = client.get("/api/incidents/1803/events")
    assert response.status_code == 200, response.text
    event, = response.json()["events"]
    assert event["kind"] == "operator_question" and event["detail"]["question_id"] == qid
    assert event["summary"] == card["question_ko"]

    # TestClient waits for the route's real BackgroundTasks dispatch to complete.
    response = client.post(f"/api/incidents/{card['incident_id']}/reinvestigate",
                           json={"question_id": card["id"], "request_id": "rr-int-1803-card"})
    assert response.status_code == 202, response.text
    dispatch = response.json()
    assert dispatch["question_id"] == qid and dispatch["status"] == "reinvestigating"
    calls = provider.observed_calls
    assert [role for role, _ in calls] == ["evidence_curator", "safety_verifier"]
    assert all("E3_service" in prompt and "svc-id-fresh" in prompt and "old-service-id" not in prompt
               for _, prompt in calls)
    assert collector.call_count == 2

    with db.session() as session:
        incident = session.get(Incident, 1803)
        assert incident.status in {"resolved", "recovery_review"}
        proof = incident.handoff["observed_recovery"]
        assert proof["signals_checked"] == ["NoEndpoints"] and proof["ai_remediation"] is False
        assert [row["observed_at"] for row in proof["observations"]] == [
            bundle.items[0].collected_at.isoformat() for bundle in collected
        ]
        run = session.get(WorkflowRun, dispatch["run_id"])
        assert (run.status, run.phase) == ("succeeded", incident.status)
        assert run.snapshot["reinvestigation"] and run.snapshot["question_id"] == qid
        question, = session.scalars(select(OperatorQuestion).where(OperatorQuestion.incident_id == 1803))
        assert (question.id, question.status, question.answer, question.answered_by) == (qid, "answered", None, None)
        plan, = session.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == 1803))
        assert (plan.id, plan.status) == (pid, "question")
    node = read_question()
    assert node["status"] == "done" and node["conclusion_ko"] == "재조사 완료"
    assert node["card"]["can_reinvestigate"] is False
    assert kube.writes == kube.patches == command_transport.calls == dependency_transport.calls == []
