import json
import subprocess
from types import SimpleNamespace

import pytest

from evaluation.compound import liveprobe_arm
from evaluation.harness.real import CodexInClusterRunner, RESULT_PREFIX


@pytest.mark.parametrize("lost", ["timeout", "exited"])
def test_single_runner_ends_by_reservation_when_receipt_is_lost(monkeypatch, lost):
    runner = CodexInClusterRunner()
    runner.reservation_id = "a" * 32
    calls = []

    def exec_cli(command, *args, timeout=None):
        calls.append(command)
        if command == "run":
            if lost == "timeout":
                raise subprocess.TimeoutExpired(command, 10)
            return SimpleNamespace(returncode=1, stdout="")
        assert command == "end" and args == ("--reservation", runner.reservation_id)
        return SimpleNamespace(returncode=0, stdout=RESULT_PREFIX + json.dumps({"settled": True}))

    monkeypatch.setattr(runner, "_exec", exec_cli)
    arm = SimpleNamespace(arm_id="adaptive", strategy="adaptive", roles={})
    result = runner.run(arm, {"id": "F4-01", "target": "inventory", "expected_signal": "no_endpoints"})
    assert not result.ok and result.cost_usd is None and result.output == {"settled": True, "cost_usd": None}
    assert calls == ["run", "end"]


@pytest.mark.parametrize("root_incident", [42, 90])
def test_compound_reverification_follows_inherited_approval_of_same_incident(tmp_path, monkeypatch, root_incident):
    plans = [
        {"id": 1, "incident_id": root_incident, "status": "unrecovered", "approved_by": "evaluation-auto",
         "auto_approved": True, "result": {"approval_requested": True}},
        {"id": 2, "incident_id": 42, "status": "unrecovered", "approved_by": "liveprobe-loop",
         "auto_approved": True, "parent_id": 1},
        {"id": 3, "incident_id": 42, "status": "succeeded", "result": {"reverify_of": 2}},
    ]

    def api(path):
        return {"plans": plans} if path.endswith("/plans") else {"incident": {"workload": "shop-stock"}}

    monkeypatch.setattr(liveprobe_arm, "_api", api)
    monkeypatch.setattr(liveprobe_arm.time, "sleep", lambda _: None)
    monkeypatch.setattr(liveprobe_arm, "health", lambda *_: {
        name: {"requests": 5, "errors_5xx": 0} for name in ("shop-order", "shop-stock")
    })
    record = {"engine": {"incident_id": 42, "driver_state": "final", "settled": True}}
    liveprobe_arm.operator_rounds(tmp_path, record, {}, 1, None)
    entry, = record["rounds"]
    if root_incident == 42:
        assert record["resolved_in_round"] == 1
        assert entry["outcome"] == {"kind": "recovered_after_approval", "verified": True, "approval_requested": True}
        assert entry["approval_lineage"] == [{"verified_plan_id": 3, "approval_plan_id": 1}]
    else:
        assert "resolved_in_round" not in record and "outcome" not in entry
