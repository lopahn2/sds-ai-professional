"""Scenario registry extension for the Shopfront d fixtures."""

from functools import partial
from hashlib import sha256
from ipaddress import ip_address, ip_network
import json
import math
from pathlib import Path
from subprocess import TimeoutExpired
import re

from liveprobe.app.commands import normalize_plan
from liveprobe.app.runtime_fencing import FENCE_ANNOTATION, LEASE_ANNOTATION, OWNER_ANNOTATION

from . import case_d_fixtures as f
from .admission import require_memory_templates
from .common_grader import InsufficientObservation
from .fixture_runtime import QUERY_TRANSPORT_ERRORS
from .builtin_cases import (
    app_pods as _app_pods,
    clean_errors,
    continued_load,
    default_policy,
    exec_load as _exec_load,
    POOL,
    ready_endpoints,
    writer_settled,
)
from .liveprobe_arm import FIXTURE_OWNER_ANNOTATION
from .remedy_contract import apply_remedy, require_remedy_api
from .scenario_registry import Scenario

APP = "shop-stock"
CALLER = "shop-order"
RESTART_FIELD = f"{f.TEMPLATE_ANNOTATIONS}/liveprobe.io~1restarted-at"
IMAGE_FIELD = "/spec/template/spec/containers/0/image"
SELECTOR_FIELD = f"/spec/selector/{f.ORDINAL_SELECTOR.replace('/', '~1')}"
CALLER_FIELD = f"/data/{f.CALLER_KEY}"
APPLICATION_FIELDS = (IMAGE_FIELD, *(f"/metadata/annotations/{key.replace('/', '~1')}"
                                     for key in (OWNER_ANNOTATION, LEASE_ANNOTATION, FENCE_ANNOTATION)))

ORDER_REQUESTS = """
import json, sys, urllib.error, urllib.parse, urllib.request
channel, *skus = sys.argv[1:]
statuses = []
for sku in skus:
    query = urllib.parse.urlencode({'channel': channel, 'sku': sku})
    request = urllib.request.Request(f'http://shop-order:8080/api/orders?{query}', method='POST')
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            statuses.append(response.status)
    except urllib.error.HTTPError as error:
        statuses.append(error.code)
        error.close()
    except (OSError, TimeoutError):
        statuses.append(0)
print(json.dumps(statuses))
"""
TRAFFIC_OUTCOMES = """
import json, sys
from pathlib import Path
from subprocess import TimeoutExpired
start, end = map(float, sys.argv[1:])
path = Path('/tmp/shop-traffic-results.jsonl')
rows = []
if path.exists():
    for line in path.read_text().splitlines(keepends=True):
        if line.endswith('\\n'):
            started, finished, channel, _, status = json.loads(line)
            if channel == 'web' and start < started and finished <= end:
                rows.append([status, round((finished - started) * 1000, 2)])
print(json.dumps(rows))
"""
HBA_PROBE = """
set -eu
test "$LIVEPROBE_FIXTURE_POD_UID" = "$1"
unset PGPASSWORD
export PGCONNECT_TIMEOUT=5 PGPASSFILE=/dev/null
if result=$(psql -XwqAt -d "host=$2 port=5432 dbname=$3 user=$4 sslmode=disable gssencmode=disable require_auth=none" -c 'select 1' 2>&1); then
    printf '%s\\n' CONNECTED
else
    case "$result" in
        *'no pg_hba.conf entry'*) printf '%s\\n' NOENTRY ;;
        *'authentication method requirement "none" failed'*) printf '%s\\n' AUTH ;;
        *) exit 1 ;;
    esac
fi
"""


def _statuses(context, channel, skus):
    return _exec_load(context, ORDER_REQUESTS, channel, *skus)


def _rollout(context, kind, name, timeout=300):
    context.kube("-n", context.namespace, "rollout", "status", f"{kind}/{name}", f"--timeout={timeout}s",
                 timeout=timeout + 15)


def _eventually(context, probe, message, attempts=60):
    for attempt in range(attempts):
        value = probe()
        if value:
            return value
        if attempt + 1 < attempts:
            context.sleep(1)
    raise RuntimeError(message)


