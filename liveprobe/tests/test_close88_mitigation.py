"""Closing-88 (2026-12-16): why LiveProbe stopped recovering simple faults, one test per cause.

Re-measuring the October cases showed no successful restart, scale, memory or Pod action since 2026-11-18. The causes were an admission
policy that still listed retired system names (recorded as a "conflict"), evidence without the Pods and the setting of
a failing dependency, and no rule for mitigating an outage whose cause is still open.
"""
from dataclasses import replace
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import evidence_depth as D, evidence_relations as R, findings_ko
from app.actions import SafeActionKube, TargetConflict, admission_refusal, propose_typed
from app.proposals import ACTION_RULES, MITIGATE_FIRST
from app.safety import Denied
from app import actions, db, safety
from app.models import Action
from app.models import AuditLog, Incident, RunControl, Setting
from sqlalchemy import select
from test_rr_a1_execution import bind_test_reservation, offline_store
from test_rr_a2_evidence import bundle as planner_bundle, make_service, open_question, seed_evidence, unsure
from test_typed_actions import ExecKube, NS, cfg, mk_incident, run

NOW = datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc)
POLICY = ("deployments.apps \"inventory\" is invalid: : ValidatingAdmissionPolicy 'safe-action-executor-bounds' with "
          "binding 'safe-action-executor-bounds' denied request: only managed P18 system deployments may be tuned")


class ApiError(Exception):
    def __init__(self, status, message=None):
        self.status, self.body = status, json.dumps({"code": status, "message": message}) if message else None


def writer(error):
    def patch(*_args, **_kwargs):
        raise error
    return SafeActionKube(None, None, SimpleNamespace(patch_namespaced_deployment=patch), ApiError)


def test_admission_refusal_is_not_recorded_as_a_conflict():
    with pytest.raises(actions.Denied) as refused:
        writer(ApiError(422, POLICY)).patch_deployment_json("liveprobe-target", "inventory", [])
    assert "safe-action-executor-bounds: only managed P18 system deployments may be tuned" in str(refused.value)
    webhook = ApiError(400, 'admission webhook "guard.example" denied the request: image not approved')
    assert admission_refusal(webhook) == "guard.example: image not approved"


@pytest.mark.parametrize("error", [ApiError(422), ApiError(409, "the object has been modified"),
                                   ApiError(422, "the server rejected our request due to an error in our request")])
def test_failed_precondition_stays_a_conflict(error):
    with pytest.raises(TargetConflict):
        writer(error).patch_deployment_json("liveprobe-target", "inventory", [])


@pytest.mark.parametrize(("body", "expected"), [(None, None), ("not json", None), ("[]", None), ("null", None)])
def test_unreadable_error_body_is_no_refusal(body, expected):
    assert admission_refusal(SimpleNamespace(body=body)) is expected


def restart_with(kube, interfere, monkeypatch, kind="rollout_restart", params=None):
    """Run one approved change while `interfere` changes the object before the first write attempts."""
    with db.session() as s:
        inc = mk_incident(s)
        action = propose_typed(s, cfg(), kube, inc, "SIMPLE", kind, "Deployment", "inventory", params)
        aid = action.id
    original, calls = kube.patch_deployment_json, []

    def patch(ns, name, ops):
        calls.append(name)
        interfere(kube.deployments["inventory"]["metadata"], len(calls))
        return original(ns, name, ops)

    monkeypatch.setattr(kube, "patch_deployment_json", patch)
    return run(kube, aid), calls


def actions_guard(monkeypatch, seen):
    from app import remediation_plans

    original = remediation_plans.final_write_check

    def check(*args, **kwargs):
        seen.append(kwargs.get("write_kind"))
        return original(*args, **kwargs)

    monkeypatch.setattr(remediation_plans, "final_write_check", check)
    monkeypatch.setattr(actions, "final_write_check", check, raising=False)
    return check


@pytest.mark.parametrize(("kind", "params"), [("rollout_restart", None), ("scale_replicas", {"replicas": 2}),
                                              ("set_memory_limit", {"memory_limit_mi": 640})])
def test_status_only_change_retries_the_same_approved_write(offline_store, monkeypatch, kind, params):
    def status_moves_once(metadata, call):
        if call == 1:
            metadata["resourceVersion"] = "status-update"

    guarded = []
    check = actions_guard(monkeypatch, guarded)
    result, calls = restart_with(ExecKube(), status_moves_once, monkeypatch, kind, params)
    assert result.status == "succeeded" and len(calls) == 2
    assert len(guarded) >= 2 and check   # the send guard ran again for the second attempt
    with db.session() as s:
        assert s.scalar(select(AuditLog.id).where(AuditLog.event == "action_retried"))


def test_changed_generation_is_never_retried(offline_store, monkeypatch):
    def spec_changes(metadata, call):
        metadata.update(resourceVersion=f"spec-{call}", generation=metadata["generation"] + 1)

    result, calls = restart_with(ExecKube(), spec_changes, monkeypatch)
    assert result.status == "failed" and "conflict" in result.reason and len(calls) == 1


def test_retries_are_bounded(offline_store, monkeypatch):
    result, calls = restart_with(ExecKube(), lambda metadata, call: metadata.update(resourceVersion=f"s-{call}"), monkeypatch)
    assert result.status == "failed" and len(calls) == actions.CONFLICT_ATTEMPTS


def test_unmoved_object_is_not_retried(offline_store, monkeypatch):
    kube = ExecKube()
    kube.raise_on_patch = TargetConflict("HTTP 422")
    result, calls = restart_with(kube, lambda metadata, call: None, monkeypatch)
    assert result.status == "failed" and len(calls) == 1


def test_failed_read_after_a_conflict_is_no_unknown_write(offline_store, monkeypatch):
    kube = ExecKube()

    def api_goes_away(metadata, call):
        metadata["resourceVersion"] = "status-update"
        monkeypatch.setattr(kube, "get_deployment", lambda *args: (_ for _ in ()).throw(TimeoutError("read timed out")))

    result, calls = restart_with(kube, api_goes_away, monkeypatch)
    assert result.status == "failed" and "conflict" in result.reason and len(calls) == 1


def test_actions_with_several_writes_are_not_retried():
    assert actions.RETRY_ON_CONFLICT == {"pod_delete", "rollout_restart", "scale_replicas", "set_memory_limit"}


