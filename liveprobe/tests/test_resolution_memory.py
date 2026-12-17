"""Verified resolution memory: deterministic signatures, documents and the precedent match."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app import resolution_memory as M
from app.rag_ingest import Document, _validate

CPU = [{"kind": "cpu_limit_binding", "limit_in_deployment_template": False, "pod": "p"},
       {"kind": "namespace_default_limits", "limit_ranges": []}]
LEAK = [{"kind": "recent_restart", "liveness_failures": 4},
        {"kind": "db_pool_state", "active": 6, "max": 6, "active_trend": {"resets_to_minimum": 2}}]


def test_signature_uses_structured_evidence_only():
    assert M.signature(CPU, [], ["TargetConnectionPoolExhausted"]) == [
        "cpu_limit_binding", "limit_from_admission", "namespace_default_limits", "signal:TargetConnectionPoolExhausted"]
    assert M.signature(LEAK, [], []) == ["liveness_restart", "pool_resets", "pool_saturated", "recent_restart"]
    deps = [{"ready_endpoints": 2, "pods": [{"error_logs": ["[db-1] FATAL"]}]}]
    assert M.signature([], deps, []) == ["dependency_errors", "dependency_multi_endpoint"]


def test_similarity_needs_shared_findings_and_compatible_signals():
    a = M.signature(CPU, [], ["TargetConnectionPoolExhausted"])
    assert M.similarity(a, a) == 1.0
    assert M.similarity(a, M.signature(LEAK, [], ["TargetConnectionPoolExhausted"])) == 0.0
    assert M.similarity(a, M.signature(CPU, [], ["OrderHigh5xxRate"])) == 0.0      # other signal family
    assert M.similarity(["signal:X"], ["signal:X"]) == 0.0                        # signals alone never match


def test_resolution_record_is_screened_and_requires_steps():
    rec = M.resolution_record("CPU limit from namespace default", ["set cpu limit 2000m <script>", " "],
                              "soak passed", "op", ["cpu_limit_binding"])
    assert rec["verified"] and rec["steps"] == ["set cpu limit 2000m <script>"] and rec["signature"] == ["cpu_limit_binding"]
    with pytest.raises(ValueError):
        M.resolution_record("x", [" "], "", "op", [])


def test_memory_text_and_precedent_round_trip():
    inc = SimpleNamespace(id=7, namespace="dev", workload="shop-stock", signal_reasons=["TargetConnectionPoolExhausted"])
    sig = M.signature(CPU, [], inc.signal_reasons)
    rec = M.resolution_record("namespace default cpu limit binds", ["set explicit cpu limit"], "soak", "op", sig)
    text = M.memory_text(inc, rec)
    hits = [{"ref": "R1", "source": "runbook", "content": text},
            {"ref": "R2", "source": "verified-resolution", "content": text, "doc": "resolution-7.md"}]
    match = M.precedent(hits, sig)
    assert match["ref"] == "R2" and match["similarity"] == 1.0
    assert M.precedent(hits, M.signature(LEAK, [], inc.signal_reasons)) is None


def test_eval_memory_kind_is_a_valid_internal_document():
    doc = Document(key="resolution-7.md", title="t", kind="eval_memory", source="verified-resolution",
                   license="internal", source_uri="incident://7", incident_id=7, text="# t\nbody\n")
    _validate(doc)
    with pytest.raises(ValueError):
        _validate(Document(key="k", title="t", kind="eval_memory", source="s", license="internal",
                           source_uri="incident://8", incident_id=None, text="x"))


def test_signature_from_stored_evidence_matches_live_signature(monkeypatch):
    from datetime import datetime, timezone
    from app import evidence_depth as D
    stamp = datetime(2026, 11, 26, 11, 34, tzinfo=timezone.utc)
    rows = [SimpleNamespace(source="pod_status", error=None, collected_at=stamp, payload=[
                {"name": "p", "containers": [], "resources": {"app": {"limits": {"cpu": "250m"}, "requests": {}}},
                 "admission_defaults": "LimitRanger plugin set: cpu limit for container app"}]),
            SimpleNamespace(source="deployment", error=None, collected_at=stamp,
                            payload={"resources": {"app": {"limits": {}, "requests": {}}}, "probes": {}}),
            SimpleNamespace(source="prometheus", error=None, collected_at=stamp,
                            payload={"pod_cpu_usage_cores": {"p": 0.24}, "pod_cpu_throttled_ratio": {"p": 0.9}, "_query": {}}),
            SimpleNamespace(source="limitrange", error=None, collected_at=stamp, payload=[{"name": "d", "limits": []}]),
            SimpleNamespace(source="pod_status", error=None, collected_at=stamp, payload=[])]   # later re-read is ignored

    class S:
        def scalars(self, _query):
            return rows
    inc = SimpleNamespace(id=1, namespace="dev", workload="w", signal_reasons=["TargetConnectionPoolExhausted"])
    assert M.signature_from_evidence(S(), inc) == [
        "cpu_limit_binding", "limit_from_admission", "namespace_default_limits", "signal:TargetConnectionPoolExhausted"]



def test_static_source_facts_do_not_enter_the_signature():
    static = [{"kind": "source_connection_leak"}, {"kind": "caller_retry_without_backoff"},
              {"kind": "dependency_access_config"}]
    assert M.signature(static + CPU, [], ["X"]) == M.signature(CPU, [], ["X"])


def _hit(ref, source, sig, steps=("set explicit cpu limit",)):
    body = "\n".join([f"# r {ref}", f"signature: {' '.join(sig)}", "verified fix:",
                      *[f"{i}. {s}" for i, s in enumerate(steps, 1)]])
    return {"ref": ref, "source": source, "content": body + "\n", "doc": f"{ref}.md"}


def test_precedent_accepts_observed_memory_and_prefers_operator_verified():
    sig = M.signature(CPU, [], ["X"])
    hits = [_hit("R1", "observed-resolution", sig), _hit("R2", "verified-resolution", sig)]
    best = M.precedent(hits, sig)
    assert best["ref"] == "R2" and best["verified"] is True
    only_observed = M.precedent(hits[:1], sig)
    assert only_observed["ref"] == "R1" and only_observed["verified"] is False
    assert M.precedent([_hit("R3", "closed-incident", sig)], sig) is None
    partial = sig[:1] + ["pool_saturated"]
    assert M.precedent(hits, partial) is None and M.precedent(hits, partial, threshold=0.2)["ref"] == "R2"


def test_precedent_checks_carry_the_verified_steps_as_items_to_confirm():
    sig = M.signature(CPU, [], ["X"])
    hits = [_hit("R1", "verified-resolution", sig, ["re-point the writer service", "allow the app role on the promoted node"])]
    checks = M.precedent_checks(M.precedent(hits, sig), hits)
    assert checks["items"] == ["re-point the writer service", "allow the app role on the promoted node"]
    assert "never justifies an action" in checks["note"] and checks["inherited"] is False
    assert M.precedent_checks(None, hits) is None
    assert M.steps_of("no steps here") == []


def test_continuity_inherits_at_a_lower_bar_and_only_visible_kinds():
    past = ["cpu_limit_binding", "limit_from_admission", "namespace_default_limits"]
    current = ["cpu_limit_binding", "recent_restart", "pool_saturated", "liveness_restart"]   # 1 / 6 shared
    assert M.similarity(current, past) < M.MATCH_JACCARD
    document = {"doc": "resolution-7.md", "signature": past, "kind": "past_incident",
                "source": "verified-resolution", "closed_at": "2026-11-20T00:00:00+00:00"}
    prev = [{"incident_id": 41, "memory": document}]
    assert M.inherited_precedent(prev, current, ["runbook", "past_incident"]) is None          # 0.17 < 0.25
    closer = ["cpu_limit_binding", "limit_from_admission", "recent_restart"]
    got = M.inherited_precedent(prev, closer, ["runbook", "past_incident"])
    assert got == {"doc": "resolution-7.md", "similarity": 0.5, "signature": past, "verified": True,
                   "inherited": True, "from_incident": 41, "source": "verified-resolution", "confirmation": "verified"}
    eval_prev = [{**prev[0], "memory": {**document, "kind": "eval_memory"}}]
    assert M.inherited_precedent(eval_prev, closer, ["runbook", "public_doc", "past_incident"]) is None
    assert M.inherited_precedent(eval_prev, closer, ["runbook", "eval_memory"])["from_incident"] == 41


def test_observed_memory_is_fixed_vocabulary_and_stays_in_one_chunk():
    from app.rag import chunk_markdown
    inc = SimpleNamespace(id=1501, namespace="liveprobe-target", workload="shop-inventory-service-long-name",
                          signal_reasons=["ImagePullBackOff", "bad name; rm -rf"], family_hint="image_pull")
    sig = ["cpu_limit_binding", "dependency_errors", "dependency_multi_endpoint", "liveness_restart",
           "namespace_default_limits", "pool_resets", "pool_saturated", "recent_restart", "signal:ImagePullBackOff"]
    text = M.observed_memory_text(inc, "rollout_undo", sig)
    assert "1. roll the Deployment back to its previous revision" in text
    assert "image_pull" not in text and "rm -rf" not in text and "signals: ImagePullBackOff" in text
    assert text.index("signature:") < text.index("verified fix:") < text.index("signals:")
    chunks = chunk_markdown("observed-1501.md", text)
    assert len(chunks) == 1 and "verified fix:" in chunks[0].content
    hit = {"ref": "R1", "source": "observed-resolution", "content": chunks[0].content}
    assert M.precedent([hit], sig)["similarity"] == 1.0 and M.steps_of(chunks[0].content) == [
        "roll the Deployment back to its previous revision"]
    assert set(M.ACTION_TEXT) >= {"rollout_undo", "rollout_restart", "set_memory_limit", "configmap_restore", "pod_delete"}


def test_memory_channel_matches_by_signature_only():
    cur = ["cpu_limit_binding", "limit_from_admission", "namespace_default_limits", "signal:X"]
    closed = "2026-11-20T00:00:00+00:00"
    docs = [{"doc": "observed-3.md", "kind": "past_incident", "source": "observed-resolution",
             "signature": cur, "closed_at": closed},
            {"doc": "resolution-7.md", "kind": "past_incident", "source": "verified-resolution",
             "signature": cur, "closed_at": closed},
            {"doc": "incident-9.md", "kind": "past_incident", "source": "closed-incident", "signature": cur},
            {"doc": "observed-4.md", "kind": "past_incident", "source": "observed-resolution",
             "signature": ["pool_saturated", "signal:X"], "closed_at": closed}]
    assert M.best_memory(docs, cur)["doc"] == "resolution-7.md"              # verified wins the tie
    assert M.best_memory(docs[:1], cur)["doc"] == "observed-3.md"
    assert M.best_memory(docs[2:], cur) is None                              # summaries and non-matching memory
    assert M.best_memory(docs, ["signal:X"]) is None                         # signals alone never match


RECOVERY_PROOF = {"plan_id": 12, "observations": [{"observed_at": "2026-11-20T00:00:00Z"}]}


@pytest.mark.parametrize("latest", ["2026-11-20T00:01:00Z", "2026-11-20T00:01:00"])
def test_verified_review_memory_uses_latest_parseable_observation(latest):
    row = SimpleNamespace(source=M.PAST_ANALYSIS, doc_key="analysis-1.md", kind="past_incident", incident_id=1,
                          meta={"confirmation": M.PLAN_RECOVERED, "memory_format": M.ANALYSIS_MEMORY_FORMAT})
    proof = {**RECOVERY_PROOF, "observations": [
        {"observed_at": "2026-11-20T09:00:00+09:00"},
        {"observed_at": "garbled"},
        {"observed_at": latest},
        {"observed_at": "2026-11-20T00:00:30"},
    ]}
    candidate = M.memory_candidate(row, None, live_status="recovery_review", observed_recovery=proof)
    assert candidate["closed_at"] == "2026-11-20T00:01:00+00:00"


@pytest.mark.parametrize(("status", "confirmation", "proof"), [
    ("analyzing", M.PLAN_RECOVERED, RECOVERY_PROOF),
    ("recovery_review", "verifier_supported", RECOVERY_PROOF),
    ("recovery_review", M.PLAN_RECOVERED, None),
    ("recovery_review", M.PLAN_RECOVERED, {"observations": RECOVERY_PROOF["observations"]}),
    ("recovery_review", M.PLAN_RECOVERED, {**RECOVERY_PROOF, "plan_id": "12"}),
    ("recovery_review", M.PLAN_RECOVERED, {**RECOVERY_PROOF, "plan_id": True}),
    ("recovery_review", M.PLAN_RECOVERED, {"plan_id": 12}),
    ("recovery_review", M.PLAN_RECOVERED, {"plan_id": 12, "observations": [{}, {"observed_at": "garbled"}]}),
])
def test_review_memory_requires_live_verified_plan_recovery(status, confirmation, proof):
    row = SimpleNamespace(source=M.PAST_ANALYSIS, doc_key="analysis-1.md", kind="past_incident", incident_id=1,
                          meta={"confirmation": confirmation, "memory_format": M.ANALYSIS_MEMORY_FORMAT})
    assert M.memory_candidate(row, None, live_status=status, observed_recovery=proof) is None


@pytest.mark.parametrize("source", M.RESOLUTION_SOURCES)
def test_resolution_memory_still_requires_matching_live_closure(source):
    closed = datetime(2026, 11, 21, tzinfo=timezone.utc)
    row = SimpleNamespace(source=source, doc_key="resolution-1.md", kind="past_incident", incident_id=1,
                          meta={"closed_at": closed.isoformat(), "confirmation": M.PLAN_RECOVERED})
    assert M.memory_candidate(row, None, live_status="recovery_review", observed_recovery=RECOVERY_PROOF) is None
    candidate = M.memory_candidate(row, closed, live_status="resolved", observed_recovery=RECOVERY_PROOF)
    assert candidate["closed_at"] == closed.isoformat()


# ------------------------------------------------------------------ past analyses (2026-11-28)
def _analysis(doc, incident, confirmation, v2, closed="2026-11-20T00:00:00+00:00"):
    return {"doc": doc, "kind": "past_incident", "source": "past-analysis", "incident_id": incident,
            "signature": [t for t in v2 if t.startswith("signal:")], "analysis_signature": v2,
            "confirmation": confirmation, "closed_at": closed}


def test_feature_tokens_make_signal_only_incidents_matchable():
    v1 = ["signal:ImagePullBackOff"]
    assert M.similarity(v1, v1) == 0.0
    feats = {"image_pull_failing": True, "crashloop": False, "waiting_reasons": ["ImagePullBackOff", "bad name"],
             "dependent_callers_failing": ["order"]}
    v2 = M.analysis_signature(v1, feats)
    assert v2 == ["feature:dependent_callers_failing", "feature:image_pull_failing", "signal:ImagePullBackOff",
                  "waiting:ImagePullBackOff"]
    assert M.similarity(v2, v2) == 1.0


def test_past_analysis_is_weighted_below_resolutions_and_unconfirmed_needs_a_closer_match():
    from datetime import datetime, timezone
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    cur = ["feature:image_pull_failing", "waiting:ErrImagePull", "waiting:ImagePullBackOff", "signal:X"]
    near = ["feature:image_pull_failing", "waiting:ErrImagePull", "signal:X"]          # 2/3 = 0.67
    assert M.best_memory([_analysis("analysis-1.md", 1, "unconfirmed", near)], [], current_v2=cur, created_at=now) is None
    supported = _analysis("analysis-2.md", 2, "verifier_supported", near)
    assert M.best_memory([supported], [], current_v2=cur, created_at=now)["doc"] == "analysis-2.md"
    exact = _analysis("analysis-3.md", 3, "unconfirmed", cur)
    # 0.67 x 0.75 equals 1.0 x 0.5: the better-confirmed analysis wins the tie
    assert M.best_memory([supported, exact], [], current_v2=cur, created_at=now)["doc"] == "analysis-2.md"
    assert M.best_memory([exact], [], current_v2=cur, created_at=now)["doc"] == "analysis-3.md"
    # an incident with an observed resolution keeps only that memory
    observed = {"doc": "observed-3.md", "kind": "past_incident", "source": "observed-resolution", "incident_id": 3,
                "signature": ["pool_saturated", "signal:X"], "closed_at": "2026-11-20T00:00:00+00:00"}
    assert M.best_memory([exact, observed], ["pool_saturated", "signal:X"], current_v2=cur, created_at=now)["doc"] == "observed-3.md"
    # memory closed after the current incident started is never used, nor the incident itself, nor excluded sources
    later = _analysis("analysis-4.md", 4, "verifier_supported", cur, closed="2026-11-29T00:00:00+00:00")
    assert M.best_memory([later], [], current_v2=cur, created_at=now) is None
    assert M.best_memory([exact], [], current_v2=cur, created_at=now, exclude_incident=3) is None
    assert M.best_memory([exact], [], current_v2=cur, created_at=now, sources=M.RESOLUTION_SOURCES) is None


def test_precedent_reads_past_analysis_hits_and_only_confirmed_ones_give_checks():
    from types import SimpleNamespace
    inc = SimpleNamespace(id=9, namespace="dev", workload="order", signal_reasons=["X"])
    v2 = ["feature:image_pull_failing", "signal:X", "waiting:ImagePullBackOff"]

    def hit(confirmation):
        text = M.analysis_memory_text(inc, signature_tokens=["signal:X"], analysis_tokens=v2,
                                      confirmation=confirmation, level="SIMPLE", cause="bad image tag",
                                      verdict="supported", action_type=None, action_status=None,
                                      steps=["check the image tag", "roll back if the tag is wrong"])
        return {"ref": "R1", "doc": "analysis-9.md", "source": "past-analysis", "content": text}

    supported = M.precedent([hit("verifier_supported")], ["signal:X"], current_v2=v2)
    assert supported["source"] == "past-analysis" and supported["verified"] is False
    assert supported["confirmation"] == "verifier_supported" and supported["similarity"] == 1.0
    checks = M.precedent_checks(supported, [hit("verifier_supported")])
    assert checks["items"] == ["check the image tag", "roll back if the tag is wrong"]
    assert "never justifies an action" in checks["note"] and checks["confirmation"] == "verifier_supported"
    unconfirmed = M.precedent([hit("unconfirmed")], ["signal:X"], current_v2=v2)
    assert unconfirmed["confirmation"] == "unconfirmed" and M.precedent_checks(unconfirmed, [hit("unconfirmed")]) is None
    assert M.precedent([hit("verifier_supported")], ["signal:X"]) is None          # v1 alone never matches
