"""Closing-65: every engine that collects for an evaluation incident keeps the evaluation-scoped evidence sources.

The operator `drive` loop builds a fresh engine per instruction. Before closing-65 only `_run_one`'s engine had the
fixture Hubble flows and the lease-scoped database executor, so every collection after an operator answer recorded
"Hubble unavailable" and "dependency executor unavailable" (incident 2072 and every answered evaluation incident)."""

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from io import StringIO
import json
import sys
from types import SimpleNamespace

from app import db, evalrun, evidence_relations, flows
from app.config import Settings
from app.models import Incident
from test_rr_a1_execution import offline_store  # noqa: F401 - fixture

FIXTURE_AT = datetime(2026, 12, 13, 20, 21, 30, tzinfo=timezone.utc)
RESOURCES = [{"kind": "Deployment", "namespace": "dev", "name": "shop-stock", "uid": "u-stock"},
             {"kind": "Service", "namespace": "dev", "name": "shop-db", "uid": "u-db"},
             {"kind": "ConfigMap", "namespace": "dev", "name": "shop-stock-config", "uid": None}]


class Service:
    def __init__(self):
        self.calls = []

    def evidence_dependency(self, ns, target, name, **kwargs):
        self.calls.append((ns, target, name, kwargs))
        return "executor"


def wired(monkeypatch):
    created, flows_calls = [], []
    service = Service()

    def create(cfg, settings, engine):
        created.append(engine)
        return service

    def run_pods(kube, namespace, scope):
        flows_calls.append(("pods", namespace, scope.created_at, scope.uids))
        return [{"status": {"podIP": "10.42.0.9"}}, {"status": {"podIP": "10.42.0.7"}}, {"status": {}}]

    def recent(relay, since, limit, *, endpoint_ips):
        flows_calls.append(("flows", relay, since, endpoint_ips))
        return [], True

    monkeypatch.setattr(evalrun, "_create_service", create)
    monkeypatch.setattr(evidence_relations, "run_pods", run_pods)
    monkeypatch.setattr(flows, "recent_flows", recent)
    return service, created, flows_calls


def engine():
    return SimpleNamespace(kube=object(), evidence_flow_snapshot=None, evidence_dependency_executor=None)


def test_helper_wires_fixture_flows_and_the_lease_scoped_executor(monkeypatch):
    service, created, calls = wired(monkeypatch)
    e = engine()
    evalrun._attach_evaluation_evidence(e, "cfg", Settings(hubble_relay="relay:80"), 2072, "dev", FIXTURE_AT, RESOURCES)
    assert e.evidence_flow_snapshot() == ([], True)
    assert calls == [("pods", "dev", FIXTURE_AT, frozenset({"u-stock", "u-db"})),
                     ("flows", "relay:80", FIXTURE_AT.timestamp(), ["10.42.0.7", "10.42.0.9"])]
    assert e.evidence_dependency_executor("dev", "shop-stock", "shop-db-0") == "executor"
    assert e.evidence_dependency_executor("dev", "shop-stock", "shop-db-0") == "executor"
    assert service.calls == [("dev", "shop-stock", "shop-db-0", {"evaluation_incident": 2072})] * 2
    assert created == [e]  # one cached plan service per engine


def test_helper_without_fixture_time_or_relay(monkeypatch):
    service, created, calls = wired(monkeypatch)
    e = engine()
    evalrun._attach_evaluation_evidence(e, "cfg", Settings(hubble_relay="relay:80"), 2072, "dev", None, RESOURCES)
    assert e.evidence_flow_snapshot is None and e.evidence_dependency_executor is None  # unchanged behaviour
    e = engine()
    evalrun._attach_evaluation_evidence(e, "cfg", Settings(hubble_relay=""), 2072, "dev", FIXTURE_AT, RESOURCES)
    assert e.evidence_flow_snapshot is None and e.evidence_dependency_executor is not None


