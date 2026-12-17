from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from queue import Queue
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from app import db, remediation_plans as rp
from app.commands import CommandService
from app.config import AppConfig
from app.evalguard import lock_incident_fingerprint, quarantine_blocks_operations, quarantine_key
from app.incidents import DISK_PRESSURE_EVICTION, DISK_PRESSURE_SOURCE, Signal, fingerprint, ingest
from app.models import Incident, RunControl, Setting
from conftest import needs_db
from test_p15_commands import operation
from test_rr_a1_execution import offline_store, prepared, seed, service_with_kube

pytestmark = pytest.mark.autonomy


def disk_signal():
    return Signal("dev", "Deployment", "inventory", DISK_PRESSURE_EVICTION, DISK_PRESSURE_SOURCE,
                  {"deployment_uid": "deployment", "node_uid": "node", "disk_pressure_since": "synthetic"})


def quarantine_row(shape):
    if shape == "case":
        return Setting(key="evaluation-quarantine:synthetic",
                       value={"workloads": ["dev/inventory"], "dependencies": ["trade-db"],
                              "mutable_resources": [], "incidents": []})
    return Setting(key=quarantine_key("dev", "inventory", dependency="trade-db"),
                   value={"namespace": "dev", "workload": "inventory", "dependency": "trade-db",
                          "evaluation_run_id": "round-a"})


@pytest.mark.parametrize("shape", ["target", "case"])
def test_missing_autonomy_preserves_admission_and_fails_closed_for_unknown_dependency(offline_store, shape):
    seed()
    cfg = SimpleNamespace()
    op = {"op": "secret_update", "namespace": "sandbox", "name": "synthetic"}
    with db.session() as s:
        inc = s.get(Incident, 1)
        assert not quarantine_blocks_operations(s, inc, [op], cfg=cfg)
        assert rp.final_write_check(db.engine(), inc, [op], cfg, write_kind="operator") is None
        s.add(quarantine_row(shape))

    with db.session() as s:
        inc = s.get(Incident, 1)
        assert quarantine_blocks_operations(s, inc, [op], cfg=cfg)
        assert rp.final_write_check(db.engine(), inc, [op], cfg, write_kind="operator") == "evaluation_quarantined"


@pytest.mark.parametrize("shape", ["target", "case"])
@pytest.mark.parametrize("phase", ["approve", "run"])
@pytest.mark.parametrize("kind", ["StatefulSet", "NetworkPolicy"])
def test_quarantined_dependency_blocks_cross_namespace_kubernetes_plan(offline_store, shape, phase, kind):
    seed()
    with db.session() as s:
        s.get(Incident, 1).namespace = "prd"
    cfg = AppConfig(autonomy={"dependency_services": [
        {"name": "trade-db", "namespace": "liveprobe-data", "pod_selector": {"app": "trade-db"}}]})
    service, kube = service_with_kube()
    service.cfg = service.commands.cfg = cfg
    row = service.commands.create(1, "planned dependency change", actor="liveprobe-ai")
    name = "trade-db" if kind == "StatefulSet" else "database-policy"
    api_version = "apps/v1" if kind == "StatefulSet" else "networking.k8s.io/v1"
    obj = {"kind": kind, "apiVersion": api_version,
           "metadata": {"name": name, "namespace": "liveprobe-data", "uid": "db-target", "resourceVersion": "1"}}
    kube.objects[kube.key(obj)] = obj
    op = operation(kind=kind, apiVersion=api_version, namespace="liveprobe-data", name=name,
                   patch={"metadata": {"labels": {"synthetic": "new"}}})
    with db.session() as s:
        p = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        p.command_id, p.status = row["id"], "awaiting_approval"
        p.plan_sha256 = digest = rp.sha({"dependency": "trade-db"})
        pid = p.id
    assert service.commands.plan_given(row["id"], {
        "summary_ko": "테스트 계획", "operations": [op]})["status"] == "awaiting_confirmation"
    if phase == "run":
        assert service.approve(pid, digest, "operator")["status"] == "approved"
    with db.session() as s:
        s.add(quarantine_row(shape))
    kube.calls.clear()

    if phase == "approve":
        assert service.approve(pid, digest, "operator")["status"] == "question"
    else:
        service.run(pid)

    assert kube.calls == []
    assert rp.listing(1)["questions"][0]["reason_code"] == "evaluation_quarantined"


