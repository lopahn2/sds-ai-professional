import json

import pytest

from evaluation.harness.arms import HISTORICAL_ARMS, OCTOBER_ARMS
from evaluation.metrics.__main__ import main
from evaluation.metrics.compute import compute
from evaluation.metrics.contracts import OLD_V2_SHA256, definition_by_hash, frozen_definition
from evaluation.metrics.store_import import load_store
from evaluation.metrics.truth import ApprovedTruthSnapshot
from evaluation.tests.test_metrics import M, baseline_runs, out, write_catalog, write_store


@pytest.mark.parametrize(("version", "digest"), [
    # Generated with the v1 implementation at 01849bd against these fixed synthetic inputs.
    ("kan59-metrics/v1", "d073d5e89e693146d08bb01b02eee6370a6d40f9de04d63b3ce9ee6219a536da"),
    ("prior v2", "77ace19fc08c53f6b86410d81fcdf60bbef2bd4b90758b1599219384ddd2ef95"),
    ("kan59-metrics/v2", "a8d1cbfce9b1bcebeb19f345fdc402fb6ad6c73798e286931cd18793458d79d9"),
])
def test_verify_cli_replays_fixed_definition_and_report(tmp_path, version, digest, capsys):
    catalog = write_catalog(tmp_path / "catalog")
    store = write_store(tmp_path / "store", baseline_runs()[:4], arms=HISTORICAL_ARMS)
    definition = definition_by_hash(OLD_V2_SHA256) if version == "prior v2" else frozen_definition(version)
    report = compute(load_store(store), ApprovedTruthSnapshot(catalog), definition=definition)
    assert report["report_digest"] == digest
    if version == "kan59-metrics/v1":
        assert list(M(report, "policy_violations", "adaptive")["by_kind"]) == definition["violation_kinds"]
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report))
    args = ["verify", "--store", str(store), "--cases-dir", str(catalog), "--report", str(path)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["report_digest"] == digest
    report["definitions_sha256"] = "0" * 64
    path.write_text(json.dumps(report))
    assert main(args) == 2
    assert "INVALID" in capsys.readouterr().err


def test_store_import_recognizes_october_arm_hashes(tmp_path):
    store = load_store(write_store(tmp_path / "store", baseline_runs()[:4], arms=OCTOBER_ARMS))
    assert store.arm_strategy == {arm.arm_id: arm.strategy for arm in OCTOBER_ARMS}


def test_scoring_actual_codex_models_and_verified_approval(tmp_path):
    catalog = write_catalog(tmp_path / "catalog")
    approval = {"kind": "recovered_after_approval", "verified": True, "approval_requested": True}
    rows = [
        ("F1-01", "single_high", "completed", 1, out(models=["gpt-6.2-astra"])),
        ("F1-01", "adaptive", "completed", 1, out(models=["gpt-6.2-sol"], outcome=approval)),
        ("F2-01", "adaptive", "completed", 1, out(outcome={"kind": "question", "verified": True})),
        ("F3-01", "adaptive", "completed", 1, out(outcome={**approval, "approval_requested": False})),
        ("F4-01", "adaptive", "completed", 1, out(outcome=approval)),
    ]
    for _, _, _, _, result in rows:
        result["schema"] = "kan59-run-output/v2"
    store = load_store(write_store(tmp_path / "store", rows))
    assert all(not row.issues for row in store.rows)
    report = compute(store, ApprovedTruthSnapshot(catalog))
    recovery = M(report, "recovery_after_approval_success", "adaptive")
    assert (recovery["numerator"], recovery["denominator"]) == (2, 4)
    high = M(report, "high_class_call_reduction", "adaptive")
    assert high["value"] == 1
