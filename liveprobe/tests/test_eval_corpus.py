from base64 import b64encode
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app import db, evalrun
from app.config import AppConfig, Settings
from app.engine import Engine
from app.eval_contract import normalize_receipts
from app.eval_corpus import (KEY, compare_corpus, corpus_pin, digest, freeze_corpus, mark_run, retire_corpus,
                             start_epoch)
from app.eval_resolution import record_resolution, verified_documents
from app.eval_retrieval import PATHS, accounting, citation_docs, validate_retrieval
from app.models import AgentRun, EvaluationResolution, Incident, RagChunk, RagDocument, Setting
from app.rag import RAG
from app.rag_ingest import Document, index_documents
from app.resolution_memory import PRECEDENT_SOURCES, analysis_documents, best_memory, live_memory_candidate, memory_candidates
from conftest import needs_db
from test_rag import Keywords, internal

SIGNATURE = ["finding:oomkilled", "finding:memory", "finding:limit"]
EMPTY_COUNTS = dict.fromkeys(("past-analysis", "verified-resolution", "observed-resolution", "internal-runbook",
                             "liveprobe-reference-guide", "kubernetes-docs", "wikitech-incident"), 0)


@pytest.mark.parametrize("field", ["rag_memory", "memory_sources", "memory_incident_ids"])
def test_rag_switch_rejects_legacy_fields(field):
    with pytest.raises(ValueError, match="legacy retrieval fields"):
        evalrun.arm_rag_kinds({"rag": "on", field: None})


def test_on_arm_uses_all_kinds_and_sources():
    engine = Engine(AppConfig(), Settings(), None, None, None)
    evalrun.configure_engine_retrieval(engine, {"rag": "on"})
    assert engine.rag_kinds == ["runbook", "public_doc", "reference_guide", "eval_memory"]
    assert engine.memory_sources is None
    assert engine.memory_incident_ids is None


@pytest.mark.parametrize("mode", ["off", "on"])
def test_rag_validator_accepts_early_exit_and_detects_missed_attempt(mode):
    paths = {point: {"reached": False, "reached_count": 0, "attempts": 0, "successes": 0,
                     "failures": 0, "cited_doc_ids": []} for point in PATHS}
    assert validate_retrieval(mode, paths, corpus_matches_frozen_manifest=True)["valid"]
    entry = paths["general_documents"]
    entry.update(reached=True, reached_count=1)
    assert validate_retrieval(mode, paths, corpus_matches_frozen_manifest=True)["valid"] == (mode == "off")
    entry.update(attempts=1, successes=1)
    assert validate_retrieval(mode, paths, corpus_matches_frozen_manifest=True)["valid"] == (mode == "on")
    assert not validate_retrieval(mode, paths)["valid"]


@pytest.mark.parametrize("mode", ["off", "on"])
def test_group_retrieval_records_repeated_rounds_and_failures(monkeypatch, mode):
    from app import eval_retrieval

    rows = []
    monkeypatch.setattr(eval_retrieval, "_record", lambda iid, point, state, **detail: rows.append(
        SimpleNamespace(event=eval_retrieval.EVENT, detail={"point": point, "state": state, **detail})))
    engine = Engine(AppConfig(), Settings(), None, None, None)
    evalrun.configure_engine_retrieval(engine, {"rag": mode})
    monkeypatch.setattr(eval_retrieval, "past_analysis_blocked", lambda *_: False)
    monkeypatch.setattr(db, "session", lambda: nullcontext(None))
    monkeypatch.setattr(engine, "_rag_query", lambda *_: "query")

    def search(_):
        if mode == "off":
            pytest.fail("RAG off started the general lookup")
        return [{"doc": "guide.md", "ref": "R1"}]

    def fail_signature(*args, **kwargs):
        if mode == "off":
            pytest.fail("RAG off started the signature lookup")
        raise OSError("lookup failed")

    def inherit(*args, **kwargs):
        if mode == "off":
            pytest.fail("RAG off started inheritance")

    monkeypatch.setattr(engine, "_rag", search)
    monkeypatch.setattr(engine, "_memory_precedent", fail_signature)
    monkeypatch.setattr(engine, "_inherit_precedent", inherit)
    for _ in range(2):
        hits, _, _, _ = engine._retrieve_workflow_memory(
            1, SimpleNamespace(findings=[], dependencies=[]), SimpleNamespace(features={}), {})
        assert bool(hits) == (mode == "on")
    rows.append(SimpleNamespace(event="agent_run", detail={"evaluation_rag_citations": citation_docs(hits, ["R1"])}))
    paths = accounting(SimpleNamespace(scalars=lambda query: iter(rows)), 1)
    assert all(entry["reached"] and entry["reached_count"] == 2 for entry in paths.values())
    if mode == "on":
        assert paths["general_documents"]["cited_doc_ids"] == ["guide.md"]
        assert paths["signature_search"]["failures"] == 2
        assert paths["general_documents"]["successes"] == 2
    assert validate_retrieval(mode, paths, corpus_matches_frozen_manifest=True)["valid"] == (mode == "off")


@pytest.fixture
def switch_run(monkeypatch):
    from app import eval_corpus, eval_retrieval
    from app.resolution_memory import SETTING_PAST_ANALYSIS

    now = datetime.now(timezone.utc)
    inc = SimpleNamespace(id=17, evaluation_run_id="switch-run", created_at=now - timedelta(seconds=2))
    switch = SimpleNamespace(value={"enabled": True}, updated_at=now - timedelta(minutes=1))
    pin = corpus_pin({})
    rows = {inc.id: inc, SETTING_PAST_ANALYSIS: switch,
            evalrun.DRIVER_PREFIX + str(inc.id): SimpleNamespace(value={"arm": {"rag": "on"}, "corpus_pin": pin})}
    session = SimpleNamespace(get=lambda model, key, **kwargs: rows.get(key), scalars=lambda _: [])

    def mark(s, run_id, flag, *, reason):
        rows[eval_corpus.run_key(run_id)] = SimpleNamespace(value={flag: True, "invalid_reason": reason})

    monkeypatch.setattr(eval_corpus, "mark_run", Mock(side_effect=mark))
    monkeypatch.setattr(eval_corpus, "manifest_matches", lambda *_: True)
    monkeypatch.setattr(eval_corpus, "lock_corpus", lambda *_: None)
    monkeypatch.setattr(eval_retrieval, "_record", Mock())
    monkeypatch.setattr(db, "session", lambda: nullcontext(session))
    engine = Engine(AppConfig(), Settings(), None, None, None)
    evalrun.configure_engine_retrieval(engine, {"rag": "on"}, pin)
    return engine, session, inc, switch


@pytest.mark.parametrize("path", ["signature", "inheritance"])
def test_disabled_past_analysis_stops_both_memory_lookups_and_invalidates_run(monkeypatch, switch_run, path):
    from app.eval_corpus import run_key
    from app.eval_retrieval import PAST_ANALYSIS_CHANGED, PastAnalysisUnavailable

    engine, session, inc, switch = switch_run
    switch.value = {"enabled": False}
    scope = Mock(side_effect=AssertionError("must stop before querying the frozen corpus"))
    monkeypatch.setattr(engine, "_memory_scope", scope)
    instant = inc.created_at.isoformat()
    hits = []
    with pytest.raises(PastAnalysisUnavailable):
        if path == "signature":
            engine._memory_precedent(SIGNATURE, hits, iid=inc.id, created_at=instant)
        else:
            engine._inherit_precedent(inc.id, {"created_at": instant}, SIGNATURE, hits, signature_v2=SIGNATURE)
    scope.assert_not_called()
    assert hits == []
    switch.value = {"enabled": True}
    assert session.get(Setting, run_key(inc.evaluation_run_id)).value["invalid"] is True
    assert evalrun.evaluation_retrieval_receipt(session, inc.id)["rag_validation"] == {
        "valid": False, "errors": [PAST_ANALYSIS_CHANGED]}


def test_switch_changed_after_retrieval_blocks_provider_dispatch(switch_run):
    from app.eval_retrieval import PAST_ANALYSIS_CHANGED, PastAnalysisUnavailable

    engine, session, inc, switch = switch_run
    engine.provider = Mock()
    # A committed edit after incident creation remains detectable after re-enabling the switch.
    switch.updated_at = datetime.now(timezone.utc)
    with pytest.raises(PastAnalysisUnavailable):
        engine._complete_waiting_for_quota(inc.id, "signal_analyst", "frozen past analysis", {}, "test", None)
    assert engine.provider.mock_calls == []
    assert PAST_ANALYSIS_CHANGED in evalrun.evaluation_retrieval_receipt(session, inc.id)["rag_validation"]["errors"]


