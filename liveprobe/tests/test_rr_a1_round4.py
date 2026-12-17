import json
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db, remediation_plans as rp, runlog
from app.actions import SafeActionKube, propose_typed
from app.command_api import recover_pending_commands
from app.commands import CommandService
from app.config import AppConfig
from app.evalguard import quarantine_key
from app.models import (Action, AuditLog, CodeActionLink, Incident, OperatorCommand, OperatorQuestion,
                        RemediationPlan, RunControl, RunEvent, Setting, WorkflowRun)
from app.operator_kube import OperatorKube
from test_p15_commands import cm, operation
from test_rr_a1_execution import bind_test_reservation, offline_store, prepared, seed, service_with_kube
from test_typed_actions import Conflict, ExecKube, NS, V1, cfg, json_patch, mk_incident, run
from test_u2_evaluation_remedy import RESOURCES, RUN, SOURCE_FILE, code_candidate, coordinator, local

pytestmark = pytest.mark.autonomy


def block_next_write(iid, reason):
    with db.session() as s:
        incident = s.get(Incident, iid)
        if reason == "skipped_after_deadline":
            incident.evaluation_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
        elif reason == "run_stopping":
            s.add(RunControl(incident_id=iid, state="stopping"))
        elif reason == "evaluation_quarantined":
            s.add(Setting(key=quarantine_key(incident.namespace, incident.workload),
                          value={"namespace": incident.namespace, "workload": incident.workload}))
        else:
            switch = {"plans_disabled": "plans_enabled", "loop_disabled": "self_loop_enabled"}[reason]
            s.add(Setting(key=rp.SETTING, value={switch: False}))


@pytest.mark.parametrize("phase", ["apply", "consumer_restart", "compensation"])
@pytest.mark.parametrize("reason", ["skipped_after_deadline", "run_stopping"])
def test_safe_action_rechecks_control_after_real_ownership_get(offline_store, monkeypatch, phase, reason):
    transport, config = ExecKube(), cfg()
    transport.deployments["inventory"]["spec"]["template"]["metadata"]["annotations"] = {}
    core = SimpleNamespace(
        read_namespaced_config_map=lambda name, ns: transport.get_configmap(ns, name),
        patch_namespaced_config_map=lambda name, ns, ops: transport.patch_configmap_json(ns, name, ops),
    )
    apps = SimpleNamespace(
        patch_namespaced_deployment=lambda name, ns, ops: transport.patch_deployment_json(ns, name, ops),
    )
    kube = SafeActionKube(transport, core, apps, Conflict, cfg=config)
    with db.session() as s:
        inc = mk_incident(s)
        inc.evaluation_run_id = "round-4"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        inc.handoff = {"evaluation_reservation": [
            {"namespace": NS, "kind": "ConfigMap", "name": "inventory-config", "uid": "cm-uid", "fields": ["/data"]},
            {"namespace": NS, "kind": "Deployment", "name": "inventory", "uid": "uid-inventory", "fields": [
                "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt"]},
        ]}
        bind_test_reservation(s, inc)
        iid = inc.id
        s.add(Setting(key=f"incident_policy_mode:{iid}", value={"mode": "auto"}))
        if phase == "consumer_restart":
            action = propose_typed(s, config, kube, inc, "SIMPLE", "configmap_restore", "ConfigMap",
                                   "inventory-config", {"version": V1})
        else:
            action = propose_typed(s, config, kube, inc, "SIMPLE", "rollout_restart", "Deployment", "inventory")
        assert action.status in ("proposed", "pending_approval"), action.reason
        aid = action.id
        if action.status == "pending_approval":
            db.audit(s, "operator", "action_approved", iid, action_id=aid)

    get_deployment = transport.get_deployment
    reads = []
    compensating = False

    def during_verification(*_args, **_kwargs):
        nonlocal compensating
        compensating = True
        return False, {"ready": False}

    def read_deployment(ns, name):
        found = get_deployment(ns, name)
        with db.session() as s:
            executing = s.get(Action, aid).status == "executing"
        in_scope = (compensating if phase == "compensation" else
                    bool(transport.writes) if phase == "consumer_restart" else executing)
        if in_scope:
            reads.append(name)
            if len(reads) == (1 if phase == "compensation" else 2):
                block_next_write(iid, reason)
        return found

    monkeypatch.setattr(transport, "get_deployment", read_deployment)
    if phase == "compensation":
        monkeypatch.setattr("app.actions.verify", during_verification)
    result = run(kube, aid, config)
    assert reads == ["inventory"] * (1 if phase == "compensation" else 2)
    assert result.reason == reason
    kinds = {"apply": [], "consumer_restart": ["ConfigMap"], "compensation": ["Deployment"]}
    assert [write[1] for write in transport.writes] == kinds[phase]
    with db.session() as s:
        stored = s.get(Action, aid)
        assert stored.after_state["skipped"] == reason
        if phase == "apply":
            assert result.status == "denied" and not stored.executed
            assert stored.after_state["write_outcome"] == "not_sent"
        else:
            assert result.status == "indeterminate" and stored.executed
            assert stored.after_state["applied"] == stored.params["applied"]
            proof = "data_sha256" if phase == "consumer_restart" else "restarted_at"
            assert proof in stored.params["applied"]


