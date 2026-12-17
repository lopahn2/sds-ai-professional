from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from io import StringIO
from queue import Empty, Queue
import sys
from threading import Event
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from app import db, evalguard, evalrun, remediation_plans as rp
from app.commands import CommandError
from app.config import AppConfig, Settings
from app.models import AuditLog, Incident, OperatorCommand, OperatorQuestion, RemediationPlan, RunControl, Setting, WorkflowRun
from evaluation.compound import liveprobe_arm
from evaluation.harness import fence
from test_p15_commands import operation
from test_remediation_plans import Planner, output
from test_rr_a1_execution import offline_store, prepared, seed, service_with_kube
from test_rr_g_evalrun import ARM, OWNER, Clock, SettlingPlanVerifier, evaluation_store, local_store, settle_unlinked
from test_rr_g_round3_evalrun import install_engine, plan_service, run_case
from test_rr_g_round4_evalrun import RESOURCE, compound_images_file


pytestmark = pytest.mark.autonomy
WORKLOADS = ["dev/inventory"]
RESOURCES = [RESOURCE]
PROOF = {"kind": "recovered_after_approval", "verified": True, "approval_requested": True}


@pytest.mark.parametrize("first", ["command", "reservation"])
def test_command_claim_hook_and_reservation_share_postgres_target_lock(db_url, monkeypatch, first):
    service, kube = service_with_kube("first")
    commands = service.commands
    seed(status="open")  # The command's incident is on a different workload.
    ready, commit, reservation_checked = Event(), Event(), Event()
    attempts = Queue()
    lock = evalguard.lock_incident_fingerprint
    key = "evaluation-object:dev/ConfigMap/first"

    seen = set()

    def watch_lock(s, fingerprint):
        if fingerprint == key:
            pid = s.scalar(text("SELECT pg_backend_pid()"))
            if pid not in seen:
                seen.add(pid)
                attempts.put(pid)
        return lock(s, fingerprint)

    monkeypatch.setattr(evalguard, "lock_incident_fingerprint", watch_lock)
    start_row = commands._start_row
    overlap = evalrun._inflight_targets_overlap

    def pause():
        ready.set()
        assert commit.wait(10)

    def hold_command_claim(s, cid):
        row = start_row(s, cid)
        if first == "command" and row.status == "awaiting_confirmation":
            pause()
        return row

    monkeypatch.setattr(commands, "_start_row", hold_command_claim)
    if first == "command":
        mutate = kube.mutate

        def wait_to_finish_send(op, before, after, *, dry_run=False):
            if not dry_run:
                assert reservation_checked.wait(5)
            return mutate(op, before, after, dry_run=dry_run)

        monkeypatch.setattr(kube, "mutate", wait_to_finish_send)
    else:
        def pause_reservation(*args):
            result = overlap(*args)
            assert result is False
            pause()  # Run the real command after the reservation's final overlap check.
            return result

        monkeypatch.setattr(evalrun, "_inflight_targets_overlap", pause_reservation)

    def claim_and_execute():
        created = commands.create(1, "synthetic patch", actor="operator")
        planned = commands.plan_given(created["id"], {"summary_ko": "테스트 계획", "operations": [
            operation(namespace="dev", name="first")]})
        assert planned["status"] == "awaiting_confirmation", planned["error"]
        try:
            confirmed = commands.confirm(planned["id"], planned["plan_sha256"])
            assert confirmed["status"] == "executing"
            return commands.execute(confirmed["id"])
        except CommandError as exc:
            assert exc.code == "evaluation_quarantined"
            return {"error": exc.code}

    def reserve():
        evalrun.reserve_case(service.cfg, OWNER, WORKLOADS, RESOURCES, 120)

    def backend():
        try:
            return attempts.get(timeout=3)
        except Empty:
            pytest.fail("command claim and reservation must reach the same target advisory lock")

    with ThreadPoolExecutor(max_workers=2) as pool:
        paths = {"command": claim_and_execute, "reservation": reserve}
        initial = pool.submit(paths.pop(first))
        try:
            assert ready.wait(5)
            holder = backend()
            later = pool.submit(next(iter(paths.values())))
            waiting = backend()
            with db.engine().connect() as conn:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if holder in conn.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiting}):
                        break
                    if later.done():
                        pytest.fail("the competing claim crossed the target lock before commit")
                    time.sleep(0.01)
                else:
                    pytest.fail("the competing claim did not wait on the holder's advisory lock")
        finally:
            commit.set()
        if first == "command":
            try:
                with pytest.raises(RuntimeError, match="in-flight command"):
                    later.result(timeout=5)
            finally:
                reservation_checked.set()
            assert initial.result(timeout=5)["status"] == "succeeded"
            assert [call for call in kube.calls if not call[1]] == [("patch", False)]
        else:
            initial.result(timeout=5)
            assert later.result(timeout=5)["error"] == "evaluation_quarantined"
            assert not [call for call in kube.calls if not call[1]]
            settle_unlinked(OWNER, RESOURCES)


