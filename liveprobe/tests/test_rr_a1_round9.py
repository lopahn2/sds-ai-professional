import pytest
from sqlalchemy import event

from app import db, remediation_plans as rp
from app.commands import CommandService
from app.config import AppConfig
from app.main import SettingsIn, put_settings_api
from app.models import Setting
from test_rr_a1_execution import offline_store, prepared, seed
from test_rr_a1_round4 import operator_transport, with_read_step
from test_rr_a1_round5 import diagnostic_config

pytestmark = pytest.mark.autonomy


@pytest.mark.parametrize("phase", ["apply", "rollback"])
@pytest.mark.parametrize("scope, mode", [
    ("global", "suggest_only"), ("incident", "suggest_only"), ("incident", "handoff"),
])
def test_operator_rechecks_execution_policy_at_final_query(offline_store, operator_transport, monkeypatch, phase,
                                                            scope, mode):
    iid = 17
    seed(iid)
    incident_key = f"incident_policy_mode:{iid}"
    with db.session() as s:
        s.add_all([Setting(key="policy_mode", value={"mode": "approval"}),
                   Setting(key=incident_key, value={"mode": "approval"}),
                   Setting(key="incident_policy_mode:1", value={"mode": "handoff"})])
    transport = operator_transport
    config = diagnostic_config() if phase == "rollback" else AppConfig()
    commands = CommandService(config, None, transport.kube)
    service = rp.PlanService(config, None, commands, None)
    pid, cid, digest, _ = prepared(service, iid=iid)
    if phase == "rollback":
        digest = with_read_step(service, pid, lambda _: {"outcome": "not_sent", "error": "read_failed"}, monkeypatch)
    assert service.approve(pid, digest, "operator")["status"] == "approved"
    transport.requests.clear()

    dry_run_completed = False
    auth_ready = False
    final_read_parameters = []

    def after_request(method, discovery, dry_run):
        nonlocal dry_run_completed
        if (method, discovery, dry_run) == ("PATCH", False, True):
            dry_run_completed = phase == "apply" or transport.object["data"]["mode"] == "new"

    def refresh_auth(_sdk_config):
        nonlocal auth_ready
        if dry_run_completed:
            auth_ready = True

    def before_query(_conn, _cursor, sql, parameters, *_):
        if not auth_ready or final_read_parameters or not sql.startswith("SELECT"):
            return
        if "JOIN run_control" in sql and "remediation_plans" in sql:
            # Commit after admission and SDK authentication, before the shared snapshot.
            final_read_parameters.append(parameters)
            if scope == "global":
                put_settings_api(SettingsIn(automation_mode=mode), user="operator")
            else:
                with db.session() as s:
                    s.get(Setting, incident_key).value = {"mode": mode}

    sdk_config = transport.kube.api_client.configuration
    monkeypatch.setattr(sdk_config, "api_key", {"authorization": "synthetic-credential"})
    monkeypatch.setattr(sdk_config, "refresh_api_key_hook", refresh_auth)
    monkeypatch.setattr(transport, "after_request", after_request)
    event.listen(db.engine(), "before_cursor_execute", before_query)
    try:
        service.run(pid)
    finally:
        event.remove(db.engine(), "before_cursor_execute", before_query)

    assert transport.requests.count(("PATCH", False, False)) == int(phase == "rollback")
    parameters, = final_read_parameters
    assert {rp.SETTING, "policy_mode", "incident_policy_mode:"} <= set(parameters)
    command = commands.get(cid)
    receipt = command["result" if phase == "apply" else "rollback"]
    assert command["status"] == "failed"
    assert receipt["inflight"] is None
    assert receipt["failure"]["code"] == "authority_boundary"
    assert receipt["failure"]["outcome"] == "not_sent"
    assert receipt["failure"]["op_index"] == 0
    if phase == "rollback":
        assert not receipt["results"]
        assert command["result"]["operations"][0]["verified"]
        assert rp.listing(iid)["questions"][0]["reason_code"] == "rollback_incomplete"
    else:
        assert not receipt["operations"]