# ------------------------------------------------------------------ rollback inside an evaluation
def rollback_case(uid="uid-inventory", control=None):
    with db.session() as s:
        inc = mk_incident(s)
        inc.status, inc.severity_level, inc.evaluation_run_id = "action_pending", "NORMAL", "round-a"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=10)
        inc.handoff = {"evaluation_reservation": [{"kind": "Deployment", "namespace": NS, "name": "inventory", "uid": uid,
                                                   "fields": ["/spec/template/spec/containers/0/image"]}]}
        bind_test_reservation(s, inc)
        if control:
            s.add(RunControl(incident_id=inc.id, state=control))
        action = Action(incident_id=inc.id, type="rollout_undo", target=f"{NS}/Deployment/inventory",
                        status="pending_approval", policy_mode="approval", lock_key=f"{NS}/workload/inventory")
        s.add(action)
        s.flush()
        db.audit(s, "operator", "action_approved", inc.id, action_id=action.id)
        return inc.id, action.id


def rollback_kube(monkeypatch, before_check=lambda: None):
    kube, sent = ExecKube(), []

    def request_rollback(ns, name, *, grant):
        sent.append((ns, name))
        raise RuntimeError("controller stand-in")

    def previous(*args):
        before_check()
        return {"metadata": {"name": "inventory-previous", "uid": "rs", "annotations": {}}}

    monkeypatch.setattr(kube, "request_rollback", request_rollback, raising=False)
    monkeypatch.setattr(safety.rollback_grant, "load_key", lambda: b"k" * 32)
    monkeypatch.setattr(safety, "check_action", lambda *args, **kwargs: {})
    monkeypatch.setattr(safety, "select_previous_revision", previous)
    return kube, sent


def test_reserved_rollback_is_sent(offline_store, monkeypatch):
    _, aid = rollback_case()
    kube, sent = rollback_kube(monkeypatch)
    safety.execute(db.session, cfg(), kube, aid, "operator", level="NORMAL")
    assert sent == [(NS, "inventory")]


@pytest.mark.parametrize("change", ["uid", "lease", "deadline", "pause", "lookup"])
def test_refused_rollback_is_not_sent_and_names_the_reason(offline_store, monkeypatch, change):
    from app import evalrun, remediation_plans

    iid, aid = rollback_case("other-uid" if change == "uid" else "uid-inventory")

    def before_check():
        with db.session() as s:
            if change == "lease":
                row = s.get(Setting, evalrun.DRIVER_PREFIX + str(iid))
                row.value = {**row.value, "deadline": 1}
            elif change == "deadline":
                s.get(Incident, iid).evaluation_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
            elif change == "pause":
                s.add(RunControl(incident_id=iid, state="paused"))

    kube, sent = rollback_kube(monkeypatch, before_check)
    if change == "lookup":
        monkeypatch.setattr(remediation_plans, "final_write_check",
                            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("select secret from table")))
    result = safety.execute(db.session, cfg(), kube, aid, "operator", level="NORMAL")
    expected = {"uid": "evaluation_reservation_required", "deadline": "skipped_after_deadline",
                "lookup": "write_controls_unavailable"}.get(change)
    assert sent == [] and result.status == "denied"
    assert ":" not in result.reason and (expected is None or result.reason == expected)
    with db.session() as s:
        action = s.get(Action, aid)
        assert action.executed is False
        assert action.after_state == {"write_outcome": "not_sent", "skipped": result.reason}


def test_paused_run_waits_instead_of_refusing_the_rollback(offline_store, monkeypatch):
    from app.config import Settings
    from app.engine import Engine

    class Waiting(Exception):
        pass

    def gate(*args, **kwargs):
        raise Waiting

    iid, aid = rollback_case(control="paused")
    engine = Engine(cfg(), Settings(), ExecKube(), SimpleNamespace(), None)
    monkeypatch.setattr("app.engine.runlog.gate", gate)
    with pytest.raises(Waiting):
        engine.run_action(iid, aid, "operator")
    with db.session() as s:
        assert s.get(Action, aid).status == "pending_approval" and s.get(Incident, iid).status == "action_pending"


# ------------------------------------------------------------------ evidence of a failing dependency
def old_pod(name, owner_uid, created):
    return {"metadata": {"name": name, "uid": f"{name}-uid", "creationTimestamp": created.isoformat(),
                         "ownerReferences": [{"kind": "ReplicaSet", "uid": owner_uid, "controller": True}]}}


def run_pod_names(scope):
    pods = [old_pod("inventory-1", "rs-inventory", NOW - timedelta(days=1)),
            old_pod("unrelated-1", "rs-other", NOW - timedelta(days=1)),
            old_pod("inventory-2", "rs-inventory", NOW + timedelta(seconds=5))]
    sets = [{"metadata": {"uid": "rs-inventory", "ownerReferences": [{"uid": "dep-inventory"}]}}]
    kube = SimpleNamespace(list_pods=lambda ns: pods, list_replicasets=lambda ns: sets)
    return [p["metadata"]["name"] for p in R.run_pods(kube, "dev", scope)]


def test_standing_services_keep_their_older_pods_and_fixtures_do_not():
    uids = frozenset({"dep-inventory"})
    assert run_pod_names(R.RunScope(NOW, uids, fixture=False)) == ["inventory-1", "inventory-2"]
    assert run_pod_names(R.RunScope(NOW, uids)) == ["inventory-2"]
    # Without a reserved object nothing proves which older Pods belong to the case.
    assert "inventory-1" not in run_pod_names(R.RunScope(NOW, fixture=False))


@pytest.mark.parametrize(("receipt", "fixture"), [(None, False), (NOW.isoformat(), True)])
def test_scope_knows_whether_a_fixture_was_created(receipt, fixture):
    incident = SimpleNamespace(evaluation_run_id="run", created_at=NOW, namespace="dev", handoff={
        "evaluation_fixture_created_at": receipt, "evaluation_reservation": [{"uid": "dep-inventory"}]})
    assert R.RunScope.from_incident(incident).fixture is fixture


class ConfigReader:
    def to_dict(self, value):
        return value

    class core:
        @staticmethod
        def read_namespaced_config_map(name, ns, **_kwargs):
            return {"data": {"INVENTORY_URL": "http://inventory.dev.svc:8080/?token=value-kept-out", "LOG": "INFO"}}


def test_dependency_settings_name_the_setting_and_never_its_value():
    template = {"spec": {"containers": [{"name": "order", "envFrom": [{"configMapRef": {"name": "order-config"}}],
                                         "env": [{"name": "CACHE", "value": "redis://cache:6379"}]}]}}
    found = D.dependency_settings(ConfigReader(), "dev", template, {"inventory", "cache", "order"}, "order", None, ("extra",))
    assert found == {"cache": ["env CACHE"], "inventory": ["ConfigMap order-config key INVENTORY_URL"]}
    assert "value-kept-out" not in json.dumps(found) and "8080" not in json.dumps(found)


def dependency(**changes):
    return {"service": "inventory", "ready_endpoints": 0, "selector_matches": ["inventory-1"], "selector": {"app": "inventory"},
            "named_by_workload_settings": ["ConfigMap order-config key INVENTORY_URL"],
            "pods": [{"name": "inventory-1", "phase": "Running", "ready": None, "restarts": 0, "labels": {"app": "x"}}],
            **changes}