def bind_abandoned_plan(service, iid, *, inflight, live_claim=False):
    pid, cid, _, _ = prepared(service, iid=iid)
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        plan.status, plan.claimed_by = "executing", f"eval:{OWNER}:previous-driver"
        plan.claimed_until = datetime.now(timezone.utc) + timedelta(minutes=1 if live_claim else -1)
        command = s.get(OperatorCommand, cid)
        command.status = "executing"
        command.result = {"claimed": True, "inflight": 0} if inflight else {}
    return pid, cid


def setup_abandoned_case(service, *, inflight=True, live_claim=False):
    evalrun.reserve_case(service.cfg, OWNER, WORKLOADS, RESOURCES, 120)
    seed(evaluation_id=OWNER, status="acting")
    with db.session() as s:
        lease = s.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER)
        lease.value = {**lease.value, "incidents": [1]}
        s.add(Setting(key=evalrun.DRIVER_PREFIX + "1", value={"reservation": OWNER}))
    return bind_abandoned_plan(service, 1, inflight=inflight, live_claim=live_claim)


@pytest.mark.parametrize("fallback", [False, True], ids=["interactive", "fallback"])
@pytest.mark.parametrize("fixed", [False, True], ids=["adaptive", "fixed"])
def test_end_receipt_counts_searches_through_settlement_for_the_reserved_incident(
        local_store, monkeypatch, capsys, fallback, fixed):
    service, _ = service_with_kube("first")
    setup_abandoned_case(service, inflight=False)
    seed(iid=2)
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: service)
    arm = {**ARM, "strategy": "fixed_group", "fixed_workflow": "SIMPLE"} if fixed else ARM
    with db.session() as s:
        driver = s.get(Setting, evalrun.DRIVER_PREFIX + "1")
        driver.value = {**driver.value, "arm": arm}
        if fixed:
            db.audit(s, "router", "routed", 1, level="SIMPLE", decided_by="fixed")
            db.audit(s, "workflow", "wf_group_started", 1, group="simple_group")

    def settle(iid, **kwargs):
        assert iid == 1
        with db.session() as s:
            db.audit(s, "rag", evalrun.MEMORY_SEARCH_EVENT, 1)
            db.audit(s, "rag", evalrun.MEMORY_SEARCH_EVENT, 2)
            if fixed:
                db.audit(s, "router", "routed", 1, level="NORMAL", decided_by="operator")
                db.audit(s, "workflow", "wf_group_started", 1, group="normal_group")
        return True

    monkeypatch.setattr(evalrun, "end_evaluation", settle)
    assert evalrun._memory_search_count(1) == 0
    if fallback:
        assert evalrun.main(["end", "--reservation", OWNER]) == 0
    else:
        monkeypatch.setattr(sys, "stdin", StringIO("end\n"))
        monkeypatch.setattr(evalrun, "_run_one", lambda *args, **kwargs: {"incident_id": 1, "memory_search_count": 0})
        args = SimpleNamespace(reservation=OWNER, case="compound-C1", target="inventory", signal="no_endpoints",
                               wait=100, operator=True, fixture_uids=None)
        assert evalrun._run_cli_driver(args, arm, Settings()) == 0

    receipt = json.loads(capsys.readouterr().out.splitlines()[-1].removeprefix(evalrun.RESULT_PREFIX))
    assert receipt == {"incident_id": 1, "settled": True, "memory_search_count": 1,
                       **({"executed_fixed_level": None} if fixed else {}),
                       **({} if fallback else {"command": "end"})}


