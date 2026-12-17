"""The Application API sweeps abandoned QA artifacts without a model worker."""
import time

import pytest

from app.application.storage import Job, QaArtifact
from test_application_qa_artifacts import QA_HEADERS, body, png, qa_job
from test_core_support import PREFIX


@pytest.mark.parametrize(("transition", "status", "reason"), [
    ("cancel", "cancelled", "job_state_conflict"),
    ("expire", "queued", "job_lease_expired"),
])
def test_application_api_discards_artifact_and_slot_after_lease_transition(qa_job, transition, status, reason):
    f = qa_job
    job_id = f.job["id"]
    route = PREFIX + f"/runner/jobs/{job_id}"
    hashed, encoded = png(b"pending before transition")
    with f.h.client as client:
        assert f.h.app.state.worker_thread is None and f.h.app.state.display_thread is None
        assert client.post(route + "/artifacts", headers=QA_HEADERS,
                           json=body(f.job, hashed, encoded).model_dump()).status_code == 200
        with f.c.store.read() as session:
            assert session.get(QaArtifact, (job_id, hashed)).status == "pending"
            assert "_qa_artifact_uploads" in session.get(Job, job_id).payload
        if transition == "cancel":
            with f.c.store.transaction() as session:
                f.c.transition(session, f.c.get(session, f.iid), "qa_failed")
        else:
            f.h.now = f.job["lease_expires_at"] + 1
        lease = {key: f.job[key] for key in ("lease_token", "fencing_token")}
        response = client.post(route + "/heartbeat", headers=QA_HEADERS, json=lease)
        assert response.status_code == 409 and reason in response.text

        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            with f.c.store.read() as session:
                if session.get(QaArtifact, (job_id, hashed)) is None:
                    break
            time.sleep(0.025)
        with f.c.store.read() as session:
            job = session.get(Job, job_id)
            assert job.status == status and job.fence == f.job["fencing_token"]
            assert session.get(QaArtifact, (job_id, hashed)) is None
            assert "_qa_artifact_uploads" not in job.payload