@pytest.fixture
def operator_transport(monkeypatch):
    from kubernetes import client
    from urllib.parse import parse_qs, urlsplit

    class Transport:
        def __init__(self):
            self.object = cm("first")
            self.object["metadata"]["namespace"] = "dev"
            self.requests = []
            self.after_request = lambda *_args: None

        def request(self, method, url, *, body=None, **_kwargs):
            target = urlsplit(url)
            body = json.loads(body) if body else None
            path = target.path
            discovery = path == "/api/v1"
            dry_run = parse_qs(target.query).get("dryRun") == ["All"] or (isinstance(body, dict) and "dryRun" in body)
            self.requests.append((method, discovery, dry_run))
            if discovery:
                payload = {"kind": "APIResourceList", "groupVersion": "v1", "resources": [
                    {"name": "configmaps", "kind": "ConfigMap", "namespaced": True}]}
            elif method == "GET":
                payload = self.object
            elif method == "DELETE":
                payload = {"kind": "Status", "status": "Success"}
            else:
                assert method == "PATCH"
                payload = json_patch(self.object, body)
                payload["metadata"]["resourceVersion"] = str(int(self.object["metadata"]["resourceVersion"]) + 1)
                if not dry_run:
                    self.object = payload
            self.after_request(method, discovery, dry_run)
            return SimpleNamespace(status=200, data=json.dumps(payload).encode())

    transport = Transport()
    api = client.ApiClient()
    monkeypatch.setattr(api.rest_client, "pool_manager", transport)
    transport.kube = OperatorKube(api)
    yield transport
    api.close()


def with_read_step(svc, pid, callback, monkeypatch):
    step = {"type": "sql_read", "service": "trade-db"}
    private, public = svc.bind_dependency(step, step)
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        plan.steps = {"private": [private], "dependency": [public]}
        plan.plan_sha256 = rp.sha({"command": plan.plan_sha256, "dependency": [public]})
        digest = plan.plan_sha256
    monkeypatch.setattr(svc, "_dependency", lambda _: SimpleNamespace(execute=callback))
    return digest


def database_cfg():
    return AppConfig(autonomy={"dependency_services": [
        {"name": "trade-db", "namespace": "liveprobe-data", "pod_selector": {"app": "trade-db"}},
    ]})


@pytest.mark.parametrize("phase", ["apply", "rollback"])
@pytest.mark.parametrize("reason", ["run_stopping", "plans_disabled", "loop_disabled", "safe_mode", "evaluation_quarantined"])
def test_operator_rechecks_full_guard_after_discovery(offline_store, monkeypatch, operator_transport, phase, reason):
    transport = operator_transport
    seed()
    config = database_cfg()
    commands = CommandService(config, None, transport.kube)
    svc = rp.PlanService(config, None, commands, None)
    pid, cid, digest, _ = prepared(svc)
    if phase == "rollback":
        digest = with_read_step(svc, pid, lambda _: {"outcome": "not_sent", "error": "read_failed"}, monkeypatch)
    if reason == "loop_disabled":
        with db.session() as s:
            s.get(RemediationPlan, pid).origin = "loop"
    assert svc.approve(pid, digest, "operator")["status"] == "approved"
    transport.requests.clear()
    discovery_pending = False

    def change_policy(method, discovery, dry_run):
        nonlocal discovery_pending
        if method == "PATCH" and dry_run and (phase == "apply" or transport.object["data"]["mode"] == "new"):
            transport.kube.dynamic.resources.cache.clear()
            discovery_pending = True
        elif discovery and discovery_pending:
            discovery_pending = False
            if reason == "safe_mode":
                monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "1")
            else:
                block_next_write(1, reason)

    monkeypatch.setattr(transport, "after_request", change_policy)
    svc.run(pid)
    assert transport.requests[-1] == ("GET", True, False)
    actual_writes = [r for r in transport.requests if r[0] == "PATCH" and not r[2]]
    assert len(actual_writes) == (1 if phase == "rollback" else 0)
    command = commands.get(cid)
    assert command["status"] == "failed" and command["error"] == reason
    receipt = command["result" if phase == "apply" else "rollback"]
    assert receipt["inflight"] is None
    assert receipt["failure"]["outcome"] == "not_sent"
    assert receipt["failure"]["op_index"] == 0
    if phase == "rollback":
        assert rp.listing(1)["questions"][0]["reason_code"] == "rollback_incomplete"
        assert command["result"]["operations"][0]["verified"]
        assert not receipt["results"]
    else:
        assert not receipt["operations"]


