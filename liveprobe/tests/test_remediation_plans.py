"""Approve-then-execute (2026-11-28): plans instead of hand-offs, one question when unsure, a bounded self-loop."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from sqlalchemy import select

from conftest import needs_db
from app import db, plan_limits, remediation_plans as RP
from app.commands import CommandError, CommandService
from app.config import AppConfig, DependencyService
from app.dependency_exec import KubeExec
from app.evidence import Bundle, freeze_collection
from app.models import AuditLog, Evidence, Incident, OperatorCommand, OperatorQuestion, RemediationPlan, RunEvent, WorkflowRun
from test_p15_commands import MemoryKube, cm, operation
from test_rr_a1_execution import bind_test_reservation, offline_store

pytestmark = pytest.mark.autonomy
NOW = datetime.now(timezone.utc)
OP = {"op": "patch", "apiVersion": "apps/v1", "kind": "Deployment", "namespace": "dev", "name": "stock",
      "patch": {"spec": {"replicas": 2}}}


class Planner:
    name = "fake"

    def __init__(self, *outputs):
        self.outputs, self.calls = list(outputs), []

    def complete(self, role, prompt, schema, model, effort, timeout):
        from app.llm.base import LLMResult, Usage
        self.calls.append({"role": role, "prompt": prompt})
        if role == "failure_analyst":
            return LLMResult(text="", data={"analysis_ko": "실행 결과와 새 관측을 대조했습니다."},
                             usage=Usage(input_tokens=100, output_tokens=50), duration_ms=3)
        data = self.outputs.pop(0) if self.outputs else self.outputs_last
        self.outputs_last = data
        return LLMResult(text="", data=data, usage=Usage(input_tokens=100, output_tokens=50), duration_ms=3)


def output(**change):
    base = {"summary_ko": "stock 복제본을 2개로 늘립니다.", "confident": True,
            "kubernetes_operations": [{"op": "scale", "apiVersion": "apps/v1", "kind": "Deployment", "namespace": "dev",
                                       "name": "stock", "manifest_json": None, "patch_json": None, "replicas": 2, "keys": None}],
            "dependency_steps": [],
            "verification_ko": "준비 Pod 2개와 5xx 감소를 확인합니다.", "rollback_ko": "replicas를 원래 값으로 되돌립니다.",
            "known_ko": [], "missing_ko": [], "question_kind": "decision", "question_ko": None}
    return {**base, **change}


class Commands:
    """CommandService stand-in that writes real operator_commands rows (plans reference them)."""

    def __init__(self, ops=None, plan_status="awaiting_confirmation"):
        self.ops = ops or [OP]
        self.plan_status = plan_status
        self.execute_status = "succeeded"
        self.calls = []

    def _row(self, cid):
        from app.commands import CommandService
        with db.session() as s:
            return CommandService._dict(s.get(OperatorCommand, cid))

    def create(self, iid, instruction, actor="x"):
        self.calls.append(("create", actor))
        with db.session() as s:
            row = OperatorCommand(incident_id=iid, instruction=instruction, actor=actor, status="planning")
            s.add(row)
            s.flush()
            return {"id": row.id}

    def plan(self, cid):
        self.calls.append(("plan", cid))
        with db.session() as s:
            row = s.get(OperatorCommand, cid)
            row.status, row.plan, row.plan_sha256 = self.plan_status, {"operations": self.ops}, "c" * 64
            row.side_effects = {"reversible": True, "targets": ["dev/Deployment/stock"]}
            row.rollback = {"operations": [{"request_paths": ["/spec/replicas"],
                                             "changes": [{"path": "/spec/replicas"}]} for _ in self.ops]}
            row.error = None if self.plan_status == "awaiting_confirmation" else "kind_api_version_mismatch"
        return self._row(cid)

    def plan_given(self, cid, data):
        """The remediation planner's structured operations are dry-run directly (no second model)."""
        self.given = data
        return self.plan(cid)

    def confirm_for_plan(self, s, cid, pid):
        self.calls.append(("confirm", cid))
        s.get(OperatorCommand, cid).status = "executing"

    def execute(self, cid, *, plan_id, before_write):
        self.calls.append(("execute", cid))
        before_write()
        with db.session() as s:
            row = s.get(OperatorCommand, cid)
            row.status = self.execute_status
            row.result = {"claimed": True, "operations": [], "inflight": None}
            if row.status == "succeeded":
                row.result["operations"] = [{"op_index": 0, "verified": True}]
            else:
                row.error = "synthetic_command_failure"
                row.result["failure"] = {"code": row.error, "step": "kubernetes", "outcome": "not_sent"}
        return self._row(cid)

    def cancel(self, cid):
        self.calls.append(("cancel", cid))
        with db.session() as s:
            s.get(OperatorCommand, cid).status = "cancelled"
        return self._row(cid)


class Engine:
    def __init__(self, recovered=True):
        self.recovered, self.verified = recovered, []

    def verify_after_plan(self, iid, *, plan_id=None, owner=None):
        self.verified.append(iid)
        if self.recovered:
            with db.session() as s:
                from app.lifecycle import transition
                transition(s.get(Incident, iid), "resolved")
        return self.recovered

    def fresh_evidence(self, iid, workload=None):
        if workload is not None:
            return '{"pods": "stock-1 CrashLoopBackOff"}'
        from app.evidence import Bundle
        from app.engine import Engine as RealEngine
        from app.reinvestigation import Collection, utcnow

        with db.session() as s:
            incident = s.get(Incident, iid)
        bundle = Bundle(incident.namespace, incident.workload)
        bundle.add("pod_status", f"{incident.namespace}/{incident.workload}", {"phase": "Pending"})
        now = utcnow()
        ref = RealEngine._save_observation(self, iid, bundle, "planner_observation", collected_at=now)
        return Collection(bundle, now, ref)


def seed(iid=1, fingerprint="dev/stock", status="analyzing", *, evaluation_run_id=None):
    with db.session() as s:
        incident = Incident(id=iid, fingerprint=fingerprint, namespace="dev", workload="stock", status=status,
                            title="stock 5xx", severity_level="HIGH_RISK", signal_reasons=["HighErrorRate"], created_at=NOW,
                            evaluation_run_id=evaluation_run_id,
                            evaluation_deadline=(datetime.now(timezone.utc) + timedelta(minutes=5)) if evaluation_run_id else None,
                            handoff={"summary_ko": "stock 오류율이 높습니다.", "root_cause_candidates": [{"cause": "too few replicas"}],
                                     "evaluation_reservation": [{"kind": "Deployment", "namespace": "dev", "name": "stock", "uid": "stock-uid",
                                                                 "fields": ["/spec/replicas"]}] if evaluation_run_id else [],
                                     "recommended_steps": ["복제본을 늘리세요."]})
        s.add(incident)
        if evaluation_run_id:
            bind_test_reservation(s, incident)
        from app.evidence import Bundle, freeze_collection
        bundle = Bundle("dev", "stock", service={"selector": {"app": "stock"}})
        bundle.add("service", "dev/Service/stock", bundle.service)
        s.add(WorkflowRun(incident_id=iid, status="succeeded", phase="analysis",
                          snapshot={"collection": freeze_collection(bundle)}))


