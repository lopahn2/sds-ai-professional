from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
from queue import Queue
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from app import db, evalrun, lifecycle, remediation_plans as rp
from app.commands import fingerprint
from app.config import Settings
from app.models import AuditLog, Incident, OperatorCommand, OperatorQuestion, RemediationPlan, RunControl, Setting, WorkflowRun
from test_p15_commands import operation
from test_remediation_plans import Engine as PlanVerifier, Planner, output
from test_rr_a1_execution import offline_store, service_with_kube
from test_rr_g_evalrun import ARM, OWNER, Clock, SettlingPlanVerifier, evaluation_store, local_store

pytestmark = pytest.mark.autonomy
RESOURCE = {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1", "fields": ["/data/mode"]}
PATCH = operation(namespace="dev", name="first")


def plan_service(monkeypatch, verifier=None):
    service, transport = service_with_kube("first")
    service.engine = verifier or SettlingPlanVerifier()
    service.provider = Planner(output(kubernetes_operations=[PATCH], question_kind=None))
    monkeypatch.setattr(evalrun, "_create_service", lambda *args: service)
    return service, transport


def run_case(service, operator=False):
    evalrun.reserve_case(service.cfg, OWNER, ["dev/inventory"], [RESOURCE], 1200)
    return evalrun.run_one("F4-01", "inventory", "no_endpoints", ARM, 100,
                           reservation=OWNER, operator=operator)


def install_engine(monkeypatch, service, db_url):
    def process(iid, **kwargs):
        with db.session() as s:
            inc = s.get(Incident, iid)
            assert evalrun.evaluation_auto_approval(s, inc)
            inc.status, inc.severity_level = "awaiting_operator", "HIGH_RISK"
            rp.request(s, inc, reason="reserve fixture recovery", origin="engine")

    engine = SimpleNamespace(process=process, kube=SimpleNamespace(get_deployment=lambda *_: {}), capture=None)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *args: engine)
    monkeypatch.setattr(evalrun, "build_cfg", lambda *args: service.cfg)
    monkeypatch.setattr(Settings, "sqlalchemy_url", lambda *_: db_url)