def test_special_signal_checks_quarantine_under_workload_lock(offline_store, monkeypatch):
    from app import incidents

    sig, cfg = disk_signal(), AppConfig(target_namespaces=["dev"])
    assert fingerprint(sig, cfg)[0] != "dev/inventory"
    acquired = []

    def lock(s, key):
        acquired.append(key)
        lock_incident_fingerprint(s, key)

    monkeypatch.setattr(incidents, "lock_incident_fingerprint", lock)
    with db.session() as s:
        s.add(Setting(key=quarantine_key("dev", "inventory"),
                      value={"namespace": "dev", "workload": "inventory", "evaluation_run_id": "round-a"}))
    with db.session() as s:
        assert ingest(s, cfg, sig) == (None, "suppressed")
    assert acquired == ["dev/inventory"]


@needs_db
def test_postgres_special_signal_waits_for_quarantine_commit(db_url):
    sig, cfg = disk_signal(), AppConfig(target_namespaces=["dev"])
    assert fingerprint(sig, cfg)[0] != "dev/inventory"
    pids = Queue()

    def receive():
        with db.session() as s:
            pids.put(s.scalar(text("SELECT pg_backend_pid()")))
            return ingest(s, cfg, sig)

    with ThreadPoolExecutor(1) as pool:
        with db.session() as writer:
            lock_incident_fingerprint(writer, "dev/inventory")
            writer.add(quarantine_row("case"))
            writer.flush()
            result = pool.submit(receive)
            pid = pids.get(timeout=5)
            until = monotonic() + 5
            waiting = False
            while monotonic() < until and not result.done():
                waiting = writer.scalar(text(
                    "SELECT EXISTS (SELECT FROM pg_locks WHERE pid=:pid AND locktype='advisory' AND NOT granted)"
                ), {"pid": pid})
                if waiting:
                    break
                sleep(0.01)
            assert waiting and not result.done()
        assert result.result(timeout=5) == (None, "suppressed")
    with db.session() as s:
        assert s.scalar(select(Incident.id)) is None


@pytest.mark.parametrize("phase", ["approve", "run"])
@pytest.mark.parametrize("target", ["first", "second"])
def test_lost_standalone_command_response_blocks_only_overlapping_plan(offline_store, monkeypatch, phase, target):
    seed()
    service, kube = service_with_kube("first", "second")
    pid, cid, digest, _ = prepared(service, names=(target,))
    if phase == "run":
        assert service.approve(pid, digest, "operator")["status"] == "approved"
    other = service.commands.create(1, "separately approved change")
    other = service.commands.plan_given(other["id"], {
        "summary_ko": "별도 조치", "operations": [operation(namespace="dev", name="first")]})
    service.commands.confirm(other["id"], other["plan_sha256"])
    mutate = kube.mutate
    requests = []

    def lose_first_response(op, before, after, *, dry_run=False):
        requests.append((op["name"], dry_run))
        if not dry_run and len(requests) == 2:
            raise TimeoutError("synthetic response loss")
        return mutate(op, before, after, dry_run=dry_run)

    monkeypatch.setattr(kube, "mutate", lose_first_response)
    assert service.commands.execute(other["id"])["result"]["inflight"] == 0
    if phase == "approve":
        assert service.approve(pid, digest, "operator")["status"] == (
            "question" if target == "first" else "approved")
    service.run(pid)
    report = rp.listing(1)
    assert len(report["plans"]) == 1
    if target == "first":
        assert requests == [("first", True), ("first", False)]
        assert [q["reason_code"] for q in report["questions"]] == ["rollback_incomplete"]
        assert service.commands.get(cid)["status"] == "cancelled"
    else:
        assert requests == [("first", True), ("first", False), ("second", True), ("second", False)]
        assert report["plans"][0]["status"] == "succeeded"