@needs_db
def test_switch_change_retires_invalid_run_memory_and_stays_invalid(db_url, monkeypatch):
    from app.eval_corpus import run_key
    from app.eval_retrieval import PAST_ANALYSIS_CHANGED, PastAnalysisUnavailable
    from app.resolution_memory import SETTING_PAST_ANALYSIS

    with db.session() as s:
        start_epoch(s, "switch-test")
        inc = incident(s, "switch-test", datetime.now(timezone.utc))
        iid = inc.id
        doc = memory_doc(inc, "invalid.md")
        assert index_documents(s, Keywords(), [doc]).documents == 1
        s.add(Setting(key=evalrun.DRIVER_PREFIX + str(iid), value={"arm": {"rag": "on"}}))
    engine = Engine(AppConfig(), Settings(), None, None, None)
    evalrun.configure_engine_retrieval(engine, {"rag": "on"})
    monkeypatch.setattr(engine, "_rag_query", lambda *_: "query")
    monkeypatch.setattr(engine, "_rag", lambda _: [])

    def switch_after_search(*args, **kwargs):
        with db.session() as s:
            s.add(Setting(key=SETTING_PAST_ANALYSIS, value={"enabled": False}))
        args[1].append({"ref": "R1", "doc": "invalid.md", "source": "past-analysis"})

    monkeypatch.setattr(engine, "_memory_precedent", switch_after_search)
    with pytest.raises(PastAnalysisUnavailable):
        engine._retrieve_workflow_memory(iid, SimpleNamespace(findings=[], dependencies=[]), SimpleNamespace(features={}), {})
    with db.session() as s:
        s.get(Setting, SETTING_PAST_ANALYSIS).value = {"enabled": True}
        assert s.get(Setting, run_key("switch-test")).value["invalid"] is True
        assert all(chunk.retired_at for chunk in s.scalars(select(RagChunk)))
        assert PAST_ANALYSIS_CHANGED in evalrun.evaluation_retrieval_receipt(s, iid)["rag_validation"]["errors"]


def incident(s, run_id, created_at, *, status="recovery_review", precedent=None, analysis=False):
    handoff = {"signature": SIGNATURE, "evaluation_reservation": reservation()}
    if precedent:
        handoff["precedent"] = {"doc": precedent}
    if analysis:
        handoff["root_cause_candidates"] = [{"cause": "OOMKilled memory limit"}]
    row = Incident(evaluation_run_id=run_id, fingerprint=f"eval/synthetic/arm/{run_id}", status=status,
                   namespace="dev", workload="shop-stock", created_at=created_at, handoff=handoff)
    s.add(row)
    s.flush()
    return row


def start(s, started_at):
    epoch = start_epoch(s, "test-series")
    s.get(Setting, KEY).value = {**epoch, "started_at": started_at.isoformat()}
    return s.get(Setting, KEY).value


def receipt(action, kind, fields, *, name="shop-stock"):
    return {"type": action, "resource": {"kind": kind, "namespace": "dev", "name": name, "uid": "fixture-uid"},
            "fields": fields}


SELECTOR_KEY = "fixture.example/pod"
SELECTOR_PATH = "/spec/selector/fixture.example~1pod"
CONFIG_PATH = "/data/probe-timeout-ms"
IMAGE_PATH = "/spec/template/spec/containers/0/image"


def reservation():
    return [
        {"kind": "Service", "name": "shop-stock", "namespace": "dev", "uid": "fixture-uid",
         "fields": ["/spec/selector"],
         "receipt_value_hashes": {"/spec/selector/app": [digest("shop-stock")],
                                  SELECTOR_PATH: [digest("fixture-node-1")]}},
        {"kind": "Deployment", "name": "shop-stock", "namespace": "dev", "uid": "fixture-uid",
         "fields": ["/spec/replicas", IMAGE_PATH, "/spec/template/spec/containers/0/env"]},
        {"kind": "ConfigMap", "name": "fixture-config", "namespace": "dev", "uid": "fixture-uid",
         "fields": [CONFIG_PATH, "/data/clientPassword"],
         "receipt_value_hashes": {CONFIG_PATH: [digest("1250")], "/data/clientPassword": [digest(SECRET)]}},
    ]


def payload(inc, fixed_time, *, passed=True, receipts=None):
    if receipts is None:
        receipts = [receipt("service_selector", "Service", {"/spec/selector": {"app": "shop-stock"}}),
                    receipt("scale_replicas", "Deployment", {"/spec/replicas": 2})]
    identifiers = {"run_id": inc.evaluation_run_id, "incident_id": inc.id}
    required = {"business": ["orders", "database_writes"], "persisting": ["promotion"]}
    return {**identifiers, "recorded_by": "test-grader", "receipts": receipts,
            "remediation_completed_at": fixed_time.isoformat(), "required_checks": required,
            "grader_windows": [{**identifiers, "receipt_hash": digest(normalize_receipts(receipts)),
                                "offset_minutes": offset, "passed": verdict,
                                "started_at": (fixed_time + timedelta(minutes=offset)).isoformat(),
                                "observed_at": (fixed_time + timedelta(minutes=offset)).isoformat(),
                                "observations": {group: [
                                    {"id": check, "passed": verdict,
                                     "observed_at": (fixed_time + timedelta(minutes=offset)).isoformat()}
                                    for check in checks] for group, checks in required.items()}}
                               for offset, verdict in ((3, True), (5, passed))]}


@pytest.fixture
def resolution_input(monkeypatch):
    from app import eval_resolution

    fixed_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    inc = SimpleNamespace(id=1, evaluation_run_id="graded", created_at=fixed_at - timedelta(minutes=1),
                          fingerprint="eval/synthetic/arm/graded", status="recovery_review",
                          handoff={"evaluation_reservation": reservation()})
    monkeypatch.setattr(eval_resolution, "lock_corpus", lambda _: None)
    session = SimpleNamespace(get=lambda *args, **kwargs: inc, scalar=Mock(return_value=None), execute=Mock())

    def stored(_):
        record = EvaluationResolution(id=1, **session.execute.call_args.args[0].compile().params)
        session.scalar.return_value = record
        return SimpleNamespace(one=lambda: record)

    session.scalars = stored
    return session, payload(inc, fixed_at), fixed_at


@pytest.fixture
def product_recorder(monkeypatch, capsys, resolution_input):
    from evaluation.compound.product_cli import Product

    session, _, _ = resolution_input
    monkeypatch.setattr(db, "init_db", lambda _: None)
    monkeypatch.setattr(db, "session", lambda: nullcontext(session))
    monkeypatch.setattr(evalrun, "require_revision", lambda *_, **__: None)

    def kube(*args, input):
        assert args[-3:] == ("record-resolution", "--record", "-")
        with monkeypatch.context() as cli:
            cli.setattr(sys, "stdin", StringIO(input))
            assert evalrun.main(list(args[-3:])) == 0
        return capsys.readouterr().out

    return Product(kube)


def common_grade(completed, business=lambda *_: True):
    from evaluation.compound.common_grader import grade

    now = completed.timestamp()

    def sleep(seconds):
        nonlocal now
        now += seconds

    def check(context, window):
        return business(sleep, window)

    case = SimpleNamespace(persisting={"promotion": lambda *_: True}, business={"orders": check})
    return grade(case, None, completed_at=now, clock=lambda: now, sleep=sleep)


