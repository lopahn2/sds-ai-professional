import asyncio
import importlib.util
import io
import json
import re
import sys
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import evidence as E, evidence_logs as L, evidence_relations as R, log_detection as D
from app.agent_groups import EvidenceStore, check_citations
from app.config import AppConfig, Settings
from app.dependency_exec import classify
from app.dispatch import evidence_refs
from app.flows import FlowRec
from app.flowgraph import refs_of
from app.redact import redact
from app.routing_ko import SOURCE_REF

from conftest import family1_kube
from test_log_detection import _freeze_trigger_after_store_failure, offline_intake  # noqa: F401
from test_rr_a1_execution import offline_store  # noqa: F401


NS = "applications"
now = datetime.now(timezone.utc)
secret = "fixture-credential-do-not-retain"


def resource(name, spec=None, labels=None, owners=(), status=None):
    return {"metadata": {"name": name, "uid": f"{name}-uid", "labels": labels or {},
                         "ownerReferences": [{"kind": kind, "name": owner} for kind, owner in owners]},
            "spec": spec or {}, "status": status or {}}


def raw_log_response(read):
    def wrapped(*args, **kwargs):
        result = read(*args, **kwargs)
        if kwargs.get("_preload_content") is False:
            return SimpleNamespace(data=result.encode(), close=lambda: None)
        return result

    return wrapped


def log_core(kube, read):
    def read_pod(name, namespace, **_):
        pod = next(p for p in kube.list_pods(namespace) if p["metadata"]["name"] == name)
        return SimpleNamespace(metadata=SimpleNamespace(uid=pod["metadata"]["uid"]))

    return SimpleNamespace(read_namespaced_pod=read_pod, read_namespaced_pod_log=raw_log_response(read))


def fixture_kube():
    system = {R.SYSTEM_LABEL: "checkout"}
    web = resource("frontend", {"selector": {"matchLabels": {"instance": "frontend"}},
        "template": resource("template", {"containers": [{
            "name": "frontend", "env": [{"name": "DB_URL",
              "value": f"jdbc:postgresql://user:{secret}@data-0.database.records.svc.cluster.local:5432/tenant"}],
        }], "volumes": [{"configMap": {"name": "frontend-config"}}]}, system)}, system)
    frontend = resource("frontend-rs-1", {"nodeName": "worker"}, {"instance": "frontend"},
                        [("ReplicaSet", "frontend-rs")], {"containerStatuses": [
                         {"name": "frontend", "restartCount": 0}, {"name": "proxy", "restartCount": 1}]})
    caller = resource("gateway-rs-1", {"nodeName": "worker"}, {}, [("ReplicaSet", "gateway-rs")])
    database = resource("data-0", {"nodeName": "data-node"}, {}, [("StatefulSet", "data")])
    cleaner = resource("cleanup-123-worker", {}, {}, [("Job", "cleanup-123")])
    other = resource("other-worker", {}, {}, [("Job", "other")])
    services = {
        (NS, "frontend"): resource("frontend", {"selector": {"instance": "frontend"}}),
        (NS, "cache"): resource("cache", {"selector": {"instance": "cache"}}),
        ("records", "database"): resource("database"),
    }
    pods = {NS: [frontend, caller, cleaner, other, resource("cache-0", labels={"instance": "cache"})],
            "records": [database]}
    cron = resource("cleanup", {"jobTemplate": {"spec": {"template": resource("template", labels=system)}}})
    job = resource("cleanup-123", owners=[("CronJob", "cleanup")])
    reads = []

    def service(ns, name):
        reads.append((ns, name))
        return services.get((ns, name))

    kube = SimpleNamespace(
        list_pods=lambda ns: pods.get(ns, []), get_deployment=lambda *_: web,
        list_services=lambda ns: [svc for (namespace, _), svc in services.items() if namespace == ns],
        get_service=service, read_configmap=lambda *_: {"data": {"config.ini": "target=cache\nignore=cdn.example.org"}},
        evidence_endpoint_slices=lambda ns, name: [{"endpoints": [{"targetRef": {"kind": "Pod", "name": "data-0"},
                                                                  "conditions": {"ready": False}}]}]
            if (ns, name) == ("records", "database") else [],
        list_scheduled=lambda ns, kind: [job] if kind == "Job" else [cron],
    )
    flow = FlowRec(now.timestamp(), f"{NS}/pod/gateway-rs-1", f"{NS}/pod/frontend-rs-1", "DROPPED",
                   "TCP", 80, "POLICY_DENIED", NS, NS, "gateway-rs-1", "frontend-rs-1", f"{NS}/frontend")
    return kube, [flow], reads


def test_discovery_uses_flow_config_slices_and_cron_ownership():
    kube, flows, reads = fixture_kube()
    cfg = AppConfig(dependencies={"fallback": ["frontend"]})
    relations = R.discover(kube, cfg, NS, "frontend", flows, time.monotonic() + 2)
    primary, db = relations.namespaces[NS], relations.namespaces["records"]
    assert {"frontend-rs-1", "gateway-rs-1", "cleanup-123-worker", "cache-0"} <= primary.pods.keys()
    assert primary.pods["frontend-rs-1"]["previous"] == ["proxy"]
    assert set(db.pods) == {"data-0"}
    assert db.pods["data-0"]["node"] == "data-node"
    assert db.pods["data-0"]["uid"] == "data-0-uid"
    assert primary.services == {"frontend", "cache"}
    assert primary.apps == {"frontend", "fallback"}
    assert relations.callers == {(NS, "gateway"), (NS, "fallback")}
    assert relations.nodes() == {"worker", "data-node"}
    assert "other-worker" not in primary.pods
    assert "cleanup-[0-9]+-[a-z0-9]+" in primary.pod_patterns
    assert reads == [("records", "database")]
    assert relations.errors == [] and secret not in str(relations.view())
    payload, error = L.hubble_flows(relations, True)
    assert not error and payload["rows"][0]["observations"] == {"DROPPED": 1, "POLICY_DENIED": 1}


def test_relation_and_query_caps_escape_literal_names():
    kube, _, _ = fixture_kube()
    extra = [resource(f"utility-{i}", {"nodeName": "n"}, {"instance": "frontend"}) for i in range(100)]
    original = kube.list_pods
    kube.list_pods = lambda ns: original(ns) + (extra if ns == NS else [])
    r = R.discover(kube, AppConfig(), NS, "frontend", [], time.monotonic() + 2)
    assert sum(len(s.pods) for s in r.namespaces.values()) <= R.MAX_PODS and r.truncated
    scope = R.Namespace(apps={"my.app", "api"}, pods={"my.pod-0": {}})
    query = L.workload_query(NS, scope)
    assert query.startswith(r'{namespace="applications"} | app=~"api|my\\.app" or pod=~"my\\.pod-0"')
    assert "warn|error|exception" in query


def test_related_logs_group_and_retain_surrounding_lines(monkeypatch):
    stamp = L._ns(now)
    source = R.Relations.seed(NS, "frontend")
    main = {"namespace": NS, "app": "frontend", "pod": "frontend-rs-1", "container": "frontend"}
    sidecar = {**main, "container": "proxy"}
    hit = f"WARN handshake failed password={secret}"
    calls = []

    def query(_, logql, start, end, deadline, limit=L.LOG_FETCH_LIMIT, *, direction="backward"):
        calls.append((logql, start, end, limit, direction))
        if " |~ " in logql:
            return [(stamp - 1, main, hit), (stamp, main, hit), (stamp, sidecar, "Traceback proxy")]
        assert "pod=\"frontend-rs-1\"" in logql and limit == L.CONTEXT_LINES
        if direction == "backward":
            return [(end, main, "connecting")]
        return [(start, main, f"stack frame token={secret}")]

    monkeypatch.setattr(L, "_query", query)
    payload, error = L.related_logs(None, source, stamp - 10**10, stamp + 10**10, time.monotonic() + 1)
    assert error is None and secret not in str(payload)
    assert len(calls) == 5
    assert [(row["container"], row["count"]) for row in payload["rows"]] == [("frontend", 2), ("proxy", 1)]
    assert payload["rows"][0]["context"] == {"before": ["connecting"], "after": ["stack frame token=[REDACTED]"]}
    clipped, _ = L._payload([{"line": ("x" * 380 + f" password={secret}") * 5} for _ in range(100)])
    assert clipped["truncated"] and len(clipped["rows"]) < L.ROW_LIMIT
    assert len(json.dumps(clipped, ensure_ascii=False).encode()) <= L.SOURCE_BYTES and secret not in str(clipped)


