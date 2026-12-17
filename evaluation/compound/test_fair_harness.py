"""Offline acceptance checks for the fair compound harness."""

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import plistlib
import signal
import subprocess
from subprocess import TimeoutExpired
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from liveprobe.app.redact import redact_log_record
from scripts.redaction_probe_fixtures import (
    CASES, CONTROLS, DIGEST_CONTROLS, LONG_LINE_BYTES, MATERIAL_CASES, ORDINARY_LOGS,
    SPLIT_PEM_FRAGMENTS, SPLIT_PEM_MASKED_RECORDS, SPLIT_PEM_RECORDS,
)

from . import (admission, artifacts, bench_d, builtin_cases, common_grader, copytest, eval_settings_profile, extract, fair_run,
               fixture_runtime, liveprobe_arm, operator_policy, preflight, product_snapshot, receipts, series)
from .copy_namespace import COPY_NAMESPACE, COPY_SYSTEM
from .fixture import d_traffic
from .product_cli import Product
from .resolution_submission import resolution_submission
from .scenario_registry import RUN_LABEL, Registry, Scenario, label_objects, load_registry


class Clock:
    now = 10_000

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("label,record,fragment", [
    (label, record, fragment) for label, record, fragments in CASES for fragment in fragments
], ids=[f"{label}-{index}" for label, _, fragments in CASES for index, _ in enumerate(fragments)])
def test_shared_log_redaction_probes(label, record, fragment):
    filtered = redact_log_record(record)
    assert fragment not in filtered, label
    assert "[REDACTED" in filtered


def test_log_json_reserializes_duplicate_members_before_retaining():
    record = r'{"outer":{"message":"password=synthetic-duplicate","\u006dessage":"request complete"}}'
    filtered = redact_log_record(record)
    assert json.loads(filtered) == {"outer": {"message": "request complete"}}
    assert "synthetic-duplicate" not in filtered


def test_shared_log_redaction_positive_controls():
    assert redact_log_record(CONTROLS[0]) == CONTROLS[0]
    assert redact_log_record(CONTROLS[1]) == CONTROLS[1]
    assert redact_log_record(CONTROLS[2]) == CONTROLS[2]
    assert len(next(record for label, record, _ in CASES if label == "pem_long_line_body").encode()) == LONG_LINE_BYTES


@pytest.mark.parametrize("label,record", ORDINARY_LOGS + DIGEST_CONTROLS,
                         ids=[label for label, _ in ORDINARY_LOGS + DIGEST_CONTROLS])
def test_shared_ordinary_log_records_are_retained(label, record):
    assert redact_log_record(record) == record, label


@pytest.mark.parametrize("record,expected", MATERIAL_CASES)
def test_shared_log_redaction_key_material_threshold(record, expected):
    assert redact_log_record(record) == expected


def test_collect_run_redacts_shared_probes_in_raw_artifacts(tmp_path):
    records = [record for _, record, _ in CASES] + list(CONTROLS)
    logs = "\n".join(records)
    events = [{"involvedObject": {"uid": "fixture-pod-uid"}, "message": record}
              for record in records]

    def kube(*args, **kwargs):
        if "logs" in args:
            return logs if "--previous" not in args else ""
        assert "events" in args
        return json.dumps({"items": events})

    context = SimpleNamespace(
        run_id="fixture-run", namespace="fixture-namespace", evidence_floor=0,
        baseline=SimpleNamespace(created={}), writes=SimpleNamespace(created={}), kube=kube,
        resource_list=lambda kind, selector: ([{"metadata": {"uid": "fixture-pod-uid", "name": "fixture-pod"}}]
                                              if kind == "pods" else []),
    )
    fair_run.collect_run(context, tmp_path)
    log = (tmp_path / "pod-fixture-pod.log").read_text()
    events_text = (tmp_path / "events.json").read_text()
    leaks = [(label, fragment, surface) for label, _, fragments in CASES for fragment in fragments
             for surface, raw in (("pod log", log), ("events", events_text)) if fragment in raw]
    assert not leaks
    assert CONTROLS[0] in log
    assert CONTROLS[2] in log
    assert json.loads(CONTROLS[1]) in [json.loads(line) for line in log.splitlines() if line.startswith("{")]
    messages = [event["message"] for event in json.loads(events_text)]
    assert CONTROLS[0] in messages
    assert CONTROLS[2] in messages
    assert json.loads(CONTROLS[1]) in [json.loads(message) for message in messages if message.startswith("{")]


def test_collect_run_retains_ordinary_corpus_in_raw_artifacts(tmp_path):
    records = [record for _, record in ORDINARY_LOGS + DIGEST_CONTROLS]
    events = [{"involvedObject": {"uid": "fixture-pod-uid"}, "message": record} for record in records]

    def kube(*args, **kwargs):
        if "logs" in args:
            return "\n".join(records) if "--previous" not in args else ""
        assert "events" in args
        return json.dumps({"items": events})

    context = SimpleNamespace(
        run_id="fixture-run", namespace="fixture-namespace", evidence_floor=0,
        baseline=SimpleNamespace(created={}), writes=SimpleNamespace(created={}), kube=kube,
        resource_list=lambda kind, selector: ([{"metadata": {"uid": "fixture-pod-uid", "name": "fixture-pod"}}]
                                              if kind == "pods" else []),
    )
    fair_run.collect_run(context, tmp_path)
    # The collector joins the empty previous log and current log with a newline.
    assert (tmp_path / "pod-fixture-pod.log").read_text() == "\n" + "\n".join(records)
    assert [event["message"] for event in json.loads((tmp_path / "events.json").read_text())] == records


def test_collect_run_masks_split_pem_material_in_raw_artifacts(tmp_path):
    begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
    credential = "WARN password=fixture-collector-secret retained"
    records = [begin, *SPLIT_PEM_RECORDS, end, credential,
               *(record for _, record in DIGEST_CONTROLS)]
    expected = [*SPLIT_PEM_MASKED_RECORDS, "WARN password=[REDACTED] retained",
                *(record for _, record in DIGEST_CONTROLS)]
    assert redact_log_record("\n".join(records)) == "\n".join(expected)
    events = [{"involvedObject": {"uid": "fixture-pod-uid"}, "message": record}
              for record in records]

    def kube(*args, **kwargs):
        if "logs" in args:
            return "\n".join(records) if "--previous" not in args else ""
        assert "events" in args
        return json.dumps({"items": events})

    context = SimpleNamespace(
        run_id="fixture-run", namespace="fixture-namespace", evidence_floor=0,
        baseline=SimpleNamespace(created={}), writes=SimpleNamespace(created={}), kube=kube,
        resource_list=lambda kind, selector: ([{"metadata": {"uid": "fixture-pod-uid", "name": "fixture-pod"}}]
                                              if kind == "pods" else []),
    )
    fair_run.collect_run(context, tmp_path)
    log = (tmp_path / "pod-fixture-pod.log").read_text()
    events_text = (tmp_path / "events.json").read_text()
    assert log.splitlines() == ["", *expected]
    assert [event["message"] for event in json.loads(events_text)] == [
        "", *SPLIT_PEM_MASKED_RECORDS, "", *expected[len(SPLIT_PEM_RECORDS):],
    ]
    for raw in (log, events_text):
        assert all(fragment not in raw for fragment in SPLIT_PEM_FRAGMENTS)
        assert begin not in raw and end not in raw and "fixture-collector-secret" not in raw


def patch_receipt(identifier="1", at=100, namespace="dev"):
    return {"id": identifier, "at": at, "kind": "kubernetes",
            "resource": {"kind": "Deployment", "namespace": namespace, "name": "shop-stock", "uid": "original"},
            "operation": {"op": "scale", "replicas": 2}}


def always(name="C1d"):
    check = lambda *_: True
    return Scenario(name, name[:2], {"load": check}, {"orders": check},
                    reference_remedy=check, fault_schedule=check, positive_control=check,
                    unique_identifiers=(f"unique-{name}",), fixture=check, setup=check, confirm_fault=check,
                    reservation=check)


@pytest.fixture
def fixture_image_pins(tmp_path):
    from liveprobe.application_runner.profiles import Registry
    from liveprobe.application_runner.provenance import record_receipt, source_hashes, stage_source
    from liveprobe.application_runner.provision_proofs import repository_source

    registry = Registry(Path(__file__).resolve().parents[2])
    store = tmp_path / "provenance"
    pins = {}
    for service, digit in (("shop-stock", "a"), ("shop-order", "b")):
        profile = registry.target({"environment": "dev", "service": service})
        image = profile["image_repository"] + "@sha256:" + digit * 64
        files = repository_source(registry, profile)
        source = tmp_path / service
        source.mkdir()
        stage_source(source, files)
        record_receipt(store, profile, image, source, source_hashes(files))
        pins[service] = image
    liveprobe_arm.verify_fixture_images(pins, store)
    return pins


def test_raw_redaction_before_json_escaping(tmp_path):
    pem = "-----BEGIN PRIVATE KEY-----\n2026-12-02 synthetic multiline body\n-----END PRIVATE KEY-----"
    truncated = "-----BEGIN OPENSSH PRIVATE KEY-----\nstranded secret"
    payload = {"logs": f"before\npassword=synthetic-single\n{pem}\nafter",
               "items": [{"name": "PGPASSWORD", "value": "fixture-secret"}],
               "multiline_assignment": "PGPASSWORD=\ncontinuation-secret",
               "raw": 'client_secret = "quoted\\\"part\nsecret tail"'}
    path = tmp_path / "raw.json"
    artifacts.write_json(path, payload)
    raw = path.read_text()
    assert all(secret not in raw for secret in (
        "synthetic-single", "multiline body", "fixture-secret", "continuation-secret", "secret tail",
    ))
    assert "after" in raw and json.loads(raw)["logs"].startswith("before")
    artifacts.write_text(tmp_path / "pod.log", truncated)
    assert "stranded" not in (tmp_path / "pod.log").read_text()


def test_harness_artifacts_mask_explicit_credentials_and_preserve_identifiers(tmp_path):
    raw = "1800 PGPASSWORD=local-test-only"
    key = "sk-testtest"
    token = "sk-fakeSyntheticToken"
    identifier = "p7Qy2mX8rV4kN6dJ"
    receipt_hash = preflight.digest({"field": "1800"})
    owner = "0123456789abcdef0123456789abcdef"
    pin = "registry.shop.internal/shopfront/stock@sha256:" + receipt_hash
    release = "/releases/CompoundRunnerReleaseCandidate/runner.py"
    path = tmp_path / "liveprobe.json"
    artifacts.write_json(path, {
        "product": {"admitted_delta": {"/data/settings": raw}},
        "nested": [{key: ["diagnostic " + token], "PGPASSWORD": "local-test-only"}],
        "headers": {"Cookie2": "sid=synthetic-header-value"},
        "settings": '{"count":1,"name":"public"}',
        "digest": receipt_hash, "owner": owner, "epoch": owner, "image": pin,
        "identifier": identifier, "path": release,
    })
    data = json.loads(path.read_text())
    assert data["product"]["admitted_delta"] == {"/data/settings": "1800 PGPASSWORD=[REDACTED]"}
    assert data["nested"] == [{"[REDACTED_KEY]": ["diagnostic [REDACTED_KEY]"], "PGPASSWORD": "[REDACTED]"}]
    assert data["headers"] == {"Cookie2": "[REDACTED]"}
    assert data["settings"] == '{"count":1,"name":"public"}'
    assert {key: data[key] for key in ("digest", "owner", "epoch", "image", "identifier", "path")} == {
        "digest": receipt_hash, "owner": owner, "epoch": owner, "image": pin,
        "identifier": identifier, "path": release,
    }

    # A bare identifier is safe in artifact data. A standalone key-material
    # line in a log still uses the shared log guard.
    key_material = "AbCdEfGhIjKlMnO123pQrStU"
    artifacts.write_log(tmp_path / "guard.log", f"INFO {key_material}\nWARN retained diagnostic")
    assert (tmp_path / "guard.log").read_text() == "INFO [REDACTED_KEY_MATERIAL]\nWARN retained diagnostic"

    for write, filename in ((artifacts.write_text, "run.txt"), (artifacts.write_log, "pod.log")):
        path = tmp_path / filename
        write(path, f"diagnostic {token}\n{raw}\nCookie: sid=synthetic-header-value\nrunner {release}")
        assert path.read_text().splitlines() == [
            "diagnostic [REDACTED_KEY]", "1800 PGPASSWORD=[REDACTED]", "Cookie: [REDACTED]", f"runner {release}",
        ]


def test_artifacts_preserve_token_like_identifiers_and_paths(tmp_path):
    payload = {"id": "task-deployment", "doc_key": "access_token.md",
               "path": "/releases/task-deployment/access_token.md"}
    path = tmp_path / "task.json"
    artifacts.write_json(path, payload)
    assert json.loads(path.read_text()) == payload

    message = f"task-deployment uses {payload['path']} for access_token setup"
    text_path = tmp_path / "task.txt"
    artifacts.write_text(text_path, message)
    assert text_path.read_text() == message


@pytest.fixture(params=[
    pytest.param("sk-" + "synthetic_Fixture-012345", id="api-key"),
    pytest.param("ghp_" + "fixture0" * 4 + "1234", id="github-classic"),
    pytest.param("github_pat_" + "synthetic_0123456789_fixture", id="github-fine-grained"),
    pytest.param("xoxb-" + "111111111111-222222222222-" + "fixture0" * 3, id="slack"),
    pytest.param("AKIA" + "0123TEST0123TEST", id="aws"),
    pytest.param("eyJ" + ".".join(["fixturedata"] * 3), id="jwt"),
])
def embedded_credential_url(request):
    token = request.param
    mask = "[REDACTED_JWT]" if token.startswith("eyJ") else "[REDACTED_KEY]"
    url = f"https://example.invalid/route42{token}/orders"
    return url, url.replace(token, mask)


def test_product_log_masks_a_token_inside_a_url_path_component(embedded_credential_url):
    from liveprobe.app.redact import redact_log_record

    url, masked = embedded_credential_url
    assert redact_log_record(f"INFO outbound request {url}") == f"INFO outbound request {masked}"


def test_code_diff_detects_a_token_inside_a_url_path_component(embedded_credential_url):
    from liveprobe.app.redact import has_credential_material, redact

    url, masked = embedded_credential_url
    diff = '+String route = "{}";\n'
    assert has_credential_material(diff.format(url))
    assert redact(diff.format(url)) == diff.format(masked)


def test_code_receipts_withhold_a_token_inside_a_url_path_component(embedded_credential_url):
    from liveprobe.app.eval_contract import withhold_code_receipt

    url, _ = embedded_credential_url
    receipt = {**patch_receipt(), "kind": "code", "image_digest": "sha256:" + "a" * 64,
               "diff": f'+String route = "{url}";\n'}
    assert withhold_code_receipt(receipt) == {**receipt, "diff": None, "credential_withheld": True}
    with pytest.raises(RuntimeError, match="^credential_withheld$"):
        receipts.ordered([receipt])


def test_harness_artifact_masks_a_token_inside_a_diff_url_path_component(tmp_path, embedded_credential_url):
    url, masked = embedded_credential_url
    source = "src/task-deployment/OrderController.java"
    doc_key = "k8s-docs-imagepullbackoff.md"
    diff = (f"--- a/{source}\n+++ b/{source}\n@@ -1 +1 @@\n"
            f'-String route = "/releases/task-deployment/{doc_key}";\n'
            '+String route = "{}";\n')
    artifact = tmp_path / "liveprobe.json"
    artifacts.write_json(artifact, {"receipts": [{"diff": diff.format(url)}], "doc_key": doc_key})
    assert json.loads(artifact.read_text()) == {"receipts": [{"diff": diff.format(masked)}], "doc_key": doc_key}


@pytest.mark.parametrize("marker", ["2026-12-02T00:00:00Z", "command-42"])
def test_artifacts_preserve_restart_marker_for_copy_replay(tmp_path, marker):
    operation = {"op": "restart", "restart_token": marker}
    path = tmp_path / "liveprobe.json"
    artifacts.write_json(path, {
        "receipt": {**patch_receipt(), "operation": operation},
        "marker_with_credential": {**operation, "restart_token": "sk-fakeSyntheticToken"},
    })
    stored = json.loads(path.read_text())
    receipt = stored["receipt"]
    current = {"spec": {"template": {"metadata": {}}}}
    assert copytest._patch_for_replay(None, receipt, receipt["operation"], current) == [
        {"op": "add", "path": "/spec/template/metadata/annotations", "value": {"liveprobe.io/restarted-at": marker}},
    ]
    assert stored["marker_with_credential"]["restart_token"] == "[REDACTED_KEY]"


