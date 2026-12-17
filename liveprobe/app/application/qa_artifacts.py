"""Lease-bound screenshots and evidence completeness for dev UI QA."""
from __future__ import annotations

import base64
import hashlib
import re
import struct
import zlib

from sqlalchemy import delete, select

from ..environments import QA_RELEASE_PROTOCOL
from .safety import fail
from .storage import Incident, Job, QaArtifact

MAX_BYTES = 300_000
MAX_FLOW_STEPS = 12
# The browser's registered QA plan supports at most eight flows.
MAX_FLOWS = 8
MAX_PIXELS = 2_000_000
PNG = b"\x89PNG\r\n\x1a\n"
_SHA = re.compile(r"[a-f0-9]{64}")
_FLOW_ID = re.compile(r"[A-Za-z0-9._-]{1,100}")
_STEP_ID = re.compile(r"[a-z_]{1,32}")
_UPLOADS = "_qa_artifact_uploads"


def valid_png(data: bytes) -> bool:
    """Validate the complete PNG stream, with bounded dimensions and decompression."""
    if len(data) > MAX_BYTES or not data.startswith(PNG):
        return False
    offset = len(PNG)
    idat, header, palette = [], None, None
    closed_data = False
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 12 + size
        if end > len(data):
            return False
        contents = data[offset + 8:end - 4]
        if zlib.crc32(kind + contents) != struct.unpack_from(">I", data, end - 4)[0]:
            return False
        offset = end
        if header is None:
            if kind != b"IHDR" or size != 13:
                return False
            header = struct.unpack(">IIBBBBB", contents)
            width, height, depth, color, compression, filtering, interlace = header
            depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
            if not width or not height or width * height > MAX_PIXELS or max(width, height) > 4096:
                return False
            if depth not in depths.get(color, ()) or compression or filtering or interlace not in (0, 1):
                return False
        elif kind == b"PLTE":
            if idat or palette is not None or color in (0, 4) or not size or size % 3 or size > 768:
                return False
            palette = size // 3
        elif kind == b"IDAT":
            if closed_data or (color == 3 and (not palette or palette > 2**depth)):
                return False
            idat.append(contents)
        elif kind == b"IEND":
            if size or offset != len(data) or not idat:
                return False
            break
        else:
            if not kind[:1].islower():
                return False
            if idat:
                closed_data = True
    else:
        return False

    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    passes = [(0, 0, 1, 1)] if not interlace else [
        (0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
        (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2)]
    scans = []
    for x, y, dx, dy in passes:
        cols, rows = (width - x + dx - 1) // dx, (height - y + dy - 1) // dy
        if cols > 0 and rows > 0:
            scans.append((1 + (cols * depth * channels + 7) // 8, rows))
    expected = sum(stride * rows for stride, rows in scans)
    decoder = zlib.decompressobj()
    try:
        pixels = decoder.decompress(b"".join(idat), expected + 1)
    except zlib.error:
        return False
    if len(pixels) != expected or not decoder.eof or decoder.unused_data:
        return False
    start = 0
    for stride, rows in scans:
        end = start + stride * rows
        if any(method > 4 for method in pixels[start:end:stride]):
            return False
        start = end
    return True


def _identity(value):
    return value if isinstance(value, str) and _SHA.fullmatch(value) else None


def _rows(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _slot_id(value, pattern):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _slots(job):
    uploads = job.payload.get(_UPLOADS) or {}
    return uploads.get("flows", {}) if uploads and uploads.get("fence") == job.fence else {}


def _active_qa(job, incident, now):
    if (job.kind != "qa" or incident is None or incident.state != "qa_queued"
            or job.status != "leased" or job.lease_until is None or job.lease_until <= now):
        return False
    data = incident.document.get("data") or {}
    release = data.get("release") or {}
    return (release.get("valid") is True and release.get("protocol") == QA_RELEASE_PROTOCOL
            and all(release.get(key) and job.payload.get(key) == release[key] for key in ("release_id", "plan_sha256"))
            and job.payload.get("round", 1) == data.get("round", 1))


def discard_pending(session, job_id):
    """Purge an expired or cancelled attempt inside the caller's state transition."""
    session.execute(delete(QaArtifact).where(QaArtifact.job_id == job_id, QaArtifact.status == "pending"))
    job = session.get(Job, job_id)
    if job is not None and _UPLOADS in job.payload:
        job.payload = {key: value for key, value in job.payload.items() if key != _UPLOADS}


def cleanup_pending(control):
    """Sweep pending artifacts left without a live QA lease."""
    if not control.store.ready():
        return
    with control.store.transaction() as session:
        jobs = session.scalars(select(QaArtifact.job_id).where(QaArtifact.status == "pending").distinct())
        for job_id in jobs:
            job = session.get(Job, job_id)
            if job is None or not _active_qa(job, session.get(Incident, job.incident_id), control.clock()):
                discard_pending(session, job_id)


def start_cleanup(control, stop):
    """Run the abandoned-attempt sweep for the lifetime of the Application API."""
    import logging
    import threading

    def serve():
        while not stop.is_set():
            try:
                cleanup_pending(control)
            except Exception:
                logging.getLogger(__name__).warning("application_qa_artifact_cleanup_unavailable")
            stop.wait(2)

    thread = threading.Thread(target=serve, name="application-qa-artifact-cleanup", daemon=True)
    thread.start()
    return thread


def upload(control, job_id: str, body, actor) -> dict:
    """Attach a complete PNG only to the currently leased attempt of the release's QA job."""
    flow_id = _slot_id(getattr(body, "flow_id", None), _FLOW_ID)
    step_id = _slot_id(getattr(body, "step_id", None), _STEP_ID)
    if not flow_id or not step_id:
        fail(422, "artifact_step_invalid")
    try:
        data = base64.b64decode(body.png_base64, validate=True)
    except ValueError:
        fail(422, "artifact_encoding_invalid")
    if hashlib.sha256(data).hexdigest() != body.sha256 or not valid_png(data):
        fail(422, "artifact_invalid")
    control.require_store()
    error = None
    with control.store.transaction() as session:
        job = session.get(Job, job_id)
        control.runner_lease(session, job, actor)
        control.lease_check(job, body)
        now = control.clock()
        if job.kind != "qa":
            error = "artifact_job_invalid"
        elif not _active_qa(job, session.get(Incident, job.incident_id), now):
            discard_pending(session, job_id)
            error = "artifact_job_invalid"
        else:
            flows = _slots(job)
            steps = flows.get(flow_id, {})
            previous = steps.get(step_id)
            if previous is not None and previous != body.sha256:
                error = "artifact_step_conflict"
            elif previous is None and (len(steps) >= MAX_FLOW_STEPS or flow_id not in flows and len(flows) >= MAX_FLOWS):
                error = "artifact_limit_reached"
            elif previous is None:
                job.payload = {**job.payload, _UPLOADS: {"fence": job.fence, "flows": {
                    **flows, flow_id: {**steps, step_id: body.sha256}}}}
                if session.get(QaArtifact, (job_id, body.sha256)) is None:
                    session.add(QaArtifact(job_id=job_id, sha256=body.sha256, incident_id=job.incident_id, status="pending",
                                           size=len(data), content=data, created_at=now))
    if error:
        fail(409, error)
    return {"job_id": job_id, "sha256": body.sha256, "status": "pending"}


def _journal(record):
    """Match the flat and nested receipt steps to the executed-step journal."""
    flows = _rows(record.get("flows"))
    if not any("journal" in flow for flow in flows):
        return None
    flat = _rows(record.get("steps"))
    flat_by_id = {s["id"]: s for s in flat if isinstance(s.get("id"), str)}
    expected = {}
    flow_ids = set()
    valid = len(flat_by_id) == len(flat) and len(flows) == len(record["flows"]) and 1 <= len(flows) <= MAX_FLOWS
    for flow in flows:
        flow_id = _slot_id(flow.get("id"), _FLOW_ID)
        if not flow_id or flow_id in flow_ids:
            valid = False
            continue
        flow_ids.add(flow_id)
        steps = _rows(flow.get("steps"))
        if not isinstance(flow.get("steps"), list) or len(steps) != len(flow["steps"]):
            valid = False
        executed = [s for s in steps if isinstance(s.get("id"), str)
                    and s.get("status") in ("passed", "failed", "unverifiable")]
        actual = [{"flow_id": flow_id, "step_id": s.get("id"), "outcome": s["status"]} for s in executed]
        if len(steps) > MAX_FLOW_STEPS or flow.get("journal") != actual:
            valid = False
            continue
        for step in executed:
            key = f'{flow_id}/{step.get("id")}'
            hashed = _identity(step.get("screenshot_sha256"))
            flat_step = flat_by_id.get(key, {})
            if (key in expected or not _slot_id(step.get("id"), _STEP_ID)
                    or flat_step.get("status") != step["status"] or flat_step.get("screenshot_sha256") != hashed):
                valid = False
            expected[key] = hashed
    if set(expected) != {key for key, step in flat_by_id.items() if step.get("status") in ("passed", "failed", "unverifiable")}:
        valid = False
    return expected, valid


def settle(session, job, record: dict, accepted: bool) -> int:
    """Retain accepted, receipt-bound images and record any difference from the executed steps."""
    record.pop("screenshot_steps_kept", None)
    record.pop("screenshot_capture_complete", None)
    journal = _journal(record)
    uploads = {f"{flow_id}/{step_id}": hashed for flow_id, steps in _slots(job).items()
               for step_id, hashed in steps.items()}
    rows = list(session.scalars(select(QaArtifact).where(QaArtifact.job_id == job.id)))
    uploaded_hashes = {row.sha256 for row in rows if row.status == "pending"}
    expected, valid = journal or ({}, False)
    matched = [key for key, hashed in expected.items() if accepted and valid and hashed in uploaded_hashes
               and uploads.get(key) == hashed]
    keep = {expected[key] for key in matched}
    for row in rows:
        if row.sha256 in keep:
            row.status = "accepted"
    has_hashes = any(_identity(step.get("screenshot_sha256")) for step in _rows(record.get("steps")))
    if journal is not None or uploads or uploaded_hashes or has_hashes or record.get("screenshot_journal_matched") is False:
        record["screenshot_steps_kept"] = matched
        record["screenshot_capture_complete"] = (accepted and valid and expected == uploads and keep == uploaded_hashes
                                                  and len(matched) == len(expected)
                                                  and record.get("screenshot_journal_matched") is True)
    discard_pending(session, job.id)
    return len(keep)


def read(control, incident_id: str, sha256: str) -> bytes:
    if not _identity(sha256):
        fail(404, "artifact_not_found")
    control.require_store()
    with control.store.read() as session:
        row = session.scalar(select(QaArtifact).where(QaArtifact.incident_id == incident_id, QaArtifact.sha256 == sha256,
                                                      QaArtifact.status == "accepted").limit(1))
        if row is None:
            fail(404, "artifact_not_found")
        return bytes(row.content)