def test_dependency_without_ready_endpoints_becomes_a_finding():
    metrics = {"http_5xx_rate_per_s": {"order": 0.6218, "inventory": 0}}
    (row,) = D.dependency_findings([dependency()], "order", metrics)
    assert row["dependency"] == "inventory" and row["workload_5xx_per_s"] == 0.622
    assert row["pods"] == [{"name": "inventory-1", "phase": "Running", "ready": None, "restarts": 0}]
    shown = findings_ko.finding_ko(row)
    assert shown["severity"] == "danger" and "INVENTORY_URL" in shown["detail_ko"]


@pytest.mark.parametrize("changes", [{"ready_endpoints": 1}, {"ready_endpoints": None},
                                     {"named_by_workload_settings": []}, {"selector": {}}])
def test_no_finding_for_a_ready_unread_unnamed_or_external_dependency(changes):
    assert D.dependency_findings([dependency(**changes)], "order") == []


# ------------------------------------------------------------------ one rule for roles and planner
def test_roles_and_planner_share_the_mitigation_rule():
    from app import remediation_plans

    assert MITIGATE_FIRST in ACTION_RULES
    assert remediation_plans.MITIGATE_FIRST is MITIGATE_FIRST
    for limit in ("image pull failure", "startup exception", "if none was tried in this incident", "keeps its own data in the Pod"):
        assert limit in MITIGATE_FIRST
    # A full pool with timeouts is covered, one low sample is no recovery, and a cause outside the process still rules it out.
    for part in ("db_pool_state", "a single low sample does not show", "no slow, blocked or unreachable database",
                 "no recent change that explains it", "changed_by_last_rollout lists", "no reason to withhold this restart",
                 "Undoing that change then comes before this restart"):
        assert part in MITIGATE_FIRST
    assert MITIGATE_FIRST.index("The exclusions above apply to every case") > MITIGATE_FIRST.index("db_pool_state")


def test_a_restart_is_no_recent_change_and_a_real_change_names_its_parts():
    """Rehearsal 2175: the restart that had repaired the incident before was read as a recent change."""
    from copy import deepcopy
    from app.evidence import _deployment_summary
    from conftest import mk_dep, mk_rs

    def summary(edit):
        dep, rows = mk_dep("inventory", 2, "img"), [mk_rs("rs-1", "inventory", 1, "img"), mk_rs("rs-2", "inventory", 2, "img")]
        rows[0]["spec"]["template"]["metadata"] = {"labels": {"app": "inventory", "pod-template-hash": "a"},
                                                   "annotations": {"prometheus.io/port": "8080"}}
        rows[1]["spec"]["template"] = deepcopy(rows[0]["spec"]["template"])
        rows[1]["spec"]["template"]["metadata"]["labels"]["pod-template-hash"] = "b"
        edit(rows[1]["spec"]["template"])
        got = _deployment_summary("dev", "inventory", dep, rows)
        assert got["changed_by_last_rollout"] == got["revisions"][0]["changed"]
        assert "changed" not in got["revisions"][1]         # nothing older to compare with
        return got["revisions"][0]["changed"]

    for marker in ("kubectl.kubernetes.io/restartedAt", "liveprobe.io/restarted-at"):
        assert summary(lambda t: t["metadata"]["annotations"].update({marker: NOW.isoformat()})) == []

    def change(template):
        template["metadata"]["annotations"]["team"] = "x"
        template["spec"]["containers"][0].update(image="other", env=[{"name": "DB_PASSWORD", "value": "do-not-show"}])
        template["spec"]["volumes"] = [{"name": "v", "emptyDir": {}}]
    container = mk_rs("rs", "inventory", 1, "img")["spec"]["template"]["spec"]["containers"][0]["name"]
    assert summary(change) == sorted(["annotation team", f"container {container} image", f"container {container} env", "volumes"])


def test_every_reader_sees_what_the_changed_by_last_rollout():
    """Rehearsal 2180: the planner's shortened evidence kept the rollout time and dropped what the rollout changed."""
    import json
    from app.analysis_context import bounded_view
    from app.evidence import _deployment_summary
    from app.reinvestigation import evidence_text
    from conftest import mk_dep, mk_rs

    rows = [mk_rs(f"rs-{n}", "inventory", n, "registry.example/inventory@sha256:" + "a" * 64) for n in range(1, 12)]
    dep = mk_dep("inventory", 11, "registry.example/inventory@sha256:" + "a" * 64)
    for changed in ([], ["container inventory resources"]):
        rows[-1]["spec"]["template"]["spec"]["containers"][0]["resources"] = {"limits": {"memory": "512Mi"}} if changed else {}
        payload = _deployment_summary("dev", "inventory", dep, rows)
        name = rows[-1]["spec"]["template"]["spec"]["containers"][0]["name"]
        expected = [f"container {name} resources"] if changed else []
        payload["probes"] = {"inventory": {"liveness": {"path": "/" + "x" * 600}}}
        stored = dict(sorted(payload.items()))              # JSONB does not keep the order of the keys
        assert json.loads(evidence_text(stored))["changed_by_last_rollout"] == expected
        assert f'"changed_by_last_rollout": {json.dumps(expected)}' in bounded_view({"E1_deployment": stored}, {}, [], 400)


def test_rollback_check_runs_before_the_request(monkeypatch):
    sent = []
    dep = {"metadata": {"name": "inventory", "uid": "dep-inventory", "labels": {}, "annotations": {}},
           "spec": {"template": {"metadata": {}, "spec": {"containers": [{"name": "inventory", "image": "bad"}]}}}}
    kube = SimpleNamespace(get_deployment=lambda ns, name: dep, list_replicasets=lambda ns: [],
                           request_rollback=lambda *args, **kwargs: sent.append(args))
    monkeypatch.setattr(safety, "select_previous_revision", lambda *args: {"metadata": {"name": "previous"}})

    def refuse(current):
        assert current["metadata"]["uid"] == "dep-inventory"
        raise Denied("skipped_after_deadline")

    with pytest.raises(Denied, match="skipped_after_deadline"):
        safety.rollout_undo(kube, "dev", "inventory", incident_id=1, action_id=1, grant_key=b"k" * 32, before_send=refuse)
    assert sent == []


# ------------------------------------------------------------------ the grader reads the same statement in other words
@pytest.mark.parametrize(("text", "expected"), [
    ("The sole inventory container repeatedly exits, most recently with code 70", "process_crash"),
    ("The order container exited with code 70 eight times", "process_crash"),
    ("Repeated exits of the sole order container left the Service without a backend", "process_crash"),
    ("most recently with exit code 70", "process_crash"),
    ("The container exited with code 137", "memory_exhaustion"),
    ("The order Service has zero ready endpoints", "endpoint_unavailable"),
    ("The client exits the retry loop after three attempts", None),
    ("The batch job exits with code 0 after finishing", None),
    ("The init container exited with status 0", None),
    ("The workload repeatedly reads the exit file", None),
    ("The worker exited with code 1370", None),
    ("The container exited with a non-zero status", "process_crash"),
])
def test_cause_classes(text, expected):
    from app.evalrun import classify_cause

    assert classify_cause(text) == expected