@pytest.mark.parametrize("expiry", ["before_delete", "confirming_delete"])
def test_operator_distinguishes_refused_delete_from_interrupted_confirmation(
        offline_store, monkeypatch, operator_transport, expiry):
    transport = operator_transport
    seed(evaluation_id="round-4", handoff={"evaluation_reservation": [
        {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1",
         "fields": ["/apiVersion", "/kind", "/metadata", "/data"]},
    ]})
    config = AppConfig()
    commands = CommandService(config, None, transport.kube)
    command = commands.create(1, "planned deletion", actor="liveprobe-ai")
    cid = command["id"]
    command = commands.plan_given(cid, {"summary_ko": "시험", "operations": [
        operation("delete", namespace="dev", name="first"),
    ]})
    assert command["status"] == "awaiting_confirmation"
    svc = rp.PlanService(config, None, commands, None)
    owner = "eval:round-4:driver"
    with db.session() as s:
        inc = s.get(Incident, 1)
        plan = rp.request(s, inc, reason="test", origin="engine")
        plan.status, plan.command_id, plan.plan_sha256 = "awaiting_approval", cid, command["plan_sha256"]
        svc._set_claim(plan, owner)
        token = svc._driver.set(owner)
        try:
            assert svc.approve_prepared(s, inc, plan) and plan.status == "approved"
        finally:
            svc._driver.reset(token)
        pid = plan.id
    transport.requests.clear()
    monkeypatch.setattr("app.operator_kube.DELETE_POLL_S", 0)

    def expire(method, discovery, dry_run):
        if expiry == "before_delete" and method == "DELETE" and dry_run:
            transport.kube.dynamic.resources.cache.clear()
        if (expiry == "before_delete" and discovery or
                expiry == "confirming_delete" and method == "GET" and ("DELETE", False, False) in transport.requests):
            block_next_write(1, "skipped_after_deadline")

    monkeypatch.setattr(transport, "after_request", expire)
    svc.run(pid, owner)
    receipt = commands.get(cid)["result"]
    assert receipt["operations"] == [] and receipt["failure"]["code"] == "skipped_after_deadline"
    if expiry == "before_delete":
        assert transport.requests[-1] == ("GET", True, False)
        assert ("DELETE", False, False) not in transport.requests
        assert receipt["inflight"] is None and receipt["failure"]["outcome"] == "not_sent"
    else:
        assert transport.requests[-2:] == [("DELETE", False, False), ("GET", False, False)]
        assert receipt["inflight"] == 0 and receipt["failure"].get("outcome") != "not_sent"
        assert rp.listing(1)["questions"][0]["reason_code"] == "rollback_incomplete"


@pytest.fixture
def stale_rollback_plan(offline_store, monkeypatch):
    seed(1)
    svc, kube = service_with_kube("first", "second", "unrelated")
    svc.cfg = database_cfg()
    pid, cid, _, _ = prepared(svc, names=("first", "second"))

    def failed_read(_step):
        target = kube.objects[("v1", "ConfigMap", "dev", "second")]
        target["metadata"]["resourceVersion"] = "91"
        target["data"]["external"] = "concurrent edit"
        return {"outcome": "not_sent", "error": "read_failed"}

    digest = with_read_step(svc, pid, failed_read, monkeypatch)
    assert svc.approve(pid, digest, "operator")["status"] == "approved"
    return svc, kube, pid, cid


@pytest.mark.parametrize("phase", ["approve", "execute"])
@pytest.mark.parametrize("name", ["first", "second", "unrelated"])
def test_stale_rollback_blocks_only_applied_targets_across_incidents(stale_rollback_plan, phase, name):
    svc, kube, pid, cid = stale_rollback_plan
    seed(2)
    later, later_cid, later_digest, _ = prepared(svc, iid=2, names=(name,))
    if phase == "execute":
        assert svc.approve(later, later_digest, "operator")["status"] == "approved"
    kube.calls.clear()
    svc.run(pid)
    earlier = svc.commands.get(cid)
    assert earlier["status"] == "succeeded"
    assert all(r["verified"] for r in earlier["result"]["operations"])
    assert earlier["rollback"].get("inflight") is None
    assert [c for c in kube.calls if not c[1]] == [("patch", False)] * 2
    assert [q["reason_code"] for q in rp.listing(1)["questions"]] == ["rollback_incomplete"]
    kube.calls.clear()
    if phase == "approve":
        actual = svc.approve(later, later_digest, "operator")["status"]
        assert actual == ("approved" if name == "unrelated" else "question")
    svc.run(later)
    if name == "unrelated":
        assert svc.commands.get(later_cid)["status"] == "succeeded"
        assert [c for c in kube.calls if not c[1]] == [("patch", False)]
    else:
        assert kube.calls == []
        assert svc.commands.get(later_cid)["status"] == "cancelled"
        assert [q["reason_code"] for q in rp.listing(2)["questions"]] == ["target_unsettled_elsewhere"]