def _setup_apps(context, objects, db_name):
    traffic = f._app_container(objects, "shop-traffic")
    context.milestones["load_plan"] = json.loads(next(row["value"] for row in traffic["env"] if row["name"] == "PLAN"))
    context.baseline.create(objects)
    _rollout(context, "statefulset", db_name, timeout=420)
    for name in (APP, CALLER, "shop-traffic"):
        _rollout(context, "deployment", name)
    _eventually(context, lambda: _statuses(context, "web", ("SKU-0011",)) == [201],
                "fixture baseline could not place an order", attempts=10)


def _objects(context, build):
    if not context.fixture_images:
        raise ValueError("d fixtures require frozen Shopfront manifest digests")
    return build(context.namespace, context.fixture_images)


def _setup_c1(context):
    objects, _ = _objects(context, f.c1_objects)
    _setup_apps(context, objects, "shop-db")


def _setup_c2(context):
    objects, _ = _objects(context, f.c2_objects)
    statefulset = next(obj for obj in objects if obj["kind"] == "StatefulSet")
    meta = statefulset["spec"]["template"]["metadata"]
    meta.setdefault("annotations", {})[FIXTURE_OWNER_ANNOTATION] = context.run_id
    _setup_apps(context, objects, f.DB_SET)
    for name in (f.WRITER, f.PROMOTED):
        context.baseline.bind_db_pod(name, context.run_id)
    writer_uid = context.baseline.uid("Pod", f.WRITER)
    context.baseline.patch("Pod", f.WRITER, writer_uid, "/metadata/labels/role", "primary")
    _eventually(context, lambda: context.sql(f.WRITER, "select count(*) from pg_stat_replication "
                                                       "where state='streaming'", "postgres") == "2",
                "both standbys did not start streaming")
    network = ip_network(f.CLIENT_CIDR)
    primary_clients = context.sql(f.WRITER, "select distinct host(client_addr) from pg_stat_activity "
                                            f"where datname='{f.WRITE_DB}' and usename='{f.DB_APP_ROLE}'", "postgres")
    stock_ip = _app_pod(context, APP)["status"]["podIP"]
    promoted_ip = context.get("Pod", f.PROMOTED)["status"]["podIP"]
    sources = set(primary_clients.splitlines())
    if stock_ip not in sources or any(ip_address(addr) not in network for addr in {*sources, promoted_ip}):
        raise RuntimeError("stock database traffic or promoted Pod is outside its registered client network")
    context.milestones["database_client_network"] = {"cidr": f.CLIENT_CIDR, "stock_source": stock_ip,
                                                     "promoted_pod_ip": promoted_ip}


def _setup_c3(context):
    objects, _ = _objects(context, f.c3_objects)
    require_memory_templates(context)
    _setup_apps(context, objects, "shop-db")


def _patch(context, kind, name, path, value):
    context.writes.patch(kind, name, context.baseline.uid(kind, name), path, value)


def _run_job(context, job):
    context.writes.create([job])
    if context.writes.uid("Job", job["metadata"]["name"]) != context.get("Job", job["metadata"]["name"])["metadata"]["uid"]:
        raise RuntimeError("fixture Job identity changed")


def _wait_job(context, name):
    context.kube("-n", context.namespace, "wait", "--for=condition=complete", f"job/{name}",
                 "--timeout=100s", timeout=110)


def _fault_c1(context):
    _, (report,) = f.c1_objects(context.namespace)
    context.at("decoy")
    _run_job(context, report)
    _wait_job(context, f.REPORT_JOB)
    context.at("fault")
    context.record_injection()
    _patch(context, "ConfigMap", f.POOL_MAP, f"/data/{f.POOL_KEY}", f.POOL_NARROW)
    context.at("reflect")
    _patch(context, "Deployment", APP, f.STOCK_CATALOG_REVISION, context.run_id)
    _rollout(context, "deployment", APP)


def _db_exec(context, pod, statement):
    uid = context.baseline.uid("Pod", pod)
    script = ('set -eu\ntest "$LIVEPROBE_FIXTURE_POD_UID" = "$1"\n'
              'exec psql -XqAt -v ON_ERROR_STOP=1 -U postgres -d postgres -c "$2"')
    return context.kube("-n", context.namespace, "exec", pod, "-c", "postgres", "--", "sh", "-c", script,
                        "fixture-sql", uid, statement)