# ---------------------------------------------------------------- a slow service is compared with its own usual level
SLOW = {"mean_latency_ms_1m": {"shop-stock": 64.9, "order": 20.0}, "usual_latency_ms_24h": {"shop-stock": 5.3, "order": 5.0}}


@pytest.mark.parametrize(("current", "usual", "above"), [
    (64.9, 5.3, True), (55.3, 5.3, False), (20.0, 5.3, False),   # small services: at least 50 ms above the usual level
    (900.0, 350.0, False), (1060.0, 350.0, True),                # slow ones: more than three times the usual level
    (64.9, None, False), (None, 5.3, False), (float("nan"), 5.3, False)])
def test_latency_is_compared_with_the_usual_level(current, usual, above):
    from app.router import latency_above_usual

    metrics = {"mean_latency_ms_1m": {"a": current}, "usual_latency_ms_24h": {} if usual is None else {"a": usual}}
    assert bool(latency_above_usual(metrics, "a")) is above


def test_slow_service_below_the_alert_threshold_is_not_closed_as_recovered():
    from test_evidence_depth import healthy_pair

    from app.observed_recovery import recovery_proof

    first, second = healthy_pair()
    for b in (first, second):
        b.metrics = dict(SLOW)
    assert recovery_proof(first, second, ["TargetHighLatency"]) is None
    assert recovery_proof(first, second, ["TargetWorkloadCrashLooping"])   # other signals keep their own proof
    second.metrics = {**SLOW, "mean_latency_ms_1m": {"shop-stock": 9.0}}
    assert recovery_proof(first, second, ["TargetHighLatency"]) is None     # both reads must be near the usual level
    first.metrics = second.metrics
    assert recovery_proof(first, second, ["TargetHighLatency"])


@pytest.mark.parametrize(("metrics", "signal", "state"), [
    (SLOW, "TargetHighLatency", "fault_observed"),
    ({**SLOW, "usual_latency_ms_24h": {}}, "TargetHighLatency", "currently_healthy"),
    (SLOW, "TargetWorkloadCrashLooping", "currently_healthy")])
def test_router_analyses_a_latency_incident_that_is_still_slow(metrics, signal, state):
    from test_evidence_depth import healthy_pair

    from app.router import decide

    bundle, _ = healthy_pair()
    bundle.metrics = metrics
    bundle.pods[0]["containers"][0].update(last_terminated_reason=None, last_terminated_at=None, restart_count=0)
    assert decide(bundle, 15, signal_reasons=[signal]).features["evidence_state"] == state


@pytest.mark.parametrize("broken", [False, True])
def test_usual_level_is_read_from_before_the_run_and_stays_optional(monkeypatch, broken):
    from app import evidence

    asked = []

    def prom(_settings, query, **options):
        asked.append((query, options))
        if "[24h:5m]" in query:
            if broken:
                raise TimeoutError("slow store")
            return [{"metric": {"app": "order"}, "value": [0, "5.04"]}, {"metric": {"app": "other"}, "value": [0, "7"]},
                    {"metric": {"app": "idle"}, "value": [0, "NaN"]}]
        if query.startswith("1000 *"):
            return [{"metric": {"app": "order"}, "value": [0, "81.1"]}]
        return []

    monkeypatch.setattr(evidence, "_prom", prom)
    started = datetime.now(timezone.utc) - timedelta(seconds=75)
    b = evidence._collect_prom(None, "dev", "order", ["order", "idle"], float("inf"), since=started)
    assert b.metrics["mean_latency_ms_1m"] == {"order": 81.1}
    assert b.metrics.get("usual_latency_ms_24h") == (None if broken else {"order": 5.0})
    assert [options for query, options in asked if "[24h:5m]" in query] == [{}]      # a reference, not evidence of the run
    assert all("since" in options for query, options in asked if "[24h:5m]" not in query)


def test_slow_neighbour_is_named_with_numbers():
    rows = D.latency_findings(SLOW, "order")
    assert rows == [{"kind": "latency_above_usual", "workload": "shop-stock", "mean_latency_ms_1m": 64.9,
                     "usual_latency_ms_24h": 5.3, "times_usual": 12.2}]
    assert "평소 5.3ms" in findings_ko.finding_ko(rows[0])["detail_ko"]
    assert D.latency_findings({}, "order") == D.latency_findings(None, "order") == []


# ---------------------------------------------------------------- load and latency count real requests from real callers
def test_health_checks_and_scrapes_count_neither_as_latency_nor_as_calls(monkeypatch):
    from app.evidence import PROM_QUERIES, USUAL_LATENCY_QUERY

    assert PROM_QUERIES["latency_ms"].count('uri!~"/actuator.*"') == USUAL_LATENCY_QUERY.count('uri!~"/actuator.*"') == 2
    asked = []

    class Reply:
        def raise_for_status(self): pass
        def json(self): return {"data": {"result": []}}

    import httpx

    monkeypatch.setattr(httpx, "get", lambda _url, params, timeout: asked.append(params["query"]) or Reply())
    monkeypatch.setattr("app.observation_sources.adapter_url", lambda *_: "http://metrics")
    D.query_request_rates(None, "dev", ["order", "inventory"], None)
    assert len(asked) == 2 and all('uri!~"/actuator.*"' in query for query in asked)


def test_callers_scaled_to_zero_do_not_displace_a_real_caller(monkeypatch):
    def deployment(name, replicas):
        return {"metadata": {"name": name}, "spec": {"replicas": replicas, "template": {}}}

    rows = [deployment("catalog", 1), *(deployment(f"idle-{n}", 0) for n in range(4)), deployment("order", 1)]
    monkeypatch.setattr(D, "_raw", lambda _kube: SimpleNamespace(list_deployments=lambda _ns: rows))
    monkeypatch.setattr(D, "dependency_names", lambda *_args, **_options: ["inventory"])
    assert D.caller_names(None, "dev", "inventory", {"inventory"}, None) == ["catalog", "order"]


# ---------------------------------------------------------------- an unproven cause reaches the planner before a person
@pytest.mark.parametrize(("errors", "final_kind", "expected"), [
    (["evidence_failure"], None, True), (["evidence_failure", "group_stop"], None, False),
    (["invalid_output"], None, False), (["evidence_failure"], "timeout", False), ([], None, False)])
