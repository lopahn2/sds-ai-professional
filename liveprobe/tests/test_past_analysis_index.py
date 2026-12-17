"""Past analyses as resolution memory (2026-11-28): one document per finished incident with a cause or an action."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from conftest import needs_db
from app import db
from app import resolution_memory as M
from app.models import Action, AgentRun, Incident, RagDocument, RoutingDecision, Setting
from app.rag_ingest import index_documents

T0 = datetime(2026, 11, 20, tzinfo=timezone.utc)


class Embed:
    def embed(self, texts):
        return [[1.0] + [0.0] * 383 for _ in texts]


def add(s, iid, *, status="handed_off", fingerprint=None, handoff=None, features=None, level="COMPLEX"):
    s.add(Incident(id=iid, fingerprint=fingerprint or f"dev/shop-stock-{iid}", namespace="dev", workload="shop-stock",
                   status=status, title="[eval compound-C2c/liveprobe-claude] secret title text",
                   signal_reasons=["OrderHigh5xxRate", "bad name; rm -rf"], handoff=handoff,
                   created_at=T0 + timedelta(minutes=iid), closed_at=T0 + timedelta(minutes=iid, seconds=30)))
    s.flush()
    s.add(RoutingDecision(incident_id=iid, level=level, workflow="w",
                          features=features or {"latency_signal": True, "waiting_reasons": ["ImagePullBackOff"]},
                          rationale="r", decided_by="rules"))


def seed():
    with db.session() as s:
        add(s, 1, handoff={"workflow_status": "verified", "signature": ["pool_saturated", "signal:OrderHigh5xxRate"],
                           "root_cause_candidates": [{"cause": "pool leak", "confidence": 0.6},
                                                     {"cause": "writer pinned to read-only node", "confidence": 0.8}],
                           "verification": {"verdict": "supported"},
                           "recommended_steps": ["allow the app role on the promoted node", "replace pooled connections"]})
        add(s, 2, status="resolved", handoff={})
        s.add(Action(incident_id=2, type="rollout_undo", target="dev/Deployment/shop-stock", params={"image": "x@sha"},
                     policy_mode="auto", status="succeeded", executed=True))
        s.add(AgentRun(incident_id=2, role="signal_analyst", provider="fake", model="m", status="succeeded",
                       output={"root_cause_candidates": [{"cause": "image reference cannot be pulled", "confidence": 0.9}],
                               "recommended_steps": ["check the image tag"]}))
        add(s, 3, fingerprint="eval/compound-C2c/shop-stock", handoff={"root_cause_candidates": [{"cause": "c"}]})
        add(s, 4, handoff={"notes": ["nothing analysed"]})
        add(s, 5, status="analyzing", handoff={"root_cause_candidates": [{"cause": "still running"}]})


@needs_db
def test_documents_label_confirmation_and_stay_sanitized(db_url):
    seed()
    with db.session() as s:
        docs = {d.incident_id: d for d in M.analysis_documents(s)}
    assert sorted(docs) == [1, 2, 3]                      # 4 has no analysis, 5 is not finished
    one, two, three = docs[1], docs[2], docs[3]
    assert (one.kind, one.source, one.meta["confirmation"]) == ("past_incident", "past-analysis", "verifier_supported")
    assert (two.meta["confirmation"], two.meta["action_type"]) == ("auto_fix_observed", "rollout_undo")
    assert (three.kind, three.meta["confirmation"]) == ("eval_memory", "unconfirmed")
    assert "cause (model output, verifier_supported): writer pinned to read-only node" in one.text
    assert f"{M.CAUSE_CANDIDATES_HEADING}\n- [top] writer pinned to read-only node\n- pool leak\n" in one.text
    assert "image reference cannot be pulled" in two.text and "roll the Deployment back" in two.text
    for d in docs.values():
        assert "secret title" not in d.text and "eval/" not in d.text and "compound" not in d.text
        assert "rm -rf" not in d.text and "x@sha" not in d.text
        assert M.steps_of(d.text) == []                    # never promoted to verified fix steps
    assert M.analysis_steps_of(one.text) == ["allow the app role on the promoted node", "replace pooled connections"]
    assert "feature:latency_signal" in one.meta["analysis_signature"]
    assert "waiting:ImagePullBackOff" in one.meta["analysis_signature"]


@needs_db
def test_indexing_is_idempotent_and_follows_changes(db_url):
    seed()
    with db.session() as s:
        assert index_documents(s, Embed(), M.analysis_documents(s)).documents == 3
    with db.session() as s:
        assert M.analysis_documents(s) == []
    with db.session() as s:                                # a touch without a text change only refreshes the stamp
        s.get(Incident, 1).updated_at = T0 + timedelta(days=1)
    with db.session() as s:
        assert M.analysis_documents(s) == []
        stamp = s.scalar(select(RagDocument).where(RagDocument.doc_key == "analysis-1.md")).meta["incident_updated_at"]
        assert stamp == (T0 + timedelta(days=1)).isoformat()
    with db.session() as s:                                # a changed analysis is re-indexed
        inc = s.get(Incident, 1)
        inc.handoff = {**inc.handoff, "verification": {"verdict": "contradicted"}, "workflow_status": "unverified"}
    with db.session() as s:
        again = M.analysis_documents(s)
        assert [d.key for d in again] == ["analysis-1.md"] and again[0].meta["confirmation"] == "unconfirmed"


@needs_db
def test_kill_switch_and_status(db_url):
    seed()
    with db.session() as s:
        index_documents(s, Embed(), M.analysis_documents(s))
        status = M.analysis_status(s)
    assert status["documents"] == 3 and status["with_active_chunks"] == 3 and status["enabled"] is True
    assert status["by_kind_confirmation"] == {"eval_memory/unconfirmed": 1, "past_incident/auto_fix_observed": 1,
                                              "past_incident/verifier_supported": 1}
    with db.session() as s:
        s.add(Setting(key=M.SETTING_PAST_ANALYSIS, value={"enabled": False}))
    with db.session() as s:
        s.get(Incident, 2).updated_at = T0 + timedelta(days=2)
    with db.session() as s:
        assert M.analysis_documents(s) == [] and M.past_analysis_enabled(s) is False


@needs_db
def test_production_retrieval_never_reads_eval_memory(db_url):
    from app.config import AppConfig
    from app.rag_tuning import production_kinds
    assert "eval_memory" not in production_kinds(AppConfig(target_namespace="dev"))
