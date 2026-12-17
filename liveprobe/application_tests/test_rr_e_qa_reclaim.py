"""A runner that loses its report must run and upload QA again on a fresh lease."""
import base64
from collections import defaultdict
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.application.safety import sha, text_sha
from app.application.storage import Incident, QaArtifact
from app.environments import QA_RELEASE_PROTOCOL
from application_runner import dev_ui_qa
from application_runner.executor import Executor
from application_runner.profiles import Registry
from application_runner.worker import Worker
from test_application_qa_artifacts import QA, QA_HEADERS, png_bytes
from test_core_support import HUMAN, PREFIX, Harness, target
from test_rr_e_qa import catalog_browser_stub


def test_same_runner_reruns_browser_and_reuploads_every_step_after_lease_loss(tmp_path, monkeypatch):
    h = Harness()
    try:
        Path(h.settings.machine_identity_file).write_text(json.dumps({"principals": [{
            "subject": QA["subject"], "token": "synthetic-qa-artifact-runner", "scopes": ["runner", "runner:qa"],
        }]}))
        c = h.app.state.control
        iid = "reclaim-qa"
        service = "catalog"
        root = Path(__file__).resolve().parents[2]
        source = root / "services" / service
        test_file = dev_ui_qa.CATALOG_TEST
        source_file = (source / test_file).read_text()
        hashes = {test_file: text_sha(source_file)}
        patch = "--- /dev/null\n+++ b/fixture-note.txt\n@@ -0,0 +1 @@\n+QA fixture\n"
        released = {**hashes, "fixture-note.txt": text_sha("QA fixture\n")}
        origin = "http://catalog.samsung-trade.dev.localhost"
        registry = Registry(root)
        profile = registry.get(service)
        image = profile["image_repository"] + "@sha256:" + "1" * 64
        artifact = {"image": image, "source_tree_sha256": sha(released)}
        release = {"protocol": QA_RELEASE_PROTOCOL, "release_id": "release-reclaim", "valid": True,
                   "artifact": artifact, "artifact_sha256": sha(artifact), "plan_sha256": "3" * 64,
                   "stage_results": {"dev": {"verified": True, "verification": [{"image": image}]}}}
        with c.store.transaction() as session:
            incident = Incident(id=iid, created_at=h.now, state="qa_queued", document={
                "service": service, "environment": "dev", "system": "samsung-trade", "reason": "synthetic", "stages": [],
                "data": {"release": release, "source_snapshot": {"files": {test_file: source_file}, "file_sha256": hashes},
                         "patch": {"diff": patch}},
            })
            session.add(incident)
            session.flush()
            job = c.enqueue(session, incident, "qa", {
                "stage": "dev", "service": service, "profile_id": profile["id"], "image": image,
                "targets": [target(service=service)],
                **{k: release[k] for k in ("release_id", "artifact", "artifact_sha256", "plan_sha256")},
            })
            job_id = job.id

        driver = catalog_browser_stub(tmp_path)
        real_run = subprocess.run
        launched = []
        catalog = {"origin": origin, "value": "키보드", "total": 1,
                   "product": {"id": "1", "name": "키보드", "price": 79000, "stock": 42, "description": "저소음 키보드"}}

        def run(argv, **kwargs):
            attempt = len(launched) + 1
            plan = json.loads(kwargs["input"])
            launched.append(Path(plan["evidenceDir"]))
            pngs = [base64.b64encode(png_bytes(f"attempt {attempt}, step {index}".encode())).decode() for index in range(9)]
            return real_run([argv[0], "--import", str(driver), *argv[1:]], **{
                **kwargs, "env": {**kwargs["env"], "RR_E_CATALOG": json.dumps(catalog), "RR_E_PNGS": json.dumps(pngs)},
            })

        monkeypatch.setattr(dev_ui_qa.subprocess, "run", run)
        executor = Executor(registry, SimpleNamespace(), SimpleNamespace(), tmp_path,
                            {"runner_role": "qa"})
        monkeypatch.setattr(executor, "released_source", lambda *_: {"root": str(source), "file_sha256": released})
        monkeypatch.setattr(executor, "dev_identity", lambda *_: {"uid": "synthetic-dev", "image": image})

        uploaded = defaultdict(list)
        receipts = []

        def post(route, body, timeout=20):
            if route.endswith("/result"):
                receipts.append(body["result"]["qa"])
                if len(receipts) == 1:
                    with c.store.read() as session:
                        assert len(list(session.scalars(select(QaArtifact)))) == 9
                    h.now += 31
                    raise OSError("synthetic lost report")
            response = h.client.post(PREFIX + route, headers=QA_HEADERS, json=body)
            assert response.status_code == 200, response.text
            if route.endswith("/artifacts"):
                uploaded[body["fencing_token"]].append((body["flow_id"], body["step_id"], body["sha256"]))
            return response.json()

        runner = Worker(SimpleNamespace(post=post), executor, tmp_path / "runner-state", "same-runner",
                        role="qa", wall_clock=lambda: h.now)
        with pytest.raises(OSError, match="synthetic lost report"):
            runner.once()
        assert runner.once() == {"ok": True, "claimed": True, "job_id": job_id,
                                 "result_ok": True, "receipt_received": True}
        assert len(launched) == 2 and launched[0] != launched[1]
        assert receipts[0]["receipt_id"] != receipts[1]["receipt_id"]
        hashes_by_attempt = []
        for attempt, (directory, receipt) in enumerate(zip(launched, receipts), 1):
            journal = [json.loads(line) for line in (directory / "steps.jsonl").read_text().splitlines()]
            [flow] = receipt["flows"]
            assert len(journal) == 9 and journal == flow["journal"]
            expected = [(flow["id"], step["id"], step["screenshot_sha256"]) for step in flow["steps"]]
            assert uploaded[attempt] == expected
            hashes_by_attempt.append({row[2] for row in expected})
        assert hashes_by_attempt[0].isdisjoint(hashes_by_attempt[1])
        with c.store.read() as session:
            assert {(row.sha256, row.status) for row in session.scalars(select(QaArtifact))} == {
                (hashed, "accepted") for hashed in hashes_by_attempt[1]}
        view = h.client.get(f"{PREFIX}/incidents/{iid}?view=stage", headers=HUMAN).json()
        assert view["state"] == "awaiting_prd_approval"
        qa = view["data"]["release"]["qa"]
        assert qa["accepted"] and qa["screenshot_capture_complete"] and qa["screenshots_kept"] == 9
        assert qa["receipt_id"] == receipts[1]["receipt_id"]
    finally:
        h.close()
