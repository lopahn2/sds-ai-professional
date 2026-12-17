"""Plan execution receipts in past-analysis memory."""
from dataclasses import replace
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db, resolution_memory as memory
from app.commands import changes
from app.models import AgentRun, Incident, OperatorCommand, RagChunk, RagDocument, RemediationPlan
from app.rag import chunk_markdown
from app.rag_ingest import index_documents
from conftest import needs_db
from test_past_analysis_index import Embed, T0, add
from test_rr_d_memory import SIGNATURE, START, VIEW, engine, seed_incident

FAKE_CREDENTIAL = "sk-synthetic-example"
ANNOTATION_KEY = "probe_AKIA0000000000000000"
ANNOTATION_PATCH = {
    "op": "patch", "kind": "Deployment", "name": "store-stock", "patch": [
        {"op": "add", "path": f"/metadata/annotations/{ANNOTATION_KEY}", "value": "probe"},
    ],
}
HBA = {"type": "hba_rule", "action": "add", "service": "store-db-node-1",
       "rule": {"type": "host", "database": "store", "user": "stock_app",
                "address": "192.0.2.0/24", "method": "scram-sha-256"}}
READ = {"type": "sql_read", "service": "store-db-node-1", "query": "unindexed diagnostic query"}
WRITE = {"op": "patch", "kind": "Service", "name": "store-db",
         "patch": {"spec": {"selector": {"node": "node-1"}}}}
RESTART = {"op": "restart", "kind": "Deployment", "name": "store-stock"}


def plan(pid, status, *, approved=True, steps=(), receipts=(), **attrs):
    return RemediationPlan(id=pid, incident_id=1, origin="engine", status=status,
                           approved_at=T0 + timedelta(seconds=pid) if approved else None,
                           steps={"private": list(steps)}, result={"execution": {"dependency": list(receipts)}},
                           summary_ko="Unindexed model plan summary", **attrs)


def command(cid, operations, *, status="succeeded", result=None):
    return OperatorCommand(id=cid, incident_id=1, actor="liveprobe", instruction="Unindexed operator instruction",
                           status=status, plan={"operations": operations}, result=result)


def verified_plan():
    return plan(12, "succeeded", steps=[READ, HBA], command_id=7, receipts=[
        {"index": 1, "step": "hba_rule", "outcome": "applied"},
        {"index": 0, "step": "sql_read", "outcome": "applied", "diagnostic_read": True,
         "output": "Unindexed query rows"},
    ])


def test_plan_memory_rendering_preserves_order_and_blocks_sensitive_values():
    fixture = verified_plan()
    operations = [WRITE, RESTART, {"op": "patch", "kind": "Deployment", "name": "store-stock", "patch": [
        {"op": "replace", "path": "/spec/template/spec/containers/0/resources/limits/cpu", "value": "1000m"},
    ]}, {"op": "patch", "kind": "Secret", "name": "store-credentials", "patch": {
        "stringData": {"opaque": "unindexed opaque credential"},
    }}, {"op": "patch", "kind": "Service", "name": "secondary-db", "patch": [
        {"op": "replace", "path": "/spec/selector", "value": {"node": FAKE_CREDENTIAL}},
    ]}]
    session = SimpleNamespace(execute=lambda _: [(fixture, command(7, operations))])
    lines, recovered = memory._executed_plan_lines(session, SimpleNamespace(id=1))
    assert recovered
    assert lines == [
        "plan 12: recovered (verified) — "
        "hba_rule add on store-db-node-1: host store stock_app 192.0.2.0/24 scram-sha-256; "
        "patch Service/store-db /spec/selector (value omitted); restart Deployment/store-stock; "
        "set Deployment/store-stock resources/limits/cpu=1000m; patch Secret/store-credentials [REDACTED]; "
        "patch Service/secondary-db /spec/selector (value omitted)",
    ]
    assert FAKE_CREDENTIAL not in lines[0]


def test_plan_memory_omits_dynamic_annotation_key_from_document():
    inc = SimpleNamespace(id=1, namespace="dev", workload="store-stock", signal_reasons=[])
    fixture = plan(12, "succeeded", command_id=7)
    session = SimpleNamespace(execute=lambda _: [(fixture, command(7, [ANNOTATION_PATCH]))])
    lines, _ = memory._executed_plan_lines(session, inc)
    document = memory.analysis_memory_text(
        inc, signature_tokens=[], analysis_tokens=[], confirmation=memory.PLAN_RECOVERED,
        level=None, cause=None, verdict=None, action_type=None, action_status=None,
        steps=[], executed_plans=lines,
    )
    assert "patch Deployment/store-stock /metadata/annotations (value omitted)\n" in document
    assert ANNOTATION_KEY not in document