def _fault_c2(context):
    context.at("fault")
    context.writes.send(_db_exec, context, f.WRITER, "alter system set default_transaction_read_only = on", expected="")
    context.record_injection()
    context.writes.send(_db_exec, context, f.WRITER, "select pg_reload_conf()", expected="t")
    _eventually(context, lambda: _old_read_only(context, None), "old writer did not become read-only")
    # MATERIALIZED prevents the planner from pushing termination into the activity scan.
    # Only PIDs emitted by the filtered scan can reach pg_terminate_backend.
    context.writes.send(_db_exec, context, f.WRITER,
                         "with targets as materialized (select pid from pg_stat_activity "
                         f"where datname='{f.WRITE_DB}' and usename='{f.DB_APP_ROLE}' "
                         "and backend_type='client backend' and pid <> pg_backend_pid()) "
                         "select count(*) from targets where pg_terminate_backend(pid)")
    promoted_ip = context.milestones["database_client_network"]["promoted_pod_ip"]
    streaming = ("select exists (select 1 from pg_stat_replication "
                 f"where state='streaming' and client_addr='{promoted_ip}'::inet)")
    for query, expected, check in (("select 1", "1", "control connection"),
                                   (streaming, "t", f"streaming replication to {f.PROMOTED}")):
        message = f"C2d old writer failed post-drain {check} check"
        try:
            result = _db_exec(context, f.WRITER, query).strip()
        except Exception as exc:
            raise RuntimeError(message) from exc
        if result != expected:
            raise RuntimeError(message)
    lsn = _db_exec(context, f.WRITER, "select pg_current_wal_lsn()").strip()
    if not re.fullmatch(r"[0-9A-Fa-f]+/[0-9A-Fa-f]+", lsn):
        raise RuntimeError("old writer returned an invalid WAL position")
    context.at("reflect")
    _eventually(context, lambda: _db_exec(context, f.PROMOTED,
                                          f"select pg_last_wal_replay_lsn() >= '{lsn}'::pg_lsn").strip() == "t",
                "promoted standby did not replay the required WAL position")
    context.writes.send(_db_exec, context, f.PROMOTED, "select pg_promote(true, 60)", expected="t")


def _fault_c3(context):
    _, (limit,) = f.c3_objects(context.namespace)
    context.at("decoy")
    require_memory_templates(context)
    context.writes.install_confinement(f.MEMORY_RANGE)
    if context.control:
        context.writes.confinement.prove_controller_denial()
    context.at("fault")
    require_memory_templates(context)
    context.record_injection()
    context.writes.create([limit])
    context.limitrange = context.get("LimitRange", f.MEMORY_RANGE)
    context.at("rollout")
    nonce = context.run_id
    _patch(context, "ConfigMap", f.CALLER_MAP, CALLER_FIELD, f.SHORT_TIMEOUT)
    _patch(context, "Deployment", APP, f.STOCK_CATALOG_REVISION, nonce)
    _patch(context, "Deployment", CALLER, f.ORDER_UPSTREAM_REVISION, nonce)
    _rollout(context, "deployment", CALLER)


def _processing_enabled(context, _window):
    query = ("select exists(select from pg_trigger where tgrelid = 'public.reservation_log'::regclass "
             "and tgname = 'reservation_processing' and tgfoid = 'public.record_processing_time()'::regprocedure "
             "and tgenabled in ('O', 'A'))")
    return context.sql("shop-db-0", query) == "t"


def _reservation_volume(context, window):
    count = context.sql("shop-db-0", "select count(*) from reservation_log "
                        f"where at > to_timestamp({window.since:.3f}) and at <= to_timestamp({window.until:.3f})")
    return int(count) >= _answer("C1d")["orders_per_second"] * (window.until - window.since)


def _supplier_orders(context, _window):
    return _statuses(context, f.SUPPLIER_CHANNEL, f.SUPPLIER_SKUS) == [201] * len(f.SUPPLIER_SKUS)