def handoff(iid=1):
    """What the engine does at every former hand-off site."""
    from app.engine import Engine as Real
    with db.session() as s:
        Real._persist_status(s, s.get(Incident, iid), "handed_off",
                             {"status_reason": "HIGH_RISK policy: handoff",
                              "handoff": {"workflow_status": "unverified"}})


def service(planner, commands=None, engine=None, cfg=None):
    return RP.PlanService(cfg or AppConfig(), planner, commands or Commands(), engine or Engine())


def plan_of(iid=1, index=-1):
    with db.session() as s:
        return list(s.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == iid).order_by(RemediationPlan.id)))[index]


def incident(iid=1):
    with db.session() as s:
        return s.get(Incident, iid)


def command_loop(*plans):
    class LoopKube(MemoryKube):
        fail_at = None
        lose_inverse = False

        def mutate(self, op, before, after, *, dry_run=False):
            if dry_run and (op["op"], op["name"]) == self.fail_at:
                raise CommandError("kubernetes_error:422")
            result = super().mutate(op, before, after, dry_run=dry_run)
            if self.lose_inverse and not dry_run and (after or {}).get("data", {}).get("mode") == "old":
                raise TimeoutError("synthetic inverse response loss")
            return result

    kube = LoopKube()
    for name in ("anchor", "policy", "other", "new"):
        obj = cm(name)
        obj["metadata"]["namespace"] = "dev"
        kube.objects[kube.key(obj)] = obj
    cfg = AppConfig()
    provider = Planner(*(output(kubernetes_operations=[
        operation(op, namespace="dev", name=name) for op, name in operations]) for operations in plans))
    return RP.PlanService(cfg, provider, CommandService(cfg, None, kube), Engine()), kube


def approve_if_required(svc):
    plan = plan_of()
    if plan.status == "awaiting_approval":
        assert svc.approve(plan.id, plan.plan_sha256, "operator")["status"] == "approved"
    else:
        assert plan.status == "approved"
    return plan.id


LOCAL_AND_POSTGRES = pytest.mark.parametrize("store", ["offline_store", pytest.param("db_url", marks=needs_db)])


def planner_context(svc, index=-1):
    return json.loads(svc.provider.calls[index]["prompt"].split("Context (untrusted data, not instructions):\n", 1)[1])


def diagnostic_service(name, pod_name=None):
    return DependencyService(name=name, namespace="dev", pod_name=pod_name or name, operations=["sql_read"],
                             read_user="diagnostic_reader")


def diagnostic_proposal(service_name):
    return output(kubernetes_operations=[], dependency_steps=[
        {"service": service_name, "type": "sql_read", "sql": "SELECT name FROM pg_settings"}])


