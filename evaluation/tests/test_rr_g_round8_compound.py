import json
import re
import sys
from types import ModuleType, SimpleNamespace

import pytest

from evaluation.compound import liveprobe_arm as arm
from evaluation.harness import fence


SERVICES = {"shop-order": "/api/orders", "shop-stock": "/api/stock/{sku}/reservations"}
PLANS = [{"id": 7, "incident_id": 42, "status": "succeeded", "approved_by": "evaluation-auto",
          "auto_approved": True, "result": {"approval_requested": True}}]


def scrape_transport(monkeypatch, capsys, scrapes):
    queries = []

    def get(url, *, params, timeout):
        assert url.endswith("/api/v1/query")
        until = float(params["time"])
        expr = params["query"]
        metric, width = re.fullmatch(r'(\w+)\{.+\}\[(\d+)s\]', expr).groups()
        since = until - int(width)
        app = re.search(r'app="([^"]+)"', expr).group(1)
        route = re.search(r'uri=~"([^"]+)"', expr)
        queries.append((app, metric, since, until))
        rows = []
        for name, label, status, samples, *target in scrapes[app]:
            if metric != name or (route and not re.fullmatch(route[1], label)):
                continue
            values = [[t, str(v)] for t, v in samples if since < t <= until]
            if values:
                pod, instance = target or (f"{app}-pod", f"{app}-ip:8080")
                rows.append({"metric": {"pod": pod, "instance": instance,
                                        "uri": label, "status": status}, "values": values})
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "status": "success", "data": {"resultType": "matrix", "result": rows}})

    for name, props in [
        ("httpx", {"get": get}), ("app.config", {"get_settings": lambda: None}),
        ("app.observation_sources", {"adapter_url": lambda *_: "http://prometheus.invalid"}),
    ]:
        stub = ModuleType(name)
        vars(stub).update(props)
        monkeypatch.setitem(sys.modules, name, stub)

    def execute(argv, *, input, **kwargs):
        python = argv.index("--") + 1
        with monkeypatch.context() as local:
            local.setattr(sys, "argv", argv[python + 1:])
            local.setitem(sys.modules, "time", arm.time)
            exec(input, {})
        return SimpleNamespace(returncode=0, stdout=capsys.readouterr().out)

    monkeypatch.setattr(arm, "_probe_command", execute)
    return queries


def business(route, status, samples):
    return "http_server_requests_seconds_count", route, str(status), samples


def test_compound_counts_5xx_first_scraped_after_window_end(monkeypatch, capsys):
    # A request fails at 1118, after the 1110 scrape and before the 1120 cutoff.
    times = list(range(990, 1141, 15))
    scrapes = {app: [("up", "", "", [(t, 1) for t in times]),
                     business(route, 200, list(zip(times, range(len(times)))))]
               for app, route in SERVICES.items()}
    scrapes["shop-stock"].append(business(SERVICES["shop-stock"], 503, [(1125, 1), (1140, 1)]))
    scrape_transport(monkeypatch, capsys, scrapes)
    sample = arm.health(1000, 1120)
    assert sample["shop-stock"]["errors_5xx"] == 1
    assert not arm.healthy_sample(sample)


@pytest.mark.parametrize("samples,errors", [
    ([(990, 1), (1140, 2)], 1), ([(990, 1)], 0), ([(1140, 1)], 1),
])
def test_compound_uses_available_counter_samples(monkeypatch, capsys, samples, errors):
    times = list(range(990, 1141, 15))
    scrapes = {app: [("up", "", "", [(t, 1) for t in times]),
                     business(route, 200, list(zip(times, range(len(times)))))]
               for app, route in SERVICES.items()}
    scrapes["shop-stock"].append(business(SERVICES["shop-stock"], 503, samples))
    scrape_transport(monkeypatch, capsys, scrapes)
    sample = arm.health(1000, 1120)
    assert sample["shop-stock"]["errors_5xx"] == errors
    assert arm.healthy_sample(sample) is (errors == 0)


