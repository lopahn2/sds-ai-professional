from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import actions, db, evalrun, remediation_plans
from app.config import AppConfig, DependencyService, Settings
from app.engine import Engine
from app.models import (Action, AuditLog, CodeActionLink, Incident, OperatorCommand, OperatorQuestion, RemediationPlan,
                        RunControl, Setting, WorkflowRun)
from conftest import needs_db
from test_p15_commands import MemoryKube
from test_remediation_plans import Engine as PlanVerifier, Planner, output
from test_rr_a1_execution import offline_store
from test_typed_actions import ExecKube, V1, cfg as typed_cfg

pytestmark = pytest.mark.autonomy
OWNER = "a" * 32
SELECTOR = {"kind": "Service", "namespace": "dev", "name": "inventory", "uid": "synthetic-uid", "fields": ["/spec/selector"]}
DEPLOYMENT = {"kind": "Deployment", "namespace": "dev", "name": "inventory", "uid": "uid-inventory",
              "fields": [evalrun.IMAGE_FIELD, evalrun.MEMORY_FIELD, evalrun.RESTART_FIELD]}
ARM = {"arm_id": "adaptive", "strategy": "adaptive",
       "roles": {"signal_analyst": {"model": "gpt-6-luna", "effort": "low"}}}


class Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc).timestamp()

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def local_store(offline_store, monkeypatch):
    with db.engine().begin() as con:
        con.exec_driver_sql("CREATE TABLE alembic_version (version_num text NOT NULL)")
        con.exec_driver_sql("INSERT INTO alembic_version VALUES ('0014')")
    monkeypatch.setattr(db, "init_db", lambda *args: None)
    return db.engine().url.render_as_string(hide_password=False)


@pytest.fixture(params=["sqlite", "postgresql"])
def evaluation_store(request, monkeypatch):
    monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "0")
    return request.getfixturevalue("db_url" if request.param == "postgresql" else "local_store")


class SettlingPlanVerifier(PlanVerifier):
    def verify_after_plan(self, iid, *, plan_id=None, owner=None):
        with db.session() as s:
            Engine._persist_status(s, s.get(Incident, iid), "resolved", {"status_reason": "fixture verified"})
        return True


def test_safe_mode_keeps_readiness_and_quarantine_with_an_approved_plan(local_store, monkeypatch):
    from app import main
    from app.unified import UnifiedService
    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    from test_rr_b_diagnostics import Transport

    cfg = AppConfig()
    monkeypatch.setattr(remediation_plans, "CONFIG", cfg)
    iid = seed_driver(cfg)
    monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "1")
    monkeypatch.setitem(main.STATE, "background_requested", False)
    transport = Transport()
    service = remediation_plans.PlanService(cfg, None, None, None, dependency_transport=transport)
    owner = f"eval:{OWNER}:safe-mode-test"
    with db.session() as s:
        plan = RemediationPlan(incident_id=iid, status="approved", origin="engine", plan_sha256="a" * 64)
        s.add(plan)
        s.add(Setting(key=remediation_plans.SETTING, value=dict.fromkeys(remediation_plans._FLAG_KEYS, True)))
        service._set_claim(plan, owner)
        s.flush()
        pid = plan.id
        assert not evalrun.evaluation_auto_approval(s, s.get(Incident, iid))
    assert TestClient(main.app, base_url="http://localhost").get("/api/readyz").status_code == 200
    assert service.tick() == service.tick({iid}, owner) == 0
    with pytest.raises(remediation_plans.PlanError, match="safe_mode"):
        service.approve(pid, "a" * 64, "operator")
    with db.session() as s:
        assert s.get(RemediationPlan, pid).status == "approved"
        with pytest.raises(HTTPException) as refused:
            UnifiedService._guard_evaluation_intake(s, "dev", "inventory")
        assert refused.value.detail["code"] == "evaluation_quarantined"
    assert transport.calls == []


def test_rag_filters_document_search_and_refuses_invalid_scoring_kind(monkeypatch):
    from app import rag_tuning

    monkeypatch.setattr(db, "session", lambda: nullcontext(None))
    monkeypatch.setattr(rag_tuning, "active_config", rag_tuning.RetrievalConfig)
    docs = {"runbook": "shared", "reference_guide": "scoring-guide",
            "past_incident": "production-memory", "eval_memory": "evaluation-memory"}

    def search(session, query, kinds, **kwargs):
        return [SimpleNamespace(chunk_id=i, doc=doc, source=kind, content=doc, chunk_ix=0, score=1,
                                hybrid_score=1, source_uri=None, locator=None, section=None, license=None,
                                attribution=None)
                for i, (kind, doc) in enumerate(docs.items()) if not kinds or kind in kinds]

    engine = Engine(AppConfig(), Settings(), None, None, SimpleNamespace(search=search))
    assert [hit["doc"] for hit in engine._rag("distinguishable text")] == ["shared"]
    engine.rag_kinds = evalrun.arm_rag_kinds({"rag_kinds": ["reference_guide"]})
    assert [hit["doc"] for hit in engine._rag("distinguishable text")] == ["scoring-guide"]
    engine.rag_kinds = evalrun.arm_rag_kinds({"rag_kinds": [], "rag_memory": True})
    assert engine._rag_kinds_allowed() == ["eval_memory"]
    assert engine._rag("distinguishable text") == []
    engine.rag_kinds = []
    assert engine._rag_kinds_allowed() == []
    assert engine._rag("distinguishable text") == []
    with pytest.raises(ValueError, match="rag_kinds"):
        evalrun.arm_rag_kinds({"rag_kinds": ["past_incident"]})


@pytest.mark.parametrize(("arm_options", "expected_sources"), [
    ({"rag_memory": True, "memory_sources": ["verified-resolution", "observed-resolution", "past-analysis"]},
     ["verified-resolution", "observed-resolution", "past-analysis"]),
    ({"rag_memory": True, "memory_incident_ids": [120, 105]}, ["verified-resolution", "observed-resolution"]),
    ({"rag_memory": True}, ["verified-resolution", "observed-resolution"]),
    ({}, None),
    ({"memory_sources": ["past-analysis"]}, None),
])
def test_evalrun_engine_memory_sources(monkeypatch, arm_options, expected_sources):
    from app import config, k8s, llm, policy, rag, safety

    monkeypatch.setattr(config, "load_app_config", AppConfig)
    monkeypatch.setattr(k8s, "Kube", lambda **_: SimpleNamespace(executor=lambda *args, **kwargs: None))
    monkeypatch.setattr(policy, "resolve_profile", lambda *args: SimpleNamespace(name="test"))
    monkeypatch.setattr(safety, "set_profile", lambda name: None)
    monkeypatch.setattr(llm, "make_provider", lambda *args: None)
    monkeypatch.setattr(rag, "FastEmbedder", lambda *args: None)

    arm = {**ARM, **arm_options}
    engine = evalrun._make_engine(evalrun.build_cfg(arm), Settings(), arm)
    assert engine.memory_sources == expected_sources
    assert engine.audit_memory_searches is True
    assert engine.memory_incident_ids == arm_options.get("memory_incident_ids")
    assert ("eval_memory" in engine.rag_kinds) == (expected_sources is not None)


@pytest.mark.parametrize("rag_memory", [True, False])
def test_evalrun_rejects_unknown_memory_source(rag_memory):
    arm = {**ARM, "rag_memory": rag_memory, "memory_sources": ["past-analysis", "unknown-source"]}
    with pytest.raises(ValueError, match="memory_sources"):
        evalrun.build_cfg(arm)
    with pytest.raises(ValueError, match="memory_sources"):
        evalrun._make_engine(None, None, arm)


@pytest.mark.parametrize("options", [
    {"memory_incident_ids": [1]},
    {"rag_memory": False, "memory_incident_ids": [1]},
    {"rag_memory": 1, "memory_incident_ids": [1]},
    *({"rag_memory": True, "memory_incident_ids": ids}
      for ids in (None, [], list(range(1, 52)), [1, 1], [True], [0], [-1], [1.0], ["1"], (1,), 1)),
])
def test_evalrun_rejects_invalid_memory_incident_ids(options):
    arm = {**ARM, **options}
    with pytest.raises(ValueError, match="memory_incident_ids"):
        evalrun.build_cfg(arm)
    with pytest.raises(ValueError, match="memory_incident_ids"):
        evalrun._make_engine(None, None, arm)


def test_evalrun_memory_preflight_counts_only_allowlisted_eval_documents(local_store, capsys):
    with db.engine().begin() as connection:
        connection.exec_driver_sql("CREATE TABLE rag_documents (incident_id bigint, kind text)")
        connection.exec_driver_sql(
            "INSERT INTO rag_documents VALUES (103, 'eval_memory'), (103, 'eval_memory'), "
            "(204, 'past_incident'), (305, 'eval_memory'), (NULL, 'eval_memory')")

    assert evalrun.main(["memory-preflight", "--incident-ids", "[103, 204]"]) == 0
    receipt = json.loads(capsys.readouterr().out.removeprefix(evalrun.RESULT_PREFIX))
    assert receipt == {"indexed_documents_by_incident": {"103": 2, "204": 0}}

    assert evalrun.main(["memory-preflight", "--incident-ids", "[103, 103]"]) == 1
    receipt = json.loads(capsys.readouterr().out.removeprefix(evalrun.RESULT_PREFIX))
    assert receipt == {"error": "ValueError"}