def test_plan_memory_omits_prefixed_sensitive_selector_in_value_only_diff():
    key = "corp.example/bearer_token"
    before = {"spec": {"selector": {key: "prior-demo-value", "app": "store"}}}
    after = {"spec": {"selector": {key: "opaque-demo-value", "app": "store"}}}
    operation = {**WRITE, "patch": after}
    child = command(7, [operation])
    child.dry_run = [{"op_index": 0, "diff": changes(before, after)}]
    fixture = plan(12, "succeeded", command_id=7)
    session = SimpleNamespace(execute=lambda _: [(fixture, child)])

    lines, _ = memory._executed_plan_lines(session, SimpleNamespace(id=1))

    assert lines == ["plan 12: recovered (verified) — patch Service/store-db /spec/selector (value omitted)"]


@pytest.mark.parametrize("value", ["corp.example/bearer_token=synthetic", "node_AKIA" + "0" * 16, "probe_KW-04"])
def test_plan_memory_omits_all_selector_values(value):
    operation = {**WRITE, "patch": {"spec": {"selector": {"node": value}}}}
    assert memory._kubernetes_plan_step(operation, []) == "patch Service/store-db /spec/selector (value omitted)"


@pytest.mark.parametrize("value", ["+1000m", "-1000m", "1e3", "2n", "1Mi extra", True])
def test_plan_memory_omits_quantities_outside_allowlist(value):
    path = "/spec/template/spec/containers/0/resources/limits/cpu"
    operation = {"op": "patch", "kind": "Deployment", "name": "store-stock", "patch": [
        {"op": "replace", "path": path, "value": value},
    ]}
    assert memory._kubernetes_plan_step(operation, []) == f"patch Deployment/store-stock {path} (value omitted)"


@pytest.mark.parametrize(("value", "field"), [(1, "/spec/replicas=1"), (0, "/spec/replicas=0"),
                                               (True, "/spec/replicas (value omitted)"),
                                               (-1, "/spec/replicas (value omitted)"),
                                               ("1", "/spec/replicas (value omitted)")])
def test_plan_memory_only_renders_nonnegative_integer_replicas(value, field):
    target = {"kind": "Deployment", "name": "store-stock"}
    assert memory._kubernetes_plan_step({**target, "op": "scale", "replicas": value}, []) == (
        f"scale Deployment/store-stock {field}")
    patch = {"spec": {"replicas": value}}
    assert memory._kubernetes_plan_step({**target, "op": "patch", "patch": patch}, []) == (
        f"patch Deployment/store-stock {field}")


@pytest.mark.parametrize("user", ["probe_kw-04", "probe.c2c", "probe_c2c", "c2c_probe", "probe_ki-02",
                                  FAKE_CREDENTIAL, "node_AKIA" + "0" * 16, "node_akia" + "0" * 16,
                                  "probe_ghp_synthetic", "bearer_token=synthetic", "one,two"])
def test_plan_memory_omits_hba_users_outside_allowlist(user):
    step = {**HBA, "rule": {**HBA["rule"], "user": user}}
    assert memory._dependency_plan_step(step) == (
        "hba_rule add on store-db-node-1: host store user (value omitted) 192.0.2.0/24 scram-sha-256")


@pytest.mark.parametrize(("field", "value"), [("type", "hostgssenc"), ("database", "c42"),
                                              ("address", "all"), ("address", "192.0.2.1"),
                                              ("address", "fe80::1%synthetic/128"), ("method", "trust")])
def test_plan_memory_omits_other_hba_fields_outside_allowlist(field, value):
    step = {**HBA, "rule": {**HBA["rule"], field: value}}
    assert f"{field} (value omitted)" in memory._dependency_plan_step(step)


def test_plan_memory_normalizes_hba_cidr():
    step = {**HBA, "rule": {**HBA["rule"], "address": "192.0.2.1/24"}}
    assert memory._dependency_plan_step(step) == (
        "hba_rule add on store-db-node-1: host store stock_app 192.0.2.0/24 scram-sha-256")


