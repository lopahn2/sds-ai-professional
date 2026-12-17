"""Bind new screenshots to QA attempt slots while retaining historical artifacts."""
from string import ascii_lowercase

from fastapi import HTTPException
import pytest

from app.application.qa_artifacts import read, settle, upload
from app.application.storage import Job, QaArtifact
from test_application_qa_artifacts import QA, body, png, png_bytes, qa_job


def test_upload_rejects_thirteenth_slot_in_one_flow_even_when_the_png_hash_is_reused(qa_job):
    f = qa_job
    hashed, encoded = png(b"shared pixels")
    for suffix in ascii_lowercase[:12]:
        upload(f.c, f.job["id"], body(f.job, hashed, encoded, step_id=f"step_{suffix}"), QA)
    # The same slot and hash can be retried; the same image can also belong to another flow.
    assert upload(f.c, f.job["id"], body(f.job, hashed, encoded, step_id="step_a"), QA)["status"] == "pending"
    assert upload(f.c, f.job["id"], body(f.job, hashed, encoded, flow_id="second"), QA)["status"] == "pending"
    with pytest.raises(HTTPException) as exc:
        upload(f.c, f.job["id"], body(f.job, hashed, encoded, step_id="step_m"), QA)
    assert exc.value.status_code == 409 and "artifact_limit_reached" in str(exc.value.detail)
    other, different_image = png(b"changed pixels")
    with pytest.raises(HTTPException) as exc:
        upload(f.c, f.job["id"], body(f.job, other, different_image, step_id="step_a"), QA)
    assert exc.value.status_code == 409 and "artifact_step_conflict" in str(exc.value.detail)


@pytest.mark.parametrize("with_journal", [True, False], ids=["wrong-slot", "no-journal"])
def test_settlement_rejects_unbound_new_images_and_still_reads_historical_images(qa_job, with_journal):
    f = qa_job
    historical, _ = png(b"historical")
    hashed, encoded = png(b"current")
    upload(f.c, f.job["id"], body(f.job, hashed, encoded, step_id="input" if with_journal else "dom"), QA)
    step = {"id": "dom", "status": "passed", "screenshot_sha256": hashed}
    flow = {"id": "flow", "steps": [step]}
    if with_journal:
        flow["journal"] = [{"flow_id": "flow", "step_id": "dom", "outcome": "passed"}]
    record = {"flows": [flow], "steps": [{**step, "id": "flow/dom"}], "screenshot_journal_matched": True}
    with f.c.store.transaction() as session:
        old = png_bytes(b"historical")
        session.add(QaArtifact(job_id="earlier-job", sha256=historical, incident_id=f.iid, status="accepted",
                               size=len(old), content=old, created_at=f.h.now - 5))
        assert settle(session, session.get(Job, f.job["id"]), record, accepted=True) == 0
    assert record["screenshot_capture_complete"] is False and record["screenshot_steps_kept"] == []
    assert read(f.c, f.iid, historical) == png_bytes(b"historical")
    with pytest.raises(HTTPException) as exc:
        read(f.c, f.iid, hashed)
    assert exc.value.status_code == 404
