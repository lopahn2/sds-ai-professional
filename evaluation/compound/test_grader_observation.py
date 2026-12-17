"""Offline coverage for run-scoped Pod lifetimes and bounded grader observations."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import json
import random
from subprocess import TimeoutExpired
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from . import builtin_cases, cases_d, common_grader, fixture_runtime, liveprobe_arm as arm
from .fixture.d_traffic import shoots
from .resolution_submission import resolution_submission
from .scenario_registry import RUN_LABEL, load_registry
from .test_cases_d import healthy_pool_samples
from .test_fair_harness import Clock, always
from evaluation.tests.test_rr_g_round8_compound import SERVICES, business, scrape_transport


def facts(created=900):
    return {f"{app}-pod": dict(created=created, deleting=None, present=True, app=app) for app in SERVICES}


def empty_stock_counters(monkeypatch, capsys, clock):
    times = range(int(clock.time()) - 15, int(clock.time()) + 1200, 15)
    scrapes = {app: [("up", "", "", [(t, 1) for t in times])] for app in SERVICES}
    scrapes["shop-order"].append(business(SERVICES["shop-order"], 200, [(t, t) for t in times]))
    monkeypatch.setattr(arm, "time", SimpleNamespace(time=clock.time, monotonic=time.monotonic, sleep=clock.sleep))
    monkeypatch.setattr(fixture_runtime.FixtureContext, "business_pods", lambda _: (facts(), []))
    return scrape_transport(monkeypatch, capsys, scrapes)


@pytest.mark.parametrize("previous", [[], [(990, 4)]], ids=["new-series", "edge-pair"])
def test_second_scrape_503_fails_first_window(monkeypatch, capsys, previous):
    times = range(990, 1320, 15)
    scrapes = {app: [("up", "", "", [(t, 1) for t in times]),
                     business(route, 200, [(t, t) for t in times])] for app, route in SERVICES.items()}
    scrapes["shop-stock"].append(business(SERVICES["shop-stock"], 503, previous + [(1020, 5)]))
    scrape_transport(monkeypatch, capsys, scrapes)
    clock = Clock()
    clock.now = 1000
    monkeypatch.setattr(arm, "time", clock)
    case = replace(always(), business={"errors": builtin_cases.clean_errors})
    context = fixture_runtime.FixtureContext(case, None, "dev", "run", 7, {}, {})
    monkeypatch.setattr(context, "business_pods", lambda: (facts(), []))
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True, "errors_5xx": 0})
    result = common_grader.grade(case, context, completed_at=1000, clock=clock.time, sleep=clock.sleep)
    assert [w["passed"] for w in result["windows"]] == [False, True]


@pytest.mark.parametrize("gap_at", [990, 1050], ids=["lookbehind", "mid-window"])
def test_90_second_scrape_gap_is_unavailable(monkeypatch, capsys, gap_at):
    times = range(990, 1181, 15)
    scrapes = {app: [("up", "", "", [(t, 1) for t in times
                                     if app == "shop-order" or not gap_at < t < gap_at + 90]),
                     business(route, 200, [(t, t) for t in times])] for app, route in SERVICES.items()}
    scrape_transport(monkeypatch, capsys, scrapes)
    window = common_grader.Window(180, 1000, 1180, 1000)
    context = fixture_runtime.FixtureContext(always(), None, "dev", "run", 7, {}, {}, clock=lambda: 1180)
    monkeypatch.setattr(arm, "time", SimpleNamespace(time=context.clock))
    monkeypatch.setattr(context, "business_pods", lambda: (facts(), []))
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True, "errors_5xx": 0})
    with pytest.raises(RuntimeError, match="common grader metrics unavailable"):
        context.clean_errors(window)


def pod_snapshot(app, created, status=None):
    return {"metadata": {"name": f"{app}-pod", "uid": app, "labels": {RUN_LABEL: "run", "app": app},
                         "creationTimestamp": datetime.fromtimestamp(created, timezone.utc).isoformat()},
            "status": status or {}}


@pytest.mark.parametrize("created,previous,available", [
    (800, [975], False), (800, [], False), (800, [977.5], False), (990, [], True),
])
def test_start_edge_inventory_and_lookbehind(monkeypatch, capsys, created, previous, available):
    window = common_grader.Window(180, 1000, 1180, 1000)
    context = fixture_runtime.FixtureContext(always(), None, "dev", "run", 7, {}, {}, clock=lambda: 1180)
    pods = [pod_snapshot("shop-order", 800), pod_snapshot("shop-stock", created)]
    monkeypatch.setattr(context, "resource_list", lambda *_: pods)
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True, "errors_5xx": 0})
    monkeypatch.setattr(arm, "time", SimpleNamespace(time=context.clock))
    scrapes = {}
    for app, route in SERVICES.items():
        times = list(range(990, 1181, 15)) if app == "shop-order" else previous + list(range(1065, 1181, 15))
        scrapes[app] = [("up", "", "", [(t, 1) for t in times]), business(route, 200, [(t, t) for t in times])]
    queries = scrape_transport(monkeypatch, capsys, scrapes)
    if available:
        assert context.clean_errors(window)
    else:
        with pytest.raises(RuntimeError, match="common grader metrics unavailable"):
            context.clean_errors(window)
    assert ("shop-stock", "up", 880, 1180) in queries


@pytest.mark.parametrize("outage,state,failed_grade", [
    ("down", "restart", True), ("gap", "terminated", True), ("gap", "unready", True),
    ("down", "healthy", False), ("gap", "old_restart", False), ("gap", "other_app", False),
    ("down", "late_unready", False), ("empty_counters", "restart", False), ("down", "other_app_oom", False),
])
def test_scrape_outage_and_pod_status(monkeypatch, capsys, outage, state, failed_grade):
    window = common_grader.Window(180, 1000, 1180, 1000)
    context = fixture_runtime.FixtureContext(always(), None, "dev", "run", 7, {}, {}, clock=lambda: 1185)
    def stamp(t):
        return datetime.fromtimestamp(t, timezone.utc).isoformat()

    container = {"name": "app", "restartCount": 0, "state": {"running": {"startedAt": stamp(800)}}}
    ready = {"type": "Ready", "status": "True", "lastTransitionTime": stamp(810)}
    if state in ("restart", "old_restart", "other_app"):
        container.update(restartCount=1, state={"running": {"startedAt": stamp(990 if state == "old_restart" else 1070)}})
    if state in ("terminated", "other_app_oom"):
        reason = "OOMKilled" if state == "other_app_oom" else "Error"
        container["state"] = {"terminated": {"reason": reason, "finishedAt": stamp(1065)}}
    if state in ("unready", "late_unready"):
        ready.update(status="False", lastTransitionTime=stamp(1182 if state == "late_unready" else 1065))

    app_with_status = "shop-order" if state.startswith("other_app") else "shop-stock"
    pods = [pod_snapshot(app, 800, {"conditions": [ready], "containerStatuses": [container]}
                         if app == app_with_status else {}) for app in SERVICES]
    monkeypatch.setattr(context, "resource_list", lambda *_: pods)
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True, "errors_5xx": 0})
    monkeypatch.setattr(arm, "time", SimpleNamespace(time=context.clock))
    times = range(990, 1186, 15)
    scrapes = {}
    for app, route in SERVICES.items():
        stock = app == "shop-stock"
        up = [(t, int(not (stock and outage == "down" and t == 1065))) for t in times
              if not (stock and outage == "gap" and t == 1065)]
        scrapes[app] = [("up", "", "", up)]
        if not (stock and outage == "empty_counters"):
            scrapes[app].append(business(route, 200, [(t, t) for t in times]))
    scrape_transport(monkeypatch, capsys, scrapes)
    if failed_grade:
        assert context.clean_errors(window) is False
    else:
        with pytest.raises(RuntimeError, match="common grader metrics unavailable"):
            context.clean_errors(window)


@pytest.mark.parametrize("launcher", ["fixture", "metrics"])
def test_stop_after_outer_check_prevents_process_start(monkeypatch, launcher):
    clock = Clock()
    launches = Mock(return_value=SimpleNamespace(returncode=0, stdout="{}"))
    monkeypatch.setattr(arm.subprocess, "run", launches)
    monkeypatch.setattr(arm.subprocess, "Popen", launches)
    monkeypatch.setattr(arm, "time", clock)

    def check(ctx, window):
        def stop_after_check():
            ctx.check_observation()
            ctx.observation_stop.set()

        if launcher == "metrics":
            return arm.healthy_sample(arm.health(window.since, window.until, before_exec=stop_after_check))

        def dispatch(*args, **kwargs):
            stop_after_check()
            return arm.k(*args, **kwargs)

        context.kube = dispatch
        ctx.kube("-n", "dev", "exec", "traffic", "--", "order-probe")
        return True

    case = replace(always(), business={"race": check})
    context = fixture_runtime.FixtureContext(case, None, "dev", "run", 7, {}, {})
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True, "errors_5xx": 0})
    result = common_grader.grade(case, context, completed_at=clock.time(), clock=clock.time, sleep=clock.sleep)
    launches.assert_not_called()
    assert not result["verified"]


def test_stop_waits_for_spawn_and_can_finish_during_communicate(monkeypatch):
    stop = common_grader.ObservationStop(common_grader.Window(180, 1000, 1180), lambda: 1180)
    starting = Event()
    stopping = Event()

    def request_stop():
        assert starting.wait(2)
        stopping.set()
        stop.set()

    def spawn(*args, **kwargs):
        starting.set()
        assert stopping.wait(2)
        assert not stop.wait(0.05)
        return child

    def communicate(*args, **kwargs):
        assert stop.wait(2)
        return "", ""

    child = MagicMock(returncode=0)
    child.communicate.side_effect = communicate
    monkeypatch.setattr(arm.subprocess, "Popen", spawn)
    with ThreadPoolExecutor(max_workers=1) as pool:
        stopped = pool.submit(request_stop)
        stop.run(["kubectl"], input=None, stdout=arm.subprocess.PIPE, timeout=14)
        stopped.result()


@pytest.mark.parametrize("state,expected", [
    ("retired", 2), ("deleting", 2), ("unlisted", 2), ("stale_live", None),
    ("no_live", None), ("missing_live", None), ("down_after_cutoff", None),
    ("fresh_new_pod", 3), ("reset", 4), ("final_edge", 2), ("exact_final_edge", 2),
    ("first_fault_baseline", 0), ("other_instance", 0), ("late_counter", 2),
])
def test_conservative_server_sample(monkeypatch, capsys, state, expected):
    times = range(990, 1141, 15)
    scrapes = {app: [("up", "", "", [(t, 1) for t in times]),
                     business(route, 200, [(t, t) for t in times])] for app, route in SERVICES.items()}
    pods = facts()
    pod = dict(pods["shop-stock-pod"])
    pods["other"] = pod
    up = [990, 1005, 1020]
    counts = [(990, 10), (1005, 12), (1020, 14)]
    if state == "no_live":
        pods["shop-stock-pod"]["present"] = False
    if state in ("retired", "no_live", "down_after_cutoff"):
        pod["present"] = False
    elif state == "deleting":
        pod["deleting"] = 1020
    elif state == "unlisted":
        del pods["other"]
    elif state == "missing_live":
        up = []
    elif state != "stale_live":
        up = list(times)
        counts = {"reset": [(990, 10), (1005, 10), (1080, 4)], "final_edge": [(1110, 0), (1125, 2), (1140, 9)],
                  "exact_final_edge": [(1120, 0), (1125, 2)], "fresh_new_pod": [(1125, 3)],
                  "first_fault_baseline": [(1005, 4)], "other_instance": [(1020, 4)], "late_counter": [(990, 10), (1035, 12)]}[state]
        if state == "fresh_new_pod":
            pod["created"] = 1122
            up = [1125]
        if state == "exact_final_edge":
            up.append(1120)
            up.sort()
        if state == "other_instance":
            # A sibling instance on the same Pod scraped at 1005. The target
            # with the 503 still gets its own first-scrape exemption at 1020.
            up = list(range(1000, 1141, 20))
            scrapes["shop-stock"].append(("up", "", "", [(1005, 1)], "other", "sibling"))
    samples = [(t, 1) for t in up]
    if state == "down_after_cutoff":
        samples.extend([(1125, 1), (1140, 0)])
    scrapes["shop-stock"].extend([("up", "", "", samples, "other", "ip"),
                                  (*business(SERVICES["shop-stock"], 503, counts), "other", "ip")])
    scrape_transport(monkeypatch, capsys, scrapes)
    sample = arm.health(1000, 1120, strict_window=True, pods=pods)["shop-stock"]
    if expected is None:
        reason = {"down_after_cutoff": "failed scrape", "no_live": "scrape coverage unverified"}
        assert sample == {"error": reason.get(state, "scrape gap")}
    else:
        assert sample["errors_5xx"] == expected
        # The first 200 delta straddles remediation. Subsequent deltas through
        # the first post-cutoff scrape contribute 120 requests.
        pair_requests = 0 if len(counts) == 1 or state == "exact_final_edge" else expected
        assert sample["requests"] == 120 + pair_requests


@pytest.mark.parametrize("failure_at,lag,missed,expected", [
    (998, 10, False, [True, True]),
    (1178, 0, False, [True, False]),
    (1178, 10, False, [False, False]),
    (1178, 10, True, None),
])
def test_crossing_scrape_in_each_overlapping_window(monkeypatch, capsys, failure_at, lag, missed, expected):
    times = [t for t in range(980, 1320, 15) if not missed or t != 1175]
    scrapes = {app: [("up", "", "", [(t, 1) for t in times]),
                     business(route, 200, [(t, t) for t in times]),
                     business(route, 503, [(t, int(t >= failure_at)) for t in times])]
               for app, route in SERVICES.items()}
    queries = scrape_transport(monkeypatch, capsys, scrapes)
    clock = Clock()
    clock.now = 1000
    monkeypatch.setattr(arm, "time", clock)
    case = replace(always(), business={"error_checks": builtin_cases.clean_errors, "second_consumer": builtin_cases.clean_errors})
    context = fixture_runtime.FixtureContext(case, None, "dev", "run", 7, {}, {}, clock=clock.time)
    def inventory():
        clock.sleep(lag)
        return facts(), []
    monkeypatch.setattr(context, "business_pods", inventory)
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True, "errors_5xx": 0})
    if missed:
        with pytest.raises(RuntimeError, match="common grader metrics unavailable"):
            common_grader.grade(case, context, completed_at=1000, clock=clock.time, sleep=clock.sleep)
        return
    result = common_grader.grade(case, context, completed_at=1000, clock=clock.time, sleep=clock.sleep)
    assert [w["business"]["error_checks"] for w in result["windows"]] == expected
    assert result["verified"] is (failure_at < 1000)
    assert len(queries) == 8  # Two metrics per app per window, shared by both consumers.


def test_window_inventory_records_current_pods_and_deletions():
    clock = Clock()
    case = always()
    context = fixture_runtime.FixtureContext(case, None, "fixture-ns", "run", 7, {}, {}, clock=clock.time)
    def pod(name, app):
        return {"metadata": {"name": name, "uid": name, "creationTimestamp": "1970-01-01T00:01:40Z",
                             "labels": {RUN_LABEL: "run", "app": app}}}
    stock, order = pod("old", "shop-stock"), pod("order", "shop-order")
    current = [stock, order]
    def kube(*args, **kwargs):
        assert args == ("-n", "fixture-ns", "get", "pods", "-l", f"{RUN_LABEL}=run,app in (shop-stock,shop-order)",
                        "-o", "json")
        return json.dumps({"items": current})
    context.kube = kube
    context.business_pods()
    current[:] = [pod("replacement", "shop-stock"), order]
    order["metadata"]["deletionTimestamp"] = "1970-01-01T02:46:40Z"
    window = common_grader.Window(180, clock.time() - 180, clock.time())
    view = context.observation_context(window, clock.time)
    observed, _ = view.business_pods()
    assert "old" not in observed
    assert observed["order"]["deleting"] == order["metadata"]["deletionTimestamp"]
    assert observed["replacement"]["created"] == 100
    assert observed["replacement"]["present"]
    assert context.milestones["grader_pods"][str(window.until)] == observed


def test_operator_stop_during_order_lookup_joins_workers_before_return(monkeypatch):
    clock = Clock()
    stop = Event()
    drained = Event()
    commands = []

    def kube(*args, **kwargs):
        commands.append(args[2])
        if args[2] == "get":
            stop.set()
            time.sleep(0.05)  # The in-flight lookup must drain before cleanup.
            drained.set()
            return json.dumps({"items": [{"metadata": {"name": "traffic"}, "status": {"phase": "Running"}}]})
        return "[201]"

    case = replace(always(), business={"orders": lambda ctx, _: ctx.order_requests("web", ["sku"])})
    context = fixture_runtime.FixtureContext(case, kube, "dev", "run", 7, {}, {}, clock=clock.time,
                                             safety_stop=stop.is_set)
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True})
    monkeypatch.setattr(context, "metrics_window", lambda _: (True, []))
    with pytest.raises(RuntimeError, match="operator_safety_stop"):
        common_grader.grade(case, context, completed_at=clock.time(), clock=clock.time, sleep=clock.sleep)
    assert drained.is_set() and commands == ["get"]


def test_interrupt_during_lookup_drains_before_cleanup(monkeypatch):
    clock = Clock()
    lookup = Event()
    drained = Event()
    commands = []
    window_stop = []

    def observe(window, read_clock, stop):
        window_stop.append(stop)
        return fixture_runtime.FixtureContext.observation_context(context, window, read_clock, stop)

    def kube(*args, **kwargs):
        commands.append(args[2])
        lookup.set()
        assert window_stop[0].wait(2)
        time.sleep(0.02)
        drained.set()
        return json.dumps({"items": [{"metadata": {"name": "traffic"}, "status": {"phase": "Running"}}]})

    def interrupt(*args, **kwargs):
        assert lookup.wait(2)
        raise KeyboardInterrupt

    case = replace(always(), business={"orders": lambda ctx, _: ctx.order_requests("web", ["sku"])})
    context = fixture_runtime.FixtureContext(case, kube, "dev", "run", 7, {}, {}, clock=clock.time)
    monkeypatch.setattr(context, "observation_context", observe)
    monkeypatch.setattr(context, "load_window", lambda _: {"passed": True})
    monkeypatch.setattr(common_grader, "wait", interrupt)
    with pytest.raises(KeyboardInterrupt):
        common_grader.grade(case, context, completed_at=clock.time(), clock=clock.time, sleep=clock.sleep)
    assert drained.is_set() and commands == ["get"]


class ScaledClock:
    """Jump to scheduled windows, then let concurrent work consume scaled wall time."""

    scale = 0.05

    def __init__(self):
        self.origin = time.monotonic()
        self.offset = 10000

    def time(self):
        return self.offset + (time.monotonic() - self.origin) / self.scale

    def sleep(self, seconds):
        if seconds > 60:
            self.offset += seconds
        else:
            time.sleep(seconds * self.scale)


@pytest.mark.parametrize("slow", [False, True])
def test_real_c1d_parallel_grader(monkeypatch, slow):
    clock = ScaledClock()
    completed = clock.time()
    case = load_registry([cases_d.__name__])["C1d"]
    monkeypatch.setattr(cases_d, "_answer", lambda _: {"orders_per_second": 3})
    calls = Counter()
    starts = []
    budgets = []
    schedule_reads = []
    traffic = {"metadata": {"name": "traffic", "uid": "load"},
               "status": {"phase": "Running", "containerStatuses": [
                   {"name": "traffic", "containerID": "ct", "restartCount": 0, "state": {"running": {}}}]}}
    def latency(command, timeout, seconds=0.85):
        now = clock.time()
        due = completed + (180 if now < completed + 250 else 300)
        budgets.append((timeout, due + 14 - now))
        clock.sleep(min(seconds, timeout))
        if seconds > timeout:
            raise TimeoutExpired(command, timeout)

    def kube(*args, timeout=120):
        calls[args[2]] += 1
        overrun = slow and clock.time() < completed + 250 and cases_d.ORDER_REQUESTS in args
        latency("kubectl", timeout, 20 if overrun else 0.85)
        if args[2:4] == ("get", "pods"):
            if "app=shop-traffic" in args[5]:
                return json.dumps({"items": [traffic]})
            created = datetime.fromtimestamp(completed - 30, timezone.utc).isoformat()
            return json.dumps({"items": [{"metadata": {"name": f"{app}-pod", "uid": app,
                               "creationTimestamp": created, "labels": {RUN_LABEL: "run", "app": app}}}
                               for app in SERVICES]})
        if args[2:4] == ("get", "Pod"):
            return json.dumps({"metadata": {"labels": {RUN_LABEL: "run"}}})
        if fixture_runtime.TRAFFIC_RESULTS in args:
            schedule_reads.append(clock.time())
            start, end = map(int, args[-4:-2])
            rng = random.Random(context.seed)
            rows = [[tick, i, completed + tick / 20, completed + tick / 20 + 0.001, channel, sku, 201]
                    for tick in range(end) for i, channel, sku in shoots(context.load_plan, rng, tick) if tick >= start]
            return json.dumps({"clock": [context.seed, completed], "rows": rows, "errors_5xx": 0})
        if cases_d.ORDER_REQUESTS in args:
            skus = args[args.index(cases_d.ORDER_REQUESTS) + 2:]
            return json.dumps([201] * len(skus))
        if cases_d.POOL_SAMPLES in args:
            return json.dumps(healthy_pool_samples(*args[-6:-4]))
        if "psql" in args:
            if "pg_trigger" in args[-1]:
                return "t"
            return "1000" if "reservation_log" in args[-1] else "0"
        raise AssertionError(args)

    class MetricsProcess:
        returncode = 0

        def __init__(self, command, **kwargs):
            assert "deploy/liveprobe-api" in command
            starts.append(clock.time())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, script, timeout):
            assert script == arm.HEALTH
            latency("kubectl exec", timeout)
            return json.dumps({app: {"requests": 5, "errors_5xx": 0} for app in SERVICES}), ""


    monkeypatch.setattr(arm, "time", clock)
    monkeypatch.setattr(arm.subprocess, "Popen", MetricsProcess)
    context = fixture_runtime.FixtureContext(case, kube, "dev", "run", 7, {}, {}, clock=clock.time, sleep=clock.sleep)
    context.load_plan = cases_d.f.LOAD_PLANS["C1d"]
    context.load_identity = ("load", "ct", 0)
    context.milestones["t0"] = completed
    result = common_grader.grade(case, context, completed_at=completed, clock=clock.time, sleep=clock.sleep)
    assert result["verified"] is (not slow)
    for window in result["windows"]:
        on_time = not slow or window["seconds"] == 300
        assert window["business"]["supplier_orders"] is on_time
        assert window["passed"] is on_time
        assert all(window["persisting"].values())
        assert window["business"]["pool_available"] and window["business"]["error_checks"]
        if not slow:
            assert all(window["due_at"] <= t <= window["due_at"] + 14
                       for group in window["check_observed_at"].values() for t in group.values())
    from liveprobe.app.eval_resolution import _grade_windows

    payload = resolution_submission("run", 1, [], result)
    incident = SimpleNamespace(id=1, evaluation_run_id="run", created_at=datetime.fromtimestamp(completed - 1, timezone.utc))
    recorded = _grade_windows(payload, incident, payload["receipt_hash"], datetime.fromtimestamp(clock.time(), timezone.utc))
    assert [w["passed"] for w in recorded] == [not slow, True]
    assert len(starts) == len(schedule_reads) == 2
    for window, queried, read in zip(result["windows"], starts, schedule_reads):
        assert window["due_at"] <= queried < window["due_at"] + 4
        assert read >= window["due_at"] + 8
    assert all(0 < timeout <= remaining + 0.05 for timeout, remaining in budgets)
    if not slow:
        assert calls == {"get": 14, "exec": 10}


@pytest.mark.parametrize("fault,app,stage,code", [
    ("launch", None, "remote_exec_start", "metrics_exec_failed"),
    ("up", "shop-order", "up_query", "metrics_http_5xx"),
    ("counter", "shop-stock", "counter_query", "metrics_parse_error"),
    ("missing_status", "shop-order", "counter_query", "metrics_parse_error"),
])
def test_remote_metrics_failure_origin(monkeypatch, capsys, fault, app, stage, code):
    import subprocess
    import sys
    import traceback
    import httpx

    clock = Clock()
    empty_stock_counters(monkeypatch, capsys, clock)
    clock.sleep(180)
    transport = arm._probe_command
    http = sys.modules["httpx"]
    get = http.get

    def fail_query(url, *, params, timeout):
        query = params["query"]
        if fault == "up" and query.startswith("up"):
            raise httpx.HTTPStatusError("Server error '503 Service Unavailable' for url private-remedy",
                                        request=Mock(), response=Mock(status_code=503))
        if fault == "counter" and 'app="shop-stock"' in query and query.startswith("http_server"):
            raise ValueError("private-remedy")
        response = get(url, params=params, timeout=timeout)
        if fault == "missing_status" and query.startswith("http_server"):
            payload = response.json()
            del payload["data"]["result"][0]["metric"]["status"]
            response.json = lambda: payload
        return response

    def execute(argv, *, input, timeout):
        if fault == "launch":
            raise OSError("private-remedy")
        try:
            return transport(argv, input=compile(input, "<stdin>", "exec"), timeout=timeout)
        except Exception:
            return subprocess.CompletedProcess(argv, 1, "", traceback.format_exc())

    monkeypatch.setattr(http, "get", fail_query)
    monkeypatch.setattr(arm, "_probe_command", execute)
    raw = {}
    result = arm.health(clock.now - 180, clock.now, pods=facts(), strict_window=True, diagnostics=raw)
    assert result == {"error": "recovery metrics unavailable"}
    summary = arm.metrics_summary(raw)
    assert summary["failure"] == {"app": app, "stage": stage, "code": code}
    assert "private-remedy" not in json.dumps(summary)
    if fault == "missing_status":
        case = replace(always(), business={"errors": builtin_cases.clean_errors})
        context = fixture_runtime.FixtureContext(case, None, "dev", "run", 7, {}, {})
        monkeypatch.setattr(context, "load_window", lambda _: {"passed": True, "errors_5xx": 0})
        for diagnostics in (None, []):
            with pytest.raises(RuntimeError, match="^common grader metrics unavailable$"):
                common_grader.grade(case, context, completed_at=clock.now, clock=clock.time, sleep=clock.sleep,
                                    diagnostics=diagnostics)


def test_slow_diagnostics_preserve_deadline_order_and_payload(monkeypatch, capsys):
    def run(enabled):
        clock = Clock()
        completed = clock.now
        times = range(completed - 15, completed + 345, 15)
        case = replace(always(), business={"error_checks": builtin_cases.clean_errors})
        queries = scrape_transport(monkeypatch, capsys, {
            app: [("up", "", "", [(t, 1) for t in times]), business(route, 200, [(t, t) for t in times])]
            for app, route in SERVICES.items()})
        transport = arm._probe_command
        def execute(argv, *, input, timeout):
            assert timeout == pytest.approx(.1)
            response = transport(argv, input=input, timeout=timeout)
            # The original probe emits exactly one result. Extra diagnostic output
            # before communicate() returns consumes the same observation deadline.
            lines = response.stdout.strip().splitlines()
            if len(lines) > 1:
                clock.sleep(.2)
            assert len(lines) == 1
            return response

        monkeypatch.setattr(arm, "_probe_command", execute)
        monkeypatch.setattr(arm, "time", SimpleNamespace(time=clock.time))
        context = fixture_runtime.FixtureContext(case, None, "dev", "run", 1, {}, {})
        monkeypatch.setattr(context, "business_pods", lambda: (facts(), []))
        monkeypatch.setattr(context, "load_window", lambda _: {"passed": True, "errors_5xx": 0})
        raw = [] if enabled else None
        if enabled:
            summarize = arm.metrics_summary

            def slow(data):
                clock.sleep(.2)
                return summarize(data)

            monkeypatch.setattr(arm, "metrics_summary", slow)
        result = common_grader.grade(case, context, completed_at=completed, diagnostics=raw, clock=clock.time,
                                     sleep=lambda seconds: clock.sleep(seconds + 13.9))
        assert result["verified"]
        assert clock.now == pytest.approx(completed + 313.9)
        assert [(app, metric) for app, metric, *_ in queries] == [
            (app, metric) for _ in range(2) for app in SERVICES for metric in ("up", "http_server_requests_seconds_count")]
        payload = resolution_submission("run", 7, [], result)
        if enabled:
            common_grader.window_diagnostics(raw)
            assert clock.now == pytest.approx(completed + 314.3)
        return queries, result, payload

    assert run(False) == run(True)