def test_noninteractive_run_counts_memory_searches_through_settlement(evaluation_store, monkeypatch):
    service, _ = plan_service(monkeypatch)
    install_engine(monkeypatch, service, evaluation_store)
    monkeypatch.setattr(evalrun, "drive_approvals", lambda *_: {"state": "final", "settled": True})

    def settle(iid):
        assert evalrun._memory_search_count(iid) == 0
        with db.session() as s:
            db.audit(s, "rag", evalrun.MEMORY_SEARCH_EVENT, iid)
        return True

    monkeypatch.setattr(evalrun, "end_evaluation", settle)
    result = run_case(service)
    assert result["settled"] is True and result["memory_search_count"] == 1


@pytest.mark.parametrize("inflight", [False, True])
def test_compound_recovers_incident_from_reservation_after_first_reply_lost(
        evaluation_store, tmp_path, monkeypatch, capsys, inflight, compound_images_file):
    service, kube = service_with_kube("first")
    monkeypatch.setattr(Settings, "sqlalchemy_url", lambda *_: evaluation_store)
    monkeypatch.setattr(evalrun, "build_cfg", lambda _arm: service.cfg)
    monkeypatch.setattr(evalrun, "time", Clock())
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    monkeypatch.setattr(liveprobe_arm, "reservation", lambda *_: (WORKLOADS, [{**RESOURCE, "uid": None}]))
    out = tmp_path / "run"
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C1", "--images", str(compound_images_file),
                                     "--out", str(out)])
    effects, ids, reads = [], [], []
    get = kube.get

    class DriverLost(BaseException):
        pass

    def process(iid, **kwargs):
        with db.session() as s:
            lease = s.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER).value
            assert lease["incidents"] == [iid] and lease["mutable_resources"] == RESOURCES
            assert s.get(Incident, iid).handoff["evaluation_reservation"] == RESOURCES
            assert lease["evaluation_fixture_created_at"] == "2026-01-01T00:00:00+00:00"
            assert s.get(Incident, iid).handoff["evaluation_fixture_created_at"] == lease["evaluation_fixture_created_at"]
        plan, _ = bind_abandoned_plan(service, iid, inflight=inflight)
        ids.append((iid, plan))
        raise DriverLost

    def observe(op):
        reads.append(op["name"])
        return get(op)

    def read_only_service(cfg, settings, engine):
        assert engine is None
        monkeypatch.setattr(kube, "get", observe)
        return service

    engine = SimpleNamespace(kube=SimpleNamespace(get_deployment=lambda *_: {}), process=process)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *_: engine)
    monkeypatch.setattr(evalrun, "_create_service", read_only_service)
    monkeypatch.setattr(service, "tick", lambda *_: pytest.fail("lost response must never redrive"))

    class Driver(liveprobe_arm.CompoundDriver):
        def check_revision(self):
            pass

        def reserve(self, workloads, resources):
            evalrun.reserve_case(service.cfg, OWNER, workloads, resources, 120)
            self.reservation_id = OWNER
            return OWNER

        def start(self, scenario, arm):
            with pytest.raises(DriverLost):
                evalrun.main(["run", "--case", "compound-C1", "--target", "inventory",
                              "--signal", "no_endpoints", "--arm", json.dumps(ARM), "--wait", "100",
                              "--reservation", OWNER, "--operator", "--fixture-uids", json.dumps(self.fixture_uids),
                              "--fixture-created-at", self.fixture_created_at])
            assert evalrun.RESULT_PREFIX not in capsys.readouterr().out
            return {"error": "evaluation driver closed without a receipt"}

        def _exec(self, *argv, timeout=None):
            assert argv == ("end", "--reservation", OWNER)
            effects.append("standalone end")
            code = evalrun.main(list(argv))
            return SimpleNamespace(returncode=code, stdout=capsys.readouterr().out)

        def release(self):
            evalrun.release_case(OWNER)
            effects.append("release")

    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", Driver)
    def setup(*_, writes, **kwargs):
        writes.created["ConfigMap", "dev", "first"] = RESOURCE["uid"]
        writes.first_created_at = "2026-01-01T00:00:00Z"

    monkeypatch.setattr(liveprobe_arm, "setup", setup)
    for name in ("inject", "_require_absent", "collect"):
        monkeypatch.setattr(liveprobe_arm, name, lambda *a, **kw: None)
    monkeypatch.setattr(liveprobe_arm, "fault_state", lambda *_: {"fault_in_place": True})
    monkeypatch.setattr(liveprobe_arm, "cleanup", lambda *_: effects.append("cleanup"))
    if inflight:
        with pytest.raises(RuntimeError, match="invalid_unsettled_write"):
            liveprobe_arm.main()
    else:
        liveprobe_arm.main()
    iid, pid = ids[0]
    with db.session() as s:
        assert s.get(RemediationPlan, pid).result["question_code"] == (
            "rollback_incomplete" if inflight else "execution_interrupted")
        assert s.get(RunControl, iid).state == "stopping"
        assert evalguard.quarantine_active(s, "dev", "inventory") is inflight
    assert reads == (["first"] if inflight else [])
    assert not [call for call in kube.calls if not call[1]]
    assert effects == (["standalone end"] if inflight else ["standalone end", "cleanup", "release"])
    assert (out / "fault-journal.json").exists() is inflight