@pytest.mark.parametrize("case", ["C2", "C2c"])
def test_pod_patch_receipts_keep_confirmed_paths_and_uid_order_through_record_command(
        resolution_input, product_recorder, case):
    from app.commands import changes, content, materialize
    from evaluation.compound.receipts import after_run, product_receipts

    session, _, completed = resolution_input
    inc = session.get()
    targets = [{"kind": "Pod", "namespace": "dev", "name": f"shop-db-node-{n}", "uid": f"pod-{n}"}
               for n in (1, 2)]
    inc.handoff["evaluation_reservation"] = [{**target, "fields": ["/metadata/labels"]} for target in targets]
    patches = [{"metadata": {"labels": {"role": "replica", "app": "shop-db", "stale": None}}},
               [{"op": "test", "path": "/metadata/labels/role", "value": "primary"},
                {"op": "remove", "path": "/metadata/labels/stale"}]]
    if case == "C2c":
        patches[1] = [{"op": "replace", "path": "/metadata/labels", "value": {"role": "primary", "app": "shop-db"}}]
    operations, effects = [], []
    for index, (target, patch) in enumerate(zip(targets, patches)):
        op = {**{key: target[key] for key in ("kind", "namespace", "name")}, "apiVersion": "v1", "op": "patch", "patch": patch}
        obj = {"apiVersion": "v1", "kind": "Pod", "metadata": {"namespace": "dev", "name": target["name"],
               "uid": target["uid"], "resourceVersion": "1", "labels": {"role": "primary", "stale": "yes", "app": "shop-db"}}}
        changed = changes(content(obj), content(materialize(op, obj)))
        effects.append({"op_index": index, "after_identity": {"uid": target["uid"]}, "verified": True,
                        "admitted_delta": {change["path"]: change["after"] for change in changed},
                        "at": completed.timestamp() - 2 + index})
        operations.append(op)
    command = {"id": 22, "at": completed.timestamp(), "writes": effects[::-1], "operations": operations}
    rows = product_receipts({"plans": [{"id": 1, "command": command}], "application_jobs": []})
    result = after_run(inc.evaluation_run_id, inc.id, rows, common_grade(completed), store=product_recorder.record,
                       apply_reference=Mock(side_effect=AssertionError), grade=Mock(), clock=Mock())
    stored = session.scalar.return_value
    assert result["storage"]["verified"] is True
    assert stored.receipts == [
        {"type": "kubernetes", "resource": targets[0], "fields": {"/metadata/labels/role": "replica", "/metadata/labels/stale": None}},
        {"type": "kubernetes", "resource": targets[1], "fields": {"/metadata/labels/stale": None}},
    ]
    assert stored.receipt_hash == result["storage"]["receipt_hash"]


def test_resolution_submission_uses_admitted_values_from_product_delta(resolution_input, product_recorder):
    from evaluation.compound.resolution_submission import submission_receipts

    session, _, completed = resolution_input
    inc = session.get()
    resource = receipt("service_selector", "Service", {})["resource"]
    rows = [{"kind": "kubernetes", "resource": resource,
             "operation": {"op": "patch", "patch": {"spec": {"selector": {"app": "requested"}}}},
             "fields": {"/spec/selector/app": "admitted", SELECTOR_PATH: None}}]
    expected = [receipt("kubernetes", "Service", {"/spec/selector/app": "admitted", SELECTOR_PATH: None})]
    assert submission_receipts(rows) == expected
    product_recorder.record({"run_id": inc.evaluation_run_id, "incident_id": inc.id, "receipts": rows,
                             "receipt_hash": digest(expected), "grade": common_grade(completed), "verified": True})
    assert session.scalar.return_value.receipts == expected


def test_record_resolution_uses_verified_delta_projected_by_incident_snapshot(
        resolution_input, product_recorder, monkeypatch):
    from app import resolution_memory
    from app.commands import validate_delta
    from app.models import OperatorCommand, RemediationPlan
    from evaluation.compound.product_snapshot import read_incident, snapshot
    from evaluation.compound.receipts import after_run, product_receipts

    session, _, completed = resolution_input
    inc = session.get()
    inc.namespace, inc.severity_level, inc.updated_at = "dev", "MEDIUM", completed
    resource = receipt("service_selector", "Service", {})["resource"]
    op = {**{key: resource[key] for key in ("kind", "namespace", "name")}, "apiVersion": "v1",
          "op": "patch", "patch": {"spec": {"selector": {"app": "requested"}}}}
    before = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": resource["name"], "namespace": "dev"},
              "spec": {"selector": {"app": "original", SELECTOR_KEY: "stale"}}}
    admitted = {**before, "spec": {"selector": {"app": "admitted"}}}
    delta = validate_delta(op, before, admitted)
    command = OperatorCommand(id=22, updated_at=completed, plan={"operations": [op]},
                              result={"operations": [{"op_index": 0, "after_identity": {"uid": resource["uid"]},
                                                      "verified": True, "admission_drift": "none"}]},
                              rollback={"operations": [{"op_index": 0, "request_paths": ["/spec/selector/app"],
                                                        "changes": delta, "before_identity": {"uid": resource["uid"]}}]})
    plan = RemediationPlan(id=1, command_id=command.id, status="succeeded", updated_at=completed)
    probe_session = SimpleNamespace(
        get=lambda model, _: command if model is OperatorCommand else inc,
        scalars=lambda statement: [plan] if statement.column_descriptions[0]["entity"] is RemediationPlan else [],
    )
    monkeypatch.setattr(evalrun, "_violations", lambda *_: [])
    monkeypatch.setattr(resolution_memory, "analysis_document", lambda *_a, **_kw: None)

    def probe(_script, iid):
        with monkeypatch.context() as projection:
            projection.setattr(db, "session", lambda: nullcontext(probe_session))
            return read_incident(iid)

    data = snapshot(SimpleNamespace(probe=probe), inc.id)
    result = after_run(inc.evaluation_run_id, inc.id, product_receipts(data), common_grade(completed),
                       store=product_recorder.record, apply_reference=Mock(side_effect=AssertionError),
                       grade=Mock(), clock=Mock())
    stored = session.scalar.return_value
    assert stored.receipts == [receipt("kubernetes", "Service", {"/spec/selector/app": "admitted", SELECTOR_PATH: None})]
    assert result["storage"]["verified"] is True
    assert result["receipt_hash"] == stored.receipt_hash


@pytest.mark.parametrize(("original", "admitted_fields", "withheld_path", "request_patch"), [
    ({"data": {"probe-timeout-ms": "1200", "stale": "yes"}},
     {"data": {"probe-timeout-ms": "1800 PGPASSWORD=local-test-only"}}, CONFIG_PATH, None),
    ({"data": {"probe-timeout-ms": "1200", "stale": "yes"}},
     {"data": {"probe-timeout-ms": "1800", "PGPASSWORD": "local-test-only"}}, "/data/PGPASSWORD", None),
    ({}, {"data": {"PGPASSWORD": "local-test-only"}}, "/data", None),
    ({"data": {}}, {"data": {"service/auth~name/PGPASSWORD": "local-test-only"}},
     "/data/service~1auth~0name~1PGPASSWORD", None),
    ({"data": {}}, {"data": {"nested": {"env": [{"PGPASSWORD": "local-test-only"}]}}}, "/data/nested", None),
    ({"data": {}}, {"data": {"nested": {"env": [{"name": "PGPASSWORD", "value": "local-test-only"}]}}},
     "/data/nested", None),
    ({"data": {}}, {"data": {"settings": r'{"db":[{"\u0050GPASSWORD":"local-test-only"}]}'}}, "/data/settings", None),
    ({"data": {}}, {"data": {"settings": b64encode(b'{"db":{"PGPASSWORD":"local-test-only"}}').decode()}},
     "/data/settings", None),
    ({"binaryData": {}}, {"binaryData": {"settings": b64encode(b'pwd=local').decode()}},
     "/binaryData/settings", None),
    ({"data": {}}, {"data": {"PGPASSWORD": "local-test-only"}}, "/data/PGPASSWORD",
     [{"op": "add", "path": "/data/PGPASSWORD", "value": "local-test-only"}]),
], ids=["inline-assignment", "named-key", "whole-data-map", "escaped-pointer", "nested-map", "env-entry",
        "json-value", "encoded-map", "binary-data", "echoed-json-patch"])