def test_only_an_unproven_cause_is_handed_to_the_planner(errors, final_kind, expected):
    from app.reinvestigation import only_cause_unproven

    attempts = [{"role": "coordinator", "final_kind": "invalid_output"}, {"role": "coordinator", "final_kind": final_kind},
                {"role": "router", "required": False, "final_kind": "timeout"}]
    assert only_cause_unproven({"analysis_errors": errors, "role_attempts": attempts}) is expected
    assert only_cause_unproven({"analysis_errors": errors}) is False


@pytest.mark.autonomy
@pytest.mark.parametrize(("errors", "confident"), [
    (["evidence_failure"], True), (["evidence_failure"], False), (["group_stop"], True)])
def test_planner_is_asked_before_a_person_when_only_the_cause_is_open(offline_store, monkeypatch, errors, confident):
    from app.models import RemediationPlan, WorkflowRun
    from test_remediation_plans import Planner, output

    pid = seed_evidence(planner_bundle(), severity="NORMAL")
    with db.session() as s:
        s.get(Incident, 1).handoff = {"workflow_status": "unverified"}
        run = s.scalar(select(WorkflowRun))
        run.snapshot = {**run.snapshot, "analysis_errors": errors, "role_attempts": [
            {"role": "coordinator", "required": True, "final_kind": None, "attempt_errors": [{"kind": errors[0]}]}]}
    planner = Planner(output() if confident else unsure())
    service, _ = make_service(monkeypatch, planner, planner_bundle())
    service.tick()
    asked = open_question()
    with db.session() as s:
        plan = s.get(RemediationPlan, pid)
        if errors == ["evidence_failure"] and confident:
            assert asked is None and plan.plan_sha256      # a prepared plan that still needs the usual approval
        else:
            # A failed analysis, or a planner without a plan: the same question with the same facts as before.
            assert asked["reason_code"] == "analysis_incomplete" and plan.plan_sha256 is None
    assert bool(planner.calls) is (errors == ["evidence_failure"])


@pytest.mark.parametrize(("clears_at", "joins", "recovered", "reads"), [
    (60, False, True, 2),          # the usual case: the rate window has left the old Pod behind
    (90, False, True, 4),          # the old Pod's errors stay in the metrics a little longer
    (60, True, True, 2),           # another supported signal joined the incident during the wait
    (999, False, False, 6)])       # the fault is still there: no proof, and the wait has an end
def test_recovery_after_a_direct_action_is_read_until_the_old_pod_left_the_metrics(
        offline_store, monkeypatch, clears_at, joins, recovered, reads):
    """Rehearsal F3-06 on 26.45: the first direct restart that worked was read after 1 and 4 seconds and called unproven."""
    from app import engine as E
    from app.config import AppConfig, Settings
    from test_evidence_depth import healthy_pair

    with db.session() as s:
        s.add(Incident(id=1, namespace="dev", workload="shop-stock", fingerprint="f", status="analyzing",
                       signal_reasons=["TargetWorkloadCrashLooping"]))
        s.flush()
        s.add(Action(id=1, incident_id=1, type="rollout_restart", target="dev/Deployment/shop-stock", params={},
                     policy_mode="auto", status="approved", executed=True))
    engine = E.Engine(AppConfig(), Settings(background=False), None, None, None)
    slept, collected, proofs = [], [], []
    monkeypatch.setattr(engine, "_sleep", slept.append)
    monkeypatch.setattr(E.safety, "execute", lambda *_a, **_k: safety.ExecResult(1, "succeeded", "ok"))

    def collect(*_args, **_options):
        collected.append(sum(slept))
        if joins and len(collected) == 1:
            with db.session() as s:
                s.get(Incident, 1).signal_reasons = ["TargetWorkloadCrashLooping", "TargetWorkloadNotReady"]
        b = healthy_pair()[0]
        b.metrics = {"http_5xx_rate_per_s": {"shop-stock": 0.0 if sum(slept) >= clears_at else 0.6}}
        return b

    def proof(first, second, signals, **options):
        proofs.append((signals, options["after_execution"]))
        clear = all(not b.metrics["http_5xx_rate_per_s"]["shop-stock"] for b in (first, second))
        return {"cause_confirmed": False, "ai_remediation": False, "observations": []} if clear else None

    monkeypatch.setattr(E, "collect", collect)
    monkeypatch.setattr("app.observed_recovery.recovery_proof", proof)
    assert engine.run_action(1, 1, "liveprobe").status == "succeeded"
    assert collected == [60 + 15 * n for n in range(reads)]
    assert all(after for _signals, after in proofs)
    with db.session() as s:
        inc = s.get(Incident, 1)
        assert proofs[-1][0] == inc.signal_reasons
        assert bool((inc.handoff or {}).get("observed_recovery")) is recovered


def test_planner_keeps_findings_that_do_not_depend_on_a_failed_source():
    from app.reinvestigation import Collection

    b = planner_bundle()
    b.findings = [{"kind": "latency_above_usual"}, {"kind": "dependency_without_ready_endpoints"}, {"kind": "new_kind"}]
    b.add("dependency", "dev/Service/stock", {"ready_endpoints": 0}, supporting=True)
    b.add("prometheus", "dev", {})

    def kept(**failure):
        c = replace(b, items=list(b.items))
        if failure:
            c.add(failure["source"], "dev", error="unavailable")
        return [f["kind"] for f in Collection(c, NOW, "run:1").observed_bundle().findings]

    assert kept() == ["latency_above_usual", "dependency_without_ready_endpoints", "new_kind"]
    assert kept(source="hubble_flows") == ["latency_above_usual", "dependency_without_ready_endpoints"]


@pytest.mark.autonomy
def test_planner_stopped_by_the_account_limit_is_tried_again(offline_store, monkeypatch):
    from app.llm.base import LLMError, Usage
    from app.models import OperatorQuestion, WorkflowRun
    from test_remediation_plans import Planner, output

    seed_evidence(planner_bundle(), severity="NORMAL")
    with db.session() as s:
        s.get(Incident, 1).handoff = {"workflow_status": "unverified"}
        run = s.scalar(select(WorkflowRun))
        run.snapshot = {**run.snapshot, "analysis_errors": ["evidence_failure"], "role_attempts": [
            {"role": "coordinator", "required": True, "final_kind": None, "attempt_errors": [{"kind": "evidence_failure"}]}]}
    planner = Planner(output())
    service, _ = make_service(monkeypatch, planner, planner_bundle())

    def limited(*_args, **_options):
        error = LLMError("quota", "synthetic limit", usage=Usage(7, 1))
        error.reset_seconds = 300
        raise error

    monkeypatch.setattr(planner, "complete", limited)
    service.tick()
    with db.session() as s:
        question = s.scalar(select(OperatorQuestion).order_by(OperatorQuestion.id.desc()))
        assert (question.reason_code, question.retry_state) == ("planner_quota", "scheduled")


