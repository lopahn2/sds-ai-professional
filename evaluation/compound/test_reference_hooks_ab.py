"""Offline tests of the restricted A and B1 scenario extensions."""

from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import commands, evalguard, evalrun
from liveprobe.application_runner.source import parse_patch

from . import cases_d, liveprobe_arm, reference_hooks_ab as hooks
from .receipts import Remediation
from .scenario_registry import load_registry


MODULE = "evaluation.compound.reference_hooks_ab"
FAMILIES = (
    ("C1", ("application_patch",)), ("C1c", ("application_patch",)),
    ("C2", ("plan", "plan")), ("C2c", ("plan", "plan")),
    ("C3", ("plan", "application_patch")), ("C3c", ("plan", "application_patch")),
)
FIXTURE = Path(__file__).with_name("fixture")


@pytest.mark.parametrize("name,kinds", FAMILIES)
@pytest.mark.parametrize("mode", ["reference", "positive-control"])
def test_earlier_scenarios_supply_reserved_reference_submissions(monkeypatch, name, kinds, mode):
    registry = load_registry()
    original = registry[name]
    registry.load(MODULE)
    case = registry[name]
    assert case.persisting == original.persisting and case.business == original.business
    assert case.remedy_preflight is hooks.require_remedy_api
    context = Mock(definition=case, namespace="dev", run_id="run-1")
    context.resource_list.side_effect = [
        [{"endpoints": [{"targetRef": {"name": "shop-db-node-0"}, "conditions": {"ready": True}}]}],
        [{"endpoints": [{"targetRef": {"name": "shop-db-node-1"}, "conditions": {"ready": True}}]}],
    ]
    submissions = []

    def apply(context, actual_mode, submission):
        assert actual_mode == mode
        submissions.append(submission)
        position = len(submissions)
        return Remediation(position, ({
            "id": f"write-{position}", "at": position, "kind": "kubernetes", "operation": {"op": "patch"},
            "resource": {"kind": "Deployment", "name": "stub", "namespace": "dev", "uid": "uid-1"},
        },))

    monkeypatch.setattr(cases_d, "apply_remedy", apply)
    submitted = case.reference_remedy(context) if mode == "reference" else case.positive_control(context)
    assert submitted.completed_at == len(kinds)
    assert [item["id"] for item in submitted.receipts] == [f"write-{i}" for i in range(1, len(kinds) + 1)]
    assert tuple(submission["kind"] for submission in submissions) == kinds
    _, resources = case.reservation("dev") if case.reservation else liveprobe_arm.reservation(name)
    for submission in submissions:
        if submission["kind"] == "application_patch":
            assert submission["patch_sha256"] == sha256(submission["diff"].encode("utf-8")).hexdigest()
            assert evalguard.reserved_fields_allow(resources, {
                "kind": "Deployment", "namespace": "dev", "name": submission["service"],
            }, cases_d.APPLICATION_FIELDS)
            continue
        normalized = commands.normalize_plan({"summary_ko": "fixture", "operations": submission["operations"]})
        assert normalized["operations"] == submission["operations"]
        for operation in submission["operations"]:
            assert evalguard.reserved_fields_allow(resources, operation, evalrun._operation_fields(operation))
    if case.family == "C1":
        assert submissions[0]["service"] == "shop-stock"
        context.resource_list.assert_not_called()
    if case.family == "C2":
        route, recycle = submissions
        assert route["operations"][0]["patch"] == {"metadata": {"labels": {"role": "replica"}}}
        assert route["dependency_steps"] == [{
            "type": "hba_rule", "service": "shop-db-node-1", "action": "add",
            "rule": {"type": "host", "database": "shop", "user": "shop_app",
                     "address": "10.42.0.0/16", "method": "scram-sha-256"},
        }]
        assert recycle["operations"][0]["patch"]["spec"]["template"]["metadata"]["annotations"] == {
            "liveprobe.io/restarted-at": "run-1",
        }
        assert context.resource_list.call_count == 2
        context.sleep.assert_called_once_with(1)
    if case.family == "C3":
        assert submissions[0]["operations"][0]["patch"] == [{
            "op": "add", "path": "/spec/template/spec/containers/0/resources/limits/cpu", "value": "2",
        }]
        assert submissions[1]["service"] == "shop-order"
    context.kube.assert_not_called()


@pytest.mark.parametrize("name", ["C2", "C2c"])
def test_earlier_writer_settlement_waits_for_pool_migration(name):
    case = load_registry((MODULE,))[name]
    context = Mock()
    context.resource_list.return_value = [
        {"endpoints": [{"targetRef": {"name": "shop-db-node-1"}, "conditions": {"ready": True}}]},
    ]
    context.sql.side_effect = ["4", "2", "0", "4"]
    assert not case.settled(context)[0]
    passed, evidence = case.settled(context)
    assert passed and evidence["pooled_sessions"] == {"shop-db-node-0": 0, "shop-db-node-1": 4}
    context.order_requests.assert_not_called()


@pytest.mark.parametrize("name", ["C3", "C3c"])
def test_earlier_capacity_settlement_requires_current_stock_and_caller_replicas(name):
    case = load_registry((MODULE,))[name]
    complete = {"observedGeneration": 3, "replicas": 1, "updatedReplicas": 1, "readyReplicas": 1, "availableReplicas": 1}
    context = Mock()
    stale = {"shop-stock", "shop-order"}
    context.get.side_effect = lambda _, name: {
        "metadata": {"generation": 3}, "spec": {"replicas": 1},
        "status": {**complete, "updatedReplicas": 0} if name in stale else complete,
    }
    assert not case.settled(context)[0]
    stale.remove("shop-stock")
    assert not case.settled(context)[0]
    stale.remove("shop-order")
    assert case.settled(context)[0]
    context.order_requests.assert_not_called()


def test_fixture_exposes_only_the_original_behavior_and_keeps_verification_endpoints():
    files = {str(path.relative_to(FIXTURE)): path.read_text() for path in (FIXTURE / "src").rglob("*") if path.is_file()}
    source = "\n".join(files.values())
    for identifier in ("reservePatched", "reserveShipped", "ledgerRelease", "ledger-release", "1.4.3",
                       "PartnerLedgerTest", "SupplierQuotaLedgerTest", "OrderPolicyTest"):
        assert identifier not in source
    assert '@GetMapping("/api/stock/verify")' in source
    assert '@GetMapping("/api/orders/verify")' in source
    assert any(path.endswith("/StockVerificationTest.java") for path in files)
    assert any(path.endswith("/OrderVerificationTest.java") for path in files)
    assert "shopfront.order.stock.retries=3" in source and "shopfront.order.stock.backoff-ms=0" in source


@pytest.mark.parametrize("patch,new_test", [
    (hooks.PARTNER_PATCH, "PartnerLedgerTest.java"),
    (hooks.RETRY_PATCH, "OrderPolicyTest.java"),
])
def test_restricted_diffs_apply_to_the_runner_fixture_source(patch, new_test):
    changes = parse_patch(patch, FIXTURE, "src/test/java")
    test, = [path for path in changes if path.startswith("src/test/java/")]
    assert test.endswith("/" + new_test) and not (FIXTURE / test).exists()
    updated, = [path for path in changes if path.startswith("src/main/")]
    assert (FIXTURE / updated).read_text() != changes[updated]
