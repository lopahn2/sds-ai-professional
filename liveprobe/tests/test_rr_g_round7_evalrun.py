import json
from types import SimpleNamespace

import pytest

from app import config, db, evalguard, evalrun
from app.config import Settings
from app.models import Incident, RemediationPlan, RunControl
from evaluation.harness import fence
from evaluation.harness.cases import Catalog
from evaluation.harness.real import CodexInClusterRunner
from evaluation.harness.scheduler import Stop, run_campaign
from evaluation.tests.test_rr_g_harness import Worker, authorization
from test_rr_a1_execution import offline_store, service_with_kube
from test_rr_g_evalrun import ARM, Clock, evaluation_store, local_store
from test_rr_g_round5_evalrun import RESOURCES, WORKLOADS, bind_abandoned_plan


@pytest.mark.parametrize("inflight", [False, True])
def test_truncated_cli_receipt_settles_reservation_before_restore(
        evaluation_store, tmp_path, monkeypatch, capsys, inflight):
    service, kube = service_with_kube("first")
    monkeypatch.setattr(Settings, "sqlalchemy_url", lambda *_: evaluation_store)
    monkeypatch.setattr(config, "get_app_config", lambda: service.cfg)
    monkeypatch.setattr(evalrun, "build_cfg", lambda _: service.cfg)
    monkeypatch.setattr(evalrun, "time", Clock())
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    ids, events = [], []

    def process(iid, **kwargs):
        pid, _ = bind_abandoned_plan(service, iid, inflight=inflight)
        ids.append((iid, pid))

    def lose_result(*args, **kwargs):
        assert ids
        raise ValueError("synthetic error during output aggregation")

    engine = SimpleNamespace(kube=SimpleNamespace(get_deployment=lambda *_: {}), process=process)
    monkeypatch.setattr(evalrun, "_make_engine", lambda *_: engine)
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: service)
    monkeypatch.setattr(evalrun, "drive_approvals", lambda *_: {"state": "final", "settled": not inflight})
    monkeypatch.setattr(evalrun, "summarize_runs", lose_result)
    monkeypatch.setattr(service, "tick", lambda *_: pytest.fail("settlement must never drive the plan"))

    class Runner(CodexInClusterRunner):
        def _exec(self, *argv, timeout=None):
            command = argv[0]
            if command == "end":
                assert argv == ("end", "--reservation", self.reservation_id)
                events.append("end")
            if command == "release":
                events.append("release")
            argv = list(argv)
            if command == "run":
                argv[argv.index("--arm") + 1] = json.dumps(ARM)
            rc = evalrun.main(argv)
            stdout = capsys.readouterr().out
            if command == "run":
                assert rc == 1 and stdout == evalrun.RESULT_PREFIX + '{"error": "ValueError"}\n'
                stdout = stdout.removesuffix('"}\n')
            return SimpleNamespace(returncode=rc, stdout=stdout)

    class CampaignWorker(Worker):
        def reservation(self, case):
            return WORKLOADS, RESOURCES

    store = tmp_path / "store"

    def campaign():
        return run_campaign(store, Catalog(), Runner(), CampaignWorker(events, None), cost_ceiling_usd=100,
                            dry_run=False, authorization=authorization(), case_ids=["F4-01"], arm_ids=["adaptive"])

    outcome = campaign()
    assert outcome.stopped
    assert events == (["journal", "inject", "end", "abandon"] if inflight
                      else ["journal", "inject", "end", "restore", "release"])
    assert not [call for call in kube.calls if not call[1]]
    (iid, pid), = ids
    with db.session() as session:
        assert session.get(Incident, iid).evaluation_run_id
        assert session.get(RunControl, iid).state == "stopping"
        assert session.get(RemediationPlan, pid).status == "interrupted"
        assert evalguard.quarantine_active(session, "dev", "inventory") is inflight
    assert (store / "fault-journal.json").exists() is inflight
    assert (store / "baseline-quarantine.json").exists() is inflight
    assert (store / "cost-unverified.json").exists() is not inflight
    rows = list(map(json.loads, (store / "progress.jsonl").read_text().splitlines()))
    started = next(row for row in rows if row["kind"] == "start")
    done = next(row for row in rows if row["kind"] == "done")
    assert done["status"] == "failed" and done["output"]["settled"] is not inflight
    assert done["output"]["cost_usd"] is None
    assert done["cost_usd"] == started["reserve_usd"] > 0
    if not inflight:
        with pytest.raises(Stop, match="runner cost is unverified"):
            campaign()