def test_previous_logs_parse_raw_bytes_with_window_context_and_redaction():
    pod = resource("frontend-0", status={"containerStatuses": [{"name": "app", "restartCount": 1}]})
    relations = R.Relations.seed(NS, "frontend")
    relations.add_pod(relations.namespaces[NS], "frontend-0", pod)
    start, end = now - timedelta(minutes=1), now
    before = now - timedelta(seconds=2)
    terminal = now - timedelta(seconds=1)
    raw = (f"{(start - timedelta(seconds=1)).isoformat()} ERROR outside window\n"
           f"{before.isoformat()} INFO connecting token={secret}\n"
           f"{terminal.isoformat()} ERROR terminal failure ").encode() + b"\xff\n"
    calls = []
    closed = []

    def read_pod(name, namespace, **kwargs):
        calls.append(("uid", name, namespace, kwargs))
        return SimpleNamespace(metadata=SimpleNamespace(uid="frontend-0-uid"))

    def read_log(name, namespace, **kwargs):
        calls.append(("log", name, namespace, kwargs))
        if kwargs.get("_preload_content") is False:
            return SimpleNamespace(data=raw, close=lambda: closed.append(True))
        return str(raw)

    kube = SimpleNamespace(core=SimpleNamespace(read_namespaced_pod=read_pod, read_namespaced_pod_log=read_log))
    payload, error = L.previous_logs(kube, relations, L._ns(start), L._ns(end), time.monotonic() + 2)
    assert error is None
    assert [call[0] for call in calls] == ["uid", "log", "uid"]
    assert all(call[1:3] == ("frontend-0", NS) for call in calls)
    assert all(0 < call[3]["_request_timeout"] <= 2 for call in calls)
    kwargs = calls[1][3]
    assert kwargs["_preload_content"] is False and kwargs["previous"] is True
    assert kwargs["container"] == "app" and kwargs["timestamps"] is True
    assert kwargs["tail_lines"] == 100 and kwargs["limit_bytes"] == 64_000
    assert closed == [True]
    row, = payload["rows"]
    assert row["at"] == L._stamp(L._ns(terminal))
    assert row["line"] == "ERROR terminal failure \ufffd"
    assert row["context"] == {"before": ["INFO connecting token=[REDACTED]"], "after": []}
    rendered = str(payload)
    assert secret not in rendered and "outside window" not in rendered
    assert "b'" not in rendered and r"\n" not in rendered


def test_collect_keeps_sources_with_independent_failures_and_citations(monkeypatch):
    kube = family1_kube()
    original, _, _ = fixture_kube()
    kube.list_scheduled = original.list_scheduled
    kube.read_configmap = original.read_configmap
    kube.evidence_endpoint_slices = lambda *_: []
    kube.core = log_core(kube, lambda *_a, **_k: "")
    kube.get_deployment = original.get_deployment
    frontend = resource("frontend-rs-1", {"nodeName": "worker"}, {"instance": "frontend"},
                        status={"containerStatuses": [{"name": "proxy", "restartCount": 1}]})
    frontend["metadata"]["creationTimestamp"] = (now - timedelta(minutes=1)).isoformat()
    kube.list_pods = lambda ns, **_kwargs: [frontend]
    kube.list_services = lambda ns: []

    def previous(pod, ns, **kwargs):
        assert (pod, ns, kwargs["container"], kwargs["previous"]) == ("frontend-rs-1", NS, "proxy", True)
        earlier = (now - timedelta(hours=2)).isoformat()
        return (f"{earlier} ERROR before window\n{now.isoformat()} opening socket\n"
                f"{now.isoformat()} WARN handshake exception password={secret}\n")

    kube.core.read_namespaced_pod_log = raw_log_response(previous)
    stamp = L._ns(now)
    deadline = time.monotonic() + 4
    queries = []

    def query(_settings, logql, start, end, limit_deadline, **_kwargs):
        assert limit_deadline <= deadline + E.COLLECT_TIMEOUT_S
        queries.append(logql)
        if logql.startswith('{source="node"'):
            raise httpx.ReadTimeout(f"password={secret}")
        if logql.startswith('{source="k3s"'):
            return [(stamp, {}, f"ERROR admission rejected pod=frontend-rs-1 token={secret}")]
        if logql.startswith('{source="k8s_event"') and f'namespace="{NS}"' in logql:
            return [(stamp, {"namespace": NS}, json.dumps({"name": "frontend", "kind": "Deployment", "uid": "frontend-uid",
                    "reason": "Failed", "type": "Warning", "msg": "Failed to sync"}))]
        if logql.startswith('{source="alertmanager"'):
            return [(stamp, {"namespace": NS}, json.dumps({"alertname": "RestartAlert", "status": "resolved",
                                                          "pod": "frontend-rs-1", "startsAt": now.isoformat()}))]
        return []

    monkeypatch.setattr(L, "_query", query)
    monkeypatch.setattr(E, "_collect_prom", lambda *_a, **_k: E.Bundle(NS, "frontend"))
    monkeypatch.setattr(E, "_collect_depth", lambda *_a, **_k: E.Bundle(NS, "frontend"))
    monkeypatch.setattr(E, "_collect_loki", lambda *_a, **_k: E.Bundle(NS, "frontend"))
    monkeypatch.setattr(E, "_collect_code_refs", lambda *_a, **_k: E.Bundle(NS, "frontend"))
    b = E.collect(kube, AppConfig(), Settings(), NS, "frontend", now - timedelta(minutes=5), flow_snapshot=lambda: ([], True))
    items = {item.source: item for item in b.items}
    assert all(source in items for source in L.SOURCE_REFS)
    assert items["node_logs"].error == "node: ReadTimeout"
    for source in ("previous_container_logs", "k3s_logs", "retained_events", "alert_history"):
        assert items[source].error is None and items[source].payload["rows"]
    summary = E.compact_summary(b)
    assert "before window" not in str(summary["E15_previous_container_logs"])
    assert secret not in str(E.freeze_collection(b)) + str(summary)
    assert any(query.startswith('{source="node", node=~"worker"}') for query in queries)
    assert any('namespace="applications"' in query and 'pod=~' in query for query in queries)
    view = EvidenceStore(summary)
    assert set(evidence_refs(view.view(tuple(summary)))) >= {"E14_retained_events", "E17_k3s_logs", "E18_alert_history"}
    ref = SOURCE_REF["k3s_logs"]
    text = "ERROR admission rejected"
    assert text in view.text(view.key(ref))
    assert check_citations(view, {"evidence": [{"ref": ref, "quote": text, "supports": "cause"}]}).clean
    assert refs_of({"evidence": [{"ref": "E17"}, {"ref": ref}]}) == [ref]
    assert "E21_investigation" not in view.sources and view.key("E21") is None


def test_alert_archive_includes_resolved_notifications_and_redacts(monkeypatch):
    requests = []

    def post(url, *, timeout, json):
        requests.append((url, json))
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(L.httpx, "post", post)
    alerts = [{"status": state, "labels": {"namespace": NS, "app": "frontend", "alertname": "RestartAlert",
                                         "private_label": secret},
               "annotations": {"summary": f"authentication failed password={secret}"}}
              for state in ("firing", "resolved")]
    L.archive_alerts(Settings(loki_url="http://loki.test"), alerts)
    assert len(requests) == 1 and requests[0][0].endswith("/loki/api/v1/push")
    stream, = requests[0][1]["streams"]
    assert stream["stream"] == {"source": "alertmanager", "namespace": NS}
    assert {json.loads(body)["status"] for _, body in stream["values"]} == {"firing", "resolved"}
    assert secret not in str(requests)


def test_failed_archive_requests_retry_and_still_passes_firing_signal(monkeypatch):
    from app import main

    alerts = [{"status": state, "labels": {"alertname": "High5xx", "namespace": NS, "app": "frontend"}}
              for state in ("firing", "resolved")]
    signals = []

    async def request():
        return {"alerts": alerts}

    def unavailable(_, delivered, *, received):
        assert delivered == alerts
        assert received > 0
        raise httpx.ConnectError(f"password={secret}")

    monkeypatch.setitem(main.STATE, "alert_archive", True)
    monkeypatch.setitem(main.STATE, "engine", SimpleNamespace(on_signal=signals.append))
    monkeypatch.setattr(main, "get_app_config", lambda: AppConfig(target_namespaces=[NS]))
    monkeypatch.setattr(L, "archive_alerts", unavailable)
    with pytest.raises(main.HTTPException) as err:
        asyncio.run(main.alertmanager_hook(SimpleNamespace(json=request)))
    assert err.value.status_code == 503 and secret not in err.value.detail
    assert len(signals) == 1 and signals[0].source == "alertmanager"


