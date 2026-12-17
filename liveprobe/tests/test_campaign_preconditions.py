import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import db, evalguard, evalrun
from app.application.contracts import Claim, CreateIncident
from app.application.main import create_app
from app.application.safety import sha
from app.application.settings import ApplicationSettings
from app.application.storage import Incident as AppIncident, Job
from app.config import AppConfig
from app.environments import RELEASE_PROTOCOL
from app.models import AuditLog, CodeActionLink, Incident, Setting
from app.unified import UnifiedService
from test_rr_a1_execution import offline_store
from test_rr_g_evalrun import OWNER, local_store
from test_rr_g_round5_evalrun import WORKLOADS, settlement_evidence
from test_unified_incidents import ACTOR, seed


@pytest.fixture
def unlinked_reservation(local_store):
    evidence = settlement_evidence()
    evidence.pop("incident_id")
    resources = [{**row, "uid": "original-uid"} for row in evidence["baseline"]]
    evalrun.reserve_case(AppConfig(), OWNER, WORKLOADS, resources, 60)
    return evidence


def test_release_refuses_unlinked_quarantine(unlinked_reservation):
    with pytest.raises(RuntimeError, match="operator settlement"):
        evalrun.release_case(OWNER)
    with db.session() as session:
        assert evalguard.quarantine_active(session, "dev", "inventory")


def test_operator_settles_unlinked_quarantine_by_reservation(unlinked_reservation):
    evidence = unlinked_reservation
    with pytest.raises(ValueError, match="incident"):
        evalrun.settle_case(OWNER, {**evidence, "incident_id": 1})
    with pytest.raises(ValueError, match="every reserved target and field"):
        evalrun.settle_case(OWNER, {**evidence, "baseline": [{**evidence["baseline"][0], "fields": ["/wrong"]}]})
    with db.session() as session:
        assert evalguard.quarantine_active(session, "dev", "inventory")
        assert session.scalar(select(AuditLog).where(AuditLog.event == evalrun.SETTLEMENT_EVENT)) is None
    # Nothing in the API shows a harness still preparing this reservation's fixture; only the host fence does.
    with pytest.raises(RuntimeError, match="host fence"):
        evalrun.settle_case(OWNER, evidence)
    with db.session() as session:
        assert evalguard.quarantine_active(session, "dev", "inventory")
    audit_id = evalrun.settle_case(OWNER, evidence, host_fenced=True)
    with db.session() as session:
        assert not evalguard.quarantine_active(session, "dev", "inventory")
        assert session.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER) is None
        audit = session.get(AuditLog, audit_id)
        assert audit.incident_id is None and audit.event == evalrun.SETTLEMENT_EVENT
        assert audit.detail["reservation"] == OWNER


@pytest.fixture
def coordinator(offline_store, monkeypatch):
    app = create_app(ApplicationSettings(database_url="sqlite:///:memory:", testing=True))
    app.state.store.initialize()
    service = UnifiedService(app, "campaign-preconditions")
    monkeypatch.setattr("app.unified._SERVICE", service)
    return service


def quarantine_order():
    with db.session() as session:
        session.add(Setting(key=evalguard.quarantine_key("dev", "order"),
                            value={"namespace": "dev", "workload": "order"}))


@pytest.mark.parametrize("entry", ["intake", "code_action"])
def test_dev_quarantine_blocks_prd_code_path(coordinator, entry):
    if entry == "code_action":
        seed()
        with db.session() as session:
            session.get(Incident, 1).namespace = "prd"
    quarantine_order()
    with pytest.raises(HTTPException) as refused:
        if entry == "intake":
            request = CreateIncident(environment="prd", service="order", reason="parse failure")
            coordinator.create(request, "one-request", ACTOR)
        else:
            coordinator.continue_incident(1, ACTOR)
    assert refused.value.detail["code"] == "evaluation_quarantined"
    with db.session() as session:
        assert session.scalar(select(CodeActionLink)) is None
    with coordinator.control.store.read() as session:
        assert session.scalar(select(Job)) is None


