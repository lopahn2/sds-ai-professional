"""Closing-76: a caller known only from its own configuration is found, and its log is read with the target's.

C3 A attempt 2 (2026-12-15, incident 2094): the caller logged every failed retry, but no network flow reached the
collector and the static dependency map did not list the fixture, so the analysis never saw the caller's log.
The caller's Pods are kept apart from the scope (`Namespace.caller_pods`): only the related-log source reads them.
"""
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app import evidence_logs as L, evidence_relations as R
from app.config import AppConfig

NS = "applications"
SECRET = "fixture-credential-do-not-retain"


def resource(name, spec=None, labels=None, owners=(), status=None, created=None):
    metadata = {"name": name, "uid": f"{name}-uid", "labels": labels or {},
                "ownerReferences": [{"kind": kind, "name": owner, "uid": f"{owner}-uid"} for kind, owner in owners]}
    if created:
        metadata["creationTimestamp"] = created.isoformat().replace("+00:00", "Z")
    return {"metadata": metadata, "spec": spec or {}, "status": status or {}}


def pod(name, owner, *, env=(), config=None, labels=None, created=None):
    container = {"name": "app", "env": [{"name": key, "value": value} for key, value in env]}
    if config:
        container["envFrom"] = [{"configMapRef": {"name": config}}]
    return resource(name, {"containers": [container]}, labels, [("ReplicaSet", owner)], created=created)


def cluster(pods, *, configmaps=None, services=None, reads=None):
    target = resource("stock", {"selector": {"matchLabels": {"instance": "stock"}}, "template": resource("template")})
    services = {"stock": resource("stock", {"selector": {"instance": "stock"}})} if services is None else services

    def read_configmap(namespace, name):
        if reads is not None:
            reads.append(name)
        data = (configmaps or {}).get(name)
        if isinstance(data, Exception):
            raise data
        return {"data": data or {}}

    return SimpleNamespace(
        list_pods=lambda namespace: pods if namespace == NS else [], get_deployment=lambda *_: target,
        list_services=lambda namespace: list(services.values()) if namespace == NS else [],
        get_service=lambda namespace, name: services.get(name), read_configmap=read_configmap,
        evidence_endpoint_slices=lambda *_: [], list_scheduled=lambda *_: [])


def own_pod(created=None):
    return pod("stock-7b-1", "stock-7b", labels={"instance": "stock"}, created=created)


def discover(kube, cfg=None, run=None, budget=30):
    return R.discover(kube, cfg or AppConfig(), NS, "stock", [], time.monotonic() + budget, run)


def test_caller_named_by_its_env_is_found_without_a_flow_or_a_static_entry():
    caller = pod("order-5c-1", "order-5c", env=[("STOCK_URL", "http://stock:8080")])
    bystander = pod("traffic-9d-1", "traffic-9d", env=[("ORDER_URL", "http://order:8080")])
    plain = discover(cluster([own_pod()]))
    relations = discover(cluster([own_pod(), caller, bystander]))
    scope, before = relations.namespaces[NS], plain.namespaces[NS]
    assert relations.callers == {(NS, "order")} and scope.caller_pods == {"order-5c-1"}
    # The scope that every other source reads is the same as without the caller.
    assert (scope.pods.keys(), scope.objects, scope.pod_patterns, scope.apps, scope.uids, scope.alert_apps) == (
        before.pods.keys(), before.objects, before.pod_patterns, before.apps, before.uids, before.alert_apps)
    assert relations.nodes() == plain.nodes()
    view = relations.view()[0]
    assert view["callers"] == ["order"] and view["caller_pods"] == ["order-5c-1"]
    assert "caller_pods" not in plain.view()[0]
    assert relations.errors == [] and not relations.truncated


