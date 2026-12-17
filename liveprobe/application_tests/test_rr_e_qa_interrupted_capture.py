"""Exercise attempt isolation and partial browser receipts through the runner and stage API."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from app.application.safety import sha, text_sha
from app.application.storage import Incident
from app.environments import QA_RELEASE_PROTOCOL
from application_runner import dev_ui_qa
from application_runner.executor import Executor
from application_runner.profiles import Registry
from application_runner.worker import Worker
from test_application_qa_artifacts import QA, QA_HEADERS, png_bytes
from test_core_support import HUMAN, PREFIX, Harness, target
from test_rr_e_qa import catalog_browser_stub


ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "http://catalog.samsung-trade.dev.localhost"


@pytest.fixture
def browser_job(tmp_path, monkeypatch):
    h = Harness()
    try:
        Path(h.settings.machine_identity_file).write_text(json.dumps({"principals": [{
            "subject": QA["subject"], "token": "synthetic-qa-artifact-runner", "scopes": ["runner", "runner:qa"],
        }]}))
        service = "catalog"
        registry = Registry(ROOT)
        profile = registry.get(service)
        source = ROOT / "services" / service
        file = dev_ui_qa.CATALOG_TEST
        source_file = (source / file).read_text()
        hashes = {file: text_sha(source_file)}
        patch = "--- /dev/null\n+++ b/capture-fixture.txt\n@@ -0,0 +1 @@\n+fixture\n"
        released = {**hashes, "capture-fixture.txt": text_sha("fixture\n")}
        image = profile["image_repository"] + "@sha256:" + "1" * 64
        artifact = {"image": image, "source_tree_sha256": sha(released)}
        release = {"protocol": QA_RELEASE_PROTOCOL, "release_id": "capture-release", "valid": True,
                   "artifact": artifact, "artifact_sha256": sha(artifact), "plan_sha256": "3" * 64,
                   "stage_results": {"dev": {"verified": True, "verification": [{"image": image}]}}}
        c = h.app.state.control
        iid = "qa-capture-incident"
        with c.store.transaction() as session:
            incident = Incident(id=iid, created_at=h.now, state="qa_queued", document={
                "service": service, "environment": "dev", "system": "samsung-trade", "reason": "synthetic", "stages": [],
                "data": {"release": release, "source_snapshot": {"files": {file: source_file}, "file_sha256": hashes},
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
        executor = Executor(registry, SimpleNamespace(), SimpleNamespace(), tmp_path, {"runner_role": "qa"})
        monkeypatch.setattr(executor, "released_source", lambda *_: {"root": str(source), "file_sha256": released})
        monkeypatch.setattr(executor, "dev_identity", lambda *_: {"uid": "synthetic-dev", "image": image})
        reports = []

        def post(route, body, timeout=20):
            if route.endswith("/result"):
                reports.append(body["result"])
                if fixture.lose_report and len(reports) == 1:
                    h.now += 31
                    raise OSError("synthetic lost report")
            response = h.client.post(PREFIX + route, headers=QA_HEADERS, json=body)
            assert response.status_code == 200, response.text
            return response.json()

        runner = Worker(SimpleNamespace(post=post), executor, tmp_path / "worker", "capture-runner",
                        role="qa", wall_clock=lambda: h.now)
        fixture = SimpleNamespace(h=h, iid=iid, job_id=job_id, runner=runner, reports=reports, lose_report=False)
        yield fixture
    finally:
        h.close()


def run_browser(run, argv, kwargs, driver, pictures, *, timeout=10):
    catalog = {"origin": ORIGIN, "value": "키보드", "total": 1,
               "product": {"id": "1", "name": "키보드", "price": 79000, "stock": 42, "description": "저소음 키보드"}}
    return run([argv[0], "--import", str(driver), *argv[1:]], **{
        **kwargs, "timeout": timeout, "env": {**kwargs["env"], "RR_E_CATALOG": json.dumps(catalog),
            "RR_E_PNGS": json.dumps([base64.b64encode(png).decode() for png in pictures])},
    })


def stage(fixture):
    response = fixture.h.client.get(f"{PREFIX}/incidents/{fixture.iid}?view=stage", headers=HUMAN)
    assert response.status_code == 200
    return response.json()


def test_late_write_from_previous_fence_cannot_replace_the_current_qa_capture(browser_job, tmp_path, monkeypatch):
    fixture = browser_job
    fixture.lose_report = True
    driver = catalog_browser_stub(tmp_path)
    real_run = subprocess.run
    launched = []
    expected = []

    def run(argv, **kwargs):
        directory = Path(json.loads(kwargs["input"])["evidenceDir"])
        launched.append(directory)
        pictures = [png_bytes(f"fence {len(launched)}, step {i}".encode()) for i in range(9)]
        expected.append([hashlib.sha256(png).hexdigest() for png in pictures])
        result = run_browser(real_run, argv, kwargs, driver, pictures)
        if len(launched) == 2:
            # The previous browser finishes writing after the new browser has created all of its captures.
            late = launched[0] / "flow-0-independent_read.png"
            late.write_bytes(png_bytes(b"late capture from the lost lease"))
            late_mtime = launched[1].stat().st_mtime + 10
            os.utime(launched[0], (late_mtime, late_mtime))
        return result

    monkeypatch.setattr(dev_ui_qa.subprocess, "run", run)
    with pytest.raises(OSError, match="lost report"):
        fixture.runner.once()
    assert fixture.runner.once()["result_ok"]
    assert [directory.parent.name for directory in launched] == ["1", "2"]
    assert all(directory.parent.parent.name == fixture.job_id for directory in launched)
    assert launched[0].stat().st_mtime_ns > launched[1].stat().st_mtime_ns
    doc = stage(fixture)
    assert doc["state"] == "awaiting_prd_approval"
    receipt = doc["data"]["release"]["qa"]
    assert receipt["accepted"] and receipt["screenshot_capture_complete"]
    assert [step["screenshot_sha256"] for step in receipt["steps"]] == expected[1]
    assert receipt["screenshot_steps_kept"] == [step["id"] for step in receipt["steps"]]
    for hashed in expected[1]:
        response = fixture.h.client.get(f"{PREFIX}/incidents/{fixture.iid}/qa-artifacts/{hashed}", headers=HUMAN)
        assert response.status_code == 200 and hashlib.sha256(response.content).hexdigest() == hashed
    old = fixture.h.client.get(f"{PREFIX}/incidents/{fixture.iid}/qa-artifacts/{expected[0][0]}", headers=HUMAN)
    assert old.status_code == 404


@pytest.mark.parametrize("mode", ["timeout", "malformed-output"])
def test_failed_browser_keeps_executed_steps_and_partial_images_on_stage_card(browser_job, tmp_path, monkeypatch, mode):
    fixture = browser_job
    driver = catalog_browser_stub(tmp_path)
    # The actual JavaScript driver captures open, journals input, then its browser process loses the response.
    driver.write_text(driver.read_text().replace("screenshot: async () => Buffer.from(pictures[screenshotCount++], 'base64'),",
        """screenshot: async () => {
          if (screenshotCount++ === 0) return Buffer.from(pictures[0], 'base64');
          if (process.env.RR_E_EXIT_ON_CAPTURE === '1') {
            process.stdout.write('{', () => process.exit(0));
          }
          await new Promise(resolve => setTimeout(resolve, 60_000));
        },"""))
    real_run = subprocess.run
    picture = png_bytes(b"completed first step")
    hashed = hashlib.sha256(picture).hexdigest()
    launched = []
    if mode == "malformed-output":
        # The runner supplies an allowlisted environment. The test browser selects its synthetic behavior at import.
        driver.write_text(driver.read_text().replace("process.env.RR_E_EXIT_ON_CAPTURE === '1'", "true"))

    def run(argv, **kwargs):
        directory = Path(json.loads(kwargs["input"])["evidenceDir"])
        launched.append(directory)
        result = run_browser(real_run, argv, kwargs, driver, [picture], timeout=3)
        assert result.returncode == 0 and result.stdout == "{"
        return result

    with monkeypatch.context() as patch:
        patch.setattr(dev_ui_qa.subprocess, "run", run)
        assert not fixture.runner.once()["result_ok"]
    directory, = launched
    journal = [json.loads(line) for line in (directory / "steps.jsonl").read_text().splitlines()]
    assert [row["step_id"] for row in journal] == ["open", "input"]
    assert (directory / "flow-0-open.png").read_bytes() == picture
    assert not (directory / "flow-0-input.png").exists()

    doc = stage(fixture)
    assert doc["state"] == "qa_failed"
    receipt = doc["data"]["release"]["qa"]
    assert receipt["accepted"] and receipt["outcome"] == "unverifiable" and receipt["reason"] == "qa_browser_run_failed"
    [flow] = receipt["flows"]
    assert flow["journal"] == journal
    assert [step["id"] for step in receipt["steps"]] == [f"{flow['id']}/open", f"{flow['id']}/input"]
    assert receipt["steps"][0]["screenshot_sha256"] == hashed
    assert "screenshot_sha256" not in receipt["steps"][1]
    assert receipt["screenshot_steps_kept"] == [f"{flow['id']}/open"]
    assert receipt["screenshot_capture_complete"] is False
    image = f"{PREFIX}/incidents/{fixture.iid}/qa-artifacts/{hashed}"
    response = fixture.h.client.get(image, headers=HUMAN)
    assert response.status_code == 200 and response.content == picture
    card_input = tmp_path / "interrupted-stage.json"
    card_input.write_text(json.dumps({"doc": doc, "image": image}))
    card = real_run(["node", str(ROOT / "dashboard/tests/rr-e-interrupted-qa.test.ts"), str(card_input)],
                    capture_output=True, text=True, cwd=ROOT, timeout=15)
    assert card.returncode == 0, card.stdout + card.stderr