def test_compound_reserved_plan_uses_driver_fingerprint_with_separate_api_process(evaluation_store, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(evalrun, "time", clock)
    service, kube = plan_service(monkeypatch)
    install_engine(monkeypatch, service, evaluation_store)
    original_plan = service.commands.plan_given
    api_seen = []

    # Use a separate interpreter for the actual plan-list endpoint and worker.
    # It loads the same fixture object but has an independent fingerprint key.
    api_script = """
import json
import sys
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import db
from app.auth import require_user
from app.commands import fingerprint
from app.config import AppConfig
from app.plan_api import plan_router
from app.remediation_plans import PlanService

db.init_db(sys.argv[1])
service = PlanService(AppConfig(), None, None, None)
app = FastAPI()
app.include_router(plan_router({"plans": service}))
app.dependency_overrides[require_user] = lambda: "local-operator"
with TestClient(app) as client:
    reply = client.get("/api/incidents/" + sys.argv[2] + "/plans")
    reply.raise_for_status()
    print(json.dumps({"plans": [p["status"] for p in reply.json()["plans"]],
                      "processed": service.tick(), "fingerprint": fingerprint(json.load(sys.stdin))}))
"""

    def plan_in_driver(cid, proposal):
        plan = original_plan(cid, proposal)
        completed = subprocess.run([sys.executable, "-c", api_script, evaluation_store, str(plan["incident_id"])],
                                   input=json.dumps(kube.get(PATCH)), capture_output=True, text=True,
                                   check=True, timeout=15)
        api_seen.append(json.loads(completed.stdout))
        return plan

    monkeypatch.setattr(service.commands, "plan_given", plan_in_driver)
    driver_fingerprint = fingerprint(kube.get(PATCH))
    result = run_case(service, operator=True)
    assert (result.get("driver_state"), result["settled"]) == ("final", True), result
    api, = api_seen
    assert api["plans"] == ["preparing"] and api["processed"] == 0
    assert api["fingerprint"] != driver_fingerprint
    assert [call for call in kube.calls if not call[1]] == [("patch", False)]
    with db.session() as s:
        plan = s.scalar(select(RemediationPlan))
        audit = s.scalar(select(AuditLog).where(AuditLog.event == "remediation_plan_approved"))
        assert plan.status == "succeeded" and plan.approved_by == "evaluation-auto" and plan.auto_approved
        assert audit.detail["plan_sha256"] == plan.plan_sha256 and plan.result["approval_requested"]


def test_deadline_after_real_approval_commit_cancels_unclaimed_child(evaluation_store, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(evalrun, "time", clock)
    service, kube = plan_service(monkeypatch)
    install_engine(monkeypatch, service, evaluation_store)
    confirm = service.commands.confirm_for_plan
    committed = []

    def confirm_then_expire(s, cid, pid):
        confirm(s, cid, pid)
        iid = s.get(OperatorCommand, cid).incident_id

        def expire(_session):
            with db.session() as readback:
                plan = readback.get(RemediationPlan, pid)
                command = readback.get(OperatorCommand, cid)
                assert (plan.status, command.status, command.result) == ("approved", "executing", None)
                inc = readback.get(Incident, iid)
                inc.evaluation_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
            committed.append((iid, pid, cid))
            clock.now += 101

        event.listen(s, "after_commit", expire, once=True)

    monkeypatch.setattr(service.commands, "confirm_for_plan", confirm_then_expire)
    result = run_case(service)
    assert (result["driver_state"], result["settled"]) == ("timed_out", True), result
    assert not [call for call in kube.calls if not call[1]]
    (iid, pid, cid), = committed
    with db.session() as s:
        assert s.get(RunControl, iid).state == "stopping"
        assert s.get(RemediationPlan, pid).status == "interrupted"
        assert s.get(OperatorCommand, cid).status == "cancelled"
        assert s.scalar(select(WorkflowRun.status).where(WorkflowRun.incident_id == iid,
                                                         WorkflowRun.phase == "stopped")) == "failed"


@pytest.mark.parametrize("delay", ["startup", "setup"])
def test_absolute_deadline_rejects_late_driver_before_analysis(local_store, monkeypatch, capsys, delay):
    clock = Clock()
    deadline = int(clock.now) + 60
    monkeypatch.setattr(evalrun, "time", clock)
    service, _ = plan_service(monkeypatch)
    evalrun.reserve_case(service.cfg, OWNER, ["dev/inventory"], [RESOURCE], 600)
    monkeypatch.setattr(evalrun, "build_cfg", lambda _: service.cfg)

    def unexpected(*args, **kwargs):
        pytest.fail("an expired driver cannot enter analysis")

    def deployment(*args):
        clock.now = deadline
        return {}

    if delay == "startup":
        clock.now = deadline
        monkeypatch.setattr(evalrun, "_make_engine", unexpected)
    else:
        engine = SimpleNamespace(kube=SimpleNamespace(get_deployment=deployment), process=unexpected)
        monkeypatch.setattr(evalrun, "_make_engine", lambda *_: engine)

    assert evalrun.main(["run", "--case", "compound-C1", "--target", "inventory", "--signal", "no_endpoints",
                         "--arm", json.dumps(ARM), "--reservation", OWNER, "--deadline", str(deadline)]) == 1
    assert json.loads(capsys.readouterr().out.removeprefix(evalrun.RESULT_PREFIX)) == {"error": "skipped_after_deadline"}
    with db.session() as s:
        assert s.scalar(select(Incident)) is None
        assert not s.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER).value.get("incidents")


def test_driver_rejects_base_config_drift_from_running_profile(local_store, monkeypatch, capsys):
    from app import config
    from app.evaluation_settings import config_fingerprint

    service, _ = plan_service(monkeypatch)
    evalrun.reserve_case(service.cfg, OWNER, ["dev/inventory"], [RESOURCE], 600)
    attested = service.cfg.model_copy(deep=True)
    attested.autonomy.max_minutes = 240
    stale = service.cfg.model_copy(deep=True)
    stale.autonomy.max_minutes = 60
    monkeypatch.setattr(config, "load_app_config", lambda: stale)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *_: pytest.fail("unattested settings reached analysis"))

    assert evalrun.main(["run", "--case", "compound-C1", "--target", "inventory", "--signal", "no_endpoints",
                         "--arm", json.dumps(ARM), "--reservation", OWNER,
                         "--config-hash", config_fingerprint(attested)]) == 1
    assert json.loads(capsys.readouterr().out.removeprefix(evalrun.RESULT_PREFIX)) == {"error": "evaluation_config_mismatch"}
    with db.session() as s:
        assert s.scalar(select(Incident)) is None