def test_the_callers_lines_come_from_their_own_bounded_query(monkeypatch):
    caller = pod("order-5c-1", "order-5c", env=[("STOCK_URL", "http://stock:8080")])
    relations = discover(cluster([own_pod(), caller]))
    queries = []

    def query(settings, query, start, end, deadline, limit=L.LOG_FETCH_LIMIT, **kwargs):
        if "container=" in query:
            return []
        queries.append((query, limit))
        if "order-5c-1" in query:
            # A retry storm: far more lines than the caller's query may fetch, plus a Pod the scope does not hold.
            rows = [(1000 + i, {"namespace": NS, "pod": "order-5c-1", "container": "app"},
                     f"WARN order {i} stock reservation attempt 3/4 failed: 503") for i in range(limit)]
            return rows + [(5000, {"namespace": NS, "pod": "order-5c-9", "container": "app"}, "WARN stale replica")]
        return [(1, {"namespace": NS, "pod": "stock-7b-1", "container": "app"}, "ERROR reservation failed")]

    monkeypatch.setattr(L, "_query", query)
    payload, error = L.related_logs(SimpleNamespace(), relations, 0, 10_000, time.monotonic() + 2)
    assert error is None
    caller_queries = [(text, limit) for text, limit in queries if "order-5c-1" in text]
    target_queries = [(text, limit) for text, limit in queries if "order-5c-1" not in text]
    assert [limit for _, limit in caller_queries] == [L.CALLER_LOG_FETCH_LIMIT]
    assert [limit for _, limit in target_queries] == [L.LOG_FETCH_LIMIT] and "stock" in target_queries[0][0]
    pods = [row["pod"] for row in payload["rows"]]
    assert set(pods) == {"order-5c-1", "stock-7b-1"}
    assert any("attempt 3/4 failed" in row["line"] for row in payload["rows"])
    assert any(row["line"] == "ERROR reservation failed" for row in payload["rows"])


def test_run_scope_reads_the_caller_by_exact_pod_name(monkeypatch):
    start = datetime.now(timezone.utc) - timedelta(minutes=5)
    stamp = start + timedelta(seconds=5)
    caller = pod("order-5c-1", "order-5c", env=[("STOCK_URL", "http://stock:8080")], created=stamp)
    kube = cluster([own_pod(created=stamp), caller])
    kube.list_replicasets = lambda namespace: []
    relations = discover(kube, run=R.RunScope(start, frozenset({"stock-7b-uid", "order-5c-uid"})))
    queries = []

    def query(settings, query, start, end, deadline, limit=L.LOG_FETCH_LIMIT, **kwargs):
        queries.append(query)
        return []

    monkeypatch.setattr(L, "_query", query)
    L.related_logs(SimpleNamespace(), relations, 0, 10, time.monotonic() + 2)
    assert len(queries) == 2 and 'pod=~"order-5c-1"' in queries[0] and "order" not in queries[1]


def test_caller_named_by_a_configmap_is_found_and_an_unreadable_one_is_not_an_error():
    reads = []
    caller = pod("order-5c-1", "order-5c", config="order-config")
    broken = pod("audit-1a-1", "audit-1a", config="audit-config")
    kube = cluster([own_pod(), caller, broken], reads=reads, configmaps={
        "order-config": {"application.properties": f"stock.url=http://stock.{NS}.svc.cluster.local:8080"},
        "audit-config": RuntimeError("forbidden")})
    relations = discover(kube)
    assert relations.callers == {(NS, "order")}
    assert relations.namespaces[NS].caller_pods == {"order-5c-1"}
    assert relations.errors == [] and relations.read_errors == {}
    assert sorted(reads) == ["audit-config", "order-config"]


def test_limits_on_callers_pods_and_configmap_reads():
    by_env = [pod(f"caller{i}-aa-{n}", f"caller{i}-aa", env=[("STOCK", "http://stock")]) for i in range(5) for n in (1, 2, 3)]
    relations = discover(cluster([own_pod(), *by_env]))
    assert relations.callers == {(NS, f"caller{i}") for i in range(R.MAX_CONFIG_CALLERS)}
    assert len(relations.namespaces[NS].caller_pods) == R.MAX_CONFIG_CALLERS * R.MAX_CALLER_PODS

    reads = []
    silent = [pod(f"quiet{i:02d}-bb-1", f"quiet{i:02d}-bb", config=f"config-{i:02d}") for i in range(20)]
    relations = discover(cluster([own_pod(), *silent], reads=reads))
    assert relations.callers == set() and len(reads) == R.MAX_CALLER_CONFIG_READS


def test_no_configmap_read_without_a_full_read_timeout_before_the_deadline():
    reads = []
    by_env = pod("order-5c-1", "order-5c", env=[("STOCK_URL", "http://stock:8080")])
    by_config = pod("billing-2d-1", "billing-2d", config="billing-config")
    kube = cluster([own_pod(), by_env, by_config], reads=reads, configmaps={"billing-config": {"url": "http://stock"}})
    relations = discover(kube, budget=R.CALLER_CONFIG_MARGIN - 1)
    assert relations.callers == {(NS, "order")} and reads == [] and relations.errors == []
    assert discover(kube).callers == {(NS, "order"), (NS, "billing")} and reads == ["billing-config"]


