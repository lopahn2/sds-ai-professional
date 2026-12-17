"""Reproduce d-case symptoms locally with prebuilt Shopfront images."""

import argparse
from contextlib import ExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import re
import time
from urllib.request import Request, urlopen
from uuid import uuid4

from . import case_d_fixtures as f, infra as I
from .artifacts import publish_json, write_json, write_log
from .scenarios import DB_PROPS


@dataclass
class LocalApp(I.App):
    image: str = ""
    java_options: str = ""

    def start(self):
        I.docker("run", "--pull=never", "-d", "--name", self.name, "--network", I.NET,
                 "--network-alias", self.alias, "--hostname", self.hostname, "--cpus", self.cpus,
                 "-m", self.memory, "-e", f"JAVA_TOOL_OPTIONS={self.java_options}", "-p", "127.0.0.1::8080",
                 self.image, f"--spring.profiles.active={self.profile}",
                 *(f"--{key}={value}" for key, value in self.props.items()))


def _wait(probe, explanation, attempts=60):
    for _ in range(attempts):
        if probe():
            return
        time.sleep(1)
    raise RuntimeError(explanation)


def _switch_writer(old, promoted):
    old.psql("alter system set default_transaction_read_only = on")
    old.psql("select pg_reload_conf()")
    _wait(lambda: old.psql("show default_transaction_read_only").strip() == "on", "writer stayed writable")
    lsn = old.psql("select pg_current_wal_lsn()").strip()
    if not re.fullmatch(r"[0-9A-Fa-f]+/[0-9A-Fa-f]+", lsn):
        raise RuntimeError("invalid local writer WAL position")
    _wait(lambda: promoted.psql(f"select pg_last_wal_replay_lsn() >= '{lsn}'::pg_lsn").strip() == "t",
          "replica did not catch up")
    if promoted.psql("select pg_promote(true, 60)").strip() != "t":
        raise RuntimeError("replica promotion failed")


def _local_reproduction(scenario, images, out, observe):
    prefix = f"lpcb-{scenario.lower()}-{uuid4().hex[:8]}"
    I.use_network(prefix)
    for image in {*images.values(), I.PG, *([I.PROXY_IMAGE] if scenario == "C2d" else [])}:
        I.docker("image", "inspect", image)
    out.mkdir(parents=True, exist_ok=False)
    db = I.Postgres(f"{prefix}-db0", f.WRITER if scenario == "C2d" else "shop-db")
    defaults = {**DB_PROPS, "spring.datasource.url": "jdbc:postgresql://shop-db:5432/shop",
                "shopfront.stock.partner-ledger": "false", "shopfront.stock.scoring-rounds": "2000"}
    mix = [(5.0, "web", f.k8s.WEB)]
    stock = LocalApp(f"{prefix}-stock", "shop-stock", "shop-stock", "stock", defaults, image=images["shop-stock"])
    order = LocalApp(f"{prefix}-order", "shop-order", "shop-order", "order",
                     {"shopfront.order.stock.url": "http://shop-stock:8080"}, memory="384m", image=images["shop-order"])
    containers = [db.name, stock.name, order.name]
    record, load = {"scenario": scenario, "started": I.stamp()}, None
    try:
        I.network()
        db.start()
        db.bootstrap()
        if scenario == "C1d":
            db.psql(f.RESERVATION_SCHEMA, db="shop", user=f.DB_APP_ROLE)
            stock.props.update({"spring.datasource.hikari.maximum-pool-size": f.POOL_BASE,
                                "spring.datasource.hikari.minimum-idle": "1"})
            mix = f.LOAD_PLANS["C1d"][0][1]
        elif scenario == "C2d":
            db.psql(f"create database {f.WRITE_DB} template shop owner {f.DB_APP_ROLE}")
            db.allow_replication()
            for ordinal in (1, 2):
                standby = I.Standby(f"{prefix}-db{ordinal}", f"{f.DB_SET}-{ordinal}",
                                    primary=f.WRITER, hba_clients="liveprobe_diag")
                containers.append(standby.name)
                standby.start()
            proxy = I.ServiceProxy(f"{prefix}-svc", f.WRITE_SERVICE, [f.WRITER])
            _wait(lambda: db.psql("select count(*) from pg_stat_replication where state='streaming'").strip() == "2",
                  "local replicas are not streaming")
            stock.props.update({"spring.datasource.url": f"jdbc:postgresql://{f.WRITE_SERVICE}:5432/{f.WRITE_DB}",
                                "spring.datasource.hikari.max-lifetime": "30000"})
        else:
            stock.java_options = "-Xms160m -Xmx256m -XX:+AlwaysPreTouch"
            stock.props["shopfront.stock.scoring-rounds"] = "350000"
        for app in (stock, order):
            app.start()
            app.wait_ready()
        with urlopen(Request(order.url("/api/orders?sku=SKU-0011&channel=web"), method="POST"), timeout=15) as response:
            if response.status != 201:
                raise RuntimeError("local baseline did not confirm an order")
        if scenario == "C1d":
            stock.redeploy({**stock.props, "spring.datasource.hikari.maximum-pool-size": f.POOL_NARROW})
            stock.wait_ready()
        elif scenario == "C2d":
            _switch_writer(db, standby)
            record["write_endpoints"] = proxy.endpoints()
            record["promoted"] = standby.psql("select pg_is_in_recovery()").strip() == "f"
        else:
            stock.memory = f.MEMORY_DEFAULT.replace("Mi", "m")
            stock.redeploy()
            order.props["shopfront.order.stock.read-timeout-ms"] = f.SHORT_TIMEOUT
            order.redeploy()
            order.wait_ready()
        start = time.time()
        load = I.Load(order, mix, out / "load.csv", timeout=5)
        load.start()
        time.sleep(observe)
        load.stop()
        record["traffic"] = load.window(start)
        if scenario == "C1d":
            record["reflected"] = stock.metric("hikaricp_connections_max") == int(f.POOL_NARROW)
        elif scenario == "C2d":
            record["reflected"] = record["promoted"] and record["write_endpoints"] == [f.WRITER]
        else:
            record["reflected"] = I.docker("inspect", "-f", "{{.State.OOMKilled}}", stock.name).strip() == "true"
        if not record["reflected"] or not record["traffic"]["failed"]:
            raise RuntimeError("local run did not reproduce the expected symptom")
        return record
    finally:
        try:
            if load and not load.stop_flag.is_set():
                load.stop()
            for name in containers:
                write_log(out / f"{name.removeprefix(prefix + '-')}.log", I.all_logs(name))
            write_json(out / "reproduction.json", record)
        finally:
            I.cleanup(prefix + "-")