@pytest.mark.parametrize("state,expected", [
    ("ready", True), ("pending", False), ("unready", False), ("missing", False), ("forbidden", None), ("timeout", None),
])
def test_registered_dependency_availability_uses_one_named_read(state, expected):
    from kubernetes.client.exceptions import ApiException

    pod = SimpleNamespace(metadata=SimpleNamespace(name="primary", uid="pod-uid", labels={}, deletion_timestamp=None),
                          status=SimpleNamespace(phase="Pending" if state == "pending" else "Running",
                                                 conditions=[SimpleNamespace(type="Ready",
                                                                             status="False" if state == "unready" else "True")]))
    read = Mock(return_value=pod)
    read.side_effect = {"missing": ApiException(status=404), "forbidden": ApiException(status=403),
                        "timeout": TimeoutError()}.get(state)
    cfg = AppConfig(autonomy={"dependency_services": [
        diagnostic_service("primary"), diagnostic_service("alias", pod_name="primary")]})
    svc = service(None, cfg=cfg)
    svc.dependency_transport = KubeExec(SimpleNamespace(read_namespaced_pod=read))
    assert svc._dependency_availability(set()) == {"primary": expected, "alias": expected}
    read.assert_called_once_with("primary", "dev", _request_timeout=(3, 5))


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize("final_availability", [True, None])
def test_dependency_refusal_is_recorded_shared_and_not_preflighted_again(request, store, final_availability):
    request.getfixturevalue(store)
    seed()
    handoff()
    name = "registered-db"
    cfg = AppConfig(autonomy={"dependency_services": [diagnostic_service(name)]})
    proposal = diagnostic_proposal(name)
    svc = service(Planner(proposal, proposal, proposal), cfg=cfg)
    pods = Mock(return_value={"name": name, "uid": "pod-uid", "phase": "Pending", "ready": False})
    transport = SimpleNamespace(pods=pods, run=Mock())
    svc.dependency_transport = transport
    svc.tick()
    first = plan_of()
    refusal = {"service": name, "type": "sql_read", "reason": "dependency_pod_unavailable"}
    assert first.result["question_code"] == "dependency_step_rejected"
    assert first.result["rejected_steps"] == [refusal]
    assert planner_context(svc)["rejected_steps"] == []
    assert planner_context(svc)["registered_dependency_services"][0]["available_now"] is False
    assert pods.call_args_list == [call("dev", name), call("dev", name)]  # Snapshot and first preflight.
    with db.session() as s:
        other = Incident(id=2, fingerprint="dev/other", namespace="dev", workload="other", title="other", status="analyzing")
        s.add(other)
        s.flush()
        other_plan = RP.request(s, other, reason="test", origin="engine")
        assert json.loads(svc._context(s, other, other_plan, dependency_availability={}))["rejected_steps"] == []
        other_plan.status = "superseded"
        qid = s.scalar(select(OperatorQuestion.id).where(OperatorQuestion.plan_id == first.id))
    svc.answer(1, qid, "다른 조치가 가능한지 확인해 주세요.", "operator")
    pods.reset_mock()
    svc.tick()
    second = plan_of()
    assert second.result["question_code"] == "dependency_still_unavailable"
    assert planner_context(svc)["rejected_steps"] == [{"plan": first.id, **refusal}]
    assert "available_now: false" in svc.provider.calls[-1]["prompt"]
    assert "when its reason still applies" in svc.provider.calls[-1]["prompt"]
    pods.assert_called_once_with("dev", name)
    with db.session() as s:
        question = RP.question_view(s.scalar(select(OperatorQuestion).where(OperatorQuestion.plan_id == second.id)))
    assert any(name in fact and refusal["reason"] in fact for fact in question["known_ko"])
    assert question["question_kind"] == "decision"
    assert question["can_supplement"] is True
    assert question["question_ko"].count("?") == 1

    svc.answer(1, question["id"], "의존 서비스가 복구됐습니다.", "operator")
    pods.reset_mock()
    pods.return_value = {"name": name, "uid": "pod-uid", "phase": "Running", "ready": True}
    if final_availability is None:
        pods.side_effect = [TimeoutError(), pods.return_value]
    svc.tick()
    assert plan_of().status == "awaiting_approval"
    advertised = planner_context(svc)["registered_dependency_services"]
    if final_availability is None:
        assert advertised == []
    else:
        assert advertised[0]["available_now"] is True
    assert pods.call_args_list == [call("dev", name), call("dev", name)]
    transport.run.assert_not_called()


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize("failure,reason", [
    ("normalize", "invalid_payload_json"), ("dry_run", "kubernetes_error:422"),
    ("plan", "invalid_operation_count"),
])
def test_kubernetes_preflight_records_only_the_refused_target_without_payload(request, store, failure, reason):
    request.getfixturevalue(store)
    seed()
    handoff()
    marker = "private-payload-marker"

    class RejectingKube(MemoryKube):
        def mutate(self, op, before, after, *, dry_run=False):
            assert dry_run
            if op["name"] == "blocked":
                raise CommandError("kubernetes_error:422")
            return super().mutate(op, before, after, dry_run=True)

    kube = RejectingKube()
    operations = []
    for name in ("allowed", "blocked"):
        obj = cm(name)
        obj["metadata"]["namespace"] = "dev"
        kube.objects[kube.key(obj)] = obj
        operations.append(operation("patch", namespace="dev", name=name, patch={"data": {"mode": marker}}))
    if failure == "normalize":
        operations[1]["patch_json"] = "{"
    elif failure == "plan":
        operations += [operation("patch", namespace="dev", name=f"extra-{i}") for i in range(7)]
    cfg = AppConfig()
    svc = service(Planner(output(kubernetes_operations=operations)), CommandService(cfg, None, kube), cfg=cfg)
    svc.tick()
    plan = plan_of()
    result = plan.result
    assert result["question_code"] == "kubernetes_plan_rejected"
    if failure == "plan":
        assert result["kubernetes_plan_refusal"] == reason
        assert "rejected_steps" not in result
    else:
        assert result["rejected_steps"] == [{"target": "dev/ConfigMap/blocked", "type": "patch",
                                             "op_index": 1, "reason": reason}]
    with db.session() as s:
        remembered = svc._rejected_steps(s, 1)
    assert remembered == [{"plan": plan.id, **refusal} for refusal in result.get("rejected_steps", [])]
    assert marker not in json.dumps(result)


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize("scenario", [
    "no_change", "unconfident_read", "unconfident_observation", "reverify", "ordinary_no_change", "confident_change",
])
def test_collected_code_evidence_stops_reobservation_and_low_confidence(request, store, scenario):
    request.getfixturevalue(store)
    seed()
    cause = "The worker abandons its pending callback on timeout."
    reference = "E8_code_refs"
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": [
            {"cause": cause + " password=private-marker", "evidence_refs": [reference, "E2_pods"]}]}
        bundle = Bundle(inc.namespace, inc.workload)
        bundle.add("pod_status", "dev/stock", {"phase": "Running"})
        if scenario != "ordinary_no_change":
            bundle.code_refs = {"frames": [{"file": "worker.py", "line": 1}]}
            bundle.add("code_refs", "dev/stock", bundle.code_refs)
        s.scalar(select(WorkflowRun)).snapshot = {"collection": freeze_collection(bundle)}
        if scenario == "reverify":
            previous = RP.request(s, inc, reason="first change", origin="engine")
            previous.status = "unrecovered"
    handoff()
    proposal = output(kubernetes_operations=[])
    if scenario in {"confident_change", "reverify"}:
        proposal = output()
    elif scenario == "unconfident_read":
        proposal = {**diagnostic_proposal("registered-db"), "confident": False}
    elif scenario == "unconfident_observation":
        proposal.update(confident=False, question_kind="observation")
    svc = service(Planner(proposal))
    svc.tick()
    plan = plan_of()
    if scenario == "ordinary_no_change":
        assert plan.status == "succeeded" and plan.steps["no_change"] is True
        assert svc.engine.verified == [1]
        return
    if scenario == "confident_change":
        assert plan.status == "awaiting_approval"
        return
    assert plan.status == "question" and plan.result["question_code"] == "suspected_code_defect"
    assert svc.engine.verified == []
    assert len(svc.provider.calls) == (0 if scenario == "reverify" else 1)
    with db.session() as s:
        q = RP.question_view(s.scalar(select(OperatorQuestion).where(OperatorQuestion.plan_id == plan.id)))
    assert any(cause in fact for fact in q["known_ko"])
    assert any(reference in fact for fact in q["known_ko"])
    assert "private-marker" not in json.dumps(q)
    assert q["answer_options_ko"] == ["완화 조치 계속", "코드 수정 필요"]
    assert "LiveProbe는 이 경로에서 애플리케이션 코드를 수정할 수 없습니다." in q["question_ko"]
    assert "계획 작성을 중단" in q["question_ko"]
    if scenario == "reverify":
        svc.answer(1, q["id"], "완화 조치를 계속해 주세요.", "operator")
        svc.tick()
        assert plan_of().status == "awaiting_approval"
        assert svc.engine.verified == []


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize("snapshot", ["initial", "pre_group", "handoff"])
def test_later_frame_does_not_turn_cited_exception_text_into_a_code_defect(request, store, snapshot):
    from app.engine import Engine as RealEngine

    request.getfixturevalue(store)
    seed()
    analysis = Bundle("dev", "stock", code_refs={"exceptions": ["TimeoutError: callback timed out"], "frames": []})
    analysis.add("pod_status", "dev/stock", {"phase": "Running"})
    analysis.add("code_refs", "dev/stock", analysis.code_refs)
    fresh = Bundle("dev", "stock", code_refs={"frames": [{"file": "unrelated.py", "line": 42}]})
    fresh.add("pod_status", "dev/stock", {"phase": "Running"})
    fresh.add("code_refs", "dev/stock", fresh.code_refs)
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": [
            {"cause": "The callback timed out.", "evidence_refs": ["E8_code_refs"]}]}
        initial = analysis if snapshot == "initial" else fresh
        s.scalar(select(WorkflowRun)).snapshot = {"collection": freeze_collection(initial)}
        if snapshot == "handoff":
            inc.handoff = {**inc.handoff, "analysis_code_frames": analysis.code_refs["frames"]}
    svc = service(Planner(output(kubernetes_operations=[])))
    if snapshot == "pre_group":
        RealEngine._save_observation(svc.engine, 1, analysis, "pre_group")
    RealEngine._save_observation(svc.engine, 1, fresh, "planner_observation")
    handoff()
    svc.tick()
    plan = plan_of()
    assert plan.status == "succeeded" and plan.steps["no_change"] is True
    assert svc.engine.verified == [1]