def test_admission_only_credential_is_withheld_before_snapshot_serialization(
        resolution_input, monkeypatch, capsys, tmp_path, original, admitted_fields, withheld_path, request_patch):
    from app import resolution_memory
    from app.commands import changes, validate_delta
    from app.models import OperatorCommand, RemediationPlan
    from evaluation.compound.artifacts import write_json
    from evaluation.compound.product_cli import Product
    from evaluation.compound.product_snapshot import snapshot
    from evaluation.compound.receipts import product_receipts

    session, _, completed = resolution_input
    inc = session.get()
    inc.namespace, inc.severity_level, inc.updated_at = "dev", "MEDIUM", completed
    resource = receipt("configmap_restore", "ConfigMap", {}, name="fixture-config")["resource"]
    target = {key: resource[key] for key in ("kind", "namespace", "name")}
    key = "probe-timeout-ms"
    operation = {**target, "apiVersion": "v1", "op": "patch", "patch": request_patch or {"data": {key: "1800"}}}
    identity = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": target["name"], "namespace": "dev"}}
    before, admitted = {**identity, **original}, {**identity, **admitted_fields}
    # The inline assignment and named-key cases exercise validated admission;
    # the others cover nested and legacy shapes in persisted write deltas.
    delta = (validate_delta(operation, before, admitted) if original.get("data", {}).get(key)
             else changes(before, admitted))
    sensitive = next(item["after"] for item in delta if item["path"] == withheld_path)
    command = OperatorCommand(id=22, updated_at=completed, plan={"operations": [operation]},
                              result={"operations": [{"op_index": 0, "after_identity": {"uid": resource["uid"]},
                                                      "verified": True}]},
                              rollback={"operations": [{"op_index": 0, "changes": delta}]})
    plan = RemediationPlan(id=1, command_id=command.id, status="succeeded", updated_at=completed)
    probe_session = SimpleNamespace(
        get=lambda model, _: command if model is OperatorCommand else inc,
        scalars=lambda statement: [plan] if statement.column_descriptions[0]["entity"] is RemediationPlan else [],
    )
    monkeypatch.setattr(db, "init_db", lambda _: None)
    monkeypatch.setattr(db, "session", lambda: nullcontext(probe_session))
    monkeypatch.setattr(evalrun, "_violations", lambda *_: [])
    monkeypatch.setattr(resolution_memory, "analysis_document", lambda *_a, **_kw: None)

    def kube(*args, input):
        with monkeypatch.context() as probe:
            probe.setattr(sys, "argv", ["-", args[-1]])
            exec(compile(input, "<snapshot probe>", "exec"), {"__name__": "__main__"})
        output = capsys.readouterr().out
        assert "local-test-only" not in output
        if isinstance(sensitive, str):
            assert sensitive not in output
        return output

    data = snapshot(Product(kube), inc.id)
    snapshot_command = data["plans"][0]["command"]
    write, = snapshot_command["writes"]
    assert snapshot_command["operations"] == [
        operation if request_patch is None else {**operation, "patch": "[REDACTED]"}
    ]
    assert write["credential_withheld"] is True
    assert write["admitted_delta"] == {
        item["path"]: "[REDACTED]" if item["path"] == withheld_path else item["after"] for item in delta
    }
    with pytest.raises(RuntimeError, match="credential_withheld"):
        product_receipts(data)
    session.execute.assert_not_called()
    path = tmp_path / "liveprobe.json"
    write_json(path, {"product": data})
    assert "local-test-only" not in path.read_text()


@pytest.mark.parametrize("value, accepted", [("replica", True), ("opaqueSyntheticCredential733159", True),
                                               ("sk-synthetic-placeholder", False)])
def test_reserved_pod_role_transition_requires_syntax_and_secret_screening(resolution_input, value, accepted):
    session, _, completed = resolution_input
    inc = session.get()
    row = receipt("pod_role", "Pod", {"/metadata/labels/role": value}, name="shop-db-node-1")
    other = {**row["resource"], "name": "shop-db-node-2", "uid": "other-uid"}
    inc.handoff["evaluation_reservation"] = [
        {**target, "fields": ["/metadata/labels/role"], "receipt_value_hashes": {"/metadata/labels/role": [digest("primary")]}}
        for target in (row["resource"], other)
    ]
    submission = payload(inc, completed, receipts=[row])
    if accepted:
        assert record_resolution(session, submission).receipts == [row]
    else:
        with pytest.raises(ValueError, match="receipt contains credential material"):
            record_resolution(session, submission)
        session.execute.assert_not_called()


def test_late_business_observation_cannot_create_a_verified_record(resolution_input, product_recorder):
    from evaluation.compound.common_grader import verified
    from evaluation.compound.resolution_submission import resolution_submission

    session, _, completed = resolution_input
    inc = session.get()

    def orders(sleep, window):
        if window.seconds == 300:
            sleep(20 * 60)
        return True

    grade = common_grade(completed, orders)
    last = grade["windows"][1]
    assert last["started_at"] == completed.timestamp() + 300
    assert last["check_observed_at"] == {"persisting": {"promotion": completed.timestamp() + 300},
                                         "business": {"orders": completed.timestamp() + 1500}}
    assert not verified(grade)
    rows = [{"kind": "kubernetes", "resource": receipt("scale_replicas", "Deployment", {})["resource"],
             "operation": {"op": "scale", "replicas": 2}}]
    command = resolution_submission(inc.evaluation_run_id, inc.id, rows, grade)
    assert command["grader_windows"][1]["observations"]["business"] == [
        {"id": "orders", "passed": False, "observed_at": (completed + timedelta(minutes=25)).isoformat()}]
    result = product_recorder.record({**command, "receipts": rows, "grade": grade, "verified": False})
    assert not result["verified"] and result["searchable_at"] is None
    assert session.scalar.return_value.verified_at is None


@pytest.mark.parametrize("offset, passed", [(15, True), (15.001, False), (-0.001, False)])
def test_record_resolution_checks_each_observation_against_scheduled_window(resolution_input, offset, passed):
    session, command, completed = resolution_input
    window = command["grader_windows"][1]
    window["observed_at"] = (completed + timedelta(minutes=5, seconds=max(0, offset))).isoformat()
    assert window["observations"]["business"][0]["passed"] is True
    window["observations"]["business"][0]["observed_at"] = (completed + timedelta(minutes=5, seconds=offset)).isoformat()
    stored = record_resolution(session, command)
    assert (stored.verified_at is not None) is passed


def test_record_resolution_requires_observation_time_for_each_check(resolution_input):
    session, command, _ = resolution_input
    command["grader_windows"][1]["observations"]["business"][0].pop("observed_at")
    with pytest.raises(ValueError, match="check observed_at must be an ISO timestamp"):
        record_resolution(session, command)
    session.execute.assert_not_called()


@pytest.mark.parametrize("problem", ["missing", "duplicate"])
def test_record_resolution_rejects_incomplete_or_repeated_required_checks(resolution_input, problem):
    session, command, _ = resolution_input
    checks = command["grader_windows"][1]["observations"]["business"]
    if problem == "missing":
        checks.pop()
    else:
        checks.append(checks[0].copy())
    with pytest.raises(ValueError, match=f"{problem} required check"):
        record_resolution(session, command)
    session.execute.assert_not_called()


@pytest.mark.parametrize("check_id", ["sk-testtest", "sk-ant-oat-synthetic"], ids=["api-key", "oauth-token"])
def test_record_resolution_refuses_credential_check_ids_before_insert(resolution_input, check_id):
    session, command, _ = resolution_input
    command["required_checks"]["business"][0] = check_id
    for window in command["grader_windows"]:
        window["observations"]["business"][0]["id"] = check_id
    with pytest.raises(ValueError, match="check ID contains credential material"):
        record_resolution(session, command)
    session.execute.assert_not_called()


@pytest.mark.parametrize(("check_id", "accepted"), [
    ("Title", False), ("a" * 65, False), (".orders", False), ("a:b-c.d_e", True), ("a" * 64, True),
    ("abcdefghijklmnop", True),
])
def test_record_resolution_enforces_check_id_format(resolution_input, check_id, accepted):
    session, command, _ = resolution_input
    command["required_checks"]["business"][0] = check_id
    for window in command["grader_windows"]:
        window["observations"]["business"][0]["id"] = check_id
    if accepted:
        assert record_resolution(session, command).verified_at is not None
    else:
        with pytest.raises(ValueError, match="required check group must contain valid check IDs"):
            record_resolution(session, command)
        session.execute.assert_not_called()


@pytest.mark.parametrize("window_index", [0, 1])
@pytest.mark.parametrize("field", ["run_id", "incident_id", "receipt_hash"])
def test_grader_windows_require_each_binding(resolution_input, window_index, field):
    session, command, _ = resolution_input
    command["grader_windows"][window_index].pop(field)
    with pytest.raises(ValueError, match="matching run ID, incident ID and receipt hash"):
        record_resolution(session, command)


@pytest.mark.parametrize("window_index", [0, 1])
def test_grader_windows_reject_hash_of_reordered_receipts(resolution_input, window_index):
    session, command, _ = resolution_input
    command["grader_windows"][window_index]["receipt_hash"] = digest(command["receipts"][::-1])
    with pytest.raises(ValueError, match="matching run ID, incident ID and receipt hash"):
        record_resolution(session, command)


@pytest.mark.parametrize(("index", "offset"), [(0, 3), (1, 5)])
def test_grader_window_cannot_precede_its_remediation_offset(resolution_input, index, offset):
    session, command, fixed_at = resolution_input
    window = command["grader_windows"][index]
    window["started_at"] = window["observed_at"] = (fixed_at + timedelta(minutes=offset, seconds=-1)).isoformat()
    with pytest.raises(ValueError, match=rf"the \+{offset} grader window must start within"):
        record_resolution(session, command)


