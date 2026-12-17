"""Exercise the two-way evidence verdict with real collection and stage projection."""
import json

import pytest

from app.application.display_readings import collection_key, digest_once
from app.application.storage import Incident
from test_application_evidence_digest import FakeProvider
from test_core_support import HUMAN, PREFIX, Harness
from test_rr_e_event_series_and_pod_logs import ObservationHTTP
from test_rr_e_readings import seed
from test_rr_e_source_recurrence import NEW, OLD, FaultHTTP, recollect


@pytest.mark.parametrize("legacy", [False, True], ids=["same-attempt", "legacy-no-source-header"])
def test_reread_of_pre_ready_error_with_a_future_source_timestamp(tmp_path, monkeypatch, legacy):
    kube = FaultHTTP("pod_log")
    future = "2030-03-17T17:46:46.123456789Z"
    kube.log = f"{future} ERROR request failed"
    initial, latest, stage = recollect(tmp_path, monkeypatch, kube,
        lambda: setattr(kube, "log", kube.log + f"\n{NEW} INFO error count is zero"), legacy=legacy)
    first, = [row for row in initial["evidence"] if row["source"] == "pod_log"]
    reread, = [row for row in latest["evidence"] if row["source"] == "pod_log"]
    assert first["observed_at"] < latest["observed_at"] < future < reread["observed_at"]
    assert first["text"].startswith("Log source:") != legacy
    assert reread["text"].splitlines()[1] == first["text"].splitlines()[-1]
    assert stage["evidence_assessment"]["verdict"] == {
        "state": "not_determined", "label_ko": "판단 보류",
        "detail_ko": "실패 신호의 발생 시각을 배포 준비 시각과 대조할 수 없습니다.",
    }


@pytest.mark.parametrize(("pod_count", "missing", "expected_reads"), [
    (5, None, ["pod-0", "pod-1", "pod-2", "pod-3"]),
    (3, "pod-1", ["pod-0", "pod-1", "pod-2"]),
    (3, None, ["pod-0", "pod-1", "pod-2"]),
], ids=["fifth-pod-outside-read-limit", "one-pod-log-missing", "every-pod-returned"])
def test_evidence_reports_partial_pod_log_coverage(tmp_path, monkeypatch, pod_count, missing, expected_reads):
    class MissingLog(Exception):
        status = 404

    class MultiPodHTTP(ObservationHTTP):
        def call_api(self, path, method, **kwargs):
            query = dict(kwargs.get("query_params") or [])
            if path.endswith("/log") and query.get("container") == "catalog":
                pod = path.split("/")[-2]
                if "tailLines" in query:  # the excerpt read; the window read for exception scanning follows it
                    requested.append(pod)
                if pod == missing:
                    raise MissingLog
                return f"{NEW} ERROR unobserved fifth-pod fault" if pod == "pod-4" else f"{NEW} INFO request served"
            return super().call_api(path, method, **kwargs)

    requested = []
    kube = MultiPodHTTP("pod_log", None)
    kube.doc["spec"]["replicas"] = pod_count
    kube.pods = {f"pod-{i}": kube.pod(f"pod-{i}") for i in range(pod_count)}

    def ready():
        requested.clear()
        kube.doc["status"].update({name: pod_count for name in (
            "replicas", "updatedReplicas", "readyReplicas", "availableReplicas")})

    _, latest, stage = recollect(tmp_path, monkeypatch, kube, ready)
    assert requested == expected_reads
    assert not any("unobserved fifth-pod fault" in row["text"] for row in latest["evidence"])
    received = len(expected_reads) - (missing is not None)
    assert sum(row["source"] == "pod_log" for row in latest["evidence"]) == received
    verdict = stage["evidence_assessment"]["verdict"]
    assert (verdict["state"], verdict["label_ko"]) == ("not_determined", "판단 보류")
    expected = (f"예상 복제본 {pod_count}개 중 Pod {received}개의 로그만 확인했습니다." if received < pod_count
                else "최신 수집에서 배포 준비 이후의 새 실패 신호가 확인되지 않았습니다.")
    assert verdict["detail_ko"] == expected


@pytest.mark.parametrize(("message", "state"), [
    ("INFO error count is zero", "not_determined"),
    ("[INFO] ERROR is the configured threshold", "not_determined"),
    ('{"level":"INFO","message":"ERROR or RuntimeException"}', "not_determined"),
    ("ERROR query failed", "fault_observed"),
    ("[FATAL] worker stopped", "fault_observed"),
    ("SEVERE: query failed", "fault_observed"),
    ('{"severity":"error","message":"query failed"}', "fault_observed"),
    ("java.lang.ArithmeticException: division by zero", "fault_observed"),
    ("Traceback (most recent call last):", "fault_observed"),
    ("  at example.Service.run(Service.java:21)", "fault_observed"),
], ids=["info-error-word", "info-error-token", "json-info", "error", "fatal", "severe", "json-error",
        "java-exception", "python-traceback", "java-frame"])
