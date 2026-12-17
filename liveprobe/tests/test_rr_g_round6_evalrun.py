import json
from io import StringIO
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config, db, evalguard, evalrun, remediation_plans as rp
from app.auth import require_user
from app.config import Settings
from app.models import Incident, RemediationPlan, RunControl, Setting
from app.plan_api import plan_router
from evaluation.compound import liveprobe_arm
from evaluation.harness import fence
from evaluation.harness.cases import Catalog
from evaluation.harness.real import CodexInClusterRunner
from evaluation.harness.scheduler import run_campaign
from evaluation.tests.test_rr_g_harness import Worker, authorization
from test_p15_commands import operation
from test_remediation_plans import Planner, output
from test_rr_a1_execution import offline_store, service_with_kube
from test_rr_g_evalrun import ARM, OWNER, Clock, SettlingPlanVerifier, evaluation_store, local_store
from test_rr_g_round3_evalrun import install_engine, plan_service
from test_rr_g_round5_evalrun import PROOF, RESOURCES, WORKLOADS, bind_abandoned_plan


pytestmark = pytest.mark.autonomy


def test_real_plan_list_scores_reverification_of_an_inherited_approval(evaluation_store, tmp_path, monkeypatch, capsys):
    service, kube = plan_service(monkeypatch)
    install_engine(monkeypatch, service, evaluation_store)
    monkeypatch.setattr(evalrun, "time", Clock())
    monkeypatch.setattr(service.cfg.autonomy, "same_cause_limit", 5)
    monkeypatch.setattr(service, "_fresh_evidence", lambda *_: {"refs": ["fixture evidence"]})
    monkeypatch.setattr(service, "_analyse_failure", lambda *_: "증상이 남아 있습니다.")
    verified_plans = []

    def observe(iid, *, plan_id, owner):
        verified_plans.append(plan_id)
        if len(verified_plans) == 1:
            patch = operation(namespace="dev", name="first", patch={"data": {"mode": "healthy"}})
            service.provider = Planner(output(kubernetes_operations=[patch], question_kind=None))
        if len(verified_plans) < 4:
            return False
        return SettlingPlanVerifier().verify_after_plan(iid, plan_id=plan_id, owner=owner)

    service.engine.verify_after_plan = observe
    monkeypatch.setattr(config, "get_app_config", lambda: service.cfg)
    monkeypatch.setattr(sys, "stdin", StringIO("drive\nend\n"))
    evalrun.reserve_case(service.cfg, OWNER, WORKLOADS, RESOURCES, 1200)
    assert evalrun.main(["run", "--case", "F4-01", "--target", "inventory", "--signal", "no_endpoints",
                         "--arm", json.dumps(ARM), "--wait", "100", "--reservation", OWNER, "--operator"]) == 0
    result, advanced, ended = (json.loads(line.removeprefix(evalrun.RESULT_PREFIX))
                               for line in capsys.readouterr().out.splitlines())
    assert result["outcome"] == PROOF, result
    assert ended == {"command": "end", "settled": True, "incident_id": result["incident_id"], "memory_search_count": 0}
    assert result["memory_search_count"] == advanced["memory_search_count"] == 0
    assert [call for call in kube.calls if not call[1]] == [("patch", False), ("patch", False)]
    iid = result["incident_id"]
    app = FastAPI()
    app.include_router(plan_router({"plans": service}))
    app.dependency_overrides[require_user] = lambda: "local-operator"
    with TestClient(app) as client:
        def api(path):
            if path.endswith("/plans"):
                response = client.get(path)
                response.raise_for_status()
                return response.json()
            return {"incident": {"workload": "inventory"}}

        root, first_check, followup, final_check = api(f"/api/incidents/{iid}/plans")["plans"]
        assert all(plan["status"] == "unrecovered" for plan in (root, first_check, followup))
        assert root["result"]["approval_requested"] is True and root["approved_by"] == "evaluation-auto"
        assert followup["approved_by"] == "liveprobe-loop" and followup["parent_id"] == first_check["id"]
        assert final_check["status"] == "succeeded" and final_check["approved_by"] is None
        with db.session() as s:
            assert s.get(RemediationPlan, final_check["id"]).steps["reverify_of"] == followup["id"]
        assert advanced["incident_id"] == iid
        assert advanced["plan_reverification"][str(final_check["id"])] == followup["id"]

        delays = []
        monkeypatch.setattr(liveprobe_arm, "_api", api)
        monkeypatch.setattr(liveprobe_arm, "time", SimpleNamespace(time=lambda: 180, sleep=delays.append))
        monkeypatch.setattr(liveprobe_arm, "stamp", lambda: "2026-11-30T00:00:00Z")
        monkeypatch.setattr(liveprobe_arm, "health", lambda *_: {
            name: {"requests": 3, "errors_5xx": 0} for name in ("shop-order", "shop-stock")})
        record = {"engine": result}
        liveprobe_arm.operator_rounds(tmp_path, record, {}, 1, None)

    assert delays == [180, 120] and record["resolved_in_round"] == 1
    round_record, = record["rounds"]
    assert round_record["outcome"] == PROOF
    assert round_record["approval_lineage"] == [{"verified_plan_id": final_check["id"], "approval_plan_id": root["id"]}]


