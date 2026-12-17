"""dev UI QA screenshots (2026-11-28): uploaded under the QA lease, kept only for hashes the accepted receipt names."""
import base64
import copy
import hashlib
import json
from pathlib import Path
import struct
import zlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.application.contracts import ArtifactUpload
from app.application.qa_artifacts import read, upload
from app.application.safety import sha
from app.application.storage import Incident, Job, QaArtifact
from test_core_support import HUMAN, NEW_IMAGE, PREFIX, Harness, target

QA = {'subject': 'qa-account', 'runner_role': 'qa'}
QA_HEADERS = {'Authorization': 'Bearer synthetic-qa-artifact-runner'}
PNG = b"\x89PNG\r\n\x1a\n"


def png_bytes(tag: bytes) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (PNG + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0]) + hashlib.sha256(tag).digest()[:3]))
            + chunk(b"IEND", b""))


def png(tag: bytes) -> tuple[str, str]:
    data = png_bytes(tag)
    return hashlib.sha256(data).hexdigest(), base64.b64encode(data).decode()


@pytest.fixture
def qa_job():
    h = Harness()
    Path(h.settings.machine_identity_file).write_text(json.dumps({'principals': [{
        'subject': QA['subject'], 'token': 'synthetic-qa-artifact-runner', 'scopes': ['runner', 'runner:qa'],
    }]}))
    c = h.app.state.control
    artifact = {'image': NEW_IMAGE, 'source_snapshot_id': 's' * 64, 'diff_sha256': 'd' * 64,
                'source_tree_sha256': '5' * 64, 'build_receipt_sha256': '6' * 64}
    release = {'protocol': 'dev-qa-prd/v3', 'release_id': 'release-one', 'artifact': artifact, 'artifact_sha256': sha(artifact),
               'affected_services': ['order'], 'targets': {'dev': [target('dev')]}, 'valid': True,
               'stage_results': {'dev': {'verified': True}}, 'plan_sha256': 'p' * 64}
    with c.store.transaction() as session:
        session.add(Incident(id='i' * 32, created_at=h.now - 10, state='qa_queued', document={
            'service': 'order', 'environment': 'dev', 'system': 'samsung-trade', 'reason': 'x', 'stages': [],
            'data': {'release': release, 'unified_origin': {'incident_id': 1}}}))
        incident = c.get(session, 'i' * 32)
        c.enqueue(session, incident, 'qa', {'release_id': 'release-one', 'plan_sha256': 'p' * 64, 'stage': 'dev'})
    response = h.client.post(PREFIX + '/runner/claim', headers=QA_HEADERS,
                             json={'worker_id': 'qa-worker', 'capabilities': ['qa']})
    assert response.status_code == 200
    job = response.json()['job']
    yield SimpleNamespace(h=h, c=c, job=job, iid='i' * 32)
    h.close()


def body(job, digest, data, *, flow_id='flow', step_id='dom'):
    return ArtifactUpload(lease_token=job['lease_token'], fencing_token=job['fencing_token'],
                          sha256=digest, png_base64=data, flow_id=flow_id, step_id=step_id)


def test_screenshots_named_by_the_accepted_receipt_are_kept_and_served(qa_job):
    f = qa_job
    named, named_data = png(b"named")
    other, other_data = png(b"other")
    assert upload(f.c, f.job['id'], body(f.job, named, named_data), QA)['status'] == 'pending'
    upload(f.c, f.job['id'], body(f.job, other, other_data, step_id='input'), QA)
    with pytest.raises(Exception):
        upload(f.c, f.job['id'], body(f.job, 'a' * 64, named_data), QA)            # hash must match the bytes
    with pytest.raises(Exception):
        upload(f.c, f.job['id'], body({**f.job, 'lease_token': 'stolen'}, named, named_data), QA)
    step = {'id': 'dom', 'status': 'passed', 'screenshot_sha256': named}
    record = {'protocol': 'qa/v1', 'outcome': 'passed', 'receipt_id': 'e' * 64, 'release_id': 'release-one',
              'flows': [{'id': 'flow', 'outcome': 'passed', 'steps': [step],
                         'journal': [{'flow_id': 'flow', 'step_id': 'dom', 'outcome': 'passed'}]}],
              'steps': [{**step, 'id': 'flow/dom'}]}
    with f.c.store.transaction() as session:
        incident = f.c.get(session, f.iid)
        job = session.get(Job, f.job['id'])
        with patch('app.application.qa_release.qa_verdict', lambda *a, **k: (copy.deepcopy(record), None)), \
                patch.object(type(f.c), 'pr_automation', lambda self, incident: None):
            f.c.qa_result(session, incident, job, {'ok': True, 'write_outcome': 'not_written', 'qa': record})
    with f.c.store.read() as session:
        rows = {r.sha256: r.status for r in session.query(QaArtifact)}
    assert rows == {named: 'accepted'}
    assert f.c.detail(f.iid)['data']['release']['qa']['screenshots_kept'] == 1
    assert read(f.c, f.iid, named) == png_bytes(b"named")
    response = f.h.client.get(PREFIX + f'/incidents/{f.iid}/qa-artifacts/{named}', headers=HUMAN)
    assert response.status_code == 200 and response.headers['content-type'] == 'image/png'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert f.h.client.get(PREFIX + f'/incidents/{f.iid}/qa-artifacts/{other}', headers=HUMAN).status_code == 404


def test_a_non_png_or_oversized_upload_is_refused(qa_job):
    f = qa_job
    data = PNG + b"synthetic-image-bytes"
    with pytest.raises(Exception):
        upload(f.c, f.job['id'], body(f.job, hashlib.sha256(data).hexdigest(), base64.b64encode(data).decode()), QA)
    big = PNG + b"x" * 300_001
    with pytest.raises(Exception):
        upload(f.c, f.job['id'], body(f.job, hashlib.sha256(big).hexdigest(), base64.b64encode(big).decode()[:409000]), QA)


def test_the_runner_uploads_only_receipt_named_screenshots(tmp_path):
    import json
    from liveprobe.application_runner.executor import Executor
    from liveprobe.application_runner.worker import Worker
    run = tmp_path / 'dev-qa-1'
    run.mkdir()
    (run / 'flow-0-dom.png').write_bytes(png_bytes(b"named"))
    (run / 'flow-1-input.png').write_bytes(png_bytes(b"unnamed"))
    (run / 'notes.txt').write_text('not an image')
    named = hashlib.sha256(png_bytes(b"named")).hexdigest()
    journal = [{'flow_id': 'flow', 'step_id': 'dom', 'outcome': 'passed'}]
    (run / 'steps.jsonl').write_text(json.dumps(journal[0]) + '\n')
    found = Executor.qa_screenshots(run, {'flows': [{'id': 'flow', 'journal': journal,
        'steps': [{'id': 'dom', 'status': 'passed', 'screenshot_sha256': named}]}]})
    assert [x['sha256'] for x in found] == [named]
    posted = []
    api = SimpleNamespace(post=lambda path, body, timeout=20:
                          posted.append((path, body['sha256'], body['flow_id'], body['step_id'])))
    Worker.upload_artifacts(SimpleNamespace(api=api), {'id': 'job-1'}, {'lease_token': 't', 'fencing_token': 1}, found)
    assert posted == [('/runner/jobs/job-1/artifacts', named, 'flow', 'dom')]