def test_plan_memory_attributes_reverification_to_original_execution():
    first = plan(12, "unrecovered", command_id=7)
    loop = plan(13, "succeeded", approved=False)
    loop.steps = {"reverify_of": first.id}
    rows = [(first, command(7, [RESTART]))]
    session = SimpleNamespace(execute=lambda _: rows)
    inc = SimpleNamespace(id=1)

    lines, recovered = memory._executed_plan_lines(session, inc)
    assert not recovered
    assert lines == ["plan 12: executed, not recovered — restart Deployment/store-stock"]

    rows.append((loop, None))
    lines, recovered = memory._executed_plan_lines(session, inc)
    assert recovered
    assert lines == ["plan 12: recovered (verified) — restart Deployment/store-stock"]


def test_verified_plan_memory_uses_confirmed_precedent_threshold_and_checks():
    current = ["x", "y", "z"]
    text = (f"analysis_signature: x y\nconfirmation: {memory.PLAN_RECOVERED}\n"
            f"{memory.ANALYSIS_STEPS_HEADING}\n1. Inspect the rollout history\n")
    hit = {"source": memory.PAST_ANALYSIS, "doc": "analysis-1.md", "ref": "R1", "content": text}
    match = memory.precedent([hit], current)
    assert match["confirmation"] == memory.PLAN_RECOVERED
    assert match["verified"] is False
    assert memory.CONFIRMATION_WEIGHT[match["confirmation"]] == memory.CONFIRMATION_WEIGHT["auto_fix_observed"]
    assert memory.precedent_checks(match, [hit])["items"] == ["Inspect the rollout history"]


TOP_CAUSE = "The connection pool is saturated"
RETRY_CAUSE = "Caller retries amplify incoming traffic"
SELECTOR_CAUSE = "The Service selector does not match the Pods"
CANDIDATE_CHECK = ("Candidate from the earlier analysis; the earlier recovery may not have addressed it. "
                   "Confirm or refute against current evidence.")


def candidate_document(plan_rows=(), *, output=None, workflow_status="verified"):
    if output is None:
        output = {"root_cause_candidates": [
            {"cause": RETRY_CAUSE, "confidence": 0.8},
            {"cause": TOP_CAUSE, "confidence": 0.9},
            {"cause": SELECTOR_CAUSE, "confidence": 0.6},
            {"cause": "A fourth candidate", "confidence": 0.5},
        ]}
    run = AgentRun(id=4, role="cause_reasoner", output=output)
    inc = SimpleNamespace(id=1, namespace="dev", workload="store-stock", signal_reasons=[], status="closed",
                          evaluation_run_id=None,
                          fingerprint="dev/store-stock", handoff={**output, "signature": ["pool_saturated"],
                                                                 "workflow_status": workflow_status},
                          severity_level="COMPLEX", closed_at=T0, updated_at=T0, family_hint=None)

    def scalars(statement):
        if statement.column_descriptions[0]["entity"] is AgentRun:
            return [run]
        return SimpleNamespace(first=lambda: None)

    def execute(statement):
        assert statement.column_descriptions[0]["entity"] is RemediationPlan
        return plan_rows

    return memory.analysis_document(SimpleNamespace(scalars=scalars, execute=execute), inc)


def test_recovered_plan_checks_non_top_candidates_across_citation_chunks():
    plan_rows = [(plan(12, "succeeded", command_id=7), command(7, [RESTART]))]
    doc = candidate_document(plan_rows, output={
        "root_cause_candidates": [{"cause": TOP_CAUSE}, {"cause": RETRY_CAUSE}, {"cause": SELECTOR_CAUSE}],
        "recommended_steps": ["Inspect the rollout history"],
    })
    assert (f"{memory.CAUSE_CANDIDATES_HEADING}\n- [top] {TOP_CAUSE}\n- {RETRY_CAUSE}\n- {SELECTOR_CAUSE}\n"
            f"{memory.ANALYSIS_STEPS_HEADING}\n1. Inspect the rollout history\n"
            f"{memory.EXECUTED_PLANS_HEADING}\n"
            "plan 12: recovered (verified) — restart Deployment/store-stock\n") in doc.text
    assert "unaddressed_candidates" not in doc.meta

    row = SimpleNamespace(doc_key=doc.key, **vars(doc))
    indexed = memory.memory_candidate(row, T0)
    split_in_retry = len(f"[{doc.key}]\n") + doc.text.index(RETRY_CAUSE) + 10
    chunks = [SimpleNamespace(**vars(chunk), id=i, locator=f"chunk-{i}")
              for i, chunk in enumerate(chunk_markdown(doc.key, doc.text, size=split_in_retry), 1)]
    assert not any(RETRY_CAUSE in chunk.content for chunk in chunks)
    hits = engine()._memory_reference(SimpleNamespace(scalars=lambda _: chunks),
                                      SimpleNamespace(id=1, **vars(doc)), indexed, 1)
    match = memory.precedent(hits, doc.meta["signature"], current_v2=doc.meta["analysis_signature"])
    assert match["confirmation"] == memory.PLAN_RECOVERED
    assert memory.precedent_checks(match, hits)["items"] == [
        "Inspect the rollout history", f"{CANDIDATE_CHECK} {RETRY_CAUSE}", f"{CANDIDATE_CHECK} {SELECTOR_CAUSE}",
    ]