@pytest.mark.parametrize("phase", ["apply", "rollback"])
@pytest.mark.parametrize("blocker", ["deadline", "stop"])
def test_command_rechecks_control_after_target_read_before_dry_run(offline_store, monkeypatch, phase, blocker):
    reservation = [{"kind": "ConfigMap", "namespace": "dev", "name": name, "uid": "uid-1", "fields": ["/data/mode"]}
                   for name in ("first", "second")]
    seed(evaluation_id="round-a", handoff={"evaluation_reservation": reservation})
    service, kube = service_with_kube("first", "second")
    assert isinstance(service.commands, CommandService)
    pid, cid, _, _ = prepared(service, names=("first", "second"))
    owner = "eval:round-a:driver"
    token = service._driver.set(owner)
    try:
        with db.session() as s:
            inc, plan = service._lock_plan(s, pid)
            service._set_claim(plan, owner)
            assert service.approve_prepared(s, inc, plan)
    finally:
        service._driver.reset(token)
    get, mutate = kube.get, kube.mutate
    cutoff = []
    requests = []

    def observe(op):
        value = get(op)
        running = service.commands.get(cid)["status"]
        if not cutoff and (phase == "apply" and op["name"] == "second"
                          and ("first", False) in requests or phase == "rollback" and running == "rolling_back"):
            with db.session() as s:
                if blocker == "deadline":
                    s.get(Incident, 1).evaluation_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
                else:
                    s.add(RunControl(incident_id=1, state="stopping"))
            cutoff.append(len(requests))
        return value

    def record(op, before, after, *, dry_run=False):
        requests.append((op["name"], dry_run))
        if phase == "rollback" and op["name"] == "second" and dry_run:
            raise RuntimeError("synthetic second-step admission failure")
        return mutate(op, before, after, dry_run=dry_run)

    monkeypatch.setattr(kube, "get", observe)
    monkeypatch.setattr(kube, "mutate", record)
    service.tick({1}, owner)
    assert cutoff == [len(requests)]
    expected = [("first", True), ("first", False)]
    if phase == "rollback":
        expected.append(("second", True))
    assert requests == expected
    command = service.commands.get(cid)
    assert [(r["op_index"], r["verified"]) for r in command["result"]["operations"]] == [(0, True)]
    assert (command["rollback"] if phase == "rollback" else command["result"])["failure"]["code"] == (
        "skipped_after_deadline" if blocker == "deadline" else "run_stopping")
    assert rp.listing(1)["questions"][0]["reason_code"] == "rollback_incomplete"


@pytest.mark.parametrize("phase", ["approve", "run"])
def test_unsettled_prior_dependency_plan_blocks_same_service(offline_store, monkeypatch, phase):
    seed()
    cfg = AppConfig(autonomy={"dependency_services": [
        {"name": "trade-db", "namespace": "liveprobe-data", "pod_selector": {"app": "trade-db"}}]})
    service = rp.PlanService(cfg, None, None, None)
    step = {"type": "sql_read", "service": "trade-db"}
    private, public = service.bind_dependency(step, step)
    with db.session() as s:
        plan = rp.request(s, s.get(Incident, 1), reason="test", origin="engine")
        plan.status, plan.steps = "awaiting_approval", {"private": [private], "dependency": [public]}
        plan.plan_sha256 = digest = rp.sha(public)
        pid = plan.id
    if phase == "run":
        assert service.approve(pid, digest, "operator")["status"] == "approved"
    with db.session() as s:
        old = rp.request(s, s.get(Incident, 1), reason="upgrade_reconciliation", origin="engine")
        old.status = "interrupted"
        old.result = {"question_code": "rollback_incomplete", "reconciliation": {"dependency": [
            {"index": 0, "step": "hba_rule", "target": "trade-db",
             "observation": {"outcome": "unknown", "observed": False}}]}}
    monkeypatch.setattr(service, "_dependency", lambda *_: pytest.fail("sent work to a service with an unsettled effect"))
    if phase == "approve":
        assert service.approve(pid, digest, "operator")["status"] == "question"
    else:
        service.run(pid)
    report = rp.listing(1)
    assert len(report["plans"]) == 2
    assert [q["reason_code"] for q in report["questions"]] == ["rollback_incomplete"]
