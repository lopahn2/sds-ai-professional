import hashlib
import json
import logging
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app import db, remediation_plans as rp
from app.auth import require_user
from app.config import AppConfig
from app.flowgraph import build_flow
from app.models import RemediationPlan
from app.plan_api import plan_router
from conftest import needs_db
from test_rr_a1_execution import service_with_kube

pytestmark = [pytest.mark.autonomy, needs_db]
legacy = pytest.mark.parametrize("db_url", ["0013"], indirect=True)
OLD_QUESTION = "운영자가 Pod 상태를 직접 관찰해 주세요."
OLD_DIAGNOSTIC = "synthetic-legacy-unmarked-body"
OLD_HBA = "synthetic-old-hba-option"


def sql(statement, **values):
    with db.engine().begin() as c:
        result = c.execute(text(statement), values)
        return result.all() if result.returns_rows else None


def legacy_incident(iid, fingerprint, *, status="awaiting_operator"):
    sql("""
        INSERT INTO incidents (id, fingerprint, namespace, workload, status, status_reason, created_at, updated_at)
        VALUES (:iid, :fingerprint, 'dev', 'inventory', :status, :reason, now(), now())
    """, iid=iid, fingerprint=fingerprint, status=status, reason=OLD_QUESTION)


def legacy_plan(pid, iid, status, *, steps=None, result=None, command_id=None):
    sql("""
        INSERT INTO remediation_plans (id, incident_id, origin, status, steps, result, command_id, plan_sha256)
        VALUES (:pid, :iid, 'engine', :status, CAST(:steps AS jsonb), CAST(:result AS jsonb), :cid, :sha)
    """, pid=pid, iid=iid, status=status, steps=json.dumps(steps) if steps is not None else None,
        result=json.dumps(result) if result is not None else None, cid=command_id, sha="b" * 64)


def legacy_command(cid, iid, status, *, result=None, plan=None):
    sql("""
        INSERT INTO operator_commands (id, incident_id, actor, instruction, status, plan, result, created_at, updated_at)
        VALUES (:cid, :iid, 'liveprobe-ai', 'test', :status, CAST(:plan AS jsonb), CAST(:result AS jsonb), now(), now())
    """, cid=cid, iid=iid, status=status, result=json.dumps(result) if result is not None else None,
        plan=json.dumps(plan) if plan is not None else None)


def legacy_question(qid, iid, pid):
    sql("""INSERT INTO operator_questions (id, incident_id, plan_id, reason_code, question_ko, status)
           VALUES (:qid, :iid, :pid, 'no_confident_plan', :question, 'open')""",
        qid=qid, iid=iid, pid=pid, question=OLD_QUESTION)


@legacy
@pytest.mark.parametrize("blocker", ["expired_lock", "executing_command"])
def test_0014_precondition_is_transactional(db_url, blocker):
    from app.evalguard import clear_lock, set_lock

    legacy_incident(1, "eval/f4-01/adaptive/epoch")
    legacy_plan(1, 1, "awaiting_approval")
    if blocker == "expired_lock":
        set_lock("held-before-upgrade", ttl_s=-1)
    else:
        legacy_command(1, 1, "executing")
    with pytest.raises(RuntimeError, match="requires the evaluation lock"):
        db.run_migrations(db_url)
    assert sql("SELECT version_num FROM alembic_version") == [("0013",)]
    assert sql("SELECT status FROM remediation_plans") == [("awaiting_approval",)]
    assert sql("""SELECT column_name FROM information_schema.columns
                  WHERE table_name = 'incidents' AND column_name = 'evaluation_run_id'""") == []
    if blocker == "expired_lock":
        clear_lock()
    else:
        sql("UPDATE operator_commands SET status = 'succeeded'")
    db.run_migrations(db_url)
    assert sql("SELECT status, evaluation_run_id FROM incidents") == [("closed", "legacy")]


@legacy
def test_0014_withdraws_evaluation_question_and_rewrites_production_question(db_url):
    legacy_incident(1, "eval/f4-01/adaptive/epoch")
    legacy_incident(2, "dev/inventory")
    legacy_plan(1, 1, "question")
    legacy_plan(2, 2, "question")
    legacy_question(10, 1, 1)
    legacy_question(20, 2, 2)
    db.run_migrations(db_url)
    svc = rp.PlanService(AppConfig(), None, None, None)
    with pytest.raises(rp.PlanError, match="question_not_open"):
        svc.answer(1, 10, "다시 조사", "operator")
    assert sql("SELECT status, reason_code FROM operator_questions WHERE id = 10") == [
        ("withdrawn", "legacy_evaluation_no_driver")]
    assert sql("SELECT question_ko FROM operator_questions WHERE id = 20") == [(OLD_QUESTION,)]
    assert OLD_QUESTION not in sql("SELECT status_reason FROM incidents WHERE id = 2")[0][0]