@pytest.mark.parametrize("group", ["business", "persisting"])
@pytest.mark.parametrize("index", [0, 1])
def test_grader_windows_require_each_group_and_compute_their_pass_flag(resolution_input, group, index):
    session, command, _ = resolution_input
    observations = command["grader_windows"][index]["observations"]
    checks = observations.pop(group)
    with pytest.raises(ValueError, match="requires business and persisting observations"):
        record_resolution(session, command)
    session.execute.assert_not_called()

    observations[group] = checks
    checks[0]["passed"] = False
    failed = record_resolution(session, command)
    assert command["grader_windows"][index]["passed"] is True
    assert failed.verified_at is None and failed.grader_windows[index]["passed"] is False


@pytest.mark.parametrize("index", [0, 1])
def test_grader_windows_refuse_late_starts(resolution_input, index):
    session, command, completed = resolution_input
    window = command["grader_windows"][index]
    window["started_at"] = window["observed_at"] = (
        completed + timedelta(minutes=window["offset_minutes"], seconds=16)).isoformat()
    with pytest.raises(ValueError, match="must start within 15 seconds of schedule"):
        record_resolution(session, command)
    session.execute.assert_not_called()


def test_grading_requires_remediation_completion(resolution_input):
    session, command, _ = resolution_input
    command.pop("remediation_completed_at")
    with pytest.raises(ValueError, match="remediation_completed_at"):
        record_resolution(session, command)


SECRET = "sk-opaqueSyntheticCredential733159"


@pytest.mark.parametrize("bad_receipt", [
    receipt("configmap_restore", "Secret", {"/data": {"key": SECRET}}),
    receipt("configmap_restore", "ConfigMap", {"/data": {"arbitrary": SECRET}}, name="partner-gateway-state"),
    receipt("service_selector", "Service", {"/spec/selector": {"arbitrary": SECRET}}),
    receipt("set_memory_limit", "Deployment", {"/spec/template/spec/containers/0/env": [{"value": SECRET}]}),
    receipt("hba_rule", "Pod", {"type": "host", "database": "app", "user": "app", "address": "10.0.0.0/24",
                                "method": "scram-sha-256", "options": SECRET}),
    receipt("hba_rule", "Pod", {"type": "local", "database": "app", "user": "app", "address": SECRET,
                                "method": "scram-sha-256"}),
])
def test_resolution_rejects_secret_and_credential_capable_receipt_fields(resolution_input, bad_receipt):
    session, command, _ = resolution_input
    command["receipts"].append(bad_receipt)
    for window in command["grader_windows"]:
        window["receipt_hash"] = digest(command["receipts"])
    with pytest.raises(ValueError, match="receipt") as error:
        record_resolution(session, command)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("field", ["passed", "observations"])
def test_resolution_rejects_credential_capable_grading_evidence(resolution_input, field):
    session, command, _ = resolution_input
    window = command["grader_windows"][0]
    if field == "passed":
        window["observations"]["business"][0][field] = {"data": {"arbitrary": SECRET}}
    else:
        window[field]["raw_response"] = SECRET
    with pytest.raises(ValueError, match="boolean result|requires business and persisting observations") as error:
        record_resolution(session, command)
    assert SECRET not in str(error.value)


def test_code_fix_diff_is_replaced_before_insert(resolution_input):
    from hashlib import sha256

    session, _, fixed_at = resolution_input
    diff = f"--- a/file\n+++ b/file\n+value = '{SECRET}'"
    image_digest = "sha256:" + "a" * 64
    code_fix = receipt("code_fix", "Deployment", {"image_digest": image_digest, "patch_diff": diff})
    inc = session.get()
    command = payload(inc, fixed_at, receipts=[code_fix])
    command["grader_windows"][1]["raw_response"] = {"kind": "Secret", "data": {"key": SECRET}}
    record = record_resolution(session, command)
    assert record.receipts == [receipt("code_fix", "Deployment", {
        "image_digest": image_digest, "patch_sha256": sha256(diff.encode()).hexdigest(),
    })]
    assert SECRET not in repr(record.grader_windows)
    hashed = payload(inc, fixed_at, receipts=record.receipts)
    assert record_resolution(session, hashed).id == record.id
    assert record_resolution(session, command).id == record.id
    session.execute.assert_called_once()


def test_harness_submission_and_product_share_the_ordered_patch_hash(resolution_input):
    from hashlib import sha256

    from evaluation.compound.resolution_submission import resolution_submission

    session, _, completed = resolution_input
    inc = session.get()
    resource = receipt("scale_replicas", "Deployment", {"/spec/replicas": 2})["resource"]
    scale = {"kind": "kubernetes", "resource": resource, "operation": {"op": "scale", "replicas": 2}}
    diff = "--- a/file\n+++ b/file\n+value = 'update'\n"
    code = {"kind": "code", "resource": resource, "image_digest": "sha256:" + "b" * 64}
    grade = {"completed_at": completed.timestamp(),
             "required_checks": {"business": ["requests"], "persisting": ["load"]}, "windows": [
        {"seconds": seconds, "started_at": completed.timestamp() + seconds,
         "observed_at": completed.timestamp() + seconds + 1,
         "business": {"requests": True}, "persisting": {"load": True},
         "check_observed_at": {"business": {"requests": completed.timestamp() + seconds + 1},
                               "persisting": {"load": completed.timestamp() + seconds + 1}}}
        for seconds in (180, 300)]}

    def make(rows):
        return resolution_submission(inc.evaluation_run_id, inc.id, rows, grade)

    with_diff = make([scale, {**code, "diff": diff}])
    with_hash = make([scale, {**code, "patch_sha256": sha256(diff.encode()).hexdigest()}])
    assert with_diff == with_hash
    assert with_diff["receipt_hash"] != make([{**code, "diff": diff}, scale])["receipt_hash"]
    record = record_resolution(session, with_diff)
    assert record.id == record_resolution(session, with_hash).id
    assert record.receipt_hash == with_diff["receipt_hash"] and record.verified_at is not None


@pytest.mark.parametrize("selector", [{"/spec/selector": {SELECTOR_KEY: "fixture-node-1"}},
                                       {SELECTOR_PATH: "fixture-node-1"}])
def test_resolution_accepts_ordered_reserved_service_and_configmap_fields(resolution_input, selector):
    session, _, completed = resolution_input
    ordered = [receipt("service_selector", "Service", selector),
               receipt("configmap_restore", "ConfigMap", {CONFIG_PATH: "1250"}, name="fixture-config")]
    row = record_resolution(session, payload(session.get(), completed, receipts=ordered))
    assert row.receipts == ordered
    assert row.verified_at is not None


@pytest.mark.parametrize("resource_field", ["kind", "namespace", "name", "uid"])
def test_resolution_requires_exact_reserved_resource_identity(resolution_input, resource_field):
    session, _, completed = resolution_input
    submitted = receipt("service_selector", "Service", {"/spec/selector/app": "shop-stock"})
    submitted["resource"][resource_field] = "different"
    with pytest.raises(ValueError, match="receipt"):
        record_resolution(session, payload(session.get(), completed, receipts=[submitted]))
    session.execute.assert_not_called()


@pytest.mark.parametrize("submitted", [
    receipt("service_selector", "Service", {"/spec/selector/app": SECRET}),
    receipt("service_selector", "Service", {"/spec/selector": {"app": SECRET}}),
    receipt("configmap_restore", "ConfigMap", {CONFIG_PATH: SECRET}, name="fixture-config"),
    receipt("configmap_restore", "ConfigMap", {CONFIG_PATH: "password=[REDACTED]"}, name="fixture-config"),
    receipt("configmap_restore", "ConfigMap", {"/data/clientPassword": SECRET}, name="fixture-config"),
    receipt("scale_replicas", "Deployment", {"/spec/replicas": 2}, name="another-deploy"),
])
def test_reserved_fields_reject_credentials_and_unreserved_resources(resolution_input, submitted):
    session, _, completed = resolution_input
    with pytest.raises(ValueError, match="receipt") as error:
        record_resolution(session, payload(session.get(), completed, receipts=[submitted]))
    session.execute.assert_not_called()
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("value", ["", "candidate_2.alpha", "a" * 63])
def test_reserved_selector_accepts_valid_label_values_without_registration(resolution_input, value):
    session, _, completed = resolution_input
    submitted = receipt("service_selector", "Service", {SELECTOR_PATH: value})
    command = payload(session.get(), completed, receipts=[submitted])
    assert record_resolution(session, command).verified_at is not None


