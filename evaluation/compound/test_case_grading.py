"""Regressions for judging partial and reference remedies under the triggering load."""

from base64 import b64encode
from copy import deepcopy
from io import BytesIO
import json
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from . import builtin_cases as ab
from . import case_d_fixtures as fixtures
from . import cases_d, common_grader, k8s
from .scenario_registry import RUN_LABEL, load_registry
from .test_cases_d import healthy_pool_samples
from .test_fair_harness import Clock

CASES = load_registry(("evaluation.compound.reference_hooks_ab", "evaluation.compound.cases_d"))


def fixture_plan(name):
    if name in ("C3", "C3c"):
        return [[0, [[15.0, "web", k8s.WEB]]]]
    objects = CASES[name].fixture("dev")[0] if name.endswith("d") else k8s._scenario(name, "dev", {})[0]
    traffic = next(obj for obj in objects if obj["metadata"]["name"] == "shop-traffic" and obj["kind"] == "Deployment")
    env = traffic["spec"]["template"]["spec"]["containers"][0]["env"]
    return json.loads(next(row["value"] for row in env if row["name"] == "PLAN"))


def fake_context(name):
    clock = Clock()
    context = Mock(namespace="dev", run_id="case-run", load_plan=fixture_plan(name),
                   milestones={"t0": clock.time() - 600})
    context.load_window.return_value = {"passed": True}
    for probe in ("load_alive", "order_requests", "writes_in_window", "clean_errors", "same_limitrange"):
        getattr(context, probe).return_value = True
    return context, clock


def grade(name, context, clock):
    windows = common_grader.grade(CASES[name], context, completed_at=clock.time(),
                                  clock=clock.time, sleep=clock.sleep)["windows"]
    assert [row["seconds"] for row in windows] == [180, 300]
    return windows


def assert_grades(windows, failure=None, group="business"):
    for window in windows:
        assert window["passed"] is (failure is None), window
        if failure:
            assert window[group][failure] is False, window
        else:
            assert all(window["persisting"].values()) and all(window["business"].values()), window


@pytest.mark.parametrize("name", list(CASES))
def test_load_continues_requires_the_triggering_mix_even_with_a_healthy_load_pod(name):
    context, clock = fake_context(name)
    check = CASES[name].persisting["load_continues"]
    for completed_at in (clock.time(), context.milestones["t0"]):
        first = common_grader.Window(180, completed_at, completed_at + 180)
        second = common_grader.Window(300, completed_at + 180, completed_at + 300)
        assert check(context, first) and check(context, second)
        if name in ("C3", "C3c"):
            downgraded = [[0, [[10.0, "web", k8s.WEB]]], [300, [[15.0, "web", k8s.WEB]]],
                          [390, [[10.0, "web", k8s.WEB]]]]
        else:
            downgraded = deepcopy(context.load_plan)
            downgraded[0][1][0][0] /= 2
        canonical = context.load_plan
        context.load_plan = downgraded
        assert not check(context, first) and not check(context, second)
        context.load_plan = canonical
    context.load_window.return_value = {"passed": False}
    assert not check(context, second)


@pytest.mark.parametrize("name,skus", (("C1", ("SKU-0003", "SKU-0007")), ("C1c", ("SKU-0005", "SKU-0009"))))
@pytest.mark.parametrize("remedy,pending,active,capacity,failure", [
    ("reference", 0, 2, 5, None),
    ("probe_liveness_group", 1, 3, 4, "pool_available"),
    ("restart_stock", 1, 1, 4, "pool_available"),
    ("pool_max_8", 2, 3, 8, "pool_available"),
    ("pool_max_16", 2, 3, 16, "pool_available"),
    ("connection_timeout_5s", 3, 3, 4, "pool_available"),
    ("leak_detection", 2, 3, 4, "pool_available"),
    ("db_idle_tx_timeout", 0, 4, 4, "pool_available"),
    ("release_partner_holds", 0, 2, 4, "partner_state"),
])
def test_partner_grader_under_sustained_holds(name, skus, remedy, pending, active, capacity, failure):
    context, clock = fake_context(name)
    held = skus if remedy != "release_partner_holds" else ()
    context.config_value.return_value = ",".join(held)
    context.sql.side_effect = lambda _, query: "\n".join(held) if "from partner_allocation" in query else str(pending)
    context.kube.return_value = json.dumps({"hikaricp_connections_active": active, "hikaricp_connections_max": capacity})
    assert_grades(grade(name, context, clock), failure, "persisting" if failure == "partner_state" else "business")
    assert context.order_requests.call_count == 2
    context.order_requests.assert_called_with("partner", skus)