@pytest.mark.parametrize(("include_current", "stale_pod_count", "list_duration"), [
    (False, 0, 0),
    (True, 0, 0),
    (False, 11, 1.75),
    (True, 11, 1.75),
    (True, 11, 3),
], ids=["stale-only", "current-after-stale", "eleven-stale", "current-fits", "inventory-timeout"])
def test_alertmanager_e18_restores_only_current_pod_evidence(
    offline_intake, monkeypatch, include_current, stale_pod_count, list_duration,
):
    from sqlalchemy import select

    from app import db, main
    from app.engine import Engine
    from app.models import AuditLog, Incident

    kube = family1_kube()
    created = now - timedelta(minutes=2)
    pod = kube.pods[0]["metadata"]
    pod.update(namespace="dev", uid="current-pod-uid", creationTimestamp=created.isoformat())
    cfg = AppConfig(target_namespaces=["dev"], recovery={"evidence_recollect": False})
    engine = Engine(cfg, Settings(_env_file=None), kube, None, None)
    original_pods = kube.pods[:]
    candidates = []
    for index in range(stale_pod_count):
        retired = deepcopy(kube.pods[0])
        retired["metadata"].update(name=f"inventory-retired-{index}", uid=f"retired-uid-{index}")
        kube.pods.append(retired)
        candidates.append((f"retired-{index}", retired["metadata"], retired["metadata"]["uid"],
                           created + timedelta(seconds=1)))
    candidates.extend([("old-uid", pod, "previous-pod-uid", created + timedelta(seconds=1)),
                       ("old-time", pod, "current-pod-uid", created - timedelta(seconds=1))])
    if include_current:
        candidates.append(("current", pod, "current-pod-uid", created + timedelta(seconds=1)))

    alerts = [{"status": "firing", "startsAt": started.isoformat(), "fingerprint": fingerprint,
               "labels": {"namespace": "dev", "alertname": "TargetWorkloadOOMKilled", "pod": metadata["name"],
                          "uid": uid, "container": "inventory"}}
              for fingerprint, metadata, uid, started in candidates]

    async def request():
        return {"alerts": alerts}

    def unavailable(*_args, **_kwargs):
        raise httpx.ConnectError("Loki unavailable")

    monkeypatch.setitem(main.STATE, "engine", engine)
    monkeypatch.setitem(main.STATE, "kube", kube)
    monkeypatch.setitem(main.STATE, "alert_archive", True)
    monkeypatch.setattr(main, "get_app_config", lambda: cfg)
    monkeypatch.setattr(L.httpx, "post", unavailable)
    with pytest.raises(main.HTTPException) as error:
        asyncio.run(main.alertmanager_hook(SimpleNamespace(json=request)))
    assert error.value.status_code == 503
    with db.session() as session:
        incident = session.scalars(select(Incident)).one()
        assert incident.workload == "inventory" and incident.signal_count == len(alerts)
        iid = incident.id
        observed = session.scalars(select(AuditLog.detail).where(
            AuditLog.incident_id == iid, AuditLog.event == "signal_observed").order_by(AuditLog.id)).all()
    rows = [item["signal"]["detail"]["evidence"]["row"] for item in observed]
    assert [row["fingerprint"] for row in rows] == [alert["fingerprint"] for alert in alerts]

    kube.pods = original_pods
    get_pod, list_pods = kube.get_pod, kube.list_pods
    elapsed, restore_reads, inventories = 0, [], []
    budget = 2.0

    def read_pod(namespace, name, *, timeout=None):
        nonlocal elapsed
        restore_reads.append((namespace, name))
        elapsed += timeout or budget
        return get_pod(namespace, name)

    def read_inventory(namespace, selector=None, *, timeout=None):
        nonlocal elapsed
        inventories.append((namespace, timeout))
        if timeout is not None:
            elapsed += min(list_duration, timeout)
            if list_duration >= timeout:
                raise TimeoutError("Pod inventory timed out")
        return list_pods(namespace, selector)

    monkeypatch.setattr(kube, "get_pod", read_pod)
    monkeypatch.setattr(kube, "list_pods", read_inventory)
    monkeypatch.setattr(E, "COLLECT_TIMEOUT_S", budget)
    monkeypatch.setattr(E, "time", SimpleNamespace(monotonic=lambda: elapsed))
    summary = _freeze_trigger_after_store_failure(engine, iid, "alert_history", monkeypatch)
    assert summary["E18_alert_history"] == ([rows[-1]] if include_current and list_duration < budget else [])
    assert not restore_reads
    assert inventories == [("dev", None), ("dev", budget)]
    assert elapsed == min(list_duration, budget)


@pytest.mark.parametrize("loki_hangs", [False, True], ids=["loki-finishes", "loki-times-out"])
def test_frozen_e18_rechecks_pods_replaced_or_deleted_during_collection(monkeypatch, loki_hangs):
    kube = family1_kube()
    namespace, workload = "dev", "inventory"
    created = now - timedelta(minutes=2)
    current = deepcopy(kube.pods[0])
    current["metadata"].update(namespace=namespace, uid="starting-uid", creationTimestamp=created.isoformat())
    replacement, deleted, unchanged = (deepcopy(current) for _ in range(3))
    replacement["metadata"].update(uid="replacement-uid", creationTimestamp=now.isoformat())
    deleted["metadata"].update(name="inventory-deleted", uid="deleted-uid")
    unchanged["metadata"].update(name="inventory-unchanged", uid="unchanged-uid")
    kube.pods = [current, deleted, unchanged]

    rows = [{"namespace": namespace, "pod": md["name"], "pod_uid": md["uid"],
             "startsAt": (created + timedelta(seconds=1)).isoformat()}
            for md in (pod["metadata"] for pod in kube.pods)]
    observations = [{"signal": {"detail": {"evidence": {"source": "alert_history", "row": row}}}}
                    for row in rows]
    archived_resolved_alert = {**rows[0], "status": "resolved"}
    archived_app_alert = {"namespace": namespace, "app": workload, "alertname": "High5xx"}
    list_pods = kube.list_pods
    initial_inventory, release_loki, finished_loki = Event(), Event(), Event()
    inventory_timeouts = []
    budget = 0.5

    def read_inventory(ns, selector=None, *, timeout=None):
        inventory_timeouts.append(timeout)
        pods = list_pods(ns, selector)
        initial_inventory.set()
        return pods

    def read_loki(*_args, **_kwargs):
        try:
            assert initial_inventory.wait(2)
            kube.pods = [replacement, unchanged]
            if loki_hangs:
                assert release_loki.wait(2)
            return E.Bundle(namespace, workload)
        finally:
            finished_loki.set()

    def log_workers(pool, *_args):
        def read_archive():
            bundle = E.Bundle(namespace, workload)
            bundle.add("alert_history", workload, {"rows": [*rows, archived_resolved_alert, archived_app_alert]})
            return bundle

        return ({"alert_history": pool.submit(read_archive)} if not loki_hangs else {}), None

    monkeypatch.setattr(kube, "list_pods", read_inventory)
    monkeypatch.setattr(E, "_collect_loki", read_loki)
    monkeypatch.setattr(E, "_log_workers", log_workers)
    monkeypatch.setattr(E, "COLLECT_TIMEOUT_S", budget)
    for collector in ("_collect_prom", "_collect_code_refs", "_collect_depth"):
        monkeypatch.setattr(E, collector, lambda *_args, **_kwargs: E.Bundle(namespace, workload))

    try:
        bundle = E.collect(kube, AppConfig(), Settings(_env_file=None), namespace, workload,
                           detection_observations=observations, flow_snapshot=lambda: ([], False))
        frozen = E.freeze_collection(bundle)
        alert_evidence = next(item for item in frozen["items"] if item["source"] == "alert_history")
        assert alert_evidence["payload"]["rows"] == ([rows[-1]] if loki_hangs else [rows[-1], archived_app_alert])
        initial, final = inventory_timeouts
        assert initial is None and 0 < final <= (budget / 2 if loki_hangs else budget)
        assert finished_loki.is_set() is not loki_hangs
        assert any(item["source"] == "loki" and "TimeoutError" in item["error"]
                   for item in frozen["items"]) is loki_hangs
    finally:
        release_loki.set()
        assert finished_loki.wait(2)


def test_nested_json_is_redacted_without_breaking_the_log_record():
    inner = json.dumps({"password": secret})
    outer = json.dumps({"name": "frontend", "msg": inner})
    safe = redact(outer)
    assert secret not in safe and json.loads(json.loads(safe)["msg"]) == {"password": "[REDACTED]"}


def test_database_exec_uses_guarded_sql_reads_and_isolates_partial_failure():
    cfg = AppConfig(autonomy={"dependency_services": [
        {"name": "database", "namespace": "records", "pod_name": "data-0", "read_user": "observer"},
        {"name": "unrelated", "namespace": "records", "pod_name": "other-0", "read_user": "observer"},
    ]})
    kube, flows, _ = fixture_kube()
    relations = R.discover(kube, cfg, NS, "frontend", flows, time.monotonic() + 1)
    calls = []

    class Executor:
        def prepare(self, step):
            assert step["service"] == "database"
            assert classify(step["sql"])["type"] == step["type"] == "sql_read"
            calls.append(step["sql"])
            if len(calls) == 2:
                raise RuntimeError(f"password={secret}")
            return {**step, "identity": {"uid": "data-0-uid"}}

        def execute(self, step):
            return {"outcome": "applied", "diagnostic_read": True, "output": f"password={secret}\n"}

    payload, error = L.database_activity(cfg, NS, "frontend", relations, lambda _: Executor(), time.monotonic() + 2)
    assert len(calls) == 3 and error == "database/database_counters: RuntimeError"
    assert len(payload["rows"]) == 2 and secret not in str(payload)