@pytest.mark.parametrize("confirmation", ["verifier_supported", "auto_fix_observed", "unconfirmed"])
def test_candidate_checks_depend_on_confirmation_without_an_executed_plan(confirmation):
    doc = candidate_document(workflow_status="unverified" if confirmation == "unconfirmed" else "verified")
    text = doc.text.replace("verifier_supported", confirmation) if confirmation == "auto_fix_observed" else doc.text
    assert f"{memory.CAUSE_CANDIDATES_HEADING}\n- [top] {TOP_CAUSE}\n- {RETRY_CAUSE}\n- {SELECTOR_CAUSE}\n" in text
    assert "A fourth candidate" not in text and memory.EXECUTED_PLANS_HEADING not in text
    hit = {"ref": "R1", "doc": doc.key, "source": doc.source, "content": text}
    match = memory.precedent([hit], doc.meta["analysis_signature"])
    assert match["confirmation"] == confirmation
    checks = memory.precedent_checks(match, [hit])
    if confirmation == "unconfirmed":
        assert checks is None
    else:
        prefix = memory._CANDIDATE_CHECK if confirmation == "auto_fix_observed" else memory._DIAGNOSIS_CANDIDATE_CHECK
        assert checks["items"] == [f"{prefix} {RETRY_CAUSE}", f"{prefix} {SELECTOR_CAUSE}"]


SHARED_CAUSE_PREFIX = ("The observed load continued to climb under sustained demand. " * 7)[:300]


@pytest.mark.parametrize(("top", "alternative", "stored"), [
    pytest.param(SHARED_CAUSE_PREFIX + " because of caller retries",
                 SHARED_CAUSE_PREFIX + " because of pool saturation", SHARED_CAUSE_PREFIX, id="same-after-clipping"),
    pytest.param(TOP_CAUSE, "High raw — log volume saturated the collector",
                 "High raw  log volume saturated the collector", id="consecutive-spaces"),
])
def test_candidate_checks_preserve_the_stored_alternative(top, alternative, stored):
    doc = candidate_document(output={"root_cause_candidates": [
        {"cause": alternative, "confidence": 0.8}, {"cause": top, "confidence": 0.9},
    ]})
    assert f"\n- {stored}\n" in doc.text
    hit = {"ref": "R1", "doc": doc.key, "source": doc.source, "content": doc.text}
    match = memory.precedent([hit], doc.meta["analysis_signature"])
    assert match["confirmation"] == "verifier_supported"
    checks = memory.precedent_checks(match, [hit])
    assert checks is not None
    assert checks["items"] == [f"{memory._DIAGNOSIS_CANDIDATE_CHECK} {stored}"]


@pytest.mark.parametrize(("cause", "expected"), [
    ("  Caller   retries amplify traffic!  ", "Caller retries amplify traffic"),
    ("The observed load continued to climb under sustained demand. " * 7,
     ("The observed load continued to climb under sustained demand. " * 7)[:300]),
    ("Configuration revealed " + FAKE_CREDENTIAL, ""),
    ('The selector changed from "node-blue" to "node-green"', ""),
    ("The selector app=blue matched no Pods", ""),
    ("The selector uses node-blue", "The selector uses node-blue"),
])
def test_candidate_text_uses_the_same_screen_and_clip_as_the_top_cause(cause, expected):
    output = {"root_cause_candidates": [{"cause": cause}, {"cause": RETRY_CAUSE}]}
    heading = f"{memory.CAUSE_CANDIDATES_HEADING}\n"
    doc = candidate_document(output=output)
    assert f"cause (model output, verifier_supported): {expected or 'not recorded'}\n" in doc.text
    expected_candidates = f"- [top] {expected}\n" if expected else ""
    assert doc.text.partition(heading)[2] == f"{expected_candidates}- {RETRY_CAUSE}\n"

    output["root_cause_candidates"].reverse()
    doc = candidate_document(output=output)
    expected_alternative = f"- {expected}\n" if expected else ""
    assert doc.text.partition(heading)[2] == f"- [top] {RETRY_CAUSE}\n{expected_alternative}"