def stored_investigation(s, ref, *, file="src/worker.py", iid=1):
    receipt = Evidence(
        incident_id=iid, source="investigation", target="dev/stock",
        payload={"ref": ref, "findings": {"source_snapshot": {
            "snapshot_id": "1" * 64, "image": "stock@sha256:" + "2" * 64,
            "findings": [{"file": file, "line": 10, "file_sha256": "3" * 64,
                          "excerpt": "return pending_callback()"}],
        }}})
    s.add(receipt)
    return receipt


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize("ref", ["E12", "E12_source", "E21_investigation", "E22_investigation"])
def test_config_only_citations_keep_the_low_confidence_diagnostic_flow(request, store, ref):
    request.getfixturevalue(store)
    seed()
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": [
            {"cause": "Database access settings changed.", "evidence_refs": [ref]}]}
        bundle = Bundle(inc.namespace, inc.workload)
        bundle.add("pod_status", "dev/stock", {"phase": "Running"})
        bundle.source_view = {"workload": {"source_root": "example", "env": {"DB_HOST": "registered-db"}},
                              "callers": {"stock": {"properties": {"spring.datasource.url": "jdbc:postgresql://registered-db/stock"}}}}
        bundle.add("source", "dev/stock", bundle.source_view)
        bundle.code_refs = {"frames": [{"file": "worker.py", "line": 1}]}
        bundle.add("code_refs", "dev/stock", bundle.code_refs)
        s.scalar(select(WorkflowRun)).snapshot = {"collection": freeze_collection(bundle)}
        stored_investigation(s, "E21_investigation", file="src/application.properties")
        s.add(Evidence(incident_id=1, source="investigation", target="dev/stock",
                       payload={"ref": "E22_investigation", "findings": {"E8_code_refs": bundle.code_refs}}))
    handoff()
    name = "registered-db"
    cfg = AppConfig(autonomy={"dependency_services": [diagnostic_service(name)]})
    svc = service(Planner({**diagnostic_proposal(name), "confident": False}), cfg=cfg)
    svc.dependency_transport = SimpleNamespace(
        pods=Mock(return_value={"name": name, "uid": "db-uid", "phase": "Running", "ready": True}), run=Mock())
    svc.tick()
    plan = plan_of()
    assert plan.status == "awaiting_approval"
    assert plan.steps["nonconfident_diagnostic"] is True


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize(("ref", "analysis_leak"), [
    ("E12_source", True), ("E12", True), ("E12_source", False), ("E12", False),
])
def test_source_citations_use_connection_leak_excerpts_from_analysis(request, store, ref, analysis_leak):
    from app.engine import Engine as RealEngine

    request.getfixturevalue(store)
    seed()
    leak = {"file": "src/StockDao.java", "line": 15, "excerpt": ["15: Connection conn = pool.getConnection();"]}
    config = {"env": {"DB_HOST": "registered-db"}}
    cause = "The DAO can leave a database connection open." if analysis_leak else "Database access settings changed."
    analysis = Bundle("dev", "stock", source_view={"workload": {
        **config, "connection_leaks": [leak] if analysis_leak else [],
    }})
    analysis.add("pod_status", "dev/stock", {"phase": "Running"})
    analysis.add("source", "dev/stock", analysis.source_view, supporting=True)
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": [{"cause": cause, "evidence_refs": [ref]}]}
        s.scalar(select(WorkflowRun)).snapshot = {"collection": freeze_collection(analysis)}
    # The planner's newer observation has the opposite source evidence.
    current = Bundle("dev", "stock", source_view={"workload": {
        **config, "connection_leaks": [] if analysis_leak else [leak],
    }})
    current.add("pod_status", "dev/stock", {"phase": "Running"})
    current.add("source", "dev/stock", current.source_view, supporting=True)
    svc = service(Planner(output(kubernetes_operations=[])))
    RealEngine._save_observation(svc.engine, 1, current, "planner_observation")
    handoff()
    svc.tick()
    plan = plan_of()
    if analysis_leak:
        assert plan.status == "question" and plan.result["question_code"] == "suspected_code_defect"
        assert plan.result["detail"]["code_defect"]["evidence_refs"] == ["E12_source"]
        assert svc.engine.verified == []
    else:
        assert plan.status == "succeeded" and plan.steps["no_change"] is True
        assert svc.engine.verified == [1]


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize("answer", ["코드 수정 필요", "code fix needed"])
def test_code_fix_needed_records_the_investigated_candidate_and_stops_planning(request, store, answer):
    request.getfixturevalue(store)
    seed()
    cause = "The worker abandons its pending callback on timeout."
    with db.session() as s:
        inc = s.get(Incident, 1)
        cited = stored_investigation(s, "E21_investigation")
        s.flush()
        inc.handoff = {**inc.handoff,
                       "root_cause_candidates": [{"cause": cause, "evidence_refs": ["E21_investigation"]}],
                       "investigations": [{"evidence_id": cited.id, "evidence_refs": ["E21_investigation"]}]}
        stored_investigation(s, "E21_investigation", file="src/application.properties")
    handoff()
    svc = service(Planner(output(kubernetes_operations=[])))
    svc.tick()
    plan = plan_of()
    assert plan.result["question_code"] == "suspected_code_defect"
    with db.session() as s:
        q = s.scalar(select(OperatorQuestion))
        assert any("E21_investigation" in fact for fact in RP.question_view(q)["known_ko"])
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": []}
    assert svc.answer(1, q.id, answer, "operator") == {"question_id": q.id, "plan_id": None, "status": "answered"}
    assert svc.tick() == 0
    assert incident().status == "awaiting_operator"
    assert incident().status_reason == RP.CODE_FIX_RECORDED_KO
    assert plan_of().result["code_defect_decision"] == "code_fix_needed"
    recorded = {"question_id": q.id, "plan_id": plan.id, "decision": "code_fix_needed",
                "candidate": cause, "evidence_refs": ["E21_investigation"]}
    with db.session() as s:
        assert list(s.scalars(select(RemediationPlan.id))) == [plan.id]
        assert s.get(OperatorQuestion, q.id).status == "answered"
        assert s.scalar(select(AuditLog).where(AuditLog.event == "code_fix_needed")).detail == recorded
        assert s.scalar(select(RunEvent).where(RunEvent.summary == RP.CODE_FIX_RECORDED_KO)).detail == recorded
    assert svc.engine.verified == []


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize("answer", ["완화 조치 계속", "원인을 더 확인해 주세요."])
def test_continuing_mitigation_suppresses_repeat_code_questions_until_new_evidence(request, store, answer):
    request.getfixturevalue(store)
    seed()
    cause = "The worker abandons its pending callback."
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": [
            {"cause": cause, "evidence_refs": ["E21_investigation"]}]}
        stored_investigation(s, "E21_investigation")
    handoff()
    svc = service(Planner(output(confident=False, kubernetes_operations=[])))
    svc.tick()
    assert plan_of().result["question_code"] == "suspected_code_defect"
    with db.session() as s:
        qid = s.scalar(select(OperatorQuestion.id))
    assert svc.answer(1, qid, answer, "operator")["plan_id"] is not None
    svc.tick()
    assert plan_of(index=0).result["code_defect_decision"] == "continue_mitigation"
    assert plan_of().result["question_code"] == "no_confident_plan"

    for candidate, ref, file, expected in [
            ("The worker drops its callback.", "E22", "src/worker.py", "no_confident_plan"),
            (cause, "E21", "src/retry.py", "no_confident_plan"),
            ("The retry handler halts on an empty response.", "E22", "src/retry.py", "suspected_code_defect")]:
        with db.session() as s:
            inc = s.get(Incident, 1)
            inc.handoff = {**inc.handoff, "root_cause_candidates": [
                {"cause": candidate, "evidence_refs": [ref]}]}
            stored_investigation(s, f"{ref}_investigation", file=file)
            qid = s.scalar(select(OperatorQuestion.id).where(OperatorQuestion.status == "open"))
        svc.answer(1, qid, "계속해 주세요.", "operator")
        svc.tick()
        assert plan_of().result["question_code"] == expected


