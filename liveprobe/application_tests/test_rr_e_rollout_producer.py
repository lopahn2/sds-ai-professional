"""The stage assessment consumes rollout rows produced from Deployment reads."""
import json
from pathlib import Path
from types import SimpleNamespace

from app.application.stage_readings import stage_document
from application_runner.executor import Executor
from application_runner.profiles import Registry


def test_collected_rollout_displaces_old_failure_only_after_controller_observes_current_generation(tmp_path):
    registry = Registry(Path(__file__).resolve().parents[2])
    observed_generation, include_fault = 1, True

    def read(_, service):
        return {
            "metadata": {"uid": f"uid-{service}", "resourceVersion": "1", "generation": 2},
            "spec": {"replicas": 1, "template": {"spec": {
                "containers": [{"name": service, "image": registry.images[service]}]}}},
            "status": {"observedGeneration": observed_generation, "replicas": 1,
                       "updatedReplicas": 1, "readyReplicas": 1, "availableReplicas": 1},
        }

    def logs(_, service, __, *, deployment, window=False):
        return [{"text": "ERROR request failed" if include_fault else "INFO request served"}] if service == "order" else []

    runner = Executor(registry, SimpleNamespace(read=read, logs=logs, events=lambda *_: []), None, tmp_path, {})
    payload = {"service": "order", "environment": "dev", "since": "2026-11-01T00:00:00Z",
               "catalog_sha256": registry.catalog_sha256}
    original = runner.collect(payload)
    include_fault = False
    fault, = [row for row in original["evidence"] if row["source"] == "pod_log"]

    def followup():
        # Inquiry rows receive a separate ID namespace when merged with the original collection.
        rows = [{**row, "id": "followup:" + row["id"]} for row in runner.collect(payload)["evidence"]]
        rollout, = [row for row in rows if row["source"] == "rollout" and row["service"] == "order"]
        document = {"service": "order", "environment": "dev", "data": {
            "collection": {**original, "evidence": [*original["evidence"], *rows],
                           "followup_evidence_refs": [row["id"] for row in rows]},
            "evidence_inquiry": {"state": "reviewing", "evidence_refs": [rollout["id"]]},
        }}
        return rollout, stage_document(document)["data"]["evidence_assessment"]

    rollout, stale = followup()
    status = json.loads(rollout["text"])
    assert (status["generation"], status["observedGeneration"], status["desiredReplicas"]) == (2, 1, 1)
    assert stale["verdict"]["state"] == "not_determined"
    assert any(row["kind"] == "previous_observation" and fault["id"] in row["refs"] for row in stale["findings"])
    observed_generation = 2
    rollout, settled = followup()
    assert settled["verdict"]["state"] == "not_determined"
    assert any(row["refs"] == [rollout["id"]] for row in settled["findings"])
