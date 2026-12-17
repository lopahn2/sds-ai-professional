"""Package E QA artifacts and release integration."""
import base64
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

from app.application.contracts import Claim, Report
from app.application.qa_artifacts import valid_png
from app.application.storage import Job, QaArtifact
from app.environments import QA_RELEASE_PROTOCOL
from application_runner.dev_ui_qa import _result
from application_runner.executor import Executor
from application_runner.worker import Worker
from test_application_qa_artifacts import QA, QA_HEADERS, png, png_bytes, qa_job
from test_core_analysis import SyntheticTransport
from test_core_support import Harness, HUMAN, NEW_IMAGE, PREFIX, target
import test_core_release

ROOT = Path(__file__).resolve().parents[2]


def test_cancelled_and_expired_attempts_purge_pending_pngs(qa_job):
    import pytest
    from fastapi import HTTPException
    from app.application.qa_artifacts import upload
    from test_application_qa_artifacts import body

    f = qa_job
    hashed, encoded = png(b"expired")
    upload(f.c, f.job["id"], body(f.job, hashed, encoded), QA)
    f.h.now = f.job["lease_expires_at"] + 1
    job = f.c.claim(Claim(worker_id="qa-worker", capabilities=["qa"]), QA)["job"]
    with f.c.store.read() as session:
        assert session.get(QaArtifact, (f.job["id"], hashed)) is None

    assert job["fencing_token"] > f.job["fencing_token"]
    with pytest.raises(HTTPException) as exc:
        upload(f.c, f.job["id"], body(f.job, hashed, encoded), QA)
    assert exc.value.status_code == 409
    upload(f.c, job["id"], body(job, hashed, encoded), QA)
    f.c.invalidate_release(f.iid, "artifact_rebuilt")
    with f.c.store.read() as session:
        assert session.get(Job, job["id"]).status == "cancelled"
        assert session.get(QaArtifact, (job["id"], hashed)) is None


def test_standalone_release_defaults_to_v3_and_queues_browser_qa():
    harness = Harness(SyntheticTransport())
    try:
        flow = test_core_release.CoreReleaseTests()
        flow.h = harness
        c = harness.app.state.control
        assert not harness.settings.qa_required and not harness.settings.unified_mode
        incident, job, result = flow.built(legacy=False)
        assert harness.report(job, result).status_code == 200
        assert flow.release(incident)["protocol"] == QA_RELEASE_PROTOCOL
        cluster = {"subject": "cluster", "runner_role": "cluster"}

        def claim(kind):
            return c.claim(Claim(worker_id="rr-e", capabilities=[kind]), cluster)["job"]

        def report(job, result):
            c.report(job["id"], Report(lease_token=job["lease_token"], fencing_token=job["fencing_token"],
                                      result=result), cluster)

        def collect(stage):
            job = claim("collect")
            assert job["payload"]["environment"] == stage
            result = harness.collect()
            result["target"] = target(stage)
            for row in result["evidence"] + result["logs"]:
                row["environment"] = stage
            report(job, result)

        collect("dev")
        deploy = claim("deploy")
        observed = [dict(t, image=NEW_IMAGE, resource_version="11") for t in deploy["payload"]["targets"]]
        report(deploy, {"ok": True, "write_outcome": "written", "targets": observed})
        verify = claim("verify")
        report(verify, {"ok": True, "write_outcome": "not_written", "targets": observed, "verification": [
            {"environment": "dev", "service": "order", "image": NEW_IMAGE,
             "business": {"ok": True, "profile_id": "order", "body_sha256": "a"*64, "status_code": 200}}]})
        collect("prd")
        qa = c.claim(Claim(worker_id="rr-e", capabilities=["qa"]), QA)["job"]
        assert qa["incident_id"] == incident and qa["payload"]["release_id"] == flow.release(incident)["release_id"]
        assert harness.detail(incident)["state"] == "qa_queued"
    finally:
        harness.close()


def catalog_browser_stub(path):
    """Provide synthetic browser observations to the genuine browser script without sockets."""
    mock = path / "chromium-stub.mjs"
    mock.write_text("""
import { registerHooks } from 'node:module';
let flowCount = 0, screenshotCount = 0;
const pictures = JSON.parse(process.env.RR_E_PNGS);
const {origin, product, value, total, failSecond} = JSON.parse(process.env.RR_E_CATALOG);
const visible = product.name+' '+product.description+' 재고 '+product.stock+'개 '+product.price.toLocaleString('ko-KR')+'원';
globalThis.fetch = async () => new Response(JSON.stringify({product}));
const browser = {close:async () => {}, newContext:async () => {
  const flow = flowCount++;
  let input = '';
  const locator = (selector) => ({
    waitFor: async () => {}, count: async () => flow && failSecond ? 0 : total,
    first: () => locator(selector), getByRole: () => locator(selector), click: async () => {},
    fill: async (value) => { input = value; }, inputValue: async () => input,
    innerText: async () => selector === '#stat-one' ? total+'개' : visible,
  });
  const page = {
    goto: async () => ({ok: () => true}), locator, setDefaultTimeout: () => {},
    screenshot: async () => Buffer.from(pictures[screenshotCount++], 'base64'),
    waitForResponse: async (predicate) => {
      for (const path of ['/api/products?q='+encodeURIComponent(value), '/api/products/'+product.id]) {
        const response = {url: () => origin + path, status: () => 200,
          json: async () => path.includes('?') ? {products:[product],total} : {product},
          request: () => ({method: () => 'GET', headers: () => ({'x-liveprobe-qa-control':'1'})})};
        if (predicate(response)) return response;
      }
      throw new Error('unexpected synthetic request');
    },
  };
  return {addInitScript:async () => {}, routeWebSocket:async () => {}, route:async () => {},
    newPage:async () => page, close:async () => {}};
}};
globalThis.__rrBrowser = browser;
registerHooks({resolve(specifier, context, next) {
  if (specifier === 'playwright') return {url:'data:text/javascript,export const chromium={launch:async()=>globalThis.__rrBrowser}',shortCircuit:true};
  return next(specifier, context);
}});
""")
    return mock