def test_other_prd_service_can_start_while_dev_is_quarantined(coordinator):
    quarantine_order()
    request = CreateIncident(environment="prd", service="catalog", reason="parse failure")
    result = coordinator.create(request, "other-service", ACTOR)
    assert result["code_action"]["state"] == "collecting"


def test_prd_code_action_blocks_evaluation_reservation_for_same_service(coordinator, local_store):
    request = CreateIncident(environment="prd", service="order", reason="parse failure")
    coordinator.create(request, "existing-code-action", ACTOR)
    resource = {"kind": "Deployment", "namespace": "dev", "name": "order", "uid": "order-uid",
                "fields": ["/spec/replicas"]}
    with pytest.raises(RuntimeError, match="active owner"):
        evalrun.reserve_case(AppConfig(), OWNER, ["dev/order"], [resource], 60)


@pytest.mark.parametrize("stage", ["dev", "prd"])
@pytest.mark.parametrize("when", ["before_queue", "after_queue"])
def test_dev_quarantine_blocks_deploy_queue_for_prd_release(coordinator, monkeypatch, stage, when):
    control = coordinator.control
    monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "0")
    if when == "before_queue":
        quarantine_order()
    monkeypatch.setattr(control, "unified_prd_gate", lambda *a, **kw: True)
    monkeypatch.setattr(control, "prd_authorized", lambda *_: True)
    artifact = {"image": "synthetic"}
    with control.store.transaction() as session:
        incident = AppIncident(id="release-under-test", created_at=1, state="awaiting_prd_approval", document={
            "environment": "prd", "service": "order", "data": {"source_snapshot": {"profile_id": "test"},
                "release": {"protocol": RELEASE_PROTOCOL, "valid": True,
                            "artifact": artifact, "artifact_sha256": sha(artifact),
                            "release_id": "release", "plan_sha256": "test", "approval": {},
                            "affected_services": ["order"], "targets": {stage: [
                                {"environment": stage, "service": "order"}]}}}})
        session.add(incident)
        control.queue_deploy(session, incident, stage)
    if when == "before_queue":
        with control.store.read() as session:
            assert session.scalar(select(Job)) is None
            assert session.get(AppIncident, "release-under-test").document["error"]["code"] == "evaluation_quarantined"
    else:
        quarantine_order()
        claim = Claim(worker_id="test-runner", capabilities=["deploy"])
        assert control.claim(claim, {"runner_role": "cluster"}) == {"job": None}
        with control.store.read() as session:
            assert session.scalar(select(Job)).status == "queued"


@pytest.mark.parametrize("link", ["requested", "acting"])
def test_live_code_action_on_any_service_blocks_a_reservation(local_store, link):
    # A release can deploy services other than its incident's (business-api also deploys trade-member), and the
    # Application deploy queue is outside these locks, so any live code action keeps reservations from starting.
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    with db.session() as session:
        inc = Incident(fingerprint="prd/business-api", namespace="prd", workload="business-api", status="resolved",
                       title="t", signal_count=1, signal_reasons=["ApplicationSignal"], created_at=now, updated_at=now)
        session.add(inc)
        session.flush()
        session.add(CodeActionLink(action_id="a" * 32, incident_id=inc.id, application_id="b" * 64,
                                   request_sha256="c" * 64, request={}, created_by="test",
                                   state="requested" if link == "requested" else "linked",
                                   projected_status="analyzing" if link == "requested" else "acting"))
    resources = [{"kind": "Service", "namespace": "dev", "name": "inventory", "fields": ["/spec/selector"],
                  "uid": "original-uid"}]
    with pytest.raises(RuntimeError, match="active owner"):
        evalrun.reserve_case(AppConfig(), OWNER, WORKLOADS, resources, 60)
    with db.session() as session:
        link_row = session.get(CodeActionLink, "a" * 32)
        link_row.state, link_row.projected_status = "linked", "resolved"
    evalrun.reserve_case(AppConfig(), OWNER, WORKLOADS, resources, 60)
    with db.session() as session:
        assert evalguard.quarantine_active(session, "dev", "inventory")


