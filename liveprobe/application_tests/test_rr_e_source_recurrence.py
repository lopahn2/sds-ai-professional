"""Run repeat collection through Kubernetes transport and the Application stage API."""
from copy import deepcopy
from pathlib import Path

import pytest

from app.application import evidence_inquiry
from application_runner import observations
from application_runner.deploy import KubeTransport
from application_runner.executor import Executor
from test_core_support import HUMAN, PREFIX, Harness
from test_runner_fencing import KubeHTTP


COLLECTED = "2030-03-17T17:46:40Z"
FOLLOWUP = "2030-03-17T17:46:45Z"
OLD = "2030-03-17T17:46:39Z"
NEW = "2030-03-17T17:46:46Z"
MANIFESTS = Path(__file__).resolve().parents[2] / "deploy" / "samsung"


class FaultHTTP(KubeHTTP):
    def __init__(self, source):
        super().__init__()
        self.source = source
        self.doc["status"].update(replicas=1, readyReplicas=0, availableReplicas=0)
        self.log = f"{OLD} ERROR product lookup failed" if source == "pod_log" else f"{OLD} INFO query served"
        self.event = {"involvedObject": {"uid": "u1"}, "message": "Product lookup failed",
                      "type": "Warning", "reason": "Unhealthy", "count": 2, "firstTimestamp": OLD,
                      "lastTimestamp": OLD}

    def call_api(self, path, method, **kwargs):
        assert method == "GET"
        if path.endswith("/deployments/inventory"):
            doc = deepcopy(self.doc)
            doc["metadata"]["uid"] = "inventory-uid"
            doc["spec"]["template"]["spec"]["containers"] = [
                {"name": "inventory", "image": self.registry.images["inventory"]}]
            return doc
        if path.endswith("/log"):
            query = dict(kwargs["query_params"])
            assert query["timestamps"] is True and query["sinceTime"] < OLD
            return self.log if query["container"] == "catalog" else ""
        if path.endswith("/events"):
            uid = dict(kwargs["query_params"])["fieldSelector"]
            return {"items": [self.event] if self.source == "k8s_event" and uid == "involvedObject.uid=u1" else []}
        return super().call_api(path, method, **kwargs)


def recollect(tmp_path, monkeypatch, kube, update, *, ready_at=FOLLOWUP, legacy=False, omit=None):
    harness = Harness(catalog_file=str(MANIFESTS / "system-catalog.json"),
                      profiles_file=str(MANIFESTS / "application-profiles.json"))
    try:
        runner = Executor(kube.registry, KubeTransport(kube), None, tmp_path, {})
        runner_time = iter([COLLECTED])
        monkeypatch.setattr(observations, "utc_now", lambda: next(runner_time, "2030-03-17T17:46:42Z"))
        iid = harness.create("catalog")
        job = harness.claim(["collect"])
        initial = runner.collect(job["payload"])
        if legacy:
            for row in initial["logs"] + initial["evidence"]:
                if row["text"].startswith("Log source:"):
                    row["text"] = row["text"].split("\n", 1)[1]
        assert harness.report(job, initial).status_code == 200
        control = harness.app.state.control
        with control.store.transaction() as session:
            incident = control.get(session, iid)
            control.data(incident, "analysis_lease", {"until": harness.now + 60})
            assert evidence_inquiry.queue(control, session, incident)

        harness.now += 10
        runner_time = iter([ready_at])
        monkeypatch.setattr(observations, "utc_now", lambda: next(runner_time, "2030-03-17T17:46:50Z"))
        kube.doc["status"].update(readyReplicas=1, availableReplicas=1)
        update()
        job = harness.claim(["collect"])
        followup = runner.collect(job["payload"])
        if omit:
            followup["evidence"] = [row for row in followup["evidence"] if row["source"] != omit]
        assert harness.report(job, followup).status_code == 200
        response = harness.client.get(f"{PREFIX}/incidents/{iid}?view=stage", headers=HUMAN)
        assert response.status_code == 200
        return initial, followup, response.json()["data"]
    finally:
        harness.close()


@pytest.mark.parametrize(("log", "omit", "expected"), [
    (f"{NEW} INFO query served", None, "not_determined"),
    (f"{NEW} WARN query queued", None, "not_determined"),
    (f"{NEW} ERROR query failed", None, "fault_observed"),
    (f"{FOLLOWUP} ERROR query failed", None, "not_determined"),
    ("ERROR query failed", None, "not_determined"),
    (f"{NEW} INFO query served", "k8s_event", "not_determined"),
    (f"{NEW} INFO query served", "pod_log", "not_determined"),
    (f"{NEW} INFO query served", "rollout", "not_determined"),
    (f"{NEW} INFO " + "x" * 2100, None, "not_determined"),
], ids=["clean-window", "log-warning-is-not-an-error", "post-ready-error", "equal-timestamps", "untimed-error",
        "missing-events", "missing-logs", "missing-rollout", "truncated-log"])
def test_stage_verdict_uses_the_latest_complete_collection(tmp_path, monkeypatch, log, omit, expected):
    kube = FaultHTTP("pod_log")
    initial, followup, stage = recollect(tmp_path, monkeypatch, kube, lambda: setattr(kube, "log", log), omit=omit)
    assessment = stage["evidence_assessment"]
    assert assessment["verdict"]["state"] == expected
    if expected == "not_determined":
        assert assessment["verdict"]["label_ko"] == "판단 보류"
    original = next(row for row in initial["evidence"] if row["source"] == "pod_log")
    historical = next(row for row in assessment["findings"] if row["kind"] == "previous_observation")
    assert historical["label_ko"] == "이전 관측" and original["id"] in historical["refs"]
    if omit != "k8s_event":
        assert any(row["text"] == '{"observed_empty":true}' for row in followup["evidence"]
                   if row["source"] == "k8s_event" and row["service"] == "catalog")
