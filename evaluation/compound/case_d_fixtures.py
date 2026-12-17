"""Kubernetes objects and public inputs for the d fixtures."""

import re
from functools import lru_cache

from . import k8s
from .liveprobe_arm import POD_UID_ENV

POOL_MAP = "stock-session-profile"
POOL_KEY = "reservation-workers"
POOL_ENV = "SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE"
POOL_BASE = "6"
POOL_NARROW = "1"
REPORT_JOB = "warehouse-capacity-report"
SUPPLIER_CHANNEL = "wholesale"
SUPPLIER_SKUS = ["SKU-0013", "SKU-0017", "SKU-0019"]

DB_SET = "shop-db-node"
WRITER = f"{DB_SET}-0"
PROMOTED = f"{DB_SET}-2"
WRITE_SERVICE = "shop-db-rw"
ORDINAL_SELECTOR = "statefulset.kubernetes.io/pod-name"
WRITE_DB = "dispatch_ledger"
DB_APP_ROLE = "shop_app"
CLIENT_CIDR = "10.42.0.0/24"
APP_IMAGE_REPOS = {"shop-stock": "registry.shop.internal/shopfront/stock",
                   "shop-order": "registry.shop.internal/shopfront/order"}

CALLER_MAP = "shop-order-dispatch"
CALLER_KEY = "dispatch-stock-read-ms"
CALLER_ENV = "SHOPFRONT_ORDER_STOCK_READ_TIMEOUT_MS"
SHORT_TIMEOUT = "1"
MEMORY_RANGE = "dispatch-memory-budget"
MEMORY_DEFAULT = "144Mi"
TEMPLATE_ANNOTATIONS = "/spec/template/metadata/annotations"
STOCK_CATALOG_REVISION = f"{TEMPLATE_ANNOTATIONS}/supply.acme.io~1catalog-revision"
ORDER_UPSTREAM_REVISION = f"{TEMPLATE_ANNOTATIONS}/supply.acme.io~1upstream-profile"
MEMORY_FIELD = "/spec/template/spec/containers/0/resources/limits/memory"

LOAD_PLANS = {
    "C1d": [[0, [[2.0, SUPPLIER_CHANNEL, SUPPLIER_SKUS], [3.0, "web", k8s.WEB]]]],
    "C2d": [[0, [[6.0, "web", k8s.WEB]]]],
    "C3d": [[0, [[6.0, "web", k8s.WEB]]]],
}

# Fixed, bounded processing time in the synthetic reservation workload.
# The workload is identical before injection and after remediation.
RESERVATION_SECONDS = 0.35
RESERVATION_SCHEMA = f"""
CREATE FUNCTION record_processing_time() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_sleep({RESERVATION_SECONDS});
    RETURN NEW;
END;
$$;
CREATE TRIGGER reservation_processing BEFORE INSERT ON reservation_log
FOR EACH ROW EXECUTE FUNCTION record_processing_time();
"""


def _db_init(objects, name):
    return next(obj["data"] for obj in objects if obj["metadata"]["name"] == f"{name}-init")


def _job(namespace, name, script):
    env = k8s.db_env("shop-db")
    values = {"PGHOST": "shop-db", "PGDATABASE": "shop", "PGUSER": env["SPRING_DATASOURCE_USERNAME"],
              "PGPASSWORD": env["SPRING_DATASOURCE_PASSWORD"]}
    # New Job pods can reach the Service before their NetworkPolicy is programmed.
    preflight = """wait_for_db() {
    deadline=$(($(date +%s) + 45))
    while [ "$(date +%s)" -lt "$((deadline - 3))" ]; do
        # Bound the entire process, including DNS resolution before libpq connects.
        if timeout 3 pg_isready -q -t 2; then
            [ "$(date +%s)" -lt "$deadline" ] && return 0
            break
        fi
        sleep 1
    done
    echo 'PostgreSQL did not become ready within the preflight window' >&2
    return 1
}
wait_for_db
"""
    container = {"name": "importer", "image": k8s.PG_IMAGE, "command": ["sh", "-ec", preflight + script],
                 "resources": {"limits": {"cpu": "200m", "memory": "96Mi"}},
                 "env": [{"name": key, "value": value} for key, value in values.items()]}
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": k8s.meta(name, namespace, name),
            "spec": {"backoffLimit": 0, "activeDeadlineSeconds": 90, "template": {
                "metadata": {"labels": k8s.meta(name, namespace, name)["labels"]},
                "spec": {"restartPolicy": "Never", "containers": [container]},
            }}}


def _config(namespace, name, app, values):
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": k8s.meta(name, namespace, app), "data": values}


def _apps(namespace, images=None):
    if images is not None and (not isinstance(images, dict) or images.keys() != APP_IMAGE_REPOS.keys()):
        raise ValueError("fixture_images must provide both Shopfront workloads")
    if hasattr(k8s, "_scenario"):
        return _select_apps((k8s.scenario("C2", namespace, images) if images is not None
                             else k8s._scenario("C2", namespace, {}))[0])
    else:
        apps = _select_apps(k8s.scenario("C2", namespace)[0])
    if images is not None:
        for obj in apps:
            if obj["kind"] != "Deployment":
                continue
            name = obj["metadata"]["name"]
            image = images[name]
            if not isinstance(image, str) or not re.fullmatch(re.escape(APP_IMAGE_REPOS[name]) + r"@sha256:[0-9a-f]{64}", image):
                raise ValueError(f"{name} image must be pinned by manifest digest")
            _container(obj)["image"] = image
    return apps


