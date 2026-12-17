from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.client import HTTPResponse
from io import BytesIO
import json
import subprocess
import sys
from threading import Barrier
from types import SimpleNamespace
import urllib.error
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app import actions, db, evalrun, remediation_plans as rp
from app.config import Settings
from app.engine import Engine
from app.evidence import Bundle
from app.models import Action, AuditLog, Incident, RemediationPlan, Setting
from app.plan_api import plan_router
from evaluation.compound import liveprobe_answer, liveprobe_arm
from operator_gateway_support import gateway
from test_rr_a1_execution import offline_store, prepared, seed, service_with_kube
from test_rr_g_evalrun import ARM, DEPLOYMENT, OWNER, Clock, SettlingPlanVerifier, local_store
from test_typed_actions import ExecKube, cfg as typed_cfg

pytestmark = pytest.mark.autonomy
CONFIGMAP = {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1", "fields": ["/data/mode"]}


def operator_incident(service, expected_status="awaiting_operator"):
    now = datetime.now(timezone.utc)
    evalrun.reserve_case(service.cfg, OWNER, ["dev/inventory"], [CONFIGMAP], 300)
    seed(1, evaluation_id=OWNER, handoff={"evaluation_reservation": [CONFIGMAP]}, status=expected_status)
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.workload, inc.fingerprint = "inventory", "eval/F4-01/adaptive/1"
        lease = s.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER)
        lease.value = {**lease.value, "incidents": [inc.id]}
        s.add(Setting(key=evalrun.DRIVER_PREFIX + "1",
                      value={"reservation": OWNER, "deadline": (now + timedelta(seconds=300)).timestamp(),
                             "arm": ARM, "operator": True}))