@pytest.mark.parametrize(("metrics", "state"), [
    (SLOW, "fault_observed"), ({**SLOW, "mean_latency_ms_1m": {"shop-stock": 9.0}}, "currently_healthy")])
def test_evidence_panel_agrees_with_its_checklist_about_a_slow_service(metrics, state):
    from dataclasses import asdict
    from test_evidence_depth import healthy_pair

    bundle, _ = healthy_pair()
    bundle.metrics = metrics
    bundle.pods[0]["containers"][0].update(last_terminated_reason=None, last_terminated_at=None, restart_count=0)
    assert findings_ko.collection_verdict(asdict(bundle)) == state


def _kept_event_pair(age_seconds=None, message="Startup probe failed: connect: connection refused", restarted=None):
    from test_evidence_depth import healthy_pair

    first, second = healthy_pair()
    for bundle in (first, second):
        bundle.pods[0]["containers"][0].update(last_terminated_reason=None, last_terminated_at=None, restart_count=0)
        if restarted is not None:
            bundle.pods[0]["containers"][0].update(last_terminated_reason="Error", last_exit_code=143, restart_count=1,
                last_terminated_at=(datetime.now(timezone.utc) - timedelta(seconds=restarted)).isoformat())
        if age_seconds is not None:
            last = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
            bundle.events = [{"type": "Warning", "reason": "Unhealthy", "object": "Pod/shop-stock-1", "uid": "u1",
                              "count": 3, "last": last, "message": message}]
    return first, second


@pytest.mark.parametrize(("age", "recovered"), [(None, True), (120, True), (20, False)])
def test_a_kept_probe_warning_is_over_once_pods_are_ready_and_it_stays_quiet(age, recovered):
    from app.observed_recovery import recovery_proof

    first, second = _kept_event_pair(age)
    assert bool(recovery_proof(first, second, ["RetainedEvent/Unhealthy"])) is recovered


def test_a_kept_warning_is_not_over_without_proof():
    from app.observed_recovery import recovery_proof

    first, second = _kept_event_pair(120)
    second.add("k8s_event", "dev/events(shop-stock)", error="ReadTimeout: timed out")
    assert recovery_proof(first, second, ["RetainedEvent/Unhealthy"]) is None       # unread events prove nothing
    first, second = _kept_event_pair(120)
    second.deployment["ready_replicas"] = 0
    assert recovery_proof(first, second, ["RetainedEvent/Unhealthy"]) is None       # not ready
    first, second = _kept_event_pair(170, "Liveness probe failed: context deadline exceeded", restarted=160)
    assert recovery_proof(first, second, ["RetainedEvent/Unhealthy"]) is None       # the restart hides the cause
    first, second = _kept_event_pair(120)
    assert recovery_proof(first, second, ["RetainedEvent/SomethingElse"]) is None   # unknown warnings stay open
    first, second = _kept_event_pair(120)
    first.metrics = second.metrics = SLOW
    assert recovery_proof(first, second, ["RetainedEvent/Unhealthy"]) is None       # still 12 times slower than usual


def _standing_bundle(scope, since=None):
    """dev/inventory has run for a day. Its readiness check started to fail after the evaluation began."""
    import time
    from app import evidence as E
    from conftest import FakeKube as Cluster, mk_dep, mk_pod, mk_rs

    old = (NOW - timedelta(days=1)).isoformat()
    kube, dep, rs = Cluster(), mk_dep("inventory", 1, "img"), mk_rs("inventory-rs", "inventory", 1, "img")
    dep["metadata"].update(uid="dep-inventory", creationTimestamp=old)
    rs["metadata"].update(uid="rs-inventory", creationTimestamp=old)
    rs["metadata"]["ownerReferences"][0].update(uid="dep-inventory", controller=True)
    pod = mk_pod("inventory-1", "inventory", "inventory-rs", ready=False)
    pod["metadata"].update(uid="pod-inventory", creationTimestamp=old)
    pod["metadata"]["ownerReferences"][0].update(uid="rs-inventory", controller=True)
    kube.deployments["inventory"], kube.replicasets, kube.pods = dep, [rs], [pod]

    def event(message, at, uid="pod-inventory"):
        return {"type": "Warning", "reason": "Unhealthy", "message": message, "count": 25, "lastTimestamp": at.isoformat(),
                "involvedObject": {"kind": "Pod", "name": "inventory-1", "uid": uid}}

    kube.events = [event("Readiness probe failed: 503", NOW + timedelta(seconds=10)),
                   event("from before the run", NOW - timedelta(hours=1)),
                   event("of another workload", NOW + timedelta(seconds=10), uid="pod-other")]
    return E._collect_kube(kube, cfg(), "dev", "inventory", time.monotonic() + 5, run_scope=scope, since=since or scope.created_at)


def test_evaluation_on_standing_services_sees_current_events_of_older_pods():
    uids = frozenset({"dep-inventory"})
    assert [e["message"] for e in _standing_bundle(R.RunScope(NOW, uids, fixture=False)).events] == ["Readiness probe failed: 503"]
    # A recovery check reads logs only from its own start, but must still see a warning from just before it.
    later = _standing_bundle(R.RunScope(NOW, uids, fixture=False), since=NOW + timedelta(seconds=30))
    assert [e["message"] for e in later.events] == ["Readiness probe failed: 503"]
    assert _standing_bundle(R.RunScope(NOW, uids)).events == []                  # a fixture has no Pod from before it
    assert _standing_bundle(R.RunScope(NOW, fixture=False)).events == []         # nothing proves whose Pods these are


@pytest.mark.parametrize(("uid", "fields", "reason"), [
    ("dep", ["/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt"], None),
    ("other-uid", ["/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt"], "evaluation_reservation_required"),
    ("dep", ["/spec/replicas"], "evaluation_reservation_required"),
])
def test_a_reserved_restart_covers_replacing_one_pod_of_the_deployment(offline_store, uid, fields, reason):
    from app import evalrun

    kube = ExecKube()
    with db.session() as s:
        inc = mk_incident(s)
        inc.severity_level, inc.evaluation_run_id = "NORMAL", "round-a"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=10)
        uid = kube.deployments["inventory"]["metadata"]["uid"] if uid == "dep" else uid
        inc.handoff = {"evaluation_reservation": [{"kind": "Deployment", "namespace": NS, "name": "inventory", "uid": uid,
                                                   "fields": fields}]}
        bind_test_reservation(s, inc)
        action = propose_typed(s, cfg(), kube, inc, "NORMAL", "pod_delete", "Pod", "inventory-aaa-1")
        assert evalrun.evaluation_action_reserved(s, inc, action) is (fields != ["/spec/replicas"])
        aid, pod = action.id, kube.get_pod(NS, "inventory-aaa-1")
    result = run(kube, aid)
    if reason:
        assert (result.status, result.reason) == ("denied", reason) and kube.get_pod(NS, "inventory-aaa-1") == pod
    else:
        assert result.status == "succeeded"