@legacy
def test_0014_supersedes_dependency_plan_and_scrubs_hba_and_legacy_results(db_url, caplog, monkeypatch):
    legacy_incident(1, "dev/inventory")
    legacy_command(1, 1, "awaiting_confirmation")
    dep = {"type": "sql_read", "service": "trade-db", "sql": "SELECT deliberately_unapproved"}
    hba = {"type": "hba_rule", "service": "trade-db", "path": "/tmp/pg_hba.conf",
           "identity": {"pod": "trade-db-0", "uid": "recorded-uid", "namespace": "liveprobe-data",
                        "container": "postgres", "path": "/tmp/pg_hba.conf"},
           "line": OLD_HBA, "_before": OLD_HBA, "_after": OLD_HBA}
    legacy_plan(1, 1, "awaiting_approval", steps={"dependency": [dep, hba], "private": [dep, hba]}, command_id=1)
    legacy_plan(2, 1, "succeeded", steps={"dependency": [hba], "private": [hba]},
                result={"execution": {"dependency": [{"index": 0, "step": "sql_read", "output": OLD_DIAGNOSTIC}]}})
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    db.run_migrations(db_url)
    assert sql("SELECT status, reason FROM remediation_plans WHERE id = 1") == [("superseded", "policy_changed")]
    assert sql("SELECT status FROM operator_commands") == [("cancelled",)]
    all_steps = [steps for steps, in sql("SELECT steps FROM remediation_plans ORDER BY id")]
    assert OLD_HBA not in json.dumps(all_steps)
    expected_hash = hashlib.sha256(OLD_HBA.encode()).hexdigest()
    for steps in all_steps:
        for field in ("private", "dependency"):
            scrubbed = next(step for step in steps[field] if step["type"] == "hba_rule")
            assert {key: scrubbed[key] for key in ("pod", "pod_uid", "namespace", "container", "path")} == {
                "pod": "trade-db-0", "pod_uid": "recorded-uid", "namespace": "liveprobe-data",
                "container": "postgres", "path": "/tmp/pg_hba.conf"}
            assert scrubbed["before_sha256"] == scrubbed["after_sha256"] == expected_hash
    assert OLD_HBA not in caplog.text
    svc, kube = service_with_kube("first")
    remote = []
    monkeypatch.setattr(kube, "get", lambda op: remote.append(op))
    monkeypatch.setattr(svc, "_dependency", lambda _: SimpleNamespace(
        execute=lambda step: remote.append(step) or {"outcome": "applied", "diagnostic_read": True}))
    app = FastAPI()
    app.include_router(plan_router({"plans": svc}))
    app.dependency_overrides[require_user] = lambda: "operator"
    with TestClient(app) as client:
        response = client.post("/api/plans/1/approve", json={"plan_sha256": "b" * 64})
        assert response.status_code == 409
        assert response.json()["detail"] == "plan_not_approvable"
        svc.run(1)
        svc.tick()
        assert remote == [] and kube.calls == []
        response = client.get("/api/incidents/1/plans")
        assert response.status_code == 200
        listing = response.text
    assert OLD_DIAGNOSTIC not in listing and OLD_HBA not in listing
    with db.session() as s:
        stored = [result for result in s.scalars(select(RemediationPlan.result)) if result]
        assert not any(result.get("execution", {}).get("kubernetes") for result in stored)
        assert "diagnostic_read" not in json.dumps(stored)
        stage_graph = json.dumps(build_flow(s, 1), default=str)
        assert OLD_DIAGNOSTIC not in stage_graph and OLD_HBA not in stage_graph


@legacy
def test_0014_interrupted_child_reconciles_read_only_without_resend(db_url, monkeypatch):
    legacy_incident(1, "dev/inventory")
    command = {"operations": [{"op": "patch", "apiVersion": "v1", "kind": "ConfigMap",
                               "namespace": "dev", "name": "first"}]}
    legacy_command(1, 1, "executing", result={"claimed": True, "inflight": 0, "operations": []}, plan=command)
    legacy_plan(1, 1, "awaiting_approval", command_id=1)
    db.run_migrations(db_url)
    service, kube = service_with_kube("first")
    queried = []
    read = kube.get

    def observe(op):
        queried.append(op["name"])
        return read(op)

    monkeypatch.setattr(kube, "get", observe)
    assert service.recover_after_restart() == [1]
    service.tick()
    assert queried == ["first"]
    assert kube.calls == []
    result = rp.listing(1)
    assert len(result["plans"]) == 1
    assert result["plans"][0]["status"] == "interrupted"
    assert result["questions"][0]["reason_code"] == "rollback_incomplete"
