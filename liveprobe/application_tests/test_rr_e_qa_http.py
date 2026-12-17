"""Exercise lease-bound screenshot uploads through the runner API."""
from string import ascii_lowercase

from app.application.storage import QaArtifact
from test_application_qa_artifacts import QA_HEADERS, png, png_bytes, qa_job
from test_core_support import PREFIX


def test_authenticated_http_upload_stores_png_and_refuses_thirteenth_flow_slot(qa_job):
    f = qa_job
    route = PREFIX + f'/runner/jobs/{f.job["id"]}/artifacts'
    hashed, encoded = png(b"HTTP artifact")
    payload = {key: f.job[key] for key in ("lease_token", "fencing_token")}
    payload.update(sha256=hashed, png_base64=encoded, flow_id="flow", step_id="dom")
    for suffix in ascii_lowercase[:12]:
        response = f.h.client.post(route, headers=QA_HEADERS, json={**payload, "step_id": f"step_{suffix}"})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "pending"
    assert f.h.client.post(route, json=payload).status_code == 401
    rejected = f.h.client.post(route, headers=QA_HEADERS, json={**payload, "step_id": "step_m"})
    assert rejected.status_code == 409 and "artifact_limit_reached" in rejected.text
    other_flow = f.h.client.post(route, headers=QA_HEADERS, json={**payload, "flow_id": "second"})
    assert other_flow.status_code == 200
    with f.c.store.read() as session:
        stored = session.get(QaArtifact, (f.job["id"], hashed))
        assert stored.status == "pending" and stored.content == png_bytes(b"HTTP artifact")