def test_real_inherited_approval_recovers_in_evalrun_and_compound(evaluation_store, tmp_path, monkeypatch):
    service, kube = plan_service(monkeypatch)
    install_engine(monkeypatch, service, evaluation_store)
    monkeypatch.setattr(evalrun, "time", Clock())
    monkeypatch.setattr(service, "_fresh_evidence", lambda *_: {"refs": ["fixture evidence"]})
    monkeypatch.setattr(service, "_analyse_failure", lambda *_: "증상이 남아 있습니다.")
    verify = SettlingPlanVerifier().verify_after_plan
    verified_plans = []

    def observe(iid, *, plan_id, owner):
        verified_plans.append(plan_id)
        if len(verified_plans) == 1:
            patch = operation(namespace="dev", name="first", patch={"data": {"mode": "healthy"}})
            service.provider = Planner(output(kubernetes_operations=[patch], question_kind=None))
        if len(verified_plans) < 3:
            return False
        return verify(iid, plan_id=plan_id, owner=owner)

    service.engine = SettlingPlanVerifier()
    service.engine.verify_after_plan = observe
    result = run_case(service, operator=True)
    assert result["outcome"] == PROOF, result
    assert [call for call in kube.calls if not call[1]] == [("patch", False), ("patch", False)]
    iid = result["incident_id"]
    root, reverify, followup = rp.listing(iid)["plans"]
    assert (root["status"], root["approved_by"], root["result"]["approval_requested"]) == (
        "unrecovered", "evaluation-auto", True)
    assert (reverify["status"], reverify["parent_id"]) == ("unrecovered", root["id"])
    assert (followup["status"], followup["approved_by"], followup["parent_id"]) == (
        "succeeded", "liveprobe-loop", reverify["id"])
    assert (followup["result"] or {}).get("approval_requested") is not True

    def api(path):
        return rp.listing(iid) if path.endswith("/plans") else {"incident": {"workload": "inventory"}}

    delays = []
    monkeypatch.setattr(liveprobe_arm, "_api", api)
    monkeypatch.setattr(liveprobe_arm, "time", SimpleNamespace(time=lambda: 180, sleep=delays.append))
    monkeypatch.setattr(liveprobe_arm, "stamp", lambda: "2026-11-30T00:00:00Z")
    monkeypatch.setattr(liveprobe_arm, "health", lambda *_: {
        service: {"requests": 3, "errors_5xx": 0} for service in ("shop-order", "shop-stock")
    })
    record = {"engine": result}
    liveprobe_arm.operator_rounds(tmp_path, record, {}, 1, None)
    assert delays == [180, 120] and record["resolved_in_round"] == 1
    round_record, = record["rounds"]
    assert round_record["outcome"] == PROOF
    assert round_record["approval_lineage"] == [{"verified_plan_id": followup["id"], "approval_plan_id": root["id"]}]


