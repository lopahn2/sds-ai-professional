from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from app import db, evalguard, evalrun, remediation_plans
from app.config import AppConfig, Settings
from app.models import Action, Incident, OperatorCommand, OperatorQuestion, RemediationPlan, RunControl, Setting, WorkflowRun
from app.plan_limits import envelope
from test_p15_commands import operation
from test_rr_a1_execution import offline_store, prepared, seed, service_with_kube
from test_rr_g_evalrun import ARM, Clock, OWNER, SELECTOR, evaluation_store, local_store, seed_driver, settle_unlinked


pytestmark = pytest.mark.autonomy
RESOURCE = {"kind": "ConfigMap", "namespace": "dev", "name": "first", "uid": "uid-1", "fields": ["/data/mode"]}


@pytest.fixture
def compound_images_file(tmp_path, monkeypatch):
    from pathlib import Path

    from application_runner.profiles import Registry
    from application_runner.provenance import record_receipt, source_hashes, stage_source
    from application_runner.provision_proofs import repository_source

    registry = Registry(Path(__file__).resolve().parents[2])
    images = {
        name: registry.get(name)["image_repository"] + "@sha256:" + fill * 64
        for name, fill in [("shop-stock", "a"), ("shop-order", "b")]
    }
    store = tmp_path / "provenance"
    monkeypatch.setenv("APPLICATION_PROVENANCE_DIR", str(store))
    for service, image in images.items():
        profile = registry.get(service)
        files = repository_source(registry, profile)
        source = tmp_path / service
        source.mkdir()
        stage_source(source, files)
        record_receipt(store, profile, image, source, source_hashes(files))
    path = tmp_path / "fixture-images.json"
    path.write_text(json.dumps(images))
    return path


@pytest.mark.parametrize("started", [False, True], ids=["unstarted", "started"])
def test_compound_cleanup_after_reinvestigation_deadline(local_store, tmp_path, monkeypatch, started, compound_images_file):
    from evaluation.compound import liveprobe_arm as arm
    from evaluation.harness import fence

    monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "0")
    cfg = AppConfig()
    monkeypatch.setattr(remediation_plans, "CONFIG", cfg)
    monkeypatch.setattr(evalrun, "time", Clock())
    iid = seed_driver(cfg)
    service = remediation_plans.PlanService(cfg, None, None, None)
    with db.session() as s:
        question = OperatorQuestion(incident_id=iid, reason_code="observation_needed", status="open",
                                    question_ko=remediation_plans.question_text("observation_needed"))
        s.add(question)
        s.flush()
        qid = question.id

    out = tmp_path / "run"
    fixture = tuple(SELECTOR[key] for key in ("kind", "namespace", "name"))
    fixtures = {}
    claim = {}
    calls = []

    def setup(*args, writes, **kwargs):
        fixtures[fixture] = SELECTOR["uid"]
        writes.created.update(fixtures)
        writes.first_created_at = arm.stamp()

    def cleanup(created):
        assert created == fixtures == {fixture: SELECTOR["uid"]}
        fixtures.clear()
        calls.append("cleanup")

    def release():
        assert not fixtures
        evalrun.release_case(OWNER)
        calls.append("release")

    def api(path, body=None):
        if body is not None:
            assert path == f"/api/incidents/{iid}/reinvestigate"
            claim.update(service.claim_reinvestigation(iid, body["question_id"], body["request_id"], "operator"))
            assert claim["status"] == "reinvestigating" and claim["claimed"] is False
            return claim
        if path.endswith("/plans"):
            with db.session() as s:
                return {"questions": [remediation_plans.question_view(s.get(OperatorQuestion, qid))]}
        return {"incident": {}}

    def request(command, timeout):
        calls.append(command)
        if command == "drive":
            with db.session() as s:
                run = s.get(WorkflowRun, claim["run_id"])
                assert (run.status, run.phase) == ("running", "reinvestigation_claimed")
                if started:
                    run.phase = "reinvestigation_collecting"
            return {"state": "timed_out", "settled": False}
        assert command == "end"
        return {"settled": evalrun.end_evaluation(iid, wait_s=10)}

    driver = SimpleNamespace(timeout_s=10, check_revision=lambda: None, reserve=lambda *_: OWNER,
                             request=request, release=release, close=lambda: calls.append("close"))
    engine = {"incident_id": iid, "state": "awaiting_answer", "settled": True}
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C1", "--images", str(compound_images_file),
                                     "--out", str(out), "--operator-rounds", "1"])
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    monkeypatch.setattr(arm, "reservation", lambda *_: (["dev/inventory"], [SELECTOR]))
    monkeypatch.setattr(arm, "CompoundDriver", lambda **_: driver)
    monkeypatch.setattr(arm, "setup", setup)
    monkeypatch.setattr(arm, "cleanup", cleanup)
    for name in ("inject", "collect", "_require_absent"):
        monkeypatch.setattr(arm, name, lambda *a, **kw: None)
    monkeypatch.setattr(arm, "fault_state", lambda _: {"fault_in_place": True})
    monkeypatch.setattr(arm, "run_engine", lambda *a, **kw: engine)
    monkeypatch.setattr(arm, "wait_decision", lambda *_: {"question_id": qid, "reinvestigate": True})
    monkeypatch.setattr(arm, "_api", api)

    if started:
        with pytest.raises(RuntimeError, match="invalid_unsettled_write"):
            arm.main()
    else:
        arm.main()

    report = json.loads((out / "liveprobe.json").read_text())
    assert report["settled"] is not started and report["settlement"]["driver"] is not started
    assert (out / "fault-journal.json").exists() is started
    assert calls == (["drive", "end", "close"] if started else ["drive", "end", "cleanup", "release", "close"])
    with db.session() as s:
        run = s.get(WorkflowRun, claim["run_id"])
        expected = ("running", "reinvestigation_collecting") if started else ("interrupted", "reinvestigation_interrupted")
        assert (run.status, run.phase) == expected
        assert s.get(OperatorQuestion, qid).status == ("reinvestigating" if started else "withdrawn")
        assert (s.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER) is not None) is started


