"""Python browser process errors survive into the runner's QA receipt."""
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from application_runner import dev_ui_qa
from application_runner.profiles import digest


@pytest.mark.parametrize(("mode", "code"), [
    ("missing", "qa_browser_not_installed"),
    ("timeout", "qa_browser_run_failed"),
    ("exit", "qa_browser_run_failed"),
    ("broken-json", "qa_browser_run_failed"),
    ("wrong-type", "qa_browser_run_failed"),
    ("broken-flow", "qa_browser_run_failed"),
])
def test_browser_process_error_is_recorded_in_the_qa_receipt(tmp_path, monkeypatch, mode, code):
    source = Path(__file__).resolve().parents[2] / "services" / "catalog" / dev_ui_qa.CATALOG_TEST
    monkeypatch.setattr(dev_ui_qa, "_pinned_test", lambda *_: (source.read_text(), "a" * 64))

    def run(args, **kwargs):
        assert args[0] == "node" and kwargs["timeout"] == 80
        plan = json.loads(kwargs["input"])
        if mode == "missing":
            raise FileNotFoundError
        if mode == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if mode == "exit":
            return SimpleNamespace(returncode=1, stdout="")
        stdout = {
            "broken-json": "{",
            "wrong-type": "[]",
            "broken-flow": json.dumps({"outcome": "passed", "steps": [], "flows": [
                {"id": plan["flows"][0]["test_id"], "steps": None}]}),
        }[mode]
        return SimpleNamespace(returncode=0, stdout=stdout)

    monkeypatch.setattr(dev_ui_qa.subprocess, "run", run)
    image = "liveprobe/catalog@sha256:" + "1" * 64
    profile = {"service": "catalog", "system": "samsung-trade", "id": "unit-catalog",
               "image_repository": "liveprobe/catalog"}
    job = {"stage": "dev", "service": "catalog", "image": image, "observed_image": image,
           "artifact": {"image": image}, "release_id": "release", "artifact_sha256": "2" * 64,
           "plan_sha256": "3" * 64}
    result = dev_ui_qa.run_dev_ui_qa(job=job, profile=profile, evidence_dir=tmp_path)
    assert result["ok"] is False and result["error"] == code
    receipt = result["qa"]
    assert receipt["outcome"] == "unverifiable" and receipt["reason"] == code
    assert receipt["steps"][0]["status"] == "not_run"
    assert receipt["receipt_id"] == digest({key: value for key, value in receipt.items() if key != "receipt_id"})