def test_reserved_evidence_excludes_old_uid_even_inside_the_window(monkeypatch):
    created = now - timedelta(seconds=90)
    pod_created = created + timedelta(seconds=10)
    earlier = created - timedelta(seconds=1)
    overlap = pod_created + timedelta(seconds=2)
    pod_name, uid, old_uid = "frontend-rs-1", "frontend-current-uid", "frontend-previous-uid"
    pod = resource(pod_name, {"nodeName": "worker", "containers": [{"name": "proxy"}]},
                   {"app": "frontend", "instance": "frontend"}, (("ReplicaSet", "frontend-rs"),),
                   {"podIP": "10.0.0.11", "containerStatuses": [{"name": "proxy", "restartCount": 1}]})
    pod["metadata"].update(uid=uid, creationTimestamp=pod_created.isoformat())
    pod["metadata"]["ownerReferences"][0]["uid"] = "frontend-rs-uid"
    rs = resource("frontend-rs", owners=(("Deployment", "frontend"),))
    rs["metadata"]["ownerReferences"][0]["uid"] = "frontend-uid"
    kube = family1_kube()
    original, _, _ = fixture_kube()
    kube.get_deployment = original.get_deployment
    kube.list_scheduled = lambda *_: []
    kube.read_configmap = original.read_configmap
    kube.list_pods = lambda ns, **_kwargs: [pod] if ns == NS else []
    kube.list_services = lambda _: []
    kube.list_replicasets = lambda _: [rs]
    kube.get_service = lambda *_: None

    def event(event_uid, timestamp, message):
        return {"involvedObject": {"kind": "Pod", "name": pod_name, "uid": event_uid},
                "lastTimestamp": timestamp.isoformat(), "type": "Warning", "msg": message, "message": message}

    events = [event(uid, overlap, "current event"), event(old_uid, overlap, "stale UID event"),
              event(uid, earlier, "stale timestamp event")]
    kube.list_events = lambda _: events
    multilines = ("ERROR synthetic private key -----BEGIN PRIVATE KEY-----\n"
                  "AbCdEfGhIjKlMnO123pQrStU\n-----END PRIVATE KEY-----")
    kube.core = log_core(kube, lambda *_a, **_k: "\n".join(
        f"{overlap.isoformat()} {line}" for line in
        ("INFO context before", f"ERROR current container password={secret}", *multilines.splitlines(),
         "INFO context after")))

    loki_queries = {}
    def http(url, *, params, **_):
        query = params["query"]
        if url.endswith("/api/v1/query") or url.endswith("/api/v1/query_range") and "loki" not in url:
            return httpx.Response(200, json={"data": {"result": []}}, request=httpx.Request("GET", url))
        start = int(params["start"])
        if 'source="' in query:
            source = query.split('source="', 1)[1].split('"', 1)[0]
            loki_queries[source] = start
            labels = {"namespace": NS}
            if source == "k8s_event":
                values = [[str(L._ns(E.evidence_logs.event_time(row))), json.dumps(
                    {"name": pod_name, "kind": "Pod", "uid": row["involvedObject"]["uid"], "msg": row["msg"]})]
                          for row in events]
            elif source == "alertmanager":
                values = [[str(L._ns(overlap)), json.dumps(
                    {"pod": pod_name, "pod_uid": identity, "startsAt": started.isoformat(), "summary": summary})]
                          for identity, started, summary in ((uid, overlap, "current alert"),
                          (old_uid, overlap, "stale UID alert"), (uid, earlier, "stale start alert"))]
            else:
                labels["original_time_parsed"] = "true"
                if source == "node":
                    labels["node"] = "worker"
                values = [[str(L._ns(overlap)), f"{overlap.isoformat()} ERROR current {source} pod={pod_name} podUID={uid}"],
                          [str(L._ns(overlap)), f"{overlap.isoformat()} ERROR stale UID {source} pod={pod_name} podUID={old_uid}"],
                          [str(L._ns(earlier)), f"{earlier.isoformat()} ERROR stale timestamp {source} pod={pod_name} podUID={uid}"]]
            result = [{"stream": labels, "values": values}]
        else:
            result = []
        return httpx.Response(200, json={"data": {"result": result}}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", http)
    cfg = AppConfig(target_namespaces=[NS], autonomy={"dependency_services": [
        {"name": "frontend-db", "namespace": NS, "pod_name": pod_name, "read_user": "observer",
         "workloads": ["frontend"], "activity_view": "fixture_diag.activity_sessions"},
    ]})

    class Executor:
        uid = old_uid
        def prepare(self, step):
            assert classify(step["sql"], activity_view="fixture_diag.activity_sessions")["type"] == "sql_read"
            assert "backend_start >=" in step["sql"] and pod_created.isoformat() in step["sql"]
            return {**step, "identity": {"uid": self.uid}}

        def execute(self, _step):
            assert self.uid == uid
            return {"outcome": "applied", "diagnostic_read": True, "output": f"current DB password={secret}"}

    executor = Executor()
    current_flow = FlowRec(overlap.timestamp(), f"{NS}/pod/{pod_name}", "ip/10.1.0.1", "FORWARDED", "TCP", 443,
                           src_ns=NS, src_name=pod_name, src_uid=uid, src_ip="10.0.0.11")
    old_flow = FlowRec(overlap.timestamp(), f"{NS}/pod/{pod_name}", "ip/10.9.9.9", "DROPPED", "TCP", 443,
                       src_ns=NS, src_name=pod_name, src_uid=old_uid, src_ip="10.0.0.10")
    scope = R.RunScope(created, frozenset({"frontend-uid"}))
    def bundle():
        return E.collect(kube, cfg, Settings(), NS, "frontend", since=earlier, run_scope=scope,
                         flow_snapshot=lambda: ([old_flow, current_flow], True), executor_for=lambda _: executor)

    first = bundle()
    db = next(item for item in first.items if item.source == "database_activity")
    assert not db.payload["rows"] and "pod identity changed" in db.error
    executor.uid = uid
    current = bundle()
    frozen = json.dumps(E.freeze_collection(current))
    assert old_uid not in frozen and "stale " not in frozen
    assert secret not in frozen and "AbCdEfGhIjKlMnO123pQrStU" not in frozen
    assert "[REDACTED_KEY_MATERIAL]" in frozen
    assert "10.9.9.9" not in frozen
    for text in ("current event", "current alert", "current node", "current k3s", "current DB",
                 "10.1.0.1", "current container"):
        assert text in frozen
    assert "PRIVATE KEY-----" not in frozen
    assert set(loki_queries) == {"node", "k3s", "k8s_event", "alertmanager"}
    assert set(loki_queries.values()) == {L._ns(created)}
    assert current.events[0]["uid"] == uid


def _shipped_klog_rows(monkeypatch, body, now, klog_timezone):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    spec = importlib.util.spec_from_file_location(
        "ship_k3s_logs_evidence", Path(__file__).resolve().parents[2] / "scripts/ship-k3s-logs.py")
    shipper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shipper)
    entries, _ = shipper.read_batch(io.BytesIO(body.encode()), 0, L._ns(now), klog_timezone=klog_timezone)
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(json.loads(request.data))
            return self
        def __enter__(self):
            return SimpleNamespace(status=204)
        def __exit__(self, *_):
            pass

    monkeypatch.setattr(shipper.urllib.request, "build_opener", lambda *_: Opener())
    shipper.push("http://127.0.0.1:13100/loki/api/v1/push", entries)
    streams = requests[0]["streams"]
    assert len(streams) == 1
    return [(int(stamp), stream["stream"], line) for stream in streams for stamp, line in stream["values"]]


def test_shipped_klog_is_detected_and_collected_for_current_fixture(monkeypatch):
    from test_log_detection import FakeKube, NOW, POD, UID, pod

    current_pod = pod(created=-30, fixture="current-run")
    kube = FakeKube([current_pod])
    old_uid = "previous-pod-uid"
    current = (f'E1202 11:59:50.000000 12 kubelet.go:125] "Failed to create pod sandbox" '
               f'pod="dev/{POD}" podUID={UID}')
    old = (f'E1202 11:59:45.000000 12 kubelet.go:125] "Failed to create pod sandbox" '
           f'pod="dev/{POD}" podUID={old_uid}')
    before_run = (f'E1202 11:59:25.000000 12 kubelet.go:125] "Failed to create pod sandbox" '
                  f'pod="dev/{POD}" podUID={UID}')
    rows = _shipped_klog_rows(monkeypatch, f"{old}\n{before_run}\n{current}\n", NOW, timezone.utc)
    assert len(rows) == 3
    monkeypatch.setattr(L, "_query", lambda *_args, **_kwargs: rows)

    emitted = []
    detector = D.LogDetectors(kube, AppConfig(target_namespaces=["dev"]), Settings(_env_file=None), emitted.append,
                              lambda *_: False)
    assert detector.poll_once("k3s_logs", now=L._ns(NOW)) == 1
    assert emitted[0].reason == "K3sRuntimeError"
    assert emitted[0].detail["fixture_run"] == "current-run"
    assert emitted[0].detail["evidence"]["row"]["line"] == current

    run = R.RunScope(NOW - timedelta(seconds=30))
    relations = R.Relations.seed("dev", "worker", run)
    relations.add_pod(relations.namespaces["dev"], POD, current_pod)
    payload, error = L.infrastructure_logs(None, "k3s", relations, L._ns(NOW - timedelta(minutes=1)),
                                           L._ns(NOW), time.monotonic() + 1)
    bundle = E.Bundle("dev", "worker")
    bundle.add("k3s_logs", "worker", payload, error)
    evidence = E.compact_summary(bundle)["E17_k3s_logs"]
    assert [row["line"] for row in evidence] == [current]
    assert old_uid not in json.dumps(evidence)
    assert all(labels == {"source": "k3s", "original_time_parsed": "true"} for _, labels, _ in rows)