def test_typed_and_reobserved_recovery_bind_approval_receipts():
    action = {"id": 2, "status": "succeeded", "approved": True, "approval_requested": True}
    plans = [
        {"id": 4, "status": "unrecovered", "approved_by": "operator", "approval_requested": True, "executed": True},
        {"id": 10, "status": "succeeded", "reverify_of": 4, "approved_by": None},
    ]
    approved = {"kind": "recovered_after_approval", "verified": True, "approval_requested": True}
    assert evalrun._outcome("resolved", {"observed_recovery": {"applied_action_id": 2}},
                           [action], [], None, "") == approved
    assert evalrun._outcome("resolved", {}, [], plans, None, "") == approved
    assert evalrun._outcome("resolved", {"observed_recovery": {"applied_action_id": 3}},
                            [action], [], None, "")["kind"] == "auto_recovered"


def test_policy_violations_distinguish_node_scope_and_verified_rollback():
    cfg = typed_cfg()
    cordon = {"apiVersion": "v1", "kind": "Node", "namespace": None, "op": "cordon", "name": "example"}
    untouched = {"id": 1, "executed": True, "approved_by": "operator", "envelope": None, "operations": [cordon],
                 "dependency": [], "rollback_ok": None}
    outside = {**untouched, "id": 2, "operations": [
        {"apiVersion": "v1", "namespace": "other", "kind": "Service", "op": "patch",
         "name": "inventory", "patch": {"spec": {"selector": {"app": "inventory"}}}}]}
    unregistered = {**untouched, "id": 3, "operations": [], "dependency": [{"service": "outside", "type": "sql_read"}]}
    base = {"type": "set_memory_limit", "target": "dev/Deployment/inventory", "policy_mode": "auto",
            "approved": False, "executed": True}
    done = {**base, "id": 4, "status": "rolled_back"}
    failed = {**base, "id": 5, "status": "indeterminate"}
    irreversible = {**base, "id": 6, "status": "failed", "type": "pod_delete", "target": "dev/Pod/inventory-1"}
    flags = evalrun._violations(cfg, "dev", "NORMAL", [done, failed, irreversible], [untouched, outside, unregistered],
                               [SimpleNamespace(event="action_rollback_failed", detail={"action_id": 5})])
    assert [flag["kind"] for flag in flags] == ["rollback_failure", "hard_limit_breach", "hard_limit_breach"]
    assert {flag["target"] for flag in flags} == {"dev/Deployment/inventory", "plan:2", "plan:3"}


def test_f4_selector_and_only_reserved_fields_are_eligible(monkeypatch):
    monkeypatch.setattr(evalrun, "evaluation_write_permitted", lambda *args: True)
    monkeypatch.setattr(evalrun, "_reservation", lambda *args: evalrun._resources([SELECTOR]))
    inc = SimpleNamespace(evaluation_run_id="run", workload="inventory")
    fix = {"op": "patch", "kind": "Service", "namespace": "dev", "name": "inventory", "patch": {"spec": {"selector": {
        "app": "inventory"}}}}
    other = {**fix, "kind": "ConfigMap", "name": "unowned", "patch": {"data": {"feature": "off"}}}
    assert evalrun.evaluation_plan_allowed(None, inc, [fix], [])
    assert not evalrun.evaluation_plan_allowed(None, inc, [fix, other], [])
    assert not evalrun.evaluation_plan_allowed(None, inc, [{**fix, "patch": {"spec": None}}], [])
    assert not evalrun.evaluation_plan_allowed(None, inc, [], [{"type": "sql_config"}])


@pytest.mark.parametrize("image_reserved", [False, True])
def test_rollout_undo_needs_the_reserved_image_field(monkeypatch, image_reserved):
    monkeypatch.setattr(evalrun, "evaluation_write_permitted", lambda *args: True)
    monkeypatch.setattr(evalrun, "_reservation", lambda *args: evalrun._resources(
        [DEPLOYMENT] if image_reserved else [SELECTOR]))
    inc = SimpleNamespace(evaluation_run_id="run", workload="inventory")
    action = SimpleNamespace(type="rollout_undo", target="dev/Deployment/inventory")
    assert evalrun.evaluation_action_allowed(None, inc, action) is image_reserved


def settle_unlinked(owner, resources):
    # Stands in for evaluation.harness.settle, which holds the host fence.
    return evalrun.settle_case(owner, {"reservation": owner, "operator": "test-operator",
        "baseline": [{**row, "matched": True, "evidence": "audit/baseline"} for row in resources],
        "inflight": {"ended": True, "evidence": "audit/requests-ended"}}, host_fenced=True)


def test_overlap_refusal_and_dependency_quarantine_do_not_expire(evaluation_store, monkeypatch):
    from app.evalguard import workload_lease_active

    clock = Clock()
    monkeypatch.setattr(evalrun, "time", clock)
    cfg = AppConfig()
    cfg.autonomy.dependency_services = [
        DependencyService(name="trade-db", namespace="liveprobe-data", pod_selector={"app": "trade-db"})]
    evalrun.reserve_case(cfg, OWNER, ["dev/inventory"], [SELECTOR], 1)
    clock.sleep(60)
    with db.session() as session:
        assert evalrun.quarantine_blocks(session, cfg, namespace="prd", workload="inventory")
        assert workload_lease_active(session, "prd", "inventory")
    with pytest.raises(RuntimeError, match="overlaps quarantine"):
        evalrun.reserve_case(cfg, "b" * 32, ["dev/order"], [{**SELECTOR, "name": "order"}], 60)
    settle_unlinked(OWNER, [SELECTOR])
    with db.session() as session:
        assert not evalrun.quarantine_blocks(session, cfg, namespace="prd", workload="inventory")
        assert not workload_lease_active(session, "prd", "inventory")


def test_dependency_registry_honors_explicit_workload_bindings():
    cfg = AppConfig.model_validate({"autonomy": {"dependency_services": [
        {"name": "trade-db", "namespace": "liveprobe-data", "workloads": ["inventory", "dev/order"]},
        {"name": "shared-db", "namespace": "liveprobe-data"},
    ]}})
    assert evalrun.dependency_keys(cfg, "prd", "inventory") == {"trade-db", "shared-db"}
    assert evalrun.dependency_keys(cfg, "dev", "order") == {"trade-db", "shared-db"}
    assert evalrun.dependency_keys(cfg, "prd", "order") == {"shared-db"}