def synthetic_capture(path):
    import os

    mock = catalog_browser_stub(path)
    plan = {"service": "catalog", "origin": "http://catalog.test", "evidenceDir": str(path),
            "flows": [{"test_id": name, "value": "a", "status": 200, "id": "1", "total": 1, "price": 100,
                       "stock": 4, "description": "Description"} for name in ("first", "second")]}
    pictures = [base64.b64encode(png_bytes(str(i).encode())).decode() for i in range(14)]
    catalog = {"origin": plan["origin"], "value": "a", "total": 1, "failSecond": True,
               "product": {"id": "1", "name": "Product", "price": 100, "stock": 4, "description": "Description"}}
    result = subprocess.run(["node", "--import", str(mock), str(ROOT/"liveprobe/application_runner/dev_ui_qa.mjs")],
                            input=json.dumps(plan), capture_output=True, text=True, check=True,
                            env={**os.environ, "RR_E_PNGS": json.dumps(pictures),
                                 "RR_E_CATALOG": json.dumps(catalog)}, timeout=10)
    return json.loads(result.stdout)


def test_two_flows_keep_every_executed_step_through_receipt_upload_server_and_card(qa_job, tmp_path):
    fixture = qa_job
    root = tmp_path / "qa"
    run = root / "dev-qa-test"
    run.mkdir(parents=True)
    captured = synthetic_capture(run)
    assert captured["outcome"] == "failed"
    journal = [json.loads(line) for line in (run/"steps.jsonl").read_text().splitlines()]
    assert len(journal) == 14 and journal[-1] == {"flow_id": "second", "step_id": "search_dom", "outcome": "failed"}
    with fixture.c.store.transaction() as session:
        incident = fixture.c.get(session, fixture.iid)
        release = deepcopy(incident.document["data"]["release"])
        release["stage_results"]["dev"]["verification"] = [{"image": NEW_IMAGE}]
        fixture.c.data(incident, "release", release)
    contract = {"input": {"value": "a"}, "expectations": [], "independent_read": {"service": "catalog"},
                "request": {"status": 200}, "source_tests": [{"test_id": "synthetic"}]}
    receipt = _result({**captured, "protocol": "qa-browser/v1", "release_id": release["release_id"],
        "artifact_sha256": release["artifact_sha256"], "plan_sha256": release["plan_sha256"], "image": NEW_IMAGE,
        "observed_image": NEW_IMAGE, "ui_url": "http://order.samsung-trade.dev.localhost/",
        "qa_plan": {"flows": [{**contract, "id": flow["id"]} for flow in captured["flows"]]} })
    images = Executor.qa_screenshots(run, receipt["qa"])
    assert receipt["qa"]["screenshot_journal_matched"] is True
    expected_ids = [f'{row["flow_id"]}/{row["step_id"]}' for row in journal]
    assert [f'{row["flow_id"]}/{row["step_id"]}' for row in images] == expected_ids

    uploaded = []

    def post(route, body, timeout):
        assert route == f'/runner/jobs/{fixture.job["id"]}/artifacts'
        response = fixture.h.client.post(PREFIX + route, headers=QA_HEADERS, json=body)
        assert response.status_code == 200, response.text
        uploaded.append(body["sha256"])
        return response.json()

    job = fixture.job
    auth = {k: job[k] for k in ("lease_token", "fencing_token")}
    assert Worker.upload_artifacts(SimpleNamespace(api=SimpleNamespace(post=post)), job, auth, images) == set(uploaded)
    assert uploaded == [item["sha256"] for item in images]
    fixture.c.report(job["id"], Report(**auth, result=receipt), QA)
    view = fixture.h.client.get(PREFIX + f'/incidents/{fixture.iid}?view=stage', headers=HUMAN).json()
    qa = view["data"]["release"]["qa"]
    assert qa["accepted"] and qa["outcome"] == "failed" and qa["screenshot_capture_complete"], qa.get("rejection_code")
    assert qa["screenshot_steps_kept"] == expected_ids
    assert [s["id"] for s in qa["steps"] if s.get("screenshot_sha256")] == expected_ids

    from dataclasses import replace
    from app import local_operator
    from test_loopback_operator import credentials, signed

    read_key, operator_key = credentials(tmp_path)
    fixture.h.app.state.settings = replace(fixture.h.settings, identity_file=None, local_read_key_file=str(read_key),
                                           local_operator_key_file=str(operator_key))
    nonce = local_operator.new_token(b"w"*64)
    paths, pngs = [], []
    for hashed in uploaded:
        path = PREFIX + f'/incidents/{fixture.iid}/qa-artifacts/{hashed}'
        headers = signed("GET", path, nonce, "testserver")
        image = fixture.h.client.get(path, headers=headers)
        assert image.status_code == 200 and hashlib.sha256(image.content).hexdigest() == hashed
        assert valid_png(image.content) and image.content[-8:-4] == b"IEND"
        paths.append(path)
        pngs.append(base64.b64encode(image.content).decode())
    card_fixture = tmp_path / "dashboard-qa.json"
    card_fixture.write_text(json.dumps({"doc": view, "paths": paths, "pngs": pngs}))
    result = subprocess.run(["node", str(ROOT / "dashboard/tests/rr-e-stage-render.test.ts"), str(card_fixture)],
                            capture_output=True, text=True, cwd=ROOT, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_qa_result_keeps_failed_and_passed_retry_receipts_and_artifacts(qa_job):
    from app.application.qa_artifacts import upload
    from app.application.safety import sha, text_sha
    from test_application_qa_artifacts import body

    fixture = qa_job
    c = fixture.c
    test_file = c.catalog.profiles["order"]["test_root"] + "/SyntheticTest.java"
    file_text = "// no external dependencies"
    files = {test_file: file_text}
    hashes = {test_file: text_sha(file_text)}
    patch = "--- /dev/null\n+++ b/fixture-note.txt\n@@ -0,0 +1 @@\n+verification fixture\n"
    built_hashes = {**hashes, "fixture-note.txt": text_sha("verification fixture\n")}
    with c.store.transaction() as session:
        incident = c.get(session, fixture.iid)
        release = deepcopy(incident.document["data"]["release"])
        release["stage_results"]["dev"]["verification"] = [{"image": NEW_IMAGE}]
        release["artifact"]["source_tree_sha256"] = sha(built_hashes)
        release["artifact_sha256"] = sha(release["artifact"])
        c.data(incident, "release", release)
        c.data(incident, "source_snapshot", {"files": files, "file_sha256": hashes})
        c.data(incident, "patch", {"diff": patch})
    results = {}
    job = fixture.job
    for outcome in ("failed", "passed"):
        hashed, encoded = png(outcome.encode())
        upload(c, job["id"], body(job, hashed, encoded), QA)
        step = {"id": "dom", "status": outcome, "screenshot_sha256": hashed}
        raw = {key: release[key] for key in ("release_id", "artifact_sha256", "plan_sha256")}
        raw.update(protocol="qa-browser/v1", outcome=outcome, observed_at=fixture.h.now,
                   ui_url="http://order.samsung-trade.dev.localhost/", image=NEW_IMAGE, observed_image=NEW_IMAGE,
                   developer_tests=[{"file": test_file, "file_sha256": hashes[test_file], "test_id": "synthetic"}],
                   steps=[{**step, "id": "flow/dom"}], screenshot_journal_matched=True)
        raw["flows"] = [{"id": "flow", "outcome": outcome, "screenshot_sha256": hashed, "steps": [step],
            "journal": [{"flow_id": "flow", "step_id": "dom", "outcome": outcome}],
            "network": {"method": "GET", "status": 200, "body_sha256": "1"*64},
            "dom": {"text_sha256": "2"*64}, "independent_read": {"matched": True, "body_sha256": "3"*64}}]
        raw["receipt_id"] = sha(raw)
        results[outcome] = raw["receipt_id"], hashed
        auth = {k: job[k] for k in ("lease_token", "fencing_token")}
        c.report(job["id"], Report(**auth, result={"ok": outcome == "passed", "write_outcome": "not_written", "qa": raw}), QA)
        if outcome == "failed":
            with c.store.transaction() as session:
                incident = c.get(session, fixture.iid)
                assert incident.state == "qa_failed"
                c.queue_qa(session, incident)
            job = c.claim(Claim(worker_id="qa-worker", capabilities=["qa"]), QA)["job"]
    view = fixture.h.client.get(PREFIX + f'/incidents/{fixture.iid}?view=stage', headers=HUMAN).json()
    attempts = view["data"]["qa_history"]
    assert [row["receipt_id"] for row in attempts] == [row[0] for row in results.values()]
    assert all(row["accepted"] and row["screenshot_steps_kept"] == ["flow/dom"] for row in attempts), [row.get("rejection_code") for row in attempts]
    assert attempts[-1] == view["data"]["release"]["qa"]
    for _, hashed in results.values():
        image = fixture.h.client.get(PREFIX + f'/incidents/{fixture.iid}/qa-artifacts/{hashed}', headers=HUMAN)
        assert image.status_code == 200 and valid_png(image.content)