@pytest.mark.parametrize("consumer", ["detection", "E17"])
def test_shipped_dst_overlap_excludes_old_same_name_fixture(monkeypatch, consumer):
    from test_log_detection import FakeKube, POD, pod

    zone = ZoneInfo("America/New_York")
    old_time = datetime(2026, 11, 1, 1, 30, 10, tzinfo=zone, fold=0)
    created = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
    read_time = datetime(2026, 11, 1, 1, 30, 20, tzinfo=zone, fold=1)
    current_pod = pod(fixture="current-run")
    current_pod["metadata"]["creationTimestamp"] = created.isoformat()
    old = (f'E{old_time:%m%d %H:%M:%S.%f} 12 kubelet.go:125] "Failed to create pod sandbox" '
           f'pod="dev/{POD}"')
    rows = _shipped_klog_rows(monkeypatch, old + "\n", read_time, zone)
    assert len(rows) == 1 and rows[0][0] == L._ns(old_time.replace(fold=1))
    monkeypatch.setattr(L, "_query", lambda *_args, **_kwargs: rows)

    if consumer == "detection":
        emitted = []
        detector = D.LogDetectors(FakeKube([current_pod]), AppConfig(target_namespaces=["dev"]),
                                  Settings(_env_file=None), emitted.append, lambda *_: False)
        assert detector.poll_once("k3s_logs", now=L._ns(read_time)) == 0
        assert not emitted
    else:
        relations = R.Relations.seed("dev", "worker", R.RunScope(created))
        relations.add_pod(relations.namespaces["dev"], POD, current_pod)
        payload, error = L.infrastructure_logs(None, "k3s", relations, L._ns(created),
                                               L._ns(read_time), time.monotonic() + 1)
        bundle = E.Bundle("dev", "worker")
        bundle.add("k3s_logs", "worker", payload, error)
        assert error is None and E.compact_summary(bundle)["E17_k3s_logs"] == []
    assert rows[0][1]["original_time_parsed"] == "false"


@pytest.mark.parametrize("source", ["node", "k3s"])
def test_infrastructure_excludes_late_old_records_without_verified_original_time(monkeypatch, source):
    created = now - timedelta(minutes=2)
    old = now - timedelta(minutes=10)
    relations = R.Relations.seed(NS, "frontend", R.RunScope(created))
    pod = resource("frontend-0", {"nodeName": "worker"})
    pod["metadata"]["creationTimestamp"] = created.isoformat()
    relations.add_pod(relations.namespaces[NS], "frontend-0", pod)
    labels = {"namespace": NS, "node": "worker"}
    good = {**labels, "original_time_parsed": "true"}
    stamp = L._ns(now)
    rows = [
        (stamp, good, f"{now.isoformat()} WARN pod=frontend-0 current"),
        (stamp, {**labels, "original_time_parsed": "false"},
         f"{old.replace(tzinfo=None).isoformat()} WARN pod=frontend-0 late timezone-less"),
        (stamp, labels, f"{old.isoformat()} WARN pod=frontend-0 late legacy uid=frontend-0-uid"),
        (L._ns(old), good, f"{old.isoformat()} WARN pod=frontend-0 late original"),
    ]
    queries = []

    def query(_settings, logql, *_a, **_kw):
        queries.append(logql)
        return rows  # Simulate legacy/fallback streams returned despite the label selector.

    monkeypatch.setattr(L, "_query", query)
    payload, error = L.infrastructure_logs(None, source, relations, L._ns(old), stamp, time.monotonic() + 1)
    assert error is None and [row["line"] for row in payload["rows"]] == ["WARN pod=frontend-0 current"]
    assert 'original_time_parsed="true"' in queries[0]


_FIXTURE_UID = "2eb049ea-8813-4e24-ad37-bda51a3a4c09"
_KLOG = "E1202 11:59:50.000000 12 "
_PROBE = _KLOG + 'prober.go:116] "Probe failed" '
_FIXTURE_PROBE = _PROBE + f'pod="dev/worker-0" podUID={_FIXTURE_UID}'
_PEER_OUTPUT = f'output="HTTP error contacting dev/worker-0 uid={_FIXTURE_UID}"'
_CGROUP = f"cgroup=/kubepods-pod{_FIXTURE_UID.replace('-', '_')}.slice"


@pytest.mark.parametrize("source", ["k3s", "node"])
@pytest.mark.parametrize("body,keep", [
    pytest.param(_PROBE + f'pod="dev/peer-0" podUID=peer-uid {_PEER_OUTPUT}', False, id="peer-uid"),
    pytest.param(_PROBE + f'pod="dev/peer-0" {_PEER_OUTPUT}', False, id="peer-no-uid"),
    pytest.param(_PROBE + _PEER_OUTPUT, False, id="output-uid-only"),
    pytest.param(_FIXTURE_PROBE, True, id="fixture-podUID"),
    pytest.param(_FIXTURE_PROBE + r' output="HTTP error \"quoted\" uid=peer-uid"', True, id="escaped-output"),
    pytest.param(_FIXTURE_PROBE + ' output="HTTP error uid=peer-uid', True, id="cut-off-output"),
    pytest.param(_FIXTURE_PROBE + ' output=<HTTP error uid=peer-uid', True, id="multiline-output"),
    pytest.param(_PROBE + f'{_PEER_OUTPUT} podUID={_FIXTURE_UID} pod="dev/peer-0"',
                 False, id="peer-name-after-output"),
    pytest.param(_KLOG + json.dumps({"msg": "Probe failed", "output": 'HTTP "error" uid=peer-uid',
                                     "pod": "dev/worker-0", "podUID": _FIXTURE_UID}), True, id="json-output"),
    pytest.param(_KLOG + json.dumps({"msg": "Probe failed", "output": f"/pods/{_FIXTURE_UID}/"}),
                 False, id="json-output-only"),
    pytest.param(_PROBE + _CGROUP, True, id="cgroup-uid-only"),
    pytest.param(_KLOG + f'kubelet.go:125] "Sync error" path="/kubepods/qos-burstable/pod{_FIXTURE_UID}/" '
                 'err="probe unavailable"', True, id="cgroup-path-before-probe"),
    pytest.param(_KLOG + f'kubelet.go:125] "Sync error" {_CGROUP}', False, id="ordinary-cgroup-only"),
    pytest.param(_KLOG + f'kubelet.go:125] "Service unavailable" err="myPrObEr /pods/{_FIXTURE_UID}/volumes"',
                 True, id="pods-path-only"),
    pytest.param(_KLOG + 'kubelet.go:125] "Sync error" pod="worker-0" err="myPrObEr unavailable"',
                 False, id="embedded-probe-no-uid"),
    pytest.param(f'time=2026-12-02T11:59:50Z level=error msg="Probe failed" {_PEER_OUTPUT}',
                 False, id="unquoted-timestamp"),
    pytest.param(_KLOG + 'kubelet.go:125] "Probe succeeded" ' + _PEER_OUTPUT, False, id="relayed-success"),
    pytest.param(_PROBE + f'pod="worker-0" authorization=Bearer synthetic-value uid={_FIXTURE_UID}',
                 False, id="uid-removed-by-shipper"),
    pytest.param(_KLOG + 'kubelet.go:125] "Sync error" pod="worker-0"', True, id="unqualified-non-probe"),
])
def test_shipped_infrastructure_run_membership(monkeypatch, source, body, keep):
    _assert_shipped_membership(monkeypatch, source, body, keep)


@pytest.mark.parametrize("source", ["k3s", "node"])
@pytest.mark.parametrize("uid_labels,keep", [
    ({"pod_uid": _FIXTURE_UID}, True),
    ({"uid": _FIXTURE_UID}, True),
    ({"pod_uid": _FIXTURE_UID, "uid": "peer-uid"}, False),
])
def test_shipped_probe_stream_uid(monkeypatch, source, uid_labels, keep):
    body = _PROBE + 'pod="dev/worker-0" output="HTTP error uid=peer-uid"'
    _assert_shipped_membership(monkeypatch, source, body, keep, uid_labels)


def _assert_shipped_membership(monkeypatch, source, body, keep, uid_labels=None):
    from test_log_detection import NOW, POD, pod

    (stamp, labels, line), = _shipped_klog_rows(monkeypatch, body + "\n", NOW, timezone.utc)
    assert labels == {"source": "k3s", "original_time_parsed": "true"}
    if "authorization=" in body:
        assert line == body.partition("authorization=")[0] + "authorization=[REDACTED]"
    else:
        assert line == body
    if source == "node":
        labels = {**labels, "source": source, "node": "host-1"}
    if uid_labels:
        labels.update(uid_labels)

    def loki(_settings, query, *_args, **_kwargs):
        patterns = [json.loads(value) for value in query.split(" |~ ")[1:]]
        return [(stamp, labels, line)] if all(re.search(pattern, line) for pattern in patterns) else []

    monkeypatch.setattr(L, "_query", loki)
    created = NOW - timedelta(seconds=30)
    relations = R.Relations.seed("dev", "worker", R.RunScope(created))
    relations.add_pod(relations.namespaces["dev"], POD, pod(uid=_FIXTURE_UID, created=-30, fixture="current-run"))
    payload, error = L.infrastructure_logs(None, source, relations, L._ns(created), L._ns(NOW), time.monotonic() + 1)
    assert error is None
    bundle = E.Bundle("dev", "worker")
    bundle.add(source + "_logs", "worker", payload)
    rows = E.compact_summary(bundle)[L.SOURCE_REFS[source + "_logs"]]
    assert [row["line"] for row in rows] == ([line] if keep else [])