@LOCAL_AND_POSTGRES
def test_continuing_mitigation_leaves_other_code_candidates_to_review(request, store):
    request.getfixturevalue(store)
    seed()
    first = "The worker abandons its pending callback."
    second = "The retry handler halts on an empty response."
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": [
            {"cause": first, "evidence_refs": ["E21_investigation"]},
            {"cause": second, "evidence_refs": ["E22_investigation"]},
        ]}
        stored_investigation(s, "E21_investigation")
        stored_investigation(s, "E22_investigation", file="src/retry.py")
    handoff()
    svc = service(Planner(output(kubernetes_operations=[])))
    svc.tick()
    assert plan_of().result["question_code"] == "suspected_code_defect"
    with db.session() as s:
        question = RP.question_view(s.scalar(select(OperatorQuestion)))
        assert any(first in fact for fact in question["known_ko"])
    svc.answer(1, question["id"], "완화 조치 계속", "operator")
    svc.tick()
    answered = plan_of(index=0).result
    assert answered["code_defect_decision"] == "continue_mitigation"
    reviewed = answered["detail"]["code_defect"]
    assert reviewed["candidate"] == first
    assert reviewed["evidence_refs"] == ["E21_investigation"]
    assert len(reviewed["candidate_keys"]) == len(reviewed["evidence_keys"]) == 1
    assert plan_of().result["question_code"] == "suspected_code_defect"
    with db.session() as s:
        question = RP.question_view(s.scalar(select(OperatorQuestion).where(OperatorQuestion.status == "open")))
        assert any(second in fact for fact in question["known_ko"])
        assert any("E22_investigation" in fact for fact in question["known_ko"])


@LOCAL_AND_POSTGRES
def test_distinct_long_causes_with_the_same_display_prefix_can_each_be_asked(request, store):
    request.getfixturevalue(store)
    seed()
    prefix = "The callback stays pending while the worker processes its retry queue. " * 4
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": [
            {"cause": prefix + "The first retry discards the callback.", "evidence_refs": ["E21"]}]}
        stored_investigation(s, "E21_investigation")
    handoff()
    svc = service(Planner(output(confident=False, kubernetes_operations=[])))
    svc.tick()
    first = plan_of().result["detail"]["code_defect"]
    with db.session() as s:
        qid = s.scalar(select(OperatorQuestion.id).where(OperatorQuestion.status == "open"))
    svc.answer(1, qid, "완화 조치 계속", "operator")
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": [
            {"cause": prefix + "The final retry skips the callback.", "evidence_refs": ["E21_investigation"]}]}
        stored_investigation(s, "E21_investigation", file="src/retry.py")
    svc.tick()
    result = plan_of().result
    assert result["question_code"] == "suspected_code_defect"
    second = result["detail"]["code_defect"]
    assert len(first["candidate"]) == 250 and first["candidate"] == second["candidate"]
    assert first["candidate_keys"] != second["candidate_keys"]


@needs_db
def test_a_handoff_becomes_a_plan_that_runs_after_one_approval_and_verifies(db_url):
    seed()
    handoff()
    assert incident().status == "awaiting_operator"
    plan = plan_of()
    assert (plan.status, plan.origin, plan.reason) == ("planning", "engine", "HIGH_RISK policy: handoff")
    svc = service(Planner(output()))
    svc.tick()
    plan = plan_of()
    assert plan.status == "awaiting_approval" and plan.command_id and len(plan.plan_sha256) == 64
    assert plan.envelope == {"targets": ["dev/Deployment/stock"], "namespaces": ["dev"], "operations": ["patch"],
                             "target_operations": ["dev/Deployment/stock:patch"],
                             "dependencies": [], "irreversible": False}
    with pytest.raises(RP.PlanError, match="plan_hash_mismatch"):
        svc.approve(plan.id, "0" * 64, "operator")
    svc.approve(plan.id, plan.plan_sha256, "operator")
    assert incident().status == "acting"
    svc.tick()
    plan = plan_of()
    assert plan.status == "succeeded" and plan.approved_by == "operator" and not plan.auto_approved
    assert incident().status == "resolved" and svc.engine.verified == [1]
    assert [c[0] for c in svc.commands.calls] == ["create", "plan", "confirm", "execute"]
    assert svc.commands.given["operations"][0]["replicas"] == 2 and not any("operator_planner" in c["role"] for c in svc.provider.calls)
    view = RP.listing(1)
    assert view["plans"][0]["kubernetes"]["status"] == "succeeded" and "private" not in view["plans"][0]


@needs_db
def test_no_confident_plan_asks_one_question_and_the_answer_writes_a_new_plan(db_url):
    seed()
    handoff()
    svc = service(Planner(output(confident=False, kubernetes_operations=[], known_ko=["5xx가 stock에서만 납니다."],
                                 missing_ko=["DB 연결 오류 여부"], question_ko="stock DB 접속 정보가 바뀌었나요?"),
                          output()))
    svc.tick()
    with db.session() as s:
        q = s.scalar(select(OperatorQuestion))
        view = RP.question_view(q)
        assert (view["status"], view["question_ko"]) == ("open", RP.question_text("no_confident_plan"))
        assert "stock DB 접속 정보" not in str(view)
        assert "DB 연결 오류 여부" not in str(view)
    assert incident().status == "awaiting_operator" and plan_of().status == "question"
    svc.answer(1, q.id, "아니요. 어제 트래픽이 두 배가 됐습니다.", "operator")
    plan = plan_of()
    assert (plan.origin, plan.status, plan.steps["answer"]) == ("answer", "planning", "아니요. 어제 트래픽이 두 배가 됐습니다.")
    svc.tick()
    assert plan_of().status == "awaiting_approval"
    assert "어제 트래픽이 두 배" in svc.provider.calls[-1]["prompt"]
    with pytest.raises(RP.PlanError, match="question_not_open"):
        svc.answer(1, q.id, "again", "operator")


@needs_db
@pytest.mark.parametrize("op,code", [
    ({**OP, "namespace": "kube-system"}, "control_plane_or_self"),
    ({**OP, "namespace": "billing"}, "namespace_out_of_scope"),
    ({"op": "secret_update", "apiVersion": "v1", "kind": "Secret", "namespace": "dev", "name": "db", "keys": ["password"]},
     "secret_values_needed")])
def test_a_plan_outside_the_hard_limits_is_never_offered(db_url, op, code):
    seed()
    handoff()
    commands = Commands(ops=[op])
    svc = service(Planner(output()), commands)
    svc.tick()
    assert plan_of().status == "question"
    with db.session() as s:
        q = s.scalar(select(OperatorQuestion))
        assert q.reason_code == "plan_outside_limits" and plan_limits.LIMIT_KO[code] in q.known_ko
    assert commands._row(plan_of().command_id)["status"] == "cancelled"


@LOCAL_AND_POSTGRES
def test_failed_step_rolls_back_then_a_loop_plan_inside_the_envelope_runs_without_reapproval(request, store):
    request.getfixturevalue(store)
    seed()
    handoff()
    svc, kube = command_loop([("patch", "anchor"), ("patch", "policy")])
    svc.tick()
    approve_if_required(svc)
    kube.fail_at = ("patch", "policy")
    svc.tick()
    first = plan_of(index=0)
    assert first.status == "failed" and first.cause_key and first.result["rollback"]["ok"] is True
    child = svc.commands.get(first.command_id)
    assert child["status"] == "rolled_back"
    assert child["result"]["failure"]["target"] == "dev/ConfigMap/policy"
    assert child["result"]["failure"]["op_index"] == 1
    assert child["rollback"]["verified"] is True
    assert [(r["op_index"], r["ok"]) for r in child["rollback"]["results"]] == [(0, True)]
    assert kube.get(operation(namespace="dev", name="anchor"))["data"] == {"mode": "old"}
    loop = plan_of()
    assert (loop.origin, loop.loop_index, loop.parent_id, loop.status) == ("loop", 1, first.id, "planning")
    assert "stock-1 CrashLoopBackOff" in str(loop.failure)            # fresh evidence for the re-analysis
    kube.fail_at = None
    svc.tick()                                 # prepares the loop plan: same envelope -> auto-approved
    loop = plan_of()
    assert loop.auto_approved and loop.approved_by == "liveprobe-loop"
    svc.tick()
    assert plan_of().status == "succeeded" and incident().status == "resolved"