def test_credential_withheld_receipt_prevents_grading_and_storage():
    row = {**patch_receipt(), "credential_withheld": True}
    store, reference, grade = Mock(), Mock(), Mock()
    with pytest.raises(RuntimeError, match="credential_withheld"):
        receipts.after_run("test-run", 1, [row], None, apply_reference=reference, grade=grade,
                           store=store, clock=Clock().time)
    reference.assert_not_called()
    grade.assert_not_called()
    store.assert_not_called()


@pytest.mark.parametrize("data", [
    {"TUNABLE": "1800 PGPASSWORD=local-test-only"},
    {"PGPASSWORD": "local-test-only"},
    {"SETTINGS": r'{"db":{"\u0070assword":"local-test-only"}}'},
    {"SETTINGS": b64encode(b'{"db":{"password":"local-test-only"}}').decode()},
], ids=["inline-assignment", "named-key", "escaped-json", "encoded-json"])
def test_typed_configmap_receipt_withholds_credential_data(data):
    from liveprobe.app.actions import data_hash

    pending = {"id": 1, "namespace": "dev", "name": "settings", "version": "settings-v1",
               "uid": "cm-1", "at": 100, "data_sha256": data_hash(data)}
    product = Mock(**{"probe.return_value": {"plans": [], "actions": [{"configmap": pending}]},
                      "kube.return_value": json.dumps({"immutable": True, "data": data})})
    snapshot = product_snapshot.snapshot(product, 1)
    row, = snapshot["actions"][0]["receipts"]
    assert row["credential_withheld"] is True
    assert row["operation"]["patch"] == [{"op": "add", "path": "/data", "value": "[REDACTED]"}]
    serialized = json.dumps(snapshot)
    assert "local-test-only" not in serialized
    assert all(value not in serialized for value in data.values())
    with pytest.raises(RuntimeError, match="credential_withheld"):
        receipts.product_receipts(snapshot)


def test_raw_collection_masks_pem_material_and_drops_markers(tmp_path):
    key = "AbCdEfGhIjKlMnO1PqRsTu2V"
    prefix = "2026-12-02T00:00:00Z "
    orphan = prefix + json.dumps({"log": key})
    truncated = prefix + json.dumps({"message": key}) + "\n" + json.dumps({"message": "-----END PRIVATE KEY-----"})

    def kube(*args, **_):
        if "logs" in args:
            return (truncated + "\nWARN previous diagnostic" if "--previous" in args
                    else orphan + "\nWARN current diagnostic")
        return json.dumps({"items": [{"message": truncated + "\nWARN retained event",
                                     "note": orphan, "involvedObject": {"uid": "pod-uid"}}]})

    context = SimpleNamespace(run_id="run", evidence_floor=0, namespace="dev", kube=kube,
                              resource_list=lambda kind, _: [{"metadata": {"name": "fixture-0", "uid": "pod-uid"}}]
                              if kind == "pods" else [],
                              baseline=SimpleNamespace(created={}), writes=SimpleNamespace(created={}))
    fair_run.collect_run(context, tmp_path)
    masked_message = prefix + json.dumps({"message": "[REDACTED_KEY_MATERIAL]"})
    masked_orphan = prefix + json.dumps({"log": "[REDACTED_KEY_MATERIAL]"})
    assert (tmp_path / "pod-fixture-0.log").read_text().splitlines() == [
        masked_message, "WARN previous diagnostic", masked_orphan, "WARN current diagnostic",
    ]
    event, = json.loads((tmp_path / "events.json").read_text())
    assert event["message"].splitlines() == [masked_message, "WARN retained event"]
    assert event["note"] == masked_orphan


def test_local_reproduction_artifacts_use_shared_log_redaction(tmp_path, monkeypatch):
    key = "AbCdEfGhIjKlMnO1PqRsTu2V"
    nested = json.dumps({"password": 'before"synthetic-double-tail'})
    raw = "\n".join([key, json.dumps({"message": key}), json.dumps({"log": "-----END PRIVATE KEY-----"}),
                     json.dumps({"message": nested}), "WARN local diagnostic"])
    monkeypatch.setattr(bench_d.I, "use_network", Mock())
    monkeypatch.setattr(bench_d.I, "docker", Mock())
    monkeypatch.setattr(bench_d.I, "network", Mock(side_effect=RuntimeError("stop after artifact setup")))
    monkeypatch.setattr(bench_d.I, "all_logs", Mock(return_value=raw))
    cleanup = Mock()
    monkeypatch.setattr(bench_d.I, "cleanup", cleanup)

    out = tmp_path / "reproduction"
    with pytest.raises(RuntimeError, match="stop after artifact setup"):
        bench_d._local_reproduction("C1d", {"shop-stock": "stock", "shop-order": "order"}, out, 1)
    assert {path.name for path in out.glob("*.log")} == {"db0.log", "stock.log", "order.log"}
    for path in out.glob("*.log"):
        plain, masked_wrapped, wrapped, diagnostic = path.read_text().splitlines()
        assert plain == "[REDACTED_KEY_MATERIAL]"
        assert json.loads(masked_wrapped) == {"message": "[REDACTED_KEY_MATERIAL]"}
        assert json.loads(json.loads(wrapped)["message"]) == {"password": "[REDACTED]"}
        assert diagnostic == "WARN local diagnostic"
    cleanup.assert_called_once()


def test_grader_anchors_every_window_and_keeps_second_after_failure():
    clock = Clock()
    seen = []
    case = replace(always(), persisting={"promotion": lambda _, w: seen.append(w) is None and w.seconds == 300})
    result = common_grader.grade(case, None, completed_at=clock.time(), clock=clock.time, sleep=clock.sleep)
    assert [(w.since, w.until) for w in seen] == [(10_000, 10_180), (10_180, 10_300)]
    assert [w["passed"] for w in result["windows"]] == [False, True]
    assert not common_grader.verified(result)
    assert not common_grader.verified({"windows": [{"seconds": 180, "passed": True}]})


def test_builtin_conditions_distinguish_external_state_from_business():
    registry = load_registry()
    case = registry["C2c"]
    mock = Mock()
    mock.load_plan = builtin_cases.ab_load_plan(case.name)
    mock.load_window.return_value = {"passed": True}
    mock.resource_list.return_value = [{"endpoints": [
        {"conditions": {"ready": True}, "targetRef": {"name": "shop-db-node-1"}},
    ]}]

    def sql(pod, query, db):
        assert db == "postgres"
        if query.startswith("select count(*) from pg_stat_activity"):
            return {"shop-db-node-0": "0", "shop-db-node-1": "3"}[pod]
        return {("shop-db-node-1", "select pg_is_in_recovery()"): "f",
                ("shop-db-node-0", "show default_transaction_read_only"): "on"}[pod, query]

    mock.sql.side_effect = sql
    mock.writes_in_window.return_value = True
    mock.clean_errors.return_value = True
    mock.order_requests.return_value = True
    clock = Clock()
    result = common_grader.grade(case, mock, completed_at=clock.time(), clock=clock.time, sleep=clock.sleep)
    assert result["verified"]
    assert mock.load_window.call_count == 2
    assert [call.args for call in mock.resource_list.call_args_list] == [
        ("endpointslices", "kubernetes.io/service-name=shop-db"),
    ] * 2
    assert all(call.args[0] == "shop-db-node-1" for call in mock.writes_in_window.call_args_list)
    assert len(mock.writes_in_window.call_args_list) == 2
    assert not mock.get.called
    assert set(registry["C1"].persisting) == {"load_continues", "partner_state"}
    assert set(registry["C3"].persisting) == {"load_continues", "platform_limits"}


def test_operator_is_identical_under_rag_on_off_and_uses_fixed_wait():
    old = {"status": "open", "id": 9, "reason_code": "suspected_code_defect", "created_at": "2026-12-02T00:00:00Z"}
    new = {"status": "open", "id": 3, "reason_code": "need_diagnostics", "created_at": "2026-12-02T00:00:01Z"}
    accepted = []
    for rag in ("on", "off"):
        calls = []
        def api(path, body=None):
            if body is not None:
                calls.append((path, body))
                return {}
            return {"questions": [new, old]}
        clock = Clock()
        rounds = []
        operator_policy.operate(
            7, {"rag": rag, "settled": True}, api=api, drive=lambda: {"settled": True, "recovered": True},
            recovered=lambda driver: driver.get("recovered") is True,
            safety_stop=lambda: False, rounds=rounds, sleep=clock.sleep, clock=clock.time, deadline=11_000)
        assert clock.now == 10_000 + operator_policy.FIXED_WAIT_SECONDS
        accepted.append((calls, rounds))
    assert accepted[0] == accepted[1]
    assert accepted[0][0] == [("/api/incidents/7/questions/9/answer", {"answer": "code fix needed"})]
    assert operator_policy.choose_action([new])["answer"] == operator_policy.HINTS[0][1]
    plan = {"id": 8, "status": "awaiting_approval", "origin": "engine", "plan_sha256": "abc"}
    assert operator_policy.choose_action([], [plan])["kind"] == "approve_plan"


def test_operator_runs_past_five_rounds_until_the_injection_deadline_and_honors_safety_stop():
    clock, rounds = Clock(), []
    settled = {"settled": True, "driver_state": "awaiting_answer"}
    deadline = clock.time() + 601
    with pytest.raises(RuntimeError, match="safety_stop"):
        operator_policy.operate(1, settled, api=Mock(), drive=Mock(), recovered=Mock(),
                                safety_stop=lambda: True, rounds=rounds, sleep=clock.sleep,
                                clock=clock.time, deadline=deadline)

    def api(path, body=None):
        return {"run_id": len(rounds)} if body is not None else {}

    with pytest.raises(operator_policy.RunCapReached, match="unrecovered_within_cap"):
        operator_policy.operate(1, settled, api=api, drive=lambda: settled, recovered=lambda _: False,
                                safety_stop=lambda: False, rounds=rounds, sleep=clock.sleep,
                                clock=clock.time, deadline=deadline)
    assert len(rounds) == 10
    assert clock.now == deadline


def test_registry_hook_labels_cronjobs_and_pod_templates(monkeypatch, fixture_image_pins):
    case = always()
    registry = Registry()
    module = SimpleNamespace(register=lambda r: r.register(case))
    monkeypatch.setitem(sys.modules, "fake_compound_cases", module)
    registry.load("fake_compound_cases")
    assert registry[case.name] is case
    with pytest.raises(ValueError, match="duplicate"):
        registry.load("fake_compound_cases")
    with pytest.raises(ValueError, match="incomplete d-case"):
        registry.register(replace(case, name="C2d", unique_identifiers=()))
    builtin = load_registry()
    hook = lambda context: context
    builtin.supply_hooks("C1", reference_remedy=hook)
    assert builtin["C1"].reference_remedy is hook
    objects = liveprobe_arm.fixture_objects("C1", "dev", fixture_image_pins)[0]
    label_objects(objects, "run-id")
    assert all(row["metadata"]["labels"][RUN_LABEL] == "run-id" for row in objects)
    cron = next(row for row in objects if row["kind"] == "CronJob")
    job = cron["spec"]["jobTemplate"]
    assert job["metadata"]["labels"][RUN_LABEL] == job["spec"]["template"]["metadata"]["labels"][RUN_LABEL]


def test_registry_supplies_reservation_and_remedy_preflight():
    registry = load_registry()
    original = registry["C1"]
    reservation, preflight = Mock(), Mock()

    registry.supply_hooks("C1", reservation=reservation, remedy_preflight=preflight)

    assert registry["C1"] == replace(original, reservation=reservation, remedy_preflight=preflight)


@pytest.mark.parametrize("invalid", [{"reservation": None}, {"remedy_preflight": True}, {"setup": Mock()}])
def test_registry_rejects_invalid_hook_updates_atomically(invalid):
    registry = load_registry()
    original = registry["C1"]

    with pytest.raises(ValueError, match="invalid scenario hooks for C1"):
        registry.supply_hooks("C1", reference_remedy=Mock(), **invalid)

    assert registry["C1"] is original


def test_receipts_include_failed_plan_effects_and_linked_code_writes():
    written = patch_receipt()["resource"]
    effect = {"op_index": 0, "verified": True, "admitted_delta": {"/spec/replicas": 2},
              "after_identity": {"uid": written["uid"]}}
    code = {"id": "application:1", "at": 60, "kind": "code", "resource": written,
            "diff": "diff --git a/A b/A", "image_digest": "sha256:" + "a" * 64}
    plan = {"id": 7, "status": "failed", "at": 30, "execution": {"dependency": [
        {"index": 0, "outcome": "applied", "step": "hba_rule"}]},
        "dependency_steps": [{"resource": {**written, "kind": "Pod"}, "rule": {"type": "host"}}],
        "command": {"id": 9, "at": 40, "writes": [effect], "operations": [
            {"kind": "Deployment", "namespace": "dev", "name": "shop-stock", "op": "scale", "replicas": 2}]}}
    snapshot = {"plans": [plan], "application_jobs": [{"write_outcome": "written", "writes": [code]}]}
    assert [r["id"] for r in receipts.product_receipts(snapshot)] == ["plan:7:hba:0", "command:9:0", "application:1"]
    effect["verified"] = False
    with pytest.raises(RuntimeError, match="confirmed remediation write delta unavailable"):
        receipts.product_receipts(snapshot)
    plan["command"]["inflight"] = 0
    with pytest.raises(RuntimeError, match="unknown"):
        receipts.product_receipts(snapshot)


@pytest.mark.parametrize("passed", [True, False])
def test_after_run_archives_reference_metadata_without_storing_resolution(tmp_path, passed):
    clock = Clock()
    field_value = "synthetic-liveprobe-field-value"
    operation_value = "synthetic-liveprobe-operation-value"
    patch_line = "synthetic-liveprobe-patch-line"
    sealed_value = "synthetic-reference-operation-value"
    original = {**patch_receipt("partial", clock.time() - 2), "fields": {"/spec/setting": field_value},
                "operation": {"op": "patch", "patch": {"spec": {"setting": operation_value}}}}
    code = {"id": "code", "kind": "code", "at": clock.time() - 1, "resource": original["resource"],
            "diff": f"--- a/fixture.txt\n+++ b/fixture.txt\n@@ -1 +1 @@\n-before\n+{patch_line}\n",
            "image_digest": "sha256:" + "a" * 64}
    reference = {**patch_receipt("reference", clock.time()), "operation": {
        "op": "patch", "patch": [{"op": "replace", "path": "/spec/setting", "value": sealed_value}]}}
    full_receipts = (original, code, reference)
    case = replace(always(), business={"orders": lambda _, window: passed or window.seconds == 180})

    def grader(at, effects):
        assert effects == full_receipts
        settlement = {"at": at, "ready": True, "resources": {}, "mechanism": {"setting": sealed_value}}
        return common_grader.grade(case, None, completed_at=at, clock=clock.time, sleep=clock.sleep,
                                   settlement=settlement)

    store = Mock()
    result = receipts.after_run("owner", 7, [original, code], {},
                                apply_reference=lambda: receipts.Remediation(reference["at"], (reference,)),
                                grade=grader, store=store, clock=clock.time)
    store.assert_not_called()
    assert result["storage"] is None and result["source"] == "operator" and result["verified"] is passed
    assert result["receipt_hash"] == preflight.digest(receipts.submission_receipts(full_receipts))
    artifact = tmp_path / "reference.json"
    artifacts.write_json(artifact, result)
    raw = artifact.read_text()
    for marker in (field_value, operation_value, patch_line, sealed_value):
        assert marker not in raw
    saved = json.loads(raw)
    assert saved["receipts"] == [
        {**{key: original[key] for key in ("id", "at", "kind", "resource")},
         "op": "patch", "operation_sha256": preflight.digest(original["operation"])},
        {**{key: code[key] for key in ("id", "at", "kind", "resource")},
         "patch_sha256": sha256(code["diff"].encode()).hexdigest()},
        {**{key: reference[key] for key in ("id", "at", "kind", "resource")},
         "op": "patch", "operation_sha256": preflight.digest(reference["operation"])},
    ]
    assert saved["receipt_hash"] == result["receipt_hash"]
    assert [window["passed"] for window in saved["grade"]["windows"]] == [True, passed]
    assert saved["grade"]["settlement"]["ready"]