@pytest.mark.parametrize("value", ["-bad", "bad.", "a" * 64, "two words", 42])
def test_reserved_selector_refuses_invalid_label_values(resolution_input, value):
    session, _, completed = resolution_input
    submitted = receipt("service_selector", "Service", {SELECTOR_PATH: value})
    with pytest.raises(ValueError, match="invalid receipt field or value"):
        record_resolution(session, payload(session.get(), completed, receipts=[submitted]))
    session.execute.assert_not_called()


@pytest.mark.parametrize("value", ["1800", "k8s-docs-imagepullbackoff.md",
                                   "sha256:" + digest("fixture"), b64encode(b"probe-timeout-ms=1800").decode()])
def test_reserved_configmap_accepts_new_value_and_refuses_unreserved_key(resolution_input, value):
    session, _, completed = resolution_input
    inc = session.get()
    row = receipt("configmap_restore", "ConfigMap", {CONFIG_PATH: value}, name="fixture-config")
    command = payload(inc, completed, receipts=[row])
    recorded = record_resolution(session, command)
    assert recorded.verified_at is not None
    assert recorded.receipts == [row]
    row["fields"]["/data/unreserved"] = "benign"
    with pytest.raises(ValueError, match="outside the incident reservation"):
        record_resolution(session, payload(inc, completed, receipts=[row]))


def test_reserved_configmap_rejects_credential_field_with_a_short_value(resolution_input):
    session, _, completed = resolution_input
    inc = session.get()
    path = "/data/PGPASSWORD"
    inc.handoff["evaluation_reservation"][-1]["fields"].append(path)
    row = receipt("configmap_restore", "ConfigMap", {path: "local"}, name="fixture-config")
    with pytest.raises(ValueError, match="invalid receipt field or value"):
        record_resolution(session, payload(inc, completed, receipts=[row]))
    session.execute.assert_not_called()


@pytest.mark.parametrize("nested", [False, True], ids=["field", "data-map"])
def test_reserved_configmap_rejects_credential_assignments_in_values_before_storage(resolution_input, nested):
    session, _, completed = resolution_input
    inc = session.get()
    inc.handoff["evaluation_reservation"][-1]["fields"].append("/data")
    value = "timeout=1800\nexport PGPASSWORD=local"
    fields = {"/data": {"probe-timeout-ms": value}} if nested else {CONFIG_PATH: value}
    row = receipt("configmap_restore", "ConfigMap", fields, name="fixture-config")
    with pytest.raises(ValueError, match="receipt contains credential material"):
        record_resolution(session, payload(inc, completed, receipts=[row]))
    session.execute.assert_not_called()


def test_reserved_configmap_rejects_url_path_credentials_before_storage(resolution_input):
    session, _, completed = resolution_input
    token = "sk-" + "syntheticFixtureValue"
    value = f"https://example.invalid/{token}/orders"
    row = receipt("configmap_restore", "ConfigMap", {CONFIG_PATH: value}, name="fixture-config")
    with pytest.raises(ValueError, match="receipt contains credential material"):
        record_resolution(session, payload(session.get(), completed, receipts=[row]))
    session.execute.assert_not_called()


def test_verified_documents_excludes_legacy_configmap_credentials(monkeypatch):
    from app import eval_resolution

    monkeypatch.setattr(eval_resolution, "epoch_state", lambda _: {})
    inc = SimpleNamespace(id=1, namespace="dev", workload="fixture", handoff={"signature": SIGNATURE}, signal_reasons=[])
    observed_at = datetime.now(timezone.utc)
    fields = [{CONFIG_PATH: "PGPASSWORD=local"}, {CONFIG_PATH: "timeout=1800"},
              {"/data/PGPASSWORD": "local"}, {CONFIG_PATH: b64encode(b"pwd=local").decode()}]
    stored = [SimpleNamespace(id=number, verified_at=observed_at, receipts=[
        receipt("configmap_restore", "ConfigMap", values, name="fixture-config")])
              for number, values in enumerate(fields, 1)]
    docs = verified_documents(SimpleNamespace(execute=lambda _: [(row, inc) for row in stored]))
    assert [doc.key for doc in docs] == ["evaluation-resolution-2.md"]


@needs_db
def test_synthetic_secret_never_enters_resolution_record_or_index(db_url):
    fixed_at = datetime.now(timezone.utc) - timedelta(minutes=20)
    with db.session() as s:
        start(s, fixed_at - timedelta(minutes=10))
        inc = incident(s, "safe-grade", fixed_at - timedelta(minutes=1))
        rejected = payload(inc, fixed_at, receipts=[receipt("configmap_restore", "Secret", {"/data/key": SECRET})])
        with pytest.raises(ValueError, match="action allowlist"):
            record_resolution(s, rejected)
        for planted in (receipt("service_selector", "Service", {"/spec/selector": {"app": SECRET}}),
                        receipt("configmap_restore", "ConfigMap", {CONFIG_PATH: SECRET}, name="fixture-config"),
                        receipt("configmap_restore", "ConfigMap", {CONFIG_PATH: "PGPASSWORD=local"}, name="fixture-config")):
            with pytest.raises(ValueError, match="receipt contains credential material"):
                record_resolution(s, payload(inc, fixed_at, receipts=[planted]))
        code_fix = receipt("code_fix", "Deployment", {"image_digest": "sha256:" + "a" * 64,
                                                       "patch_diff": f"--- a/file\n+++ b/file\n+value = '{SECRET}'"})
        command = payload(inc, fixed_at, receipts=[code_fix])
        command["grader_windows"][1]["raw_response"] = {"kind": "Secret", "data": {"key": SECRET}}
        record_id = record_resolution(s, command).id
        hashed = payload(inc, fixed_at, receipts=normalize_receipts([code_fix]))
        assert record_resolution(s, hashed).id == record_resolution(s, command).id == record_id
    with db.session() as s:
        record, = s.scalars(select(EvaluationResolution))
        assert record.id == record_id
        assert SECRET not in repr((record.receipts, record.grader_windows))
        assert record.receipts[0]["fields"].keys() == {"image_digest", "patch_sha256"}
        assert record.grader_windows[1]["remediation_completed_at"] == fixed_at.isoformat()
        doc, = verified_documents(s)
        assert SECRET not in doc.text and record.receipts[0]["fields"]["patch_sha256"] in doc.text
        assert index_documents(s, Keywords(), [doc]).documents == 1
        chunks = list(s.scalars(select(RagChunk.content).where(RagChunk.doc == doc.key)))
        assert chunks and all(SECRET not in chunk for chunk in chunks)


@needs_db
@pytest.mark.parametrize("status", ["recovery_review", "resolved"])
def test_verified_resolution_uses_second_window_in_both_memory_lookups(db_url, status):
    fixed_at = datetime.now(timezone.utc) - timedelta(minutes=20)
    with db.session() as s:
        start(s, fixed_at - timedelta(minutes=10))
        inc = incident(s, "graded", fixed_at - timedelta(minutes=1), status=status)
        command = payload(inc, fixed_at)
        verified = record_resolution(s, command)
        assert record_resolution(s, command).id == verified.id
        assert verified.receipts == command["receipts"]
        assert inc.status == status and inc.closed_at is None
        docs = verified_documents(s)
        assert len(docs) == 1
        assert index_documents(s, Keywords(), docs).documents == 1
        name = docs[0].key
        assert len(list(s.scalars(select(EvaluationResolution)))) == 1
        candidates = memory_candidates(s, ["eval_memory"], PRECEDENT_SOURCES)
        doc, candidate = live_memory_candidate(s, name)
        assert candidates == [candidate]
        assert doc.doc_key == name
        assert candidate["available_at"] == verified.verified_at.isoformat()
        assert best_memory(candidates, SIGNATURE, created_at=verified.verified_at - timedelta(microseconds=1)) is None
        assert best_memory(candidates, SIGNATURE, created_at=verified.verified_at)["doc"] == name
        assert compare_corpus(s, s.get(Setting, KEY).value, {**EMPTY_COUNTS, "verified-resolution": 1},
                              general=[])["matches"]