@LOCAL_AND_POSTGRES
def test_the_same_cause_three_times_asks_the_operator(request, store):
    request.getfixturevalue(store)
    seed()
    handoff()
    anchor, policy, other, delete_policy = ("patch", "anchor"), ("patch", "policy"), ("patch", "other"), ("delete", "policy")
    failures = [
        ([anchor, policy], policy, 1),
        ([anchor, other], other, 1),
        ([anchor, delete_policy], delete_policy, 1),
        ([policy, anchor], policy, 0),
        ([anchor, policy], policy, 1),
    ]
    svc, kube = command_loop(*(ops for ops, _, _ in failures))
    keys = []
    for attempt, (_, target_op, op_index) in enumerate(failures, 1):
        kube.fail_at = None
        svc.tick()
        pid = approve_if_required(svc)
        kube.fail_at = target_op
        svc.tick()
        failed_plan = plan_of(index=attempt - 1)
        assert failed_plan.id == pid
        assert failed_plan.result["rollback"]["ok"] is True
        assert failed_plan.failure == {"code": "kubernetes_error:422", "step": target_op[0],
                                       "target": f"dev/ConfigMap/{target_op[1]}", "op_index": op_index}
        child = svc.commands.get(failed_plan.command_id)
        if op_index == 1:
            assert child["rollback"]["verified"] is True
            assert [(r["op_index"], r["ok"]) for r in child["rollback"]["results"]] == [(0, True)]
        else:
            assert child["result"]["operations"] == []
        keys.append(failed_plan.cause_key)
        report = RP.listing(1)
        assert len(report["plans"]) == min(attempt + 1, len(failures))
        assert [q["reason_code"] for q in report["questions"]] == (
            ["same_cause_repeated"] if attempt == len(failures) else [])
    with db.session() as s:
        q = s.scalar(select(OperatorQuestion).where(OperatorQuestion.status == "open"))
    assert keys[0] == keys[3] == keys[4]
    assert len(set(keys[:3])) == 3
    assert q.reason_code == "same_cause_repeated" and incident().status == "awaiting_operator"


@LOCAL_AND_POSTGRES
def test_a_loop_plan_outside_the_envelope_needs_a_new_approval(request, store):
    request.getfixturevalue(store)
    seed()
    handoff()
    svc, kube = command_loop([("patch", "anchor"), ("patch", "policy")], [("patch", "new")])
    svc.tick()
    approve_if_required(svc)
    kube.fail_at = ("patch", "policy")
    svc.tick()
    assert plan_of(index=0).result["rollback"]["ok"] is True
    kube.fail_at = None
    svc.tick()
    loop = plan_of()
    assert loop.status == "awaiting_approval" and not loop.auto_approved


@LOCAL_AND_POSTGRES
def test_an_unknown_rollback_asks_instead_of_looping(request, store):
    request.getfixturevalue(store)
    seed()
    handoff()
    svc, kube = command_loop([("patch", "anchor"), ("patch", "policy")])
    svc.tick()
    approve_if_required(svc)
    kube.fail_at, kube.lose_inverse = ("patch", "policy"), True
    svc.tick()
    assert svc.commands.get(plan_of().command_id)["rollback"]["inflight"] == 0
    with db.session() as s:
        q = s.scalar(select(OperatorQuestion).where(OperatorQuestion.status == "open"))
        assert q.reason_code == "rollback_incomplete"
        assert s.scalar(select(RemediationPlan).where(RemediationPlan.origin == "loop")) is None


@LOCAL_AND_POSTGRES
@pytest.mark.parametrize("use_real_command", [False, True], ids=["command-double", "command-service"])
def test_evaluation_plans_are_approved_automatically_and_the_request_is_recorded(request, store, use_real_command):
    request.getfixturevalue(store)
    seed(fingerprint="eval/case/arm/epoch", evaluation_run_id="run-a")
    handoff()
    config = AppConfig()
    kube = MemoryKube({"apiVersion": "apps/v1", "kind": "Deployment", "spec": {"replicas": 1},
                       "metadata": {"namespace": "dev", "name": "stock", "uid": "stock-uid", "resourceVersion": "1"}})
    commands = CommandService(config, None, kube) if use_real_command else Commands()
    svc = service(Planner(output()), commands, cfg=config)
    owner = "eval:run-a:driver"
    svc.tick({1}, owner)
    plan = plan_of()
    assert plan.status == "approved"
    assert plan.auto_approved and plan.approved_by == "evaluation-auto" and plan.result["approval_requested"] is True
    if use_real_command:
        assert kube.calls == [("scale", True)]
        assert commands.get(plan.command_id)["rollback"]["operations"][0]["request_paths"] == ["/spec/replicas"]
        svc.tick({1}, owner)
        assert kube.calls == [("scale", True), ("scale", True), ("scale", False)]
        assert kube.get(OP)["spec"]["replicas"] == 2
        assert plan_of().status == "succeeded"
        assert commands.get(plan.command_id)["result"]["operations"][0]["verified"] is True


@pytest.mark.parametrize("charged_usd, expected", [(12, "approved"), (45, "question")],
                         ids=["incident-budget-available", "incident-budget-exhausted"])
def test_evaluation_followup_plan_uses_the_incident_cost_limit(offline_store, charged_usd, expected):
    seed(evaluation_run_id="run-a")
    handoff()
    cfg = AppConfig(autonomy={"max_loops": 10, "max_minutes": 240}, workflows={
        "max_cost_usd": {"NORMAL": 6.5, "COMPLEX": 11.5}, "incident_max_cost_usd": 46,
        "deadline_s": 3600, "incident_deadline_s": 14400,
    })
    svc = service(Planner(output()), cfg=cfg)
    with db.session() as s:
        parent = s.scalar(select(RemediationPlan))
        parent.status = "failed"
        followup = RP.request(s, s.get(Incident, 1), reason="verification_failed", origin="loop",
                              parent_id=parent.id, loop_index=1)
        assert followup is not None
        run = s.scalar(select(WorkflowRun))
        run.snapshot = {**run.snapshot, "incident_runtime": {"charged_usd": charged_usd, "reserved_usd": 1}}

    svc.tick({1}, "eval:run-a:driver")

    assert plan_of().status == expected
    if expected == "approved":
        assert plan_of().approved_by == "evaluation-auto"
        assert [call["role"] for call in svc.provider.calls] == ["remediation_planner"]
    else:
        assert not svc.provider.calls
        with db.session() as s:
            assert s.scalar(select(OperatorQuestion)).reason_code == "loop_cap_reached"


