from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import db, remediation_plans as rp
from app.actions import WriteBlocked, apply, propose_typed, validate
from app.config import Settings
from app.engine import Engine
from app.evalguard import quarantine_key
from app.models import Action, AuditLog, Incident, Setting
from test_rr_a1_execution import bind_test_reservation, offline_store
from test_typed_actions import ExecKube, NS, V1, cfg, mk_incident, run

pytestmark = pytest.mark.autonomy


def test_configmap_apply_calls_guard_before_second_request_and_keeps_receipt():
    kube = ExecKube()
    change = validate(cfg(), kube, "configmap_restore", NS, "ConfigMap", "inventory-config", {"version": V1})
    records = []

    def guard():
        if records:
            raise WriteBlocked("skipped_after_deadline")

    result = apply(kube, change, before_write=guard, record_partial=records.append)
    assert [entry[1] for entry in kube.writes] == ["ConfigMap"]
    assert result["skipped"] == "skipped_after_deadline"
    assert records[0]["data_sha256"] == result["data_sha256"]


@pytest.mark.parametrize("during", ["apply", "verification"])
@pytest.mark.parametrize("shape", ["target", "case"])
def test_evaluation_deadline_leaves_partial_action_and_quarantine(offline_store, monkeypatch, during, shape):
    from sqlalchemy import select
    from app.main import STATE, approve

    kube = ExecKube()
    kube.deployments["inventory"]["spec"]["template"]["metadata"]["annotations"] = {}
    config = cfg()
    engine = Engine(config, Settings(), kube, SimpleNamespace(), None)
    monkeypatch.setitem(STATE, "engine", engine)
    monkeypatch.setattr("app.main.get_app_config", lambda: config)
    with db.session() as s:
        inc = mk_incident(s)
        inc.status = "action_pending"
        inc.evaluation_run_id = "round-a"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        inc.handoff = {"evaluation_reservation": [
            {"namespace": NS, "kind": "ConfigMap", "name": "inventory-config", "uid": "cm-uid", "fields": ["/data"]},
            {"namespace": NS, "kind": "Deployment", "name": "inventory", "uid": "uid-inventory", "fields": [
                "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt"]},
        ]}
        bind_test_reservation(s, inc)
        iid = inc.id
        s.add(Setting(key=f"incident_policy_mode:{iid}", value={"mode": "approval"}))
        if shape == "case":
            quarantine = Setting(key="evaluation-quarantine:synthetic",
                                 value={"workloads": [f"{NS}/{inc.workload}"], "incidents": [iid],
                                        "dependencies": [], "mutable_resources": []})
        else:
            quarantine = Setting(key=quarantine_key(NS, inc.workload), value={
                "namespace": NS, "workload": inc.workload, "evaluation_run_id": "round-a"})
        key = quarantine.key
        s.add(quarantine)
        if during == "apply":
            proposed = propose_typed(s, config, kube, inc, "SIMPLE", "configmap_restore", "ConfigMap",
                                     "inventory-config", {"version": V1})
        else:
            proposed = propose_typed(s, config, kube, inc, "SIMPLE", "rollout_restart", "Deployment", "inventory")
        assert proposed.status == "pending_approval"
        aid = proposed.id

    def expire():
        with db.session() as s:
            s.get(Incident, iid).evaluation_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)

    if during == "apply":
        patch = kube.patch_configmap_json

        def expire_after_config_map(*args):
            value = patch(*args)
            expire()
            return value

        monkeypatch.setattr(kube, "patch_configmap_json", expire_after_config_map)
    else:
        def expired_verification(*_args, **_kwargs):
            expire()
            return False, {"ready": False}
        monkeypatch.setattr("app.actions.verify", expired_verification)

    assert approve(aid, user="evaluation-auto")["status"] == "indeterminate"
    assert [entry[1] for entry in kube.writes] == ["ConfigMap" if during == "apply" else "Deployment"]
    with db.session() as s:
        action = s.get(Action, aid)
        assert action.executed and action.params["applied"]
        assert action.after_state["skipped"] == "skipped_after_deadline"
        assert action.after_state["write_outcome"] == "unknown"
        assert s.get(Setting, key)
        audit = s.scalar(select(AuditLog).where(AuditLog.event == "action_approved"))
        assert audit.detail["action_id"] == aid
    assert rp.listing(iid)["questions"][0]["reason_code"] == "rollback_incomplete"


@pytest.mark.parametrize("entrypoint", ["engine", "approve"])
@pytest.mark.parametrize("reserved", [True, False])
def test_evaluation_rollout_undo_without_an_active_lease_never_calls_controller(offline_store, monkeypatch, entrypoint,
                                                                                reserved):
    """The fields written on the incident are no authority by themselves: the driver's lease must be active."""
    from app.main import STATE, approve

    with db.session() as s:
        inc = mk_incident(s)
        inc.status, inc.severity_level = "action_pending", "NORMAL"
        inc.evaluation_run_id = "round-a"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=10)
        inc.handoff = {"evaluation_reservation": [
            {"kind": "Deployment", "namespace": NS, "name": "inventory", "fields": ["/spec/template/spec/containers/0/image"]}
        ] if reserved else []}
        action = Action(incident_id=inc.id, type="rollout_undo", target=f"{NS}/Deployment/inventory",
                        status="pending_approval", policy_mode="approval")
        s.add(action)
        s.flush()
        iid, aid = inc.id, action.id
    runner = SimpleNamespace(_set_status=Engine._set_status, _persist_status=Engine._persist_status,
                             _publish_status=lambda *_a: None)
    runner._set_status = lambda *args, **kwargs: Engine._set_status(runner, *args, **kwargs)
    runner.run_action = lambda *args, **kwargs: Engine.run_action(runner, *args, **kwargs)
    monkeypatch.setattr("app.safety.rollout_undo", lambda *_a, **_kw: pytest.fail("controller request"))
    if entrypoint == "approve":
        monkeypatch.setitem(STATE, "engine", runner)
        with pytest.raises(HTTPException) as exc:
            approve(aid, user="operator")
        assert exc.value.status_code == 403
    else:
        assert runner.run_action(iid, aid, "evaluation-auto").reason == "evaluation_reservation_required"
    assert rp.listing(iid)["questions"][0]["reason_code"] == "evaluation_reservation_required"


def test_evaluation_typed_action_requires_observed_ownership(offline_store):
    kube = ExecKube()
    with db.session() as s:
        inc = mk_incident(s)
        inc.evaluation_run_id = "round-a"
        inc.evaluation_deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        action = propose_typed(s, cfg(), kube, inc, "SIMPLE", "rollout_restart", "Deployment", "inventory")
        # Ownership can disappear between proposal and execution.
        inc.system = None
        aid = action.id
    result = run(kube, aid)
    assert result.status == "denied" and "ownership" in result.reason
    assert kube.writes == []
