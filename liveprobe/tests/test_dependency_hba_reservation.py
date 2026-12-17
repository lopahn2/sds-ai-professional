"""Evaluation reserves HBA access separately from Kubernetes patch fields."""
from types import SimpleNamespace

import pytest

from app import config, db, evalguard, evalrun
from app.models import Incident
from evaluation.compound.liveprobe_arm import reservation
from evaluation.harness.real import CodexInClusterRunner
from test_rr_a1_execution import offline_store, seed  # noqa: F401 - fixture and helper
from test_rr_g_evalrun import local_store  # noqa: F401 - fixture

pytestmark = pytest.mark.autonomy


def test_c2c_hba_reservation_is_accepted_by_the_runner(local_store, monkeypatch):
    workloads, resources = reservation("C2c")
    assert [row["name"] for row in resources if evalrun.HBA_RESERVED_FIELD in row["fields"]] == ["shop-db-node-1"]

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(sqlalchemy_url=lambda: local_store))
    monkeypatch.setattr(config, "get_app_config", config.AppConfig)
    runner = CodexInClusterRunner()
    monkeypatch.setattr(runner, "_exec", lambda *argv, timeout: SimpleNamespace(returncode=evalrun.main(argv)))
    wrong_kind = {"kind": "Service", "namespace": "dev", "name": "shop-db-node-1", "uid": None,
                  "fields": [evalrun.HBA_RESERVED_FIELD]}
    with pytest.raises(ValueError, match="invalid mutable_resources entry"):
        evalrun.reserve_case(config.AppConfig(), "b" * 32, workloads, [wrong_kind], 300)
    runner.reserve(workloads, resources)
    runner.verify_reservation(workloads, resources)


def test_hba_marker_requires_pod_uid_and_cannot_authorize_a_kubernetes_patch(offline_store):
    owner = "a" * 32
    label = "/metadata/labels/role"
    marker = evalrun.HBA_RESERVED_FIELD
    resource = {"kind": "Pod", "namespace": "dev", "name": "shop-db-node-1", "uid": "reserved-uid",
                "fields": [label, marker]}
    seed(evaluation_id=owner, handoff={"evaluation_reservation": [resource]})
    identity = {"namespace": resource["namespace"], "pod": resource["name"], "uid": resource["uid"]}
    step = {"type": "hba_rule", "identity": identity}
    patch = {**resource, "op": "patch"}

    with db.session() as s:
        incident = s.get(Incident, 1)
        assert evalrun.evaluation_plan_allowed(s, incident, [], [step])
        assert not evalrun.evaluation_plan_allowed(s, incident, [], [
            {**step, "identity": {**identity, "uid": "different-uid"}},
        ])
        assert evalrun.evaluation_plan_allowed(s, incident, [patch], [], request_paths=[[label]])
        assert evalguard.reservation_allows(incident, patch, [label])
        for path in (marker, marker + "/nested", "/spec/containers/0/image"):
            assert not evalrun.evaluation_plan_allowed(s, incident, [patch], [], request_paths=[[path]])
            assert not evalguard.reservation_allows(incident, patch, [path])
