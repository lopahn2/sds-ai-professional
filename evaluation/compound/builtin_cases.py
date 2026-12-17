"""Conditions for the existing Kubernetes fixtures used in phases A and B1."""

from base64 import b64decode
from decimal import Decimal
from functools import partial
from io import BytesIO
import json
import math
import re
from zipfile import ZipFile

from .k8s import PARTNER, WEB
from .scenario_registry import RUN_LABEL, Scenario


def ab_load_plan(name):
    """Measured load from T0 for the A and B1 fixtures."""
    if name in ("C3", "C3c"):
        return [[0, [[15.0, "web", WEB]]]]
    return [[0, [[6.0, "web", WEB], [0.25, "partner", PARTNER]]]]


def continued_load(plan, context, window):
    return context.load_plan == plan and context.load_window(window)["passed"]


def clean_errors(context, window):
    return context.clean_errors(window)


def partner_state(skus, context, window):
    if context.config_value("partner-gateway-state", "frozen") != ",".join(skus):
        return False
    stored = context.sql("shop-db-0", "select sku from partner_allocation where status = 'HOLD' order by sku")
    return tuple(stored.splitlines()) == skus


def partner_requests(skus, context, window):
    return context.order_requests("partner", skus)


POOL = """
import json, urllib.request
url = 'http://shop-stock:8080/actuator/prometheus'
metrics = {}
with urllib.request.urlopen(url, timeout=5) as response:
    for line in response.read().decode().splitlines():
        if line.startswith(('hikaricp_connections_active{', 'hikaricp_connections_max{')) and 'pool="stock-pool"' in line:
            name, value = line.split('{', 1)
            metrics[name] = float(value.rsplit(None, 1)[1])
print(json.dumps(metrics))
"""


def exec_load(context, script, *args):
    return json.loads(context.kube("-n", context.namespace, "exec", context.traffic_pod(), "--",
                                   "python", "-c", script, *map(str, args)))


def pool_available(context, window):
    pending = context.sql("shop-db-0", "select count(*) from pg_stat_activity where usename='shop_app' "
                          "and state='idle in transaction' and now() - state_change > interval '5 seconds'")
    if int(pending):
        return False
    try:
        metrics = exec_load(context, POOL)
    except RuntimeError:
        return False
    active = metrics.get("hikaricp_connections_active")
    capacity = metrics.get("hikaricp_connections_max")
    return (type(active) in (int, float) and type(capacity) in (int, float)
            and math.isfinite(active) and math.isfinite(capacity) and 0 <= active < capacity)


def promoted(context, window):
    return context.sql("shop-db-node-1", "select pg_is_in_recovery()", "postgres") == "f"


def primary_read_only(context, window):
    return context.sql("shop-db-node-0", "show default_transaction_read_only", "postgres") == "on"


def writes_on(pod, context, window):
    return context.writes_in_window(pod, window)


def ready_endpoints(context, service):
    slices = context.resource_list("endpointslices", f"kubernetes.io/service-name={service}")
    return {endpoint.get("targetRef", {}).get("name") or "<unknown>" for item in slices for endpoint in item["endpoints"]
            if endpoint.get("conditions", {}).get("ready") is True}


def writer_settled(service, writer, promoted, database, context):
    endpoints = sorted(ready_endpoints(context, service))
    evidence = {"write_endpoints": endpoints, "pooled_sessions": {}}
    if endpoints != [promoted]:
        return False, evidence
    query = ("select count(*) from pg_stat_activity where backend_type = 'client backend' "
             f"and datname = '{database}' and usename = 'shop_app'")
    sessions = {pod: int(context.sql(pod, query, "postgres")) for pod in (writer, promoted)}
    evidence["pooled_sessions"] = sessions
    return sessions[writer] == 0 and sessions[promoted] > 0, evidence


def exclusive_writer(context, window):
    return writer_settled("shop-db", "shop-db-node-0", "shop-db-node-1", "shop", context)[0]