@pytest.mark.parametrize("condition", [
    "clean", "probe-only", "new-5xx", "historical-5xx", "scrape-gap", "scrape-failed", "counter-gap",
])
def test_compound_requires_business_traffic_and_zero_new_5xx_in_scrape_samples(monkeypatch, capsys, condition):
    times = list(range(985, 1121, 15))
    scrapes = {}
    for app, route in SERVICES.items():
        clean = app == "shop-order"
        up = [(t, int(clean or condition != "scrape-failed" or t != 1060))
              for t in times if clean or condition != "scrape-gap" or t != 1060]
        count = [(t, i if clean or condition != "probe-only" else 50)
                 for i, t in enumerate(times) if clean or condition not in ("scrape-gap", "scrape-failed", "counter-gap")
                 or t != 1060]
        scrapes[app] = [("up", "", "", up), business(route, 200, count)]
        for infrastructure in ("/actuator/health/readiness", "/actuator/health/liveness",
                               "/actuator/health", "/actuator/prometheus", "UNKNOWN"):
            scrapes[app].append(business(infrastructure, 200, list(zip(times, range(len(times))))))
        # Even a positive counter for a failed health probe is outside the business routes.
        scrapes[app].append(business("/actuator/health/readiness", 503, [(t, 1) for t in times if t >= 1060]))
        if not clean and condition in ("new-5xx", "historical-5xx"):
            scrapes[app].append(business(route, 503, [
                (t, 1) for t in times if condition == "historical-5xx" or t >= 1060]))

    scrape_transport(monkeypatch, capsys, scrapes)
    sample = arm.health(1000, 1120)
    assert arm.healthy_sample(sample) is (condition in ("clean", "historical-5xx", "counter-gap"))
    if condition == "probe-only":
        assert sample["shop-stock"]["requests"] == 0
    if condition == "new-5xx":
        assert sample["shop-stock"]["errors_5xx"] == 1


@pytest.mark.parametrize("verification", ["skipped", "failed", "passed"])
def test_compound_cli_and_file_report_the_same_independent_recovery(tmp_path, monkeypatch, capsys, verification, compound_images_file):
    out = tmp_path / "run"
    argv = ["liveprobe_arm", "--scenario", "C1", "--out", str(out), "--images", str(compound_images_file)]
    if verification != "skipped":
        argv += ["--operator-rounds", "1"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    engine = {"incident_id": 42, "driver_state": "final", "settled": True,
              "outcome": {"kind": "recovered_after_approval", "verified": True, "approval_requested": True}}
    driver = SimpleNamespace(check_revision=lambda: None, reserve=lambda *_: "owner", release=lambda: None,
                             request=lambda *_: {"settled": True}, close=lambda: None)
    monkeypatch.setattr(arm, "CompoundDriver", lambda **_: driver)

    def setup_fixture(_scenario, _marks, *, runner, writes, objects):
        writes.first_created_at = "2026-12-02T00:00:00Z"

    monkeypatch.setattr(arm, "setup", setup_fixture)
    for name in ("inject", "collect", "cleanup", "_require_absent"):
        monkeypatch.setattr(arm, name, lambda *a, **kw: None)
    monkeypatch.setattr(arm, "fault_state", lambda _: {"fault_in_place": True})
    monkeypatch.setattr(arm, "run_engine", lambda *a, **kw: engine)
    monkeypatch.setattr(arm, "_api", lambda path: {"plans": PLANS} if path.endswith("/plans") else {"incident": {}})
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(arm, "time", SimpleNamespace(time=lambda: clock.now,
                                                    sleep=lambda seconds: setattr(clock, "now", clock.now + seconds)))
    monkeypatch.setattr(arm, "stamp", lambda: str(clock.now))
    checks = []

    def health(since, until):
        checks.append((since, until))
        return {app: {"requests": 2, "errors_5xx": int(verification == "failed" and len(checks) == 2)}
                for app in SERVICES}

    monkeypatch.setattr(arm, "health", health)
    arm.main()
    stdout = json.loads(capsys.readouterr().out)
    report = json.loads((out / "liveprobe.json").read_text())
    assert report["engine"]["outcome"]["verified"] is True
    assert stdout["outcome"] == report["outcome"] == {
        "kind": "recovered_after_approval", "verified": verification == "passed", "approval_requested": True}
    if verification == "skipped":
        assert checks == [] and "rounds" not in report
    else:
        assert checks == [(1060, 1180), (1180, 1300)]
        assert report["rounds"][0]["outcome"] == report["outcome"]