def test_same_post_ready_timestamp_requires_a_real_log_failure(tmp_path, monkeypatch, message, state):
    kube = FaultHTTP("pod_log")
    _, _, stage = recollect(tmp_path, monkeypatch, kube, lambda: setattr(kube, "log", f"{NEW} {message}"))
    assert stage["evidence_assessment"]["verdict"]["state"] == state


def test_followup_digest_excludes_original_fault_from_prompt_storage_and_stage_view():
    old, new = "E1-order", "followup:latest"
    initial_fault = "ERROR original fault before new rollout"
    earlier = {"id": old, "source": "pod_log", "service": "order", "text": f"{OLD} {initial_fault}"}
    latest = {"id": new, "source": "pod_log", "service": "order", "text": f"{NEW} INFO follow-up response"}
    historical_line = {"text_ko": "최초 관측에서 호출에 실패했습니다.", "refs": [old]}
    mixed_line = {"text_ko": "두 수집에서 같은 실패가 확인됐습니다.", "refs": [old, new]}
    valid = [{"text_ko": source, "refs": [new]} for source in (
        "후속 조회의 응답이 기록됐습니다.", "새 조회에서 주문 요청을 기록했습니다.", "요청 결과는 새 자료에서 확인할 수 있습니다.",
    )]
    payloads = []

    class Provider(FakeProvider):
        def complete(self, **kwargs):
            payloads.append(json.loads(kwargs["prompt"].split("DATA_JSON:", 1)[1]))
            return super().complete(**kwargs)

    harness = Harness()
    try:
        control = harness.app.state.control
        seed(control, "round8", {"observed_at": OLD, "followup_observed_at": NEW, "evidence": [earlier, latest],
                                 "followup_evidence_refs": [new]})
        with control.store.transaction() as session:
            incident = session.get(Incident, "round8")
            incident.document = {**incident.document, "system": "samsung-trade", "reason": initial_fault}
        assert digest_once(control, lambda: Provider([historical_line, mixed_line, *valid]))
        assert payloads == [{"service": "dev/order", "ALLOWED_REFS": [new],
                             "evidence": [{"ref": new, "source": "pod_log", "text": latest["text"]}]}]
        path = f"{PREFIX}/incidents/round8?view=stage"
        with control.store.transaction() as session:
            incident = session.get(Incident, "round8")
            assert incident.document["data"]["evidence_digest"]["lines"] == valid
        data = harness.client.get(path, headers=HUMAN).json()["data"]
        assert data["evidence_digest"] == {"state": "ready", "lines": valid}
        assert data["collection"]["current_evidence_refs"] == [new]
        cited = [row for row in data["evidence_assessment"]["findings"] if old in row["refs"]]
        assert [(row["label_ko"], row["refs"]) for row in cited] == [("이전 관측", [old])]
        # The stage projection also rejects a pre-existing digest with a matching key and stale citations.
        with control.store.transaction() as session:
            incident = session.get(Incident, "round8")
            control.data(incident, "evidence_digest", {"key": collection_key(incident.document), "state": "ready",
                                                      "lines": [historical_line, *valid[:2]]})
        assert harness.client.get(path, headers=HUMAN).json()["data"]["evidence_digest"] == {
            "state": "omitted", "lines": [],
        }
    finally:
        harness.close()


def test_log_digest_omits_health_and_recovery_claims_even_with_current_references():
    ref = "E1-order"
    healthy = {"text_ko": "서비스가 정상 상태입니다.", "refs": [ref]}
    recovered = {"text_ko": "장애가 복구됐습니다.", "refs": [ref]}
    valid = [{"text_ko": text, "refs": [ref]} for text in (
        "후속 조회의 응답이 기록됐습니다.", "주문 요청 내용이 확인됐습니다.", "새 조회 결과가 기록됐습니다.",
    )]
    harness = Harness()
    try:
        control = harness.app.state.control
        seed(control, "health-claim", {"evidence": [{"id": ref, "source": "pod_log", "text": f"{NEW} INFO response"}]})
        assert digest_once(control, lambda: FakeProvider([healthy, recovered, *valid]))
        with control.store.read() as session:
            stored = session.get(Incident, "health-claim").document["data"]["evidence_digest"]
        assert stored["state"] == "ready"
        assert stored["lines"] == valid
    finally:
        harness.close()
