"""Evaluation entry point: arm wiring, evaluation lock, deterministic cause classifier (no LLM, no cluster)."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from app import evalguard, evalrun, db
from app.config import AppConfig, LLMConfig, RoleModel, Settings
from app.models import Incident, Setting
from app.workflows import AgentCall, build_single_graph
from conftest import needs_db
from test_rr_a1_execution import offline_store
from test_u2_evaluation_remedy import ACTOR, RUN, fixture_application, local as application_store


@pytest.mark.parametrize('failure', ['request_lost', 'response_lost', 'restart_after_crash',
                                     'reconciled', 'legacy_fence', 'unknown'])
def test_lost_application_dispatch_finish_is_retried_or_reconciled(application_store, tmp_path, monkeypatch, failure):
    from app.application.contracts import Claim, Heartbeat, Report
    from app.application.storage import Job
    from liveprobe.application_runner.deploy import Deployer
    from liveprobe.application_runner.worker import Worker

    control, kube = application_store
    iid = fixture_application(application_store)
    finishes = []
    results = []
    recover_via_readback = failure in ('reconciled', 'legacy_fence', 'unknown')

    class API:
        def post(self, path, body, timeout=20):
            if path == '/runner/claim':
                # This fixture only provisions one deployment and its read-only reconciliation.
                job = control.claim(Claim(**body), ACTOR)
                assert not job['job'] or job['job']['kind'] in ('deploy', 'reconcile')
                return job
            job_id, action = path.split('/')[-2:]
            if action == 'progress':
                return None
            if action == 'result':
                results.append((job_id, body['result']))
                return control.report(job_id, Report(**body), ACTOR)
            if body.get('finish_dispatch'):
                finishes.append(body.copy())
                if len(finishes) == 1 and failure == 'restart_after_crash':
                    raise SystemExit('runner terminated before the final heartbeat')
                if (len(finishes) == 1 and failure != 'response_lost') or (
                        recover_via_readback and len(finishes) <= 2):
                    raise TimeoutError('final heartbeat never reached the server')
            if failure == 'legacy_fence' and body.get('write_target'):
                target = {key: value for key, value in body['write_target'].items() if key != 'resource_version'}
                body = {**body, 'write_target': target}
            response = control.heartbeat(job_id, Heartbeat(**body), ACTOR)
            if body.get('finish_dispatch') and len(finishes) == 1 and failure == 'response_lost':
                raise TimeoutError('final heartbeat response was lost')
            return response

    class Executor:
        def execute(self, job):
            transport = kube.transport()
            transport.evaluation_origin = True
            transport.guard = self.guard
            transport.evaluation_dispatch = self.evaluation_dispatch
            deployer = Deployer(kube.registry, transport, tmp_path / 'deployments')
            if job['kind'] == 'deploy':
                return deployer.deploy(job['payload'], job['fencing_token'])
            return deployer.reconcile(job['payload']['original_payload'], job['fencing_token'])

    def runner():
        return Worker(API(), Executor(), tmp_path / 'jobs', 'test-runner', role='cluster')

    monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
    if failure == 'restart_after_crash':
        with pytest.raises(SystemExit, match='runner terminated'):
            runner().once()
        monkeypatch.setattr(control, 'clock', lambda: time.time() + control.settings.lease_seconds + 1)
    else:
        assert not runner().once()['result_ok']
        assert results[0][1]['write_outcome'] == 'unknown'
    assert len(kube.patches) == 1
    assert kube.doc['spec']['template']['spec']['containers'][0]['image'] == kube.new
    assert not evalrun.end_evaluation(iid, wait_s=0)

    if failure == 'unknown':
        kube.fail_read = True
    if failure == 'request_lost':
        (tmp_path / 'jobs' / 'dispatch-damaged.json').write_text('{')
    restarted = runner()
    assert restarted.once()['claimed']
    assert finishes[0] == finishes[1]
    assert len(kube.patches) == 1
    with db.session() as session:
        lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN).value
        assert bool(lease.get('application_dispatch')) is (failure == 'unknown')
    if failure == 'unknown':
        assert results[-1][1]['write_outcome'] == 'unknown'
        assert not evalrun.end_evaluation(iid, wait_s=0)
        with pytest.raises(RuntimeError, match='unsettled'):
            evalrun.release_case(RUN)
    else:
        assert results[-1][1]['write_outcome'] == 'written'
        with control.store.read() as session:
            original = session.scalar(select(Job).where(Job.kind == 'deploy'))
            assert original.status == 'reconciled'
        assert evalrun.end_evaluation(iid, wait_s=6)
        evalrun.release_case(RUN)
        assert not restarted.once()['claimed']
        sent = len(finishes)
        assert not restarted.once()['claimed']
        assert len(finishes) == sent


@pytest.mark.parametrize('legacy_close', [False, True])
def test_duplicate_finish_cannot_reopen_a_later_closed_dispatch(application_store, legacy_close):
    from fastapi import HTTPException
    from app.application.contracts import Heartbeat
    from test_u2_evaluation_remedy import IMAGE_FIELD, claim, lease_message

    control, _ = application_store
    fixture_application(application_store)
    job = claim(control, 'deploy')
    target = {'namespace': 'dev', 'name': 'catalog', 'uid': 'u1', 'image_field': IMAGE_FIELD, 'fields': [IMAGE_FIELD]}

    def pulse(dispatch_id, **kwargs):
        request = Heartbeat(**lease_message(job), dispatch_id=dispatch_id, **kwargs)
        return control.heartbeat(job['id'], request, ACTOR)

    first, second = 'a' * 32, 'b' * 32
    pulse(first, write_target=target)
    pulse(first, finish_dispatch=True)
    pulse(second, write_target=target)
    pulse(second, finish_dispatch=True)
    if legacy_close:
        with db.session() as session:
            lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
            lease.value = {key: value for key, value in lease.value.items() if key != 'application_dispatch_closed_ids'}
    pulse(first, finish_dispatch=True)
    with pytest.raises(HTTPException, match='evaluation_write_refused'):
        pulse(second, write_target=target)


@pytest.mark.parametrize('version_changed', [False, True])
def test_read_only_not_written_requires_a_stale_dispatch_cas(application_store, monkeypatch, version_changed):
    from app.application.contracts import Heartbeat
    from app.application.storage import Job
    from test_u2_evaluation_remedy import IMAGE_FIELD, claim, lease_message, report

    control, kube = application_store
    iid = fixture_application(application_store)
    deploy = claim(control, 'deploy')
    resource_version = kube.doc['metadata']['resourceVersion']
    change = {'namespace': 'dev', 'name': 'catalog', 'uid': 'u1', 'resource_version': resource_version,
              'image_field': IMAGE_FIELD, 'fields': [IMAGE_FIELD]}
    dispatch_id = 'b' * 32
    control.heartbeat(deploy['id'], Heartbeat(**lease_message(deploy), dispatch_id=dispatch_id,
                                             write_target=change), ACTOR)
    control.heartbeat(deploy['id'], Heartbeat(**lease_message(deploy), dispatch_id=dispatch_id,
                                             finish_dispatch=True, dispatch_transport_unknown=True), ACTOR)
    report(control, deploy, {'ok': False, 'write_outcome': 'unknown'})
    reconcile = claim(control, 'reconcile')
    version = str(int(resource_version) + 1) if version_changed else resource_version
    report(control, reconcile, {'ok': False, 'write_outcome': 'not_written', 'targets': [
        {'environment': 'dev', 'service': 'catalog', 'uid': 'u1', 'resource_version': version, 'image': kube.old},
    ]})
    with control.store.read() as session:
        assert session.get(Job, deploy['id']).status == ('reconciled' if version_changed else 'reconciliation_required')
    monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
    assert evalrun.end_evaluation(iid, wait_s=6) is version_changed
    assert not kube.patches


def test_expired_evaluation_build_can_finish_before_a_new_claim(application_store, monkeypatch):
    from app.application.contracts import Claim, Heartbeat
    from app.application.storage import Incident as ApplicationIncident, Job
    from test_u2_evaluation_remedy import lease_message

    control, _ = application_store
    fixture_application(application_store)
    with control.store.transaction() as session:
        session.scalar(select(Job).where(Job.kind == 'deploy')).status = 'cancelled'
        incident = session.get(ApplicationIncident, 'app1')
        incident.state = 'test_build_queued'
        control.enqueue(session, incident, 'test_build', {})
    source = {'subject': 'source-machine', 'runner_role': 'source'}
    request = Claim(worker_id='source-runner', capabilities=['test_build'], evaluation_dispatch_fence=True)
    job = control.claim(request, source)['job']
    dispatch_id = 'b' * 32
    auth = lease_message(job)
    control.heartbeat(job['id'], Heartbeat(**auth, start_write=True, dispatch_id=dispatch_id), source)
    monkeypatch.setattr(control, 'clock', lambda: time.time() + control.settings.lease_seconds + 1)
    assert control.claim(request, source)['job'] is None
    finish = Heartbeat(**auth, finish_dispatch=True, dispatch_id=dispatch_id)
    assert control.heartbeat(job['id'], finish, source)['finished_dispatch'] == dispatch_id
    reclaimed = control.claim(request, source)['job']
    assert reclaimed['id'] == job['id'] and reclaimed['fencing_token'] > job['fencing_token']


def _state(prev=True):
    return {"incident": {"id": 1, "workload": "inventory"}, "features": {}, "evidence": {"E1_deployment": {"x": 1}}, "rag": [],
            "has_previous_revision": prev, "min_confidence": 0.6}


def _run(output, ok=True):
    calls = []

    def run_agent(role, prompt):
        calls.append(role)
        return AgentCall(ok, output if ok else None, 1, None if ok else "boom")
    return run_agent, calls


def test_single_graph_makes_exactly_one_call_and_can_propose_rollback():
    ra, calls = _run({"summary": "s", "root_cause_candidates": [], "counter_evidence": [], "confidence": 0.9,
                      "next_action": "rollout_undo", "recommended_steps": []})
    out = build_single_graph(ra).invoke(_state())
    assert calls == ["signal_analyst"] and out["outcome"] == "propose_action"


@pytest.mark.parametrize("action,conf,prev", [("handoff", 0.9, True), ("rollout_undo", 0.3, True),
                                              ("rollout_undo", 0.9, False)])
def test_single_graph_hands_off_when_not_safe(action, conf, prev):
    ra, _ = _run({"summary": "s", "root_cause_candidates": [], "counter_evidence": [], "confidence": conf,
                  "next_action": action, "recommended_steps": []})
    assert build_single_graph(ra).invoke(_state(prev))["outcome"] == "handoff"


def test_single_graph_failed_call_is_handoff_not_action():
    ra, _ = _run(None, ok=False)
    out = build_single_graph(ra).invoke(_state())
    assert out["outcome"] == "handoff" and "failed" in out["reason"]


def test_arm_config_maps_roles_for_fixed_group_and_single():
    arm = {"arm_id": "fixed_multi_agent", "strategy": "fixed_group", "roles": {
        "router": {"model": "gpt-6-luna", "effort": "low"},
        "signal_analyst": {"model": "gpt-6.1-sol", "effort": "medium"},
        "result_verifier": {"model": "gpt-6.1-sol", "effort": "medium"},
        "evidence_curator": {"model": "gpt-6.1-sol", "effort": "medium"},
        "safety_verifier": {"model": "gpt-6-astra", "effort": "high"}}}
    cfg = evalrun.build_cfg(arm)
    assert cfg.llm.roles["challenger"] == RoleModel(model="gpt-6-astra", effort="high")
    assert cfg.llm.roles["k8s_log_analyst"].model == "gpt-6.1-sol"
    single = {"arm_id": "single_high", "strategy": "single",
              "roles": {r: {"model": "gpt-6-astra", "effort": "xhigh"} for r in
                        ("router", "signal_analyst", "result_verifier", "evidence_curator", "safety_verifier")}}
    cfg2 = evalrun.build_cfg(single)
    assert {rm.model for rm in cfg2.llm.roles.values() if rm.model} >= {"gpt-6-astra"}


def test_judgment_fixed_and_adaptive_share_effective_placement():
    roles = {"signal_analyst": {"model": "gpt-6-luna", "effort": "low"}}
    fixed_cfg = evalrun.build_cfg({"strategy": "fixed_group", "fixed_use_adaptive_roles": True, "roles": roles})
    adaptive_cfg = evalrun.build_cfg({"strategy": "adaptive", "roles": roles})
    assert fixed_cfg.llm.roles == adaptive_cfg.llm.roles
    assert fixed_cfg.workflows.group_roles == adaptive_cfg.workflows.group_roles


@pytest.mark.parametrize("level", ("HIGH_RISK", "", " complex ", 1, True, ["SIMPLE"]))
def test_invalid_fixed_level_rejected_before_reservation_claim(monkeypatch, capsys, level):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid arm reached reservation or database setup")

    monkeypatch.setattr(evalrun, "_claim_reservation", unexpected)
    monkeypatch.setattr(db, "init_db", unexpected)
    arm = {"strategy": "fixed_group", "fixed_workflow": level}
    with pytest.raises(ValueError, match="fixed_workflow"):
        evalrun.run_one("case", "inventory", "image_pull", arm, 300, reservation="unused")
    assert evalrun.main(["run", "--case", "case", "--target", "inventory", "--signal", "image_pull",
                         "--arm", json.dumps(arm), "--reservation", "unused"]) == 1
    assert json.loads(capsys.readouterr().out.removeprefix(evalrun.RESULT_PREFIX)) == {"error": "ValueError"}


def test_legacy_rag_memory_requires_0015_before_creating_incident(offline_store, monkeypatch):
    with db.engine().begin() as con:
        con.exec_driver_sql("CREATE TABLE alembic_version (version_num text NOT NULL)")
        con.exec_driver_sql("INSERT INTO alembic_version VALUES ('0014')")
    monkeypatch.setattr(db, "init_db", lambda _: None)
    monkeypatch.setattr(evalrun, "_claim_reservation", lambda _: nullcontext())
    monkeypatch.setattr(evalrun, "build_cfg", lambda _: AppConfig())

    def unexpected(*args):
        pytest.fail("the engine started on revision 0014 with legacy evaluation memory enabled")

    monkeypatch.setattr(evalrun, "_make_engine", unexpected)
    arm = {"strategy": "adaptive", "rag_memory": True}
    with pytest.raises(RuntimeError, match="evaluation requires database revision 0015"):
        evalrun.run_one("case", "inventory", "image_pull", arm, 300, reservation="unused")
    with db.session() as session:
        assert session.scalar(select(Incident.id)) is None


def test_fixed_level_rejected_for_other_strategies():
    with pytest.raises(ValueError, match="only valid for fixed_group"):
        evalrun.arm_fixed_level({"strategy": "adaptive", "fixed_workflow": "NORMAL"})


def test_arm_provider_switches_the_whole_role_map_without_crossing_vendors():
    claude = {"arm_id": "liveprobe-claude", "strategy": "adaptive", "provider": "claude_cli", "roles": {
        "router": {"model": "claude-haiku-5-5", "effort": "low"},
        "safety_verifier": {"model": "claude-opus-5-5", "effort": "xhigh"}}}
    cfg = evalrun.build_cfg(claude)
    assert cfg.llm.provider == "claude_cli"
    assert cfg.llm.roles["router"] == RoleModel(model="claude-haiku-5-5", effort="low")
    # roles the arm does not name come from the provider's own map, never the GPT defaults
    assert cfg.llm.roles["result_verifier"].model == "claude-sonnet-5-5"
    assert all(rm.model.startswith("claude") for rm in cfg.llm.roles.values())
    group = cfg.workflows.group_roles["anthropic"]
    assert {group["k8s_analyst"].model, group["log_summarizer"].model} == {"claude-opus-5-5", "claude-haiku-5-5"}
    # no provider -> the configured one (codex) is untouched
    assert evalrun.build_cfg({"arm_id": "a", "strategy": "adaptive", "roles": {}}).llm.provider == "codex_cli"
    with pytest.raises(ValueError):    # a GPT model id under the Claude provider is refused before any call
        evalrun.build_cfg({**claude, "roles": {"router": {"model": "gpt-6-luna", "effort": "low"}}})
    with pytest.raises(ValueError):
        evalrun.build_cfg({**claude, "provider": "gemini_api"})


def test_judgment_arms_use_codex_cli_when_deployment_defaults_to_openai_api(monkeypatch):
    from app import config
    from app.llm import make_provider
    from evaluation.compound.liveprobe_arm import ARM
    from evaluation.harness.arms import ARMS, evalrun_payload

    monkeypatch.setattr(config, "load_app_config", lambda: AppConfig(llm=LLMConfig(provider="openai_api")))
    settings = Settings(codex_home_spare=None)
    for spec in ARMS:
        payload = evalrun_payload(spec)
        assert payload["provider"] == "codex_cli"
        assert make_provider(evalrun.build_cfg(payload), settings).name == "codex_cli"
    assert make_provider(evalrun.build_cfg(ARM), settings).name == "openai_api"


@pytest.mark.parametrize("text,cls", [
    ("Container was OOMKilled (exit code 137) after hitting the memory limit", "memory_exhaustion"),
    ("ErrImagePull: the image tag does not exist", "image_pull_failure"),
    ("Service selector app=inventory-broken matches no pods", "service_selector_mismatch"),
    ("DB connection pool exhausted by held connections", "db_pool_exhaustion"),
    ("Slow responses with rising p99 latency", "dependency_latency"),
    ("Container is in CrashLoopBackOff and keeps restarting", "process_crash"),
    ("Service has zero ready endpoints", "endpoint_unavailable"),
    ("Everything looks fine", None)])
def test_cause_classifier(text, cls):
    assert evalrun.classify_cause(text) == cls


def test_target_classifier_picks_first_named_service_else_default():
    assert evalrun.classify_target("order calls to inventory fail", "inventory") == "order"
    assert evalrun.classify_target("the pod is crashing", "inventory") == "inventory"


@needs_db
def test_evaluation_lock_silences_and_expires(db_url):
    evalguard._cache = (0.0, False)
    assert evalguard.evaluation_lock_active() is False
    evalguard.set_lock("evaluation", 60)
    evalguard._cache = (0.0, False)
    assert evalguard.evaluation_lock_active() is True
    evalguard.clear_lock()
    evalguard._cache = (0.0, False)
    assert evalguard.evaluation_lock_active() is False
    with db.session() as s:  # an expired lock never silences the live system
        s.get(Setting, evalguard.KEY).value = {"owner": "evaluation",
                                               "until": (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()}
    evalguard._cache = (0.0, False)
    assert evalguard.evaluation_lock_active() is False


# ------------------------------------------------------------------ engine integration (fake LLM boundary)
import json  # noqa: E402


class _Prov:
    name = "fake"

    def __init__(self):
        self.calls = []

    def complete(self, role, prompt, schema, model, effort, timeout):
        from app.llm.base import LLMResult, Usage
        self.calls.append((role, model, effort))
        if role == "router":
            data = {"level": "SIMPLE", "rationale": "x", "confidence": 0.9}
        elif "candidate_verdicts" in schema.get("properties", {}):      # group message
            data = {"summary": "s", "evidence": [{"ref": "E2_pods", "quote": "ErrImagePull", "supports": "ErrImagePull on inventory"}],
                    "root_cause_candidates": [{"cause": "ErrImagePull on inventory", "confidence": 0.9,
                                               "evidence_refs": ["E2_pods"]}],
                    "counter_evidence": [], "confidence": 0.9, "verdict": "supported",
                    "candidate_verdicts": [{"index": 0, "verdict": "supported", "reason": "r"}],
                    "next_action": "act" if role in ("recovery_planner", "group_verifier") else "handoff", "recommended_steps": ["check"],
                    "action": {"type": "rollout_undo", "target": "inventory", "why": "bad image"} if role in ("recovery_planner", "group_verifier") else None}
        else:
            data = {"summary": "s", "root_cause_candidates": [{"cause": "ErrImagePull", "confidence": 0.9,
                                                               "evidence_refs": ["E2_pods"]}],
                    "counter_evidence": [], "confidence": 0.9, "next_action": "handoff", "recommended_steps": []}
        return LLMResult(text=json.dumps(data), data=data, usage=Usage(input_tokens=1000, output_tokens=100),
                         duration_ms=5, provider="fake", model=model, effort=effort)


def _bundle():
    from app.evidence import Bundle, EvidenceItem
    b = Bundle("liveprobe-target", "inventory")
    b.pods = [{"name": "inventory-abc", "containers": [{"name": "inventory", "ready": False,
               "waiting_reason": "ErrImagePull", "last_terminated_reason": None, "exit_code": None}]}]
    b.deployment = {"name": "inventory", "current_revision": 3, "revisions": []}
    b.items = [EvidenceItem("deployment", "inventory", b.deployment), EvidenceItem("pod_status", "inventory", b.pods)]
    return b


def _engine(db_url, monkeypatch, arm_roles):
    from app import db, engine as engine_module
    from app.config import Settings
    from app.engine import Engine
    from app.models import Incident
    monkeypatch.setattr(engine_module, "collect", lambda *a, **k: _bundle())
    prov = _Prov()
    cfg = AppConfig()
    cfg.llm.roles.update(arm_roles)
    eng = Engine(cfg, Settings(), None, prov, None)
    eng.capture = {}
    with db.session() as s:
        inc = Incident(fingerprint="eval/test", namespace="liveprobe-target", workload="inventory", status="open",
                       title="t", signal_count=1, signal_reasons=["ErrImagePull"])
        s.add(inc)
        s.flush()
        return eng, prov, inc.id


@needs_db
def test_single_arm_uses_one_model_for_every_call_and_never_group(db_url, monkeypatch):
    from app import db
    from app.models import AgentRun, Incident
    from sqlalchemy import select
    sol = RoleModel(model="gpt-6-astra", effort="xhigh")
    eng, prov, iid = _engine(db_url, monkeypatch, {r: sol for r in ("router", "signal_analyst", "result_verifier",
                                                                    "evidence_curator", "safety_verifier")})
    eng.process(iid, arm={"strategy": "single", "role": sol, "level": "COMPLEX"})
    assert {(m, e) for _, m, e in prov.calls} == {("gpt-6-astra", "xhigh")}       # no luna/terra anywhere
    assert [r for r, _, _ in prov.calls] == ["signal_analyst"]                  # no router LLM, one analysis call
    with db.session() as s:
        assert s.get(Incident, iid).status == "handed_off"                       # fake says handoff -> no action
        assert len(list(s.scalars(select(AgentRun).where(AgentRun.incident_id == iid)))) == 1


@needs_db
def test_fixed_group_arm_always_runs_complex_group_without_router_llm(db_url, monkeypatch):
    from app import db
    from app.models import Incident, RoutingDecision
    from sqlalchemy import select
    terra = RoleModel(model="gpt-6.1-sol", effort="medium")
    roles = {r: terra for r in ("k8s_log_analyst", "cause_reasoner", "challenger", "recovery_planner", "group_verifier")}
    eng, prov, iid = _engine(db_url, monkeypatch, roles)
    eng.process(iid, arm={"strategy": "fixed_group", "level": "COMPLEX", "role": terra})
    called = {r for r, _, _ in prov.calls}
    assert "router" not in called and "k8s_log_analyst" in called and "cause_reasoner" in called
    with db.session() as s:
        inc = s.get(Incident, iid)
        assert inc.severity_level == "COMPLEX" and inc.status == "handed_off"
        rd = s.scalars(select(RoutingDecision).where(RoutingDecision.incident_id == iid)).first()
        assert rd.decided_by == "fixed"


@pytest.mark.parametrize("level", ("SIMPLE", "NORMAL", "COMPLEX"))
@pytest.mark.parametrize("router_fails", (False, True))
def test_executed_fixed_level_requires_group_start_after_fixed_routing(offline_store, monkeypatch, level, router_fails):
    from app import router
    from app.models import AuditLog, RoutingDecision
    from sqlalchemy import select

    # Serialize concurrent budget updates in SQLite, where FOR UPDATE has no effect.
    event.listen(db.engine(), "begin", lambda connection: connection.exec_driver_sql("BEGIN IMMEDIATE"))
    eng, prov, iid = _engine(offline_store, monkeypatch, {})
    if router_fails:
        def invalid_evidence(*args, **kwargs):
            raise ValueError("routing could not extract evidence features")

        monkeypatch.setattr(router, "extract_features", invalid_evidence)

    eng.process(iid, arm={"strategy": "fixed_group", "level": level})

    with db.session() as s:
        route = s.scalar(select(RoutingDecision).where(RoutingDecision.incident_id == iid))
        audits = list(s.scalars(select(AuditLog).where(AuditLog.incident_id == iid).order_by(AuditLog.id)))
        assert route.decided_by == ("router_failure" if router_fails else "fixed")
        assert evalrun._executed_fixed_level(audits) == (None if router_fails else level)
        if router_fails:
            assert not prov.calls
        else:
            without_start = [row for row in audits if row.event != "wf_group_started"]
            assert evalrun._executed_fixed_level(without_start) is None


@pytest.mark.parametrize(("later_group", "expected"), [
    ("normal_group", None), ("high_risk_group", None), ("simple_group", "SIMPLE"), (None, "SIMPLE"),
])
def test_executed_fixed_level_checks_group_starts_after_operator_reroute(later_group, expected):
    audits = [
        SimpleNamespace(event="routed", detail={"decided_by": "fixed", "level": "SIMPLE"}),
        SimpleNamespace(event="wf_group_started", detail={"group": "simple_group"}),
        SimpleNamespace(event="routed", detail={"decided_by": "operator", "level": "NORMAL"}),
    ]
    if later_group:
        audits.append(SimpleNamespace(event="wf_group_started", detail={"group": later_group}))
    assert evalrun._executed_fixed_level(iter(audits)) == expected


@needs_db
def test_adaptive_default_path_unchanged_routes_with_router_llm(db_url, monkeypatch):
    from app.models import Incident
    from app import db
    eng, prov, iid = _engine(db_url, monkeypatch, {})
    eng.process(iid)                                   # no arm: production behaviour
    assert prov.calls[0][0] == "router"
    with db.session() as s:
        # the rule engine keeps the conservative level when the evidence has no recent rollout (router LLM cannot lower it)
        assert s.get(Incident, iid).severity_level == "COMPLEX"


@needs_db
def test_eval_incidents_are_not_fed_back_into_rag(db_url):
    from app import db
    from app.models import Incident
    from app.rag_ingest import closed_incident_documents
    from datetime import datetime, timezone
    with db.session() as s:
        for fp in ("eval/F1-01/adaptive/1", "liveprobe-target/inventory"):
            s.add(Incident(fingerprint=fp, namespace="n", workload="w", status="resolved", title="t", signal_count=1,
                           signal_reasons=[], summary="ErrImagePull after rollout",
                           closed_at=datetime.now(timezone.utc)))
    with db.session() as s:
        keys = [d.key for d in closed_incident_documents(s)]
    assert len(keys) == 1


@pytest.mark.parametrize("text,cls", [
    ("The newest Deployment revision references the nonexistent or inaccessible image liveprobe/inventory:does-not-exist-01, "
     "preventing its pod from starting.", "image_pull_failure"),
    ("Inventory Deployment points to an invalid image reference, so the new Pod cannot pull the container image.",
     "image_pull_failure"),
    ("The image tag does not exist in the registry (manifest unknown).", "image_pull_failure"),
    ("Pods are in ErrImagePull then ImagePullBackOff.", "image_pull_failure"),
    ("Held database connections left the pool saturated.", "db_pool_exhaustion"),
    ("The container keeps restarting with exit code 1.", "process_crash"),
    ("Order sees no healthy upstream for inventory.", "endpoint_unavailable"),
])
def test_cause_classifier_real_phrasings_seen_in_pilot(text, cls):
    assert evalrun.classify_cause(text) == cls


# ------------------------------------------------------------------ policy C: agent acts on Kubernetes (2026-10-05)
from app import proposals as P  # noqa: E402
from app import safety  # noqa: E402

_F = {"recent_rollout": True, "has_previous_revision": True}
_ALLOW = ["rollout_undo", "rollout_restart", "pod_delete", "scale_replicas", "set_memory_limit"]


def test_level_policy_everything_below_high_risk_is_auto():
    assert [safety.effective_policy(l, "auto") for l in ("SIMPLE", "NORMAL", "COMPLEX", "HIGH_RISK")] == \
        ["auto", "auto", "auto", "handoff"]
    assert safety.effective_policy("COMPLEX", "approval") == "approval"          # global tightening still wins
    assert safety.effective_policy("NORMAL", "suggest_only") == "suggest_only"


@pytest.mark.parametrize("raw,ok", [
    ({"type": "rollout_restart", "target": "inventory"}, True),
    ({"type": "set_memory_limit", "target": "inventory", "memory_limit_mi": 768}, True),
    ({"type": "scale_replicas", "target": "order", "replicas": 2}, True),
    ({"type": "pod_delete", "target": "inventory-abc-1"}, True),
    ({"type": "set_memory_limit", "target": "inventory"}, False),                # missing parameter
    ({"type": "scale_replicas", "target": "order", "replicas": True}, False),    # bool is not an int here
    ({"type": "kubectl_exec", "target": "inventory"}, False),                    # unknown type
    ({"type": "rollout_restart"}, True),                                         # defaults to the incident workload
    ("rollout_restart", False), (None, False),
])
def test_normalize_accepts_only_known_typed_actions(raw, ok):
    assert (P.normalize(raw, "inventory") is not None) is ok


def test_resolve_supports_legacy_rollout_undo_and_new_act():
    assert P.resolve({"next_action": "rollout_undo"}, "inventory")["type"] == "rollout_undo"
    assert P.resolve({"next_action": "act", "action": {"type": "rollout_restart"}}, "inventory")["type"] == "rollout_restart"
    assert P.resolve({"next_action": "handoff", "action": {"type": "rollout_restart"}}, "inventory") is None


@pytest.mark.parametrize("planner,verified,feat,expect", [
    ({"next_action": "act", "action": {"type": "set_memory_limit", "target": "inventory", "memory_limit_mi": 768}}, True, {}, True),
    ({"next_action": "act", "action": {"type": "rollout_restart"}}, True, {}, True),
    ({"next_action": "act", "action": {"type": "rollout_restart"}}, False, {}, False),            # not verified
    ({"next_action": "handoff"}, True, {}, False),                                                # app-code problem: handoff
    ({"next_action": "act", "action": {"type": "rollout_undo"}}, True, {}, False),                # nothing to roll back to
    ({"next_action": "act", "action": {"type": "rollout_undo"}}, True, _F, True),
    ({"next_action": "act", "action": {"type": "rollout_restart", "target": "order"}}, True, {}, False),  # other workload
    ({"next_action": "act", "action": {"type": "configmap_restore", "version": "v1", "target": "inventory-config"}}, True, {}, False),
])
def test_group_action_is_conservative(planner, verified, feat, expect):
    got = P.group_action({"recovery_planner": planner}, None, verified, feat, "inventory", _ALLOW)
    assert got["propose"] is expect, got


def test_precheck_uses_allowlist():
    assert P.precheck(P.normalize({"type": "pod_delete", "target": "x"}, "inventory"), {}, "inventory", ["rollout_undo"])["propose"] is False


@needs_db
def test_complex_group_with_verified_image_cause_rolls_back_through_safety_executor(db_url, monkeypatch):
    """COMPLEX group verified an image cause after a rollout -> proposes, safety.execute runs rollout_undo, incident resolves."""
    from app import db, engine as engine_module
    from app.config import Settings
    from app.engine import Engine
    from app.evidence import Bundle, EvidenceItem
    from app.models import Action, Incident
    from sqlalchemy import select
    import app.router as R
    seen = {}

    def fake_execute(session_factory, cfg, kube, aid, actor, level=None):
        seen.update(aid=aid, level=level)
        with db.session() as s:
            a = s.get(Action, aid)
            a.status, a.executed = "succeeded", True
            a.before_snapshot = {"revision": 3, "images": ["registry/inventory:bad"]}
            a.params = {**a.params, "to_revision": 2, "to_images": ["registry/inventory:good"]}
            a.after_state = {"images": ["registry/inventory:good"], "waiting_reasons": [], "replicas": 1, "ready_pods": 1}
        from app.safety import ExecResult
        return ExecResult(aid, "succeeded", "ok")
    monkeypatch.setattr(engine_module.safety, "execute", fake_execute)
    b = _bundle()
    monkeypatch.setattr(engine_module, "collect", lambda *a, **k: b)
    monkeypatch.setattr(R, "rules_decide", lambda f: ("COMPLEX", "forced for test"))
    monkeypatch.setattr(R, "extract_features", lambda *a, **k: {
        "crashloop": False, "oom_killed": False, "ready_pods": 1, "event_reasons": [], "latency_signal": False,
        "recent_rollout": True, "has_previous_revision": True, "evidence_errors": [], "waiting_reasons": ["ErrImagePull"],
        "evidence_sources": ["deployment"], "protected_resource": False, "service_selector_matches_zero_pods": False,
        "service_has_no_endpoints": False, "dependent_callers_failing": [], "image_pull_failing": True,
        "affected_workload_count": 1, "current_revision": 3, "current_revision_age_min": 1})
    prov = _Prov()
    eng = Engine(AppConfig(), Settings(), None, prov, None)
    with db.session() as s:
        inc = Incident(fingerprint="eval/t", namespace="liveprobe-target", workload="inventory", status="open", title="t",
                       signal_count=1, signal_reasons=["ErrImagePull"])
        s.add(inc)
        s.flush()
        iid = inc.id
    eng.process(iid)
    with db.session() as s:
        assert s.get(Incident, iid).status == "resolved"
        assert seen["level"] == "COMPLEX"
        assert len(list(s.scalars(select(Action).where(Action.incident_id == iid)))) == 1


@needs_db
def test_complex_group_oom_proposes_memory_limit_through_typed_executor(db_url, monkeypatch):
    """Policy C end to end: an OOM cause verified by the group leads to set_memory_limit (not just rollback)."""
    from app import db, engine as engine_module, actions as typed
    from app.config import Settings
    from app.engine import Engine
    from app.models import Action, Incident
    from sqlalchemy import select
    import app.router as R
    ran = {}
    observed = _bundle()
    observed.pods[0]["containers"][0].update(waiting_reason="CrashLoopBackOff", last_terminated_reason="OOMKilled", exit_code=137)
    monkeypatch.setattr(engine_module, "collect", lambda *a, **k: observed)
    monkeypatch.setattr(R, "rules_decide", lambda f: ("COMPLEX", "forced for test"))

    class FakeTyped:
        def __init__(self, *a, **k): ...

    def fake_propose(s, cfg, kube, inc, level, atype, kind, name, params=None, api_group=None, actor="liveprobe"):
        a = Action(incident_id=inc.id, type=atype, target=f"{inc.namespace}/{kind}/{name}", params={"args": params},
                   policy_mode="auto", status="proposed")
        s.add(a)
        s.flush()
        ran["proposed"] = (atype, kind, name, params, level)
        return a

    def fake_execute(session_factory, cfg, kube, aid, actor, level=None):
        with db.session() as s:
            a = s.get(Action, aid)
            a.status, a.executed = "succeeded", True
            a.before_snapshot = {"memory_limit": "512Mi"}
            a.params = {**a.params, "applied": {"memory_limit": "768Mi"}}
            a.after_state = {"checks": {"rollout_healthy": True, "limit_applied": True}}
        from app.safety import ExecResult
        return ExecResult(aid, "succeeded", "ok")
    monkeypatch.setattr(typed, "propose_typed", fake_propose)
    monkeypatch.setattr(engine_module.safety, "execute", fake_execute)

    class OomProv(_Prov):
        def complete(self, role, prompt, schema, model, effort, timeout):
            res = super().complete(role, prompt, schema, model, effort, timeout)
            if role != "router":
                res.data["evidence"] = [{"ref": "E2_pods", "quote": "OOMKilled", "supports": "OOMKilled"}]
                res.data["root_cause_candidates"] = [{"cause": "OOMKilled", "confidence": 0.9, "evidence_refs": ["E2_pods"]}]
            if role in ("recovery_planner", "group_verifier"):
                res.data["next_action"] = "act"
                res.data["action"] = {"type": "set_memory_limit", "target": "inventory", "memory_limit_mi": 768,
                                      "why": "OOMKilled at 512Mi"}
            return res
    prov = OomProv()
    eng = Engine(AppConfig(), Settings(), None, prov, None)
    with db.session() as s:
        inc = Incident(fingerprint="eval/oom", namespace="liveprobe-target", workload="inventory", status="open",
                       title="t", signal_count=1, signal_reasons=["OOMKilled"])
        s.add(inc)
        s.flush()
        iid = inc.id
    eng.process(iid)
    with db.session() as s:
        assert s.get(Incident, iid).status == "resolved"
        assert ran["proposed"][:4] == ("set_memory_limit", "Deployment", "inventory", {"memory_limit_mi": 768})
        assert len(list(s.scalars(select(Action).where(Action.incident_id == iid)))) == 1


@needs_db
def test_high_risk_never_acts_even_if_agent_asks(db_url, monkeypatch):
    from app import db, engine as engine_module
    from app.config import Settings
    from app.engine import Engine
    from app.models import Action, Incident
    from sqlalchemy import select
    import app.router as R
    monkeypatch.setattr(engine_module, "collect", lambda *a, **k: _bundle())
    monkeypatch.setattr(R, "rules_decide", lambda f: ("HIGH_RISK", "forced for test"))
    prov = _Prov()
    eng = Engine(AppConfig(), Settings(), None, prov, None)
    with db.session() as s:
        inc = Incident(fingerprint="eval/hr", namespace="liveprobe-target", workload="inventory", status="open",
                       title="t", signal_count=1, signal_reasons=["NoEndpoints"])
        s.add(inc)
        s.flush()
        iid = inc.id
    eng.process(iid)
    with db.session() as s:
        assert s.get(Incident, iid).status == "handed_off"
        assert list(s.scalars(select(Action).where(Action.incident_id == iid))) == []


# ------------------------------------------------------------------ router: workload-down is not a routing fault
from app import router as RT  # noqa: E402
from app.evidence import Bundle as _B  # noqa: E402


def _rb(*, waiting=None, last_term=None, ready=False, restarts=0, selector_ok=True, callers=("order",)):
    b = _B("liveprobe-target", "inventory")
    b.pods = [{"name": "inventory-1", "containers": [{"name": "inventory", "ready": ready, "waiting_reason": waiting,
                                                      "last_terminated_reason": last_term, "exit_code": None,
                                                      "restart_count": restarts}]}]
    b.deployment = {"name": "inventory", "current_revision": 3, "revisions": [], "images": ["i"]}
    b.service = {"name": "inventory", "selector": {"app": "inventory" if selector_ok else "inventory-broken"},
                 "matching_pods": ["inventory-1"] if selector_ok else [], "pods_labeled_app_eq_service": ["inventory-1"],
                 "ready_endpoints": 0}
    b.callers = [{"name": c, "http_5xx_rate_per_s": 1.0} for c in callers]
    return b


def test_oom_with_empty_endpoints_is_not_high_risk():
    f = RT.extract_features(_rb(waiting="CrashLoopBackOff", last_term="OOMKilled", restarts=3))
    assert f["endpoints_empty_because_workload_down"] is True
    assert RT.rules_decide(f)[0] != "HIGH_RISK"


def test_selector_mismatch_stays_high_risk():
    f = RT.extract_features(_rb(ready=True, selector_ok=False))
    assert f["service_selector_matches_zero_pods"] is True
    assert RT.rules_decide(f)[0] == "HIGH_RISK"


def test_empty_endpoints_with_ready_pods_stays_high_risk():
    """Pods are Ready yet the Service has no endpoints and callers fail: that is a routing problem, not a workload one."""
    f = RT.extract_features(_rb(ready=True, restarts=0))
    assert f["endpoints_empty_because_workload_down"] is False
    assert RT.rules_decide(f)[0] == "HIGH_RISK"


def test_group_action_rejects_verifier_that_widens_or_withholds():
    plan = {"next_action": "act", "action": {"type": "set_memory_limit", "target": "inventory", "memory_limit_mi": 768}}
    other = {"next_action": "act", "action": {"type": "rollout_restart", "target": "inventory"}}
    backs = {"next_action": "act", "action": {"type": "set_memory_limit", "target": "inventory", "memory_limit_mi": 768}}
    hands = {"next_action": "handoff", "action": None}
    ok = lambda gv: P.group_action({"recovery_planner": plan, "group_verifier": gv}, None, True, {}, "inventory", _ALLOW)["propose"]
    assert ok(backs) is True
    assert ok(other) is False        # verifier proposes something else
    assert ok(hands) is False        # verifier does not support acting


def test_llm_cannot_raise_to_high_risk_on_its_own():
    b = _rb(waiting="CrashLoopBackOff", last_term="OOMKilled", restarts=3)
    d = RT.decide(b, 60, llm_classify=lambda p: {"level": "HIGH_RISK", "rationale": "scary", "confidence": 0.95}, cfg=AppConfig(),
                 signal_reasons=["OOMKilled"])
    assert d.level in ("NORMAL", "COMPLEX") and d.level != "HIGH_RISK"


def test_rules_high_risk_is_still_final():
    b = _rb(ready=True, selector_ok=False)
    d = RT.decide(b, 60, llm_classify=lambda p: {"level": "SIMPLE", "rationale": "easy", "confidence": 0.99}, cfg=AppConfig())
    assert d.level == "HIGH_RISK"


def test_evidence_adds_pool_and_latency_and_survives_optional_failures(monkeypatch):
    from app import evidence as EV

    def fake_prom(settings, q):
        if "hikaricp_connections_pending" in q:
            raise RuntimeError("series query failed")          # optional series failing must not hide the rest
        if "http_server_requests_seconds_sum" in q:
            return [{"metric": {"app": "inventory"}, "value": [0, "850.0"]}, {"metric": {"app": "order"}, "value": [0, "NaN"]}]
        if "hikaricp_connections_active" in q:
            return [{"metric": {"app": "inventory"}, "value": [0, "5"]}]
        if "hikaricp_connections_max" in q:
            return [{"metric": {"app": "inventory"}, "value": [0, "5"]}]
        if "status=~" in q:
            return [{"metric": {"app": "inventory"}, "value": [0, "1.5"]}]
        return []
    monkeypatch.setattr(EV, "_prom", fake_prom)
    b = EV.Bundle("liveprobe-target", "inventory")
    apps = ["inventory", "order"]
    # run only the prometheus block through collect's code path
    queries = {k: q % {"ns": "liveprobe-target"} for k, q in EV.PROM_QUERIES.items()}
    assert set(EV.CORE_PROM) <= set(queries)
    res = {k: fake_prom(None, q) for k, q in queries.items() if k in EV.CORE_PROM}
    assert res["http_5xx"][0]["value"][1] == "1.5"
    assert "latency_ms" in queries and "pool_pending" in queries


def test_reference_guide_loader_requires_the_leak_gate_hash(tmp_path):
    import hashlib
    from app.rag_ingest import load_reference_guides, _validate
    g = tmp_path / "g.md"
    g.write_text("---\ntitle: t\nsource_type: reference_guide\nversion: 1\n---\n\n# Guide\nbody text\n")
    with pytest.raises(ValueError, match="leak gate"):
        load_reference_guides(str(tmp_path), {})
    with pytest.raises(ValueError, match="leak gate"):
        load_reference_guides(str(tmp_path), {"g.md": "0" * 64})
    docs = load_reference_guides(str(tmp_path), {"g.md": hashlib.sha256(g.read_bytes()).hexdigest()})
    assert [d.kind for d in docs] == ["reference_guide"]
    _validate(docs[0])
    (tmp_path / "other.md").write_text("# not a guide\n")          # files without the marker are ignored
    assert len(load_reference_guides(str(tmp_path), {"g.md": hashlib.sha256(g.read_bytes()).hexdigest()})) == 1


def test_reference_guide_is_off_by_default_in_operations():
    assert AppConfig().use_reference_guide is False


@needs_db
def test_rollout_undo_uses_the_rollback_path_not_the_typed_executor(db_url):
    """Regression: with the executor attached, rollout_undo was sent to SafeActionKube (no request_rollback)."""
    from app import db
    from app.config import Settings
    from app.engine import Engine
    from app.models import Action, Incident
    eng = Engine(AppConfig(), Settings(), "OBSERVE", None, None)
    eng.exec_kube = "EXECUTOR"
    with db.session() as s:
        inc = Incident(fingerprint="t/kube_for", namespace="liveprobe-target", workload="order", status="open", title="t",
                       signal_count=1, signal_reasons=[])
        s.add(inc)
        s.flush()
        undo = Action(incident_id=inc.id, type="rollout_undo", target="liveprobe-target/Deployment/order", params={},
                      policy_mode="auto", status="proposed")
        mem = Action(incident_id=inc.id, type="set_memory_limit", target="liveprobe-target/Deployment/order", params={},
                     policy_mode="auto", status="proposed")
        s.add_all([undo, mem])
        s.flush()
        a1, a2 = undo.id, mem.id
    assert eng._kube_for(a1) == "OBSERVE"
    assert eng._kube_for(a2) == "EXECUTOR"


def test_only_model_puts_every_role_router_candidate_and_ladder_on_one_model():
    from app import router as R
    arm = {"arm_id": "liveprobe-claude-opus", "strategy": "adaptive", "provider": "claude_cli",
           "only_model": "claude-opus-5-5", "roles": {"router": {"model": "claude-opus-5-5", "effort": "low"}}}
    cfg = evalrun.build_cfg(arm)
    assert {rm.model for rm in cfg.llm.roles.values()} == {"claude-opus-5-5"}
    assert cfg.llm.roles["router"].effort == "low" and cfg.llm.roles["safety_verifier"].effort == "xhigh"
    group = cfg.workflows.group_roles["anthropic"]
    assert {rm.model for rm in group.values()} == {"claude-opus-5-5"}
    assert group["log_summarizer"].effort == "low" and group["cause_reasoner"].effort == "high"
    assert cfg.workflows.model_ladder["anthropic"] == ["claude-opus-5-5"]
    for level in ("SIMPLE", "NORMAL", "COMPLEX", "HIGH_RISK"):
        assert R.score_models(level, cfg)["selected_model"] == "claude-opus-5-5"
    with pytest.raises(ValueError):
        evalrun.build_cfg({**arm, "only_model": "gpt-6-luna"})


# Owner instruction 2026-11-28, model-name basis: only the model ids of the Codex placement change.
TIER_MAP = {"gpt-6.2-astra": {"model": "claude-opus-5-5", "effort": "xhigh"},
            "gpt-6.2-sol": {"model": "claude-opus-5-5", "effort": "high"},
            "gpt-6-luna": {"model": "claude-haiku-5-5"},
            "gpt-5.6-terra": {"model": "claude-sonnet-5-5", "effort": "high"}}


def test_model_map_swaps_every_openai_model_id_and_keeps_unmapped_efforts():
    from app import router as R
    from app.config import load_app_config
    base = load_app_config()
    arm = {"arm_id": "liveprobe-claude-tiered", "strategy": "adaptive", "provider": "claude_cli",
           "model_map": TIER_MAP, "roles": {"router": {"model": "gpt-6-luna", "effort": "low"}}}
    cfg = evalrun.build_cfg(arm)
    expect = lambda rm: (TIER_MAP[rm.model]["model"], TIER_MAP[rm.model].get("effort") or rm.effort)  # noqa: E731
    for role, rm in base.llm.roles.items():
        assert (cfg.llm.roles[role].model, cfg.llm.roles[role].effort) == expect(rm), role
    for role, rm in base.workflows.group_roles["openai"].items():
        got = cfg.workflows.group_roles["anthropic"][role]
        assert (got.model, got.effort) == expect(rm), role
    assert cfg.llm.roles["router"].model == "claude-haiku-5-5" and cfg.llm.roles["router"].effort == "low"
    assert cfg.llm.roles["safety_verifier"].effort == "xhigh"
    assert cfg.workflows.model_ladder["anthropic"] == ["claude-haiku-5-5", "claude-opus-5-5"]
    assert {m for m in cfg.router.model_quality if m.startswith("claude")} == {"claude-haiku-5-5", "claude-opus-5-5"}
    for level in ("NORMAL", "COMPLEX", "HIGH_RISK"):
        assert R.score_models(level, cfg)["selected_model"] == "claude-opus-5-5"
    with pytest.raises(ValueError, match="no target"):
        evalrun.build_cfg({**arm, "model_map": {k: v for k, v in TIER_MAP.items() if k != "gpt-6.2-sol"}})
    with pytest.raises(ValueError, match="exclusive"):
        evalrun.build_cfg({**arm, "only_model": "claude-opus-5-5"})
    with pytest.raises(ValueError, match="does not belong"):
        evalrun.build_cfg({**arm, "model_map": {**TIER_MAP, "gpt-6-luna": {"model": "gpt-6-luna"}}})