def test_reverification_inherits_only_same_incident_approval():
    root = {"id": 1, "incident_id": 7, "status": "unrecovered", "approved_by": "evaluation-auto",
            "auto_approved": True, "approval_requested": True, "executed": True}
    followup = {"id": 2, "incident_id": 7, "parent_id": 1, "status": "unrecovered", "approved_by": "liveprobe-loop",
                "auto_approved": True, "approval_requested": False, "executed": True}
    verified = {"id": 3, "incident_id": 7, "status": "succeeded", "reverify_of": 2}
    assert evalrun._outcome("resolved", {}, [], [root, followup, verified], None, "") == PROOF
    foreign = {**root, "incident_id": 9}
    assert evalrun._outcome("resolved", {}, [], [foreign, followup, verified], None, "")["kind"] == "auto_recovered"


def settlement_evidence():
    target = {key: value for key, value in RESOURCE.items() if key != "uid"}
    return {"reservation": OWNER, "incident_id": 1, "operator": "test-operator",
            "baseline": [{**target, "matched": True, "evidence": "audit/baseline-check-1"}],
            "inflight": {"ended": True, "evidence": "audit/request-completed-1"}}


@pytest.mark.parametrize("incomplete", ["no_baseline", "wrong_field", "no_request_receipt", "pending_request", "wrong_incident"])
def test_operator_settle_keeps_quarantine_without_bound_evidence(local_store, incomplete):
    service, kube = service_with_kube("first")
    setup_abandoned_case(service)
    evidence = settlement_evidence()
    if incomplete == "no_baseline":
        evidence["baseline"] = []
    elif incomplete == "wrong_field":
        evidence["baseline"][0]["fields"] = ["/data/other"]
    elif incomplete == "no_request_receipt":
        evidence["inflight"].pop("evidence")
    elif incomplete == "pending_request":
        evidence["inflight"]["ended"] = False
    else:
        evidence["incident_id"] = 2
    with pytest.raises(ValueError, match="settlement|mutable_resources"):
        evalrun.settle_case(OWNER, evidence)
    with db.session() as s:
        assert evalguard.quarantine_active(s, "dev", "inventory")
        assert s.scalar(select(AuditLog).where(AuditLog.event == evalrun.SETTLEMENT_EVENT)) is None
    assert not [call for call in kube.calls if not call[1]]


@pytest.mark.parametrize("held", ["case", "incident"])
def test_operator_settle_refuses_active_driver_advisory_lock(db_url, held):
    service, _ = service_with_kube("first")
    setup_abandoned_case(service)
    with db.engine().begin() as lock:
        assert (evalrun._lock_reservation(lock, OWNER) if held == "case" else evalrun._lock_driver(lock, 1))
        with pytest.raises(RuntimeError, match="live claim"):
            evalrun.settle_case(OWNER, settlement_evidence())
        assert evalrun.end_reserved_evaluation(None, OWNER, service.cfg, Settings()) == {"settled": False}
    with db.session() as s:
        assert evalguard.quarantine_active(s, "dev", "inventory") and s.get(RunControl, 1) is None