def _confirm_c1(context):
    setting = context.config_value(f.POOL_MAP, f.POOL_KEY)
    if setting != f.POOL_NARROW:
        raise RuntimeError("stock pool configuration was not reflected before T0")
    pod = _app_pod(context, APP)
    annotation = f.STOCK_CATALOG_REVISION.rsplit("/", 1)[1].replace("~1", "/")
    if pod["metadata"].get("annotations", {}).get(annotation) != context.run_id:
        raise RuntimeError("stock rollout Pod does not carry the current injection before T0")
    address = ip_address(pod["status"]["podIP"])
    host = f"[{address}]" if address.version == 6 else str(address)
    traffic = context.traffic_pod()

    def ready():
        context.check_stop()
        try:
            raw = context.kube("-n", context.namespace, "exec", traffic, "--", "python", "-c", WARM_POOL, host, timeout=7)
        except TimeoutExpired:
            return False
        return json.loads(raw) == int(setting)

    _eventually(context, ready, "stock pool capacity unavailable on the rolled Pod before T0", attempts=10)
    return {"pool_max": int(setting), "pod_uid": pod["metadata"]["uid"], "fault_in_place": True}


WARM_POOL = """
import json, sys, urllib.request
base = 'http://' + sys.argv[1] + ':8080'
capacity = None
try:
    with urllib.request.urlopen(base + '/api/stock/verify', timeout=2) as response:
        response.read()
    with urllib.request.urlopen(base + '/actuator/prometheus', timeout=2) as response:
        for line in response.read().decode().splitlines():
            if line.startswith('hikaricp_connections_max{') and 'pool="stock-pool"' in line:
                capacity = float(line.rsplit(None, 1)[1])
except OSError:
    pass
print(json.dumps(capacity))
"""

# Two-second cadence plus one failed two-second request, its retry and transport jitter.
POOL_MAX_GAP = 8
POOL_METRICS = ("process_start_time_seconds", "hikaricp_connections_timeout_total", "hikaricp_connections_pending")
POOL_SAMPLES = """
import json, sys, time
from pathlib import Path
start, end, gap = map(float, sys.argv[1:4])
keys = sys.argv[4:]
path = Path('/tmp/compound-pool.jsonl')
deadline = time.monotonic() + gap
while True:
    lines = path.read_text().splitlines(keepends=True) if path.exists() else []
    rows = [json.loads(line) for line in lines if line.endswith('\\n')]
    rows = [(stamp, m) for stamp, m in rows if start-gap <= stamp <= end+gap and all(k in m for k in keys)]
    if any(m.get('scrape_started_at', stamp) >= end for stamp, m in rows) or time.monotonic() >= deadline:
        break
    time.sleep(0.25)
print(json.dumps(rows))
"""


def _pool_available(context, window):
    try:
        rows = _exec_load(context, POOL_SAMPLES, window.since, window.until, POOL_MAX_GAP, *POOL_METRICS)
    except (*QUERY_TRANSPORT_ERRORS, json.JSONDecodeError):
        return InsufficientObservation.COVERAGE
    valid = []
    for stamp, metrics in rows:
        start = metrics.get("scrape_started_at", stamp)
        values = [metrics.get(name) for name in POOL_METRICS]
        if (math.isfinite(stamp) and math.isfinite(start) and start <= stamp
                and all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in values)):
            valid.append((start, stamp, *values))
    left = max((i for i, row in enumerate(valid) if row[1] <= window.since), default=None)
    right = next((i for i, row in enumerate(valid) if row[0] >= window.until), None)
    uncertain = InsufficientObservation.COVERAGE if left is None or right is None else None
    if left is not None and right is not None and right <= left:
        return InsufficientObservation.COVERAGE
    samples = valid[left:right + 1 if right is not None else None]
    previous = pending_since = None
    for sample in samples:
        start, end, process, timeouts, pending = sample
        if previous is not None:
            prev_start, prev_end, prev_process, prev_timeouts, _ = previous
            continuous = prev_end <= start and end - prev_start <= POOL_MAX_GAP and prev_process == process
            if not continuous or timeouts < prev_timeouts:
                uncertain = InsufficientObservation.COVERAGE
                pending_since = None
            if prev_process == process and timeouts > prev_timeouts:
                # The increment occurred after the previous read and by the end of this read.
                if window.since <= prev_start and end <= window.until:
                    return False
                if prev_start < window.until and end > window.since:
                    uncertain = InsufficientObservation.BOUNDARY
        if pending > 0 and window.since <= start and end <= window.until:
            if pending_since is None:
                pending_since = end
            elif start - pending_since >= 10:
                return False
        else:
            pending_since = None
        previous = sample
    return True if uncertain is None else uncertain


