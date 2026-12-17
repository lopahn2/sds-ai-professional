"""Event series and distinct Pod log streams reach the verdict with their original timestamps."""
from copy import deepcopy
import json

import pytest

from test_rr_e_source_recurrence import NEW, OLD, FaultHTTP, recollect


class ObservationHTTP(FaultHTTP):
    def __init__(self, source, split):
        super().__init__(source)
        self.event.update(metadata={"uid": "warning-uid"}, series={"count": 8, "lastObservedTime": OLD})
        self.low = f"{OLD} ERROR product lookup failed"
        self.high = f"2030-03-17T17:46:43Z ERROR product lookup failed"
        self.split = split
        self.pods = {"one": self.pod("one", previous=split == "container-attempt")}
        if split == "pod":
            self.pods["two"] = self.pod("two")

    def pod(self, name, *, previous=False):
        status = {"name": "catalog", "state": {"running": {}}, "containerID": "containerd://" + name}
        if previous:
            status["lastState"] = {"terminated": {"containerID": "containerd://previous",
                                                   "finishedAt": "2030-03-17T17:46:46Z"}}
        return {"metadata": {"name": name, "uid": f"pod-{name}", "ownerReferences": [
                    {"uid": "rs-catalog", "kind": "ReplicaSet", "controller": True}]},
                "spec": deepcopy(self.doc["spec"]["template"]["spec"]),
                "status": {"containerStatuses": [status]}}

    def call_api(self, path, method, **kwargs):
        query = dict(kwargs.get("query_params") or [])
        if path.endswith("/replicasets"):
            return {"items": [{"metadata": {"uid": "rs-catalog", "ownerReferences": [
                {"uid": "u1", "kind": "Deployment", "controller": True}]},
                "spec": {"template": deepcopy(self.doc["spec"]["template"])}}]}
        if path.endswith("/pods"):
            return {"items": list(self.pods.values()) if query["labelSelector"] == "app=catalog" else []}
        if path.endswith("/pods/one"):
            return deepcopy(self.pods["one"])
        if self.source == "pod_log" and path.endswith("/log"):
            assert method == "GET" and query["timestamps"] is True
            lower_stream = query.get("previous") is True if self.split == "container-attempt" else path.endswith("/one/log")
            return self.low if lower_stream else self.high
        return super().call_api(path, method, **kwargs)


@pytest.mark.parametrize(("change", "expected"), [
    ("series-time", "fault_observed"),
    ("series-count", "not_determined"),
    ("unchanged-series", "not_determined"),
    ("normal-event", "not_determined"),
])
def test_warning_series_uses_its_occurrence_time_and_not_its_count(tmp_path, monkeypatch, change, expected):
    kube = ObservationHTTP("k8s_event", None)

    def update():
        if change == "series-time":
            kube.event["series"]["lastObservedTime"] = NEW
        elif change == "series-count":
            kube.event["series"]["count"] += 1
        elif change == "normal-event":
            kube.event.update(type="Normal", message="An earlier error was cleared.")

    initial, followup, stage = recollect(tmp_path, monkeypatch, kube, update)
    [before] = [row for row in initial["evidence"] if row["source"] == "k8s_event" and row["service"] == "catalog"]
    [after] = [row for row in followup["evidence"] if row["source"] == "k8s_event" and row["service"] == "catalog"]
    assert json.loads(before["text"])["series"] == {"count": 8, "lastObservedTime": OLD}
    assert json.loads(after["text"])["series"] == kube.event["series"]
    assert stage["evidence_assessment"]["verdict"]["state"] == expected


@pytest.mark.parametrize("split", ["pod", "container-attempt"])
def test_a_post_ready_log_from_one_stream_is_visible_alongside_an_older_error(tmp_path, monkeypatch, split):
    kube = ObservationHTTP("pod_log", split)
    _, followup, stage = recollect(tmp_path, monkeypatch, kube, lambda: setattr(kube, "low", kube.low.replace(OLD, NEW)))
    assert sum(row["source"] == "pod_log" for row in followup["evidence"]) == 2
    assessment = stage["evidence_assessment"]
    assert assessment["verdict"]["state"] == "fault_observed"
    [newer] = [row for row in assessment["findings"]
               if row["kind"] == "pod_log" and row["detail_ko"] == "배포가 준비된 뒤 실패 신호가 기록되었습니다."]
    assert newer["refs"][0].startswith("followup:")