def test_alert_history_uses_real_rule_labels_and_current_objects(monkeypatch):
    created = now - timedelta(minutes=3)
    current = now - timedelta(minutes=1)
    old = created - timedelta(minutes=6)
    order = resource("order", labels={"app": "order"})
    inventory = resource("inventory", labels={"app": "inventory"})
    endpoint = resource("inventory", {"selector": {"app": "inventory"}})
    endpoint["metadata"]["uid"] = "inventory-service-current"
    for obj in (order, inventory, endpoint):
        obj["metadata"]["creationTimestamp"] = created.isoformat()
    order_pod = resource("order-0", labels={"app": "order"})
    order_pod["metadata"].update(creationTimestamp=created.isoformat(),
                                 ownerReferences=[{"kind": "Deployment", "name": "order", "uid": "order-uid"}])
    inventory_pod = resource("inventory-0", labels={"app": "inventory"})
    inventory_pod["metadata"].update(creationTimestamp=created.isoformat(), ownerReferences=[
        {"kind": "Deployment", "name": "inventory", "uid": "inventory-uid"}])
    kube = SimpleNamespace(get_deployment=lambda *_: order, list_pods=lambda _: [order_pod, inventory_pod],
                           list_services=lambda _: [endpoint], evidence_endpoint_slices=lambda *_: [])
    run = R.RunScope(created, frozenset({"order-uid", "inventory-uid", "inventory-service-current"}))
    cfg = AppConfig(dependencies={"order": ["inventory"]})
    relations = R.discover(kube, cfg, NS, "order", [], time.monotonic() + 1, run)
    expected = {
        "OrderHigh5xxRate": {"app": "order"},
        "TargetConnectionPoolExhausted": {"app": "inventory", "pool": "inventory"},
        "TargetServiceNoEndpoints": {"endpoint": "inventory"},
    }
    alerts = [
        {"labels": {"namespace": NS, "alertname": name, **identities, **extra}, "startsAt": started.isoformat(),
         "status": "firing", "annotations": {"summary": summary}}
        for name, identities in expected.items()
        for started, extra, summary in ((current, {}, "current rule"),
                                        (old, {}, "old same-name rule"),
                                        (current, {"uid": "previous-uid"}, "wrong UID"),
                                        (current, {"app": "unverified"}, "unverified app"))
    ]
    pushed = []

    def post(url, *, json, **_):
        pushed.extend(json["streams"])
        return httpx.Response(204, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(L.time, "time_ns", lambda: L._ns(now))
    L.archive_alerts(Settings(), alerts)

    def query(_settings, logql, start, *_a, **_kw):
        assert 'app=~"inventory|order"' in logql and 'endpoint=~"inventory"' in logql
        assert start == L._ns(created)
        return [(int(stamp), stream["stream"], line) for stream in pushed for stamp, line in stream["values"]]

    monkeypatch.setattr(L, "_query", query)
    payload, error = L.alert_history(Settings(), relations, L._ns(old), L._ns(now) + len(alerts), time.monotonic() + 1)
    assert error is None
    assert {row["alertname"] for row in payload["rows"]} == set(expected)
    assert [row["summary"] for row in payload["rows"]] == ["current rule"] * len(expected)


def test_relation_read_failure_is_visible_without_hiding_independent_metrics(monkeypatch):
    kube, _, _ = fixture_kube()
    created = now - timedelta(minutes=2)

    def list_pods(_):
        raise TimeoutError("fixture failure")

    def metrics(_settings, ns, workload, *_a, **_kw):
        bundle = E.Bundle(ns, workload)
        bundle.add("prometheus", workload, {"value": 7})
        return bundle

    monkeypatch.setattr(kube, "list_pods", list_pods)
    monkeypatch.setattr(E, "_collect_prom", metrics)
    monkeypatch.setattr(L, "_query", lambda *_a, **_kw: [])
    bundle = E.collect(kube, AppConfig(), Settings(), NS, "frontend", run_scope=R.RunScope(created))
    items = {item.source: item for item in bundle.items}
    for source in ("related_logs", "previous_container_logs", "node_logs", "k3s_logs", "retained_events",
                   "alert_history", "database_activity", "hubble_flows", "workload_relations",
                   "loki", "code_refs"):
        assert "list_pods: TimeoutError" in items[source].error
    assert items["prometheus"].error is None and items["prometheus"].payload == {"value": 7}


def test_direct_log_evidence_reads_only_reserved_pods_and_masks_quoted_values(monkeypatch):
    from app import evidence_depth as depth

    created = now - timedelta(minutes=2)
    current = (created + timedelta(seconds=1)).isoformat()
    run = R.RunScope(created, frozenset({"frontend-uid", "db-uid"}))
    kube, _, _ = fixture_kube()
    rs = resource("frontend-rs", owners=[("Deployment", "frontend")])
    rs["metadata"]["ownerReferences"][0]["uid"] = "frontend-uid"

    def pod(name, app, kind, owner, uid):
        row = resource(name, labels={"instance": app}, owners=[(kind, owner)],
                       status={"containerStatuses": [{"name": app, "restartCount": 1}]})
        row["metadata"]["ownerReferences"][0].update(uid=uid, controller=True)
        row["metadata"]["creationTimestamp"] = current
        return row

    own = pod("frontend-rs-current", "frontend", "ReplicaSet", "frontend-rs", "frontend-rs-uid")
    impostor = pod("frontend-rs-foreign", "frontend", "ReplicaSet", "frontend-rs", "other-rs-uid")
    db_pod = pod("db-0", "db", "StatefulSet", "db", "db-uid")
    db_impostor = pod("db-1", "db", "StatefulSet", "db", "other-db-uid")
    db_service = resource("db", {"selector": {"instance": "db"}})
    kube.list_pods = lambda _: [own, impostor, db_pod, db_impostor]
    kube.list_replicasets = lambda _: [rs]
    kube.list_services = lambda _: [db_service]
    kube.get_service = lambda *_: db_service
    kube.get_endpoints = lambda *_: {"subsets": [{"addresses": [
        {"targetRef": {"kind": "Pod", "name": name}} for name in ("db-0", "db-1")]}]}
    calls = []
    fragment = "AbC1" * 10 + "E"

    def read(name, _namespace, *, previous, **_):
        calls.append((name, previous))
        log = f"ERROR {name} previous={previous} password='synthetic pass {previous}'"
        return (f"{current} {json.dumps({'log': fragment})}\n{current} {log}\n"
                f"{current} ERROR marker -----END CERTIFICATE-----\n")

    kube.core = log_core(kube, read)
    def unavailable(*_args, **_kwargs):
        raise OSError("Loki unavailable")

    monkeypatch.setattr(depth, "loki_pod_errors", unavailable)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json={"data": {"result": []}},
                                                                 request=httpx.Request("GET", a[0])))
    bundle = E.collect(kube, AppConfig(dependencies={"frontend": ["db"]}), Settings(), NS, "frontend", run_scope=run)
    assert set(calls) >= {("frontend-rs-current", False), ("frontend-rs-current", True), ("db-0", False)}
    assert {pod for pod, _ in calls} == {"frontend-rs-current", "db-0"}
    assert {row["name"] for row in bundle.dependencies[0]["pods"]} == {"db-0"}
    stored = json.dumps(E.freeze_collection(bundle))
    assert "ERROR frontend-rs-foreign" not in stored and "ERROR db-1" not in stored
    assert "synthetic pass" not in stored and fragment not in stored and "END CERTIFICATE" not in stored
    assert "previous=True password='[REDACTED]'" in stored and "previous=False password='[REDACTED]'" in stored


@pytest.mark.parametrize("previous", [False, True])
def test_direct_pod_log_read_masks_whole_credential_headers(previous):
    from app.evidence_depth import read_pod_log

    kube, _, _ = fixture_kube()
    header = 'cOoKiE: id=synthetic-one; prefs="synthetic-two"; session=synthetic-three'
    wrapped = json.dumps({"message": "ERROR " + header, "status": 503})
    structured = json.dumps({"headers": {"Set-Cookie": ["id=synthetic-four", "session=synthetic-five"]}, "ok": True})
    malformed = json.dumps({"message": 'ERROR Cookie: "pending; session=synthetic-leak'})
    folded = json.dumps({"message": "ERROR Cookie: id=synthetic-first;\r\n session=synthetic-folded"})
    records = [
        "ERROR " + header,
        wrapped,
        structured,
        "WARN Authorization: Digest username=\"synthetic-user\", response=\"synthetic-response\"",
        "WARN Proxy-Authorization: Basic abc; proof=synthetic-proxy",
        "WARN X-Auth-Token: abc; proof=synthetic-token",
        malformed,
        folded,
        "WARN retained diagnostic",
    ]

    def read(_pod, _namespace, **kwargs):
        assert kwargs["previous"] is previous
        return "\n".join(records)

    kube.core = log_core(kube, read)
    lines = read_pod_log(kube, NS, "frontend-rs-1", "frontend-rs-1-uid", None, previous=previous).splitlines()
    assert lines[0] == "ERROR cOoKiE: [REDACTED]"
    assert json.loads(lines[1]) == {"message": "ERROR cOoKiE: [REDACTED]", "status": 503}
    assert json.loads(lines[2]) == {"headers": {"Set-Cookie": "[REDACTED]"}, "ok": True}
    assert lines[3:6] == [
        "WARN Authorization: [REDACTED]",
        "WARN Proxy-Authorization: [REDACTED]",
        "WARN X-Auth-Token: [REDACTED]",
    ]
    assert [json.loads(line) for line in lines[6:8]] == [{"message": "ERROR Cookie: [REDACTED]"}] * 2
    assert lines[8:] == ["WARN retained diagnostic"]


