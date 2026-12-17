"""Follow-up evidence takes precedence without treating stale rollout status as current."""
import json

import pytest

from app.application.display_readings import digest_once
from app.application.stage_readings import stage_document
from app.application.storage import Incident
from test_application_evidence_digest import FakeProvider
from test_core_support import Harness
from test_rr_e_readings import collection, seed


@pytest.mark.parametrize("changes", [
    {"observedGeneration": 1},
    {"desiredReplicas": 2},
    {"updatedReplicas": 0},
    {"availableReplicas": 0},
], ids=["old-generation", "old-replica-total", "replicas-not-updated", "replicas-not-available"])
def test_followup_requires_a_settled_current_generation_before_displacing_the_failure(changes):
    status = {"generation": 2, "observedGeneration": 2, "desiredReplicas": 1, "replicas": 1,
              "updatedReplicas": 1, "readyReplicas": 1, "availableReplicas": 1, **changes}
    followup = {"id": "followup:rollout", "source": "rollout", "service": "order", "text": json.dumps(status)}
    observed = collection("ERROR request failed")
    observed["evidence"].extend([followup,
        {"id": "followup:log", "source": "pod_log", "service": "order", "text": "INFO request served"},
        {"id": "followup:events", "source": "k8s_event", "service": "order", "text": '{"observed_empty":true}'}])
    observed["followup_evidence_refs"] = [row["id"] for row in observed["evidence"][1:]]
    doc = {"service": "order", "data": {"collection": observed, "evidence_inquiry": {
        "state": "reviewing", "evidence_refs": [followup["id"]]}}}
    assessment = stage_document(doc)["data"]["evidence_assessment"]
    assert assessment["verdict"]["state"] == "not_determined"
    assert any(row["refs"] == [followup["id"]] and row["severity"] == "warn" for row in assessment["findings"])


def test_digest_uses_only_legacy_followup_delta_refs():
    harness = Harness()
    try:
        control = harness.app.state.control
        previous = [{"id": f"E{i}-order", "source": "pod_log", "service": "order", "text": "Earlier observation"}
                    for i in range(1, 31)]
        latest = {"id": "followup:latest", "source": "pod_log", "service": "order", "text": "Follow-up response observed"}
        seed(control, "followup", {"observed_at": 7, "evidence": previous})
        with control.store.transaction() as session:
            incident = session.get(Incident, "followup")
            control.data(incident, "collection", {"observed_at": 7, "followup_observed_at": 9,
                                                   "evidence": [*previous, latest]})
            control.data(incident, "evidence_inquiry", {"state": "reviewing", "evidence_refs": [latest["id"]]})
        prompt_payloads = []

        class Provider(FakeProvider):
            def complete(self, **kwargs):
                prompt = kwargs["prompt"]
                prompt_payloads.append(json.loads(prompt[prompt.index('{"service"'):]))
                return super().complete(**kwargs)

        provider = Provider([{"text_ko": text, "refs": [latest["id"]]} for text in [
            "추가 조사에서 새로운 응답을 관측했습니다.", "주문 서비스의 응답을 확인했습니다.",
            "이번 조사 결과는 새 관측에 기록됐습니다.",
        ]])
        assert digest_once(control, lambda: provider)
        payload, = prompt_payloads
        assert payload["evidence"][0] == {"ref": latest["id"], "source": "pod_log", "text": latest["text"]}
        assert len(payload["evidence"]) == 1
        assert payload["ALLOWED_REFS"] == [latest["id"]]
        with control.store.read() as session:
            digest = stage_document(session.get(Incident, "followup").document)["data"]["evidence_digest"]
        assert digest["state"] == "ready"
        assert [line["refs"] for line in digest["lines"]] == [[latest["id"]]] * 3
    finally:
        harness.close()