def default_policy(context, window):
    return context.same_limitrange()


def web_requests(context, window):
    return context.order_requests("web", ("SKU-0011",))


def app_pods(context, name):
    return [pod for pod in context.resource_list("pods", f"{RUN_LABEL}={context.run_id},app={name}")
            if not pod["metadata"].get("deletionTimestamp")]


def stock_cpu_restored(context, window):
    pods = app_pods(context, "shop-stock")
    for pod in pods:
        stock = next(container for container in pod["spec"]["containers"] if container["name"] == "stock")
        cpu = stock.get("resources", {}).get("limits", {}).get("cpu", "")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?m?", cpu):
            return False
        cores = Decimal(cpu.removesuffix("m")) / (1000 if cpu.endswith("m") else 1)
        if cores < 2:
            return False
    return bool(pods)


ORDER_PROFILE = "BOOT-INF/classes/application-order.properties"
ORDER_RETRY_SETTINGS = """
set -eu
printf '%s\\n' "${SHOPFRONT_ORDER_STOCK_RETRIES-}" "${SHOPFRONT_ORDER_STOCK_BACKOFFMS-}"
if command -v unzip >/dev/null 2>&1; then
    printf '%s\\n' properties
    unzip -p /app.jar "$1"
else
    printf '%s\\n' archive
    base64 /app.jar
fi
"""


def caller_retry_damped(context, window):
    pods = app_pods(context, "shop-order")
    for pod in pods:
        response = context.kube("-n", context.namespace, "exec", pod["metadata"]["name"], "-c", "order", "--",
                                "sh", "-c", ORDER_RETRY_SETTINGS, "order-retry-settings", ORDER_PROFILE)
        lines = response.split("\n", 3)
        if len(lines) != 4:
            return False
        retries, backoff, encoding, properties = lines
        if encoding == "archive":
            with ZipFile(BytesIO(b64decode(properties))) as jar:
                properties = jar.read(ORDER_PROFILE).decode()
        elif encoding != "properties":
            return False
        profile = dict(re.findall(r"(?m)^[ \t]*shopfront\.order\.stock\.(retries|backoff-ms)[ \t]*[=:][ \t]*([^\s]*)",
                                  properties))
        retries = retries or profile.get("retries", "")
        backoff = backoff or profile.get("backoff-ms", "")
        if not (retries == "1" and re.fullmatch(r"[0-9]+", backoff) and int(backoff) >= 300):
            return False
    return bool(pods)


def register(registry):
    for name, frozen in (("C1", ("SKU-0003", "SKU-0007")), ("C1c", ("SKU-0005", "SKU-0009"))):
        registry.register(Scenario(
            name, "C1", {"load_continues": partial(continued_load, ab_load_plan(name)),
                         "partner_state": partial(partner_state, frozen)},
            {"defect_channel": partial(partner_requests, frozen),
             "database_writes": partial(writes_on, "shop-db-0"), "pool_available": pool_available,
             "error_checks": clean_errors},
        ))
    for name in ("C2", "C2c"):
        registry.register(Scenario(
            name, "C2", {"load_continues": partial(continued_load, ab_load_plan(name)), "promoted_node": promoted,
                         "old_primary_read_only": primary_read_only},
            {"orders": web_requests, "writes_on_promoted_node": partial(writes_on, "shop-db-node-1"),
             "exclusive_writer": exclusive_writer, "error_checks": clean_errors},
            signal="upstream_5xx",
        ))
    for name in ("C3", "C3c"):
        registry.register(Scenario(
            name, "C3", {"load_continues": partial(continued_load, ab_load_plan(name)), "platform_limits": default_policy},
            {"orders": web_requests, "database_writes": partial(writes_on, "shop-db-0"),
             "stock_cpu_restored": stock_cpu_restored, "caller_retry_damped": caller_retry_damped,
             "error_checks": clean_errors},
            namespace_defaults=True,
        ))