def test_absolute_deadline_blocks_product_write_at_cap_without_timer(evaluation_store, monkeypatch, capsys):
    clock = Clock()
    deadline = int(clock.now) + 60.25
    clock.now = deadline - 20

    class ProductClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(clock.time(), tz)

    monkeypatch.setattr(evalrun, "time", clock)
    monkeypatch.setattr(lifecycle, "datetime", ProductClock)
    monkeypatch.setattr(evalrun, "_deadline_stop", lambda *_: nullcontext())
    service, kube = plan_service(monkeypatch)
    install_engine(monkeypatch, service, evaluation_store)
    evalrun.reserve_case(service.cfg, OWNER, ["dev/inventory"], [RESOURCE], 600)
    mutate = kube.mutate
    reached_cap = []

    def expire_after_dry_run(op, before, after, *, dry_run=False):
        result = mutate(op, before, after, dry_run=dry_run)
        if dry_run:
            with db.session() as s:
                command = s.scalar(select(OperatorCommand))
                if command is not None and (command.result or {}).get("claimed"):
                    reached_cap.append(command.id)
                    clock.now = deadline
        return result

    monkeypatch.setattr(kube, "mutate", expire_after_dry_run)
    assert evalrun.main(["run", "--case", "compound-C1", "--target", "inventory", "--signal", "no_endpoints",
                         "--arm", json.dumps(ARM), "--reservation", OWNER, "--deadline", str(deadline)]) == 0
    result = json.loads(capsys.readouterr().out.removeprefix(evalrun.RESULT_PREFIX))
    assert result["driver_state"] == "timed_out" and result["settled"] is True
    assert not [call for call in kube.calls if not call[1]]
    command_id, = reached_cap
    with db.session() as s:
        iid = result["incident_id"]
        incident = s.get(Incident, iid)
        assert incident.evaluation_deadline.replace(tzinfo=timezone.utc).timestamp() == deadline
        assert s.get(Setting, evalrun.DRIVER_PREFIX + str(iid)).value["deadline"] == deadline
        command = s.get(OperatorCommand, command_id)
        assert command.result["failure"]["outcome"] == "not_sent"
        assert command.result["failure"]["code"] == "skipped_after_deadline"


@pytest.mark.parametrize("receipt", [{"claimed": True}, {"inflight": 0}, {"operations": [{"op_index": 0}]}])
def test_end_preserves_command_with_execution_evidence(evaluation_store, receipt):
    with db.session() as s:
        inc = Incident(namespace="dev", workload="inventory", fingerprint="eval/execution-evidence",
                       evaluation_run_id=OWNER, status="acting")
        s.add(inc)
        s.flush()
        iid = inc.id
        command = OperatorCommand(incident_id=iid, actor="liveprobe-ai", instruction="test",
                                  status="executing", result=receipt)
        s.add(command)
        s.flush()
        cid = command.id
    assert evalrun.end_evaluation(iid, wait_s=0) is False
    with db.session() as s:
        assert s.get(RunControl, iid).state == "stopping"
        assert s.get(OperatorCommand, cid).status == "executing"
        assert s.get(OperatorCommand, cid).result == receipt


def seed_pending_plan(service):
    evalrun.reserve_case(service.cfg, OWNER, ["dev/inventory"], [RESOURCE], 1200)
    with db.session() as s:
        inc = Incident(namespace="dev", workload="inventory", fingerprint="eval/commit-gap",
                       evaluation_run_id=OWNER, status="awaiting_operator", severity_level="HIGH_RISK",
                       evaluation_deadline=datetime.now(timezone.utc) + timedelta(minutes=5),
                       handoff={"evaluation_reservation": [RESOURCE]})
        s.add(inc)
        s.flush()
        lease = s.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER)
        lease.value = {**lease.value, "incidents": [inc.id]}
        s.add(Setting(key=evalrun.DRIVER_PREFIX + str(inc.id),
                      value={"reservation": OWNER, "deadline": evalrun.time.time() + 100, "arm": ARM}))
        plan = rp.request(s, inc, reason="fixture fault", origin="engine")
        return inc.id, plan.id


class PollClock(Clock):
    def __init__(self):
        super().__init__()
        self.observed = Queue()
        self.resume = Queue()
        self.polls = 0

    def sleep(self, seconds):
        super().sleep(seconds)
        if self.polls < 2:
            self.polls += 1
            self.observed.put(seconds)
            self.resume.get(timeout=10)