INJECTOR = ['{"@timestamp":"2026-12-16T20:20:59Z","log":{"level":"WARN","logger":"io.liveprobe.target.inventory.ChaosEvents"},'
            '"message":"chaos_event=crash_exit mode=crash operation_id=1"}',
            '[inventory] {"@timestamp":"2026-12-16T20:20:28Z","log.level":"WARN","log.logger":'
            '"io.liveprobe.target.inventory.ChaosBootstrapGuard","message":"cut off he',
            '{"event":"chaos_changed","fault":"db_fail","on":true}', '{"event":"release_faults_changed","active":["x"]}',
            '{"level":"WARN","event":"app_fault_state_invalid"}', '{"event":"chaos_expired","fault":"db_fail"}',
            '{"log.logger":"io.liveprobe.target.order.chaos.BootstrapGuard","message":"cut off he']
FAILURE = ('{"log":{"level":"ERROR","logger":"io.liveprobe.target.inventory.StockController"},"message":"stock lookup failed",'
           '"error":{"stack_trace":"CannotGetJdbcConnectionException\\n at io.liveprobe.target.inventory.ChaosLatencyFilter.doFilter"}}')


@pytest.mark.parametrize("evaluation", [True, False])
def test_an_evaluation_never_shows_what_the_fault_injector_logs_about_itself(monkeypatch, evaluation):
    """Incidents 2163-2173: the evidence named the injected fault, which is the answer to the test."""
    from app import evidence as E, evidence_depth, evidence_logs
    from conftest import FakeKube as Cluster, mk_dep

    lines = [*INJECTOR, FAILURE]
    rows = {"rows": [{"line": line, "count": 1} for line in lines[:-1]]
            + [{"line": FAILURE, "count": 2, "context": {"before": [INJECTOR[0]], "after": [FAILURE]}}]}

    def part(**fields):
        def collector(settings_or_kube, *args, **kwargs):
            b = E.Bundle("dev", "inventory", **{k: v for k, v in fields.items() if k != "items"})
            for source, payload in fields.get("items", {}).items():
                b.add(source, "dev/inventory", payload)
            return b
        return collector

    cluster = Cluster()
    cluster.deployments["inventory"] = mk_dep("inventory", 1, "img")
    monkeypatch.setattr(E, "_collect_prom", part(items={"prometheus": {}}))
    monkeypatch.setattr(E, "_collect_loki", part(logs=list(lines), items={"loki": {"lines": list(lines)}}))
    monkeypatch.setattr(E, "_collect_code_refs", part(code_refs={"frames": [], "exceptions": [], "reason": None},
                                                      items={"code_refs": {}}))
    source = {"files": [{"text": 'log.warn("chaos_event=crash_exit")'}]}
    monkeypatch.setattr(evidence_depth, "collect_depth", part(
        pod_logs=list(lines), dependencies=[{"name": "db", "error_logs": list(lines)}], source_view=source,
        items={"pod_log": {"lines": list(lines)}, "dependency": [{"name": "db", "error_logs": list(lines)}], "source": source}))
    for reader in ("related_logs", "previous_logs"):
        monkeypatch.setattr(evidence_logs, reader, lambda *a, **k: (rows, None))
    scope = {"run_scope": R.RunScope(NOW, frozenset({"dep"}), fixture=False)} if evaluation else {"flow_snapshot": lambda: ([], True)}
    b = E.collect(cluster, cfg(), None, "dev", "inventory", **scope)

    shown = {"logs": b.logs, "pod_logs": b.pod_logs, "dependencies": b.dependencies,
             **{i.source: i.payload for i in b.items if i.source in E.INJECTOR_LOG_SOURCES - {"code_refs"}}}
    assert len(shown) == 8
    for name, value in shown.items():
        text = json.dumps(value)
        assert bool(E.INJECTOR_LINE.search(text.replace('\\"', '"'))) is not evaluation, name
        assert "stock lookup failed" in text, name         # the service's own failure stays, with its whole stack
    assert b.source_view == source                         # the service's source code is not a log


@pytest.mark.parametrize("evaluation", [True, False])
def test_injector_lines_do_not_use_up_the_row_limits_of_an_evaluation(monkeypatch, evaluation):
    """Filtering after the limits would turn a crowded-out failure into a clean read."""
    from app import evidence as E, evidence_depth, evidence_logs as L

    at = lambda seconds: (NOW + timedelta(seconds=seconds))
    text = [f"{at(5).isoformat()} {FAILURE}", *(f"{at(60 + n).isoformat()} {INJECTOR[0]} {n}" for n in range(30))]
    scope = R.Namespace(pods={"inventory-1": {"uid": "pod-inventory", "previous": ["app"], "container_ids": []}},
                        apps={"inventory"})
    relations = SimpleNamespace(namespaces={"dev": scope}, run=R.RunScope(NOW, fixture=False) if evaluation else None)
    window = (L._ns(NOW), L._ns(at(600)))
    queries = []

    def query(settings, logql, *args, **kwargs):
        queries.append(logql)
        return []

    monkeypatch.setattr(evidence_depth, "read_pod_log", lambda *a, **k: "\n".join(text))
    monkeypatch.setattr(L, "_query", query)
    payload, error = L.previous_logs(None, relations, *window, None)
    assert error is None
    assert ("stock lookup failed" in json.dumps(payload)) is evaluation
    assert ("ChaosEvents" in json.dumps(payload)) is not evaluation

    L.related_logs(None, relations, *window, None)
    sent = []
    monkeypatch.setattr(E.httpx, "get", lambda url, params, **k: sent.append(params["query"]) or SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"data": {"result": []}}))
    monkeypatch.setattr(E, "adapter_url", lambda *a: "http://loki")
    E._loki(None, "dev", ["inventory"], NOW, at(600), pods={"inventory-1"} if evaluation else None)
    assert queries and sent
    for logql in (*queries, *sent):
        assert logql.endswith(L.not_injector()) is evaluation
    assert "chaos" not in E.loki_query("dev", ["inventory"], {"inventory-1"})      # this text is stored with the evidence


@pytest.mark.parametrize("signal", ["CrashLoopBackOff", "TargetHighLatency"])
def test_timeouts_that_appear_between_the_two_reads_refuse_the_recovery(signal):
    from app.observed_recovery import recovery_proof
    from test_premature_handoff import pool_pair

    first, second = pool_pair()
    assert recovery_proof(first, second, [signal], after_execution=True)
    first.metrics["db_pool_acquire_timeouts_5m"]["delivery"] = 0
    assert recovery_proof(first, second, [signal], after_execution=True) is None