def test_operator_settle_refuses_live_plan_claim(local_store):
    service, _ = service_with_kube("first")
    setup_abandoned_case(service, live_claim=True)
    with pytest.raises(RuntimeError, match="live claim"):
        evalrun.settle_case(OWNER, settlement_evidence())
    with db.session() as s:
        assert evalguard.quarantine_active(s, "dev", "inventory") and s.get(RunControl, 1) is None


def test_operator_settle_refuses_during_real_driver_analysis_postgres(db_url, monkeypatch):
    service, _ = service_with_kube("first")
    evalrun.reserve_case(service.cfg, OWNER, WORKLOADS, RESOURCES, 120)
    monkeypatch.setattr(Settings, "sqlalchemy_url", lambda *_: db_url)
    monkeypatch.setattr(evalrun, "build_cfg", lambda _: service.cfg)
    monkeypatch.setattr(evalrun, "time", Clock())
    tested = []

    def process(iid, **_):
        evidence = {**settlement_evidence(), "incident_id": iid}
        with pytest.raises(RuntimeError, match="live claim"):
            evalrun.settle_case(OWNER, evidence)
        assert evalrun.end_reserved_evaluation(None, OWNER, service.cfg, Settings()) == {"settled": False}
        tested.append(iid)
        raise RuntimeError("synthetic aborted analysis")

    engine = SimpleNamespace(kube=SimpleNamespace(get_deployment=lambda *_: {}), process=process)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *_: engine)
    result = evalrun.run_one("F4-01", "inventory", "no_endpoints", ARM, 100, reservation=OWNER)
    assert result["settled"] is True and tested == [result["incident_id"]]
    evalrun.release_case(OWNER)


def test_operator_settle_cli_preserves_history_and_releases_for_next_case(evaluation_store, monkeypatch, tmp_path, capsys):
    service, kube = service_with_kube("first")
    pid, cid = setup_abandoned_case(service)
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        plan.status, plan.result = "interrupted", {"question_code": "rollback_incomplete"}
        s.add(OperatorQuestion(incident_id=1, plan_id=pid, reason_code="rollback_incomplete", question_ko="확인 필요",
                               retry_state="scheduled"))
        s.add(WorkflowRun(incident_id=1, status="running", phase="acting"))
    with pytest.raises(RuntimeError, match="unsettled"):
        evalrun.release_case(OWNER)
    monkeypatch.setattr(Settings, "sqlalchemy_url", lambda *_: evaluation_store)
    evidence = tmp_path / "settlement.json"
    evidence.write_text(json.dumps(settlement_evidence()))
    assert evalrun.main(["settle", "--case", OWNER, "--evidence", str(evidence)]) == 0
    reply = json.loads(capsys.readouterr().out.strip().removeprefix(evalrun.RESULT_PREFIX))
    assert reply["settled"] is True
    with db.session() as s:
        assert not evalguard.quarantine_active(s, "dev", "inventory")
        assert s.get(Incident, 1).status == "closed" and s.get(RunControl, 1).state == "stopping"
        assert s.scalar(select(OperatorQuestion)).status == "withdrawn"
        assert s.scalar(select(OperatorQuestion)).retry_state == "cancelled"
        assert s.scalar(select(WorkflowRun)).status == "failed"
        assert s.get(OperatorCommand, cid).result == {"claimed": True, "inflight": 0}
        assert s.get(OperatorCommand, cid).status == "indeterminate"
        assert s.get(RemediationPlan, pid).result == {"question_code": "rollback_incomplete"}
        audit = s.get(AuditLog, reply["audit_id"])
        assert (audit.event, audit.actor, audit.incident_id) == (evalrun.SETTLEMENT_EVENT, "test-operator", 1)
        assert audit.detail == {k: v for k, v in settlement_evidence().items() if k not in ("operator", "incident_id")} | {
            "workloads": WORKLOADS, "dependencies": [],
        }
    assert not [call for call in kube.calls if not call[1]]
    evalrun.reserve_case(AppConfig(), "b" * 32, WORKLOADS, RESOURCES, 120)
    settle_unlinked("b" * 32, RESOURCES)