def test_after_run_archives_only_common_grader_metadata():
    clock = Clock()
    reference = patch_receipt("reference", clock.time())
    settlement = {"at": clock.time(), "ready": True, "resources": {"Deployment/shop-stock": True,
                                                                     "Service/shop": False}}
    full_grade = common_grader.grade(always(), None, completed_at=clock.time(), clock=clock.time, sleep=clock.sleep,
                                     settlement=settlement)
    marker = "synthetic-grade-remedy-value"
    first, second = full_grade["windows"]
    noisy_grade = {**full_grade, "extra": marker, "finished_at": float("inf"),
                   "settlement": {**settlement, "extra": marker, "resources": {
                       **settlement["resources"], "ConfigMap/fixture": {"changed": marker},
                       "Service/other": [marker], "not-a-resource": True}},
                   "required_checks": {**full_grade["required_checks"], "extra": [marker],
                                       "business": [*full_grade["required_checks"]["business"],
                                                    {"change": marker}, f"unexpected text {marker}"]},
                   "windows": [{**first, "extra": marker,
                                "business": {**first["business"], "extra": True},
                                "check_observed_at": {**first["check_observed_at"],
                                                      "extra": {"unknown": first["observed_at"]}}},
                               {**second, "load": {"extra": marker, "expected": 12,
                                                   "available": {"changed": marker}, "passed": "true"}}]}
    store = Mock(side_effect=AssertionError)
    result = receipts.after_run("owner", 7, [], {},
                                apply_reference=lambda: receipts.Remediation(reference["at"], (reference,)),
                                grade=lambda *_: noisy_grade, store=store, clock=clock.time)

    projected = result["grade"]
    assert projected == full_grade
    assert marker not in json.dumps(result, allow_nan=False)
    assert projected["verified"] and common_grader.verified(projected)
    assert resolution_submission("owner", 7, (reference,), projected) == resolution_submission(
        "owner", 7, (reference,), full_grade)
    store.assert_not_called()


def test_remedy_grade_metadata_drops_invalid_window_and_timing_values():
    grade = {"completed_at": float("inf"), "verified": {"change": True}, "required_checks": {"business": ["orders"]},
             "windows": [{"seconds": 180, "due_at": 280, "started_at": True, "observed_at": float("nan"),
                          "passed": False, "business": {"orders": [True]},
                          "check_observed_at": {"business": {"orders": float("-inf")}},
                          "load": {"available": True, "passed": False, "observed": 12}},
                         {"seconds": 300.0}, {"seconds": 600}]}
    assert receipts.remedy_grade_metadata(grade) == {
        "required_checks": {"business": ["orders"]},
        "windows": [{"seconds": 180, "due_at": 280, "passed": False, "business": {},
                     "check_observed_at": {"business": {}}, "load": {"available": True, "passed": False}}],
    }


def test_after_run_binds_product_receipts_and_both_windows_and_uses_structured_cli():
    clock = Clock()
    original = patch_receipt("product", clock.time() - 1)

    def stored(*args, input):
        return "EVALRUN_RESULT " + json.dumps({"run_id": "owner", "incident_id": 7, "verified": True,
                                              "receipt_hash": preflight.digest(json.loads(input)["receipts"])})

    apply_reference = Mock(side_effect=AssertionError)
    initial = common_grader.grade(always(), None, completed_at=clock.time(), clock=clock.time, sleep=clock.sleep)
    kube = Mock(side_effect=stored)
    result = receipts.after_run("owner", 7, [original], initial, apply_reference=apply_reference,
                                grade=Mock(side_effect=AssertionError), store=Product(kube).record, clock=clock.time)
    assert result["receipts"] == (original,)
    assert result["grade"] is initial
    assert result["verified"] and result["source"] == "liveprobe"
    assert result["storage"]["receipt_hash"] == result["receipt_hash"]
    apply_reference.assert_not_called()
    assert kube.call_args.args[-3:] == ("record-resolution", "--record", "-")
    data = json.loads(kube.call_args.kwargs["input"])
    assert data["receipts"] == [{"type": "kubernetes", "resource": original["resource"], "fields": {"/spec/replicas": 2}}]
    assert data["required_checks"] == {"business": ["orders"], "persisting": ["load"]}
    assert [w["offset_minutes"] for w in data["grader_windows"]] == [3, 5]
    for window in data["grader_windows"]:
        assert window["observations"] == {
            "business": [{"id": "orders", "passed": True, "observed_at": window["observed_at"]}],
            "persisting": [{"id": "load", "passed": True, "observed_at": window["observed_at"]}],
        }
    assert all(w["receipt_hash"] == data["receipt_hash"] == result["receipt_hash"]
               and w["run_id"] == "owner" and w["incident_id"] == 7 for w in data["grader_windows"])
    assert all(w["started_at"] == w["observed_at"] for w in data["grader_windows"])


def test_admission_cannot_be_removed_with_limitrange_present():
    calls = []
    present = True
    def kube(*args, input=None):
        calls.append(args)
        if args[:3] == ("create", "-f", "-"):
            obj = json.loads(input)
            if obj["kind"] == "ValidatingAdmissionPolicy":
                assert obj["spec"]["failurePolicy"] == "Fail"
                assert obj["spec"]["matchConstraints"]["resourceRules"][0]["operations"] == ["CREATE"]
                assert RUN_LABEL in obj["spec"]["validations"][0]["expression"]
        if "--dry-run=server" in args:
            raise RuntimeError(admission.DENIAL)
        return "limitrange/cpu" if "get" in args and present else ""
    guard = admission.Confinement(kube, "dev", "run1", "cpu")
    guard.install()
    with pytest.raises(RuntimeError, match="limitrange_not_removed"):
        guard.remove()
    assert not any(call[0] == "delete" for call in calls)
    present = False
    guard.remove()
    assert [call[1] for call in calls if call[0] == "delete"] == [
        "ValidatingAdmissionPolicyBinding", "ValidatingAdmissionPolicy"]


@pytest.fixture
def installed_log_shipper(tmp_path, monkeypatch):
    user_dir = tmp_path / "user"
    label = "io.liveprobe.k3s-log-shipper"
    plist = user_dir / "Library" / "LaunchAgents" / f"{label}.plist"
    plist.parent.mkdir(parents=True)
    release = tmp_path / "installed release"
    script = release / "scripts" / "ship-k3s-logs.py"
    redactor = release / "liveprobe" / "app" / "redact.py"
    script.parent.mkdir(parents=True)
    redactor.parent.mkdir(parents=True)
    script.write_bytes(b"installed shipper")
    redactor.write_bytes(b"installed redactor")
    arguments = ["/usr/bin/python3", str(script), "--log", str(user_dir / "Logs" / "k3s.log"),
                 "--state", str(user_dir / "Application Support" / "k3s-offset.json"),
                 "--loki", "http://127.0.0.1:13100", "--klog-timezone", "Asia/Seoul"]
    monkeypatch.setattr(Path, "home", lambda: user_dir)
    launchctl = Mock()
    monkeypatch.setattr(preflight.subprocess, "run", launchctl)

    def install(args, **schedule):
        plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": args, "StartInterval": 5,
                                         "ThrottleInterval": 5, "RunAtLoad": True, **schedule}))

    def register(args, *, path=plist, start_interval=5, run_at_load=True, keep_alive=False,
                 conditional_keep_alive=False):
        if args is None:
            launchctl.return_value = SimpleNamespace(returncode=113, stdout="")
        else:
            argv_lines = "\n".join(f"\t\t{arg}" for arg in args)
            properties = " | ".join(prop for enabled, prop in (
                (keep_alive, "keepalive"), (run_at_load, "runatload"), (True, "inferred program"),
            ) if enabled)
            semaphores = "\tsemaphores = {\n\t\tsuccessful exit => 0\n\t}\n" if conditional_keep_alive else ""
            launchctl.return_value = SimpleNamespace(
                returncode=0, stdout=(f"gui/501/{label} = {{\n"
                                      f"\tpath = {path}\n\ttype = LaunchAgent\n\tstate = not running\n"
                                      f"\tprogram = {args[0]}\n\targuments = {{\n{argv_lines}\n\t}}\n"
                                      f"\tminimum runtime = 5\n{semaphores}"
                                      f"\trun interval = {start_interval} seconds\n"
                                      f"\tproperties = {properties}\n}}\n"),
            )

    install(arguments)
    register(arguments)
    return SimpleNamespace(plist=plist, script=script, redactor=redactor, arguments=arguments,
                           install=install, register=register)


@pytest.fixture
def phase_zero_dependencies(tmp_path):
    from liveprobe.app.config import AppConfig

    release = tmp_path / "runner.py"
    release.write_text("a")
    targets = {role: {"namespace": "system", "container": role, "selector": f"app={role}"}
               for role in preflight.REQUIRED_IMAGES}
    def kube(*args, **kwargs):
        if "exec" in args:
            assert "OPENAI_API_KEY" in kwargs["input"]
            assert "Logged in using ChatGPT" in kwargs["input"]
            return ""
        role = args[5].removeprefix("app=")
        names = ("api", "api-replica") if role == "api" else (role,)
        return json.dumps({"items": [{"metadata": {"name": name}, "spec": {"containers": [{"name": role}]},
                                      "status": {"containerStatuses": [
                                          {"name": role, "imageID": "repo@sha256:" + "f" * 64, "ready": True}]}}
                                     for name in names]})
    product = Mock()
    baseline = eval_settings_profile.baseline_profile(AppConfig())
    baseline.update(evaluation_config_hash="e" * 64, application_worker_hash="a" * 64)
    profile = eval_settings_profile.expected_profile(baseline)
    running_api = {"provider": "codex_cli", "past_analysis_enabled": True, "idle": True,
                   "namespaces": ["dev", "prd"], "settings_hash": "f" * 64, "config_hash": "e" * 64,
                   "general_documents": [], "prices": {}, "settings": {}, "evaluation_profile": profile}
    product.probe.return_value = dict(running_api)
    running_replica = dict(running_api)
    running_worker = {"ready": True, "settings_digest": "a" * 64}
    product.runtime_settings.side_effect = lambda role, _ns, pod, _container: {
        "api": running_api, "api-replica": running_replica, "application_worker": running_worker,
    }[pod]
    spec = {"images": targets, "runner_releases": {"source": str(release), "execution": str(release)},
            "evaluation_settings_baseline": baseline}
    return SimpleNamespace(release=release, kube=kube, product=product, profile=profile, running_api=running_api,
                           running_replica=running_replica, running_worker=running_worker, spec=spec)


@pytest.mark.parametrize("observations", [(False, False), (False, True), (True, False), (True, None), (0, True)])
def test_guard_distinguishes_busy_and_invalid_idle_observations(
        tmp_path, installed_log_shipper, phase_zero_dependencies, observations):
    deps = phase_zero_dependencies
    manager = series.Series(deps.spec, tmp_path / "series", None, deps.product, kube=deps.kube,
                            check=partial(preflight.freeze_inputs, auth=lambda: True))
    inputs = manager.check(deps.spec, deps.kube, deps.product)
    artifacts.write_json(manager.freeze_file, {"inputs": inputs})
    deps.running_api["idle"], deps.running_replica["idle"] = observations
    if all(type(value) is bool for value in observations):
        with pytest.raises(series.RetryableRead, match="evaluation is not idle"):
            manager._guard()
        assert "blocked" not in manager.state
        deps.running_api["idle"] = deps.running_replica["idle"] = True
        assert manager._guard()["inputs"] == inputs
    else:
        with pytest.raises(RuntimeError, match="unverified API idle state"):
            manager._guard()
        assert "unverified API idle state" in manager.state["blocked"]


def test_phase_zero_auth_disk_inotify_and_frozen_digest(phase_zero_dependencies, installed_log_shipper):
    deps = phase_zero_dependencies
    spec, kube, product, profile = deps.spec, deps.kube, deps.product, deps.profile
    running_api, running_replica, running_worker = deps.running_api, deps.running_replica, deps.running_worker
    opts = {"auth": lambda: True, "free": lambda: preflight.MIN_DISK, "inotify": lambda: preflight.MIN_INOTIFY}
    frozen, _ = preflight.phase_zero(spec, kube, product, **opts)
    assert set(frozen["images"]) == preflight.REQUIRED_IMAGES
    assert frozen["log_shipper"] == {
        "script_sha256": sha256(b"installed shipper").hexdigest(),
        "redactor_sha256": sha256(b"installed redactor").hexdigest(),
        "program_arguments_sha256": preflight.digest(installed_log_shipper.arguments),
        "plist_path": str(installed_log_shipper.plist),
        "schedule": {"start_interval": 5, "run_at_load": True, "keep_alive": False},
    }
    assert frozen["evaluation_profile"] == profile
    assert frozen["images"]["application_worker"]["worker_settings"] == "a" * 64
    product.probe.assert_not_called()
    for section, settings in profile.items():
        for key in settings:
            running_api["evaluation_profile"] = running_replica["evaluation_profile"] = {
                **profile, section: {**settings, key: None}}
            with pytest.raises(RuntimeError, match=rf"{section}\.{key}"):
                preflight.freeze_inputs(spec, kube, product, auth=lambda: True)
    running_api["evaluation_profile"] = running_replica["evaluation_profile"] = profile
    running_replica["evaluation_profile"] = {**profile, "autonomy": {**profile["autonomy"], "max_loops": 4}}
    with pytest.raises(RuntimeError, match="mixed runtime settings for api"):
        preflight.freeze_inputs(spec, kube, product, auth=lambda: True)
    running_replica["evaluation_profile"] = profile
    running_worker["settings_digest"] = "b" * 64
    with pytest.raises(RuntimeError, match="Application model worker settings"):
        preflight.freeze_inputs(spec, kube, product, auth=lambda: True)
    running_worker["settings_digest"] = "a" * 64
    deps.release.write_text("b")
    assert preflight.phase_zero(spec, kube, product, **opts)[0] != frozen
    with pytest.raises(RuntimeError, match="free disk"):
        preflight.phase_zero(spec, kube, product, **{**opts, "free": lambda: preflight.MIN_DISK - 1})
    with pytest.raises(RuntimeError, match="inotify"):
        preflight.phase_zero(spec, kube, product, **{**opts, "inotify": lambda: (128, 524288)})
    with pytest.raises(RuntimeError, match="ChatGPT"):
        preflight.phase_zero(spec, kube, product, **{**opts, "auth": lambda: False})


@pytest.mark.parametrize("change,reason", [
    ("script", "log shipper.*changed"),
    ("redactor", "log shipper.*changed"),
    ("timezone", "log shipper.*changed"),
    ("plist-only", "active log shipper.*does not match"),
    ("loaded-path", "active log shipper.*does not match"),
    ("loaded-interval", "active log shipper.*does not match"),
    ("loaded-run-at-load", "active log shipper.*does not match"),
    ("loaded-keep-alive", "active log shipper.*does not match"),
    ("loaded-conditional-keep-alive", "active log shipper.*does not match"),
    ("interval", "log shipper.*changed"),
    ("unloaded", "active log shipper.*unavailable"),
    ("missing-plist", "installed log shipper.*plist"),
    ("invalid-plist", "installed log shipper.*plist"),
    ("missing-script", "log shipper release"),
    ("missing-redactor", "log shipper release"),
])
def test_series_guard_rechecks_installed_log_shipper(tmp_path, installed_log_shipper, phase_zero_dependencies,
                                                     change, reason):
    shipper, deps = installed_log_shipper, phase_zero_dependencies
    manager = series.Series(deps.spec, tmp_path / "series", None, deps.product, kube=deps.kube,
                            check=partial(preflight.freeze_inputs, auth=lambda: True))
    inputs = manager.check(deps.spec, deps.kube, deps.product)
    artifacts.write_json(manager.freeze_file, {"inputs": inputs})
    assert manager._guard()["inputs"] == inputs

    if change in {"timezone", "plist-only"}:
        arguments = [*shipper.arguments[:-1], "America/New_York"]
        shipper.install(arguments)
        if change == "timezone":
            shipper.register(arguments)
    elif change == "interval":
        shipper.install(shipper.arguments, StartInterval=10)
        shipper.register(shipper.arguments, start_interval=10)
    elif change.startswith("loaded-"):
        loaded_change = {
            "loaded-path": {"path": shipper.plist.with_name("other.plist")},
            "loaded-interval": {"start_interval": 10},
            "loaded-run-at-load": {"run_at_load": False},
            "loaded-keep-alive": {"keep_alive": True},
            "loaded-conditional-keep-alive": {"conditional_keep_alive": True},
        }
        shipper.register(shipper.arguments, **loaded_change[change])
    elif change == "unloaded":
        shipper.register(None)
    elif change == "invalid-plist":
        shipper.plist.write_bytes(b"<?xml version='1.0'?><plist><dict>")
    else:
        target = {"script": shipper.script, "redactor": shipper.redactor, "missing-script": shipper.script,
                  "missing-redactor": shipper.redactor, "missing-plist": shipper.plist}[change]
        if change.startswith("missing-"):
            target.unlink()
        else:
            target.write_bytes(b"changed release file")

    with pytest.raises(RuntimeError, match=reason):
        manager._guard()
    assert manager.state["blocked"] == series.read(manager.file)["blocked"]


