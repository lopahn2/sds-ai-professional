"""Package E Application evidence provenance and scheduler tests."""
from concurrent.futures import ThreadPoolExecutor
import threading
from types import SimpleNamespace

import pytest

from app.application.activity import activity
from app.application.display_readings import collection_key, current_digest, digest_once, run_once
from app.application.safety import sha, text_sha
from app.application.stage_readings import stage_document
from app.application.storage import Incident
from test_application_evidence_digest import FakeProvider
from test_core_support import Harness


def collection(text, *, observed_at=10, source="pod_log"):
    return {"observed_at": observed_at, "evidence": [
        {"id": "E1-order", "source": source, "service": "order", "text": text}]}


def seed(control, iid, value, *, at=7, env="dev", digest=None):
    with control.store.transaction() as session:
        data = {"round": 1, "collection": value}
        if digest:
            data["evidence_digest"] = digest
        session.add(Incident(id=iid, state="analyzing", created_at=at,
            document={"id": iid, "environment": env, "service": "order", "reason": "합성 장애", "data": data}))


def provider():
    return FakeProvider([{"text_ko": text, "refs": ["E1-order"]} for text in (
        "대상 서비스의 배포 상태를 확인했습니다.", "주문 서비스의 관측을 수집했습니다.", "해당 결과는 수집 자료에 기록됐습니다.")])


def test_reused_ids_do_not_reuse_the_previous_collection_digest():
    harness = Harness()
    try:
        control = harness.app.state.control
        seed(control, "changed", collection("healthy"))
        assert digest_once(control, provider)
        with control.store.transaction() as session:
            incident = session.get(Incident, "changed")
            assert stage_document(incident.document)["data"]["evidence_digest"]["state"] == "ready"
            before = collection_key(incident.document)
            control.data(incident, "collection", collection("ERROR request failed"))
            assert collection_key(incident.document) != before
            assert stage_document(incident.document)["data"]["evidence_digest"] == {}
        assert digest_once(control, provider)
    finally:
        harness.close()


def test_digest_claim_is_exclusive_and_a_failing_head_does_not_starve_later_incidents(monkeypatch):
    harness = Harness()
    try:
        control = harness.app.state.control
        monkeypatch.setattr(control, "environment_paused", lambda env: env == "prd")
        first = collection("A synthetic initial observation.")
        seed(control, "failed-head", first, at=1)
        seed(control, "later", collection("A later observation."), at=200)
        with control.store.transaction() as session:
            processed = {"environment": "dev", "service": "order", "data": {"round": 1, "collection": first}}
            saved = {"key": collection_key(processed), "state": "omitted", "lines": []}
            for i in range(52):
                session.add(Incident(id=f"processed-{i}", state="analyzing", created_at=i+2,
                                     document={**processed, "data": {**processed["data"], "evidence_digest": saved}}))
        seed(control, "paused", first, at=0, env="prd")
        entered, release = threading.Event(), threading.Event()
        failed_calls = []

        class Broken:
            def complete(self, **kwargs):
                failed_calls.append(kwargs["prompt"])
                entered.set()
                assert release.wait(timeout=5)
                raise RuntimeError("synthetic provider failure")

        with ThreadPoolExecutor() as pool:
            in_flight = pool.submit(digest_once, control, Broken)
            try:
                assert entered.wait(timeout=5)
                assert digest_once(control, provider)
                assert not digest_once(control, lambda: None)
            finally:
                release.set()
            assert in_flight.result(timeout=5)
        assert not digest_once(control, lambda: None)
        harness.now += 31
        assert digest_once(control, Broken)
        assert not digest_once(control, lambda: None)
        assert len(failed_calls) == 2
        with control.store.read() as session:
            assert current_digest(session.get(Incident, "failed-head").document)["state"] == "failed"
            assert current_digest(session.get(Incident, "later").document)["state"] == "ready"
            assert not current_digest(session.get(Incident, "paused").document)
    finally:
        harness.close()