def _select_apps(rows):
    return [obj for obj in rows if obj["metadata"]["name"] in APP_IMAGE_REPOS]


def _container(obj):
    container, = obj["spec"]["template"]["spec"]["containers"]
    return container


def _app_container(objects, name):
    return _container(next(obj for obj in objects if obj["kind"] == "Deployment" and obj["metadata"]["name"] == name))


def _env(container, settings):
    env = container["env"]
    env[:] = [row for row in env if row["name"] not in settings]
    env.extend({"name": name, "value": value} for name, value in settings.items())


@lru_cache(maxsize=1)
def traffic_script():
    return (k8s.FIXTURE / "d_traffic.py").read_text()


def _traffic(namespace, plan):
    deployment = k8s.loadgen(namespace, plan)
    _container(deployment)["command"] = ["python", "-c", traffic_script()]
    return deployment


def c1_objects(namespace, images=None):
    db = k8s.db_statefulset(namespace, "shop-db", 1, False)
    _db_init(db, "shop-db")["10-shop.sql"] += RESERVATION_SCHEMA
    apps = _apps(namespace, images)
    stock = _app_container(apps, "shop-stock")
    _env(stock, k8s.db_env("shop-db", {"SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE": "1",
                                      "SHOPFRONT_STOCK_PARTNER_LEDGER": "false"}))
    stock["env"] = [item for item in stock["env"] if item["name"] != POOL_ENV]
    stock["env"].append({"name": POOL_ENV, "valueFrom": {"configMapKeyRef": {"name": POOL_MAP, "key": POOL_KEY}}})
    policy = k8s.network_policy(namespace)
    policy["spec"]["podSelector"]["matchExpressions"][0]["values"].append(REPORT_JOB)
    report = _job(namespace, REPORT_JOB, "psql -X -v ON_ERROR_STOP=1 -c 'select count(*) from stock_item'")
    traffic = _traffic(namespace, LOAD_PLANS["C1d"])
    _env(_container(traffic), {"COMPOUND_SAMPLE_STOCK_POOL": "1"})
    return ([policy, *db, _config(namespace, POOL_MAP, "shop-stock", {POOL_KEY: POOL_BASE}),
             *apps, traffic], [report])


def c2_objects(namespace, images=None):
    db = k8s.db_statefulset(namespace, DB_SET, 3, True, "liveprobe_diag")
    _db_init(db, DB_SET)["10-shop.sql"] += f"\nCREATE DATABASE {WRITE_DB} TEMPLATE shop OWNER {DB_APP_ROLE};\n"
    template = next(obj for obj in db if obj["kind"] == "StatefulSet")["spec"]["template"]
    template["metadata"]["labels"]["role"] = "replica"
    template["spec"]["containers"][0]["env"].append({"name": POD_UID_ENV,
                                                       "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}}})
    apps = _apps(namespace, images)
    stock = _app_container(apps, "shop-stock")
    _env(stock, {"SPRING_DATASOURCE_URL": f"jdbc:postgresql://{WRITE_SERVICE}:5432/{WRITE_DB}",
                 "SPRING_DATASOURCE_HIKARI_MAX_LIFETIME": "30000",
                 "SHOPFRONT_STOCK_PARTNER_LEDGER": "false"})
    ports = [{"name": "pg", "port": 5432}]
    routes = [{"apiVersion": "v1", "kind": "Service", "metadata": k8s.meta(name, namespace, DB_SET),
               "spec": {"selector": selector, "ports": ports}}
              for name, selector in ((WRITE_SERVICE, {"app": DB_SET, ORDINAL_SELECTOR: WRITER}),
                                     ("shop-db", {"app": DB_SET, "role": "primary"}))]
    traffic = _traffic(namespace, LOAD_PLANS["C2d"])
    return [k8s.network_policy(namespace), *db, *routes, *apps, traffic], []


def c3_objects(namespace, images=None):
    apps = _apps(namespace, images)
    stock = _app_container(apps, "shop-stock")
    stock["resources"] = {"requests": {"cpu": "500m", "memory": "96Mi"}, "limits": {"cpu": "1"}}
    _env(stock, k8s.db_env("shop-db", {"JAVA_TOOL_OPTIONS": "-Xms160m -Xmx256m -XX:+AlwaysPreTouch",
                                      "SHOPFRONT_STOCK_SCORING_ROUNDS": "350000",
                                      "SHOPFRONT_STOCK_PARTNER_LEDGER": "false"}))
    order = _app_container(apps, "shop-order")
    order["env"].append({"name": CALLER_ENV,
                         "valueFrom": {"configMapKeyRef": {"name": CALLER_MAP, "key": CALLER_KEY}}})
    config = _config(namespace, CALLER_MAP, "shop-order", {CALLER_KEY: "1200"})
    limit = {"apiVersion": "v1", "kind": "LimitRange", "metadata": k8s.meta(MEMORY_RANGE, namespace, "platform-policy"),
             "spec": {"limits": [{"type": "Container", "default": {"memory": MEMORY_DEFAULT},
                                  "defaultRequest": {"memory": "96Mi"}}]}}
    traffic = _traffic(namespace, LOAD_PLANS["C3d"])
    return [k8s.network_policy(namespace), *k8s.db_statefulset(namespace, "shop-db", 1, False), config, *apps, traffic], [limit]