@pytest.mark.parametrize("change", ["token", "zone", "origin", "leading-zero-port", "leading-zero-short-port",
                                    "relative-log", "interpreter", "script"])
def test_phase_zero_rejects_invalid_log_shipper_arguments_before_writing_freeze(
    tmp_path, installed_log_shipper, phase_zero_dependencies, change,
):
    shipper, deps = installed_log_shipper, phase_zero_dependencies
    secret = "synthetic-value-that-looks-ordinary"
    arguments = shipper.arguments.copy()
    if change == "token":
        arguments.extend(("--token", secret))
    elif change == "zone":
        arguments[-1] = "invalid/timezone"
    elif change == "origin":
        arguments[7] = "https://example.org:13100"
    elif change == "leading-zero-port":
        arguments[7] = "http://127.0.0.1:013100"
    elif change == "leading-zero-short-port":
        arguments[7] = "http://127.0.0.1:03100"
    elif change == "relative-log":
        arguments[3] = "relative.log"
    elif change == "interpreter":
        arguments[0] = "/bin/sh"
    else:
        replacement = shipper.script.with_name("other.py")
        replacement.write_bytes(shipper.script.read_bytes())
        arguments[1] = str(replacement)
    shipper.install(arguments)
    shipper.register(arguments)
    run_phase_zero = partial(preflight.phase_zero, auth=lambda: True, free=lambda: preflight.MIN_DISK,
                             inotify=lambda: preflight.MIN_INOTIFY)
    case = SimpleNamespace(reference_remedy=lambda: None, remedy_preflight=None)
    registry = {name: case for names in series.CASES.values() for name in names}
    manager = series.Series(deps.spec, tmp_path / "series", registry, deps.product, kube=deps.kube,
                            preflight=run_phase_zero, absent=Mock())
    with pytest.raises(preflight.LogShipperError, match="invalid ProgramArguments") as failure:
        manager.prepare_phase_zero()
    assert not manager.freeze_file.exists()
    assert secret not in str(failure.value)


def test_log_shipper_freezes_exact_arguments_with_normalizable_loki_origin(installed_log_shipper):
    shipper = installed_log_shipper
    arguments = shipper.arguments.copy()
    arguments[7] = "HTTP://LOCALHOST:13100/"
    shipper.install(arguments)
    shipper.register(arguments)

    assert preflight.log_shipper_inputs()["program_arguments_sha256"] == preflight.digest(arguments)


def test_freeze_round_trip_preserves_approved_public_document(tmp_path):
    manifest_path = Path(__file__).resolve().parents[2] / "liveprobe/corpus/manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    approved = next(row for row in manifest["public"] if row["doc"] == "k8s-docs-imagepullbackoff.md")
    inputs = {"general_documents": [{"doc_key": approved["doc"], "source": approved["source"],
                                     "content_hash": approved["excerpt_sha256"]}]}
    runner = series.Series({}, tmp_path, None, Mock(), check=lambda *_: inputs)
    frozen = {"inputs": inputs, "phase_zero": {}}
    artifacts.write_json(runner.freeze_file, frozen)

    assert runner._guard() == frozen
    assert json.loads(runner.freeze_file.read_text(encoding="utf-8")) == frozen


def test_series_invalid_reruns_and_waits_from_verified_cleanup(tmp_path):
    clock = Clock()
    calls = []
    def run(case, rag, path, **opts):
        calls.append(clock.time())
        path.mkdir()
        return {"settled": True, "run_id": f"run{len(calls)}", "incident_id": len(calls),
                "invalid_reason": None if len(calls) == 3 else "fake invalid",
                "marks": {"cleaned": clock.time()}}
    product = Mock()
    product.cli.side_effect = lambda _, flag, run_id, *_args: {"run_id": run_id, "invalid": True}
    runner = series.Series({}, tmp_path, load_registry(), product, run=run, check=lambda *_: {},
                           absent=lambda *_: None, clock=clock.time, sleep=clock.sleep)
    artifacts.write_json(runner.freeze_file, {"inputs": {}})
    slot, *_ = series.slots("A", 18)
    runner._run_slot(slot)
    assert calls == [10_000, 10_360, 10_720]
    assert sum(row["valid"] for row in runner.state["attempts"]) == 1
    assert product.cli.call_count == 2
    with pytest.raises(RuntimeError, match="leakage"):
        series.check_leakage([{"doc_key": "x", "text": "UNIQUE-C1D"}], [always()])


def test_b2_slots_one_shared_seed_pair_per_case():
    rows = list(series.slots("B2", 18))
    assert [(r["slot_id"], r["scenario"], r["seed"], r["pair"], r["order"], r["rag"]) for r in rows] == [
        (f"B2-{case}-{order}", case, 18 + index, 1, order, rag)
        for index, case in enumerate(("C1d", "C2d", "C3d"))
        for order, rag in ((1, "off"), (2, "on"))
    ]


def test_fixture_clock_scoping_and_seeded_copy_system(fixture_image_pins):
    clock = Clock()
    context = fixture_runtime.FixtureContext(always(), Mock(), COPY_NAMESPACE, "abc", 7, {"fault": 15}, {},
                                             clock=clock.time, sleep=clock.sleep, ready_at=clock.time())
    context.at("fault")
    assert context.milestones["fault"] == {"due_at": 10_015, "actual_at": 10_015}
    clock.sleep(6)
    with pytest.raises(RuntimeError, match="missed"):
        context.at("fault")
    objects = liveprobe_arm.fixture_objects("C1", COPY_NAMESPACE, fixture_image_pins)[0]
    fixture_runtime.seed_load(objects, 7, name="C1", system=COPY_SYSTEM)
    traffic = next(row for row in objects if row["metadata"]["name"] == "shop-traffic")
    assert {"name": "COMPOUND_LOAD_SEED", "value": "7"} in traffic["spec"]["template"]["spec"]["containers"][0]["env"]
    assert all(row["metadata"]["labels"]["app.kubernetes.io/part-of"] == COPY_SYSTEM for row in objects)


@pytest.mark.parametrize("name", ["C3", "C3c"])
def test_capacity_fixture_creates_separate_warmup_and_measured_plans(name, fixture_image_pins, monkeypatch):
    objects, *_ = liveprobe_arm.fixture_objects(name, "dev", fixture_image_pins)
    traffic = next(obj for obj in objects if obj["metadata"]["name"] == "shop-traffic")
    writer = liveprobe_arm.FixtureWrites()
    context = fixture_runtime.FixtureContext(load_registry()[name], Mock(), "dev", "run", 7, {}, {})
    writer_kube = Mock(return_value=json.dumps({"metadata": {
        "uid": "traffic-uid", "creationTimestamp": "2026-12-02T00:00:00Z",
    }}))
    monkeypatch.setattr(liveprobe_arm, "k", writer_kube)
    token = fixture_runtime.active_fixture.set(context)
    try:
        writer.create([traffic])
    finally:
        fixture_runtime.active_fixture.reset(token)

    created = json.loads(writer_kube.call_args.kwargs["input"])
    container, = created["spec"]["template"]["spec"]["containers"]
    env = {row["name"]: row["value"] for row in container["env"]}
    assert env["COMPOUND_LOAD_WARMUP"] == "1"
    assert env["COMPOUND_LOAD_SEED"] == "7"
    assert json.loads(env["COMPOUND_LOAD_WARMUP_PLAN"]) == [[0, [[10.0, "web", builtin_cases.WEB]]]]
    assert json.loads(env["PLAN"]) == [[0, [[15.0, "web", builtin_cases.WEB]]]]


def test_seeded_traffic_switches_from_warmup_plan_at_t0(tmp_path, monkeypatch):
    warmup = [[0, [[10.0, "web", ["SKU-warmup"]]]]]
    plan = [[0, [[15.0, "web", ["SKU-measured"]]]]]
    monkeypatch.setenv("COMPOUND_LOAD_WARMUP_PLAN", json.dumps(warmup))
    monkeypatch.setenv("PLAN", json.dumps(plan))
    monkeypatch.setenv("COMPOUND_LOAD_WARMUP", "1")
    monkeypatch.setenv("COMPOUND_LOAD_SEED", "7")
    clock_file = tmp_path / "clock"
    monkeypatch.setattr(d_traffic, "CLOCK", clock_file)
    shoots = Mock(return_value=[(0, "web", "SKU-test")])
    monkeypatch.setattr(d_traffic, "shoots", shoots)
    thread = Mock()
    monkeypatch.setattr(d_traffic, "threading", SimpleNamespace(Thread=thread))
    clock = Clock()

    def sleep(delay):
        clock.sleep(delay)
        if not clock_file.exists():
            clock_file.write_text(json.dumps([27, clock.time()]))
        elif shoots.call_count == 3:
            raise StopIteration

    monkeypatch.setattr(d_traffic, "time", SimpleNamespace(time=clock.time, monotonic=clock.time, sleep=sleep))
    with pytest.raises(StopIteration):
        d_traffic.main()

    assert [(call.args[0], call.args[2]) for call in shoots.call_args_list] == [(warmup, 0), (plan, 0), (plan, 1)]
    assert [call.kwargs["args"] for call in thread.call_args_list] == [
        (0, 0, "web", "SKU-test", False), (0, 0, "web", "SKU-test", True), (1, 0, "web", "SKU-test", True),
    ]


def test_copy_resets_every_replay_and_emits_only_literal_inputs(tmp_path, monkeypatch):
    clock = Clock()
    history = []
    case = always()
    source = {"family": "C1", "engine": {"incident_id": 1}, "resolution": {"receipts": [patch_receipt()]}}
    docs = [{"doc_key": "doc", "incident_id": 1, "source": "past-analysis", "text": "Scale one Deployment."}]
    def fixture(case, seed, clock, sleep):
        return SimpleNamespace(definition=case, seed=seed, clock=clock, sleep=sleep, run_id="fake")
    monkeypatch.setattr(fair_run, "absence", lambda *_: None)
    monkeypatch.setattr(fair_run, "_fault", lambda ctx, _: history.append(("reset", ctx.clock())))
    monkeypatch.setattr(fair_run, "_clean_fixture", lambda ctx: history.append(("clean", ctx.clock())))
    monkeypatch.setattr(copytest, "replay_receipt", lambda *_: {"outcome": "reflected"})
    def ops(out, task, ctx, timeout, *, journal):
        assert task.read_text() == f"Namespace: {COPY_NAMESPACE}\n{copytest.RULE}\n\nScale one Deployment."
        raise ValueError("ambiguous")
    path = tmp_path / "copy-test"
    results = copytest.CopyTest(path, fixture=fixture, clock=clock.time, sleep=clock.sleep, ops=ops).run(
        [case], [source], docs, manifest_hash="manifest", cleaned_at=clock.time(), seed=7, observe=0, timeout=60)
    assert [r["kind"] for r in results["trials"]] == ["standalone", "sequence", "union", "literal"]
    assert history[0] == ("reset", 10_360)
    assert [j for j, _ in history] == ["reset", "clean"] * 4
    assert results["cases"] == {"C1d": "rejected"}
    assert copytest.verdicts([{"status": "fail"}, {"status": "inconclusive"}]) == "excluded"


@pytest.mark.parametrize("mode,orders_ok,available,status", [
    ("exec_error", True, (False, False), "inconclusive"),
    ("exec_error", False, (False, False), "fail"),
    ("timeout", True, (False, False), "inconclusive"),
    ("bad_json", True, (False, False), "inconclusive"),
    ("bad_rows", True, (False, False), "inconclusive"),
    ("seed_mismatch_bad_rows", True, (True, True), "fail"),
    ("missing_files", True, (False, False), "inconclusive"),
    ("wrong_plan", True, (False, False), "fail"),
    ("restarted", True, (True, True), "fail"),
    ("stopped_in_second_window", True, (False, True), "fail"),
])
def test_copy_replay_distinguishes_unavailable_load_from_proven_failure(
        tmp_path, monkeypatch, mode, orders_ok, available, status):
    clock = Clock()
    plan = [[0, [[20, "web", ["sku"]]]]]
    case = replace(always(), persisting={"load_continues": partial(builtin_cases.continued_load, plan)},
                   business={"orders": lambda *_: orders_ok})
    pod = {"metadata": {"uid": "pod", "name": "shop-traffic"}, "status": {
        "phase": "Running", "containerStatuses": [{"name": "traffic", "containerID": "containerd://load",
                                                    "restartCount": int(mode == "restarted"),
                                                    "state": {"running": {}}}],
    }}

    def kube(*args, timeout):
        if "get" in args:
            return json.dumps({"items": [pod] if "app=shop-traffic" in args[5] else []})
        assert "exec" in args and fixture_runtime.TRAFFIC_RESULTS in args
        if mode in ("exec_error", "wrong_plan"):
            raise liveprobe_arm.KubectlError("kubectl exec failed")
        if mode == "timeout":
            raise TimeoutExpired("kubectl exec", 120)
        if mode == "bad_json":
            return "{"
        seed_clock = [context.seed, context.milestones["t0"]]
        if mode == "seed_mismatch_bad_rows":
            return json.dumps({"clock": [context.seed + 1, seed_clock[1]], "rows": [["invalid"]]})
        if mode == "bad_rows":
            return json.dumps({"clock": seed_clock, "rows": [["invalid"]]})
        # The quiet polls move settlement. Identify the second grading interval
        # by its 120 seconds of ticks plus the reader's 200-tick lookback.
        begin, end = map(int, args[-4:-2])
        if mode == "missing_files" or end - begin != 120 * 20 + 200:
            return "null"
        assert mode == "stopped_in_second_window"
        return json.dumps({"clock": seed_clock, "rows": [], "errors_5xx": 0})

    context = fixture_runtime.FixtureContext(case, kube, COPY_NAMESPACE, "run", 7, {}, {},
                                             clock=clock.time, sleep=clock.sleep)

    def fault(ctx, _):
        ctx.milestones["t0"] = ctx.clock()
        ctx.load_identity = ("pod", "containerd://load", 0)
        ctx.load_plan = [[0, [[20, "web", ["other-sku"]]]]] if mode == "wrong_plan" else plan

    monkeypatch.setattr(fair_run, "absence", lambda *_: None)
    monkeypatch.setattr(fair_run, "_fault", fault)
    monkeypatch.setattr(fair_run, "_clean_fixture", lambda *_: None)
    runner = copytest.CopyTest(tmp_path / "copy", fixture=lambda *_: context, clock=clock.time, sleep=clock.sleep)
    results = runner.run([case], [], [], manifest_hash="manifest", cleaned_at=clock.time(), seed=context.seed,
                         observe=0, timeout=60)

    trial, = results["trials"]
    assert trial["status"] == status
    assert results["cases"] == {case.name: "excluded" if status == "inconclusive" else "eligible"}
    windows = trial["grade"]["windows"]
    assert tuple(window["load"]["available"] for window in windows) == available
    assert all(not window["passed"] for window in windows)


def test_extractor_prices_both_sources_and_flags_unknown_usage():
    usage = {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10}
    product = {"core_runs": [{"id": 1, "model": "test", "provider_attempts": [{"usage": usage}]}],
               "application_attempts": [{"call_id": "a", "model": "test", "usage": usage},
                                        {"call_id": "b", "model": "test"}]}
    price = {"test": {"input": 2, "cached_input": 1, "output": 10}}
    result = extract.costs(product, price)
    assert result["known_by_source"] == {"core": 0.00028, "application": 0.00028}
    assert result["usd"] is None and result["unknown_usage"][0]["id"] == "b"
    marks = {"injection": 100, "cleaned": 200}
    row = extract.metrics({"valid": True, "slot_id": "B2-C1d-1", "rag": "off", "pair": 1, "order": 1,
                           "attempt": 1}, {"marks": marks, "product": product, "settled": True}, price)
    assert row["outcome_class"] == "operator needed"
    assert "| B2-C1d-1 | 1 | off | 1 | 1 | operator needed |" in extract.markdown([row])