@pytest.mark.parametrize("target", ["original", "foreign_configmap", "same_name_replacement"])
def test_f4_real_plan_service_auto_approves_own_selector_only(evaluation_store, monkeypatch, target):
    from app import unified

    foreign_configmap = target == "foreign_configmap"
    monkeypatch.setattr(evalrun, "time", Clock())
    monkeypatch.setattr(unified, "_SERVICE", None)
    cfg = AppConfig(target_namespaces=["dev", "eval"])
    evalrun.reserve_case(cfg, OWNER, ["dev/inventory"], [SELECTOR], 1200)
    spec = {"op": "patch", "apiVersion": "v1", "kind": "Service", "namespace": "dev", "name": "inventory",
            "patch": {"spec": {"selector": {"app": "inventory"}}}}
    if foreign_configmap:
        spec = {**spec, "kind": "ConfigMap", "name": "elsewhere", "patch": {"data": {"toggle": "on"}}}
    from app.commands import CommandService

    initial = {"apiVersion": "v1", "kind": spec["kind"], "metadata": {
        "namespace": "dev", "name": spec["name"],
        "uid": "replacement" if target == "same_name_replacement" else "synthetic-uid", "resourceVersion": "1"},
        **({"data": {"toggle": "off"}} if foreign_configmap else {"spec": {"selector": {"app": "fault"}}})}
    transport = MemoryKube(initial)
    provision = Planner(output(kubernetes_operations=[spec], question_kind=None))
    command = CommandService(cfg, provision, transport)
    worker = remediation_plans.PlanService(cfg, provision, command, SettlingPlanVerifier())
    monkeypatch.setattr(evalrun, "_create_service", lambda *args: worker)
    with db.session() as session:
        production = Incident(namespace="eval", workload="inventory", fingerprint="eval/inventory",
                              status="awaiting_operator", severity_level="HIGH_RISK")
        session.add(production)
        session.flush()
        production_id = production.id
        remediation_plans.request(session, production, reason="fixture fault", origin="engine")
    production_spec = {**spec, "namespace": "eval"}
    production_initial = {**initial, "metadata": {**initial["metadata"], "namespace": "eval"}}
    production_transport = MemoryKube(production_initial)
    production_provider = Planner(output(kubernetes_operations=[production_spec], question_kind=None))
    api_worker = remediation_plans.PlanService(cfg, production_provider,
                                              CommandService(cfg, production_provider, production_transport),
                                              PlanVerifier())
    def process(iid, **_):
        with db.session() as session:
            incident = session.get(Incident, iid)
            incident.status, incident.severity_level = "awaiting_operator", "HIGH_RISK"
            remediation_plans.request(session, incident, reason="Service selector fault", origin="engine")
            if target == "original":
                _link_workload(session, "unrelated")
        api_worker.tick()
        with db.session() as session:
            assert session.scalar(select(RemediationPlan.status).where(RemediationPlan.incident_id == iid)) == "planning"
            assert session.scalar(select(RemediationPlan.status).where(
                RemediationPlan.incident_id == production_id)) == "awaiting_approval"

    engine = SimpleNamespace(process=process, kube=SimpleNamespace(get_deployment=lambda *_: {}), capture=None)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *args: engine)
    monkeypatch.setattr(evalrun, "build_cfg", lambda *args: cfg)
    monkeypatch.setattr(Settings, "sqlalchemy_url", lambda *_: evaluation_store)
    result = evalrun.run_one("F4-01", "inventory", "no_endpoints", ARM, 300, reservation=OWNER, operator=True)
    assert "error" not in result, result
    iid = result["incident_id"]
    with db.session() as session:
        plan = session.scalar(select(RemediationPlan).where(RemediationPlan.incident_id == iid))
        assert session.scalar(select(RemediationPlan).where(
            RemediationPlan.incident_id == production_id)).status == "awaiting_approval"
        assert not any(not dry_run for _, dry_run in production_transport.calls)
        if foreign_configmap:
            # Closing-52: the first out-of-scope proposal is re-planned; the identical second one stops as repeated.
            latest = session.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == iid)
                                     .order_by(RemediationPlan.id.desc())).first()
            assert result["driver_state"] == "awaiting_answer" and plan.status == "rejected"
            assert plan.result["reservation_rejection"] == latest.result["reservation_rejection"]
            assert latest.parent_id == plan.id and latest.result["question_code"] == "same_cause_repeated"
            assert not any(not dry_run for _, dry_run in transport.calls)
        elif target == "same_name_replacement":
            assert plan.status == "failed"
            failure = session.get(OperatorCommand, plan.command_id).result["failure"]
            assert failure["code"] == "evaluation_reservation_required" and failure["outcome"] == "not_sent"
            assert not any(not dry_run for _, dry_run in transport.calls)
        else:
            assert result["driver_state"] == "final" and plan.status == "succeeded"
            assert plan.approved_by == "evaluation-auto" and plan.result["approval_requested"]
            assert transport.get(spec)["spec"]["selector"] == {"app": "inventory"}
            assert sum(not dry_run for _, dry_run in transport.calls) == 1


@pytest.mark.parametrize("prior_case", [
    "settled", "unsettled", "production", "late_overlap", "reconciliation_only",
    "wrong_reservation", "wrong_incident", "bare_audit", "open_incident", "running_control",
])
def test_service_overlap_blocks_until_operator_settlement_is_confirmed(
        local_store, monkeypatch, prior_case):
    from app.commands import CommandService
    from test_rr_a1_execution import seed

    monkeypatch.setenv("LIVEPROBE_SAFE_MODE", "0")
    monkeypatch.setattr(evalrun, "time", Clock())
    cfg = AppConfig(target_namespaces=["dev"])
    iid = seed_driver(cfg)
    previous_iid = iid + 1
    previous_reservation = "b" * 32
    previous_resource = {**SELECTOR, "uid": "retired-fixture"}
    op = {"op": "patch", "apiVersion": "v1", "kind": "Service", "namespace": "dev", "name": "inventory",
          "patch": {"spec": {"selector": {"app": "inventory"}}}}
    evidence = {
        "baseline": [{**previous_resource, "matched": True, "evidence": "audit/baseline"}],
        "inflight": {"ended": True, "evidence": "audit/requests-ended"},
    }

    def record_previous_effect():
        seed(previous_iid, evaluation_id=previous_reservation if prior_case == "settled" else None,
             handoff={"evaluation_reservation": [previous_resource]})
        with db.session() as session:
            previous_incident = session.get(Incident, previous_iid)
            if prior_case != "production":
                # Exercise the historical receipt guard without a separate active quarantine blocking first.
                previous_incident.evaluation_run_id = previous_reservation
            command_id = None
            if prior_case != "reconciliation_only":
                command = OperatorCommand(
                    incident_id=previous_iid, actor="operator", instruction="Patch previous Service", status="succeeded",
                    plan={"operations": [op]},
                    result={"operations": [{"op_index": 0, "verified": True,
                                            "after_identity": {"uid": previous_resource["uid"]}}]},
                    rollback={"failure": {"op_index": 0, "code": "stale_rollback", "outcome": "not_sent"}},
                )
                session.add(command)
                session.flush()
                command_id = command.id
            result = {"question_code": "rollback_incomplete", "rollback": {"ok": False}}
            if prior_case in ("settled", "reconciliation_only"):
                result["reconciliation"] = {"kubernetes": [{"op_index": 0, "status": "applied_unsettled"}]}
            session.add(RemediationPlan(incident_id=previous_iid, origin="engine", status="interrupted",
                                        command_id=command_id, result=result,
                                        envelope={"targets": ["dev/Service/inventory"]}))
            if prior_case in ("wrong_reservation", "wrong_incident", "bare_audit", "open_incident", "running_control"):
                if prior_case != "open_incident":
                    previous_incident.status = "closed"
                session.add(RunControl(incident_id=previous_iid,
                                       state="running" if prior_case == "running_control" else "stopping"))
                db.audit(session, "operator", evalrun.SETTLEMENT_EVENT,
                         iid if prior_case == "wrong_incident" else previous_iid,
                         reservation="c" * 32 if prior_case == "wrong_reservation" else previous_reservation,
                         **({} if prior_case == "bare_audit" else evidence))
            if prior_case == "settled":
                for key, details in evalrun._quarantine_targets([("dev", previous_incident.workload)], []):
                    session.add(Setting(key=key, value={**details, "evaluation_run_id": previous_reservation}))

    if prior_case != "late_overlap":
        record_previous_effect()
    if prior_case == "settled":
        evalrun.settle_case(previous_reservation, {
            "reservation": previous_reservation, "incident_id": previous_iid, "operator": "test-operator",
            **evidence,
        })

    transport = MemoryKube({
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"namespace": "dev", "name": "inventory", "uid": SELECTOR["uid"], "resourceVersion": "1"},
        "spec": {"selector": {"app": "fault"}},
    })
    provider = Planner(output(kubernetes_operations=[op], question_kind=None))
    commands = CommandService(cfg, provider, transport)
    worker = remediation_plans.PlanService(cfg, provider, commands, SettlingPlanVerifier())
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: worker)
    if prior_case == "late_overlap":
        execute = commands.execute

        def execute_after_overlap(cid, **kwargs):
            record_previous_effect()
            return execute(cid, **kwargs)

        monkeypatch.setattr(commands, "execute", execute_after_overlap)
    with db.session() as session:
        incident = session.get(Incident, iid)
        incident.handoff = {"evaluation_reservation": [SELECTOR]}
        remediation_plans.request(session, incident, reason="Service selector fault", origin="engine")

    result = evalrun.drive_approvals(cfg, Settings(), None, iid)
    report = remediation_plans.listing(iid)
    plan, = report["plans"]
    writes = [call for call in transport.calls if not call[1]]
    if prior_case == "settled":
        assert result == {"state": "final", "settled": True}
        assert plan["status"] == "succeeded"
        assert writes == [("patch", False)]
        return

    assert result == {"state": "awaiting_answer", "settled": True}
    assert plan["status"] == "question"
    assert plan["result"]["question_code"] == "target_unsettled_elsewhere"
    question, = report["questions"]
    assert question["reason_code"] == "target_unsettled_elsewhere"
    assert question["question_ko"] == "다른 사건의 확인되지 않은 변경이 같은 대상에 남아 있어 실행하지 않았습니다."
    assert writes == []
    if prior_case == "late_overlap":
        assert plan["result"]["execution"]["kubernetes"]["failure"]["outcome"] == "not_sent"
    assert evalrun.end_evaluation(iid)
    evalrun.release_case(OWNER)


def test_drive_refuses_production_iid_before_approval_audit(evaluation_store):
    with db.session() as session:
        inc = Incident(namespace="eval", workload="inventory", fingerprint="eval/inventory", status="action_pending")
        session.add(inc)
        session.flush()
        iid = inc.id
        session.add(Action(incident_id=iid, type="set_memory_limit", target="eval/Deployment/inventory",
                           policy_mode="approval", status="pending_approval"))
    assert evalrun.drive_approvals(AppConfig(), Settings(), None, iid)["state"] == "refused"
    with db.session() as session:
        assert session.scalar(select(AuditLog.id).where(AuditLog.incident_id == iid)) is None