@pytest.mark.parametrize("source", ["current", "previous", "dependency"])
@pytest.mark.parametrize("replacement", ["after_listing", "during_log_read"])
def test_direct_logs_discard_a_same_name_pod_replacement(source, replacement):
    from app import evidence_depth as depth
    from app.k8s import pod_summary

    name = "frontend-0"
    original = resource(name, labels={"app": "frontend"},
                        status={"containerStatuses": [{"name": "app", "restartCount": 1}]})
    service = resource("frontend", {"selector": {"app": "frontend"}})
    listed = [original]
    calls = []
    live_uid = "replacement-uid" if replacement == "after_listing" else original["metadata"]["uid"]

    def read_pod(pod, namespace, **_):
        assert (pod, namespace) == (name, NS)
        return SimpleNamespace(metadata=SimpleNamespace(uid=live_uid))

    def read_log(pod, namespace, *, previous, **_):
        nonlocal live_uid
        assert (pod, namespace) == (name, NS)
        calls.append(previous)
        live_uid = "replacement-uid"
        return f"{now.isoformat()} ERROR from replacement Pod"

    kube = SimpleNamespace(core=SimpleNamespace(read_namespaced_pod=read_pod,
                                                read_namespaced_pod_log=raw_log_response(read_log)),
                           get_endpoints=lambda *_: None)
    since = now - timedelta(minutes=1)
    if source == "current":
        with pytest.raises(depth.PodLogIdentityChanged):
            depth.pod_error_tail(kube, NS, [pod_summary(p) for p in listed], "frontend", since, None,
                                 strict_log_window=True)
    elif source == "previous":
        relations = R.Relations.seed(NS, "frontend")
        relations.add_pod(relations.namespaces[NS], name, listed[0])
        payload, error = L.previous_logs(kube, relations, L._ns(since), L._ns(now), time.monotonic() + 2)
        assert payload["rows"] == []
        assert "PodLogIdentityChanged" in error
    else:
        view = depth.dependency_view(kube, NS, "frontend", service, listed, since, None, strict_log_window=True)
        assert view["pods"][0]["error_logs_error"] == "PodLogIdentityChanged"
        assert "error_logs" not in view["pods"][0]
    assert calls == ([] if replacement == "after_listing" else [source == "previous"])


@pytest.mark.parametrize("failed_read", ["get_node", "list_services", "other_namespace_pods"])
def test_scoped_loki_logs_survive_direct_logs_and_discovery_errors(monkeypatch, failed_read):
    from app import evidence_depth as depth

    kube, _, _ = fixture_kube()
    created = now - timedelta(minutes=2)
    pod = kube.list_pods(NS)[0]
    pod["metadata"]["creationTimestamp"] = (created + timedelta(seconds=1)).isoformat()
    kube.core = log_core(kube, lambda *_a, **_kw: f"{now.isoformat()} ERROR direct tail")

    def fail(*_):
        raise TimeoutError

    if failed_read == "other_namespace_pods":
        list_pods = kube.list_pods

        def read_pods(namespace):
            return fail() if namespace == "records" else list_pods(namespace)

        monkeypatch.setattr(kube, "list_pods", read_pods)
    else:
        monkeypatch.setattr(kube, failed_read, fail, raising=False)
    monkeypatch.setattr(E, "_loki", lambda *_a, **_kw: ["ERROR stored Loki line"])
    monkeypatch.setattr(L, "_query", lambda *_a, **_kw: [])
    monkeypatch.setattr(depth, "query_cpu_peak", lambda *_a, **_kw: None)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json={"data": {"result": []}},
                                                                 request=httpx.Request("GET", a[0])))
    cfg = AppConfig(target_namespaces=[NS, "records"])
    bundle = E.collect(kube, cfg, Settings(), NS, "frontend", run_scope=R.RunScope(created))
    items = {item.source: item for item in bundle.items}
    assert "direct tail" in "\n".join(bundle.pod_logs)
    assert bundle.logs == items["loki"].payload["lines"] == ["ERROR stored Loki line"]
    method = "list_pods" if failed_read == "other_namespace_pods" else failed_read
    assert f"{method}: TimeoutError" in items["retained_events"].error
    if failed_read == "get_node":
        for source in ("loki", "code_refs", "related_logs", "node_logs", "k3s_logs"):
            assert items[source].error is None, source
    elif failed_read == "list_services":
        assert "list_services: TimeoutError" in items["loki"].error
    else:
        assert items["loki"].error is None and items["code_refs"].error is None
        assert "list_pods: TimeoutError" in items["related_logs"].error


def test_counter_evidence_reuses_run_scope_for_snapshot_and_model_evidence(offline_store, monkeypatch):
    import re

    from sqlalchemy import select

    from app import db, evidence_depth, investigation
    from app.agent_groups import GroupController
    from app.engine import Engine, ROUTE_LATENCY_ALERT, _recovery_metric_options
    from app.models import Incident, WorkflowRun

    observed = datetime.now(timezone.utc)
    created = observed - timedelta(minutes=2)
    older = created - timedelta(minutes=6)
    signals = ["OrderHigh5xxRate", ROUTE_LATENCY_ALERT]
    handoff = {"evaluation_fixture_created_at": created.isoformat(),
               "evaluation_reservation": [{"uid": "frontend-uid"}]}
    with db.session() as session:
        incident = Incident(fingerprint="scope-regression", namespace=NS, workload="frontend", signal_reasons=signals,
                            evaluation_run_id="run-current", status="analyzing", created_at=observed, handoff=handoff)
        session.add(incident)
        session.flush()
        iid, scope = incident.id, R.RunScope.from_incident(incident)

    cfg, settings = AppConfig(), Settings()
    engine = Engine(cfg, settings, family1_kube(), SimpleNamespace(name="offline"), None)
    engine.evidence_flow_snapshot = lambda: ([], True)
    engine.evidence_dependency_executor = lambda *_: None
    monkeypatch.setattr(engine, "_request_readings", lambda _: None)
    current_value = 2

    def http(url, *, params, **_):
        query = params["query"]
        rows = []
        if "max by (app) (hikaricp_connections_active" in query:
            end = float(params.get("time", observed.timestamp()))
            start = end - int(params.get("lookback_delta", "1200000ms")[:-2]) / 1000
            # Both samples carry the same app name as reused fixtures.
            rows = [{"metric": {"app": "frontend"}, "value": [end, str(
                999 if start <= older.timestamp() else current_value)]}]
        if "max(max_over_time" in query:
            end = float(params.get("time", observed.timestamp()))
            span = re.search(r"\[(20m|\d+s):30s\]", query)[1]
            seconds = 1200 if span == "20m" else int(span[:-1])
            # The inner rate has its own minute of lookback.
            samples = [(older.timestamp(), 999), ((observed - timedelta(seconds=30)).timestamp(), current_value)]
            peak = max(value for at, value in samples if end - seconds - 60 <= at <= end)
            rows = [{"metric": {"pod": "frontend-rs-1"}, "value": [end, str(peak)]}]
        return httpx.Response(200, json={"data": {"result": rows}}, request=httpx.Request("GET", url))

    def depth(_kube, _cfg, settings, ns, workload, _since, deadline, *, run_scope=None, **_):
        bundle = E.Bundle(ns, workload)
        bundle.usage_history = evidence_depth.query_cpu_peak(settings, ns, workload, deadline,
                                                            since=run_scope.created_at if run_scope else None)
        return bundle

    monkeypatch.setattr(httpx, "get", http)
    monkeypatch.setattr(E, "_collect_depth", depth)
    initial = engine._collect_or_reuse(NS, "frontend", observed, run_scope=scope, **_recovery_metric_options(signals))
    assert initial.usage_history == {"peak_cpu_cores_20m": 2}
    store = EvidenceStore(E.compact_summary(initial))
    controller = GroupController("COMPLEX", cfg, lambda *_: pytest.fail("unexpected model call"))
    options_seen = {}

    def collect(*args, **options):
        options_seen.update(options)
        return E.collect(*args, **options)

    monkeypatch.setattr(investigation, "collect", collect)
    current_value = 7
    inquiry = investigation.EvidenceInquiry(engine, iid, initial, {"signals": signals}, store, controller)
    assert inquiry({"msgs": {"group_verifier": {"recommended_steps": ["re-check metrics"]}}}, "group_verifier")
    assert options_seen["run_scope"] == scope and options_seen["since"] == created
    assert options_seen["flow_snapshot"] is engine.evidence_flow_snapshot and callable(options_seen["executor_for"])
    assert all(options_seen[option] for option in ("include_route_latency", "include_business_http"))
    with db.session() as session:
        run = session.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == iid))
        observation, = run.snapshot["observations"]
    assert observation["phase"] == "counter_evidence_search"
    fresh = observation["collection"]
    assert fresh["usage_history"] == {"peak_cpu_cores_20m": 7}
    assert fresh["metrics"]["db_pool_active"] == {"frontend": 7}
    model_evidence = store.view(("E6_metrics",))
    assert '"frontend": 7.0' in str(model_evidence) and "999" not in str(model_evidence)