@pytest.mark.parametrize("value", ["+Inf", "-Inf", "NaN"])
def test_a_ratio_without_traffic_is_unobserved_and_never_stops_the_analysis(monkeypatch, value):
    """Closing-88, F1-08 on 26.49: the latency of a service that had just crashed was Infinity. PostgreSQL refused the
    evidence row, so the whole analysis of the incident ended."""
    from app import db, evidence, router

    def get(_url, params, **_options):
        rows = [{"metric": {"app": "order", "pod": "order-1"}, "value": [0, value]},
                {"metric": {"app": "inventory", "pod": "inventory-1"}, "value": [0, "20.5"]}]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"result": rows}})

    monkeypatch.setattr(evidence, "adapter_url", lambda *_: "http://prometheus")
    monkeypatch.setattr(evidence.httpx, "get", get)
    b = evidence._collect_prom(None, "dev", "order", ["order", "inventory"], float("inf"))
    for name in ("http_5xx_rate_per_s", "http_rate_per_s", "mean_latency_ms_1m", "db_pool_active", "usual_latency_ms_24h"):
        assert b.metrics[name] == {"inventory": 20.5}, name
    assert b.metrics["restarts"] == {"inventory-1": 20} and b.metrics["pod_resource_collection_errors"] == []
    json.dumps(b.metrics, allow_nan=False)
    assert router._num(float(value)) is None and router._num("20.5") == 20.5

    # The last line of defence: one such number anywhere is stored as null, and everything else stays as it was.
    row = {"a": [1.5, float(value), (2, float(value))], "b": {"c": float(value), "d": "Infinity", "e": None, "f": True}}
    assert json.loads(db.dump_json(row)) == {"a": [1.5, None, [2, None]], "b": {"c": None, "d": "Infinity", "e": None, "f": True}}
    plain = {"b": 1, "a": ["한글", 0.1]}
    assert db.dump_json(plain) == json.dumps(plain)


def test_the_application_database_stores_no_infinite_number_either(tmp_path):
    from app.application.storage import Incident, Store

    store = Store(SimpleNamespace(resolved_database_url=lambda: f"sqlite:///{tmp_path}/a.db", testing=True))
    Incident.metadata.create_all(store.engine)
    with store.factory() as s:
        s.add(Incident(id="i1", state="open", created_at=1.0, document={"latency": float("inf"), "rate": 0.5}))
        s.commit()
    with store.factory() as s:
        assert s.get(Incident, "i1").document == {"latency": None, "rate": 0.5}


CAUSE = "The current inventory image cannot be pulled; the registry response leaves open whether it is missing."
PREVIOUS = "liveprobe/inventory@sha256:" + "6" * 64


def _pull_failure_messages(supports, **analyst):
    quote = {"ref": "E2_pods", "quote": "Back-off pulling image liveprobe/inventory:none: ErrImagePull"}
    candidate = {"cause": CAUSE, "confidence": .96, "evidence_refs": ["E1_deployment", "E2_pods"]}
    primary = {"confidence": .96, "verdict": "supported", "root_cause_candidates": [candidate],
               "evidence": [{**quote, "supports": supports}], **analyst}
    verifier = {"confidence": .98, "verdict": "supported", "root_cause_candidates": [candidate],
                "candidate_verdicts": [{"index": 0, "verdict": "supported"}], "evidence": [{**quote, "supports": CAUSE}]}
    return primary, verifier


def _pull_failure_store():
    from app.agent_groups import EvidenceStore
    return EvidenceStore({"E1_deployment": {"name": "inventory", "replicas": 1},
                          "E2_pods": [{"waiting": "Back-off pulling image liveprobe/inventory:none: ErrImagePull"}]}, [])


def test_one_cause_with_checked_quotes_is_accepted_whatever_words_describe_the_quote():
    """Closing-88, F1-01 on 26.50: the analyst described its quote in Korean instead of repeating the cause."""
    from app.analysis_acceptance import assess

    store = _pull_failure_store()
    for supports in (CAUSE, "현재 inventory 이미지 pull이 실패하고 있습니다.", None):
        result = assess(store, *_pull_failure_messages(supports), .7)
        assert result["accepted"] and result["candidate_indexes"] == [0], (supports, result["reasons"])


def test_the_looser_link_keeps_every_other_check():
    from app.analysis_acceptance import assess

    store, words = _pull_failure_store(), "이미지 pull 실패"
    primary, verifier = _pull_failure_messages(words)
    other = {"cause": "The previous revision is available.", "confidence": .9, "evidence_refs": ["E1_deployment"]}
    refused = {
        "two causes: the quote must name the one it backs": ({**primary, "root_cause_candidates":
                                                              [*primary["root_cause_candidates"], other]}, verifier),
        "a quote the source does not hold": ({**primary, "evidence": [{"ref": "E2_pods", "quote": "OOMKilled pulled image",
                                                                       "supports": words}]}, verifier),
        "a quote from a source the cause does not cite": ({**primary, "root_cause_candidates": [
            {**primary["root_cause_candidates"][0], "evidence_refs": ["E1_deployment"]}]}, verifier),
        "a quote with nothing of the cause in it": ({**primary, "evidence": [
            {"ref": "E1_deployment", "quote": '"replicas": 1', "supports": words}]}, verifier),
        "the independent verifier still has to repeat the cause": (primary, {**verifier, "evidence": [
            {**verifier["evidence"][0], "supports": words}]}),
    }
    for reason, (first, second) in refused.items():
        assert not assess(store, first, second, .7)["accepted"], reason


def test_the_planner_sees_the_image_of_the_previous_revision():
    """The same case: the planner got `revision_context: {"_omitted_keys": 6}` and asked for the previous image."""
    from app.reinvestigation import EVIDENCE_ITEM_CHARS, REVISION_CONTEXT_CHARS, evidence_text

    revision = {"current_revision": 107, "previous_revision": 106, "previous_available": 1, "previous_replicas": 1,
                "previous_replicaset": "inventory-6f595cbb76", "previous_images": [PREVIOUS]}
    deployment = {"name": "inventory", "images": ["liveprobe/inventory:none"], "revision_context": revision,
                  "changed_by_last_rollout": ["container inventory image"],
                  "revisions": [{"revision": n, "images": [PREVIOUS], "replicaset": f"inventory-{n}"} for n in range(10)]}
    shown = json.loads(evidence_text(deployment))
    assert shown["revision_context"] == revision
    assert shown["images"] == deployment["images"] and shown["changed_by_last_rollout"] == ["container inventory image"]
    without = {k: v for k, v in deployment.items() if k != "revision_context"}
    assert {k: v for k, v in shown.items() if k != "revision_context"} == json.loads(evidence_text(without))
    huge = evidence_text({**deployment, "revision_context": {**revision, "previous_images": [PREVIOUS] * 200}})
    assert len(huge) < EVIDENCE_ITEM_CHARS + REVISION_CONTEXT_CHARS + 100