def test_stale_rollback_card_marks_each_unrestored_step_from_command_receipts(stale_rollback_plan):
    svc, _, pid, _ = stale_rollback_plan
    svc.run(pid)
    plan, = rp.listing(1)["plans"]
    inverse = plan["result"]["rollback"]["kubernetes"]
    assert inverse["failure"] == {"op_index": 1, "code": "stale_rollback", "outcome": "not_sent"}
    assert inverse["operations"] == [
        {"op_index": i, "ok": False, "status": "requires_review"} for i in (0, 1)
    ]

    dashboard = Path(__file__).resolve().parents[2] / "dashboard"
    node = shutil.which("node")
    if not node or not (dashboard / "node_modules" / "typescript").is_dir():
        pytest.skip("dashboard Node dependencies unavailable for rendering the backend receipt")
    render = r"""
        import assert from 'node:assert/strict';
        import { readFileSync } from 'node:fs';
        import { createRequire } from 'node:module';
        import { runInNewContext } from 'node:vm';
        import { createElement } from 'react';
        import { renderToStaticMarkup } from 'react-dom/server';
        import ts from 'typescript';
        const plan = JSON.parse(readFileSync(0, 'utf8'));
        const source = readFileSync('src/PlanCards.tsx', 'utf8');
        const { outputText } = ts.transpileModule(source, {
          compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS },
        });
        const exports = {};
        const require = createRequire(import.meta.url);
        runInNewContext(outputText, { exports, require: id => id.startsWith('.') ? {} : require(id) });
        const markup = renderToStaticMarkup(createElement(exports.PlanSteps, { plan }));
        const [first, second] = [...markup.matchAll(/<li>(.*?)<\/li>/gs)].map(match => match[1])
          .filter(line => line.includes('class="step-progress"'));
        assert.match(first, /patch ConfigMap dev\/first.*되돌리기 확인 필요<\/span>/s);
        assert.doesNotMatch(first, /stale_rollback/);
        assert.match(second, /patch ConfigMap dev\/second.*되돌리기 확인 필요 \(stale_rollback\)/s);
    """
    result = subprocess.run([node, "--input-type=module", "-e", render], input=json.dumps(plan), text=True,
                            capture_output=True, cwd=dashboard, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("conflict", ["code_action_owns_target", "code_action_target_busy"])
def test_code_action_execution_refusal_cancels_unclaimed_child_with_failed_parent(offline_store, monkeypatch, conflict):
    from app import evalrun, unified
    from app.plan_api import plan_router, require_user
    from evaluation.compound import operator_policy

    seed(evaluation_id="round-4", handoff={"evaluation_reservation": [
        {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1", "fields": ["/data/mode"]},
    ]})
    svc, kube = service_with_kube("first")
    pid, cid, _, _ = prepared(svc)
    owner = evalrun._driver_owner(evalrun.os.getpid(), 1, "round-4")
    with db.session() as s:
        inc, plan = svc._lock_plan(s, pid)
        svc._set_claim(plan, owner)
        token = svc._driver.set(owner)
        try:
            assert svc.approve_prepared(s, inc, plan)
        finally:
            svc._driver.reset(token)
    seed(2)
    with db.session() as s:
        s.get(Incident, 2).workload = "inventory-1"
        s.add(CodeActionLink(action_id="link-1", incident_id=2, application_id="app-1",
                             request_sha256="b" * 64, request={}, created_by="operator"))

    # SQLite omits advisory locking. Simulate the failed try-lock while keeping persisted ownership real.
    target_lock = unified.target_lock
    held = True

    def lock(s, namespace, workload, *, wait=True):
        if held and not wait and conflict == "code_action_target_busy":
            unified.reject(conflict)
        return target_lock(s, namespace, workload, wait=wait)

    monkeypatch.setattr(unified, "target_lock", lock)
    monkeypatch.setattr(svc, "_fresh_evidence", lambda _: {"collection_errors": [], "state": "observed"})
    monkeypatch.setattr(svc, "_analyse_failure", lambda *_args: "소유권을 확인했습니다.")
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: svc)
    started = clock = time.time()

    def advance_clock(seconds):
        nonlocal clock
        clock += seconds
        assert 0 < seconds and clock < started + 30, "driver did not reach a stable state"

    monkeypatch.setattr(evalrun, "time", SimpleNamespace(time=lambda: clock, sleep=advance_clock))
    kube.calls.clear()
    assert evalrun.drive_approvals(svc.cfg, None, svc.engine, 1) == {"state": "awaiting_answer", "settled": True}
    assert kube.calls == []
    listing = rp.listing(1)
    failed, = listing["plans"]
    assert failed["status"] == "failed" and failed["failure"]["code"] == "code_action_owns_target"
    question, = listing["questions"]
    assert (question["status"], question["reason_code"]) == ("open", conflict)
    assert question["can_reinvestigate"] and not question["can_supplement"]
    choice = operator_policy.choose_action(listing["questions"], listing["plans"])
    assert choice["question_id"] == question["id"] and choice.get("hint_key")
    child = svc.commands.get(cid)
    assert child["status"] == "cancelled" and child["result"] is None
    assert failed["result"]["execution"]["kubernetes"]["status"] == "cancelled"
    svc.recover_after_restart({1}, owner)
    recover_pending_commands()
    assert kube.calls == []
    with db.session() as s:
        assert s.get(Incident, 1).status == "awaiting_operator"
        assert s.get(RemediationPlan, pid).claimed_by is None
        assert list(s.scalars(select(OperatorCommand.id).where(OperatorCommand.status == "executing"))) == []

    app = FastAPI()
    app.include_router(plan_router({"plans": svc}))
    app.dependency_overrides[require_user] = lambda: "evaluation-operator"
    retry = {**choice, "kind": "reinvestigate"}
    with TestClient(app) as client:
        def request(path, body):
            return client.post(path, json=body)

        blocked = operator_policy._dispatch(request, 1, 1, retry)
        assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == conflict
        assert rp.listing(1)["questions"][0]["status"] == "open"
        assert kube.calls == []
        with db.session() as s:
            assert s.scalar(select(WorkflowRun.id).where(WorkflowRun.status == "running")) is None
            s.get(CodeActionLink, "link-1").state = "intake_rejected"
        held = False
        accepted = operator_policy._dispatch(request, 1, 1, retry).raise_for_status().json()
        assert accepted["status"] == "reinvestigating"
        repeated = operator_policy._dispatch(request, 1, 1, retry).raise_for_status().json()
        assert repeated == {**accepted, "status": "running"}
        with db.session() as s:
            active_run, = s.scalars(select(WorkflowRun).where(WorkflowRun.status == "running"))
            assert active_run.id == accepted["run_id"]

    dispatched = []

    def reinvestigate(iid, trigger, request_id):
        dispatched.append((iid, trigger, request_id))
        with db.session() as s:
            run = s.get(WorkflowRun, accepted["run_id"])
            assert run.phase == "reinvestigation_claimed"
            assert run.snapshot["question_id"] == question["id"]
            run.status, run.phase = "succeeded", "verified"
            s.get(OperatorQuestion, question["id"]).status = "answered"
            s.get(Incident, iid).status = "resolved"

    def dispatch(_key, task, *args):
        task(*args)
        return True

    monkeypatch.setattr(svc, "_dispatch_background", dispatch)
    svc.engine.reinvestigate = reinvestigate
    assert evalrun.drive_approvals(svc.cfg, None, svc.engine, 1) == {"state": "final", "settled": True}
    assert dispatched == [(1, "operator", "evaluation-operator-1")]
    assert kube.calls == [] and svc.commands.get(cid)["status"] == "cancelled"


@pytest.mark.parametrize(("lane", "pin", "refusal"), [
    ("ordinary", True, None),
    ("ordinary", False, "code_evidence_not_pinned_to_running_image"),
    ("reserved", True, None), ("stop_reply", True, None), ("late_error", True, None),
    ("reserved", False, "code_evidence_not_pinned_to_running_image"),
    ("missing_lease", True, "write_authority_unavailable"),
], ids=["ordinary", "ordinary-other-digest", "evaluation", "reply-after-stop", "exception-after-deadline", "evaluation-other-digest", "evaluation-missing-lease"])
def test_policy_code_fix_answer_queues_application_request(local, monkeypatch, lane, pin, refusal, tmp_path):
    from app.application.storage import Incident as ApplicationIncident, Job
    from app.evalrun import QUARANTINE_PREFIX
    from app.evaluation_application import application_authority
    from app.plan_api import plan_router, require_user
    from evaluation.compound import operator_policy

    interruption = lane if lane in ("stop_reply", "late_error") else None
    if interruption:
        lane = "reserved"
    control, kube = local
    unified = coordinator(control, monkeypatch)
    iid, pid = code_candidate(local, verdict=None, pin=pin)
    with db.session() as s:
        inc, plan = s.get(Incident, iid), s.get(RemediationPlan, pid)
        inc.status, plan.status = "awaiting_operator", "question"
        if lane != "ordinary":
            deadline = datetime.now(timezone.utc) + timedelta(minutes=2)
            inc.fingerprint = "eval/synthetic"
            inc.evaluation_run_id, inc.evaluation_deadline = RUN, deadline
            inc.handoff = {**inc.handoff, "evaluation_reservation": RESOURCES}
            s.add(RunControl(incident_id=iid, state="running"))
            if lane == "reserved":
                bind_test_reservation(s, inc)
                lease = s.get(Setting, QUARANTINE_PREFIX + RUN)
                lease.value = {**lease.value, "until": deadline.isoformat()}
        question = OperatorQuestion(incident_id=iid, plan_id=pid, status="open",
                                    reason_code="suspected_code_defect", question_ko="Code candidate")
        s.add(question)
        s.flush()
        qid = question.id

    app = FastAPI()
    app.include_router(plan_router({"plans": rp.PlanService(AppConfig(), None, None, None)}))
    app.dependency_overrides[require_user] = lambda: "evaluation-operator"
    with TestClient(app) as client:
        listing = client.get(f"/api/incidents/{iid}/plans").raise_for_status().json()
        choice = operator_policy.choose_action(listing["questions"], listing["plans"])
        assert choice["kind"] == "approve_code_fix" and choice["question_id"] == qid
        reply = operator_policy._dispatch(
            lambda path, body: client.post(path, json=body).raise_for_status().json(), iid, 1, choice)
    assert reply["status"] == "answered" and reply["plan_id"] is None
    with db.session() as s, control.store.read() as app_session:
        question = s.get(OperatorQuestion, qid)
        assert (question.status, question.answer) == ("answered", operator_policy.CODE_FIX_ANSWER)
        links = list(s.scalars(select(CodeActionLink)))
        applications = list(app_session.scalars(select(ApplicationIncident)))
        jobs = list(app_session.scalars(select(Job)))
        if refusal:
            assert reply["code_action_refusal"] == refusal
            assert not links and not applications and not jobs
            return

        assert reply.get("code_action_requested") is True
        link, = links
        application, = applications
        job, = jobs
        assert (link.incident_id, link.state, link.created_by) == (iid, "linked", "evaluation-operator")
        assert link.request["source_image"] == kube.old and SOURCE_FILE in link.request["reason"]
        data = application.document["data"]
        assert data["unified_origin"]["action_id"] == link.action_id
        assert data["unified_origin"]["request_sha256"] == link.request_sha256
        assert data["expected_source_image"] == kube.old
        assert bool(data.get("evaluation_origin")) == (lane == "reserved")
        assert (application.id, application.state) == (link.application_id, "collecting")
        assert (job.incident_id, job.kind, job.status) == (application.id, "collect", "queued")
        collect_id = job.id
        if lane == "reserved":
            authority = application_authority(application.document, application.id, session=s)
            assert authority["owner"] == RUN and authority["mutable_resources"] == RESOURCES
            assert authority["application_write_deadline"] == deadline.timestamp()
    if lane == "reserved":
        _verify_answered_code_action(control, kube, unified, iid, link, collect_id, tmp_path, monkeypatch, interruption)


def _verify_answered_code_action(control, kube, unified, iid, link, collect_id, tmp_path, monkeypatch, interruption):
    from fastapi import HTTPException

    from app.application.contracts import Claim, Heartbeat, Report
    from app.application.eval_snapshot import read_incident as read_application
    from app.application.worker import AnalysisWorker
    from app.evaluation_application import OWNER_FIELDS
    from app.evalrun import QUARANTINE_PREFIX
    from app.llm.codex_cli import LLMResult, Usage
    from app.redact import redact_obj
    from app.unified import sha, text_sha
    from evaluation.compound import product_snapshot, receipts
    from liveprobe.application_runner.deploy import MARKERS, summarize
    from test_u2_evaluation_remedy import ACTOR, IMAGE_FIELD, WORKLOAD, claim, lease_message, report, runner_deployer

    app_id = link.application_id

    def cluster_job(kind):
        job = claim(control, kind)
        assert job["incident_id"] == app_id
        return job

    source_actor = {**ACTOR, "runner_role": "source"}

    def source_job(kind):
        job = control.claim(Claim(worker_id="fake-source", capabilities=[kind], evaluation_dispatch_fence=True),
                            source_actor)["job"]
        assert job and job["incident_id"] == app_id
        return job

    def report_source(job, result):
        return control.report(job["id"], Report(**lease_message(job), result=result), source_actor)

    collect = cluster_job("collect")
    assert collect["id"] == collect_id
    target = summarize(kube.doc, "dev", WORKLOAD, kube.registry)
    observed = {"id": "E1-catalog", "service": WORKLOAD, "environment": "dev",
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "source": "pod_log", "quality": "observed",
                "text": (f'Calculation failed on empty input\n  File "{SOURCE_FILE}", line 2, in calculate\n'
                         'ZeroDivisionError: division by zero')}
    assert report(control, collect, {"ok": True, "target": target, "evidence": [observed],
                                    "logs": [observed], "observed_at": observed["observed_at"]})["state"] == "source_pinning"
    source = source_job("source")
    assert source["payload"]["target"]["image"] == kube.old
    body = "def calculate():\n    return 1 / 0\n"
    source_snapshot = {"base_commit": "a" * 40, "base_image": kube.old, "files": {SOURCE_FILE: body},
                       "file_sha256": {SOURCE_FILE: text_sha(body)}, "profile_id": source["payload"]["profile_id"],
                       "affected_services": [WORKLOAD], "provenance_verified": True}
    source_snapshot["id"] = sha(source_snapshot)
    assert report_source(source, {"ok": True, "source_snapshot": source_snapshot})["state"] == "analysis_queued"

    test_file = "tests/test_calculation.py"
    regression = f"{test_file}::test_empty_returns_zero"
    diff = (f"--- a/{SOURCE_FILE}\n+++ b/{SOURCE_FILE}\n@@ -1,2 +1,2 @@\n"
            " def calculate():\n-    return 1 / 0\n+    return 0\n"
            f"--- /dev/null\n+++ b/{test_file}\n@@ -0,0 +1,4 @@\n"
            "+from src.calculation import calculate\n+\n"
            "+def test_empty_returns_zero():\n+    assert calculate() == 0\n")
    citations = [{"ref": observed["id"], "quote": observed["text"]},
                 {"ref": f"source:{SOURCE_FILE}", "quote": "return 1 / 0"}]
    reviewed = {"summary_ko": "Calculation fails", "confidence": 0.99, "unresolved": [], "citations": citations}
    outputs = {"classifier": {"level": 1, "risk": "low", "reason_ko": "Calculation fails",
                              "confidence": 0.99, "citations": citations},
               "analyst": {**reviewed, "fixable": True}, "verifier": {**reviewed, "accepted": True},
               "specialist": {**reviewed, "fixable": True}, "critic": {**reviewed, "accepted": True},
               "patch": {"source_snapshot_id": source_snapshot["id"], "diff": diff, "summary_ko": "Handle empty input",
                         "risk_ko": "Run regression", "tests_added": [regression], "code_refs": [SOURCE_FILE]}}

    def complete(role, prompt, schema, model, effort, timeout):
        if interruption == "stop_reply":
            from app.evalrun import _stop_evaluation
            assert _stop_evaluation(iid)
        if interruption == "late_error":
            until = control.detail(app_id)["data"]["evaluation_analysis_db_until"]
            monkeypatch.setattr(control.store, "database_time", lambda _: until + 1)
            raise ConnectionError("model disconnected")
        data = outputs[role]
        return LLMResult(text=json.dumps(data), data=data, usage=Usage(input_tokens=10, output_tokens=10),
                         provider="fake", model=model, effort=effort)

    unified.sync_one(iid)
    core_reads = []

    def isolated_core_session():
        core_reads.append(True)
        raise ConnectionError("isolated worker has no Core database")

    with monkeypatch.context() as isolated:
        isolated.setattr("app.evaluation_application.core_session", isolated_core_session)
        worker = AnalysisWorker(control, provider=SimpleNamespace(name="fake", complete=complete))
        from unittest.mock import Mock
        worker._call_once = Mock(wraps=worker._call_once)
        ran = worker.run_once()
        result = control.detail(app_id)
        assert ran, (result["state"], result.get("error"))
        assert not core_reads
        if interruption:
            from app.application.worker import AnalysisBlocked
            from app.application.storage import Job
            assert result["error"]["code"] == "evaluation_stopped"
            assert not result["data"].get("analysis", {}).get("roles")
            with control.store.read() as session:
                assert not list(session.scalars(select(Job).where(Job.status == "queued")))
            args = list(worker._call_once.call_args.args)
            args[2] = "analyst"
            with pytest.raises(AnalysisBlocked, match="evaluation_stopped"):
                worker._call_once(*args)
            return
    detail = control.detail(app_id)
    assert detail["state"] == "test_build_queued", detail.get("error")
    build = source_job("test_build")
    assert build["payload"]["patch"]["diff"] == diff
    tests = {"before_failed": True, "after_passed": True, "regression_executed": True,
             "total": 1, "failed": 0, "report_sha256": "0" * 64, "executed_tests": [
                 {"id": regression, "file": test_file, "phase": "before", "status": "failed"},
                 {"id": regression, "file": test_file, "phase": "after", "status": "passed"}]}
    artifact = {"image": kube.new, "source_snapshot_id": source_snapshot["id"], "diff_sha256": text_sha(diff),
                "source_tree_sha256": "2" * 64, "build_receipt_sha256": "3" * 64}
    assert report_source(build, {"ok": True, "tests": tests, "artifact": artifact})["state"] == "dev_targets_collecting"
    release_target = cluster_job("collect")
    assert release_target["payload"]["purpose"] == "release_target"
    assert report(control, release_target, {"ok": True, "target": target})["state"] == "dev_deploy_queued"

    # The snapshot transport is local, but both product sides read their real stores.
    monkeypatch.setattr(db, "init_db", lambda _url: db.engine())
    product = SimpleNamespace(probe=lambda _script, incident_id: redact_obj(product_snapshot.read_incident(incident_id)),
                              application_snapshot=lambda app_id: redact_obj(read_application(app_id, store=control.store)))
    deploy = cluster_job("deploy")
    assert receipts.product_receipts(product_snapshot.snapshot(product, iid)) == ()
    write_target = {"namespace": "dev", "name": WORKLOAD, "uid": target["uid"], "image_field": IMAGE_FIELD,
                    "fields": [IMAGE_FIELD, *sorted(OWNER_FIELDS)]}

    def heartbeat(target):
        return control.heartbeat(deploy["id"], Heartbeat(**lease_message(deploy), write_target=target), ACTOR)

    for invalid in ({"uid": "replacement-uid"}, {"fields": [IMAGE_FIELD, "/spec/replicas"]}):
        with pytest.raises(HTTPException, match="evaluation_write_refused"):
            heartbeat({**write_target, **invalid})
    with monkeypatch.context() as denied:
        denied.setenv("LIVEPROBE_SAFE_MODE", "true")
        with pytest.raises(HTTPException, match="evaluation_write_refused"):
            heartbeat(write_target)
    with db.session() as s:
        incident = s.get(Incident, iid)
        deadline = incident.evaluation_deadline
        lease = s.get(Setting, QUARANTINE_PREFIX + RUN)
        admitted = lease.value["mutable_resources"]
    for change in ({"uid": "replacement-uid"}, {"fields": ["/spec/replicas"]}):
        with db.session() as s:
            lease = s.get(Setting, QUARANTINE_PREFIX + RUN)
            lease.value = {**lease.value, "mutable_resources": [{**admitted[0], **change}]}
        with pytest.raises(HTTPException, match="evaluation_write_refused"):
            heartbeat(write_target)
    with db.session() as s:
        lease = s.get(Setting, QUARANTINE_PREFIX + RUN)
        lease.value = {**lease.value, "mutable_resources": admitted}
        s.get(RunControl, iid).state = "stopping"
    with pytest.raises(HTTPException, match="evaluation_write_refused"):
        heartbeat(write_target)
    with db.session() as s:
        s.get(RunControl, iid).state = "running"
    block_next_write(iid, "skipped_after_deadline")
    try:
        refused = runner_deployer(control, kube, tmp_path / "expired", deploy).deploy(deploy["payload"], deploy["fencing_token"])
        assert refused["write_outcome"] == "not_written"
        assert not kube.patches and receipts.product_receipts(product_snapshot.snapshot(product, iid)) == ()
    finally:
        with db.session() as s:
            s.get(Incident, iid).evaluation_deadline = deadline

    runner = runner_deployer(control, kube, tmp_path / "runner", deploy)
    deployed = runner.deploy(deploy["payload"], deploy["fencing_token"])
    assert deployed["write_outcome"] == "written"
    assert all(key in kube.doc["metadata"]["annotations"] for key in MARKERS)
    assert receipts.product_receipts(product_snapshot.snapshot(product, iid)) == ()
    deploy_report = report(control, deploy, deployed)
    assert deploy_report["state"] == "dev_verifying"
    verify = cluster_job("verify")
    verification = runner_deployer(control, kube, tmp_path / "runner", verify).verify(verify["payload"])
    assert verification[0]["business"]["status_code"] == 200
    assert report(control, verify, {"ok": True, "write_outcome": "not_written", "verification": verification})[
        "state"] == "dev_infra_pending"
    assert len(kube.patches) == 2
    assert {"op": "test", "path": "/metadata/uid", "value": target["uid"]} in kube.patches[0]
    assert {"op": "replace", "path": IMAGE_FIELD, "value": kube.new} in kube.patches[0]
    assert {op["path"] for op in kube.patches[1] if op["op"] != "test"} == OWNER_FIELDS
    assert not any(key in kube.doc["metadata"]["annotations"] for key in MARKERS)
    unified.advance_pending_mixed()
    unified.sync_one(iid)
    with db.session() as s:
        current = s.get(CodeActionLink, link.action_id)
        assert (current.application_id, current.application_state, current.request_sha256) == (
            app_id, "completed", link.request_sha256)
        lease = s.get(Setting, QUARANTINE_PREFIX + RUN)
        assert lease.value["application_dispatch"] is None
    snapshot = product_snapshot.snapshot(product, iid)
    assert snapshot["application_link"] == {"id": app_id, "state": "linked"}
    verify_row = next(row for row in snapshot["application_jobs"] if row["id"] == verify["id"])
    assert verify_row["status"] == "completed"
    receipt, = receipts.product_receipts(snapshot)
    assert receipt == {"id": f"application:{deploy['id']}:0", "kind": "code", "job_id": deploy["id"],
                       "at": deploy_report["accepted_at"],
                       "resource": {k: RESOURCES[0][k] for k in ("kind", "namespace", "name", "uid")},
                       "container": WORKLOAD, "image": kube.new, "image_digest": kube.new.split("@")[1],
                       "diff": diff, "patch_sha256": text_sha(diff), "source_digest": artifact["source_tree_sha256"]}


def test_startup_cancels_legacy_unclaimed_children_of_ended_plans_in_owner_scope(offline_store):
    seed(1)
    seed(2, evaluation_id="round-4")
    svc, kube = service_with_kube("first")
    for iid in (1, 2):
        pid, cid, _, _ = prepared(svc, iid=iid)
        with db.session() as s:
            s.get(RemediationPlan, pid).status = "failed"
            s.get(OperatorCommand, cid).status = "executing"
    kube.calls.clear()
    svc.recover_after_restart()
    recover_pending_commands()
    with db.session() as s:
        assert list(s.execute(select(OperatorCommand.incident_id, OperatorCommand.status)
                              .order_by(OperatorCommand.incident_id))) == [(1, "cancelled"), (2, "executing")]
    svc.recover_after_restart({2}, "eval:round-4:driver")
    with db.session() as s:
        assert list(s.scalars(select(OperatorCommand.id).where(OperatorCommand.status == "executing"))) == []
    assert kube.calls == []


@pytest.mark.parametrize("lane", ["operator", "evaluation-auto"])
def test_plan_approval_event_commits_with_claim_and_audit_once(offline_store, monkeypatch, lane):
    evaluation_id = "round-4" if lane == "evaluation-auto" else None
    seed(evaluation_id=evaluation_id, handoff={"evaluation_reservation": [
        {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1", "fields": ["/data/mode"]},
    ]})
    svc, _ = service_with_kube("first")
    pid, cid, digest, _ = prepared(svc)
    prior = runlog.emit(1, "note", "previous event")

    class AbortApproval(Exception):
        pass

    confirm = svc._confirm_approval

    def abort(s, *args, **kwargs):
        confirm(s, *args, **kwargs)
        assert s.get(OperatorCommand, cid).status == "executing"
        assert s.scalar(select(AuditLog).where(AuditLog.event == "remediation_plan_approved"))
        assert s.scalar(select(RunEvent).where(RunEvent.kind == "plan_approved"))
        raise AbortApproval

    def approve():
        if not evaluation_id:
            return svc.approve(pid, digest, lane)["status"]
        owner = "eval:round-4:driver"
        with db.session() as s:
            inc, plan = svc._lock_plan(s, pid)
            if not plan.claimed_by:
                svc._set_claim(plan, owner)
            token = svc._driver.set(owner)
            try:
                assert svc.approve_prepared(s, inc, plan)
                return plan.status
            finally:
                svc._driver.reset(token)

    with monkeypatch.context() as scoped:
        scoped.setattr(svc, "_confirm_approval", abort)
        with pytest.raises(AbortApproval):
            approve()
    assert svc.commands.get(cid)["status"] == "awaiting_confirmation"
    assert rp.listing(1)["plans"][0]["status"] == "awaiting_approval"
    assert runlog.events_since(1, since=prior) == []
    with db.session() as s:
        assert s.scalar(select(AuditLog).where(AuditLog.event == "remediation_plan_approved")) is None

    assert approve() == "approved"
    assert approve() == "approved"
    assert svc.approve(pid, digest, lane)["status"] == "approved"
    event, = runlog.events_since(1, since=prior)
    assert (event["seq"], event["kind"], event["detail"]) == (
        prior + 1, "plan_approved", {"plan_id": pid, "actor": lane, "auto": bool(evaluation_id)},
    )