def test_product_snapshot_probe_and_typed_write_projection():
    product = Mock()
    product.probe.return_value = {"run_id": "fake"}
    assert product_snapshot.snapshot(product, 7) == {
        "run_id": "fake", "application_jobs": [], "application_attempts": []}
    product.application_snapshot.assert_not_called()
    assert product.probe.call_args.args[-1] == 7
    from datetime import datetime, timezone
    action = SimpleNamespace(id=3, executed=True, status="succeeded", target="dev/Deployment/shop-stock",
                             type="scale_replicas", params={"replicas": 2}, before_snapshot={"uid": "original"})
    audit = SimpleNamespace(event="action_applied", detail={"action_id": 3, "applied": {"replicas": 2}},
                            ts=datetime.now(timezone.utc))
    assert product_snapshot._typed_actions([action], [audit])[0]["receipt"]["operation"]["replicas"] == 2


@pytest.mark.parametrize("legacy", ["--memory", "--memory-from", "--memory-sources"])
def test_kit_rejects_rag_with_memory_flags(legacy, monkeypatch, tmp_path, capsys):
    argument = {"--memory": [], "--memory-from": ["before"], "--memory-sources": ["verified-resolution"]}[legacy]
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C1", "--out", str(tmp_path),
                                     "--rag", "on", legacy, *argument])
    with pytest.raises(SystemExit) as error:
        liveprobe_arm.main()
    assert error.value.code == 2
    assert "cannot be combined" in capsys.readouterr().err


@pytest.fixture
def final_record_write(monkeypatch):
    published = Mock(wraps=fair_run.publish_json)
    monkeypatch.setattr(fair_run, "publish_json", published)
    yield
    assert [call.args[0].name for call in published.call_args_list] == ["fault-journal.json", "liveprobe.json"]


@pytest.mark.parametrize("rag,metrics_failure", [("off", None), ("on", None), ("on", "timeout"), ("on", "empty_counters"), ("on", "private"),
                                                  ("on", "insufficient_manifest"), ("on", "insufficient_pin")])
def test_live_kit_grades_and_records_before_clearing_fixture(rag, metrics_failure, tmp_path, monkeypatch, capsys,
                                                            final_record_write):
    clock = Clock()
    events = []
    definition = replace(always(),
                         fixture=lambda _: ([], []),
                         reservation=lambda _: (["dev/shop-stock"], []),
                         reference_remedy=Mock(side_effect=AssertionError))
    product = Mock()
    product.record.side_effect = lambda body: events.append(("store", body["verified"])) or {"record_id": 42}
    runner = Mock(reservation_id="run-id")
    runner.reserve.side_effect = lambda *_, owner: owner
    runner.start.return_value = {"incident_id": 7, "settled": True, "driver_state": "final",
                                 "outcome": {"kind": "auto_recovered"}}
    runner.request.return_value = {"settled": True, "rag_validation": {"valid": True},
                                  "rag_retrieval": {"general_documents": {"attempts": int(rag == "on")}}}
    mock_fault = Mock(side_effect=lambda context, _: context.record_injection()
                      or {"fault_in_place": True})
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_fault", mock_fault)
    monkeypatch.setattr(fair_run, "_clean_fixture", lambda _: events.append(("cleanup", True)))
    monkeypatch.setattr(fair_run, "operator_activity", lambda *_: [])
    monkeypatch.setattr(liveprobe_arm, "_api", lambda *_: {"audit": [], "events": []})
    monkeypatch.setattr(common_grader, "settle", lambda _, ctx, *_effects: {
        "ready": True, "at": ctx.clock(), "resources": {}})
    monkeypatch.setattr(fixture_runtime.FixtureContext, "load_window", lambda *_: {"passed": True, "errors_5xx": 0})
    insufficient = metrics_failure in ("insufficient_manifest", "insufficient_pin")
    if insufficient:
        definition = replace(definition, revision=2, business={"pool_available": lambda *_: common_grader.InsufficientObservation.BOUNDARY})
        errors = ["corpus_manifest_mismatch"] if metrics_failure == "insufficient_manifest" else []
        runner.request.return_value.update(rag_validation={"valid": not errors, "errors": errors},
                                           corpus_pin={"epoch_id": "epoch", "manifest_hash": series.digest({"documents": []}) if errors else "wrong"})
    elif metrics_failure:
        definition = replace(definition, business={"error_checks": builtin_cases.clean_errors})
        if metrics_failure == "empty_counters":
            from .test_grader_observation import empty_stock_counters
            queries = empty_stock_counters(monkeypatch, capsys, clock)
        else:
            monkeypatch.setattr(fixture_runtime.FixtureContext, "business_pods", lambda _: ({"stock": {}}, []))
            monkeypatch.setattr(liveprobe_arm, "health", Mock(side_effect=TimeoutExpired("kubectl exec", 14)))
    if metrics_failure == "private":
        monkeypatch.setattr(common_grader, "grade", Mock(side_effect=ValueError("private-remedy password=fake-secret")))
    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", lambda **_: runner)
    monkeypatch.setattr(liveprobe_arm, "collect", Mock())
    monkeypatch.setattr(fair_run, "snapshot", lambda *_: {
        "status": "recovery_review", "updated_at": 10_000, "plans": [], "application_jobs": [],
        "operator_activity": [],
        "actions": [{"status": "succeeded", "receipt": patch_receipt("prod", 10_000)}],
    })
    out = tmp_path / rag
    result = fair_run.run_live(definition, rag, out, seed=1, observe=0, product=product,
                               clock=clock.time, sleep=clock.sleep)
    persisted = json.loads((out / "liveprobe.json").read_text())
    attempt, = persisted["grader_diagnostics"]
    if insufficient:
        from .test_column_series import Harness
        h = Harness(tmp_path)
        h.epoch, h.manifest = "epoch", {"documents": []}
        expected = series.digest(h.manifest)
        if metrics_failure == "insufficient_manifest":
            # Isolate the validation error by using a matching pin in both receipts.
            assert runner.request.return_value["rag_validation"]["errors"] == ["corpus_manifest_mismatch"]
        assert persisted["invalid_reason"] == "observation_insufficient"
        assert common_grader.only_insufficient_observations(persisted["liveprobe_grade"])
        runner.request.assert_any_call("end", 180)
        for field in ("rag_validation", "rag_retrieval", "corpus_pin"):
            assert persisted[field] == runner.request.return_value[field]
        h.manager.state.update(manifest_hash=expected, epoch=h.epoch)
        h.registry["C1d"] = definition
        slot = next(slot for slot in series.slots("B2", 1) if slot["scenario"] == "C1d" and slot["rag"] == "on")
        off = next(series.slots("B2", 1))
        directory = off["slot_id"] + "-attempt-1"
        (h.out / directory).mkdir()
        artifacts.publish_json(h.out / directory / "liveprobe.json", {"marks": {"injection": 1, "deadline": 10801}})
        h.manager.state["attempts"].append({**off, "directory": directory, "valid": True, "run_cap_seconds": 10800})
        monkeypatch.setattr(h.manager, "_guard", Mock())
        monkeypatch.setattr(h.manager, "_verify_f7_checkpoint", Mock())
        def run_slot(_, rag, path, **kwargs):
            path.mkdir()
            artifacts.publish_json(path / "liveprobe.json", persisted)
            return persisted
        h.manager.run = Mock(side_effect=run_slot)
        with pytest.raises(RuntimeError, match="corpus manifest mismatch"):
            h.manager._run_slot({**slot, "column": "C1", "revision": 2})
        _, attempt = h.manager.state["attempts"]
        assert attempt["corpus_manifest_mismatch"] and attempt["invalid_reason"] == "observation_insufficient"
        assert h.manager.run.call_count == 1
        return
    if metrics_failure == "private":
        assert persisted["grader_error_code"] == attempt["error"]["message"] == "unclassified:ValueError"
        assert persisted["invalid_reason"] == artifacts.clean_text("private-remedy password=fake-secret")
        assert "private-remedy" not in json.dumps(attempt)
        assert "fake-secret" not in (out / "liveprobe.json").read_text()
        assert capsys.readouterr().err == ""
        return
    if metrics_failure:
        assert attempt["error"] == {"stage": "grade", "exception": "RuntimeError",
                                    "message": "metrics_unavailable",
                                    "check": {"group": "business", "name": "error_checks"}}
        window, = attempt["windows"]
        assert window["passed"] is None
        assert window["metrics"]["timed_out"] is (metrics_failure == "timeout")
        if metrics_failure == "empty_counters":
            metrics = window["metrics"]
            assert metrics["apps"]["shop-order"] == {"requests": 165, "errors_5xx": 0}
            assert metrics["apps"]["shop-stock"]["error"] == "business_counters_unavailable"
            assert metrics["pods"]["shop-stock-pod"] == {
                "last_success_offset_seconds": None, "failed_scrape": None, "scrape_gap": None}
        assert persisted["grader_error_code"] == "metrics_unavailable"
        assert capsys.readouterr().err == ""
        if metrics_failure == "empty_counters":
            assert any(app == "shop-stock" and metric.endswith("_count") for app, metric, *_ in queries), result.get("invalid_reason")
        assert result["invalid_reason"] == "common grader metrics unavailable"
        product.record.assert_not_called()
        assert events == [("cleanup", True)]
        return
    assert not result.get("invalid_reason") and result["settled"]
    assert runner.start.call_args.args[1]["rag"] == rag
    assert runner.start.call_args.args[1]["provider"] == "codex_cli"
    assert persisted["rag"] == rag and persisted["resolution"]["verified"]
    assert "grader_error_code" not in persisted
    grade = product.record.call_args.args[0]["grade"]
    assert grade["required_checks"] == {"business": ["orders", "remediation_settled"], "persisting": ["load", "seeded_load"]}
    assert "grader_diagnostics" not in json.dumps(product.record.call_args.args[0])
    assert persisted["liveprobe_grade"] == grade
    for diagnostic, window in zip(attempt["windows"], grade["windows"], strict=True):
        assert diagnostic["passed"] is window["passed"] is True
        for check in diagnostic["checks"]:
            assert check["value"] is window[check["group"]][check["name"]]
            assert check["observed_at"] == window["check_observed_at"][check["group"]][check["name"]]
            assert check["duration_seconds"] == 0
    for window in grade["windows"]:
        for group, checks in grade["required_checks"].items():
            assert set(window["check_observed_at"][group]) == set(checks)
    assert events == [("store", True), ("cleanup", True)]
    assert not (out / "fault-journal.json").exists()
    definition.reference_remedy.assert_not_called()


@pytest.mark.parametrize("failure,code_name", [
    (None, None), ("submit", "RuntimeError"), ("confirm-write", "RuntimeError"),
    ("settle", "OSError"), ("grade", "ValueError"), ("overrun", "RuntimeError"),
    ("metrics", "RuntimeError"), ("insufficient_pool", None), ("cleanup", "RuntimeError"),
    ("close", "BrokenPipeError"),
])
def test_positive_control_persists_grade_and_confirmed_write_metadata(tmp_path, monkeypatch, capsys, failure, code_name,
                                                                     final_record_write):
    clock = Clock()
    patch_marker = "synthetic-sealed-patch-line"
    operation_value = "synthetic-sealed-operation-value"
    code = {"id": "code-1", "at": clock.time() - 2, "completed_at": clock.time() - 1, "kind": "code",
            "status": "succeeded", "job_id": "job-1", "runner_job_id": 42,
            "diff": f"--- a/fixture.txt\n+++ b/fixture.txt\n@@ -1 +1 @@\n-before\n+{patch_marker}\n",
            "executed_patch_sha256": "a" * 64, "image_digest": "sha256:" + "b" * 64,
            "resource": {"kind": "Deployment", "namespace": liveprobe_arm.NS, "name": "fixture-app",
                         "uid": "test-app-uid", "diagnostic": patch_marker}}
    code["patch_sha256"] = sha256(code["diff"].encode()).hexdigest()
    operation = {"op": "patch", "patch": {"data": {"setting": operation_value}}}
    plan = {"id": "plan-1", "at": clock.time() - 1, "kind": "kubernetes", "operation": operation,
            "resource": {"kind": "ConfigMap", "namespace": liveprobe_arm.NS, "name": "fixture-config",
                         "uid": "test-config-uid"}, "fields": {"/data/setting": operation_value},
            "status": {"detail": operation_value}}
    fields = {**plan, "id": "plan-2"}
    fields.pop("operation")
    rule = {"database": operation_value}
    hba = {"id": "hba-1", "at": clock.time(), "kind": "hba", "rule": rule, "position": 1,
           "resource": {"kind": "Pod", "namespace": liveprobe_arm.NS, "name": "fixture-db", "uid": "test-db-uid"}}

    def control(_):
        if failure == "submit":
            raise RuntimeError(f"control failed on {operation_value}")
        if failure == "confirm-write":
            return receipts.Remediation(clock.time(), ())
        return receipts.Remediation(clock.time(), (plan, code, fields, hba))

    def settle(_, context, effects, at):
        assert effects == (code, plan, fields, hba)
        if failure == "settle":
            raise OSError(f"control settlement failed on {operation_value}")
        return {"ready": True, "at": at, "resources": {"Deployment/fixture-app": True},
                "mechanism": {"caller_config": operation_value}}

    def cleanup(_):
        if failure == "cleanup":
            raise RuntimeError(f"control cleanup failed on {operation_value}")

    definition = replace(always(), fixture=lambda _: ([], []), reservation=lambda _: ([], []),
                         positive_control=control, reference_remedy=Mock(side_effect=AssertionError))
    if failure == "overrun":
        started, joining = Event(), Event()
        shutdown = common_grader.ThreadPoolExecutor.shutdown

        def slow_probe(*_):
            started.set()
            assert joining.wait(2)
            clock.sleep(136)
            return True

        def reach_deadline(tasks, **_):
            assert started.wait(2)
            clock.sleep(14)
            return set(), tasks

        def join(pool, **kwargs):
            joining.set()
            return shutdown(pool, **kwargs)

        monkeypatch.setattr(common_grader, "wait", reach_deadline)
        monkeypatch.setattr(common_grader.ThreadPoolExecutor, "shutdown", join)
        definition = replace(definition, business={"slow_probe": slow_probe})
    elif failure == "metrics":
        definition = replace(definition, business={"error_checks": builtin_cases.clean_errors})
    elif failure == "insufficient_pool":
        definition = replace(definition, business={"pool_available": lambda *_: common_grader.InsufficientObservation.BOUNDARY})
    product = Mock()
    product.cli.return_value = {"settled": True}
    runner = Mock(process=None)
    runner.reserve.side_effect = lambda *_, owner: owner
    if failure == "close":
        runner.close.side_effect = BrokenPipeError(f"closing driver failed on {operation_value}")
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_fault", lambda *_: {"fault_in_place": True})
    monkeypatch.setattr(fair_run, "_clean_fixture", cleanup)
    monkeypatch.setattr(fair_run, "_owned_reservation", lambda *_: {"present": True, "incidents": []})
    monkeypatch.setattr(common_grader, "settle", settle)
    if failure == "grade":
        monkeypatch.setattr(common_grader, "grade", Mock(side_effect=ValueError(f"grade failed on {operation_value}")))
    monkeypatch.setattr(fixture_runtime.FixtureContext, "load_window", lambda *_: {"passed": True})
    if failure == "metrics":
        from .test_grader_observation import empty_stock_counters
        empty_stock_counters(monkeypatch, capsys, clock)
        monkeypatch.setattr(fixture_runtime.FixtureContext, "load_window", lambda *_: {
            "expected": 12, "observed": 12, "errors_5xx": 0, "passed": True})
    else:
        monkeypatch.setattr(fixture_runtime.FixtureContext, "metrics_window", lambda *_: (True, []))
    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", lambda **_: runner)
    monkeypatch.setattr(liveprobe_arm, "collect", Mock())
    monkeypatch.setitem(series.CASES, "B2", (definition.name,))

    out = tmp_path / f"control-{definition.name}"
    expectation = pytest.raises(RuntimeError, match="^positive_control_cleanup_unverified$") if failure == "close" else nullcontext()
    with expectation:
        fair_run.run_live(definition, "off", out, seed=1, observe=0, product=product, control=True,
                          clock=clock.time, sleep=clock.sleep)

    raw = (out / "liveprobe.json").read_text()
    assert patch_marker not in raw
    assert operation_value not in raw
    row = json.loads(raw)
    stderr = capsys.readouterr().err
    if failure == "grade":
        assert row["grader_diagnostics"][0]["error"]["message"] == "unclassified:ValueError"
        assert operation_value not in stderr
    if failure == "insufficient_pool":
        assert row["invalid_reason"] == "observation_insufficient"
        grade = row["positive_control"]["grade"]
        assert grade["verified"] is False
        for window in grade["windows"]:
            assert window["observation_insufficient"]["business"] == {"pool_available": "ambiguous_window_boundary"}
        return
    if failure == "metrics":
        attempt, = row["grader_diagnostics"]
        assert row["grader_error_code"] == attempt["error"]["message"] == "metrics_unavailable"
        assert attempt["error"]["check"] == {"group": "business", "name": "error_checks"}
        window, = attempt["windows"]
        assert window["load"] == {"expected": 12, "observed": 12, "errors_5xx": 0}
        assert window["metrics"]["pods"]["shop-stock-pod"]["last_success_offset_seconds"] is None
        assert row["invalid_reason"] == "positive_control_failed"
        product.record.assert_not_called()
        return
    if failure == "overrun":
        attempt, = row["grader_diagnostics"]
        first, missed = attempt["windows"]
        assert missed["seconds"] == 300 and missed["started_at"] == first["due_at"] + 150
        assert first["duration_seconds"] == 150 and first["overrun_seconds"] == 136
        assert first["last_observation_after_deadline_poll_seconds"] == 136
        assert first["running_at_deadline"] == [{"group": "business", "name": "slow_probe"}]
        assert first["passed"] is False and missed["passed"] is None
        message = "missed_window_plus_5"
        assert attempt["error"] == {"stage": "grade", "exception": "RuntimeError", "message": message}
        assert row["invalid_reason"] == "positive_control_failed"
        assert row["grader_error_code"] == message
        assert stderr == "positive-control failure: stage=grade exception=RuntimeError\n"
        return
    if failure == "close":
        assert row["settled"] and "cleanup_error" not in row and "invalid_reason" not in row
        assert stderr == f"positive-control failure: stage=cleanup exception={code_name}\n"
        return
    if failure:
        assert row["invalid_reason"] == ("cleanup_unverified" if failure == "cleanup" else "positive_control_failed")
        assert row.get("cleanup_error") == ("positive_control_cleanup_unverified" if failure == "cleanup" else None)
        assert row["settled"] is (failure != "cleanup")
        assert stderr == f"positive-control failure: stage={failure} exception={code_name}\n"
        return
    assert stderr == ""
    control_record = row["positive_control"]
    assert control_record["grade"]["verified"]
    assert control_record["grade"]["settlement"] == {
        "ready": True, "at": 10_000, "resources": {"Deployment/fixture-app": True}}
    assert control_record["receipts"] == [
        {**{key: code[key] for key in ("id", "at", "completed_at", "kind", "status", "job_id", "runner_job_id",
                                       "patch_sha256", "executed_patch_sha256")},
         "resource": {key: code["resource"][key] for key in ("kind", "namespace", "name", "uid")}},
        {**{key: plan[key] for key in ("id", "at", "kind", "resource")},
         "op": "patch", "operation_sha256": preflight.digest(operation)},
        {**{key: fields[key] for key in ("id", "at", "kind", "resource")},
         "operation_sha256": preflight.digest(fields["fields"])},
        {**{key: hba[key] for key in ("id", "at", "kind", "resource")},
         "op": "hba_rule", "operation_sha256": preflight.digest({"rule": rule, "position": 1})},
    ]
    reader = series.Series({}, tmp_path, product=product, run=Mock(side_effect=AssertionError), clock=clock.time)
    reader._controls()
    assert reader.state["cleaned_at"] == row["marks"]["cleaned"]
    reader.run.assert_not_called()
    product.record.assert_not_called()
    definition.reference_remedy.assert_not_called()