def test_host_settlement_holds_the_fence_and_marks_the_call(tmp_path, monkeypatch):
    import fcntl
    import json as _json
    import os
    import subprocess
    from evaluation.harness import fence, settle

    fence_path = tmp_path / "fence"
    monkeypatch.setattr(fence, "FENCE", fence_path)
    evidence = tmp_path / "evidence.json"
    evidence.write_text(_json.dumps({"reservation": OWNER}))
    calls = []

    def run(command, **kwargs):
        # The fence is held for the whole API call.
        probe = os.open(fence_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        calls.append((command, _json.loads(kwargs["input"])))
        return subprocess.CompletedProcess(command, 0, 'EVALRUN_RESULT {"settled": true, "audit_id": 7}\n', "")

    monkeypatch.setattr(settle.subprocess, "run", run)
    assert settle.main(["--reservation", OWNER, "--evidence", str(evidence)]) == 0
    command, sent = calls[0]
    assert command[-6:] == ["settle", "--case", OWNER, "--evidence", "-", "--host-fenced"]
    assert sent == {"reservation": OWNER}

    # A running harness holds the fence: settlement refuses before calling the API.
    holder = os.open(fence_path, os.O_RDWR)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="fence is held"):
            settle.main(["--reservation", OWNER, "--evidence", str(evidence)])
    finally:
        os.close(holder)
    assert len(calls) == 1


@pytest.mark.parametrize("application", ["live_incident", "pending_job", "unreadable", "finished"])
def test_reservation_reads_the_application_store_not_only_the_core_link(local_store, monkeypatch, tmp_path, application):
    # A handed-off code action resumed by an operator supplement keeps its observed `handed_off` Core link, so the
    # Application store itself decides whether code-action work is live.
    from app.application import storage
    from app.application.settings import ApplicationSettings as Settings

    url = f"sqlite:///{tmp_path / 'application.db'}"
    if application == "unreadable":
        monkeypatch.setenv("APPLICATION_DATABASE_URL_FILE", str(tmp_path / "missing"))
    else:
        monkeypatch.setenv("APPLICATION_DATABASE_URL", url)
        store = storage.Store(Settings(database_url=url, testing=True))
        store.initialize()
        with store.transaction() as session:
            state = "handoff" if application in ("finished", "pending_job") else "dev_deploy_queued"
            session.add(storage.Incident(id="i" * 64, state=state, document={}, created_at=1))
            if application == "pending_job":
                session.add(storage.Job(id="j" * 32, incident_id="i" * 64, kind="deploy", status="leased",
                                        payload={}, created_at=1, idempotency_key="deploy-1"))
        store.engine.dispose()
    import dataclasses
    real = Settings.from_env
    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: dataclasses.replace(real.__func__(cls), testing=True)))
    resources = [{"kind": "Service", "namespace": "dev", "name": "inventory", "fields": ["/spec/selector"],
                  "uid": "original-uid"}]
    if application == "finished":
        evalrun.reserve_case(AppConfig(), OWNER, WORKLOADS, resources, 60)
        return
    with pytest.raises(RuntimeError, match="active owner"):
        evalrun.reserve_case(AppConfig(), OWNER, WORKLOADS, resources, 60)
    with db.session() as session:
        assert not evalguard.quarantine_active(session, "dev", "inventory")


def test_workload_lease_runs_from_the_end_of_its_admission_checks(local_store, monkeypatch):
    from datetime import datetime, timedelta, timezone
    clock = [datetime(2026, 11, 30, tzinfo=timezone.utc)]
    monkeypatch.setattr(evalguard, "_now", lambda: clock[0])

    def slow_application_read():
        clock[0] += timedelta(seconds=2)  # the Application store read takes longer than the lease
        return False

    monkeypatch.setattr(evalguard, "application_work_live", slow_application_read)
    lease = evalguard.acquire_workload_lease("dev", "inventory", OWNER, 1)
    assert datetime.fromisoformat(lease["expires_at"]) > clock[0]
