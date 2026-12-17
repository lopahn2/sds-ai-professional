"""Closing-55: F7 reads an EndpointSlice serialized with `null` lists as empty."""

from copy import deepcopy
import json

from evaluation.compound import builtin_cases, common_grader, copytest
from evaluation.compound.copytest import CopyContext
from evaluation.compound.fixture_runtime import FixtureContext


SERVICE = {"metadata": {"name": "shop-db", "uid": "svc-uid"},
           "spec": {"selector": {"app": "shop-db-node", "role": "primary"}, "ports": [{"port": 5432}]}}


def _context(slices, pods=()):
    calls = []

    def kube(*args, **kwargs):
        calls.append(args)
        kind = args[3]
        items = slices if kind == "endpointslices" else list(pods)
        return json.dumps({"items": deepcopy(items)})

    context = CopyContext(None, kube, copytest.COPY_NAMESPACE, "run", 0, {}, {})
    return context, calls


def test_null_endpoint_slice_lists_read_as_empty_and_grade_not_ready():
    empty = {"metadata": {"name": "shop-db-x", "ownerReferences": [{"uid": "svc-uid"}]}, "endpoints": None, "ports": None}
    context, calls = _context([empty])

    rows = context.resource_list("endpointslices", "kubernetes.io/service-name=shop-db")
    assert rows == [{**empty, "endpoints": [], "ports": []}]
    assert calls[0][:2] == ("-n", copytest.COPY_NAMESPACE)
    # The frozen grader and the C2 settle hook now see "no endpoints" instead of iterating None.
    assert common_grader._service_endpoints(context, SERVICE) is False
    assert builtin_cases.ready_endpoints(context, "shop-db") == set()


def test_frozen_grader_still_fails_on_the_raw_null_shape():
    """Documents why F7 needs the context: the control modules stay byte-identical."""
    empty = {"metadata": {"name": "shop-db-x", "ownerReferences": [{"uid": "svc-uid"}]}, "endpoints": None, "ports": None}

    def kube(*args, **kwargs):
        return json.dumps({"items": [deepcopy(empty)] if args[3] == "endpointslices" else []})

    raw = FixtureContext(None, kube, copytest.COPY_NAMESPACE, "run", 0, {}, {})
    for check in (lambda: builtin_cases.ready_endpoints(raw, "shop-db"),
                  lambda: common_grader._service_endpoints(raw, SERVICE)):
        try:
            check()
        except TypeError:
            pass
        else:
            raise AssertionError("expected the raw null EndpointSlice shape to fail in the frozen helper")


def test_populated_slices_and_other_kinds_are_unchanged():
    slice_ = {"metadata": {"name": "shop-db-y", "ownerReferences": [{"uid": "svc-uid"}]},
              "endpoints": [{"addresses": ["10.0.0.5"], "conditions": {"ready": True},
                             "targetRef": {"name": "shop-db-node-1", "uid": "pod-1"}}],
              "ports": [{"name": "", "protocol": "TCP", "port": 5432}]}
    pod = {"metadata": {"name": "p", "labels": {}}, "status": {"conditions": None}}
    context, _ = _context([slice_], pods=[pod])

    assert context.resource_list("endpointslices", "kubernetes.io/service-name=shop-db") == [slice_]
    assert context.resource_list("pods", "app=shop-db-node") == [pod]
    assert builtin_cases.ready_endpoints(context, "shop-db") == {"shop-db-node-1"}


def test_build_context_uses_the_copy_context(monkeypatch):
    made = []
    monkeypatch.setattr(copytest, "CopyContext", lambda *args, **kwargs: made.append((args, kwargs)) or "ctx")
    assert copytest.build_context("case", 7, "clock", "sleep", fixture_images={"x": "y"}) == "ctx"
    args, kwargs = made[0]
    assert args[0] == "case" and args[2] == copytest.COPY_NAMESPACE and args[4] == 7
    assert kwargs["fixture_images"] == {"x": "y"}
    assert issubclass(CopyContext, FixtureContext)
