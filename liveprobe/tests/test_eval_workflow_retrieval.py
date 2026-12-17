"""Exercise evaluation retrieval through workflow graph entry points without model calls."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from app import db, eval_corpus, evalrun, resolution_memory, router
from app.config import AppConfig, Settings
from app.engine import ADMISSION_WEBHOOK_FAILURE, Engine
from app.eval_retrieval import PATHS, accounting, validate_retrieval
from app.evidence import Bundle
from app.models import Incident, Setting
from app.workflows import AgentCall
from test_premature_handoff import engine as observation_engine, pair
from test_rr_a1_execution import offline_store, seed


@pytest.mark.parametrize("level, role", [("SIMPLE", "signal_analyst"), ("HIGH_RISK", "evidence_curator")])
@pytest.mark.parametrize("source", ["verified-resolution", "past-analysis", None])
def test_workflow_entry_point_uses_frozen_memory_and_accounts_for_rag_switch(offline_store, monkeypatch, level, role, source):
    mode = "on" if source else "off"
    now = datetime.now(timezone.utc)
    runner = Engine(AppConfig(), Settings(), None, None, object())
    pin = {"epoch_id": "frozen-test", "manifest_hash": "frozen-hash"}
    evalrun.configure_engine_retrieval(runner, {"rag": mode}, pin)
    bundle = Bundle("dev", "inventory")
    bundle.findings = [{"kind": "cpu_limit_binding"}]
    features = {}
    tokens = resolution_memory.signature(bundle.findings, [], [])
    memory = {"doc": "frozen-memory.md", "kind": "eval_memory", "source": source, "incident_id": 9,
              "signature": tokens, "analysis_signature": resolution_memory.analysis_signature(tokens, features),
              "available_at": (now - timedelta(minutes=1)).isoformat()}
    epoch = {"id": pin["epoch_id"], "manifest": {"inheritance": []}}
    epoch_check = Mock(return_value=epoch)
    frozen_ids = Mock(return_value=[19])
    monkeypatch.setattr(eval_corpus, "retrieval_epoch", epoch_check)
    monkeypatch.setattr(eval_corpus, "document_ids", frozen_ids)
    candidates = Mock(return_value=[memory])
    monkeypatch.setattr(resolution_memory, "memory_candidates", candidates)
    monkeypatch.setattr(resolution_memory, "live_memory_candidate", Mock(return_value=(object(), memory)))
    marker = f"Frozen {source} diagnosis and evidence"
    hit = {"ref": "R1", "score": 0.0, "content": marker, "doc": memory["doc"], "source": source,
           "memory": memory, "chunk_id": 27}
    monkeypatch.setattr(runner, "_memory_reference", Mock(return_value=[hit]))
    general = Mock(return_value=[])
    monkeypatch.setattr(runner, "_rag", general)
    monkeypatch.setattr(runner, "_rag_query", Mock(return_value="cpu limit"))
    reuse = Mock(wraps=resolution_memory.precedent)
    monkeypatch.setattr(resolution_memory, "precedent", reuse)
    inherit = Mock(wraps=runner._inherit_precedent)
    monkeypatch.setattr(runner, "_inherit_precedent", inherit)
    provider = Mock(return_value=AgentCall(False, None, None))
    monkeypatch.setattr(runner, "_call", provider)
    monkeypatch.setattr(runner, "_save_remediation", Mock())
    monkeypatch.setattr(runner, "_remember_analysis", Mock())

    view = {"namespace": "dev", "workload": "inventory", "created_at": now.isoformat(), "signals": []}
    decision = router.Decision(level, router.WORKFLOW[level], features, "test", 1.0, "rules",
                               policy=router.score_models(level, runner.cfg))
    runner._run_decision(10, decision, bundle, view, "adaptive", {}, analysis_only=True)

    assert provider.call_args_list[0].args[1] == role
    prompt = provider.call_args_list[0].args[2]
    with db.session() as s:
        paths = accounting(s, 10)
    assert validate_retrieval(mode, paths, corpus_matches_frozen_manifest=True)["valid"]
    if source:
        assert marker in prompt and source in prompt
        assert paths["signature_search"]["retrieved_doc_ids"] == [memory["doc"]]
        assert paths["precedent_reuse"]["retrieved_doc_ids"] == [memory["doc"]]
        assert hit["evaluation_retrieval_points"] == ["signature_search", "precedent_reuse"]
        assert epoch_check.call_count == 1
        assert epoch_check.call_args.kwargs == {"rag_on": True, "pin": pin}
        assert candidates.call_args.kwargs["document_ids"] == [19]
        assert frozen_ids.call_args.kwargs == {"memory_only": True, "validated": True}
    else:
        assert "frozen-memory.md" not in prompt
        assert all(paths[point]["reached"] and paths[point]["attempts"] == 0 for point in PATHS)
        for operation in (general, candidates, reuse, inherit, epoch_check, frozen_ids):
            operation.assert_not_called()


@pytest.mark.parametrize("mode", ["on", "off"])
@pytest.mark.parametrize("exit_status", ["handed_off", "recovery_review"])
def test_process_early_authority_and_observed_recovery_do_not_reach_retrieval(offline_store, monkeypatch, mode, exit_status):
    signals = [ADMISSION_WEBHOOK_FAILURE]
    bundles = []
    if exit_status == "recovery_review":
        signals = ["TargetWorkloadOOMKilled"]
        bundles = pair()
        ended = (bundles[0].items[0].collected_at - timedelta(seconds=30)).isoformat()
        for bundle in bundles:
            bundle.pods[0]["containers"][0].update(last_terminated_reason="OOMKilled", last_exit_code=137,
                                                  last_terminated_at=ended)
            bundle.events = [{"reason": "OOMKilling", "type": "Warning", "last": ended}]
    runner = observation_engine(monkeypatch, bundles)
    seed(status="open", evaluation_id="early-test")
    with db.session() as s:
        inc = s.get(Incident, 1)
        inc.signal_reasons = signals
        inc.workload = "delivery"
        driver = s.get(Setting, evalrun.DRIVER_PREFIX + str(inc.id))
        driver.value = {**driver.value, "arm": {"strategy": "adaptive", "rag": mode}}
    no_model = Mock(side_effect=AssertionError("model analysis must not start"))
    monkeypatch.setattr(runner, "_call", no_model)
    runner.process(1, arm={"strategy": "adaptive"})

    with db.session() as s:
        paths = accounting(s, 1)
        assert s.get(Incident, 1).status == exit_status
    assert all(not entry["reached"] and entry["attempts"] == 0 for entry in paths.values())
    assert validate_retrieval(mode, paths, corpus_matches_frozen_manifest=True)["valid"]
    no_model.assert_not_called()