@pytest.mark.parametrize(("prefix", "cause"), [("- [top] ", TOP_CAUSE), ("- ", RETRY_CAUSE)])
def test_analysis_audit_screens_candidate_bullets(prefix, cause):
    doc = candidate_document()
    text = doc.text.replace(f"- {SELECTOR_CAUSE}", "- High raw  log volume saturated the collector")
    chunks = [SimpleNamespace(**vars(chunk), id=i)
              for i, chunk in enumerate(chunk_markdown(doc.key, text), 1)]
    assert memory._unsafe_analysis_chunk_ids(chunks) == []

    unsafe = text.replace(f"{prefix}{cause}", f"{prefix}Configuration revealed {FAKE_CREDENTIAL}")
    chunks = [SimpleNamespace(**vars(chunk), id=i)
              for i, chunk in enumerate(chunk_markdown(doc.key, unsafe), 1)]
    assert memory._unsafe_analysis_chunk_ids(chunks)


@pytest.mark.parametrize(("old_format", "coverage"), [(11, False), (12, False), (12, True)])
def test_analysis_documents_rebuilds_old_layout_with_unchanged_timestamps(monkeypatch, old_format, coverage):
    doc = candidate_document([])
    meta = {**doc.meta, "memory_format": old_format, "plan_updated_at": None}
    if old_format == 11:
        old_text = doc.text.partition(f"{memory.CAUSE_CANDIDATES_HEADING}\n")[0]
    else:
        old_text = doc.text.replace(f"- [top] {TOP_CAUSE}", f"- {TOP_CAUSE}")
    if coverage:
        old_text = old_text.replace(f"- {RETRY_CAUSE}", f"- not shown to be acted on: {RETRY_CAUSE}")
        meta["unaddressed_candidates"] = [RETRY_CAUSE]
    legacy = replace(doc, text=old_text, meta=meta)
    inc = SimpleNamespace(id=doc.incident_id, updated_at=T0)
    row = RagDocument(doc_key=legacy.key, incident_id=legacy.incident_id, version_hash=legacy.version_hash, meta=meta)
    session = SimpleNamespace(scalars=lambda _: [row], execute=lambda _: [(inc, None)], get=lambda *_args, **_kwargs: None,
                              get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")))
    monkeypatch.setattr(memory, "past_analysis_enabled", lambda _: True)
    monkeypatch.setattr(memory, "analysis_document", lambda _, __, *, evaluation_epoch: doc)

    assert memory.memory_candidate(SimpleNamespace(doc_key=legacy.key, **vars(legacy)), T0) is None
    rebuilt, = memory.analysis_documents(session)
    assert rebuilt.version_hash != legacy.version_hash
    assert rebuilt.meta["memory_format"] == 13
    assert "unaddressed_candidates" not in rebuilt.meta
    assert memory.CAUSE_CANDIDATES_HEADING in rebuilt.text
    row.version_hash, row.meta = rebuilt.version_hash, rebuilt.meta
    assert memory.analysis_documents(session) == []


@pytest.fixture
def indexed_plan_recovery(db_url):
    recovered_at = START - timedelta(minutes=1)
    earlier = (recovered_at - timedelta(seconds=30)).astimezone(timezone(timedelta(hours=9)))
    with db.session() as s:
        seed_incident(s, 1, status="recovery_review", closed=False, handoff={
            "signature": SIGNATURE, "signature_v2": SIGNATURE,
            "observed_recovery": {"plan_id": 12, "observations": [
                {"observed_at": earlier.isoformat()},
                {"observed_at": "garbled"},
                {"observed_at": recovered_at.isoformat().replace("+00:00", "Z")},
            ]},
        })
        s.add(command(7, [RESTART]))
        s.flush()
        s.add(plan(12, "succeeded", command_id=7))
        doc, = memory.analysis_documents(s)
        assert doc.meta["closed_at"] is None
        assert doc.meta["confirmation"] == memory.PLAN_RECOVERED
        assert index_documents(s, Embed(), [doc]).documents == 1
    return doc, recovered_at


@needs_db
def test_reviewed_plan_recovery_becomes_precedent_at_latest_observation(indexed_plan_recovery):
    doc, recovered_at = indexed_plan_recovery
    with db.session() as s:
        earlier = seed_incident(s, 2, status="analyzing", age=2, closed=False)
        later = seed_incident(s, 3, status="analyzing", age=0, closed=False)
        candidate, = memory.memory_candidates(s, [doc.kind], [doc.source])
        assert candidate["closed_at"] == recovered_at.isoformat()
        assert memory.live_memory_candidate(s, doc.key)[1] == candidate
        assert memory.best_memory([candidate], SIGNATURE, created_at=recovered_at) is None
        assert memory.best_memory([candidate], SIGNATURE, created_at=later.created_at, exclude_incident=1) is None

    runner = engine()
    hits = []
    runner._memory_precedent(SIGNATURE, hits, iid=earlier.id, created_at=earlier.created_at, signature_v2=SIGNATURE)
    assert hits == []
    runner._memory_precedent(SIGNATURE, hits, iid=later.id, created_at=later.created_at, signature_v2=SIGNATURE)
    match = memory.precedent(hits, SIGNATURE, current_v2=SIGNATURE)
    assert match["doc"] == doc.key
    assert match["confirmation"] == memory.PLAN_RECOVERED


@needs_db
def test_inheritance_rechecks_live_recovery_time(indexed_plan_recovery):
    doc, recovered_at = indexed_plan_recovery
    with db.session() as s:
        seed_incident(s, 2, age=0.5, handoff={"precedent": {"doc": doc.key}})
        seed_incident(s, 3, status="analyzing", age=0, closed=False)
        scanned, = memory.memory_candidates(s, [doc.kind], [doc.source])
        assert scanned["closed_at"] == recovered_at.isoformat()

    runner = engine()
    match = runner._inherit_precedent(3, VIEW, SIGNATURE, [], signature_v2=SIGNATURE)
    assert match["doc"] == doc.key and match["confirmation"] == memory.PLAN_RECOVERED

    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "observed_recovery": {
            "plan_id": 12, "observations": [{"observed_at": START.isoformat()}],
        }}
    with db.session() as s:
        rescanned, = memory.memory_candidates(s, [doc.kind], [doc.source])
        assert rescanned["closed_at"] == START.isoformat()
        assert memory.live_memory_candidate(s, doc.key)[1] == rescanned
        assert s.get(Incident, 1).closed_at is None
    assert runner._inherit_precedent(3, VIEW, SIGNATURE, [], signature_v2=SIGNATURE) is None


