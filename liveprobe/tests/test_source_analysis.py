"""Source and configuration evidence: leak paths, call sites, profiles, retries, dependency access lines."""
from pathlib import Path

import pytest

from app import source_analysis as S
from app.application.source_proof import pinned_source, source_files, source_hashes
from application_runner.profiles import Registry
from application_runner.provenance import record_receipt

LEAKY = """package x;
class Ledger {
    Thing reserve(String sku) throws SQLException {
        return shipped(sku);
    }
    private Thing shipped(String sku) throws SQLException {
        Connection connection = source.getConnection();
        try {
            if (held(sku)) {
                throw new Held(sku);
            }
            connection.commit();
            connection.close();
            return Thing.ok();
        } catch (SQLException failure) {
            connection.rollback();
            connection.close();
            throw failure;
        }
    }
    private Thing safe(String sku) throws SQLException {
        try (Connection c = source.getConnection()) {
            return Thing.ok();
        }
    }
    private Thing alsoSafe(String sku) throws SQLException {
        Connection c = source.getConnection();
        try {
            return Thing.ok();
        } finally {
            c.close();
        }
    }
}
"""
CALLER = """package x;
class Service {
    private final Ledger ledger;
    Thing reserve(String sku, String channel) throws SQLException {
        if ("partner".equals(channel) && settings.ledgerEnabled()) {
            try {
                return ledger.reserve(sku);
            } catch (Held held) {
                return Thing.deferred();
            }
        }
        return Thing.ok();
    }
}
"""


def project(tmp_path: Path) -> Path:
    java = tmp_path / "src/main/java/x"
    java.mkdir(parents=True)
    (java / "Ledger.java").write_text(LEAKY)
    (java / "Service.java").write_text(CALLER)
    res = tmp_path / "src/main/resources"
    res.mkdir(parents=True)
    (res / "application.properties").write_text("spring.application.name=demo\nspring.datasource.password=s3cret\n")
    (res / "application-stock.properties").write_text("app.ledger-enabled=true\nspring.datasource.hikari.max-lifetime=1800000\n")
    (res / "application-order.properties").write_text("app.stock.retries=3\napp.stock.backoff-ms=0\n")
    (tmp_path / "pom.xml").write_text("<project><parent><version>9</version></parent><version>1.4.2</version></project>")
    return tmp_path


def test_finds_only_the_manual_connection_that_an_exception_path_leaks(tmp_path):
    files = source_files(project(tmp_path))
    leaks = S.connection_leaks(files)
    assert [(l["method"], l["exits_without_close"], l["caught"]) for l in leaks] == [
        ("shipped", ["throw new Held"], ["SQLException"])]
    sites = S.call_sites(files, leaks[0])
    assert sites[0]["file"].endswith("Service.java")
    assert any("settings.ledgerEnabled()" in line for line in sites[0]["excerpt"])
    assert any("catch (Held held)" in line for line in sites[0]["excerpt"])