@needs_db
def test_failed_or_incomplete_grading_never_indexes_verified_memory(db_url):
    fixed_at = datetime.now(timezone.utc) - timedelta(minutes=20)
    with db.session() as s:
        start(s, fixed_at - timedelta(minutes=10))
        inc = incident(s, "failed-grade", fixed_at - timedelta(minutes=1))
        rejected = payload(inc, fixed_at)
        rejected["grader_windows"][1]["observations"] = {}
        with pytest.raises(ValueError, match="requires business and persisting observations"):
            record_resolution(s, rejected)
        wrong_run = {**rejected, "run_id": "different-run"}
        with pytest.raises(ValueError, match="specified evaluation run"):
            record_resolution(s, wrong_run)
        failed = payload(inc, fixed_at, passed=False)
        failed["grader_windows"][1]["passed"] = True
        row = record_resolution(s, failed)
        assert row.verified_at is None and record_resolution(s, failed).id == row.id
        with pytest.raises(ValueError, match="different resolution record"):
            record_resolution(s, payload(inc, fixed_at))
        assert verified_documents(s) == []
        assert memory_candidates(s, ["eval_memory"], PRECEDENT_SOURCES) == []

        late = payload(inc, fixed_at)
        late["grader_windows"][0]["started_at"] = late["grader_windows"][0]["observed_at"] = (
            fixed_at + timedelta(minutes=4)).isoformat()
        with pytest.raises(ValueError, match="must start within"):
            record_resolution(s, late)
        assert list(s.scalars(select(EvaluationResolution))) == [row]


def memory_doc(inc, key):
    return Document(key=key, title=key, kind="eval_memory", source="past-analysis",
                    source_uri=f"incident://{inc.id}", license="internal", text="# Test\n\nOOMKilled memory guidance.",
                    incident_id=inc.id)


@needs_db
def test_epoch_archive_and_reindex_do_not_resurrect_retired_chunks(db_url, tmp_path):
    now = datetime.now(timezone.utc)
    with db.session() as s:
        old = incident(s, "old", now - timedelta(hours=2))
        old_doc = memory_doc(old, "old.md")
        index_documents(s, Keywords(), [old_doc, internal("production.md", "OOMKilled guidance")])
        revised = replace(old_doc, text="# Changed guidance\n\nReview resource limits.")
        assert index_documents(s, Keywords(), [revised]).documents == 1
        assert index_documents(s, Keywords(), [old_doc]).skipped == 1
    with db.session() as s:
        start(s, now - timedelta(hours=1))
        assert retire_corpus(s, tmp_path / "dry", dry_run=True)["doc_keys"] == ["old.md"]
        assert not (tmp_path / "dry").exists()
        with pytest.raises(ValueError, match="only eval_memory"):
            retire_corpus(s, tmp_path, kind="runbook")
        receipt = retire_corpus(s, tmp_path)
        assert "OOMKilled memory guidance" in Path(receipt["archive"]).read_text()
    db.engine().dispose()
    db.init_db(db_url)
    with db.session() as s:
        assert index_documents(s, Keywords(), [old_doc, replace(old_doc, text="Changed evaluation memory")]).skipped == 2
        chunks = list(s.scalars(select(RagChunk)))
        assert all((chunk.retired_at is not None) == (chunk.doc == "old.md") for chunk in chunks)


@needs_db
def test_epoch_excludes_invalid_and_rehearsal_runs_from_ingest_and_freeze(db_url):
    now = datetime.now(timezone.utc)
    with db.session() as s:
        start(s, now - timedelta(hours=1))
        invalid = incident(s, "invalid", now - timedelta(minutes=40), analysis=True)
        rehearsal = incident(s, "rehearsal", now - timedelta(minutes=35), analysis=True)
        valid = incident(s, "valid", now - timedelta(minutes=30))
        s.add(AgentRun(incident_id=valid.id, role="cause_reasoner", provider="test", model="test",
                       status="succeeded", output={"summary": "analysis"}))
        legacy_invalid_doc = memory_doc(invalid, f"analysis-{invalid.id}.md")
        assert index_documents(s, Keywords(), [legacy_invalid_doc]).documents == 1
        mark_run(s, invalid.evaluation_run_id, "invalid")
        mark_run(s, rehearsal.evaluation_run_id, "rehearsal")
        assert index_documents(s, Keywords(), [
            legacy_invalid_doc, memory_doc(rehearsal, f"analysis-{rehearsal.id}.md")]).skipped == 2
        expected = {**EMPTY_COUNTS, "past-analysis": 1}
        assert not compare_corpus(s, s.get(Setting, KEY).value, expected, general=[])["matches"]
        with pytest.raises(ValueError, match="expected counts"):
            freeze_corpus(s, expected, general=[])
        docs = analysis_documents(s)
        assert [doc.incident_id for doc in docs] == [valid.id]
        assert index_documents(s, Keywords(), docs).documents == 1
        manifest = freeze_corpus(s, expected, general=[])
        assert [entry["doc_key"] for entry in manifest["documents"]] == [f"analysis-{valid.id}.md"]
        assert [entry["incident_id"] for entry in manifest["inheritance"]] == [valid.id]


def test_freeze_cli_requires_expected_source_counts(capsys, monkeypatch):
    def unexpected(_):
        pytest.fail("a freeze with no counts reached database setup")

    monkeypatch.setattr(evalrun, "_corpus_command", unexpected)
    with pytest.raises(SystemExit) as error:
        evalrun.main(["corpus-epoch", "freeze"])
    assert error.value.code == 2
    assert "--expect" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        evalrun.main(["corpus-epoch", "freeze", "--expect", "{}"])
    assert "--general" in capsys.readouterr().err


def test_corpus_check_compares_configured_sources_and_indexed_sources(monkeypatch):
    from app import eval_corpus

    entries = []
    monkeypatch.setattr(eval_corpus, "_active_entries", lambda *_args, **_kwargs: entries)
    session = SimpleNamespace(scalars=lambda _: [], scalar=lambda _: 0)
    epoch = {"id": "test-series", "started_at": datetime.now(timezone.utc).isoformat(), "manifest": None}
    assert compare_corpus(session, epoch, EMPTY_COUNTS, general=[])["matches"]
    expected = {source: count for source, count in EMPTY_COUNTS.items() if source != "internal-runbook"}
    missing = compare_corpus(session, epoch, expected, general=[])
    assert not missing["matches"] and missing["missing_expected_sources"] == ["internal-runbook"]
    entries.append({"kind": "runbook", "source": "unexpected", "doc_key": "extra.md", "content_hash": "a" * 64})
    extra = compare_corpus(session, epoch, EMPTY_COUNTS, general=[])
    assert not extra["matches"] and extra["unexpected_sources"] == ["unexpected"]


@pytest.mark.parametrize("mismatch", [False, True])
def test_general_check_cli_compares_independent_deployed_inventory_both_ways(monkeypatch, capsys, mismatch):
    from app import eval_corpus, rag_cli
    from app.rag_ingest import load_public_documents, load_reference_guides, load_runbook_documents

    root = Path(rag_cli.__file__).resolve().parent.parent
    runbooks = root / "runbooks"
    approved = json.loads((root / "reference" / "APPROVED.json").read_text())["guides"]
    documents = [*load_runbook_documents(runbooks), *load_public_documents(),
                 *load_reference_guides(root / "reference", approved)]
    entries = [{"kind": doc.kind, "doc_key": doc.key, "source": doc.source, "content_hash": doc.version_hash}
               for doc in documents]
    missing = next(entry for entry in entries if entry["kind"] == "public_doc")
    guide = next(entry for entry in entries if entry["kind"] == "reference_guide")
    stale = {**guide, "content_hash": "0" * 64}
    if mismatch:
        entries.remove(missing)
        entries[entries.index(guide)] = stale
    session = object()
    monkeypatch.setattr(rag_cli, "get_settings", lambda: SimpleNamespace(runbooks_dir=runbooks, sqlalchemy_url=lambda: None))
    monkeypatch.setattr(db, "init_db", lambda _: None)
    monkeypatch.setattr(db, "session", lambda: nullcontext(session))
    monkeypatch.setattr(eval_corpus, "lock_corpus", lambda _: None)
    active = Mock(return_value=entries)
    monkeypatch.setattr(eval_corpus, "_active_entries", active)
    monkeypatch.setattr(sys, "argv", ["rag_cli", "check-general"])

    if mismatch:
        with pytest.raises(SystemExit) as stopped:
            rag_cli.main()
        assert stopped.value.code == 1
    else:
        rag_cli.main()
    evidence = json.loads(capsys.readouterr().out)
    assert evidence["matches"] is not mismatch
    assert {row["source"] for row in evidence["expected_general_documents"]} >= {
        "internal-runbook", "liveprobe-reference-guide", "kubernetes-docs", "wikitech-incident"}
    active.assert_called_once_with(session, {}, keys=[], include_general=True)

    def identity(entry):
        return {key: value for key, value in entry.items() if key != "kind"}

    if mismatch:
        assert sorted(evidence["missing_general_documents"], key=lambda row: row["doc_key"]) == sorted(
            [identity(missing), identity(guide)], key=lambda row: row["doc_key"])
        assert evidence["unexpected_general_documents"] == [identity(stale)]
    else:
        assert not evidence["missing_general_documents"] and not evidence["unexpected_general_documents"]