@needs_db
def test_direct_plan_recovery_search_rechecks_closure_after_candidate_scan(indexed_plan_recovery, monkeypatch):
    doc, recovered_at = indexed_plan_recovery
    with db.session() as s:
        current = seed_incident(s, 2, status="analyzing", age=0, closed=False)

    runner = engine()
    lookup = {"iid": current.id, "created_at": current.created_at, "signature_v2": SIGNATURE}
    hits = []
    runner._memory_precedent(SIGNATURE, hits, **lookup)
    assert any(hit["doc"] == doc.key for hit in hits)

    scan = memory.memory_candidates
    scanned = []

    def scan_then_resolve(s, *args, **kwargs):
        candidates = scan(s, *args, **kwargs)
        with db.session() as writer:
            source = writer.get(Incident, 1)
            source.status = "resolved"
            source.closed_at = current.created_at + timedelta(minutes=1)
        scanned.extend(candidates)
        return candidates

    monkeypatch.setattr(memory, "memory_candidates", scan_then_resolve)
    hits.clear()
    runner._memory_precedent(SIGNATURE, hits, **lookup)

    candidate, = scanned
    assert candidate["doc"] == doc.key
    assert candidate["closed_at"] == recovered_at.isoformat()
    assert hits == []


@needs_db
def test_resolved_plan_recovery_uses_closure_time_after_index_refresh(indexed_plan_recovery):
    doc, _ = indexed_plan_recovery
    closed_at = START + timedelta(minutes=1)
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.status = "resolved"
        inc.closed_at = closed_at

    with db.session() as s:
        assert memory.memory_candidates(s, [doc.kind], [doc.source]) == []
        assert memory.live_memory_candidate(s, doc.key)[1] is None

    with db.session() as s:
        index_documents(s, Embed(), memory.analysis_documents(s))
        candidate, = memory.memory_candidates(s, [doc.kind], [doc.source])
        assert candidate["closed_at"] == s.get(Incident, 1).closed_at.isoformat()
        assert memory.live_memory_candidate(s, doc.key)[1] == candidate
        assert memory.best_memory([candidate], SIGNATURE, created_at=START) is None
        assert memory.best_memory([candidate], SIGNATURE, created_at=closed_at + timedelta(seconds=1)) == candidate