@pytest.mark.parametrize(('fingerprint', 'evaluation_run_id'), [
    ('eval/case/arm/time', None),
    ('ordinary-fingerprint', 'evaluation-run-1'),
], ids=['legacy-fingerprint', 'evaluation-run'])
def test_evaluation_link_marks_child_and_excludes_all_reading_calls(monkeypatch, fingerprint, evaluation_run_id):
    from app.unified import UnifiedService

    harness = Harness()
    try:
        control = harness.app.state.control
        action = {"installation_id": "test", "incident_id": 1, "action_id": "eval-action"}
        app_id = sha(action)
        request_hash = "a"*64
        link = SimpleNamespace(application_id=app_id, action_id=action["action_id"], request_sha256=request_hash,
                               request={"environment": "dev", "service": "order", "reason": "English test observation."},
                               state="linked")
        core = SimpleNamespace(fingerprint=fingerprint, namespace="dev", workload="order",
                               evaluation_run_id=evaluation_run_id)
        monkeypatch.setattr("app.mixed_remediation.required", lambda incident: False)
        permitted = []
        monkeypatch.setattr("app.evalrun.evaluation_write_permitted",
                            lambda session, incident: permitted.append(incident) or True)
        authority_calls = []
        def authority(document, application_id):
            authority_calls.append((document["data"]["evaluation_origin"], application_id))
            return {"application_write_deadline": control.clock() + 60}
        monkeypatch.setattr("app.evaluation_application.application_authority", authority)
        from contextlib import nullcontext
        session = SimpleNamespace(scalar=lambda *_: link)
        service = SimpleNamespace(sessions=lambda: nullcontext(session), instance="test", control=control,
                                  _incident=lambda *_: core, sync_one=lambda *_: None, summary=lambda *_: None,
                                  _guard_evaluation_intake=lambda *_: None)
        UnifiedService._dispatch(service, 1)
        assert permitted == ([core] if evaluation_run_id else [])
        assert authority_calls == [(True, app_id)]
        with control.store.transaction() as session:
            incident = session.get(Incident, app_id)
            assert incident.document["data"]["evaluation_origin"] is True
            control.data(incident, "collection", collection("ERROR synthetic"))
        calls = []
        assert not digest_once(control, lambda: calls.append(1))
        assert not run_once(control, lambda: calls.append(2))
        with control.store.read() as session:
            assert "evidence_digest" not in session.get(Incident, app_id).document["data"]
        assert calls == []
    finally:
        harness.close()


def test_app_evidence_without_exception_frames_changes_on_followup():
    document = {"service": "order", "data": {
        "signal": {"sample": "request failed", "sha256": text_sha("request failed")},
        "collection": collection("ERROR request failed")}}
    first = stage_document(document)["data"]["evidence_assessment"]
    assert first["verdict"]["state"] == "not_determined"
    assert [row["refs"] for row in first["findings"]] == [["original:signal"], ["E1-order"]]
    data = document["data"]
    data["collection"]["evidence"].extend([
        {"id": "followup:healthy", "source": "rollout", "service": "order",
         "text": '{"generation":2,"observedGeneration":2,"desiredReplicas":1,'
                 '"replicas":1,"updatedReplicas":1,"readyReplicas":1,"availableReplicas":1}'},
        {"id": "followup:log", "source": "pod_log", "service": "order", "text": "INFO request served"},
        {"id": "followup:events", "source": "k8s_event", "service": "order", "text": '{"observed_empty":true}'},
    ])
    data["collection"]["followup_evidence_refs"] = ["followup:healthy", "followup:log", "followup:events"]
    data["evidence_inquiry"] = {"state": "reviewing", "evidence_refs": ["followup:healthy", "missing"]}
    second = stage_document(document)["data"]["evidence_assessment"]
    assert second["verdict"]["state"] == "not_determined"
    assert next(row for row in second["findings"] if row["kind"] == "evidence_inquiry")["refs"] == ["followup:healthy"]


def test_activity_projects_outcome_acceptance_and_receipt_id():
    harness = Harness()
    try:
        control = harness.app.state.control
        seed(control, "attempts", collection("created"))
        with control.store.transaction() as session:
            incident = session.get(Incident, "attempts")
            for receipt, outcome in [("first", "failed"), ("second", "passed")]:
                control.event(session, incident, "qa_reported", {"receipt_id": receipt, "outcome": outcome, "accepted": True})
            control.data(incident, "qa_history", [{"receipt_id": "first"}, {"receipt_id": "second"}])
            control.data(incident, "rounds", [{"round": 0, "qa_history": [{"receipt_id": "archived"}]}])
        rows = activity(control, "attempts", 0)["events"]
        assert [row["data"] for row in rows] == [
            {"receipt_id": "first", "outcome": "failed", "accepted": True},
            {"receipt_id": "second", "outcome": "passed", "accepted": True}]
        with control.store.read() as session:
            stage = stage_document(session.get(Incident, "attempts").document)["data"]
        assert [row["receipt_id"] for row in stage["qa_history"]] == ["first", "second"]
        assert stage["rounds"][0]["qa_history"] == [{"receipt_id": "archived"}]
    finally:
        harness.close()