@pytest.mark.parametrize(("field", "different"), [("doc_key", "stale.md"), ("content_hash", "b" * 64)])
def test_freeze_refuses_same_count_general_document_swaps(monkeypatch, field, different):
    from app import eval_corpus

    approved = {"doc_key": "approved.md", "source": "internal-runbook", "content_hash": "a" * 64}
    swap = {**approved, field: different}
    row = SimpleNamespace(value={"id": "test-series", "started_at": datetime.now(timezone.utc).isoformat(),
                                 "manifest": None})
    session = SimpleNamespace(scalars=lambda _: [], scalar=lambda _: 0, get=lambda *_: row)
    counts = {**EMPTY_COUNTS, "internal-runbook": 1}
    monkeypatch.setattr(eval_corpus, "_active_entries", lambda *_args, **_kwargs: [{**swap, "kind": "runbook"}])
    monkeypatch.setattr(eval_corpus, "lock_corpus", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(eval_corpus, "_inheritance_snapshot", lambda *_: [])
    check = compare_corpus(session, row.value, counts, general=[approved])
    assert check["actual"] == counts
    assert check["missing_general_documents"] == [approved]
    assert check["unexpected_general_documents"] == [swap]
    with pytest.raises(ValueError, match="approved general documents"):
        freeze_corpus(session, counts, general=[approved])
    assert row.value["manifest"] is None
    assert freeze_corpus(session, counts, general=[swap])["documents"][0][field] == different


@needs_db
def test_freeze_refuses_source_outside_expected_counts(db_url):
    with db.session() as s:
        epoch = start_epoch(s, "extra-source")
        doc = replace(internal("extra.md", "Extra guidance"), source="unplanned-source")
        assert index_documents(s, Keywords(), [doc]).documents == 1
        check = compare_corpus(s, epoch, EMPTY_COUNTS, general=[])
        assert not check["matches"] and check["unexpected_sources"] == ["unplanned-source"]
        with pytest.raises(ValueError, match="expected counts"):
            freeze_corpus(s, EMPTY_COUNTS, general=[])
        assert s.get(Setting, KEY).value["manifest"] is None


@needs_db
def test_freeze_refuses_missing_required_general_source(db_url):
    with db.session() as s:
        epoch = start_epoch(s, "missing-source")
        expected = {**EMPTY_COUNTS, "internal-runbook": 1}
        check = compare_corpus(s, epoch, expected, general=[])
        assert not check["matches"] and check["actual"]["internal-runbook"] == 0
        with pytest.raises(ValueError, match="expected counts"):
            freeze_corpus(s, expected, general=[])
        del expected["internal-runbook"]
        check = compare_corpus(s, epoch, expected, general=[])
        assert not check["matches"] and check["missing_expected_sources"] == ["internal-runbook"]
        with pytest.raises(ValueError, match="expected counts"):
            freeze_corpus(s, expected, general=[])
        with pytest.raises(ValueError, match="expected counts"):
            freeze_corpus(s)
        assert s.get(Setting, KEY).value["manifest"] is None


@needs_db
def test_frozen_retrieval_and_inheritance_ignore_new_incidents(db_url):
    frozen_model_time = datetime.now(timezone.utc)
    earlier_remedy = frozen_model_time - timedelta(minutes=35)
    with db.session() as s:
        start(s, frozen_model_time - timedelta(hours=1))
        resolved = incident(s, "original", earlier_remedy - timedelta(minutes=3), status="resolved")
        record_resolution(s, payload(resolved, earlier_remedy))
        old_key = verified_documents(s)[0].key
        prior = incident(s, "prior", frozen_model_time - timedelta(minutes=15), precedent=old_key)
        guide = internal("first.md", "ordinary guidance")
        index_documents(s, Keywords(), [guide, *verified_documents(s)])
        freeze_corpus(s, {**EMPTY_COUNTS, "verified-resolution": 1, "internal-runbook": 1},
                      general=[{"doc_key": guide.key, "source": guide.source, "content_hash": guide.version_hash}])
        pin = corpus_pin(s.get(Setting, KEY).value)
        previous_id = prior.id

    engine = Engine(AppConfig(), Settings(), None, None, RAG(Keywords()))
    evalrun.configure_engine_retrieval(engine, {"rag": "on"}, pin)
    # Keep the same input across both lookups, including the temporal continuity window.
    current = {"namespace": "dev", "workload": "shop-stock",
               "created_at": (frozen_model_time + timedelta(minutes=10)).isoformat()}

    def lookup():
        general = engine._rag("OOMKilled memory")
        hits = []
        engine._memory_precedent(SIGNATURE, hits, created_at=current["created_at"])
        inherited = engine._inherit_precedent(1000, current, SIGNATURE, [], signature_v2=SIGNATURE)
        return [hit["doc"] for hit in general], {hit["doc"] for hit in hits}, inherited

    before = lookup()
    assert set(before[0]) == {"first.md"}
    assert before[1] == {old_key}
    assert before[2]["from_incident"] == previous_id
    with db.session() as s:
        extra = incident(s, "b2", datetime.now(timezone.utc))
        # A later input refers to an earlier frozen document. A live continuity scan would prefer it.
        for index in range(6):
            incident(s, f"later-{index}", datetime.now(timezone.utc), precedent=old_key)
        doc = memory_doc(extra, "late.md")
        index_documents(s, Keywords(), [doc, internal("late-guide.md", "OOMKilled memory")])
    assert lookup() == before

    with db.session() as s:
        index_documents(s, Keywords(), [internal("first.md", "changed frozen text")])
    with pytest.raises(ValueError, match="matching frozen corpus"):
        lookup()


# C4 (2026-12-15): an epoch can start at an earlier instant so earlier valid evaluation memory is in scope.

def test_epoch_since_admits_earlier_valid_memory_and_keeps_the_rules(db_url):
    from app.eval_corpus import document_ids, epoch_state, mark_run

    earlier = datetime.now(timezone.utc) - timedelta(days=3)
    with db.session() as s:
        kept = incident(s, "c4-kept", earlier + timedelta(hours=1))
        flagged = incident(s, "c4-flagged", earlier + timedelta(hours=2))
        before = incident(s, "c4-before", earlier - timedelta(hours=1))
        for inc, key in ((kept, "kept.md"), (flagged, "flagged.md"), (before, "before.md")):
            assert index_documents(s, Keywords(), [memory_doc(inc, key)]).documents == 1
        mark_run(s, "c4-flagged", "invalid")
    with db.session() as s:
        epoch = start_epoch(s, "c4-since", since=earlier.isoformat())
        assert epoch["started_at"] == earlier.astimezone(timezone.utc).isoformat()
        scoped = set(s.scalars(document_ids(s, epoch_state(s), memory_only=False)))
        keys = {doc.doc_key for doc in s.scalars(select(RagDocument).where(RagDocument.id.in_(scoped)))}
    assert "kept.md" in keys and "flagged.md" not in keys and "before.md" not in keys


@pytest.mark.parametrize("since", ["2026-12-09T00:00:00", "not a time", "2999-01-01T00:00:00+00:00"])
def test_epoch_since_refuses_naive_invalid_or_future_times(db_url, since):
    with db.session() as s:
        with pytest.raises(ValueError, match="start time"):
            start_epoch(s, "c4-bad", since=since)


def test_epoch_since_is_idempotent_and_refuses_a_different_start(db_url):
    earlier = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0)
    with db.session() as s:
        first = start_epoch(s, "c4-same", since=earlier.isoformat())
        assert start_epoch(s, "c4-same", since=earlier.isoformat()) == first
        assert start_epoch(s, "c4-same") == first  # without --since the existing epoch is returned as before
        with pytest.raises(ValueError, match="different start time"):
            start_epoch(s, "c4-same", since=(earlier - timedelta(hours=1)).isoformat())