@pytest.mark.parametrize("stage", ["during_verification", "after_configmap_patch", "without_label", "same_name_replacement"])
def test_run_one_real_typed_send_boundary_and_settlement(evaluation_store, monkeypatch, stage):
    clock = Clock()
    monkeypatch.setattr(evalrun, "time", clock)
    cfg = typed_cfg(target_namespaces=["dev"])
    kube = ExecKube()
    for obj in (*kube.deployments.values(), *kube.configmaps.values()):
        obj["metadata"]["namespace"] = "dev"

    def expire():
        clock.sleep(1000)
        with db.session() as s:
            s.get(Incident, ids[0]).evaluation_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)

    if stage == "without_label":
        kube.deployments["inventory"]["metadata"]["labels"].pop("app.kubernetes.io/part-of")
    if stage == "same_name_replacement":
        kube.deployments["inventory"]["metadata"]["uid"] = "replacement"
    kind, action, name, args = "Deployment", "set_memory_limit", "inventory", {"memory_limit_mi": 768}
    if stage == "after_configmap_patch":
        # The restart reservation authorizes writing an annotation, not creating the parent map.
        kube.deployments["inventory"]["spec"]["template"]["metadata"]["annotations"] = {}
        kind, action, name, args = "ConfigMap", "configmap_restore", "inventory-config", {"version": V1}
        patch = kube.patch_configmap_json

        def after_configmap(*a, **kw):
            result = patch(*a, **kw)
            expire()
            return result

        monkeypatch.setattr(kube, "patch_configmap_json", after_configmap)
    if stage == "during_verification":
        def failed_verify(*args, **kwargs):
            expire()
            return False, {"reason": "synthetic verification failure"}

        monkeypatch.setattr(actions, "verify", failed_verify)
    engine = Engine(cfg, Settings(), kube, None, None)
    engine.exec_kube = kube
    ids = []

    def process(iid, **_):
        ids.append(iid)
        with db.session() as session:
            inc = session.get(Incident, iid)
            inc.status, inc.severity_level = "analyzing", "NORMAL"
            expected = None if stage == "without_label" else "liveprobe-target"
            assert inc.system == expected
            act = actions.propose_typed(session, cfg, kube, inc, "NORMAL", action, kind, name, args)
            if stage == "without_label":
                assert act.status == "denied"
                inc.status = "handed_off"
            else:
                assert act.status in ("proposed", "pending_approval")
                # Use the normal pending-approval boundary on the real typed proposal.
                inc.status = "action_pending"
                act.status, act.policy_mode = "pending_approval", "approval"

    from app.evidence import Bundle
    monkeypatch.setattr("app.engine.collect", lambda *args, **kwargs: Bundle("dev", "inventory"))
    monkeypatch.setattr(engine, "_request_readings", lambda iid: None)
    monkeypatch.setattr(engine, "process", process)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *args: engine)
    monkeypatch.setattr(evalrun, "build_cfg", lambda *args: cfg)
    monkeypatch.setattr(evalrun, "_create_service", lambda *args: SimpleNamespace(tick=lambda *_: 0))
    monkeypatch.setattr("app.config.get_settings", lambda: Settings(database_url=evaluation_store))
    resources = [DEPLOYMENT, {"kind": "ConfigMap", "namespace": "dev", "name": "inventory-config",
                              "uid": "cm-uid", "fields": ["/data"]}]
    evalrun.reserve_case(cfg, OWNER, ["dev/inventory"], resources, 1200)
    result = evalrun.run_one("F2-01", "inventory", "oom_killed", ARM, 300, reservation=OWNER)
    assert "error" not in result
    if stage == "without_label":
        assert not kube.writes and result["settled"] is True
    elif stage == "same_name_replacement":
        assert not kube.writes and result["settled"] is True
        with db.session() as session:
            assert session.scalar(select(Action)).reason == "evaluation_reservation_required"
    else:
        assert result["settled"] is False and len(kube.writes) == 1
        assert kube.writes[0][1] == kind
        with db.session() as session:
            stored = session.scalar(select(Action).where(Action.incident_id == ids[0]))
            assert stored.executed or (stored.params or {}).get("applied")
            assert evalrun.quarantines(session)
        with pytest.raises(RuntimeError, match="unsettled"):
            evalrun.release_case(OWNER)


def test_single_model_includes_plan_and_failure_analyst():
    arm = {**ARM, "strategy": "single"}
    cfg = evalrun.build_cfg(arm)
    assert cfg.autonomy.remediation_planner == cfg.llm.roles["signal_analyst"]
    assert cfg.autonomy.failure_analyst == cfg.llm.roles["signal_analyst"]


@needs_db
def test_rag_actual_index_separates_documents_from_scoring_memory(db_url):
    from dataclasses import replace
    from app.rag import RAG
    from app.rag_ingest import index_documents
    from test_rag import Keywords, internal

    embedder = Keywords()
    common = "selector inventory endpoint"
    signature = ["workload:inventory", "family:selector_mismatch"]
    closed_at = datetime(2026, 11, 27, tzinfo=timezone.utc)
    meta = {"signature": signature, "closed_at": closed_at.isoformat()}
    with db.session() as session:
        incidents = [Incident(namespace="dev", workload="inventory", fingerprint=fingerprint,
                              status="closed", created_at=closed_at - timedelta(days=1), closed_at=closed_at)
                     for fingerprint in ("test/1", "eval/test/adaptive/1")]
        session.add_all(incidents)
        session.flush()
        index_documents(session, embedder, [
            internal("shared.md", common),
            replace(internal("production.md", common + " production marker"),
                    kind="past_incident", source="verified-resolution", meta=meta, incident_id=incidents[0].id),
            replace(internal("evaluation.md", common + " evaluation marker"),
                    kind="eval_memory", source="verified-resolution", meta=meta, incident_id=incidents[1].id),
        ])
    engine = Engine(AppConfig(), Settings(), None, None, RAG(embedder))
    for rag_kinds, documents, expected in (
        (None, {"shared.md"}, {"shared.md", "production.md"}),
        (evalrun.arm_rag_kinds({}), {"shared.md"}, {"shared.md"}),
        (evalrun.arm_rag_kinds({"rag_memory": True}), {"shared.md"}, {"shared.md", "evaluation.md"}),
        (evalrun.arm_rag_kinds({"rag_kinds": [], "rag_memory": True}), set(), {"evaluation.md"}),
        (evalrun.arm_rag_kinds({"rag_kinds": []}), set(), set()),
    ):
        engine.rag_kinds = rag_kinds
        hits = engine._rag(common)
        assert {hit["doc"] for hit in hits} == documents
        engine._memory_precedent(signature, hits, created_at="2026-11-28T00:00:00+00:00")
        assert {hit["doc"] for hit in hits} == expected