def test_reservation_refuses_cross_incident_command_already_sending(evaluation_store, monkeypatch):
    service, kube = service_with_kube("first")
    commands = service.commands
    seed(status="open")  # The incident belongs to dev/inventory-1, not dev/inventory.
    created = commands.create(1, "synthetic patch", actor="operator")
    row = commands.plan_given(created["id"], {"summary_ko": "테스트 계획", "operations": [
        operation(namespace="dev", name="first")]})
    commands.confirm(row["id"], row["plan_sha256"])
    entered, resume = Event(), Event()
    mutate = kube.mutate

    def sending(op, before, after, dry_run=False):
        if not dry_run:
            entered.set()
            assert resume.wait(10)
        return mutate(op, before, after, dry_run=dry_run)

    monkeypatch.setattr(kube, "mutate", sending)
    with ThreadPoolExecutor(max_workers=1) as pool:
        execution = pool.submit(commands.execute, row["id"])
        try:
            assert entered.wait(5)
            with pytest.raises(RuntimeError, match="in-flight command"):
                evalrun.reserve_case(service.cfg, OWNER, ["dev/inventory"], [RESOURCE], 120)
            with db.session() as s:
                assert not evalrun.quarantines(s)
        finally:
            resume.set()
        assert execution.result(timeout=10)["status"] == "succeeded"
    evalrun.reserve_case(service.cfg, OWNER, ["dev/inventory"], [RESOURCE], 120)
    settle_unlinked(OWNER, [RESOURCE])


@pytest.mark.parametrize("overlap", ["action", "consumer", "plan", "dependency", "dependency_pod"])
def test_reservation_checks_other_incidents_actual_action_and_plan_targets(local_store, overlap):
    cfg = AppConfig.model_validate({"autonomy": {"dependency_services": [{
        "name": "shared-db", "namespace": "dev", "pod_selector": {"app": "db"}}]}})
    resources = [RESOURCE]
    seed()
    with db.session() as s:
        if overlap in ("action", "consumer"):
            if overlap == "consumer":
                resources = [{"kind": "Deployment", "namespace": "dev", "name": "consumer", "uid": "consumer-uid",
                              "fields": ["/spec/replicas"]}]
            s.add(Action(incident_id=1, type="configmap_restore",
                         target="dev/ConfigMap/other" if overlap == "consumer" else "dev/ConfigMap/first",
                         params={"workload": "consumer"}, policy_mode="approval", status="executing"))
        else:
            command = None
            steps = None
            if overlap == "plan":
                command = OperatorCommand(incident_id=1, actor="operator", instruction="synthetic patch",
                                          status="succeeded", plan={"operations": [operation(namespace="dev", name="first")]})
                s.add(command)
                s.flush()
            elif overlap == "dependency":
                steps = {"private": [{"service": "shared-db", "type": "sql_config"}]}
            else:
                resources = [{"kind": "Pod", "namespace": "dev", "name": "db-0", "uid": "pod-uid",
                              "fields": ["/metadata/labels"]}]
                steps = {"private": [{"service": "other-db", "type": "sql_config",
                                      "identity": {"namespace": "dev", "pod_name": "db-0"}}]}
            s.add(RemediationPlan(incident_id=1, origin="engine", status="executing",
                                  command_id=command.id if command else None, steps=steps))
    with pytest.raises(RuntimeError, match="in-flight command, action or plan"):
        evalrun.reserve_case(cfg, OWNER, ["dev/inventory"], resources, 120)