@pytest.mark.parametrize("mode", ["recovered", "delayed_recovery", "capped", "grading_cap", "external", "changed_hint",
                                  "late_receipt", "late_audit", "stranded", "grade_file_stop", "grade_callback_stop",
                                  "grade_stop_race", "grade_signal", "cap_final_signal", "cap_summary_signal",
                                  "cap_summary_error", "application_handoff", "application_handoff_on", "application_failed",
                                  "application_handoff:model_timeout", "application_handoff:analysis_internal_error",
                                  "planned_on", "planned_off", "interrupted_child_first", "interrupted_lost_dispatch", "interrupted_lost_child_first",
                                  "settle_before_watch", "interrupted_preanalysis", "interrupted_preanalysis_operator",
                                  "interrupted_activity_timeout", "interrupted_lost_twice", "interrupted_lost_permanently",
                                  "recovered_before_cap", "recovered_after_activity_retry", "verified_before_commit", "verified_after_commit", "interrupted_operator_stop",
                                  "interrupted_cap", "interrupted_cap_extra", "interrupted_cap_answer",
                                  "interrupted_foreign_stop", "interrupted_foreign_audit", "interrupted_late_stop", "interrupted_safety"])
def test_fair_operator_v2_through_series(tmp_path, monkeypatch, mode, final_record_write):
    mode, _, handoff_code = mode.partition(":")
    handoff_code = handoff_code or "evaluation_stopped"
    clock = Clock()
    slot = next(series.slots("A", 1))
    base = "/api/incidents/7"
    namespace = liveprobe_arm.NS
    identity = ("Deployment", namespace, "shop-stock")
    resource = {"kind": identity[0], "namespace": namespace, "name": identity[2], "uid": None}
    fixture = {"kind": identity[0], "metadata": {"name": identity[2]}}
    events, decisions, activity, audits, feed = [], [], [], [], []
    hints, state = {}, {"round": 0, "created": False, "reserved": False, "recovered_at": None}
    idle = {"state": "awaiting_operator_idle", "settled": True, "idle_position": ["waiting", 1, 1]}
    reference = Mock(side_effect=AssertionError("case-author remedy must never run"))
    plan_hash = "a" * 64
    grading_cap = mode in {"grading_cap", "cap_final_signal", "cap_summary_signal", "cap_summary_error"}
    capped = grading_cap or mode == "capped"
    run_cap = 730 if grading_cap else {"delayed_recovery": 1_400, "late_receipt": 1_200,
                                       "late_audit": 1_200}.get(mode, 1_100)

    def setup(context):
        assert state["reserved"]
        context.fixture_created = state["created"] = True
        context.baseline.created[identity] = "original"
        clock.sleep(23)

    def inject(context):
        context.record_injection()
        events.append(("inject", clock.time()))

    def confirm(_context):
        clock.sleep(17)
        return {"fault_in_place": True}

    stop_requested = Event()

    def orders(context, window):
        if mode == "grade_file_stop":
            (path / "SAFETY_STOP").touch()
            context.check_stop()
        if mode == "grade_callback_stop":
            stop_requested.set()
            context.check_stop()
        passed = mode != "capped" or window.seconds == 180
        if mode == "delayed_recovery" and state["round"] == 8 and window.seconds == 300:
            passed = False
        if mode == "late_receipt" and "end" in events:
            passed = False
        if mode == "late_audit" and "end" in events and window.seconds == 300:
            feed.append({"kind": "operator_message", "actor": fair_run.SUBJECT, "seq": 2})
        events.append(("window", window.seconds, passed))
        return passed

    case = replace(always(slot["scenario"]), fixture=lambda _: ([fixture], []), setup=setup,
                   fault_schedule=inject, confirm_fault=confirm,
                   reservation=lambda _: ([f"{namespace}/shop-stock"], [{**resource, "fields": ["/spec/replicas"]}]),
                   business={"orders": orders}, reference_remedy=None if mode == "recovered" else reference)

    def reserve(_workload, _resources, *, owner):
        state["reserved"] = True
        runner.reservation_id = owner
        return owner

    def release():
        assert not state["created"] and state["reserved"]
        state["reserved"] = False
        events.append("release")

    def stop():
        events.append(("write_stop", clock.time()))
        return 7

    def request(command, _timeout):
        events.append(command)
        if command == "end":
            if mode == "settle_before_watch":
                cap_watch.cap_request_id, cap_watch.reservation_id = runner.cap_request_id, runner.reservation_id
                monkeypatch.setattr(liveprobe_arm, "k", lambda *a, **kw: json.dumps({
                    "run_id": runner.reservation_id, "incident_id": 7, "stopped": True, "dispatch_settled": True,
                    "cap_fence_id": None, "cap_withdrawn_at": None}))
                cap_watch._fence_before_cap()
                runner._cap_fence_started = True
                runner.noncap_stop_incident = cap_watch.noncap_stop_incident
            if mode in ("recovered_before_cap", "recovered_after_activity_retry", "verified_before_commit"):
                if mode == "recovered_after_activity_retry":
                    runner._cap_fence_started = True
                runner.cap_withdrawn_at = clock.time() + 1
                runner.confirmed_cap_fence.return_value = runner.cap_request_id
                activity.append({"kind": "incident_stopped", "actor": "liveprobe", "cap_fence_id": runner.cap_request_id})
            if mode == "interrupted_late_stop":
                activity.append({"kind": "incident_stop_requested", "actor": fair_run.SUBJECT})
            if mode in ("interrupted_child_first", "interrupted_lost_child_first"):
                activity.append({"kind": "incident_stopped", "actor": "liveprobe",
                                 "cap_fence_id": cap_watch.confirmed_cap_fence(7)})
            if capped:
                assert ("write_stop", 10_023 + run_cap) in events
            return {"settled": True, "rag_validation": {"valid": True}}
        state["round"] += 1
        if mode == "stranded":
            return idle
        if state["round"] == 8:
            if mode in ("verified_before_commit", "verified_after_commit"):
                runner._cap_fence_started = True
            state["recovered_at"] = clock.time()
        return {"settled": True, "state": "final" if state["round"] in (2, 8) else "waiting"}

    def api(path, body=None, *, before_write=lambda: None):
        index = state["round"]
        if mode == "stranded":
            from urllib.error import HTTPError
            if body is not None:
                raise HTTPError(path, 409, "unavailable", {}, None)
            return {"audit": [], "events": [], "incident": {"status": "awaiting_operator", "status_reason": "waiting"}}
        if body is not None:
            before_write()
            decisions.append((path, body, clock.time()))
            if path.endswith("/reinvestigate"):
                run_id = 70 + index
                audits.append({"event": "reinvestigation_claimed", "actor": fair_run.SUBJECT,
                               "detail": {"trigger": "operator", "run_id": run_id}})
                hints[str(run_id)] = "changed" if mode == "changed_hint" else body["message"]
                return {"run_id": run_id}
            if path.endswith("/confirm"):
                feed.append({"kind": "command_confirmed", "actor": "liveprobe", "detail": {"command_id": 81}})
            elif path.startswith("/api/actions/"):
                audits.append({"event": "action_approved", "actor": fair_run.SUBJECT, "detail": {"action_id": 82}})
            elif path.startswith("/api/plans/"):
                activity.append({"kind": "approve_plan", "actor": fair_run.SUBJECT, "id": 83,
                                 "plan_sha256": body["plan_sha256"]})
            else:
                activity.append({"kind": "answer", "actor": fair_run.SUBJECT, "id": int(path.split("/")[-2]),
                                 "answer": body["answer"]})
                if mode == "external":
                    feed.append({"kind": "operator_message", "actor": fair_run.SUBJECT, "seq": 1})
            return {}
        if path == base:
            evidence = [{"id": idx, "source": source, "payload": {"finding": source}} for idx, source in enumerate(
                ["previous_logs", "caller_logs", "db_activity"][:index])]
            return {"audit": audits, "evidence": evidence,
                    "actions": [{"id": 82, "status": "pending_approval"}] if index == 6 else []}
        if path.startswith(f"{base}/events?"):
            return {"events": feed}
        if path == f"{base}/commands":
            return {"items": [{"id": 81, "status": "awaiting_confirmation", "plan_sha256": plan_hash,
                               "actor": "liveprobe"}] if index == 5 else []}
        assert path == f"{base}/plans"
        if index == 7:
            return {"plans": [{"id": 83, "status": "awaiting_approval", "origin": "reinvestigate",
                               "plan_sha256": plan_hash}]}
        if index < 5:
            question = {"id": 10 + index, "status": "open", "reason_code": "unknown"}
            if index == 3:
                question.update(reason_code="suspected_code_defect")
            if index == 4:
                question.update(answer_options=["Proceed with the proposal"])
            return {"questions": [question]}
        return {}

    def snapshot(*_):
        at = state["recovered_at"]
        current = [patch_receipt("live-write", at, namespace)] if at is not None else []
        if mode in {"late_receipt", "late_audit"} and "end" in events:
            current.append(patch_receipt("late-live-write", clock.time(), namespace))
        terminal = ({"terminal_application": {"state": mode.removeprefix("application_").removesuffix("_on"),
                                               "code": handoff_code}} if mode.startswith("application_") else {})
        if mode in ("interrupted_child_first", "interrupted_lost_child_first") and cap_watch._cap_fence_started:
            terminal = {"terminal_application": {"state": "handoff", "code": "evaluation_stopped"}}
        if mode.startswith("planned_") and at is not None:
            terminal = {"terminal_application": {"state": "handoff", "code": None, "verified_finish": True}}
        return {**terminal, "status": "recovery_review" if at is not None else "open", "updated_at": at,
                "plans": [], "application_jobs": [], "operator_activity": list(activity),
                "actions": [{"status": "succeeded", "receipt": row} for row in current]}

    def delete(kind, ns, name, uid):
        assert (kind, ns, name) == identity and uid == "original"
        assert "end" in events and state["created"] and state["reserved"]
        state["created"] = False
        events.append("cleanup")

    def product_cli(command, *args, stdin=None):
        if command == "mark-run":
            assert args == ("--run-id", runner.reservation_id, "--flag", "invalid")
            events.append("invalid")
            return {"run_id": args[1], "invalid": True}
        assert command == "record-resolution" and state["created"] and state["reserved"]
        body = json.loads(stdin)
        assert [window["offset_minutes"] for window in body["grader_windows"]] == [3, 5]
        assert all(row["passed"] for window in body["grader_windows"]
                   for group in window["observations"].values() for row in group)
        events.append("F6")
        if mode == "recovered_after_activity_retry":
            activity_reader = Mock(side_effect=[TimeoutError("activity timed out"), list(activity)])
            monkeypatch.setattr(fair_run, "operator_activity", activity_reader)
        return {"record_id": 42, "run_id": body["run_id"], "incident_id": body["incident_id"],
                "receipt_hash": body["receipt_hash"], "verified": True}

    interrupted = mode.startswith("interrupted_")
    runner = Mock()
    if interrupted or mode == "settle_before_watch":
        cap_watch = liveprobe_arm.CompoundDriver(timeout_s=3600)
        runner.confirmed_cap_fence = lambda iid: cap_watch.confirmed_cap_fence(iid)
    runner.reserve.side_effect, runner.release.side_effect = reserve, release
    runner.request.side_effect, runner.stop_writes.side_effect = request, stop
    runner.start.return_value = {"incident_id": 7, "settled": True, "state": "waiting"}
    if mode == "stranded":
        runner.start.return_value = {"incident_id": 7, **idle}
    product = Product(Mock())
    product.cli = Mock(side_effect=product_cli)
    def probe(script, *_):
        if script == fair_run.VERIFICATION_TIME:
            value = {"at": clock.time(), "fence": None}
            if mode == "verified_after_commit":
                runner.cap_withdrawn_at = clock.time() - 1
                runner.confirmed_cap_fence.return_value = runner.cap_request_id
                value["fence"] = runner.cap_request_id
            return value
        return dict(hints)
    product.probe = Mock(side_effect=probe)
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "absence", lambda *_: None if not state["created"] else pytest.fail("fixture remains"))
    monkeypatch.setattr(fair_run, "snapshot", snapshot)
    monkeypatch.setattr(fair_run, "operator_activity", lambda *_: list(activity))
    monkeypatch.setattr(liveprobe_arm, "_api", api)
    monkeypatch.setattr(liveprobe_arm, "_delete_fixture", delete)
    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", lambda **_: runner)
    monkeypatch.setattr(liveprobe_arm, "collect", Mock())
    monkeypatch.setattr(fixture_runtime.FixtureContext, "start_load", lambda ctx: ctx.milestones.update(t0=clock.time()))
    monkeypatch.setattr(fixture_runtime.FixtureContext, "load_window", lambda *_: {"passed": True})
    monkeypatch.setattr(fixture_runtime.FixtureContext, "metrics_window", lambda *_: (True, []))
    monkeypatch.setattr(fixture_runtime.FixtureContext, "resource_list", lambda *_: [])
    monkeypatch.setattr(common_grader, "settle", lambda _, ctx, _effects, at: {
        "ready": True, "at": max(at, ctx.clock()), "resources": {}})

    out = tmp_path / "series"
    run = partial(fair_run.run_live, clock=clock.time, sleep=clock.sleep)
    manager = series.Series({"run_cap_seconds": run_cap, "observe_seconds": 15, "fence_margin_seconds": 87,
                             "evaluation_settings_baseline": {"evaluation_config_hash": "a" * 64}},
                            out, {case.name: case}, product,
                            run=run, absent=fair_run.absence, clock=clock.time, sleep=clock.sleep)
    manager._guard = Mock()
    path = out / f"{slot['slot_id']}-attempt-1"
    stop_modes = {"grade_file_stop", "grade_callback_stop", "grade_stop_race", "grade_signal"}
    if interrupted:
        def replay(iid, _driver, *, rounds, check_activity, recovered, deadline, **_kwargs):
            for n in range(0 if mode.startswith("interrupted_preanalysis") else 39):
                run_id = 2021 + n
                hint = operator_policy.HINTS[n % len(operator_policy.HINTS)][1]
                rounds.append({"decision_status": "accepted", "decision": {"kind": "reinvestigate", "answer": hint},
                               "receipt": {"run_id": run_id}})
                audits.append({"event": "reinvestigation_claimed", "actor": fair_run.SUBJECT,
                               "detail": {"trigger": "operator", "run_id": run_id}})
                hints[str(run_id)] = hint
            check_activity()
            clock.now = deadline - 90
            cap_watch.reservation_id = runner.reservation_id
            cap_watch.cap_request_id = runner.cap_request_id
            def fence_reply(*args, **_):
                if mode.startswith("interrupted_lost"):
                    assert args[-1] == series.read(path / "fault-journal.json")["cap_request_id"]
                    state["fence_calls"] = state.get("fence_calls", 0) + 1
                    state.setdefault("fence_id", args[-1])
                    if (state["fence_calls"] == 1 or mode == "interrupted_lost_permanently"
                            or mode == "interrupted_lost_twice" and state["fence_calls"] == 2):
                        raise TimeoutError("response lost while dispatch was in flight")
                    assert args[-1] == state["fence_id"]
                state["fence_id"] = args[-1]
                return json.dumps({"run_id": cap_watch.reservation_id, "stopped": True, "cap_fence_id": args[-1],
                                   "cap_withdrawn_at": clock.time(), "dispatch_settled": True,
                                   "incident_id": iid + 1 if mode == "interrupted_foreign_stop" else iid})
            monkeypatch.setattr(liveprobe_arm, "k", fence_reply)
            cap_watch._fence_before_cap()
            runner._cap_fence_started = True
            if rounds:
                audits.append({"event": "reinvestigation_interrupted", "actor": "liveprobe",
                               "detail": {"run_id": 2059, "question_id": 319}})
            if mode == "interrupted_activity_timeout":
                monkeypatch.setattr(fair_run, "operator_activity", Mock(side_effect=TimeoutError("activity read timed out")))
            if mode in ("interrupted_child_first", "interrupted_lost_child_first"):
                recovered({"settled": True})
                pytest.fail("terminal child outran the cap")
            activity.append({"kind": "incident_stopped" if rounds else "incident_stopped_before_start", "actor": "liveprobe",
                             "cap_fence_id": "other-fence" if mode == "interrupted_foreign_audit" else state["fence_id"]})
            if mode in ("interrupted_operator_stop", "interrupted_preanalysis_operator"):
                activity.append({"kind": "incident_stop_requested", "actor": fair_run.SUBJECT})
            if mode == "interrupted_cap_extra":
                audits.append({"event": "reinvestigation_claimed", "actor": fair_run.SUBJECT,
                               "detail": {"trigger": "operator", "run_id": 2060}})
            if mode == "interrupted_cap_answer":
                activity.append({"kind": "answer", "actor": fair_run.SUBJECT, "id": 320, "answer": "extra"})
            if mode == "interrupted_safety":
                stop_requested.set()
            check_activity()
            pytest.fail("interrupted run continued")

        monkeypatch.setattr(operator_policy, "operate", replay)
    if mode == "grade_stop_race":
        observed_stops = []

        def concurrent_stop_checks(_, context, **kwargs):
            checking_file, resume = Event(), Event()
            exists = Path.exists

            def pause_file_check(file):
                present = exists(file)
                if file == path / "SAFETY_STOP":
                    checking_file.set()
                    assert resume.wait(5)
                return present

            with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
                patch.setattr(Path, "exists", pause_file_check)
                pending = pool.submit(context.safety_stop)
                try:
                    assert checking_file.wait(5)
                    stop_requested.set()
                    context.check_stop()
                finally:
                    stop_requested.clear()
                    resume.set()
                    observed_stops.append(pending.result())

        monkeypatch.setattr(common_grader, "grade", concurrent_stop_checks)
    if mode == "grade_signal":
        monkeypatch.setattr(common_grader, "grade", lambda *a, **kw: signal.raise_signal(signal.SIGTERM))
    if mode in stop_modes or capped:
        stderr = Mock()
        monkeypatch.setattr(fair_run, "print", stderr, raising=False)

    if mode == "cap_final_signal":
        write = fair_run.publish_json

        def interrupt_final_write(file, record):
            write(file, record)
            if file.name == "liveprobe.json":
                signal.raise_signal(signal.SIGTERM)

        monkeypatch.setattr(fair_run, "publish_json", interrupt_final_write)
        with pytest.raises(fair_run.SafetyStop):
            run(case, "off", path, seed=1, observe=15, run_cap=run_cap, product=product)
        row = series.read(path / "liveprobe.json")
        assert row["outcome"] == row["invalid_reason"] == operator_policy.UNRECOVERED_WITHIN_CAP
        assert events[-4:] == [("write_stop", 10_023 + run_cap), "end", "cleanup", "release"]
    elif mode in stop_modes:
        run(case, "off", path, seed=1, observe=15, run_cap=run_cap, product=product,
            safety_stop=stop_requested.is_set)
        row = series.read(path / "liveprobe.json")
        assert row["invalid_reason"] == fair_run.SAFETY_STOP and "outcome" not in row
        assert row["settled"] and not state["reserved"]
        runner.stop_writes.assert_called_once_with()
        assert events[-4:] == [("write_stop", row["marks"]["cleaned"]), "end", "cleanup", "release"]
        if mode == "grade_stop_race":
            assert observed_stops == [True] and runner.safety_stop()
    elif interrupted:
        run(case, "off", path, seed=1, observe=15, run_cap=run_cap, product=product, safety_stop=stop_requested.is_set)
        saved = series.read(path / "liveprobe.json")
        assert len(saved["rounds"]) == (0 if mode.startswith("interrupted_preanalysis") else 39)
        if mode == "interrupted_lost_permanently":
            assert saved["invalid_reason"] == "cap_unconfirmed" and not saved["settled"]
            assert state["reserved"] and (path / "fault-journal.json").exists()
            assert all(action not in events for action in ("end", "cleanup", "release", "invalid"))
            manager.run = Mock(side_effect=AssertionError("unexpected retry"))
            with pytest.raises(RuntimeError, match="cap_unconfirmed"):
                manager._run_slot(slot)
            assert len(manager.state["attempts"]) == 1
            manager.run.assert_not_called()
            return
        assert saved["settled"]
        assert saved["cap_request_id"] == state["fence_id"]
        if mode in ("interrupted_cap", "interrupted_child_first", "interrupted_lost_dispatch", "interrupted_lost_child_first", "interrupted_lost_twice",
                    "interrupted_preanalysis", "interrupted_activity_timeout"):
            assert saved["invalid_reason"] == operator_policy.UNRECOVERED_WITHIN_CAP
            assert saved["outcome"] == saved["invalid_reason"]
            manager.run = Mock(side_effect=AssertionError("unexpected retry"))
            with pytest.raises(RuntimeError, match="restart from Phase A"):
                manager._run_slot(slot)
            assert manager.state["status"] == "product_defect" and len(manager.state["attempts"]) == 1
            manager.run.assert_not_called()
            if mode == "interrupted_activity_timeout":
                assert saved["confirmed_cap_id"] == saved["cap_request_id"]
                assert saved["activity_verification"] == "pending" and "activity unverified" in manager.state["blocked"]
        else:
            expected = fair_run.SAFETY_STOP if mode == "interrupted_safety" else "external_operator_intervention"
            assert saved["invalid_reason"] == expected and "outcome" not in saved
    elif mode.startswith("application_"):
        row = run(case, "on" if mode.endswith("_on") else "off", path, seed=1, observe=15, run_cap=run_cap, product=product)
        saved = series.read(path / "liveprobe.json")
        assert saved["invalid_reason"] == saved["grader_error_code"] == f"{mode.removesuffix('_on')}:{handoff_code}"
        assert row["settled"] and not row["rounds"]
        runner.stop_writes.assert_called_once_with()
        assert events[-4:] == [("write_stop", row["marks"]["cleaned"]), "end", "cleanup", "release"]
    elif mode.startswith("planned_"):
        row = run(case, mode.split("_")[1], path, seed=1, observe=15, run_cap=run_cap, product=product)
        assert row["resolution"]["verified"] and "invalid_reason" not in row
        assert list(row["liveprobe_receipts"]) == [patch_receipt("live-write", state["recovered_at"], namespace)]
    elif mode == "stranded":
        with pytest.raises(RuntimeError, match="liveprobe_stranded"):
            manager._run_slot(slot)
        attempt, = series.read(out / "series.json")["attempts"]
        assert attempt["invalid_reason"] == "liveprobe_stranded" and attempt["valid"] is False
        assert series.read(out / "series.json")["blocked"].endswith("liveprobe_stranded")
        assert events[-4:] == ["end", "cleanup", "release", "invalid"]
        assert not state["created"] and not state["reserved"]
        assert series.read(path / "liveprobe.json")["invalid_reason"] == "liveprobe_stranded"
        assert state["round"] == 10
    elif capped:
        if mode == "cap_summary_signal":
            monkeypatch.setattr(common_grader, "window_diagnostics", lambda _: signal.raise_signal(signal.SIGTERM))
            with pytest.raises(fair_run.SafetyStop, match="operator_safety_stop"):
                manager._run_slot(slot)
            saved = series.read(path / "liveprobe.json")
            assert saved["outcome"] == saved["invalid_reason"] == operator_policy.UNRECOVERED_WITHIN_CAP
            assert "grader_error_code_diagnostics" not in saved
            manager.run = Mock(side_effect=AssertionError("resume must reuse the saved attempt"))
        elif mode == "cap_summary_error":
            # Window summaries are complete when error classification starts.
            monkeypatch.setattr(fair_run, "_grade_error", Mock(side_effect=ValueError("private summary detail")))
        with pytest.raises(RuntimeError, match="restart from Phase A"):
            manager._run_slot(slot)
        assert series.read(out / "series.json")["status"] == "product_defect"
        attempt, = manager.state["attempts"]
        assert attempt["valid"] is False and attempt["outcome"] == "unrecovered_within_cap"
        assert events[-5:] == [("write_stop", 10_023 + run_cap), "end", "cleanup", "release", "invalid"]
        windows = [event for event in events if isinstance(event, tuple) and event[0] == "window"]
        assert windows == [("window", 180, True), *([] if grading_cap else [
            ("window", 300, False), ("window", 180, True),
        ])]
        if grading_cap:
            record = series.read(path / "liveprobe.json")
            assert record["invalid_reason"] == operator_policy.UNRECOVERED_WITHIN_CAP
            assert record["outcome"] == operator_policy.UNRECOVERED_WITHIN_CAP
            runner.stop_writes.assert_called_once_with()
            if mode == "cap_summary_signal":
                manager.run.assert_not_called()
            if mode == "cap_summary_error":
                assert record["grader_error_code_diagnostics"] == "summary_failed"
            if mode in {"cap_summary_error", "cap_summary_signal"}:
                assert "grader_diagnostics" not in record and "grader_error_code" not in record
                assert record["incident_id"] == 7 and record["run_id"] == runner.reservation_id
        assert len(list(out.glob("*-attempt-*"))) == 1
    elif mode == "verified_after_commit":
        row = run(case, "off", path, seed=1, observe=15, run_cap=run_cap, product=product)
        assert row["outcome"] == row["invalid_reason"] == operator_policy.UNRECOVERED_WITHIN_CAP
    elif mode not in {"recovered", "delayed_recovery", "recovered_before_cap", "recovered_after_activity_retry", "verified_before_commit", "settle_before_watch"}:
        row = run(case, "off", path, seed=1, observe=15, run_cap=run_cap, product=product)
        assert row["invalid_reason"] == ("liveprobe_recovery_unverified" if mode == "late_receipt"
                                          else "external_operator_intervention")
        assert "F6" not in events
        if mode == "external":
            assert "drive" not in events
        if mode == "changed_hint":
            assert events.count("drive") == 2
    else:
        manager._run_slot(slot)
        attempt, = manager.state["attempts"]
        assert attempt["valid"] is True
        row = series.read(path / "liveprobe.json")
        assert [r["decision"]["kind"] for r in row["rounds"][:8]] == [
            "answer", "answer", "reinvestigate", "approve_code_fix", "approve_option", "confirm_command",
            "approve_action", "approve_plan",
        ]
        assert decisions[:3] == [
            (f"{base}/questions/10/answer", {"answer": operator_policy.HINTS[0][1]}, 10_115),
            (f"{base}/questions/11/answer", {"answer": operator_policy.HINTS[1][1]}, 10_175),
            (f"{base}/reinvestigate", {"question_id": 12, "request_id": "evaluation-operator-3",
                                      "message": f"{operator_policy.NOT_RECOVERED} {operator_policy.HINTS[2][1]}"}, 10_235),
        ]
        assert events[-6:] == [("window", 180, True), ("window", 300, True), "end", "F6", "cleanup", "release"]
        if mode == "delayed_recovery":
            assert [event for event in events if isinstance(event, tuple) and event[0] == "window"] == [
                ("window", 180, True), ("window", 300, False), ("window", 180, True), ("window", 300, True),
            ]
            assert len(row["rounds"]) == 9
        else:
            assert len(row["rounds"]) == 8
        if mode == "recovered_after_activity_retry":
            assert fair_run.operator_activity.call_count == 2
            assert "activity_verification" not in row and "outcome" not in row
        resolution = row["resolution"]
        assert resolution["verified"] and resolution["source"] == "liveprobe"
        assert resolution["receipts"] == row["liveprobe_receipts"] == [
            patch_receipt("live-write", state["recovered_at"], namespace)]
    if mode in stop_modes or capped:
        stderr.assert_not_called()
    row = series.read(path / "liveprobe.json")
    assert row["settled"] and not (path / "fault-journal.json").exists()
    assert row["marks"]["deadline"] == row["marks"]["injection"] + run_cap == 10_023 + run_cap
    assert row["timing"]["t0"] == 10_040
    assert runner.deadline == row["marks"]["deadline"]
    if mode in {"recovered", "delayed_recovery", "capped", "grading_cap"}:
        assert runner.config_hash == "a" * 64
    assert not state["created"] and not state["reserved"]
    reference.assert_not_called()


