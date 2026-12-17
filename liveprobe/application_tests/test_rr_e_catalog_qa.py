"""Run the repository catalog case through both Python and JavaScript receipt handling."""
import base64
import hashlib
import json
from pathlib import Path
import subprocess

from app.application.qa_artifacts import valid_png
from application_runner import dev_ui_qa
from application_runner.executor import Executor
from application_runner.profiles import digest
from test_application_qa_artifacts import png_bytes
from test_rr_e_qa import catalog_browser_stub


def test_repository_catalog_case_keeps_its_test_id_and_every_executed_screenshot(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[2] / "services" / "catalog"
    file = dev_ui_qa.CATALOG_TEST
    hashes = {file: hashlib.sha256((source / file).read_bytes()).hexdigest()}
    origin = "http://catalog.samsung-trade.dev.localhost"
    image = "liveprobe/catalog@sha256:" + "1" * 64
    profile = {"service": "catalog", "system": "samsung-trade", "id": "unit-catalog",
               "image_repository": "liveprobe/catalog", "qa_ui_origin": origin,
               "qa_source": {"root": str(source), "file_sha256": hashes}}
    job = {"stage": "dev", "service": "catalog", "image": image, "observed_image": image,
           "artifact": {"image": image, "source_tree_sha256": digest(hashes)}, "release_id": "release",
           "artifact_sha256": "2" * 64, "plan_sha256": "3" * 64}
    browser_stub = catalog_browser_stub(tmp_path)
    real_run = subprocess.run
    catalog = {"origin": origin, "value": "키보드", "total": 1,
               "product": {"id": "1", "name": "키보드", "price": 79000, "stock": 42, "description": "저소음 키보드"}}
    pngs = [base64.b64encode(png_bytes(f"catalog frame {i}".encode())).decode() for i in range(9)]

    def run(argv, **kwargs):
        return real_run([argv[0], "--import", str(browser_stub), *argv[1:]], **{
            **kwargs, "env": {**kwargs["env"], "RR_E_CATALOG": json.dumps(catalog), "RR_E_PNGS": json.dumps(pngs)},
        })

    monkeypatch.setattr(dev_ui_qa.subprocess, "run", run)
    result = dev_ui_qa.run_dev_ui_qa(job=job, profile=profile, evidence_dir=tmp_path)
    assert result["ok"], result["error"]
    qa = result["qa"]
    [flow] = qa["flows"]
    assert flow["id"] == qa["developer_tests"][0]["test_id"] == "test_search_detail_and_prices"
    assert len(flow["steps"]) == len(flow["journal"]) == len(pngs)
    images = Executor.qa_screenshots(result["_capture_dir"], qa)
    assert qa["screenshot_journal_matched"] is True
    assert [image["step_id"] for image in images] == [step["id"] for step in flow["steps"]]
    assert [image["sha256"] for image in images] == [step["screenshot_sha256"] for step in flow["steps"]]
    assert all(valid_png(Path(image["path"]).read_bytes()) for image in images)