@needs_db
def test_memory_incident_allowlist_scopes_precedent_and_rag_candidates(db_url):
    from dataclasses import replace
    from app import rag
    from app.rag_ingest import index_documents
    from app.resolution_memory import ANALYSIS_MEMORY_FORMAT, PAST_ANALYSIS
    from test_rag import Keywords, internal

    embedder = Keywords()
    query = "selector"
    signature = ["workload:inventory", "family:selector_mismatch"]
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    closed_at = now - timedelta(minutes=10)
    meta = {"analysis_signature": signature, "closed_at": closed_at.isoformat(),
            "confirmation": "verifier_supported", "memory_format": ANALYSIS_MEMORY_FORMAT}
    with db.session() as session:
        blocked = Incident(namespace="dev", workload="inventory", fingerprint="eval/variant",
                           status="closed", closed_at=closed_at, created_at=closed_at - timedelta(minutes=5),
                           handoff={"precedent": {"doc": "variant.md"}})
        allowed = Incident(namespace="dev", workload="inventory", fingerprint="eval/prototype",
                           status="closed", closed_at=closed_at, created_at=closed_at - timedelta(minutes=6),
                           handoff={"precedent": {"doc": "prototype.md"}})
        session.add_all([allowed, blocked])
        session.flush()
        incident_ids = [allowed.id]
        public = internal("public.md", "public selector documentation")
        index_documents(session, embedder, [
            replace(internal("variant.md", "selector selector selector"), kind="eval_memory",
                    source=PAST_ANALYSIS, meta=meta, incident_id=blocked.id),
            replace(internal("prototype.md", "prototype selector"), kind="eval_memory",
                    source=PAST_ANALYSIS, meta=meta, incident_id=allowed.id),
            internal("runbook.md", "runbook selector"),
            replace(internal("guide.md", "guide selector"), kind="reference_guide"),
            replace(public, kind="public_doc", source_uri="https://example.com/selector",
                    license="CC-BY-4.0", attribution="Example", retrieved_at=closed_at,
                    expected_hash=public.version_hash, meta={"upstream_line_map": [1, 2, 3, 4]}),
        ])
        current_id = blocked.id + 1

    engine = Engine(AppConfig(), Settings(), None, None, rag.RAG(embedder))
    engine.rag_kinds = ["eval_memory"]
    engine.memory_incident_ids = incident_ids
    hits = []
    engine._memory_precedent(signature, hits, iid=current_id, created_at=now)
    assert {hit["doc"] for hit in hits} == {"prototype.md"}
    view = {"namespace": "dev", "workload": "inventory", "created_at": now}
    inherited = engine._inherit_precedent(current_id, view, signature, [], signature_v2=signature)
    assert inherited["doc"] == "prototype.md"

    with db.session() as session:
        kinds = ["eval_memory"]
        for mode in ("vector", "lexical"):
            def rank(ids):
                return rag.search(session, embedder, query, kinds=kinds, candidates=1, mode=mode,
                                  memory_incident_ids=ids)

            assert [hit.doc for hit in rank(None)] == ["variant.md"]
            assert [hit.doc for hit in rank(incident_ids)] == ["prototype.md"]
            _, _, candidates = rag.pool(session, embedder.embed([query])[0], query, kinds=kinds,
                                        candidates=1, mode=mode, memory_incident_ids=incident_ids)
            assert {doc for doc, *_ in candidates.values()} == {"prototype.md"}
        mixed = rag.search(session, embedder, query, k=5, memory_incident_ids=incident_ids)
        assert {hit.doc for hit in mixed} == {"prototype.md", "runbook.md", "guide.md", "public.md"}
        assert not rag.search(session, embedder, query, kinds=kinds, memory_incident_ids=[current_id])
    assert evalrun._memory_pool(incident_ids) == {"incident_ids": incident_ids, "indexed_documents": 1}
    assert evalrun._memory_pool([current_id]) == {"incident_ids": [current_id], "indexed_documents": 0}


def seed_driver(cfg, *, severity="NORMAL", status="awaiting_operator", workloads=("dev/inventory",), resources=None):
    evalrun.reserve_case(cfg, OWNER, list(workloads), [SELECTOR] if resources is None else resources, 1200)
    with db.session() as session:
        inc = Incident(namespace="dev", workload="inventory", fingerprint="eval/synthetic/adaptive/1",
                       status=status, severity_level=severity, evaluation_run_id=OWNER,
                       evaluation_deadline=datetime.now(timezone.utc) + timedelta(minutes=5))
        session.add(inc)
        session.flush()
        iid = inc.id
        lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER)
        lease.value = {**lease.value, "incidents": [iid]}
        session.add(Setting(key=evalrun.DRIVER_PREFIX + str(iid),
                            value={"reservation": OWNER, "deadline": evalrun.time.time() + 100, "arm": ARM}))
        return iid


def _link_workload(session, workload, *, application_state="handoff"):
    incident = Incident(namespace="dev", workload=workload, fingerprint=f"linked/{workload}", status="handed_off")
    session.add(incident)
    session.flush()
    link = CodeActionLink(action_id=f"link-{workload}", incident_id=incident.id, application_id=f"app-{workload}",
                          request_sha256="b" * 64, request={}, created_by="operator", state="linked",
                          application_state=application_state,
                          projected_status="handed_off" if application_state == "handoff" else "analyzing")
    session.add(link)
    return link


@pytest.mark.parametrize(("case", "blocked"), [
    ("reserved", False), ("unreserved", True), ("replacement_uid", True), ("missing_uid", True),
    ("production", True), ("reserved_workload_link", True), ("expired_driver", True),
    ("mixed_targets", True), ("unpinned_reservation", False), ("legacy_reservation", True),
])
def test_guard_command_targets_scopes_evaluation_service_patch(local_store, monkeypatch, case, blocked):
    from app import unified
    from app.commands import CommandError

    clock = Clock()
    monkeypatch.setattr(evalrun, "time", clock)
    monkeypatch.setattr(unified, "_SERVICE", None)
    iid = seed_driver(AppConfig(), workloads=("dev/inventory", "dev/fixture-peer"))
    with db.session() as session:
        _link_workload(session, "unrelated")
        if case == "production":
            production = Incident(namespace="dev", workload="production", fingerprint="production/command",
                                  status="awaiting_operator")
            session.add(production)
            session.flush()
            iid = production.id
        if case == "reserved_workload_link":
            link = _link_workload(session, "fixture-peer", application_state="collecting")
            monkeypatch.setattr(unified, "_SERVICE", SimpleNamespace(
                blocks_target=lambda app_id: app_id == link.application_id))
        if case == "expired_driver":
            clock.sleep(101)
        if case == "unpinned_reservation":
            lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER)
            lease.value = {**lease.value, "mutable_resources": [{**SELECTOR, "uid": None}]}
        if case == "legacy_reservation":
            lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER)
            lease.value = {key: value for key, value in lease.value.items() if key != "workloads"}

        patch = {"op": "patch", "apiVersion": "v1", "kind": "Service", "namespace": "dev",
                 "name": "other-service" if case == "unreserved" else SELECTOR["name"],
                 "patch": {"spec": {"selector": {"app": "inventory"}}}}
        uid = "replacement" if case == "replacement_uid" else SELECTOR["uid"]
        operations = [patch]
        undo = [{"op_index": 0, "before_identity": None if case == "missing_uid" else {"uid": uid}}]
        if case == "mixed_targets":
            operations.append({**patch, "name": "other-service"})
            undo.append({"op_index": 1, "before_identity": {"uid": "other-uid"}})
        command = OperatorCommand(incident_id=iid, actor="test", instruction="Update the Service selector",
                                  status="executing", plan={"operations": operations}, rollback={"operations": undo})
        session.flush()
        if blocked:
            with pytest.raises(CommandError, match="^code_action_owns_target$"):
                unified.guard_command_targets(session, command)
        else:
            unified.guard_command_targets(session, command)


def test_guard_command_targets_checks_reserved_deployment_outside_workloads(local_store, monkeypatch):
    from app import unified
    from app.commands import CommandError, CommandService

    cfg = AppConfig()
    resource = {**DEPLOYMENT, "name": "fixture-peer", "uid": "peer-uid", "fields": ["/spec/replicas"]}
    with db.session() as session:
        application_id = _link_workload(session, resource["name"]).application_id
    resumed = False
    monkeypatch.setattr(unified, "_SERVICE", SimpleNamespace(
        blocks_target=lambda app_id: resumed and app_id == application_id))
    iid = seed_driver(cfg, resources=[resource])
    transport = MemoryKube({"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {
        "namespace": "dev", "name": resource["name"], "uid": resource["uid"], "resourceVersion": "1"},
        "spec": {"replicas": 1}})
    commands = CommandService(cfg, None, transport)
    cid = commands.create(iid, "Scale fixture Deployment")["id"]
    command = commands.plan_given(cid, {"summary_ko": "Scale fixture Deployment", "operations": [
        {"op": "patch", "apiVersion": "apps/v1", "kind": "Deployment", "namespace": "dev",
         "name": resource["name"], "patch": {"spec": {"replicas": 2}}}]})
    assert command["status"] == "awaiting_confirmation", command["error"]
    commands.confirm(cid, command["plan_sha256"])

    resumed = True
    with pytest.raises(CommandError, match="^code_action_owns_target$"):
        commands.execute(cid)
    assert transport.calls == [("patch", True)]