@needs_db
def test_indexed_plan_memory_includes_verified_steps_and_excludes_operator_resolution(db_url):
    with db.session() as s:
        add(s, 1, status="closed", fingerprint="dev/unindexed-fingerprint", handoff={
            "signature": ["dependency_errors"],
            "root_cause_candidates": [{"cause": "Database access policy rejected the application role"}],
            "recommended_steps": ["Check the database access policy"],
            "resolution": {"verified": True, "cause": "Unindexed operator cause",
                           "steps": ["Unindexed operator step"], "verification": "Unindexed operator verification"},
        })
        s.add(command(7, [WRITE, RESTART, {"op": "patch", "kind": "Service", "name": "secondary-db", "patch": [
            {"op": "replace", "path": "/spec/selector", "value": {"node": FAKE_CREDENTIAL}},
        ]}, ANNOTATION_PATCH]))
        s.flush()
        s.add(verified_plan())
        s.flush()
        doc, = memory.analysis_documents(s)
        assert doc.meta["confirmation"] == memory.PLAN_RECOVERED
        assert "confirmation: plan_recovered_verified\n" in doc.text
        assert (f"{memory.EXECUTED_PLANS_HEADING}\nplan 12: recovered (verified) — "
                "hba_rule add on store-db-node-1: host store stock_app 192.0.2.0/24 scram-sha-256; "
                "patch Service/store-db /spec/selector (value omitted); restart Deployment/store-stock; "
                "patch Service/secondary-db /spec/selector (value omitted); "
                "patch Deployment/store-stock /metadata/annotations (value omitted); "
                "sql_read on store-db-node-1\n") in doc.text
        assert FAKE_CREDENTIAL not in doc.text
        assert ANNOTATION_KEY not in doc.text
        assert "Unindexed" not in doc.text and "unindexed" not in doc.text
        assert "secret title" not in doc.text and "compound" not in doc.text
        assert index_documents(s, Embed(), [doc]).documents == 1
        assert memory.analysis_status(s)["by_kind_confirmation"] == {"past_incident/plan_recovered_verified": 1}
        assert memory.audit_analysis_chunks(s) == []
        chunks = list(s.scalars(select(RagChunk).where(RagChunk.doc == doc.key).order_by(RagChunk.chunk_ix)))
        assert memory.memory_steps(chunks, memory.PAST_ANALYSIS) == ["Check the database access policy"]


@needs_db
def test_plan_analysis_memory_keeps_negative_outcomes_and_omits_unrun_plans(db_url):
    with db.session() as s:
        add(s, 1, handoff={"workflow_status": "verified", "signature": []})
        s.add(command(7, [WRITE, RESTART], status="failed", result={"claimed": True, "operations": [{"op_index": 0}]}))
        s.flush()
        failed = plan(12, "failed", command_id=7, failure={"code": "kubernetes_error:transport"})
        rolled_back = plan(13, "unrecovered", steps=[HBA], receipts=[{"index": 0, "outcome": "applied"}])
        rolled_back.result = {**rolled_back.result, "rollback": {
            "ok": True, "dependency": [{"index": 0, "status": "rolled_back", "ok": True}],
        }}
        s.add_all([failed, rolled_back,
                   plan(14, "diagnosed", steps=[READ], receipts=[{"index": 0, "diagnostic_read": True}]),
                   plan(15, "question", steps=[READ], receipts=[{"index": 0}]),
                   plan(16, "diagnosed", steps=[HBA], receipts=[{"index": 0}]),
                   plan(17, "succeeded", approved=False, steps=[HBA], receipts=[{"index": 0}]),
                   plan(18, "approved", steps=[HBA]), plan(19, "diagnosed", steps=[READ]),
                   plan(20, "unrecovered", steps=[HBA], receipts=[{"index": 0, "outcome": "applied"}])])
        doc, = memory.analysis_documents(s)
        assert doc.meta["confirmation"] == "verifier_supported"
        assert doc.text.split(memory.EXECUTED_PLANS_HEADING + "\n")[1].splitlines() == [
            "plan 12: failed: kubernetes_error:transport — patch Service/store-db /spec/selector (value omitted)",
            "plan 13: rolled back — hba_rule add on store-db-node-1: host store stock_app 192.0.2.0/24 scram-sha-256",
            "plan 14: diagnostic reads — sql_read on store-db-node-1",
            "plan 20: executed, not recovered — hba_rule add on store-db-node-1: "
            "host store stock_app 192.0.2.0/24 scram-sha-256",
        ]