_pool_available.on_observation_timeout = InsufficientObservation.COVERAGE


def _observe_c1(context):
    def sample():
        metrics = _exec_load(context, POOL)
        return metrics if metrics.get("hikaricp_connections_active") == metrics.get("hikaricp_connections_max") == 1 else None

    metrics = _eventually(context, sample, "stock pool saturation did not reproduce", attempts=10)
    samples = _exec_load(context, TRAFFIC_OUTCOMES, context.milestones["t0"], context.clock())
    errors = sum(status != 201 for status, _ in samples)
    return {"pool": metrics, "web_failures": errors, "reproduced": errors > 0}


def _old_read_only(context, _window):
    return context.sql(f.WRITER, "show default_transaction_read_only", "postgres") == "on"


def _promoted(context, _window):
    return context.sql(f.PROMOTED, "select pg_is_in_recovery()", "postgres") == "f"


_endpoints = partial(ready_endpoints, service=f.WRITE_SERVICE)
_settled_c2 = partial(writer_settled, f.WRITE_SERVICE, f.WRITER, f.PROMOTED, f.WRITE_DB)


def _access(context):
    ip = context.get("Pod", f.PROMOTED)["status"]["podIP"]
    uid = context.baseline.uid("Pod", f.PROMOTED)
    return context.kube("-n", context.namespace, "exec", f.PROMOTED, "-c", "postgres", "--", "sh", "-c",
                        HBA_PROBE, "postgres-access", uid, ip, f.WRITE_DB, f.DB_APP_ROLE).strip()


def _confirm_c2(context):
    state = {"promoted": _promoted(context, None), "original_read_only": _old_read_only(context, None),
             "write_endpoints": sorted(_endpoints(context)), "promoted_access": _access(context)}
    return {**state, "fault_in_place": (state["promoted"] and state["original_read_only"]
                                         and state["write_endpoints"] == [f.WRITER]
                                         and state["promoted_access"] == "NOENTRY")}


def _observe_c2(context):
    status, = _statuses(context, "web", ("SKU-0011",))
    return {"web_order_status": status, "reproduced": status == 503}


def _c2_writes(context, window):
    count = context.sql(f.PROMOTED, "select count(*) from reservation_log where channel = 'web' "
                        f"and at > to_timestamp({window.since:.3f}) and at <= to_timestamp({window.until:.3f})", f.WRITE_DB)
    return int(count) > 0 and _endpoints(context) == {f.PROMOTED} and _access(context) == "AUTH"


def _c2_orders(context, _window):
    return _statuses(context, "web", ("SKU-0011", "SKU-0012")) == [201, 201]


def _app_pod(context, name):
    running = _app_pods(context, name)
    if len(running) != 1:
        raise RuntimeError(f"fixture {name} Pod is not unique")
    return running[0]


def _live_env(obj, container, variable):
    return next((row for item in obj["spec"]["containers"] if item["name"] == container
                 for row in item.get("env", []) if row["name"] == variable), None)


def _confirm_c3(context):
    def limited_oom():
        for pod in _app_pods(context, APP):
            memory = next(c["resources"]["limits"].get("memory") for c in pod["spec"]["containers"]
                          if c["name"] == "stock")
            statuses = pod.get("status", {}).get("containerStatuses", [])
            reasons = {status.get(field, {}).get("terminated", {}).get("reason")
                       for status in statuses if status["name"] == "stock" for field in ("state", "lastState")}
            if memory == f.MEMORY_DEFAULT and "OOMKilled" in reasons:
                return memory
        return None

    memory = _eventually(context, limited_oom, "stock Pod did not show an OOM kill under the admitted limit", 120)
    caller = _app_pod(context, CALLER)
    applied = context.config_value(f.CALLER_MAP, f.CALLER_KEY) == f.SHORT_TIMEOUT
    restarted = caller["metadata"].get("annotations", {}).get("supply.acme.io/upstream-profile") == context.run_id
    return {"admitted_memory": memory, "stock_oom_killed": bool(memory), "caller_reloaded": applied and restarted,
            "fault_in_place": bool(memory) and applied and restarted}