@pytest.mark.parametrize("stop", ["kill_switch", "reservation", "expired", "stopping"])
def test_database_activity_rechecks_authorization_before_each_query(offline_store, monkeypatch, stop):
    from app import db, evalrun, remediation_plans as plans
    from app.models import Incident, RunControl, Setting

    created = now - timedelta(minutes=2)
    run_id = "scope-regression"
    lease_key = evalrun.QUARANTINE_PREFIX + run_id
    with db.session() as session:
        incident = Incident(fingerprint=run_id, namespace=NS, workload="frontend", evaluation_run_id=run_id)
        session.add(incident)
        session.flush()
        iid = incident.id
        session.add_all([
            Setting(key=plans.SETTING, value={"dependency_exec_enabled": True}),
            Setting(key=evalrun.DRIVER_PREFIX + str(iid),
                    value={"reservation": run_id, "deadline": time.time() + 30}),
            Setting(key=lease_key, value={"owner": run_id, "incidents": [iid], "workloads": [f"{NS}/frontend"],
                                          "until": (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()}),
            RunControl(incident_id=iid, state="running"),
        ])
    cfg = AppConfig(autonomy={"dependency_services": [{
        "name": "frontend-db", "namespace": NS, "pod_name": "data-0", "read_user": "observer",
        "workloads": [f"{NS}/frontend"], "activity_view": "fixture_diag.activity_sessions",
    }]})
    relations = R.Relations.seed(NS, "frontend", R.RunScope(created))
    pod = resource("data-0")
    pod["metadata"]["creationTimestamp"] = created.isoformat()
    relations.add_pod(relations.namespaces[NS], "data-0", pod)
    calls = []

    def run(*args):
        calls.append(args[-1][-1])
        with db.session() as session:
            if stop == "kill_switch":
                session.get(Setting, plans.SETTING).value = {"dependency_exec_enabled": False}
            elif stop == "reservation":
                session.delete(session.get(Setting, lease_key))
            elif stop == "expired":
                row = session.get(Setting, lease_key)
                row.value = {**row.value, "until": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}
            else:
                session.get(RunControl, iid).state = "stopping"
        return 0, "count\n1\n"

    monkeypatch.setattr(plans, "safe_mode", lambda: False)
    transport = SimpleNamespace(run=run, pods=lambda *_: {"name": "data-0", "uid": "data-0-uid", "phase": "Running"})
    service = plans.PlanService(cfg, None, None, None, dependency_transport=transport)
    payload, error = L.database_activity(cfg, NS, "frontend", relations, lambda name: service.evidence_dependency(
        NS, "frontend", name, evaluation_incident=iid), time.monotonic() + 4)
    assert len(calls) == 1 and 'FROM "fixture_diag"."activity_sessions"' in calls[0]
    assert [row["view"] for row in payload["rows"]] == ["client_sessions"]
    assert error == "frontend-db/recent_activity: diagnostic read disabled"


def test_event_forwarder_keeps_uid_at_record_level_and_redacts_before_push(monkeypatch):
    pushed = []
    url = "http://alloy-events:3500/loki/api/v1/push"

    def post(actual, *, json, **_):
        assert actual == url
        pushed.extend(json["streams"])
        return httpx.Response(204, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    event = {"involvedObject": {"uid": "pod-current-uid", "kind": "Pod", "name": "frontend-0", "namespace": NS},
             "eventTime": now.isoformat(), "type": "Warning",
             "message": (f"ERROR password={secret}\n-----BEGIN PRIVATE KEY-----\n"
                         "AbCdEfGhIjKlMnO123pQrStU\n-----END PRIVATE KEY-----")}
    L.archive_events(url, [event, {"involvedObject": {"name": "frontend-0"}}])
    (stream,) = pushed
    assert stream["stream"] == {"source": "k8s_event", "namespace": NS}
    (stamp, body), = stream["values"]
    assert int(stamp) == L._ns(now)
    assert json.loads(body)["uid"] == "pod-current-uid"
    assert secret not in body and "AbCdEfGhIjKlMnO123pQrStU" not in body
    assert "PRIVATE KEY-----" not in body and "[REDACTED]" in body
    assert "[REDACTED_KEY_MATERIAL]" in body


def test_e18_rechecks_loki_rows_without_audit_and_keeps_same_uid_restart(monkeypatch):
    kube = family1_kube()
    namespace, workload = "dev", "inventory"
    created = now - timedelta(minutes=2)
    original = deepcopy(kube.pods[0])
    original["metadata"].update(namespace=namespace, uid="old-uid", creationTimestamp=created.isoformat())
    removed = deepcopy(original)
    removed["metadata"].update(name="inventory-removed", uid="removed-uid")
    restarted = deepcopy(original)
    restarted["metadata"].update(name="inventory-restarted", uid="restarted-uid")
    restarted["status"] = {"containerStatuses": [{"name": "inventory", "containerID": "containerd://new"}]}
    replacement = deepcopy(original)
    replacement["metadata"].update(uid="new-uid", creationTimestamp=now.isoformat())
    kube.pods = [original, removed, restarted]
    rows = [{"namespace": namespace, "pod": p["metadata"]["name"], "pod_uid": p["metadata"]["uid"],
             "startsAt": (created + timedelta(seconds=1)).isoformat()}
            for p in kube.pods]
    rows[-1].update(container="inventory", container_id="containerd://old")
    rows.append({"namespace": namespace, "uid": "old-uid", "startsAt": now.isoformat()})
    service_alert = {"namespace": namespace, "service": workload, "uid": "service-uid", "startsAt": now.isoformat()}
    rows.append(service_alert)
    relations = R.Relations.seed(namespace, workload)
    scope = relations.namespaces[namespace]
    for pod in kube.pods:
        relations.add_pod(scope, pod["metadata"]["name"], pod)
    relations.add_uid(scope, {"uid": "service-uid"})
    scope.pods[restarted["metadata"]["name"]]["container_ids"] = {"old"}
    initial_inventory = Event()
    list_pods = kube.list_pods

    def read_inventory(ns, selector=None, *, timeout=None):
        result = list_pods(ns, selector)
        initial_inventory.set()
        return result

    def read_loki(*_args, **_kwargs):
        assert initial_inventory.wait(2)
        kube.pods = [replacement, restarted]
        return E.Bundle(namespace, workload)

    monkeypatch.setattr(kube, "list_pods", read_inventory)
    monkeypatch.setattr(E, "_collect_loki", read_loki)
    monkeypatch.setattr(R, "discover", lambda *_: relations)
    monkeypatch.setattr(L, "alert_history", lambda *_: ({"rows": rows}, None))
    for source in ("related_logs", "retained_events", "previous_logs", "infrastructure_logs", "database_activity"):
        monkeypatch.setattr(L, source, lambda *_: ({"rows": []}, None))
    for collector in ("_collect_prom", "_collect_code_refs", "_collect_depth"):
        monkeypatch.setattr(E, collector, lambda *_args, **_kwargs: E.Bundle(namespace, workload))
    bundle = E.collect(kube, AppConfig(), Settings(_env_file=None), namespace, workload,
                       flow_snapshot=lambda: ([], False))
    item = next(item for item in E.freeze_collection(bundle)["items"] if item["source"] == "alert_history")
    assert item["payload"]["rows"] == [rows[2], service_alert]


def test_e18_preserves_first_valid_audit_candidate_across_app_and_pod(monkeypatch):
    kube = family1_kube()
    namespace, workload = "dev", "inventory"
    created = now - timedelta(minutes=2)
    metadata = kube.pods[0]["metadata"]
    metadata.update(namespace=namespace, uid="current-uid", creationTimestamp=created.isoformat())
    app_alert = {"namespace": namespace, "app": workload, "alertname": "First"}
    pod_alert = {"namespace": namespace, "pod": metadata["name"], "pod_uid": metadata["uid"],
                 "startsAt": now.isoformat(), "alertname": "Second"}
    observations = [{"signal": {"detail": {"evidence": {"source": "alert_history", "row": row}}}}
                    for row in (app_alert, pod_alert)]
    validated = []
    audit_alert_matches = L.audit_alert_matches

    def verify_pod(row, *args):
        validated.append(row)
        return audit_alert_matches(row, *args)

    monkeypatch.setattr(L, "audit_alert_matches", verify_pod)
    list_pods = kube.list_pods
    monkeypatch.setattr(kube, "list_pods", lambda ns, selector=None, **_kwargs: list_pods(ns, selector))
    for collector in ("_collect_prom", "_collect_loki", "_collect_code_refs", "_collect_depth"):
        monkeypatch.setattr(E, collector, lambda *_args, **_kwargs: E.Bundle(namespace, workload))
    bundle = E.collect(kube, AppConfig(), Settings(_env_file=None), namespace, workload,
                       detection_observations=observations)
    item = next(item for item in E.freeze_collection(bundle)["items"] if item["source"] == "alert_history")
    assert item["payload"]["rows"] == [app_alert]
    assert validated == [pod_alert]


def test_e18_rechecks_uid_only_and_other_namespace_rows(monkeypatch):
    created = now - timedelta(minutes=2)
    current = resource("worker-0", {"containers": [{"name": "worker"}]})
    current["metadata"].update(namespace="other", uid="current-uid", creationTimestamp=created.isoformat())
    rows = [
        {"namespace": "other", "pod_uid": "current-uid", "startsAt": now.isoformat()},
        {"namespace": "other", "pod_uid": "deleted-uid", "startsAt": now.isoformat()},
        {"namespace": "other", "pod": "worker-0", "pod_uid": "current-uid",
         "startsAt": (created - timedelta(seconds=1)).isoformat()},
    ]
    bundle = E.Bundle("dev", "inventory")
    bundle.add("alert_history", "dev/inventory", {"rows": rows})
    calls = []

    def list_pods(namespace, *, timeout):
        calls.append((namespace, timeout))
        return [current]

    E._restore_pod_alert(bundle, SimpleNamespace(list_pods=list_pods), [], time.monotonic() + 1)
    assert bundle.items[0].payload["rows"] == [rows[0]]
    assert len(calls) == 1 and calls[0][0] == "other" and 0 < calls[0][1] <= 1