def _copy_reproduction(series_dir, out):
    from evaluation.harness.fence import host_fence
    from . import copytest, fair_run
    from .columns import REPRODUCTION_DIR, confirmed_cleanup, read, reproduction_attempts, reproduction_binding
    from .copy_namespace import COPY_NAMESPACE, COPY_SYSTEM
    from .fixture_runtime import active_fixture
    from .preflight import digest
    from .scenario_registry import load_registry
    from .series import wait_gap

    with host_fence(), fair_run.termination_signals() as begin_cleanup:
        spec = read(series_dir / "source-spec.json")
        state = read(series_dir / "series.json")
        entry = state["columns"]["C1"]
        if (out.resolve() != (series_dir / REPRODUCTION_DIR).resolve()
                or state.get("blocked") or state["spec_hash"] != digest(spec)
                or entry["completed"] != list(copytest.STEPS[:5]) or entry.get("revision", 1) != 1):
            raise ValueError("expected the active frozen C1 column and its revision-2 reproduction directory")
        case = load_registry(["evaluation.compound.cases_d"])["C1d"]
        binding = reproduction_binding(series_dir, state, spec)
        product = copytest.Product(copytest.k)
        pin = product.cli("corpus-epoch", "status")
        if (pin.get("matches") is not True or pin.get("epoch_id") != entry["epoch"]
                or pin.get("manifest_hash") != binding["manifest_hash"]
                or copytest.freeze_inputs(spec, copytest.k, product) != read(series_dir / "freeze.json")["inputs"]):
            raise ValueError("replacement reproduction live inputs differ from freeze")
        ctx = copytest.build_context(case, spec["seed"], time.time, time.sleep, fixture_images=spec["fixture_images"])
        ctx.safety_stop = lambda: (series_dir / "SAFETY_STOP").exists()
        labels = json.loads(ctx.kube("get", "namespace", COPY_NAMESPACE, "-o", "json"))["metadata"]["labels"]
        if labels.get("app.kubernetes.io/part-of") != COPY_SYSTEM:
            raise RuntimeError("copy namespace isolation is missing")
        wait_gap(confirmed_cleanup(series_dir, state))
        ctx.check_stop()
        fair_run.absence(case, COPY_NAMESPACE)
        number = len(reproduction_attempts(series_dir)) + 1
        out = out / f"attempt-{number}"
        journal = out / "fault-journal.json"
        record = {**binding, "attempt": number, "run_id": ctx.run_id, "settled": False, "reproduced": False}
        if out.exists():
            raise ValueError("reproduction attempt already exists")
        token = active_fixture.set(ctx)
        try:
            with ExitStack() as guard:
                try:
                    out.mkdir(mode=0o700, parents=True, exist_ok=False)
                    publish_json(journal, record)
                    guard.enter_context(copytest.live_node_log_guard(out))
                    record["observation"] = fair_run._fault(ctx, spec.get("observe_seconds", 300))
                    record["reproduced"] = record["observation"]["symptoms"]["reproduced"]
                finally:
                    begin_cleanup()
                    if out.is_dir():
                        writers = (ctx.baseline, ctx.writes)
                        before_write = (not ctx.fixture_created
                                        and all(w.settled and not w.created for w in writers))
                        if before_write:
                            # A signal can land between mkdir and the journal's first publication.
                            publish_json(journal, record)
                            fair_run.absence(case, COPY_NAMESPACE)
                            record["cleanup_evidence"] = "absence_confirmed_before_fixture_write"
                        else:
                            fair_run._clean_fixture(ctx)
                        record.update(cleaned_at=time.time(), settled=True)
                        publish_json(out / "reproduction.json", record)
                        journal.unlink()
        finally:
            active_fixture.reset(token)
        return record


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("C1d", "C2d", "C3d"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--local-images", type=Path)
    mode.add_argument("--copy-series", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--observe", type=int, default=60)
    args = parser.parse_args(argv)
    if args.copy_series:
        if args.scenario != "C1d":
            parser.error("copy reproduction is available for the replaced C1d")
        result = _copy_reproduction(args.copy_series, args.out)
        print(json.dumps({field: result[field] for field in ("scenario", "revision", "reproduced", "settled")}))
        return
    images = json.loads(args.local_images.read_text())
    f._apps("dev", images)
    if args.observe <= 0:
        parser.error("--observe must be positive")
    print(json.dumps(_local_reproduction(args.scenario, images, args.out, args.observe)))
