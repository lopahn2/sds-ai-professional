"""Keep journal-bound browser evidence when a Kubernetes read fails after QA."""
import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from application_runner import dev_ui_qa
from application_runner.deploy import KubeTransport
from application_runner.executor import Executor
from test_application_qa_artifacts import png_bytes
from test_core_support import HUMAN, PREFIX, target
from test_rr_e_qa import catalog_browser_stub
from test_rr_e_qa_interrupted_capture import ROOT, browser_job, run_browser, stage
from test_runner_fencing import KubeHTTP


@pytest.mark.parametrize("capture", ["complete", "interrupted"])
def test_failed_post_browser_kubernetes_lookup_keeps_stage_journal_and_images(browser_job, tmp_path, monkeypatch, capture):
    fixture = browser_job
    executor = fixture.runner.executor
    driver = catalog_browser_stub(tmp_path)
    picture_count = 9 if capture == "complete" else 1
    if capture == "interrupted":
        driver.write_text(driver.read_text().replace("screenshot: async () => Buffer.from(pictures[screenshotCount++], 'base64'),",
            """screenshot: async () => {
              if (screenshotCount++ === 0) return Buffer.from(pictures[0], 'base64');
              process.stdout.write('{', () => process.exit(0));
              await new Promise(() => {});
            },"""))
    pictures = [png_bytes(f"browser step {i}".encode()) for i in range(picture_count)]
    real_run = subprocess.run
    launched = []
    browser_finished = False

    class PostBrowserReadFailure(KubeHTTP):
        def call_api(self, path, method, **kwargs):
            if browser_finished and path.endswith("/pods"):
                raise OSError("synthetic Kubernetes read failure after capture")
            result = super().call_api(path, method, **kwargs)
            if path.endswith("/replicasets"):
                result["items"][0]["metadata"]["ownerReferences"][0]["uid"] = self.doc["metadata"]["uid"]
            return result

    api = PostBrowserReadFailure(executor.registry)
    # Fail specifically on the Pod lookup after the browser writes its files.
    api.doc["metadata"].update(namespace="dev", name="catalog", uid=target(service="catalog")["uid"])
    api.new = executor.registry.get("catalog")["image_repository"] + "@sha256:" + "1" * 64
    api.doc["spec"]["template"]["spec"]["containers"][0]["image"] = api.new
    executor.kube = KubeTransport(api)
    monkeypatch.setattr(executor, "dev_identity", Executor.dev_identity.__get__(executor))

    def run(argv, **kwargs):
        nonlocal browser_finished
        directory = Path(json.loads(kwargs["input"])["evidenceDir"])
        launched.append(directory)
        child = run_browser(real_run, argv, kwargs, driver, pictures)
        assert child.returncode == 0 and (directory / "steps.jsonl").is_file()
        browser_finished = True
        return child

    with monkeypatch.context() as patch:
        patch.setattr(dev_ui_qa.subprocess, "run", run)
        assert not fixture.runner.once()["result_ok"]

    [directory] = launched
    journal = [json.loads(line) for line in (directory / "steps.jsonl").read_text().splitlines()]
    doc = stage(fixture)
    assert doc["state"] == "qa_failed"
    receipt = doc["data"]["release"]["qa"]
    assert receipt["accepted"] and receipt["outcome"] == "unverifiable"
    assert receipt["reason"] == fixture.reports[0]["error"] == "dev_deployment_observation_failed"
    if capture == "interrupted":
        assert receipt["browser_reason"] == "qa_browser_run_failed"
        assert len(journal) == 2
    [flow] = receipt["flows"]
    assert flow["journal"] == journal
    assert receipt["screenshot_capture_complete"] is (capture == "complete")
    step_ids = [f"{entry['flow_id']}/{entry['step_id']}" for entry in journal]
    assert [step["id"] for step in receipt["steps"]] == step_ids
    assert receipt["screenshot_steps_kept"] == step_ids[:picture_count]
    images = []
    for step, picture in zip(receipt["steps"], pictures, strict=capture == "complete"):
        hashed = hashlib.sha256(picture).hexdigest()
        assert step["screenshot_sha256"] == hashed
        path = f"{PREFIX}/incidents/{fixture.iid}/qa-artifacts/{hashed}"
        image = fixture.h.client.get(path, headers=HUMAN)
        assert image.status_code == 200 and image.content == picture
        images.append(path)
    payload = tmp_path / "post-browser-stage.json"
    payload.write_text(json.dumps({"doc": doc, "images": images, "stepCount": len(journal)}))
    result = real_run(["node", str(ROOT / "dashboard/tests/rr-e-post-browser-qa.test.ts"), str(payload)],
                      capture_output=True, text=True, cwd=ROOT, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