def test_platform_ca_bundles_and_repeated_configmaps_do_not_spend_the_budget():
    reads = []

    def with_ca(name, owner, config):
        item = pod(name, owner, config=config)
        item["spec"]["volumes"] = [{"projected": {"sources": [{"configMap": {"name": "kube-root-ca.crt"}}]}}]
        return item

    others = [with_ca(f"svc{i:02d}-ee-1", f"svc{i:02d}-ee", "shared-config") for i in range(12)]
    caller = with_ca("order-5c-1", "order-5c", "order-config")
    relations = discover(cluster([own_pod(), *others, caller], reads=reads,
                                 configmaps={"order-config": {"url": "http://stock:8080"}}))
    assert relations.callers == {(NS, "order")}
    assert sorted(reads) == ["order-config", "shared-config"]


def test_env_matches_do_not_spend_the_configmap_budget_and_come_first():
    reads = []
    by_config = [pod(f"a{i}-cc-1", f"a{i}-cc", config=f"config-{i}") for i in range(4)]
    by_env = [pod(f"z{i}-dd-1", f"z{i}-dd", env=[("STOCK", "http://stock:8080")]) for i in range(R.MAX_CONFIG_CALLERS)]
    relations = discover(cluster([own_pod(), *by_config, *by_env], reads=reads,
                                 configmaps={f"config-{i}": {"url": "http://stock"} for i in range(4)}))
    assert relations.callers == {(NS, f"z{i}") for i in range(R.MAX_CONFIG_CALLERS)} and reads == []


def test_no_service_of_its_own_and_a_service_of_another_namespace_give_no_caller():
    caller = pod("order-5c-1", "order-5c", env=[("STOCK_URL", "http://stock:8080")])
    relations = discover(cluster([own_pod(), caller], services={}))
    assert relations.callers == set() and relations.namespaces[NS].caller_pods == set()
    elsewhere = pod("order-5c-1", "order-5c", env=[("STOCK_URL", "http://stock.other.svc.cluster.local:8080")])
    relations = discover(cluster([own_pod(), elsewhere]))
    assert relations.callers == set() and relations.namespaces[NS].caller_pods == set()


def test_a_caller_already_known_keeps_its_place_and_the_target_is_never_its_own_caller():
    caller = pod("order-5c-1", "order-5c", env=[("STOCK_URL", "http://stock:8080")])
    twin = pod("stock-7b-2", "stock-7b", env=[("SELF", "http://stock:8080")], labels={"instance": "stock"})
    relations = discover(cluster([own_pod(), twin, caller]), AppConfig(dependencies={"order": ["stock"]}))
    scope = relations.namespaces[NS]
    assert relations.view()[0]["callers"] == ["order"]
    # The static map already put the caller's Pod into the scope, so it is not read a second time.
    assert "order-5c-1" in scope.pods and scope.caller_pods == set()


def test_evaluation_run_scope_considers_only_the_runs_pods():
    start = datetime.now(timezone.utc) - timedelta(minutes=5)
    reserved = pod("order-5c-1", "order-5c", env=[("STOCK_URL", "http://stock:8080")], created=start + timedelta(seconds=5))
    older = pod("legacy-2e-1", "legacy-2e", env=[("STOCK_URL", "http://stock:8080")], created=start - timedelta(hours=1))
    foreign = pod("batch-3f-1", "batch-3f", env=[("STOCK_URL", "http://stock:8080")], created=start + timedelta(seconds=5))
    kube = cluster([own_pod(created=start + timedelta(seconds=5)), reserved, older, foreign])
    kube.list_replicasets = lambda namespace: []
    relations = discover(kube, run=R.RunScope(start, frozenset({"stock-7b-uid", "order-5c-uid"})))
    assert relations.callers == {(NS, "order")}
    assert relations.namespaces[NS].caller_pods == {"order-5c-1"}
    assert set(relations.namespaces[NS].pods) == {"stock-7b-1"}


def test_candidate_values_never_leave_discovery():
    caller = pod("order-5c-1", "order-5c", config="order-config",
                 env=[("STOCK_URL", f"http://user:{SECRET}@stock:8080"), ("API_TOKEN", SECRET)])
    relations = discover(cluster([own_pod(), caller], configmaps={"order-config": {"token": SECRET}}))
    assert relations.callers == {(NS, "order")}
    assert SECRET not in repr(relations) and SECRET not in str(relations.view())