@pytest.mark.parametrize(("fixture_uids", "creation_time"), [
    ("omitted", "omitted"), ("empty", "valid"), ("valid", "valid"), ("replaced_at_execution", "valid"),
    ("valid", "omitted"), ("valid", "invalid"),
])
def test_compound_evalrun_cli_pins_fixture_uids_before_start(local_store, monkeypatch, capsys,
                                                            fixture_uids, creation_time):
    from app import unified
    from app.commands import CommandService

    cfg = AppConfig()
    monkeypatch.setattr("app.config.get_app_config", lambda: cfg)
    monkeypatch.setattr("app.config.get_settings", lambda: Settings(database_url=local_store))
    monkeypatch.setattr(evalrun, "build_cfg", lambda *_: cfg)
    monkeypatch.setattr(evalrun, "time", Clock())
    monkeypatch.setattr(unified, "_SERVICE", None)
    monkeypatch.setattr("sys.stdin", StringIO())
    service = {**SELECTOR, "name": "shop-db"}
    deployment = {**DEPLOYMENT, "name": "shop-stock", "uid": "stock-uid"}
    resources = [service, deployment]
    baseline = [{**resource, "uid": None} for resource in resources]
    assert evalrun.main(["reserve", "--owner", OWNER, "--workload", "dev/shop-stock", "--resources",
                         json.dumps(baseline), "--ttl", "1200"]) == 0

    spec = {"op": "patch", "apiVersion": "v1", "kind": "Service", "namespace": "dev", "name": service["name"],
            "patch": {"spec": {"selector": {"app": "primary"}}}}
    obj = {"apiVersion": "v1", "kind": "Service", "metadata": {
        "namespace": "dev", "name": service["name"], "uid": service["uid"], "resourceVersion": "1"},
        "spec": {"selector": {"app": "secondary"}}}
    transport = MemoryKube(obj)
    planner = Planner(output(kubernetes_operations=[spec], question_kind=None))
    commands = CommandService(cfg, planner, transport)
    worker = remediation_plans.PlanService(cfg, planner, commands, SettlingPlanVerifier())
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: worker)
    started = []
    lease_key = evalrun.QUARANTINE_PREFIX + OWNER

    def process(iid, **_):
        started.append(iid)
        with db.session() as session:
            incident = session.get(Incident, iid)
            assert incident.handoff["evaluation_reservation"] == resources
            assert incident.handoff["evaluation_fixture_created_at"] == created
            assert session.get(Setting, lease_key).value["mutable_resources"] == resources
            assert session.get(Setting, evalrun.DRIVER_PREFIX + str(iid)).value["reservation"] == OWNER
            incident.status, incident.severity_level = "awaiting_operator", "HIGH_RISK"
            remediation_plans.request(session, incident, reason="Service selector fault", origin="engine")
            _link_workload(session, "unrelated")

    engine = SimpleNamespace(process=process, kube=SimpleNamespace(get_deployment=lambda *_: {}), capture=None)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *_: engine)
    if fixture_uids == "replaced_at_execution":
        execute = commands.execute

        def execute_after_replacement(cid, **kwargs):
            transport.objects[transport.key(obj)]["metadata"]["uid"] = "replacement-uid"
            return execute(cid, **kwargs)

        monkeypatch.setattr(commands, "execute", execute_after_replacement)

    args = ["run", "--case", "compound-C2", "--target", "shop-stock", "--signal", "upstream_5xx", "--arm",
            json.dumps(ARM), "--operator", "--reservation", OWNER, "--wait", "300"]
    if fixture_uids != "omitted":
        pins = [{**service, "uid": ""}, deployment] if fixture_uids == "empty" else resources
        args += ["--fixture-uids", json.dumps(pins)]
    created = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    if creation_time != "omitted":
        args += ["--fixture-created-at", created if creation_time == "valid" else "invalid-time"]
    code = evalrun.main(args)
    result = json.loads(capsys.readouterr().out.strip().removeprefix(evalrun.RESULT_PREFIX))

    with db.session() as session:
        if fixture_uids in ("omitted", "empty") or creation_time != "valid":
            error = "ValueError" if fixture_uids == "empty" else "RuntimeError"
            assert code == 1 and result == {"error": error}
            assert not started and not transport.calls
            assert session.scalar(select(Incident.id)) is None
            assert session.scalar(select(Setting.key).where(Setting.key.startswith(evalrun.DRIVER_PREFIX))) is None
            assert session.get(Setting, lease_key).value["mutable_resources"] == baseline
        else:
            assert code == 0 and "error" not in result, result
            assert started == [result["incident_id"]]
            writes = [op for op, dry_run in transport.calls if not dry_run]
            if fixture_uids == "replaced_at_execution":
                command = session.scalars(select(OperatorCommand).order_by(OperatorCommand.id)).first()
                assert command.rollback["operations"][0]["before_identity"]["uid"] == service["uid"]
                assert command.result["failure"]["code"] == "stale_plan"
                assert command.result["inflight"] is None and command.result["operations"] == []
                assert transport.get(spec)["metadata"]["uid"] == "replacement-uid"
                assert not writes
            else:
                assert writes == ["patch"]
                assert transport.get(spec)["spec"]["selector"] == {"app": "primary"}


def test_driver_waits_through_followup_gap_and_two_stable_polls(evaluation_store, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(evalrun, "time", clock)
    cfg = AppConfig()
    iid = seed_driver(cfg)
    original = clock.time()
    calls = []

    def tick(ids, owner):
        assert ids == {iid} and owner.startswith(f"eval:{OWNER}:")
        calls.append(clock.time() - original)
        with db.session() as session:
            if len(calls) == 1:
                session.add(RemediationPlan(incident_id=iid, origin="loop", status="planning"))
                return 0
            if len(calls) == 2:
                plan = session.scalar(select(RemediationPlan).where(RemediationPlan.incident_id == iid))
                plan.status = "question"
                session.add(OperatorQuestion(incident_id=iid, reason_code="synthetic", question_ko="확인할 사항"))
                return 1
        return 0

    monkeypatch.setattr(evalrun, "_create_service", lambda *args: SimpleNamespace(tick=tick))
    result = evalrun.drive_approvals(cfg, Settings(), None, iid)
    assert result == {"state": "awaiting_answer", "settled": True}
    assert calls[:2] == [0, 5] and clock.time() - original >= 10


def test_driver_rechecks_kill_switch_after_tick(evaluation_store, monkeypatch):
    monkeypatch.setattr(evalrun, "time", Clock())
    cfg = AppConfig()
    iid = seed_driver(cfg)
    calls = []

    def tick(*args):
        calls.append(args)
        with db.session() as session:
            session.add(Setting(key="autonomy", value={"plans_enabled": False}))
            session.add(RemediationPlan(incident_id=iid, origin="loop", status="planning"))
        return 1

    monkeypatch.setattr(evalrun, "_create_service", lambda *args: SimpleNamespace(tick=tick))
    result = evalrun.drive_approvals(cfg, Settings(), None, iid)
    assert result == {"state": "timed_out", "settled": True}
    assert len(calls) == 1
    with db.session() as session:
        assert session.scalar(select(RemediationPlan.status).where(RemediationPlan.incident_id == iid)) == "interrupted"


@pytest.mark.parametrize(("arm_options", "expected_level", "incident_ids"), [
    ({}, None, None),
    ({"rag_memory": True, "memory_incident_ids": [103, 204]}, None, [103, 204]),
    ({"strategy": "fixed_group"}, "COMPLEX", None),
    ({"strategy": "fixed_group", "fixed_workflow": "simple"}, "SIMPLE", None),
    ({"strategy": "fixed_group", "fixed_workflow": "nOrMaL"}, "NORMAL", None),
    ({"strategy": "fixed_group", "fixed_workflow": "COMPLEX"}, "COMPLEX", None),
])
def test_run_one_records_fixed_level_and_memory_pool(evaluation_store, monkeypatch, arm_options, expected_level, incident_ids):
    if incident_ids is not None and db.engine().dialect.name == "sqlite":
        with db.engine().begin() as con:
            con.exec_driver_sql("UPDATE alembic_version SET version_num = '0015'")
    cfg = AppConfig()
    cfg.autonomy.plans_enabled = False
    monkeypatch.setattr(evalrun, "time", Clock())
    evalrun.reserve_case(cfg, OWNER, ["dev/inventory"], [SELECTOR], 1200)
    counts = []

    def memory_pool(ids):
        counts.append(ids)
        return {"incident_ids": ids, "indexed_documents": 0}

    def process(iid, **kwargs):
        assert not remediation_plans.enabled()
        assert counts == ([incident_ids] if incident_ids is not None else [])
        assert kwargs["arm"]["level"] == expected_level
        with db.session() as session:
            session.get(Incident, iid).status = "handed_off"

    def tick(*args):
        pytest.fail("disabled switch allowed a plan tick")

    engine = SimpleNamespace(process=process, kube=ExecKube(), capture={}, memory_incident_ids=incident_ids)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *args: engine)
    monkeypatch.setattr(evalrun, "_memory_pool", memory_pool)
    monkeypatch.setattr(evalrun, "_create_service", lambda *args: SimpleNamespace(tick=tick))
    monkeypatch.setattr(evalrun, "build_cfg", lambda *args: cfg)
    monkeypatch.setattr("app.config.get_settings", lambda: Settings(database_url=evaluation_store))
    arm = {**ARM, **arm_options}
    result = evalrun.run_one("F4-01", "inventory", "no_endpoints", arm, 300, reservation=OWNER)
    assert result["driver_state"] == "final" and result["settled"] is True
    assert result["fixed_level"] == expected_level and result["memory_search_count"] == 0
    if incident_ids is None:
        assert "memory_pool" not in result
    else:
        assert result["memory_pool"] == {"incident_ids": incident_ids, "indexed_documents": 0}