def test_profiles_env_and_secrets(tmp_path):
    root = project(tmp_path)
    env = S.deployment_env({"spec": {"containers": [{"args": ["--spring.profiles.active=stock"],
        "env": [{"name": "DB_PASSWORD", "value": "x"}, {"name": "POOL", "value": "6"},
                {"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "t"}}}]}]}})
    assert env == {"DB_PASSWORD": "<redacted>", "POOL": "6", "TOKEN": "<from reference>",
                   "args": "--spring.profiles.active=stock"}
    props = S.properties(source_files(root), S.active_profiles(env))
    assert set(props) == {"application.properties", "application-stock.properties"}
    assert "spring.datasource.password=<redacted>" in props["application.properties"]


def test_retry_without_backoff_honours_env_overrides(tmp_path):
    props = S.properties(source_files(project(tmp_path)), ["order"])
    assert S.retry_settings(props, {}) == [{"setting": "app.stock.retries", "retries": 3, "backoff": "0",
                                           "kind": "retry_without_backoff"}]
    assert S.retry_settings(props, {"APP_STOCK_BACKOFF-MS": "300"}) == []


def located_project(tmp_path: Path) -> dict[str, str]:
    res = tmp_path / "src/main/resources"
    res.mkdir(parents=True)
    (res / "application.properties").write_text("acme.name=svc-a\nacme.client.token=abc\n")
    (res / "application-edge.properties").write_text(
        "# client tuning\n\nacme.client.target.retries=4\nacme.client.other=1\nacme.client.target.backoff-ms=0\n")
    (res / "application-batch.properties").write_text("acme.batch.target.retries=2\n")
    return source_files(tmp_path)


def test_properties_sourced_retry_rows_name_their_file_line_and_excerpt(tmp_path):
    files = located_project(tmp_path)
    props = S.properties(files, ["edge"])
    rows = S.retry_settings(props, {}, S.property_locations(files, ["edge"]))
    assert rows == [{"setting": "acme.client.target.retries", "retries": 4, "backoff": "0",
                     "kind": "retry_without_backoff", "file": "src/main/resources/application-edge.properties",
                     "line": 3, "excerpt": ["acme.client.target.retries=4", "acme.client.target.backoff-ms=0"]}]
    # Without locations the rows keep their old shape.
    assert S.retry_settings(props, {}) == [{k: v for k, v in rows[0].items() if k not in ("file", "line", "excerpt")}]
    # Secret-looking keys are redacted in locations the same way properties() redacts them.
    assert S.property_locations(files, ["edge"])["acme.client.token"]["text"] == "acme.client.token=<redacted>"


def test_env_overridden_retry_rows_carry_no_location_and_profiles_filter(tmp_path):
    files = located_project(tmp_path)
    locations = S.property_locations(files, ["edge"])
    props = S.properties(files, ["edge"])
    overridden = S.retry_settings(props, {"ACME_CLIENT_TARGET_RETRIES": "5"}, locations)
    assert overridden == [{"setting": "acme.client.target.retries", "retries": 5, "backoff": "0",
                           "kind": "retry_without_backoff"}]
    # An env backoff keeps the retry line located but leaves the backoff line out of the excerpt.
    env_backoff = S.retry_settings(props, {"ACME_CLIENT_TARGET_BACKOFF-MS": "0"}, locations)
    assert env_backoff[0]["excerpt"] == ["acme.client.target.retries=4"]
    # Inactive profiles contribute neither values nor locations.
    assert "acme.batch.target.retries" not in locations
    both = S.retry_settings(S.properties(files, ["edge", "batch"]), {}, S.property_locations(files, ["edge", "batch"]))
    batch, = [row for row in both if row["setting"] == "acme.batch.target.retries"]
    assert batch["file"].endswith("application-batch.properties") and batch["line"] == 1
    assert batch["excerpt"] == ["acme.batch.target.retries=2"] and batch["backoff"] is None


def test_access_lines_keep_the_enclosing_condition():
    script = ("set -e\nord=${HOSTNAME##*-}\nif [ \"$ord\" != 0 ]; then\n  basebackup\n"
              "  # replica profile: only the reporting role may connect over TCP\n"
              "  sed -i 's/^host all all all/host all reporting all/' pg_hba.conf\nfi\nexec postgres\n")
    lines = S.access_lines(script)
    assert lines[0].startswith("3: if [") and any("host all reporting all" in l for l in lines)


@pytest.fixture
def receipt_and_observation(tmp_path):
    registry = Registry(Path(__file__).resolve().parents[2])
    profile = registry.get("shop-stock")
    image = profile["image_repository"] + "@sha256:" + "a" * 64
    checkout = project(tmp_path / "checkout")
    directory = tmp_path / "receipts"
    record_receipt(directory, profile, image, checkout, source_hashes(source_files(checkout)))
    (checkout / "src/main/java/x/Ledger.java").write_text("class Other {}")
    container = {"name": "stock", "image": image, "args": ["--spring.profiles.active=stock"]}
    sidecar = {"name": "sidecar", "image": "other/img:1", "env": [{"name": "SIDECAR", "value": "true"}]}
    template = {"spec": {"containers": [sidecar, container]}}
    pod = {"spec": template["spec"], "status": {"containerStatuses": [
        {"name": "sidecar", "imageID": "other/img:1"},
        {"name": "stock", "imageID": "docker-pullable://" + image},
    ]}}
    return profile, image, directory, template, pod


def test_running_digest_uses_same_pinned_tree_as_source_job(receipt_and_observation):
    profile, image, directory, template, pod = receipt_and_observation
    view = S.workload_source(template, [pod], profile, directory)
    assert view["source"] == "receipt_verified"
    assert view["source_snapshot_id"] == pinned_source(directory, profile, image)["id"]
    assert view["source_version"] == "1.4.2"
    assert view["connection_leaks"][0]["method"] == "shipped"
    assert "SIDECAR" not in view["env"]
    assert set(view["properties"]) == {"application.properties", "application-stock.properties"}
    findings = S.source_findings({"workload": view, "callers": {"order": {"retry_settings": [
        {"setting": "app.stock.retries", "retries": 3, "backoff": "0"}]}},
        "dependencies": {"db": {"access_config": {"db-init/start.sh": ["7: host all reporting all"]}}}})
    assert [f["kind"] for f in findings] == ["source_connection_leak", "caller_retry_without_backoff",
                                            "dependency_access_config"]


def test_other_running_digest_is_refused_for_workload_and_caller(receipt_and_observation):
    profile, image, directory, template, pod = receipt_and_observation
    other = profile["image_repository"] + "@sha256:" + "b" * 64
    pod["status"]["containerStatuses"][1]["imageID"] = other
    for analyze in (S.workload_source, S.caller_config):
        view = analyze(template, [pod], profile, directory)
        assert view["source"] == "source_running_digest_mismatch"
        assert "properties" not in view and "connection_leaks" not in view

    template["spec"]["containers"][1]["image"] = other
    view = S.workload_source(template, [pod], profile, directory)
    assert view["source"] == "source_proof_not_provisioned"
    assert "properties" not in view


def test_tag_and_missing_runtime_observation_are_refused(receipt_and_observation):
    profile, _, directory, template, pod = receipt_and_observation
    assert S.workload_source(template, [], profile, directory)["source"] == "source_running_image_unobserved"
    template["spec"]["containers"][1]["image"] = profile["image_repository"] + ":1.4.2"
    assert S.workload_source(template, [pod], profile, directory)["source"] == "manifest_digest_required"


def test_evidence_collector_pins_workload_and_caller_through_deployment_ownership(
        receipt_and_observation, monkeypatch, tmp_path):
    import time
    from types import SimpleNamespace

    from app import evidence_depth

    _, _, directory, stock_template, stock_pod = receipt_and_observation
    root = Path(__file__).resolve().parents[2]
    catalog_dir = root / "deploy/samsung"
    monkeypatch.setenv("APPLICATION_CATALOG_FILE", str(catalog_dir / "system-catalog.json"))
    monkeypatch.setenv("APPLICATION_PROFILES_FILE", str(catalog_dir / "application-profiles.json"))
    monkeypatch.setenv("APPLICATION_PROVENANCE_DIR", str(directory))
    monkeypatch.delenv("APPLICATION_PROVENANCE_OWNER_UID", raising=False)
    order_profile = Registry(root).get("shop-order")
    order_image = order_profile["image_repository"] + "@sha256:" + "c" * 64
    order_source = project(tmp_path / "order")
    record_receipt(directory, order_profile, order_image, order_source, source_hashes(source_files(order_source)))
    order_template = {"spec": {"containers": [
        {"name": "order", "image": order_image, "args": ["--spring.profiles.active=order"]},
    ]}}
    order_pod = {"spec": order_template["spec"], "status": {"containerStatuses": [
        {"name": "order", "imageID": order_image},
    ]}}

    def owner(kind, uid):
        return {"kind": kind, "uid": uid, "controller": True}

    def deployment(role, template):
        return {"metadata": {"uid": f"{role}-deployment"}, "spec": {"template": template}}

    def pod(role, body, rs):
        return {**body, "metadata": {"labels": {"app": f"shop-{role}"}, "ownerReferences": [owner("ReplicaSet", rs)]}}

    kube = SimpleNamespace(core=object(), list_services=lambda ns: [], list_pods=lambda ns: [
        pod("stock", stock_pod, "stock-rs"), pod("order", order_pod, "order-rs"),
        pod("stock", {}, "unrelated-rs"),
    ], list_replicasets=lambda ns: [
        {"metadata": {"uid": f"{role}-rs", "ownerReferences": [owner("Deployment", f"{role}-deployment")]}}
        for role in ("stock", "order")
    ], get_deployment=lambda ns, name: {
        "shop-stock": deployment("stock", stock_template), "shop-order": deployment("order", order_template),
    }[name])
    monkeypatch.setattr(evidence_depth, "caller_names", lambda *args: ["shop-order"])
    for name in ("pod_error_tail", "limit_ranges", "query_cpu_peak", "query_pool_trend", "query_request_rates"):
        monkeypatch.setattr(evidence_depth, name, lambda *args, **kwargs: [])

    bundle = evidence_depth.collect_depth(kube, SimpleNamespace(), None, "dev", "shop-stock", None,
                                          time.monotonic() + 5)
    assert bundle.source_view["workload"]["source"] == "receipt_verified"
    caller = bundle.source_view["callers"]["shop-order"]
    assert caller["source"] == "receipt_verified"
    assert caller["retry_settings"] == [{"setting": "app.stock.retries", "retries": 3, "backoff": "0",
                                          "kind": "retry_without_backoff",
                                          "file": "src/main/resources/application-order.properties", "line": 1,
                                          "excerpt": ["app.stock.retries=3", "app.stock.backoff-ms=0"]}]


def test_manifest_wired_core_and_source_job_share_snapshot_and_hold_during_rollout(
        receipt_and_observation, monkeypatch, tmp_path):
    import shutil
    import subprocess
    from types import SimpleNamespace

    import yaml

    from app.app_errors import fetch_exceptions
    from app.application.catalog import runtime_catalog
    from app.config import Settings
    from application_runner.deploy import KubeTransport, summarize
    from application_runner.executor import Executor

    profile, image, runner_store, template, new_pod = receipt_and_observation
    root = Path(__file__).resolve().parents[2]
    rendered = subprocess.check_output(['kubectl', 'kustomize', str(root / 'deploy/base')], text=True)
    docs = {(doc['kind'], doc['metadata']['name']): doc for doc in yaml.safe_load_all(rendered)}
    api_pod = docs['Deployment', 'liveprobe-api']['spec']['template']['spec']
    api = next(c for c in api_pod['containers'] if c['name'] == 'api')
    mount_volumes = {row['name']: row for row in api_pod['volumes']}
    config_name = mount_volumes['source-config']['configMap']['name']
    config = tmp_path / 'mounted-config'
    config.mkdir()
    for name, contents in docs['ConfigMap', config_name]['data'].items():
        (config / name).write_text(contents)
    mounted_store = tmp_path / 'mounted-provenance'
    shutil.copytree(runner_store, mounted_store)
    paths = {'APPLICATION_CATALOG_FILE': config / 'system-catalog.json',
             'APPLICATION_PROFILES_FILE': config / 'application-profiles.json',
             'APPLICATION_PROVENANCE_DIR': mounted_store, 'APPLICATION_PROVENANCE_WRITER_DIR': runner_store}
    for row in api['env']:
        if row['name'] in paths:
            monkeypatch.setenv(row['name'], str(paths[row['name']]))
    monkeypatch.delenv('APPLICATION_PROVENANCE_OWNER_UID', raising=False)
    catalog = runtime_catalog()
    core_profile = catalog.profiles['shop-stock']
    assert core_profile == profile
    response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {'data': {'result': [{'stream': {'namespace': 'dev', 'app': 'shop-stock'}, 'values': [
            ['100000000000', 'java.lang.IllegalStateException: unavailable\n'
             'at com.acme.shopfront.stock.StockController.verify(StockController.java:42)'],
        ]}]}},
    )
    monkeypatch.setattr('app.app_errors.httpx.get', lambda *args, **kwargs: response)
    frames = fetch_exceptions(Settings(), ['dev'], 99, 110)[0]['frames']
    assert [frame['file'] for frame in frames] == ['StockController.java']

    def owner(kind, uid):
        return {'kind': kind, 'uid': uid, 'controller': True}

    deployment = {'metadata': {'uid': 'stock-deployment', 'resourceVersion': '2'},
                  'spec': {'template': template}}
    sets = [
        {'metadata': {'uid': rs, 'ownerReferences': [owner('Deployment', deployment_uid)]}}
        for rs, deployment_uid in [('new', 'stock-deployment'), ('old', 'stock-deployment'), ('other', 'other-deployment')]
    ]
    stale_image = profile['image_repository'] + '@sha256:' + 'b' * 64
    stale_pod = {'spec': {'containers': [{'name': 'stock', 'image': stale_image}]},
                 'status': {'containerStatuses': [{'name': 'stock', 'imageID': stale_image}]}}
    new_pod['metadata'] = {'ownerReferences': [owner('ReplicaSet', 'new')]}
    pods = [new_pod, {**stale_pod, 'metadata': {'ownerReferences': [owner('ReplicaSet', 'other')]}}]

    def read(path, method, **kwargs):
        assert method == 'GET'
        return {'shop-stock': deployment, 'replicasets': {'items': sets}, 'pods': {'items': pods}}[path.rsplit('/', 1)[1]]

    registry = Registry(root)
    kube = KubeTransport(SimpleNamespace(call_api=read), read_only=True, registry=registry)
    observed_manifests = []
    host = SimpleNamespace(observe_manifest=lambda ref: observed_manifests.append(ref) or ref)
    executor = Executor(registry, kube, host, tmp_path / 'runner-state', {'provenance_dir': runner_store})
    payload = {'target': summarize(deployment, 'dev', 'shop-stock', registry), 'profile_id': profile['id']}
    directory, owner_uid = S.receipt_store()
    pods.append({**stale_pod, 'metadata': {'ownerReferences': [owner('ReplicaSet', 'old')],
                                           'deletionTimestamp': '2026-12-02T00:00:00Z'}})
    view = S.workload_source(template, kube.source_pods('dev', deployment), core_profile, directory, owner_uid=owner_uid)
    assert view['source'] == 'source_running_digest_mismatch'
    with pytest.raises(ValueError, match='source_running_digest_mismatch'):
        executor.source(payload)
    assert observed_manifests == []
    assert not (tmp_path / 'runner-state' / 'snapshots').exists()

    pods.pop()
    snapshot = executor.source(payload)['source_snapshot']
    runner_store.rename(tmp_path / 'runner-only-location')
    view = S.workload_source(template, kube.source_pods('dev', deployment), core_profile, directory, owner_uid=owner_uid)
    assert view['source'] == 'receipt_verified'
    assert view['source_snapshot_id'] == snapshot['id']
    assert observed_manifests == [image]


@pytest.mark.parametrize(("notation", "expected"), [
    ("docker-pullable://docker.io/liveprobe/order@" + "sha256:" + "a" * 64, "receipt_verified"),
    ("docker://index.docker.io/liveprobe/order@" + "sha256:" + "a" * 64, "receipt_verified"),
    ("docker-pullable://other.example/liveprobe/order@" + "sha256:" + "a" * 64, "source_running_digest_mismatch"),
    ("docker-pullable://docker.io/liveprobe/order@" + "sha256:" + "b" * 64, "source_running_digest_mismatch"),
])
def test_source_pinning_compares_registered_registry_notation(tmp_path, notation, expected):
    registry = Registry(Path(__file__).resolve().parents[2])
    profile = registry.get("order")
    image = "liveprobe/order@sha256:" + "a" * 64
    source = tmp_path / "source"
    source.mkdir()
    files = {"Example.java": "class Example {}"}
    (source / "Example.java").write_text(files["Example.java"])
    store = tmp_path / "provenance"
    record_receipt(store, profile, image, source, source_hashes(files))
    spec = {"containers": [{"name": "order", "image": "docker.io/" + image}]}
    pod = {"spec": spec, "status": {"containerStatuses": [{"name": "order", "imageID": notation}]}}
    result = S.workload_source({"spec": spec}, [pod], profile, store)
    assert result["source"] == expected
    if expected == "receipt_verified":
        assert result["source_snapshot_id"] == pinned_source(store, profile, image)["id"]