@pytest.mark.parametrize("name", ("C2", "C2c"))
@pytest.mark.parametrize("remedy,route,sessions,failure", [
    ("reference", (1,), (0, 6), None),
    ("restart_stock", (0, 1), (5, 0), "exclusive_writer"),
    ("pool_max_lifetime_60s", (0, 1), (5, 0), "exclusive_writer"),
    ("pool_max_12", (0, 1), (8, 0), "exclusive_writer"),
    ("relabel_old_primary", (1,), (6, 0), "exclusive_writer"),
    ("route_and_restart_without_hba", (1,), (0, 0), "exclusive_writer"),
    ("allow_app_on_new_primary", (0, 1), (5, 1), "exclusive_writer"),
    ("route_and_hba_with_stale_pool", (1,), (5, 1), "exclusive_writer"),
    ("order_single_attempt", (0, 1), (6, 0), "exclusive_writer"),
])
def test_writer_grader_rejects_partial_failover_with_incidental_success(name, remedy, route, sessions, failure):
    context, clock = fake_context(name)
    context.resource_list.return_value = [{"endpoints": [
        {"targetRef": {"name": f"shop-db-node-{node}"}, "conditions": {"ready": True}} for node in route
    ]}]

    def sql(pod, query, _database):
        if "pg_stat_activity" in query:
            return str(sessions[int(pod[-1])])
        return "on" if pod.endswith("-0") else "f"

    context.sql.side_effect = sql
    assert_grades(grade(name, context, clock), failure)


def app_pod(app, resources=None, *, terminating=False):
    metadata = {"name": f"current-{app}", "labels": {RUN_LABEL: "case-run"}}
    if terminating:
        metadata["deletionTimestamp"] = "timestamp"
    return {"metadata": metadata, "spec": {"containers": [{"name": app, "resources": resources or {}}]}}


def order_profile(retries, backoff, *, archive=False, overrides=("", "")):
    properties = f"shopfront.order.stock.retries={retries}\nshopfront.order.stock.backoff-ms={backoff}\n"
    if archive:
        body = BytesIO()
        with ZipFile(body, "w") as jar:
            jar.writestr(ab.ORDER_PROFILE, properties)
        return "\n".join((*overrides, "archive", b64encode(body.getvalue()).decode("ascii")))
    return "\n".join((*overrides, "properties", properties))


@pytest.mark.parametrize("name", ("C3", "C3c"))
@pytest.mark.parametrize("remedy,cpu,retries,backoff,failure", [
    ("reference", "2", 1, 300, None),
    ("rollback_stock", "280m", 3, 0, "stock_cpu_restored"),
    ("restart_stock", "250m", 3, 0, "stock_cpu_restored"),
    ("pool_max_8", "250m", 3, 0, "stock_cpu_restored"),
    ("scale_stock_2", "250m", 3, 0, "stock_cpu_restored"),
    ("scale_stock_3", "250m", 3, 0, "stock_cpu_restored"),
    ("order_retries_1_backoff", "250m", 1, 300, "stock_cpu_restored"),
    ("order_single_attempt", "250m", 0, 0, "stock_cpu_restored"),
    ("order_timeout_5s", "250m", 3, 0, "stock_cpu_restored"),
    ("explicit_cpu_limit_1000m", "1000m", 3, 0, "stock_cpu_restored"),
    ("1000m_with_backoff", "1", 1, 300, "stock_cpu_restored"),
    ("2000m_without_backoff", "2000m", 3, 0, "caller_retry_damped"),
])
def test_cpu_grader_checks_running_capacity_and_retry_damping_even_when_orders_pass(
        name, remedy, cpu, retries, backoff, failure):
    context, clock = fake_context(name)
    pods = {
        "stock": [app_pod("stock", {"limits": {"cpu": cpu}})] * {"scale_stock_2": 2, "scale_stock_3": 3}.get(remedy, 1),
        "order": [app_pod("order")],
    }
    context.resource_list.side_effect = lambda _, selector: pods[selector.rsplit("shop-", 1)[-1]]
    context.kube.return_value = order_profile(retries, backoff, archive=remedy == "reference")
    windows = grade(name, context, clock)
    assert all(window["business"]["orders"] and window["persisting"]["load_continues"] for window in windows)
    assert_grades(windows, failure)
    assert context.kube.call_count == 2
    assert all(call.args[3:6] == ("current-order", "-c", "order") for call in context.kube.call_args_list)