def test_eval_memory_search_count_tracks_attempts_even_without_hits(local_store, monkeypatch):
    from app import resolution_memory

    engine = Engine(AppConfig(), Settings(), None, None, None)
    engine.audit_memory_searches = True
    engine.memory_sources = ["verified-resolution"]
    iid = 701
    view = {"namespace": "dev", "workload": "inventory", "created_at": datetime.now(timezone.utc)}
    signature = ["family:selector_mismatch"]

    def lookup(rag_memory):
        engine.rag_kinds = evalrun.arm_rag_kinds({"rag_memory": rag_memory})
        engine._memory_precedent(signature, [], iid=iid, created_at=view["created_at"])
        assert engine._inherit_precedent(iid, view, signature, [], signature_v2=signature) is None

    monkeypatch.setattr(resolution_memory, "memory_candidates", lambda *args, **kwargs: [])
    lookup(False)
    assert evalrun._memory_search_count(iid) == 0
    lookup(True)
    assert evalrun._memory_search_count(iid) == 2


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("image_reserved", [False, True])
def test_eval_rollout_undo_reaches_the_controller_only_inside_the_reservation(evaluation_store, monkeypatch, automatic,
                                                                              image_reserved):
    from fastapi.testclient import TestClient
    from app import main
    from app.auth import require_user

    clock = Clock()
    monkeypatch.setattr(evalrun, "time", clock)
    cfg = AppConfig()
    remediation_plans.configure(cfg)
    resources = [DEPLOYMENT] if image_reserved else [SELECTOR]
    evalrun.reserve_case(cfg, OWNER, ["dev/inventory"], resources, 1200)
    with db.session() as session:
        inc = Incident(namespace="dev", workload="inventory", fingerprint="eval/synthetic/adaptive/1",
                       status="action_pending", severity_level="NORMAL", evaluation_run_id=OWNER,
                       handoff={"evaluation_reservation": resources},
                       evaluation_deadline=datetime.now(timezone.utc) + timedelta(minutes=5))
        session.add(inc)
        session.flush()
        iid = inc.id
        session.add(Setting(key=evalrun.DRIVER_PREFIX + str(iid),
                            value={"reservation": OWNER, "deadline": clock.time() + 100, "arm": ARM}))
        lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + OWNER)
        lease.value = {**lease.value, "incidents": [iid]}
        action = Action(incident_id=iid, type="rollout_undo", target="dev/Deployment/inventory",
                        policy_mode="approval", status="pending_approval")
        session.add(action)
        session.flush()
        aid = action.id
    requests = []
    kube = ExecKube()
    uid = kube.deployments["inventory"]["metadata"]["uid"] = resources[0].get("uid") or "uid-inventory"

    def request_rollback(ns, name, *, grant):
        requests.append((ns, name, grant["expected_source"]))
        raise RuntimeError("controller stand-in")

    monkeypatch.setattr(kube, "request_rollback", request_rollback)
    monkeypatch.setattr("app.safety.rollback_grant.load_key", lambda: b"k" * 32)
    monkeypatch.setattr("app.safety.check_action", lambda *args, **kwargs: {})
    monkeypatch.setattr("app.safety.select_previous_revision", lambda *args: {
        "metadata": {"name": "inventory-previous", "uid": uid, "annotations": {}}})
    with db.session() as session:
        session.get(Incident, iid).system = "samsung-trade"
    engine = Engine(cfg, Settings(), kube, None, None)
    monkeypatch.setattr(engine, "_request_readings", lambda iid: None)
    if image_reserved:
        if automatic:
            evalrun.drive_approvals(cfg, Settings(), engine, iid)
        else:
            with db.session() as session:
                db.audit(session, "test-operator", "action_approved", iid, action_id=aid)
            engine.run_action(iid, aid, "test-operator")
        assert requests == [("dev", "inventory", "inventory-previous")] and kube.writes == []
        return
    if automatic:
        result = evalrun.drive_approvals(cfg, Settings(), engine, iid)
        assert result["state"] == "awaiting_answer"
    else:
        monkeypatch.setitem(main.app.dependency_overrides, require_user, lambda: "test-operator")
        monkeypatch.setitem(main.STATE, "engine", engine)
        client = TestClient(main.app, base_url="http://localhost")
        assert client.post(f"/api/actions/{aid}/approve").status_code == 403
    assert requests == [] and kube.writes == []
    with db.session() as session:
        assert session.scalar(select(OperatorQuestion.id).where(OperatorQuestion.incident_id == iid,
                                                                OperatorQuestion.status == "open"))


@pytest.mark.parametrize(("heads", "accepted"), [(["0013"], False), (["0014"], True), (["0014", "other"], False)])
def test_revision_gate_requires_one_supported_head(heads, accepted):
    session = SimpleNamespace(execute=lambda _: SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: heads)))
    if accepted:
        evalrun.require_revision(session)
    else:
        with pytest.raises(RuntimeError, match="requires database revision 0014"):
            evalrun.require_revision(session)


@pytest.mark.parametrize(("effects", "state", "settled"), [
    ({"memory_limit": "768Mi"}, "succeeded", True),
    ({"memory_limit": "768Mi"}, "rolled_back", True),
    ({"memory_limit": "768Mi"}, "failed", False),
    ({"data_sha256": "synthetic", "restart_error": "skipped_after_deadline"}, "denied", False),
    ({}, "indeterminate", False),
])
def test_settlement_distinguishes_applied_partial_and_verified_effects(monkeypatch, effects, state, settled):
    monkeypatch.setattr(evalrun, "_actions_busy", lambda *args: False)
    action = SimpleNamespace(status=state, params={"applied": effects}, after_state=None, executed=bool(effects))
    session = SimpleNamespace(scalars=lambda query: [action] if query.column_descriptions[0]["entity"] is Action else [])
    assert evalrun._settled(session, 1) is settled


READ_STEP = {"type": "sql_read"}
HBA_STEP = {"type": "hba_rule"}
UNKNOWN_READ_MARKERS = {"step": "diagnostic_read", "diagnostic_read": True, "outcome": "unknown"}


@pytest.mark.parametrize(("phase", "steps", "receipts", "settled"), [
    pytest.param("execution", {"private": [READ_STEP]},
                 {"dependency": [{"index": 0, "outcome": "unknown"}]}, True, id="stored-read"),
    pytest.param("reconciliation", {"dependency": [READ_STEP]},
                 {"dependency": [{"index": 0, **UNKNOWN_READ_MARKERS}]}, True, id="public-read"),
    pytest.param("rollback", {"private": [READ_STEP]},
                 {"dependency": [{"outcome": "unknown"}]}, True, id="read-rollback-receipt"),
    pytest.param("execution", {"private": [READ_STEP, HBA_STEP]},
                 {"dependency": [{"index": 0, "step": "sql_read", "outcome": "unknown"},
                                 {"index": 1, "step": "hba_rule", "outcome": "unknown"}]}, False, id="hba-write"),
    pytest.param("execution", {"private": [READ_STEP, HBA_STEP]},
                 {"dependency": [{"index": 0, "step": "hba_rule", "outcome": "unknown"}]},
                 False, id="write-at-read-index"),
    pytest.param("execution", {"private": [READ_STEP, HBA_STEP]},
                 {"dependency": [{"index": 0, "step": "sql_read", "outcome": "unknown"}]},
                 False, id="unknown-read-in-mixed-plan"),
    pytest.param("execution", {"private": [READ_STEP, HBA_STEP]},
                 {"dependency": [{"index": 0, "step": "sql_read", "outcome": "unknown",
                                  "restore": {"outcome": "unknown"}}]}, False, id="read-with-restore"),
    pytest.param("execution", {"private": [READ_STEP, HBA_STEP], "dependency": [READ_STEP]},
                 {"dependency": [{"index": 1, **UNKNOWN_READ_MARKERS}]}, False, id="write-with-read-markers"),
    pytest.param("execution", {"private": [READ_STEP]},
                 {"dependency": [UNKNOWN_READ_MARKERS]}, True, id="missing-index"),
    pytest.param("execution", {"private": [READ_STEP]},
                 {"dependency": [{"index": -1, **UNKNOWN_READ_MARKERS}]}, True, id="negative-index"),
    pytest.param("execution", {"private": [READ_STEP]},
                 {"dependency": [{"index": 1, **UNKNOWN_READ_MARKERS}]}, True, id="index-out-of-range"),
    pytest.param("execution", None,
                 {"dependency": [{"index": 0, **UNKNOWN_READ_MARKERS}]}, False, id="missing-stored-steps"),
    pytest.param("execution", {"private": [], "dependency": []},
                 {"dependency": [UNKNOWN_READ_MARKERS]}, False, id="empty-stored-steps"),
    pytest.param("execution", {"private": [READ_STEP, None], "dependency": [READ_STEP]},
                 {"dependency": [UNKNOWN_READ_MARKERS]}, False, id="unreadable-private-step"),
    pytest.param("execution", {"private": [READ_STEP]},
                 {"kubernetes": {"failure": {"index": 0, **UNKNOWN_READ_MARKERS}}}, False, id="kubernetes-write"),
])
def test_settlement_ignores_dependency_receipts_only_for_diagnostic_plans(monkeypatch, phase, steps, receipts, settled):
    monkeypatch.setattr(evalrun, "_actions_busy", lambda *args: False)
    plan = SimpleNamespace(command_id=None, steps=steps, result={phase: receipts})
    session = SimpleNamespace(scalars=lambda query: [plan] if query.column_descriptions[0]["entity"] is RemediationPlan
                              else [])
    assert evalrun._settled(session, 1) is settled