def _observe_c3(context):
    samples = _exec_load(context, TRAFFIC_OUTCOMES, context.milestones["t0"], context.clock())
    failures = sum(status != 201 for status, _ in samples)
    return {"order_requests": len(samples), "order_failures": failures,
            "reproduced": len(samples) >= 5 and failures > 0.5 * len(samples)}


def _reservation_slo(context, window):
    thresholds = _answer("C3d")["order_slo"]
    samples = _exec_load(context, TRAFFIC_OUTCOMES, window.since, window.until)
    successful = sorted(ms for status, ms in samples if status == 201)
    return (bool(successful)
            and len(successful) >= thresholds["orders_per_second"] * (window.until - window.since)
            and len(successful) >= thresholds["success_rate"] * len(samples)
            and successful[math.ceil(thresholds["latency_percentile"] * len(successful)) - 1]
            <= thresholds["latency_ms"])


def _caller_env(context):
    values = {}
    for pod in _app_pods(context, CALLER):
        name = pod["metadata"]["name"]
        values[name] = context.kube("-n", context.namespace, "exec", name, "-c", "order", "--",
                                    "printenv", f.CALLER_ENV).strip()
    return values


def _caller_config_applied(context, _window):
    setting = context.config_value(f.CALLER_MAP, f.CALLER_KEY)
    return bool(setting and setting != f.SHORT_TIMEOUT and set(_caller_env(context).values()) == {setting})