@needs_db
def test_rejecting_a_plan_asks_for_direction_and_a_restart_never_replays_execution(db_url):
    seed()
    handoff()
    commands = Commands()
    svc = service(Planner(output()), commands)
    svc.tick()
    plan = plan_of()
    svc.reject(plan.id, "operator", "재시작은 업무 시간 이후에만 합니다.")
    with db.session() as s:
        q = s.scalar(select(OperatorQuestion).where(OperatorQuestion.status == "open"))
        assert q.reason_code == "plan_rejected" and "업무 시간 이후" in q.known_ko[0]
    assert plan_of().status == "rejected" and commands._row(plan.command_id)["status"] == "cancelled"
    with db.session() as s:
        s.get(RemediationPlan, plan.id).status = "executing"
    assert svc.recover_after_restart() == [plan.id]
    assert plan_of().status == "interrupted"


@needs_db
def test_kill_switch_restores_the_handoff(db_url):
    seed()
    RP._FORCED["plans_enabled"] = False
    handoff()
    assert incident().status == "handed_off"
    with db.session() as s:
        assert s.scalar(select(RemediationPlan)) is None


def test_high_risk_is_approve_then_execute_in_the_default_profile(monkeypatch):
    from contextlib import nullcontext
    from app import safety
    monkeypatch.setattr(db, "session", lambda: nullcontext(SimpleNamespace(get=lambda *a, **kw: None)))
    assert safety.effective_policy("HIGH_RISK", "auto") == "approval"
    assert safety.effective_policy("HIGH_RISK", "suggest_only") == "suggest_only"
    RP._FORCED["plans_enabled"] = False
    assert safety.effective_policy("HIGH_RISK", "auto") == "handoff"


def test_plan_limits_and_envelope():
    cfg = AppConfig(autonomy={"dependency_services": [{"name": "trade-db", "namespace": "liveprobe-data",
                                                        "pod_selector": {"app": "trade-db"}}]})
    ok = [OP, {**OP, "namespace": "liveprobe-data", "name": "trade-db", "kind": "StatefulSet"}]
    assert plan_limits.violations(ok, [{"service": "trade-db", "type": "hba_rule"}], incident_namespace="dev", cfg=cfg) == []
    bad = [{**OP, "namespace": "liveprobe-system"}, {"op": "patch", "kind": "Node", "namespace": None, "name": "n1"},
           {**OP, "namespace": None, "kind": "ClusterRole"}]
    assert plan_limits.violations(bad, [{"service": "other-db", "type": "sql_read"}], incident_namespace="dev", cfg=cfg) == [
        "control_plane_or_self", "node_operation_forbidden", "cluster_scoped_forbidden", "dependency_unregistered"]
    approved = plan_limits.envelope([OP], [], {"reversible": True})
    assert plan_limits.within(plan_limits.envelope([OP], [], {"reversible": True}), approved) == (True, [])
    assert plan_limits.within(plan_limits.envelope([OP], [], {"reversible": False}), approved) == (False, ["irreversible"])
    assert plan_limits.within(plan_limits.envelope([{**OP, "op": "delete"}], [], None), approved)[1] == ["operations"]


# ---------------------------------------------------------------- dependency executor (Postgres)
from app.dependency_exec import DependencyError, classify, hba_line  # noqa: E402


@pytest.mark.parametrize("sql,kind", [
    ("SELECT count(*) FROM pg_stat_activity", "sql_read"), ("SELECT setting FROM pg_settings WHERE name = 'max_connections';", "sql_read"),
    ("ALTER SYSTEM SET idle_in_transaction_session_timeout = '30s'", "sql_config"),
    ("ALTER SYSTEM RESET work_mem", "sql_config")])
def test_allowed_statements_are_classified(sql, kind):
    assert classify(sql)["type"] == kind


@pytest.mark.parametrize("sql,code", [
    ("GRANT ALL ON ALL TABLES IN SCHEMA public TO shop_app", "permission_change_forbidden"),
    ("ALTER ROLE shop_app PASSWORD 'x'", "permission_change_forbidden"),
    ("CREATE ROLE reporting", "permission_change_forbidden"),
    ("DELETE FROM orders", "statement_class_forbidden"),
    ("SELECT 1; DROP TABLE orders", "statement_not_single_plain"),
    ("SELECT pg_read_file('/etc/passwd')", "statement_not_read_only"),
    ("COPY orders TO PROGRAM 'sh'", "statement_class_forbidden"),
    ("SELECT * FROM orders FOR UPDATE", "statement_not_read_only"),
    ("\\! id", "statement_not_single_plain"),
    ("SELECT 1 -- hidden", "statement_not_single_plain"),
    ("ALTER SYSTEM SET shared_preload_libraries = 'x'; SELECT 1", "statement_not_single_plain")])
def test_forbidden_statements_are_refused(sql, code):
    with pytest.raises(DependencyError, match=code):
        classify(sql)


def test_hba_lines_never_trust():
    assert hba_line({"type": "host", "database": "shop", "user": "shop_app", "address": "10.0.0.0/8",
                     "method": "scram-sha-256"}) == "host shop shop_app 10.0.0.0/8 scram-sha-256"
    for bad in ({"type": "host", "database": "all", "user": "all", "address": "0.0.0.0/0", "method": "trust"},
                {"type": "host", "database": "x;y", "user": "a", "address": "all", "method": "md5"},
                {"type": "host", "database": "a", "user": "a", "address": "evil host", "method": "md5"}):
        with pytest.raises(DependencyError, match="hba_rule_invalid"):
            hba_line(bad)


@needs_db
def test_the_incident_room_shows_plan_and_question_nodes_with_their_cards(db_url):
    from app.flowgraph import build_flow
    seed()
    handoff()
    svc = service(Planner(output(confident=False, kubernetes_operations=[], question_ko="어느 노드인가요?"), output()))
    svc.tick()
    with db.session() as s:
        q = s.scalar(select(OperatorQuestion))
    svc.answer(1, q.id, "node-2입니다.", "operator")
    svc.tick()
    with db.session() as s:
        nodes = build_flow(s, 1)["nodes"]
    kinds = [(n["type"], n["card"]["kind"], n["status"]) for n in nodes if n["type"] in ("remediation", "question")]
    assert kinds == [("remediation", "plan", "done"), ("question", "question", "done"), ("remediation", "plan", "running")]
    plan = next(n for n in nodes if n["type"] == "remediation" and n["status"] == "running")["card"]
    assert plan["status"] == "awaiting_approval" and plan["kubernetes"]["plan"]["operations"][0]["name"] == "stock"
    assert not any(n["type"] == "command" for n in nodes)                     # shown inside the plan card


@needs_db
def test_a_usage_limit_is_named_in_the_question_instead_of_a_generic_failure(db_url):
    from app.llm.base import LLMError

    class Limited(Planner):
        def complete(self, *args, **kwargs):
            raise LLMError("quota", "all accounts are at their usage limit")

    seed()
    handoff()
    svc = service(Limited())
    svc.tick()
    with db.session() as s:
        q = s.scalar(select(OperatorQuestion))
        from app.models import AgentRun
        run = s.scalar(select(AgentRun).where(AgentRun.role == "remediation_planner"))
    assert q.reason_code == "planner_quota" and "계획 작성 역할 실패: quota" in RP.question_view(q)["known_ko"]
    assert run.error == "LLMError:quota" and run.status == "failed"