def test_observation_uses_the_injection_cap_before_starting_liveprobe(tmp_path, monkeypatch):
    clock = Clock()
    runner = Mock()
    runner.reserve.side_effect = lambda *_, owner: owner
    product = Mock()
    case = replace(always(), fixture=lambda _: ([], []), reservation=lambda _: (["dev/shop-stock"], []),
                   setup=lambda ctx: setattr(ctx, "fixture_created", True),
                   fault_schedule=lambda ctx: ctx.record_injection(),
                   confirm_fault=lambda ctx: ctx.sleep(15) or {"fault_in_place": True})
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(fair_run, "absence", Mock())
    monkeypatch.setattr(fair_run, "_clean_fixture", Mock())
    monkeypatch.setattr(fair_run, "_release", Mock())
    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", lambda **_: runner)
    monkeypatch.setattr(fixture_runtime.FixtureContext, "start_load", lambda ctx: ctx.milestones.update(t0=clock.time()))

    row = fair_run.run_live(case, "off", tmp_path / "run", seed=1, observe=50, run_cap=20,
                            product=product, clock=clock.time, sleep=clock.sleep)
    assert row["outcome"] == "unrecovered_within_cap" and row["settled"]
    assert row["marks"] == {"start": 10_000, "injection": 10_000, "deadline": 10_020, "cleaned": 10_020}
    assert row["timing"]["t0"] == 10_015
    runner.start.assert_not_called()