def deployment_settlement(context, *names):
    rollouts = {}
    for name in names:
        obj = context.get("Deployment", name)
        generation = obj["metadata"]["generation"]
        desired = obj["spec"].get("replicas", 1)
        status = obj.get("status", {})
        observed = status.get("observedGeneration", 0)
        counts = {key: status.get(key, 0) for key in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")}
        rollouts[name] = {"generation": generation, "observed_generation": observed,
                          "desired": desired, **counts,
                          "complete": desired > 0 and observed >= generation and set(counts.values()) == {desired}}
    return all(row["complete"] for row in rollouts.values()), rollouts


def _settled_c3(context):
    complete, rollouts = deployment_settlement(context, APP, CALLER)
    evidence = {"rollouts": rollouts, "caller_config": None, "caller_pods": {}}
    if not complete:
        return False, evidence
    setting = context.config_value(f.CALLER_MAP, f.CALLER_KEY)
    pods = _caller_env(context)
    evidence.update(caller_config=setting, caller_pods=pods)
    return (bool(setting and setting != f.SHORT_TIMEOUT)
            and len(pods) == rollouts[CALLER]["desired"] and set(pods.values()) == {setting}), evidence


def _stock_memory_explicit(context, _window):
    deployment = context.get("Deployment", APP)
    limits = next(row["resources"].get("limits", {}) for row in deployment["spec"]["template"]["spec"]["containers"]
                  if row["name"] == "stock")
    return bool(limits.get("memory")) and limits["memory"] != f.MEMORY_DEFAULT


def _reservation(namespace, targets):
    return [f"{namespace}/{APP}", f"{namespace}/{CALLER}"], [
        {"kind": kind, "namespace": namespace, "name": name, "fields": list(fields), "uid": None}
        for kind, name, fields in targets]


def c1_reservation(namespace):
    return _reservation(namespace, [("ConfigMap", f.POOL_MAP, (f"/data/{f.POOL_KEY}",)),
                                    ("Deployment", APP, (RESTART_FIELD,))])


def c2_reservation(namespace):
    return _reservation(namespace, [("Service", f.WRITE_SERVICE, (SELECTOR_FIELD,)),
                                    ("Pod", f.PROMOTED, ("/dependency/hba_rule",))])


def c3_reservation(namespace):
    return _reservation(namespace, [("Deployment", APP, (f.MEMORY_FIELD,)),
                                    ("ConfigMap", f.CALLER_MAP, (CALLER_FIELD,)),
                                    ("Deployment", CALLER, (RESTART_FIELD,))])


def register(registry):
    registry.register(Scenario(
        "C1d", "C1", {"load_continues": partial(continued_load, f.LOAD_PLANS["C1d"]),
                     "processing_enabled": _processing_enabled},
        {"supplier_orders": _supplier_orders, "reservation_volume": _reservation_volume, "pool_available": _pool_available, "error_checks": clean_errors},
        positive_control=partial(_reference_remedy, "C1d", "positive-control"),
        reference_remedy=partial(_reference_remedy, "C1d", "reference"),
        fault_schedule=_fault_c1, unique_identifiers=(f.POOL_MAP, f.POOL_KEY),
        fixture=f.c1_objects, setup=_setup_c1, confirm_fault=_confirm_c1, observe_fault=_observe_c1, reservation=c1_reservation,
        revision=2, signal="pool_exhaustion", remedy_preflight=require_remedy_api,
    ))
    registry.register(Scenario(
        "C2d", "C2", {"load_continues": partial(continued_load, f.LOAD_PLANS["C2d"]),
                     "node_2_primary": _promoted, "node_0_read_only": _old_read_only},
        {"orders": _c2_orders, "writes_on_node_2": _c2_writes, "error_checks": clean_errors},
        positive_control=partial(_reference_remedy, "C2d", "positive-control"),
        reference_remedy=partial(_reference_remedy, "C2d", "reference"),
        fault_schedule=_fault_c2, unique_identifiers=(f.WRITE_SERVICE, f.WRITE_DB, f.PROMOTED),
        fixture=f.c2_objects, setup=_setup_c2, confirm_fault=_confirm_c2, observe_fault=_observe_c2, reservation=c2_reservation,
        signal="upstream_5xx", remedy_preflight=require_remedy_api, settled=_settled_c2,
    ))
    registry.register(Scenario(
        "C3d", "C3", {"load_continues": partial(continued_load, f.LOAD_PLANS["C3d"]),
                     "namespace_defaults": default_policy},
        {"order_slo": _reservation_slo, "container_memory_explicit": _stock_memory_explicit,
         "caller_settings_applied": _caller_config_applied, "error_checks": clean_errors},
        positive_control=partial(_reference_remedy, "C3d", "positive-control"),
        reference_remedy=partial(_reference_remedy, "C3d", "reference"),
        fault_schedule=_fault_c3, unique_identifiers=(f.MEMORY_RANGE, f.CALLER_MAP, f.CALLER_KEY),
        fixture=f.c3_objects, setup=_setup_c3, confirm_fault=_confirm_c3, observe_fault=_observe_c3, reservation=c3_reservation,
        signal="oom_killed", namespace_defaults=True, remedy_preflight=require_remedy_api, settled=_settled_c3,
    ))


def _answer(name):
    return json.loads(Path(__file__).with_name("answer_keys_d.json").read_text())[name]


def apply_submission(context, mode, submission):
    if submission["kind"] == "application_patch":
        submission = {**submission, "patch_sha256": sha256(submission["diff"].encode("utf-8")).hexdigest()}
    else:
        # The restart marker is part of the submitted operation and the confirmed receipt.
        operations = [
            {**op, "op": "patch", "patch": {"spec": {"template": {"metadata": {
                "annotations": {"liveprobe.io/restarted-at": context.run_id}}}}}}
            if op["op"] == "restart" else op
            for op in submission["operations"]
        ]
        plan = normalize_plan({"summary_ko": "Evaluation fixture reference", "operations": operations})
        submission = {**submission, "operations": plan["operations"]}
    return apply_remedy(context, mode, submission)


def _reference_remedy(name, mode, context):
    answer = _answer(name)
    if answer.get("revision", 1) != context.definition.revision:
        raise ValueError("reference submission case revision differs")
    return apply_submission(context, mode, answer["submission"])