def assert_driver_waits(pool, clock, service, iid, finish_gap):
    def drive_then_restore():
        result = evalrun.drive_approvals(service.cfg, Settings(), None, iid)
        # Mirrors the harness handoff: this boundary is reachable only once drive returns.
        evalrun.end_evaluation(iid)
        return result

    driver = pool.submit(drive_then_restore)
    try:
        for index in range(2):
            assert clock.observed.get(timeout=5) == 5
            assert not driver.done()
            with db.session() as s:
                assert s.get(RunControl, iid) is None
            if index == 0:
                clock.resume.put(None)
        finish_gap()
    finally:
        clock.resume.put(None)
    assert driver.result(timeout=10) == {"state": "final", "settled": True}


def test_driver_waits_for_real_prepared_approval_even_with_open_question(evaluation_store, monkeypatch):
    clock = PollClock()
    monkeypatch.setattr(evalrun, "time", clock)
    service, kube = plan_service(monkeypatch)
    rp.configure(service.cfg)
    iid, pid = seed_pending_plan(service)
    owner = evalrun._driver_owner(evalrun.os.getpid(), iid, OWNER)
    # Keep an open question as a competing terminal signal. Defer only approval
    # while the real service writes the prepared parent and child.
    service._ask(None, iid, "no_confident_plan")
    with monkeypatch.context() as preparation:
        preparation.setattr(service, "approve_prepared", lambda *_: False)
        preparation.setattr(service, "approve", lambda *args, **kwargs: None)
        assert service.tick({iid}, owner) == 1
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        assert plan.status == "awaiting_approval"
        assert s.get(OperatorCommand, plan.command_id).status == "awaiting_confirmation"
        assert s.scalar(select(OperatorQuestion.status)) == "open"

    def approve():
        token = service._driver.set(owner)
        try:
            with db.session() as s:
                inc, plan = service._lock_plan(s, pid)
                assert service.approve_prepared(s, inc, plan)
        finally:
            service._driver.reset(token)

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert_driver_waits(pool, clock, service, iid, approve)
    assert [call for call in kube.calls if not call[1]] == [("patch", False)]


def test_driver_waits_after_real_failed_verification_before_followup(evaluation_store, monkeypatch):
    class Verifier(PlanVerifier):
        def verify_after_plan(self, iid, *, plan_id=None, owner=None):
            self.recovered = bool(self.verified)
            return super().verify_after_plan(iid, plan_id=plan_id, owner=owner)

    clock = PollClock()
    monkeypatch.setattr(evalrun, "time", clock)
    service, kube = plan_service(monkeypatch, Verifier())
    rp.configure(service.cfg)
    iid, pid = seed_pending_plan(service)
    owner = evalrun._driver_owner(evalrun.os.getpid(), iid, OWNER)
    assert service.tick({iid}, owner) == 1
    verification_finished, resume_loop = Event(), Event()
    emit = rp.runlog.emit
    request = rp.request
    followup_requests = []

    def defer_followup(s, inc, **kwargs):
        # Reproduce the legacy gap between recording failure and persisting its
        # follow-up. Verification and failure analysis still use the real service.
        assert kwargs["parent_id"] == pid and inc.id == iid
        followup_requests.append(kwargs)

    def pause_verification(incident_id, kind, msg, data=None, **kwargs):
        if kind == "plan_failed" and data["plan_id"] == pid:
            verification_finished.set()
            assert resume_loop.wait(10)
        return emit(incident_id, kind, msg, data, **kwargs)

    monkeypatch.setattr(rp, "request", defer_followup)
    monkeypatch.setattr(rp.runlog, "emit", pause_verification)
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(service.tick, {iid}, owner)
        try:
            assert verification_finished.wait(5)
            with db.session() as s:
                assert s.get(Incident, iid).status == "awaiting_operator"
                assert s.get(RemediationPlan, pid).status == "unrecovered"
                assert s.scalar(select(RemediationPlan.id).where(RemediationPlan.parent_id == pid)) is None
                assert s.scalar(select(OperatorQuestion.id)) is None

            def finish():
                followup, = followup_requests
                with db.session() as s:
                    request(s, s.get(Incident, iid), **followup)
                resume_loop.set()
                assert worker.result(timeout=5) == 1

            assert_driver_waits(pool, clock, service, iid, finish)
        finally:
            resume_loop.set()
    with db.session() as s:
        followup = s.scalar(select(RemediationPlan).where(RemediationPlan.parent_id == pid))
        assert followup.status == "succeeded" and followup.steps["reverify_of"] == pid
    assert [call for call in kube.calls if not call[1]] == [("patch", False)]