def test_same_driver_resumes_claim_and_second_process_cannot_take_it(local_store, monkeypatch):
    service, kube = service_with_kube("first")
    service.engine = SettlingPlanVerifier()
    operator_incident(service)
    pid, _, digest, _ = prepared(service)
    monkeypatch.setattr(evalrun, "_create_service", lambda *args: service)
    monkeypatch.setattr(evalrun, "time", Clock())
    initial_owner = evalrun._driver_owner(evalrun.os.getpid(), 1, OWNER)
    with db.session() as s:
        service._set_claim(s.get(RemediationPlan, pid), initial_owner)
        assert evalrun.evaluation_auto_approval(s, s.get(Incident, 1))

    token = service._driver.set(initial_owner)
    try:
        service.approve(pid, digest, "fixture-operator", auto=True, requested=True)
    finally:
        service._driver.reset(token)
    code = """
import json
import sys
from app import db, evalrun
from app.config import AppConfig, Settings
db.init_db(sys.argv[1])
print(json.dumps(evalrun.drive_approvals(AppConfig(), Settings(), None, 1)))
"""
    before = subprocess.run([sys.executable, "-c", code, local_store], capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(before.stdout) == {"state": "driver_active", "settled": False}
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        assert (plan.status, plan.claimed_by) == ("approved", initial_owner)
    assert not any(not dry_run for _, dry_run in kube.calls)
    resumed = evalrun.drive_approvals(service.cfg, Settings(), None, 1)
    assert resumed == {"state": "final", "settled": True}, (rp.listing(1), kube.calls)
    assert [call for call in kube.calls if not call[1]] == [("patch", False)]


def test_approved_typed_memory_action_records_its_recovery_and_approval(local_store, monkeypatch):
    cfg = typed_cfg(target_namespaces=["dev"])
    kube = ExecKube()
    for deployment in kube.deployments.values():
        deployment["metadata"]["namespace"] = "dev"
    engine = Engine(cfg, Settings(), kube, None, None)
    engine.exec_kube = kube
    monkeypatch.setattr(evalrun, "time", Clock())
    monkeypatch.setattr(evalrun, "_make_engine", lambda *args: engine)
    monkeypatch.setattr(evalrun, "_create_service", lambda *args: SimpleNamespace(tick=lambda *_: 0))
    monkeypatch.setattr(evalrun, "build_cfg", lambda *args: cfg)
    monkeypatch.setattr("app.engine.collect", lambda *args, **kwargs: Bundle("dev", "inventory"))
    monkeypatch.setattr(engine, "_request_readings", lambda iid: None)
    monkeypatch.setattr("app.config.get_settings", lambda: Settings(database_url=local_store))

    def propose(iid, **kwargs):
        with db.session() as s:
            inc = s.get(Incident, iid)
            inc.severity_level, inc.status = "NORMAL", "action_pending"
            s.add(Setting(key="policy_mode", value={"mode": "approval"}))
            action = actions.propose_typed(s, cfg, kube, inc, "NORMAL", "set_memory_limit",
                                           "Deployment", "inventory", {"memory_limit_mi": 768})
            assert action.status == "pending_approval", action.reason

    monkeypatch.setattr(engine, "process", propose)
    evalrun.reserve_case(cfg, OWNER, ["dev/inventory"], [DEPLOYMENT], 1200)
    result = evalrun.run_one("F2-01", "inventory", "oom_killed", ARM, 300, reservation=OWNER)
    assert (result.get("driver_state"), result.get("settled")) == ("final", True), result.get("error")
    assert [write[1] for write in kube.writes] == ["Deployment"]
    assert result["outcome"] == {"kind": "recovered_after_approval", "verified": True, "approval_requested": True}
    with db.session() as s:
        action = s.scalar(select(Action))
        inc = s.get(Incident, action.incident_id)
        assert "observed_recovery" not in inc.handoff
        audit = s.scalar(select(AuditLog).where(AuditLog.event == "action_approved"))
        assert result["recovery_verification"] == {"action_id": action.id, "source": "action_explanation"}
        assert audit.detail["action_id"] == action.id
    evalrun.release_case(OWNER)


def compete_approved_plans(monkeypatch):
    from test_p15_commands import MemoryKube

    service, kube = service_with_kube("first", "second")
    api, api_kube = service_with_kube("second", "first")
    service.engine = SettlingPlanVerifier()
    api.engine = SettlingPlanVerifier()
    now = datetime.now(timezone.utc)
    with db.session() as s:
        s.add(Setting(key=evalrun.QUARANTINE_PREFIX + OWNER,
                      value={"owner": OWNER, "mutable_resources": [CONFIGMAP], "incidents": [1]}))
    seed(1, evaluation_id=OWNER, handoff={"evaluation_reservation": [CONFIGMAP]})
    seed(2)
    with db.session() as s:
        s.add(Setting(key=evalrun.DRIVER_PREFIX + "1",
                      value={"reservation": OWNER, "deadline": (now + timedelta(minutes=5)).timestamp(), "arm": ARM}))
    ev_pid, _, hash1, _ = prepared(service, iid=1)
    prod_pid, _, hash2, _ = prepared(api, iid=2, names=("second",))
    owner = evalrun._driver_owner(evalrun.os.getpid(), 1, OWNER)
    token = service._driver.set(owner)
    try:
        with db.session() as s:
            service._set_claim(s.get(RemediationPlan, ev_pid), owner)
        service.approve(ev_pid, hash1, "evaluation-auto", auto=True, requested=True)
    finally:
        service._driver.reset(token)
    api.approve(prod_pid, hash2, "fixture-operator")
    with db.session() as s:
        rows = list(s.scalars(select(RemediationPlan).order_by(RemediationPlan.id)))
        assert [(r.id, r.status) for r in rows] == [(ev_pid, "approved"), (prod_pid, "approved")]
    rendezvous = Barrier(2, timeout=7)
    sends = []

    def observe_transport(side, transport):
        def mutate(op, before, after, *, dry_run=False):
            if not dry_run:
                with db.session() as s:
                    rows = {p.id: p for p in s.scalars(select(RemediationPlan))}
                    own_pid = ev_pid if side == "eval" else prod_pid
                    sends.append((side, op["name"], rows[own_pid].claimed_by, rows[own_pid].status))
                rendezvous.wait()
            return MemoryKube.mutate(transport, op, before, after, dry_run=dry_run)
        monkeypatch.setattr(transport, "mutate", mutate)

    observe_transport("eval", kube)
    observe_transport("api", api_kube)
    monkeypatch.setattr(evalrun, "_create_service", lambda *args: service)
    monkeypatch.setattr(evalrun, "time", Clock())
    rp.configure(service.cfg)
    with ThreadPoolExecutor(max_workers=2) as pool:
        production = pool.submit(api.tick)
        evaluation = pool.submit(evalrun.drive_approvals, service.cfg, Settings(), None, 1)
        assert production.result(timeout=10) == 1
        assert evaluation.result(timeout=10) == {"state": "final", "settled": True}, (rp.listing(1), rp.listing(2), sends)
    assert sorted(sends) == sorted([("eval", "first", owner, "executing"),
                                    ("api", "second", api.owner, "executing")])
    with db.session() as s:
        assert [p.status for p in s.scalars(select(RemediationPlan).order_by(RemediationPlan.id))] == [
            "succeeded", "succeeded"]


def test_approved_evaluation_and_api_workers_send_only_their_own_plan(local_store, monkeypatch):
    compete_approved_plans(monkeypatch)


def test_approved_evaluation_and_api_workers_postgres(db_url, monkeypatch):
    compete_approved_plans(monkeypatch)


def test_operator_hash_approval_runs_real_gateway_and_plan_api(local_store, monkeypatch, tmp_path):
    service, kube = service_with_kube("first")
    service.engine = SettlingPlanVerifier()
    seed()
    pid, _, digest, _ = prepared(service)
    rp.configure(service.cfg)
    app = FastAPI()
    app.include_router(plan_router({"plans": service}))

    @app.get("/incidents")
    def document():
        return {}

    @app.get("/api/incidents/{iid}")
    def incident(iid: int):
        return {"incident": {"id": iid, "workload": "inventory"}}

    base = "http://127.0.0.1:4175"
    client = TestClient(app, base_url=base)
    credential_paths = {}
    for purpose in ("read", "operator"):
        path = tmp_path / purpose
        credential_paths[purpose] = ("test-" + purpose) * 8
        path.write_text(credential_paths[purpose])
        path.chmod(0o600)
        monkeypatch.setenv(f"LIVEPROBE_LOCAL_{purpose.upper()}_KEY_FILE", str(path))

    class Upstream:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path, body, headers):
            self.response = client.request(method, path, content=body, headers=headers)

        def getresponse(self):
            response = self.response
            body = BytesIO(response.content)
            return SimpleNamespace(status=response.status_code, getheaders=response.headers.items, read1=body.read)

        def close(self):
            pass

    # Connect the real HTTP handler to the real ASGI endpoints in memory when loopback sockets are unavailable.
    monkeypatch.setattr(gateway, "http", SimpleNamespace(client=SimpleNamespace(HTTPConnection=Upstream)))
    monkeypatch.setattr(gateway, "ThreadingHTTPServer", lambda address, handler: handler)
    handler = gateway.server(base, credential_paths["read"], 4175, operator_key=credential_paths["operator"])
    monkeypatch.setattr(liveprobe_answer, "API", base)

    class Wire:
        def __init__(self, incoming):
            self.incoming, self.response = incoming, BytesIO()

        def makefile(self, mode, *args):
            if mode == "wb":
                return self.response
            return BytesIO(self.incoming)

        def sendall(self, data):
            self.response.write(data)

    def urlopen(request, timeout=20):
        path = urlsplit(request.full_url).path
        body = request.data or b""
        headers = {"Host": "127.0.0.1:4175", "Content-Length": str(len(body)), **dict(request.header_items())}
        head = [f"{request.get_method()} {path} HTTP/1.0", *(f"{k}: {v}" for k, v in headers.items()), "", ""]
        wire = Wire("\r\n".join(head).encode() + body)
        handler(wire, ("127.0.0.1", 12345), None)
        reply = HTTPResponse(Wire(wire.response.getvalue()))
        reply.begin()
        if reply.status >= 400:
            raise urllib.error.HTTPError(request.full_url, reply.status, reply.reason, reply.headers, reply)
        return reply

    monkeypatch.setattr(liveprobe_arm.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.HTTPError) as wrong:
        liveprobe_arm._api(f"/api/plans/{pid}/approve", {"plan_sha256": "0" * 64})
    assert wrong.value.code == 409
    assert json.load(wrong.value)["detail"] == "plan_hash_mismatch"
    with pytest.raises(urllib.error.HTTPError) as invalid_csrf:
        urlopen(urllib.request.Request(f"{base}/api/plans/{pid}/approve", data=b"{}", headers={"Origin": base}))
    assert invalid_csrf.value.code == 403

    assert liveprobe_arm._api(f"/api/plans/{pid}/approve", {"plan_sha256": digest}) == {"id": pid, "status": "approved"}
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        assert (plan.status, plan.plan_sha256, plan.approved_by) == ("approved", digest, "local-operator")
        row = s.scalar(select(AuditLog).where(AuditLog.event == "remediation_plan_approved"))
        assert row.detail["plan_sha256"] == digest
    assert service.tick() == 1
    assert [call for call in kube.calls if not call[1]] == [("patch", False)]
