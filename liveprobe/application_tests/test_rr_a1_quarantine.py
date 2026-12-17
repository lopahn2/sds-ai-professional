from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import BigInteger, Integer, JSON, MetaData, create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import sessionmaker

from app import db
from app.application.storage import Incident as ApplicationIncident, Job
from app.change_models import ChangeRequest
from app.config import get_settings
from app.evalguard import lock_incident_fingerprint, quarantine_key
from app.models import Action, AgentRun, AuditLog, CodeActionLink, Evidence, Incident, OperatorCommand, RemediationPlan, Setting, WorkflowRun
from app.unified import UnifiedService
from app.unified_api import unified_router
from test_core_support import Harness


@pytest.mark.parametrize("shape", ["target", "case"])
def test_unified_intake_and_existing_code_action_refuse_quarantined_service(tmp_path, monkeypatch, shape):
    harness = Harness()
    engine = create_engine(f"sqlite:///{tmp_path / 'core.db'}")
    try:
        metadata = MetaData()
        for model in (Incident, CodeActionLink, Evidence, AgentRun, Action, OperatorCommand,
                      WorkflowRun, AuditLog, ChangeRequest, RemediationPlan, Setting):
            table = model.__table__.to_metadata(metadata)
            for col in table.columns:
                if isinstance(col.type, JSONB):
                    col.type = JSON(none_as_null=True)
                if col.primary_key and isinstance(col.type, BigInteger):
                    col.type = Integer()
        metadata.create_all(engine)
        monkeypatch.setattr(db, "_engine", engine)
        monkeypatch.setattr(db, "_Session", sessionmaker(engine, expire_on_commit=False))
        coordinator = UnifiedService(harness.app, "quarantine-test")
        monkeypatch.setattr("app.unified_api.require_user", lambda *_: "operator")
        monkeypatch.setattr("app.application.browser_access.actor",
                            lambda *_: {"subject": "operator", "kind": "human"})
        monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "1")
        api = FastAPI()
        api.include_router(unified_router({"unified": coordinator}))

        if shape == "case":
            key = "evaluation-quarantine:synthetic"
            value = {"workloads": ["dev/inventory"], "dependencies": [], "mutable_resources": []}
        else:
            key = quarantine_key("dev", "inventory")
            value = {"namespace": "dev", "workload": "inventory", "evaluation_run_id": "round-a"}
        with db.session() as s:
            lock_incident_fingerprint(s, "dev/inventory")
            s.add(Setting(key=key, value=value))
            s.add(Incident(id=1, fingerprint="dev/inventory", namespace="dev", workload="inventory",
                           system="inventory", status="resolved", severity_level="NORMAL", title="historic fault",
                           created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc)))
        body = {"environment": "dev", "service": "inventory", "reason": "synthetic fault",
                "request_id": "request-a1-intake"}
        with TestClient(api) as client:
            for path, data in (("/api/unified/incidents", body), ("/api/incidents/1/code-action", {})):
                response = client.post(path, json=data)
                assert response.status_code == 409
                assert response.json()["detail"]["code"] == "evaluation_quarantined"
            with db.session() as s:
                assert s.scalar(select(func.count()).select_from(Incident)) == 1
                assert s.scalar(select(func.count()).select_from(CodeActionLink)) == 0
            with coordinator.control.store.read() as s:
                assert s.scalar(select(func.count()).select_from(ApplicationIncident)) == 0
                assert s.scalar(select(func.count()).select_from(Job)) == 0
            with db.session() as s:
                lock_incident_fingerprint(s, "dev/inventory")
                s.delete(s.get(Setting, key))
                plan = RemediationPlan(incident_id=1, origin="engine", status="awaiting_approval")
                s.add(plan)
                s.flush()
                plan_id = plan.id
            for path, data in (("/api/unified/incidents", body), ("/api/incidents/1/code-action", {})):
                response = client.post(path, json=data)
                assert response.status_code == 409
                assert response.json()["detail"]["code"] == "cluster_work_active"
            with db.session() as s:
                s.get(RemediationPlan, plan_id).status = "superseded"
            response = client.post("/api/unified/incidents", json=body)
            assert response.status_code == 201, response.json()
            iid = response.json()["incident_id"]
            with db.session() as s:
                s.add(Setting(key="incident_visibility:h:synthetic", value={
                    "state": "application_committed", "core_ids": [iid],
                }))
            pending = client.post("/api/unified/incidents", json=body)
            assert pending.status_code == 409
            assert pending.json()["detail"]["code"] == "incident_hide_incomplete"
            with db.session() as s:
                s.delete(s.get(Setting, "incident_visibility:h:synthetic"))
            replay = client.post("/api/unified/incidents", json=body)
            assert replay.status_code == 201 and replay.json()["incident_id"] == iid
    finally:
        engine.dispose()
        harness.close()
        get_settings.cache_clear()