@needs_db
def test_plan_analysis_memory_upgrades_format_and_detects_late_plan_outcome(db_url):
    with db.session() as s:
        add(s, 1, status="closed", handoff={"signature": [], "root_cause_candidates": [{"cause": "Pool saturation"}]})
        pending = plan(12, "verifying", steps=[HBA], receipts=[{"index": 0, "outcome": "applied"}])
        s.add(pending)
        doc, = memory.analysis_documents(s)
        older = replace(doc, text=doc.text.replace("- [top] Pool saturation\n", "- Pool saturation\n"),
                        meta={**doc.meta, "memory_format": 12})
        assert older.version_hash != doc.version_hash
        assert index_documents(s, Embed(), [older]).documents == 1
    with db.session() as s:
        assert index_documents(s, Embed(), memory.analysis_documents(s)).documents == 1
        row = s.scalar(select(RagDocument).where(RagDocument.doc_key == doc.key))
        assert row.meta["memory_format"] == memory.ANALYSIS_MEMORY_FORMAT == 13
        assert row.meta["confirmation"] == "unconfirmed"
        stamp = s.get(Incident, 1).updated_at
        pending = s.get(RemediationPlan, 12)
        pending.status = "succeeded"
        pending.updated_at += timedelta(seconds=1)
    with db.session() as s:
        refreshed, = memory.analysis_documents(s)
        assert s.get(Incident, 1).updated_at == stamp
        assert refreshed.meta["confirmation"] == memory.PLAN_RECOVERED
        assert index_documents(s, Embed(), [refreshed]).documents == 1
        assert memory.analysis_documents(s) == []


@needs_db
def test_plan_analysis_memory_refreshes_after_reverification_commits(db_url):
    with db.session() as s:
        add(s, 1, status="closed", handoff={"signature": [], "observed_recovery": {
            "plan_id": 13, "observations": [{}, {}],
        }})
        s.add(command(7, [RESTART]))
        s.flush()
        first = plan(12, "unrecovered", command_id=7, updated_at=T0)
        loop = plan(13, "verifying", approved=False, updated_at=T0 + timedelta(seconds=1))
        loop.steps = {"reverify_of": first.id}
        s.add_all([first, loop])
        doc, = memory.analysis_documents(s)
        assert doc.meta["plan_updated_at"] == loop.updated_at.isoformat()
        assert doc.meta["confirmation"] == "unconfirmed"
        assert "plan 12: executed, not recovered" in doc.text
        assert index_documents(s, Embed(), [doc]).documents == 1
        stamp = s.get(Incident, 1).updated_at

    with db.session() as s:
        assert memory.analysis_documents(s) == []
        loop = s.get(RemediationPlan, 13)
        loop.status = "succeeded"
        loop.updated_at += timedelta(seconds=1)

    with db.session() as s:
        refreshed, = memory.analysis_documents(s)
        assert s.get(Incident, 1).updated_at == stamp
        assert s.get(RemediationPlan, 12).status == "unrecovered"
        assert refreshed.meta["confirmation"] == memory.PLAN_RECOVERED
        assert "confirmation: plan_recovered_verified\n" in refreshed.text
        assert "plan 12: recovered (verified) — restart Deployment/store-stock" in refreshed.text
        assert "plan 13:" not in refreshed.text
        assert index_documents(s, Embed(), [refreshed]).documents == 1
        assert memory.analysis_documents(s) == []