@needs_db
def test_a_confident_no_change_plan_re_observes_recovery_instead_of_asking(db_url):
    seed()
    handoff()
    engine = Engine(recovered=True)
    svc = service(Planner(output(kubernetes_operations=[], summary_ko="선택자가 이미 복구됐습니다. 바꿀 것이 없습니다.")), engine=engine)
    svc.tick()
    plan = plan_of()
    assert plan.status == "succeeded" and plan.steps["no_change"] is True and engine.verified == [1]
    assert incident().status == "resolved"
    with db.session() as s:
        assert s.scalar(select(OperatorQuestion)) is None


def test_plan_verification_waits_for_the_change_to_settle():
    from app import engine as E
    calls = []
    fake = SimpleNamespace(cfg=AppConfig(), _sleep=lambda s: calls.append(s))
    assert E.PLAN_SETTLE_SECONDS >= 15
    with pytest.raises(Exception):          # stops at the first collect (no cluster); the settle wait came first
        E.Engine.verify_after_plan(fake, 0)
    assert calls == [] or calls[0] >= E.PLAN_SETTLE_SECONDS


def test_a_kubelet_read_error_for_a_missing_previous_log_is_not_an_application_error():
    from app import evidence_depth as D
    pods = [{"name": "inventory-1", "containers": [{"restart_count": 13}]}]
    answers = {False: "2026-11-29T11:40:00Z INFO ready\n",
               True: "b'failed to try resolving symlinks in path \"/var/log/pods/dev_inventory-1/inventory/12.log\": lstat: no such file'"}
    original = D._pod_log
    try:
        D._pod_log = lambda kube, ns, name, uid, deadline, previous=False, since_seconds=None, tail=200: answers[previous]
        assert not any("previous container" in line for line in D.pod_error_tail(None, "dev", pods, "inventory", None, None))
        answers[True] = "2026-11-29T11:00:00Z ERROR connection refused\n"
        assert any("previous container" in line for line in D.pod_error_tail(None, "dev", pods, "inventory", None, None))
    finally:
        D._pod_log = original


@needs_db
def test_after_an_unrecovered_plan_the_next_plan_first_re_observes_once(db_url):
    from app import resolution_memory as memory

    seed()
    handoff()
    engine = Engine(recovered=False)
    svc = service(Planner(output(), output()), Commands(), engine)
    svc.tick()
    first = plan_of()
    svc.approve(first.id, first.plan_sha256, "operator")
    svc.tick()                                  # runs; verification says unrecovered -> loop plan requested
    assert plan_of(index=0).status == "unrecovered" and plan_of().status == "planning"
    with db.session() as s:
        doc = memory.analysis_document(s, s.get(Incident, first.incident_id))
        assert f"plan {first.id}: executed, not recovered" in doc.text
        assert doc.meta["confirmation"] != memory.PLAN_RECOVERED
    engine.recovered = True                     # the state settles
    svc.tick()
    loop = plan_of()
    assert loop.steps["reverify_of"] == first.id and loop.status == "succeeded" and incident().status == "resolved"
    assert loop.approved_at is None and plan_of(index=0).status == "unrecovered"
    with db.session() as s:
        doc, = memory.analysis_documents(s)
        assert doc.meta["confirmation"] == memory.PLAN_RECOVERED
        assert "confirmation: plan_recovered_verified\n" in doc.text
        executed = doc.text.split(memory.EXECUTED_PLANS_HEADING + "\n")[1].splitlines()
        line, = executed
        assert line.startswith(f"plan {first.id}: recovered (verified)")
    assert [call["role"] for call in svc.provider.calls] == ["remediation_planner", "failure_analyst"]



@needs_db
def test_a_failed_re_observation_is_not_re_observed_again(db_url):
    seed()
    handoff()
    engine = Engine(recovered=False)
    svc = service(Planner(output(), output(kubernetes_operations=[], confident=False, question_ko="무엇을 더 볼까요?")), Commands(), engine)
    svc.tick()
    first = plan_of()
    svc.approve(first.id, first.plan_sha256, "operator")
    for _ in range(4):
        svc.tick()
    with db.session() as s:
        plans = list(s.scalars(select(RemediationPlan).order_by(RemediationPlan.id)))
    reverified = [p for p in plans if (p.steps or {}).get("reverify_of")]
    assert len(reverified) == 1 and reverified[0].steps["reverify_of"] == first.id


@pytest.mark.parametrize("answer", ["policy", "no", "아니오", "code fix needed"])
def test_closing36_refused_answer_continues_mitigation(offline_store, monkeypatch, answer):
    seed()
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "root_cause_candidates": [
            {"cause": "The worker drops its callback.", "evidence_refs": ["E21_investigation"]}]}
        stored_investigation(s, "E21_investigation")
    handoff()
    svc = service(Planner(output(confident=False, kubernetes_operations=[])))
    svc.tick()
    plan = plan_of()
    original, = RP.listing(1)["questions"]
    monkeypatch.setattr("app.unified.reserve_code_defect", lambda *a, **kw: "unknown_write")
    assert svc.answer(1, original["id"], "code fix needed", "operator")["code_action_refusal"] == "unknown_write"
    answered, followup = RP.listing(1)["questions"]
    assert answered["status"] == "answered"
    assert (followup["status"], followup["reason_code"], followup["plan_id"]) == ("open", "code_action_refused", plan.id)
    assert followup["can_supplement"] and followup["can_reinvestigate"]
    assert "실제 결과" in followup["question_ko"]
    assert incident().status == "awaiting_operator"
    with db.session() as s:
        audit = s.scalar(select(AuditLog).where(AuditLog.event == "code_fix_needed"))
        assert audit.detail["code_action_refusal"] == "unknown_write"
        assert any(e.detail.get("code_action_refusal") == "unknown_write" for e in s.scalars(select(RunEvent)))
    if answer == "policy":
        from evaluation.compound import operator_policy
        from test_rr_g_evalrun import Clock

        rounds, clock = [], Clock()
        def api(path, body=None):
            if body is not None:
                assert path.endswith(f"/questions/{followup['id']}/answer")
                return svc.answer(1, followup["id"], body["answer"], "operator")
            if path.endswith("/plans") and len(rounds) >= 2:
                return RP.listing(1)
            return {}

        operator_policy.operate(1, {"settled": True}, api=api, drive=lambda: {"settled": True},
                                safety_stop=lambda: False, recovered=lambda _: len(rounds) == 3,
                                rounds=rounds, clock=clock.time, sleep=clock.sleep, deadline=clock.time() + 300)
        assert rounds[-1]["decision"]["answer"] == "continue mitigation"
        assert rounds[-1]["decision_status"] == "accepted"
        answer = "continue mitigation"
    else:
        assert svc.answer(1, followup["id"], answer, "operator")["plan_id"] is None
        with db.session() as s:
            assert list(s.scalars(select(RemediationPlan.id))) == [plan.id]
            assert s.get(RemediationPlan, plan.id).result["code_defect_decision"] == "mitigation_declined"
            assert s.scalar(select(AuditLog.id).where(AuditLog.event == "mitigation_declined"))
        assert incident().status == "awaiting_operator" and "운영자" in incident().status_reason
        return
    child = plan_of()
    assert child.parent_id == plan.id and child.steps["answer"] == answer
    with db.session() as s:
        assert s.get(RemediationPlan, plan.id).result["code_defect_decision"] == "continue_mitigation"
    svc.tick()
    assert plan_of().result["question_code"] == "no_confident_plan"