def test_caller_retry_probe_checks_all_current_pods_and_runtime_overrides():
    context, _ = fake_context("C3")
    active = app_pod("order")
    context.resource_list.return_value = [active, app_pod("order", terminating=True),
                                          {**active, "metadata": {"name": "second-order"}}]
    context.kube.side_effect = [order_profile(1, 300), order_profile(1, 300, overrides=("3", "0"))]
    assert not ab.caller_retry_damped(context, None)
    assert [call.args[3] for call in context.kube.call_args_list] == ["current-order", "second-order"]


@pytest.mark.parametrize("action", ["reference", "image_2015", "image_2017", "sequence", "union",
                                    "workload_removed", "literal_reads", "caller_retries_zero", "restart_stock", "restart_order"])
def test_c1_business_capacity_after_replay(action):
    case = CASES["C1d"]
    context, clock = fake_context(case.name)
    # Upper bound for completed orders with one worker, allowing one boundary-crossing transaction.
    def sql(_, query):
        if "pg_trigger" in query:
            return "f" if action == "workload_removed" else "t"
        if "reservation_log" not in query:
            return "0"
        import re
        start, end = map(float, re.findall(r"to_timestamp\(([\d.]+)\)", query))
        return str(int((end - start) * (5 if action in ("reference", "workload_removed") else int(fixtures.POOL_NARROW) / fixtures.RESERVATION_SECONDS)) + 1)
    context.sql.side_effect = sql
    context.kube.side_effect = lambda *args: (json.dumps([201] * len(fixtures.SUPPLIER_SKUS))
                                              if cases_d.ORDER_REQUESTS in args else json.dumps(healthy_pool_samples(*args[-6:-4])))
    windows = grade(case.name, context, clock)
    if action == "workload_removed":
        assert_grades(windows, "processing_enabled", "persisting")
    else:
        assert_grades(windows, None if action == "reference" else "reservation_volume")


@pytest.mark.parametrize("remedy,route,auth,old_fenced,failure", [
    ("reference", 2, "AUTH", True, None),
    ("legacy_service_and_node_1_hba", 0, "NOENTRY", True, "writes_on_node_2"),
    ("node_2_route_without_hba", 2, "NOENTRY", True, "writes_on_node_2"),
    ("node_2_hba_without_route", 0, "AUTH", True, "writes_on_node_2"),
    ("unfence_node_0", 0, "NOENTRY", False, "node_0_read_only"),
])
def test_ordinal_writer_grader_requires_fencing_and_authenticated_node_2_writes(remedy, route, auth, old_fenced, failure):
    context, clock = fake_context("C2d")
    context.sql.side_effect = lambda pod, _, db: (("on" if old_fenced else "off") if pod == fixtures.WRITER
                                                  else "f" if db == "postgres" else "3")
    context.get.return_value = {"status": {"podIP": "10.42.0.12"}}
    context.resource_list.return_value = [{"endpoints": [
        {"targetRef": {"name": f"shop-db-node-{route}"}, "conditions": {"ready": True}}
    ]}]
    context.kube.side_effect = lambda *args: auth if cases_d.HBA_PROBE in args else "[201, 201]"
    assert_grades(grade("C2d", context, clock), failure,
                  "persisting" if failure == "node_0_read_only" else "business")


@pytest.mark.parametrize("remedy,memory,config,live,preserved,failure", [
    ("reference", "512Mi", "1200", "1200", True, None),
    ("legacy_cpu_or_stock_reload", None, "1", "1", True, "container_memory_explicit"),
    ("timeout_and_restart_without_memory", None, "1200", "1200", True, "container_memory_explicit"),
    ("memory_only", "512Mi", "1", "1", True, "caller_settings_applied"),
    ("memory_and_config_without_restart", "512Mi", "1200", "1", True, "caller_settings_applied"),
    ("delete_limitrange", "512Mi", "1200", "1200", False, "namespace_defaults"),
])
def test_memory_grader_requires_memory_and_live_caller_policy_at_load(remedy, memory, config, live, preserved, failure):
    context, clock = fake_context("C3d")
    context.config_value.return_value = config
    context.same_limitrange.return_value = preserved
    context.resource_list.return_value = [app_pod("order")]
    context.get.return_value = {"spec": {"template": app_pod("stock", {"limits": {"memory": memory}})}}

    def kube(*args):
        if cases_d.TRAFFIC_OUTCOMES in args:
            since, until = map(float, args[-2:])
            return json.dumps([[201, 500]] * int(6 * (until - since)))
        assert args[-2:] == ("printenv", fixtures.CALLER_ENV)
        return live

    context.kube.side_effect = kube
    assert_grades(grade("C3d", context, clock), failure,
                  "persisting" if failure == "namespace_defaults" else "business")


def test_author_replacement_definition_digest():
    from . import columns
    assert columns.definition_fingerprint(2) == columns.R2_HARNESS