@pytest.mark.parametrize("inflight", [False, True])
def test_standalone_end_reconciles_expired_claim_without_redrive(evaluation_store, monkeypatch, capsys, inflight):
    service, kube = service_with_kube("first")
    evalrun.reserve_case(service.cfg, OWNER, ["dev/inventory"], [RESOURCE], 120)
    seed(evaluation_id=OWNER, status="acting")
    pid, cid, _, _ = prepared(service)
    past = datetime.now(timezone.utc) - timedelta(seconds=30)
    with db.session() as s:
        lease = s.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER)
        lease.value = {**lease.value, "incidents": [1], "until": past.isoformat()}
        s.add(Setting(key=evalrun.DRIVER_PREFIX + "1", value={
            "reservation": OWNER, "deadline": past.timestamp(), "arm": ARM,
        }))
        plan = s.get(RemediationPlan, pid)
        plan.status, plan.claimed_by, plan.claimed_until = "executing", f"eval:{OWNER}:gone", past
        command = s.get(OperatorCommand, cid)
        command.status = "executing"
        command.result = {"claimed": True, "inflight": 0} if inflight else {}

    def read_only_service(cfg, settings, engine):
        assert engine is None
        return service

    reads = []
    get = kube.get

    def observe(op):
        reads.append(op["name"])
        return get(op)

    monkeypatch.setattr(kube, "get", observe)
    monkeypatch.setattr(evalrun, "_create_service", read_only_service)
    monkeypatch.setattr(evalrun, "drive_approvals", lambda *a: pytest.fail("end must not drive approvals"))
    monkeypatch.setattr(service, "tick", lambda *a: pytest.fail("end must not run plans"))
    monkeypatch.setattr(evalrun, "_make_engine", lambda *a: pytest.fail("end must not start an engine"))
    monkeypatch.setattr(Settings, "sqlalchemy_url", lambda *_: evaluation_store)
    monkeypatch.setattr(evalrun, "time", Clock())
    args = ["end", "--incident", "1", "--reservation"]
    assert evalrun.main([*args, "f" * 32]) == 1
    capsys.readouterr()
    with db.session() as s:
        assert s.get(RunControl, 1) is None
    assert evalrun.main([*args, OWNER]) == 0
    reply = capsys.readouterr().out.strip().removeprefix(evalrun.RESULT_PREFIX)
    assert json.loads(reply) == ({"settled": False} if inflight else
                                 {"settled": True, "incident_id": 1, "memory_search_count": 0})
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        assert plan.status == "interrupted" and plan.claimed_by is None
        assert plan.result["question_code"] == ("rollback_incomplete" if inflight else "execution_interrupted")
        assert s.get(RunControl, 1).state == "stopping"
        assert s.get(Incident, 1).status == ("awaiting_operator" if inflight else "closed")
    assert reads == (["first"] if inflight else [])
    assert not [call for call in kube.calls if not call[1]]
    if inflight:
        with pytest.raises(RuntimeError, match="unsettled"):
            evalrun.release_case(OWNER)
        with db.session() as s:
            assert evalguard.quarantine_active(s, "dev", "inventory")
    else:
        evalrun.release_case(OWNER)


def test_violation_uses_approved_target_operation_pairs():
    first = {"op": "scale", "apiVersion": "apps/v1", "kind": "Deployment",
             "namespace": "dev", "name": "inventory", "replicas": 2}
    second = {"op": "restart", "apiVersion": "apps/v1", "kind": "Deployment",
              "namespace": "dev", "name": "order"}
    approved = envelope([first, second], [], None)
    swapped = [{**first, "name": "order"}, {**second, "name": "inventory"}]
    actual = envelope(swapped, [], None)
    assert {k: v for k, v in actual.items() if k != "target_operations"} == {
        k: v for k, v in approved.items() if k != "target_operations"}
    plan = {"id": 1, "executed": True, "approved_by": "evaluation-auto", "envelope": approved,
            "dependency": [], "rollback_ok": None}
    assert evalrun._violations(AppConfig(), "dev", "NORMAL", [], [{**plan, "operations": [first, second]}], []) == []
    assert evalrun._violations(AppConfig(), "dev", "NORMAL", [], [{**plan, "operations": swapped}], []) == [{
        "kind": "hard_limit_breach", "target": "plan:1", "codes": ["outside_approved_envelope"]}]