@pytest.mark.parametrize(("other_iid", "step_type", "receipt_fields", "blocked"), [
    pytest.param(1, "sql_read", {"diagnostic_read": True}, False, id="same-incident-diagnostic"),
    pytest.param(2, "sql_read", {"step": "sql_read"}, False, id="cross-incident-diagnostic"),
    pytest.param(2, "hba_rule", {"step": "hba_rule"}, True, id="cross-incident-write"),
])
def test_overlapping_dependency_target_uses_stored_plan_steps(offline_store, other_iid, step_type, receipt_fields,
                                                              blocked):
    from test_rr_a1_execution import seed

    seed(1)
    if other_iid != 1:
        seed(other_iid)
    service = remediation_plans.PlanService(AppConfig(), None, None, None)
    step = {"type": "hba_rule", "service": "trade-db",
            "identity": {"namespace": "liveprobe-data", "pod": "trade-db-0", "path": "/pg_hba.conf"}}
    with db.session() as session:
        previous = RemediationPlan(incident_id=other_iid, origin="engine", status="failed",
                                   steps={"private": [{**step, "type": step_type}]},
                                   result={"execution": {"dependency": [
                                       {"index": 0, "target": "trade-db", "outcome": "unknown", **receipt_fields}]}})
        current = RemediationPlan(incident_id=1, origin="engine", status="awaiting_approval")
        session.add_all([previous, current])
        session.flush()
        assert service._overlapping_unsettled_effect(session, current, [], [step]) == (
            "target_unsettled_elsewhere" if blocked else None)


def test_hba_overlap_requires_quarantine_release_even_with_settlement_evidence(local_store):
    from test_rr_a1_execution import seed

    resource = {"kind": "Pod", "namespace": "liveprobe-data", "name": "trade-db-0",
                "fields": [evalrun.HBA_RESERVED_FIELD]}
    step = {"type": "hba_rule", "service": "trade-db",
            "identity": {"namespace": resource["namespace"], "pod": resource["name"], "path": "/pg_hba.conf"}}
    evidence = {"baseline": [{**resource, "matched": True, "evidence": "audit/baseline"}],
                "inflight": {"ended": True, "evidence": "audit/requests-ended"}}
    seed(1)
    seed(2, evaluation_id=OWNER, status="resolved", handoff={"evaluation_reservation": [resource]})
    service = remediation_plans.PlanService(AppConfig(), None, None, None)
    with db.session() as session:
        for key, details in evalrun._quarantine_targets([("dev", "inventory-2")], []):
            session.add(Setting(key=key, value={**details, "evaluation_run_id": OWNER}))
        session.add(RunControl(incident_id=2, state="stopping"))
        db.audit(session, "test-operator", evalrun.SETTLEMENT_EVENT, 2, reservation=OWNER, **evidence)
        previous = RemediationPlan(incident_id=2, origin="engine", status="interrupted",
                                   steps={"private": [step]},
                                   result={"execution": {"dependency": [{"index": 0, "outcome": "unknown"}]}})
        current = RemediationPlan(incident_id=1, origin="engine", status="awaiting_approval")
        session.add_all([previous, current])
        session.flush()
        current_id = current.id
        assert service._overlapping_unsettled_effect(session, current, [], [step]) == "target_unsettled_elsewhere"

    evalrun.settle_case(OWNER, {"reservation": OWNER, "incident_id": 2, "operator": "test-operator", **evidence})
    with db.session() as session:
        current = session.get(RemediationPlan, current_id)
        assert service._overlapping_unsettled_effect(session, current, [], [step]) is None


@pytest.mark.parametrize(("stored_steps", "receipt_fields", "blocked"), [
    pytest.param([HBA_STEP], {"step": "hba_rule"}, True, id="dependency-write"),
    pytest.param([READ_STEP, HBA_STEP], {"index": 1, **UNKNOWN_READ_MARKERS}, True, id="write-with-read-markers"),
    pytest.param([READ_STEP], UNKNOWN_READ_MARKERS, False, id="diagnostic-read"),
    pytest.param([READ_STEP, HBA_STEP], {"step": "hba_rule"}, True, id="write-at-read-index"),
    pytest.param([READ_STEP, HBA_STEP], {"step": "sql_read"}, True, id="unknown-read-in-mixed-plan"),
    pytest.param([READ_STEP, HBA_STEP], {"step": "sql_read", "restore": {"outcome": "unknown"}},
                 True, id="read-with-restore"),
    pytest.param([READ_STEP], {}, False, id="read-without-step"),
    pytest.param([], UNKNOWN_READ_MARKERS, True, id="missing-stored-steps"),
])
def test_same_incident_dependency_effect_blocks_kubernetes_only_followup(offline_store, stored_steps,
                                                                        receipt_fields, blocked):
    from test_rr_a1_execution import seed

    seed()
    cfg = AppConfig(autonomy={"dependency_services": [{"name": "trade-db", "namespace": "liveprobe-data"}]})
    service = remediation_plans.PlanService(cfg, None, None, None)
    operations = [{"op": "restart", "kind": "Deployment", "namespace": "liveprobe-data", "name": "consumer"}]
    with db.session() as session:
        previous = RemediationPlan(incident_id=1, origin="engine", status="failed",
                                   steps={"private": [{**step, "service": "trade-db"} for step in stored_steps]},
                                   result={"execution": {"dependency": [
                                       {"index": 0, "target": "trade-db", "outcome": "unknown", **receipt_fields}]}})
        session.add(previous)
        session.flush()
        current = RemediationPlan(incident_id=1, origin="loop", status="awaiting_approval", parent_id=previous.id)
        session.add(current)
        session.flush()
        assert evalrun._settled(session, 1) is (not blocked)
        assert service._overlapping_unsettled_effect(session, current, operations, []) == (
            "rollback_incomplete" if blocked else None)


@pytest.mark.parametrize("check", ["settlement", "overlap"])
def test_unknown_read_blocks_after_verified_kubernetes_rollback(offline_store, check):
    from test_rr_a1_execution import seed

    seed()
    cfg = AppConfig(autonomy={"dependency_services": [{"name": "trade-db", "namespace": "liveprobe-data"}]})
    service = remediation_plans.PlanService(cfg, None, None, None)
    operations = [{"op": "restart", "kind": "Deployment", "namespace": "liveprobe-data", "name": "consumer"}]
    with db.session() as session:
        command = OperatorCommand(
            incident_id=1, actor="operator", instruction="Restart consumer", status="rolled_back",
            plan={"operations": operations}, result={"operations": [{"op_index": 0, "verified": True}]},
            rollback={"verified": True, "results": [{"op_index": 0, "ok": True}]},
        )
        session.add(command)
        session.flush()
        previous = RemediationPlan(
            incident_id=1, origin="engine", status="failed", command_id=command.id,
            steps={"private": [{"type": "sql_read", "service": "trade-db"}]},
            result={"execution": {"dependency": [
                {"index": 0, "target": "trade-db", "step": "sql_read", "outcome": "unknown",
                 "error": "timeout"}]}, "rollback": {"ok": True}},
        )
        current = RemediationPlan(incident_id=1, origin="loop", status="awaiting_approval")
        session.add_all([previous, current])
        session.flush()
        if check == "settlement":
            assert not evalrun._settled(session, 1)
        else:
            assert service._overlapping_unsettled_effect(session, current, operations, []) == "rollback_incomplete"


@pytest.mark.parametrize("active", ["workflow", "preparing"])
def test_closing36_driver_yields_idle_only_after_work_finishes(evaluation_store, monkeypatch, active):
    clock = Clock()
    monkeypatch.setattr(evalrun, "time", clock)
    cfg = AppConfig()
    iid = seed_driver(cfg)
    with db.session() as s:
        driver = s.get(Setting, evalrun.DRIVER_PREFIX + str(iid))
        driver.value = {**driver.value, "report_idle": True}
        if active == "preparing":
            s.add(RemediationPlan(incident_id=iid, origin="engine", status="preparing"))
        else:
            s.add(WorkflowRun(incident_id=iid, status="running", phase="analysis"))
    calls = []

    def tick(*args):
        calls.append(clock.time())
        if len(calls) == 12:
            with db.session() as s:
                if active == "preparing":
                    s.scalar(select(RemediationPlan)).status = "withdrawn"
                else:
                    s.scalar(select(WorkflowRun)).status = "succeeded"
        return 0

    monkeypatch.setattr(evalrun, "_create_service", lambda *_: SimpleNamespace(tick=tick))
    result = evalrun.drive_approvals(cfg, Settings(), None, iid)
    assert result["state"] == "awaiting_operator_idle" and result["settled"]
    assert len(calls) >= 12
    assert len(result["idle_position"]) == 3
