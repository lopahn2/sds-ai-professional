import json
from types import SimpleNamespace

import pytest

from evaluation.harness import real


@pytest.mark.parametrize("payload", [
    None, [],
    {"settled": True},
    {"error": 404, "settled": True},
    {"error": "LostReply", "incident_id": "not-an-id", "settled": True},
    {"driver_state": "final", "cost_usd": 0.1, "settled": "yes"},
    {"driver_state": "final", "cost_usd": "bad", "settled": True},
    {"driver_state": "final", "cost_usd": 0.1, "settled": True, "telemetry": []},
    {"driver_state": "final", "cost_usd": 0.1, "settled": True, "outcome": "recovered"},
])
def test_malformed_driver_payload_cannot_assert_settlement(monkeypatch, payload):
    owner = "a" * 32
    runner = real.CodexInClusterRunner()
    runner.reservation_id = owner
    requests = []

    def transport(*args, **kwargs):
        requests.append(args)
        if args[0] == "end":
            return SimpleNamespace(returncode=0, stdout=real.RESULT_PREFIX + '{"settled":false}')
        return SimpleNamespace(returncode=0, stdout=real.RESULT_PREFIX + json.dumps(payload))

    monkeypatch.setattr(runner, "_exec", transport)
    result = runner.run(SimpleNamespace(arm_id="adaptive", strategy="adaptive", roles={}),
                        {"id": "F4-01", "target": "inventory", "expected_signal": "upstream_5xx"})
    assert [args[0] for args in requests] == ["run", "end"]
    assert requests[1] == ("end", "--reservation", owner)
    assert not result.ok and result.cost_usd is None
    assert result.output == {"settled": False, "cost_usd": None}