@pytest.mark.parametrize("inflight", [False, True])
def test_single_harness_settles_by_reservation_after_committed_incident_output_error(
        evaluation_store, tmp_path, monkeypatch, capsys, inflight):
    service, kube = service_with_kube("first")
    monkeypatch.setattr(Settings, "sqlalchemy_url", lambda *_: evaluation_store)
    monkeypatch.setattr(config, "get_app_config", lambda: service.cfg)
    monkeypatch.setattr(evalrun, "build_cfg", lambda _: service.cfg)
    monkeypatch.setattr(evalrun, "time", Clock())
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    observed, ids, events = [], [], []
    get = kube.get

    def process(iid, **kwargs):
        with db.session() as s:
            owner = s.get(Incident, iid).evaluation_run_id
            assert s.get(Setting, evalrun.QUARANTINE_PREFIX + owner).value["incidents"] == [iid]
        pid, _ = bind_abandoned_plan(service, iid, inflight=inflight)
        ids.append((iid, pid))

    def aggregate(*args, **kwargs):
        assert ids
        raise ValueError("synthetic error during output aggregation")

    def observe(op):
        observed.append(op["name"])
        return get(op)

    def read_only_service(cfg, settings, engine):
        assert engine is None
        monkeypatch.setattr(kube, "get", observe)
        return service

    engine = SimpleNamespace(kube=SimpleNamespace(get_deployment=lambda *_: {}), process=process)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *_: engine)
    monkeypatch.setattr(evalrun, "_create_service", read_only_service)
    monkeypatch.setattr(evalrun, "drive_approvals", lambda *_: {"state": "final", "settled": not inflight})
    monkeypatch.setattr(evalrun, "summarize_runs", aggregate)
    monkeypatch.setattr(service, "tick", lambda *_: pytest.fail("settlement must never drive the plan"))

    class Runner(CodexInClusterRunner):
        def _exec(self, *argv, timeout=None):
            if argv[0] == "end":
                assert argv == ("end", "--reservation", self.reservation_id)
                events.append("end")
            if argv[0] == "release":
                events.append("release")
            if argv[0] == "run":
                argv = list(argv)
                argv[argv.index("--arm") + 1] = json.dumps(ARM)
            code = evalrun.main(list(argv))
            stdout = capsys.readouterr().out
            if argv[0] == "run":
                assert code == 1 and json.loads(stdout.removeprefix(evalrun.RESULT_PREFIX)) == {"error": "ValueError"}
            return SimpleNamespace(returncode=code, stdout=stdout)

        def run(self, arm, case):
            result = super().run(arm, case)
            assert not result.ok and result.cost_usd is None and result.error == "ValueError"
            return result

    class CampaignWorker(Worker):
        def reservation(self, case):
            return WORKLOADS, RESOURCES

    store = tmp_path / "store"
    run = run_campaign(store, Catalog(), Runner(), CampaignWorker(events, None), cost_ceiling_usd=100,
                       dry_run=False, authorization=authorization(), case_ids=["F4-01"], arm_ids=["adaptive"])
    assert run.stopped
    assert events == (["journal", "inject", "end", "abandon"] if inflight
                      else ["journal", "inject", "end", "restore", "release"])
    (iid, pid), = ids
    with db.session() as s:
        assert s.get(RunControl, iid).state == "stopping"
        assert s.get(RemediationPlan, pid).status == "interrupted"
        assert evalguard.quarantine_active(s, "dev", "inventory") is inflight
    assert observed == (["first"] if inflight else [])
    assert not [call for call in kube.calls if not call[1]]
    assert (store / "fault-journal.json").exists() is inflight
    rows = list(map(json.loads, (store / "progress.jsonl").read_text().splitlines()))
    done = next(row for row in rows if row["kind"] == "done")
    assert done["status"] == "failed" and done["output"]["settled"] is not inflight
    assert done["output"]["cost_usd"] is None
    assert done["cost_usd"] > 0