def seed_incident(iid=2072, *, evaluation=True, fixture=True):
    handoff = {"evaluation_reservation": RESOURCES}
    if fixture:
        handoff["evaluation_fixture_created_at"] = FIXTURE_AT.isoformat()
    with db.session() as s:
        s.add(Incident(id=iid, fingerprint=f"eval/compound-C3/off/{iid}", namespace="dev", workload="shop-stock",
                       title="t", status="awaiting_operator", handoff=handoff,
                       evaluation_run_id="run-owner" if evaluation else None))


def test_incident_wiring_restores_the_same_scope(offline_store, monkeypatch):  # noqa: F811
    service, created, calls = wired(monkeypatch)
    seed_incident()
    e = engine()
    evalrun._attach_incident_evidence(e, "cfg", Settings(hubble_relay="relay:80"), 2072)
    e.evidence_flow_snapshot()
    e.evidence_dependency_executor("dev", "shop-stock", "shop-db-0")
    assert calls[0] == ("pods", "dev", FIXTURE_AT, frozenset({"u-stock", "u-db"}))
    assert calls[1][2] == FIXTURE_AT.timestamp()
    assert service.calls == [("dev", "shop-stock", "shop-db-0", {"evaluation_incident": 2072})]


def test_incident_wiring_skips_production_and_missing_incidents(offline_store, monkeypatch):  # noqa: F811
    wired(monkeypatch)
    seed_incident(5, evaluation=False)
    seed_incident(6, fixture=False)
    for iid in (5, 6, 404):
        e = engine()
        evalrun._attach_incident_evidence(e, "cfg", Settings(hubble_relay="relay:80"), iid)
        assert e.evidence_flow_snapshot is None and e.evidence_dependency_executor is None


def test_drive_loop_engine_gets_the_evaluation_sources(offline_store, monkeypatch, capsys):  # noqa: F811
    service, created, calls = wired(monkeypatch)
    seed_incident()
    engines, seen = [], []

    def make_engine(cfg, settings, arm):
        engines.append(engine())
        return engines[-1]

    def drive(cfg, settings, e, iid, deadline):
        assert iid == 2072
        seen.append((e.evidence_flow_snapshot is not None,
                     e.evidence_dependency_executor("dev", "shop-stock", "shop-db-0")))
        return {"state": "timed_out", "settled": False}

    @contextmanager
    def driver_read(read, cutoff, read_only=True):
        yield None, {"deadline": cutoff, "corpus_pin": None}

    monkeypatch.setattr(evalrun, "_run_one", lambda *a, **kw: {"incident_id": 2072})
    monkeypatch.setattr(evalrun, "_make_engine", make_engine)
    monkeypatch.setattr(evalrun, "_driver_read", driver_read)
    monkeypatch.setattr(evalrun, "_deadline_stop", lambda *a: nullcontext())
    monkeypatch.setattr(evalrun, "drive_approvals", drive)
    monkeypatch.setattr(evalrun, "end_evaluation", lambda *a, **kw: True)
    monkeypatch.setattr(evalrun, "_end_receipt", lambda iid, settled, fixed=False: {"incident_id": iid,
                                                                                   "settled": settled})
    monkeypatch.setattr(sys, "stdin", StringIO("drive\ndrive\nend\n"))
    args = SimpleNamespace(reservation="run-owner", case="compound-C3", target="shop-stock",
                           signal="pool_exhaustion", wait=100, operator=True, fixture_uids=None)
    arm = {"arm_id": "off", "strategy": "adaptive", "rag": "off", "roles": {}}
    monkeypatch.setattr(evalrun, "build_cfg", lambda arm, **kw: SimpleNamespace(
        autonomy=SimpleNamespace(max_minutes=45)))
    assert evalrun._run_cli_driver(args, arm, Settings(hubble_relay="relay:80")) == 0
    # Both fresh drive engines collected with the fixture flows and the lease-scoped executor.
    assert seen == [(True, "executor"), (True, "executor")]
    assert all(call[3] == {"evaluation_incident": 2072} for call in service.calls)
    out = [json.loads(line.removeprefix(evalrun.RESULT_PREFIX)) for line in capsys.readouterr().out.splitlines()
           if line.startswith(evalrun.RESULT_PREFIX)]
    assert out[-1]["command"] == "end"