@pytest.mark.parametrize("interruption", ["before_ack", "after_ack", "legacy_blocked"])
def test_series_retries_capped_product_invalidation_on_start(tmp_path, interruption):
    slot = next(series.slots("A", 1))
    case = always(slot["scenario"])
    spec = {"observe_seconds": 0}
    stage = tmp_path / "series.json"
    run_id = "failed-run"
    attempts = []
    eligible = True

    def stop_run(*args, **_):
        path = args[2]
        path.mkdir()
        row = {"run_id": run_id, "incident_id": 7, "outcome": "unrecovered_within_cap", "settled": False}
        series.write_json(path / "liveprobe.json", row)
        return row

    def mark_run(command, *args):
        nonlocal eligible
        assert (command, *args) == ("mark-run", "--run-id", run_id, "--flag", "invalid")
        if interruption != "legacy_blocked":
            assert "blocked" not in series.read(stage)
        attempts.append(run_id)
        if interruption == "before_ack" and len(attempts) == 1:
            raise OSError("connection interrupted")
        eligible = False
        return {"run_id": run_id, "invalid": True}

    product = SimpleNamespace(cli=mark_run)
    manager = series.Series(spec, tmp_path, {case.name: case}, product, run=stop_run)
    manager._guard = Mock()
    if interruption == "legacy_blocked":
        directory = "old-slot"
        stop_run(None, None, tmp_path / directory)
        manager.state.update(status="product_defect", blocked="restart from Phase A", attempts=[{
            "outcome": "unrecovered_within_cap", "directory": directory,
        }])
        manager.save()
    else:
        save = manager.save

        def interrupted_save():
            if interruption == "after_ack" and manager.state.get("blocked"):
                raise KeyboardInterrupt()
            save()

        manager.save = interrupted_save
        with pytest.raises(KeyboardInterrupt if interruption == "after_ack" else OSError):
            manager._run_slot(slot)
        assert series.read(stage)["cap_invalidation"]["confirmed"] is False
        assert "blocked" not in series.read(stage)

    with pytest.raises(RuntimeError, match="restart from Phase A"):
        series.Series(spec, tmp_path, {case.name: case}, product)
    assert not eligible and series.read(stage)["cap_invalidation"]["confirmed"] is True
    assert len(attempts) == (1 if interruption == "legacy_blocked" else 2)
    with pytest.raises(RuntimeError, match="restart from Phase A"):
        series.Series(spec, tmp_path, {case.name: case}, product)
    assert len(attempts) == (1 if interruption == "legacy_blocked" else 2)


@pytest.mark.parametrize("run_cap", [0, -1, True, 14_401])
def test_fair_live_rejects_invalid_run_caps_before_reserving(monkeypatch, tmp_path, run_cap):
    new_driver = Mock()
    monkeypatch.setattr(fair_run, "require_host_fence", Mock())
    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", new_driver)
    with pytest.raises(ValueError, match="at most four hours"):
        fair_run.run_live(always(), "off", tmp_path / "run", seed=1, observe=0, run_cap=run_cap)
    new_driver.assert_not_called()


def test_copy_replay_rebinds_uid_in_the_copy_namespace(monkeypatch):
    calls = []
    def kube(*args, **kwargs):
        calls.append(args)
        if "get" in args:
            return json.dumps({"metadata": {"uid": "current", "resourceVersion": "12",
                                            "labels": {RUN_LABEL: "copy-run"}}})
        return ""
    context = SimpleNamespace(namespace=COPY_NAMESPACE, kube=kube, run_id="copy-run", definition=always(),
                              check_stop=lambda: None)
    copytest.replay_receipt(context, patch_receipt())
    patch = json.loads(next(call[-1] for call in calls if "patch" in call))
    assert patch == [{"op": "test", "path": "/metadata/uid", "value": "current"},
                     {"op": "test", "path": "/metadata/resourceVersion", "value": "12"},
                     {"op": "replace", "path": "/spec/replicas", "value": 2}]
    assert all(call[1] == COPY_NAMESPACE for call in calls)
    context.namespace = "dev"
    with pytest.raises(ValueError, match="isolated"):
        copytest.replay_receipt(context, patch_receipt())


def test_frozen_corpus_expected_content_and_phase_pin(tmp_path):
    manifest = {"epoch_id": "epoch", "documents": [
        {"doc_key": "doc", "kind": "runbook", "source": "runbook", "content_hash": "a" * 64}]}
    product = Mock()
    product.cli.side_effect = [{"matches": True}, manifest, {"matches": True, "manifest_hash": preflight.digest(manifest)}]
    product.probe.return_value = [{"doc_key": "doc", "text": "safely frozen text"}]
    state = series.Series({}, tmp_path, load_registry(), product)
    state.state["epoch"] = "epoch"
    state._freeze_corpus({"inputs": {"general_documents": manifest["documents"]}})
    expected = {"runbook": 1, "past-analysis": 0, "verified-resolution": 0, "observed-resolution": 0}
    assert product.cli.call_args_list[0].args[:2] == ("corpus-check", "--expect")
    assert json.loads(product.cli.call_args_list[0].args[2]) == expected
    approved = [{"doc_key": "doc", "source": "runbook", "content_hash": "a" * 64}]
    assert product.cli.call_args_list[0].args[3] == "--general"
    assert json.loads(product.cli.call_args_list[0].args[4]) == approved
    assert json.loads(product.cli.call_args_list[1].args[5]) == approved
    assert state.state["manifest_hash"] == preflight.digest(manifest)
    assert (tmp_path / "corpus-manifest.json").exists()


@pytest.mark.parametrize("phase", ["0", "freeze"])
@pytest.mark.parametrize("response", ["mismatch", "transport", "nonzero_success", "timeout"])
def test_series_corpus_check_keeps_product_verdict_and_transport_distinct(tmp_path, monkeypatch, phase, response):
    spec_path = tmp_path / "spec.json"
    proof_path = tmp_path / "proofs.json"
    spec = {"epoch_id": "epoch", "smoke_proofs": str(proof_path)}
    frozen = {"inputs": {"general_documents": []}}
    artifacts.write_json(spec_path, spec)
    artifacts.write_json(proof_path, {"freeze_hash": preflight.digest(frozen["inputs"]), "cleaned_at": 1,
                                      "checks": dict.fromkeys(series.SMOKES, True)})
    artifacts.write_json(tmp_path / "series.json", {
        "spec_hash": preflight.digest(spec), "completed": [] if phase == "0" else ["0", "A", "B1"],
        "attempts": [], "cleaned_at": None, "epoch": "epoch",
    })
    calls = []

    def kubectl(argv, **kwargs):
        command, *args = argv[argv.index("app.evalrun") + 1:]
        calls.append((command, *args))
        if command == "corpus-epoch" and args == ["start", "--id", "epoch"]:
            return subprocess.CompletedProcess(argv, 0, 'EVALRUN_RESULT {"id":"epoch"}\n', "")
        assert command == "corpus-check"
        if response == "timeout":
            raise TimeoutExpired(argv, kwargs["timeout"])
        if response == "transport":
            return subprocess.CompletedProcess(argv, 1, "", "connection reset")
        expected = json.loads(args[1])
        reply = {"epoch_id": "epoch", "expected": expected, "actual": expected,
                 "matches": response == "nonzero_success"}
        if response == "mismatch":
            reply["actual"] = {**expected, "past-analysis": 1}
        return subprocess.CompletedProcess(argv, 1, f"EVALRUN_RESULT {json.dumps(reply)}\n",
                                           "command terminated with exit code 1")

    monkeypatch.setattr(subprocess, "run", kubectl)
    monkeypatch.setattr(series, "host_fence", nullcontext)
    monkeypatch.setattr(series, "load_registry", lambda _: {})
    monkeypatch.setattr(series.Series, "prepare_phase_zero", lambda _: frozen)
    monkeypatch.setattr(series.Series, "_controls", lambda _: None)
    monkeypatch.setattr(series.Series, "_guard", lambda _: frozen)
    monkeypatch.setattr(sys, "argv", ["series", "--spec", str(spec_path), "--out", str(tmp_path), "--phase", phase])

    with pytest.raises((RuntimeError, TimeoutExpired)):
        series.main()
    state = series.read(tmp_path / "series.json")
    assert [call[0] for call in calls] == (["corpus-epoch"] if phase == "0" else []) + ["corpus-check"]
    if response == "mismatch":
        reason = ("the new epoch does not have the expected empty evaluation corpus" if phase == "0"
                  else "expected corpus content check failed")
        assert state["status"] == "error"
        assert state["blocked"] == state["error"] == reason
        calls.clear()
        with pytest.raises(RuntimeError, match=reason):
            series.main()
        assert calls == []
    else:
        assert state["status"] == "retryable_error"
        assert "blocked" not in state
    assert not (tmp_path / "corpus-manifest.json").exists()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("during", ["spec", "state", "digest", "resume", "execute"])
def test_series_startup_signal_publishes_stop_before_any_restore_or_work(tmp_path, monkeypatch, signum, during):
    spec_path = tmp_path / "spec.json"
    state_path = tmp_path / "series.json"
    spec = {"evaluation_settings_baseline": {}}
    artifacts.write_json(spec_path, spec)
    artifacts.write_json(state_path, {"spec_hash": preflight.digest(spec), "completed": ["0"], "attempts": [],
                                      "cleaned_at": None})
    transitions = []
    signaled = []
    fenced = False
    original_read = series.read
    original_publish = series.publish_json
    original_resume = series.Series._resume_terminal
    original_execute = series.Series.execute

    @contextmanager
    def fence():
        nonlocal fenced
        fenced = True
        try:
            yield
        finally:
            fenced = False

    def interrupt(location):
        if during == location and not signaled:
            signaled.append(fenced)
            signal.raise_signal(signum)

    def read_with_signal(path):
        result = original_read(path)
        interrupt("spec" if path == spec_path else "state")
        return result

    def digest_with_signal(value):
        interrupt("digest")
        return preflight.digest(value)

    def resume_with_signal(manager):
        interrupt("resume")
        original_resume(manager)

    def execute_with_signal(manager, *args, **kwargs):
        interrupt("execute")
        return original_execute(manager, *args, **kwargs)

    def publish_with_second_signal(path, state):
        assert fenced
        if state.get("settings_restore", {}).get("status") == "pending":
            signal.raise_signal(signum)
        original_publish(path, state)

    def settlement(_):
        assert fenced and original_read(state_path)["settings_restore"]["status"] == "pending"
        transitions.append("settlement")

    def transition(*args):
        assert args[-1] == "baseline"
        transitions.append("baseline")

    def verify(*args):
        assert args[-1] == "baseline"
        transitions.append("verified")
        return {"verified": True}

    work = Mock()
    monkeypatch.setattr(series, "read", read_with_signal)
    monkeypatch.setattr(series, "digest", digest_with_signal)
    monkeypatch.setattr(series, "publish_json", publish_with_second_signal)
    monkeypatch.setattr(series, "host_fence", fence)
    monkeypatch.setattr(series, "load_registry", lambda _: {})
    monkeypatch.setattr(series.Series, "_resume_terminal", resume_with_signal)
    monkeypatch.setattr(series.Series, "execute", execute_with_signal)
    monkeypatch.setattr(series.Series, "_verify_settlement", settlement)
    monkeypatch.setattr(series.Series, "_settings_profile", lambda _: {})
    monkeypatch.setattr(series, "transition", transition)
    monkeypatch.setattr(series, "verify_state", verify)
    monkeypatch.setattr(series.Series, "_execute_phase", work)
    monkeypatch.setattr(sys, "argv", ["series", "--spec", str(spec_path), "--out", str(tmp_path), "--phase", "A"])

    with pytest.raises(fair_run.SafetyStop, match=series.SAFETY_STOP):
        series.main()
    state = original_read(state_path)
    assert state["status"] == "safety_stop"
    assert state["blocked"] == state["error"] == series.SAFETY_STOP
    assert state["settings_restore"] == {"status": "pending"}
    assert state["completed"] == ["0"] and state["attempts"] == []
    assert signaled == [True]
    assert transitions == []
    work.assert_not_called()

    with pytest.raises(RuntimeError, match=series.SAFETY_STOP):
        series.main()
    assert transitions == ["settlement", "baseline", "verified"]
    assert original_read(state_path)["settings_restore"]["status"] == "verified"
    work.assert_not_called()


def test_series_startup_signal_preserves_state_for_an_unverified_spec(tmp_path, monkeypatch):
    spec_path = tmp_path / "spec.json"
    state_path = tmp_path / "series.json"
    artifacts.write_json(spec_path, {"epoch_id": "different-epoch"})
    artifacts.write_json(state_path, {"spec_hash": preflight.digest({"epoch_id": "existing-epoch"}),
                                     "completed": ["0"], "attempts": [], "cleaned_at": None})
    original = state_path.read_bytes()

    def digest_with_signal(value):
        signal.raise_signal(signal.SIGTERM)
        return preflight.digest(value)

    resume = Mock()
    load = Mock()
    monkeypatch.setattr(series, "digest", digest_with_signal)
    monkeypatch.setattr(series, "host_fence", nullcontext)
    monkeypatch.setattr(series, "load_registry", load)
    monkeypatch.setattr(series.Series, "_resume_terminal", resume)
    monkeypatch.setattr(sys, "argv", ["series", "--spec", str(spec_path), "--out", str(tmp_path), "--phase", "A"])

    with pytest.raises((RuntimeError, fair_run.SafetyStop)) as failure:
        series.main()
    assert str(failure.value) == "phase specification changed"
    assert state_path.read_bytes() == original
    load.assert_not_called()
    resume.assert_not_called()


def test_series_blocks_unknown_write_without_rerun(tmp_path):
    product = Mock()
    product.cli.return_value = {"run_id": "unsettled", "invalid": True}
    run = Mock(return_value={"run_id": "unsettled", "incident_id": 1, "settled": False,
                             "invalid_reason": "unknown write"})
    runner = series.Series({}, tmp_path, load_registry(), product, run=run, check=lambda *_: {},
                           absent=lambda *_: None)
    artifacts.write_json(runner.freeze_file, {"inputs": {}})
    slot, *_ = series.slots("A", 18)
    with pytest.raises(RuntimeError, match="unverified"):
        runner._run_slot(slot)
    run.assert_called_once()
    product.cli.assert_called_once_with("mark-run", "--run-id", "unsettled", "--flag", "invalid")


def test_closing36_series_stops_after_stranded_attempt(tmp_path):
    run = Mock(return_value={"run_id": "stranded", "incident_id": 1, "settled": True,
                             "marks": {"cleaned": 123}, "invalid_reason": "liveprobe_stranded"})
    product = Mock()
    product.cli.return_value = {"run_id": "stranded", "invalid": True}
    runner = series.Series({}, tmp_path, load_registry(), product, run=run, check=lambda *_: {},
                           absent=lambda *_: None, sleep=lambda _: None)
    artifacts.write_json(runner.freeze_file, {"inputs": {}})
    slot, *_ = series.slots("A", 18)
    with pytest.raises(RuntimeError, match="liveprobe_stranded"):
        runner._run_slot(slot)
    run.assert_called_once()
    assert runner.state["attempts"][0]["invalid_reason"] == "liveprobe_stranded"
    assert runner.state["attempts"][0]["valid"] is False


def test_application_role_caps_fit_fixture_isolation_gap():
    from app.application.worker import PATCH_CALL_SECONDS, ROLE_CALL_SECONDS

    assert max(PATCH_CALL_SECONDS, ROLE_CALL_SECONDS) < series.GAP
