import ast
import copy
import errno
import json
import os
import stat
import subprocess
from collections import Counter, defaultdict, deque
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from kubernetes import client
from urllib3 import HTTPResponse

from app import mixed_remediation
from app.change_api import ReleaseKube
from app.config import AppConfig
from app.k8s import Kube
from app.kube_transport import MutationTransport
from app.operator_kube import OperatorKube
from app.rollback_controller import undo_json
from app.runtime_fencing import template_fingerprint
from conftest import mk_dep
from test_p15_commands import cm, operation
from test_rollback_controller import APPROVED, SAFE, resources


VALUE = "상태 😀 <ready>&\u2028\u2029"
WIRE_VALUE = '"상태 😀 \\u003cready\\u003e\\u0026\\u2028\\u2029"'.encode()


# Each JSON Patch sender must import and call the shared transport or encoder.
# The core wire tests below and the runner wire tests cover the emitted bytes.
_JSON_PATCH_SENDERS = {
    "app/actions.py": (("kube_transport", "MutationTransport", "self._transport.guarded"),),
    "app/change_api.py": (("kube_transport", "MutationTransport", "MutationTransport.install"),),
    "app/kube_transport.py": (("json_patch", "encode_json_patch", "encode_json_patch"),),
    "app/operator_kube.py": (("kube_transport", "MutationTransport", "MutationTransport.install"),),
    "app/rollback_controller.py": (("kube_transport", "MutationTransport", "MutationTransport.install"),),
    "application_runner/deploy.py": (
        ("kube_transport", "MutationTransport", "MutationTransport.install"),
        ("json_patch", "encode_json_patch", "encode_json_patch"),
    ),
}
_MERGE_PATCH_SENDERS = {"app/secret_writer.py": "application/merge-patch+json"}
# Qualified scope, syntactic callee, and number of PATCH calls at that site.
_PATCH_CALL_SITES = {
    "app/actions.py": (
        ("SafeActionKube.patch_deployment_json", "self._call", 1),
        ("SafeActionKube.patch_configmap_json", "self._call", 1),
    ),
    "app/change_api.py": (("ReleaseKube.patch_image", "self.api_client.call_api", 1),),
    "app/kube_transport.py": (("MutationTransport.request", "send", 1),),
    "app/operator_kube.py": (("OperatorKube.mutate", "self.dynamic.patch", 1),),
    "app/rollback_controller.py": (("undo_json", "apps.patch_namespaced_deployment", 1),),
    "app/secret_writer.py": (("SecretWriter._patch", "send", 1),),
    "application_runner/deploy.py": (
        ("KubeTransport._call", "self.api.call_api", 1),
        ("KubeTransport._patch", "self._call", 1),
        ("Deployer.deploy", "patch", 3),
        ("Deployer.release_confirmed", "self.transport.patch", 1),
    ),
}

# Use the SDK's generated method names to include cluster-scoped calls such as
# patch_node without confusing application methods such as patch_image for SDK calls.
_SDK_PATCH_METHODS = {
    method
    for api in vars(client).values()
    if isinstance(api, type) and api.__module__.startswith("kubernetes.client.api.")
    for method in dir(api)
    if method.startswith("patch_")
}
_REQUEST_RECEIVERS = {
    "pool_manager", "_pool", "rest_client", "dynamic",
    "DynamicClient", "PoolManager", "ProxyManager", "RESTClientObject",
}
_SCOPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _read_tracked_source(repository, path):
    # Resolve each component from an open directory so a tracked path replaced
    # by a symlink cannot lead the scan into local data.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as opened:
            folder = os.open(repository, directory_flags)
            opened.callback(os.close, folder)
            for component in path.parts[:-1]:
                folder = os.open(component, directory_flags, dir_fd=folder)
                opened.callback(os.close, folder)
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            opened.callback(os.close, descriptor)
            if stat.S_ISREG(os.fstat(descriptor).st_mode):
                with os.fdopen(descriptor, encoding="utf-8", closefd=False) as source:
                    return source.read()
    except OSError as exc:
        if exc.errno not in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
            raise


def _product_sources(repository):
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "liveprobe"], cwd=repository)
    sources = {}
    for entry in tracked.split(b"\0"):
        if not entry:
            continue
        path = Path(os.fsdecode(entry))
        if path.suffix != ".py" or any(
            part in {"test", "tests"} or part.startswith("test_") or part.endswith("_tests")
            for part in path.parts[1:]
        ):
            continue
        source = _read_tracked_source(repository, path)
        if source is not None:
            sources[path.relative_to("liveprobe").as_posix()] = source
    return sources


def _expression_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        receiver = node.value.func if isinstance(node.value, ast.Call) else node.value
        parent = _expression_name(receiver)
        return f"{parent}.{node.attr}" if parent else node.attr
    if (isinstance(node, ast.Call) and _expression_name(node.func) == "getattr"
            and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)):
        parent = _expression_name(node.args[0])
        attribute = node.args[1].value
        return f"{parent}.{attribute}" if parent else attribute
    return ""


def _aliases(nodes):
    aliases = defaultdict(set)
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if (isinstance(value, ast.Call)
                    and _expression_name(value.func).split(".")[-1] in _REQUEST_RECEIVERS):
                value = value.func
            name = _expression_name(value)
            if name:
                for target in targets:
                    aliases[_expression_name(target)].add(name)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                if item.asname:
                    aliases[item.asname].add(item.name)
    return aliases


def _alias_names(name, aliases):
    pending = [name]
    seen = set()
    while pending:
        name = pending.pop()
        if not name or name in seen:
            continue
        seen.add(name)
        yield name
        pending.extend(aliases.get(name, ()))


def _references(expression, aliases):
    for name in _alias_names(_expression_name(expression), aliases):
        yield name
        receiver, dot, attribute = name.rpartition(".")
        if dot:
            yield from (f"{alias}.{attribute}" for alias in _alias_names(receiver, aliases) if alias != receiver)


def _patch_invocation(expression, args, keywords, aliases):
    for reference in _references(expression, aliases):
        parts = reference.split(".")
        name = parts[-1]
        if (name in _SDK_PATCH_METHODS or name.startswith("patch_namespaced_")
                or (name in {"patch", "PATCH"} and len(parts) > 1)
                or (name.startswith("patch") and "transport" in parts[:-1])):
            return True
        if name not in {"_call", "call_api", "request", "urlopen"}:
            continue
        position = 1 if name in {"_call", "call_api"} else 0
        method = next((kw.value for kw in keywords if kw.arg == "method"),
                      args[position] if len(args) > position else None)
        if isinstance(method, ast.Constant):
            if isinstance(method.value, str) and method.value.upper() == "PATCH":
                return True
        elif name == "call_api" or _REQUEST_RECEIVERS.intersection(parts[:-1]):
            # A Kubernetes transport forwarding a verb can carry PATCH even
            # when the caller supplies the method as a variable.
            return True
    return False


def _patch_calls(nodes):
    aliases = _aliases(nodes)
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        if _patch_invocation(node.func, node.args, node.keywords, aliases) or any(
            # SafeActionKube passes the bound SDK method into its guard wrapper.
            _patch_invocation(arg, node.args[index + 1:], node.keywords, aliases)
            for index, arg in enumerate(node.args)
        ) or any(
            _patch_invocation(kw.value, (), node.keywords, aliases)
            for kw in node.keywords
        ):
            yield node


def _local_nodes(scope):
    for node in ast.iter_child_nodes(scope):
        if not isinstance(node, _SCOPES):
            yield node
            yield from _local_nodes(node)


def _merge_media(call, nodes):
    content_type = next((kw.value for kw in call.keywords if kw.arg == "content_type"), None)
    if isinstance(content_type, ast.Constant):
        return {content_type.value}
    headers = next((kw.value for kw in call.keywords if kw.arg in {"headers", "header_params"}), None)
    if isinstance(headers, ast.Name):
        scopes = (list(_local_nodes(node)) for node in nodes if isinstance(node, _SCOPES))
        local_nodes = next(scope for scope in scopes if call in scope)
        definitions = [
            node.value for node in local_nodes if isinstance(node, (ast.Assign, ast.AnnAssign))
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, ast.Name) and target.id == headers.id and node.lineno < call.lineno
        ]
        headers = definitions[0] if len(definitions) == 1 else None
    if isinstance(headers, ast.Dict):
        return {
            value.value for key, value in zip(headers.keys, headers.values)
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value.lower() == "content-type"
            and isinstance(value, ast.Constant)
        }
    return set()


def _call_scopes(tree):
    scopes = {}

    def visit(node, names=()):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names = (*names, node.name)
        elif isinstance(node, ast.Lambda):
            names = (*names, "<lambda>")
        if isinstance(node, ast.Call):
            scopes[node] = ".".join(names) or "<module>"
        for child in ast.iter_child_nodes(node):
            visit(child, names)

    visit(tree)
    return scopes


def _assert_json_patch_inventory(sources, json_senders=_JSON_PATCH_SENDERS, merge_senders=_MERGE_PATCH_SENDERS,
                                 patch_sites=_PATCH_CALL_SITES):
    trees = {path: ast.parse(source, filename=path) for path, source in sources.items()}
    nodes_by_path = {path: list(ast.walk(tree)) for path, tree in trees.items()}
    calls_by_path = {path: list(_patch_calls(nodes)) for path, nodes in nodes_by_path.items()}
    discovered = {path for path, calls in calls_by_path.items() if calls}
    covered = set(json_senders) | set(merge_senders)
    if discovered != covered:
        raise AssertionError({
            "uncovered": sorted(discovered - covered),
            "stale coverage": sorted(covered - discovered),
        })

    actual = Counter()
    for path, calls in calls_by_path.items():
        scopes = _call_scopes(trees[path])
        actual.update((path, scopes[call], _expression_name(call.func)) for call in calls)
    expected = Counter({(path, scope, callee): count
                        for path, sites in patch_sites.items() if path in covered
                        for scope, callee, count in sites})
    if actual != expected:
        def describe(counts):
            return [(*site, count) for site, count in sorted(counts.items())]

        raise AssertionError({"uncovered call sites": describe(actual - expected),
                              "stale call sites": describe(expected - actual)})

    for path, checks in json_senders.items():
        nodes = nodes_by_path[path]
        for module, imported, call in checks:
            assert any(
                isinstance(node, ast.ImportFrom)
                and (node.module, node.level) in {(module, 1), (f"app.{module}", 0), (f"liveprobe.app.{module}", 0)}
                and any(alias.name == imported for alias in node.names)
                for node in nodes
            ), (path, module, imported)
            assert any(
                isinstance(node, ast.Call) and _expression_name(node.func) == call
                for node in nodes
            ), (path, call)

    for path, media_type in merge_senders.items():
        for call in calls_by_path[path]:
            assert _merge_media(call, nodes_by_path[path]) == {media_type}, (path, call.lineno, media_type)


def test_product_json_patch_senders_have_wire_coverage():
    repository = Path(__file__).resolve().parents[2]
    _assert_json_patch_inventory(_product_sources(repository))


@pytest.mark.parametrize("location", ["new-function", "existing-function"])
def test_inventory_rejects_extra_patch_in_listed_source(location):
    repository = Path(__file__).resolve().parents[2]
    sources = _product_sources(repository)
    path = "app/change_api.py"
    if location == "new-function":
        sources[path] += "\ndef rogue(client, path):\n    client.call_api(path, 'PATCH')\n"
    else:
        original = "                self.api_client.call_api(path, 'PATCH', body=body,\n"
        assert sources[path].count(original) == 1
        sources[path] = sources[path].replace(
            original, "                self.api_client.call_api(path, 'PATCH')\n" + original
        )
    with pytest.raises(AssertionError) as exc:
        _assert_json_patch_inventory(sources)
    site = ("rogue", "client.call_api") if location == "new-function" else (
        "ReleaseKube.patch_image", "self.api_client.call_api"
    )
    assert exc.value.args[0] == {
        "uncovered call sites": [(path, *site, 1)], "stale call sites": []
    }


@pytest.mark.parametrize(("extra_call", "callee"), [
    ("self._call(path, 'PATCH', ops)", "self._call"),
    ("self.transport.patch_deploy(path, ops)", "self.transport.patch_deploy"),
], ids=["runner-call-wrapper", "runner-transport-wrapper"])
def test_inventory_rejects_extra_runner_wrapper_in_registered_function(extra_call, callee):
    path = "application_runner/synthetic.py"
    source = f"""class Runner:
    def send(self, path, ops):
        self.transport.patch(path, ops)
        {extra_call}
"""
    with pytest.raises(AssertionError) as exc:
        _assert_json_patch_inventory(
            {path: source}, json_senders={path: ()}, merge_senders={},
            patch_sites={path: (("Runner.send", "self.transport.patch", 1),)},
        )
    assert exc.value.args[0] == {
        "uncovered call sites": [(path, "Runner.send", callee, 1)], "stale call sites": []
    }


def test_product_inventory_reads_only_git_listed_source(tmp_path, monkeypatch):
    product = tmp_path / "liveprobe"
    product.mkdir()
    (tmp_path / ".gitignore").write_text("liveprobe/ignored.py\n", encoding="utf-8")
    tracked = product / "tracked source.py"
    tracked.write_text("# tracked source", encoding="utf-8")
    (product / "untracked.py").write_text("# untracked source", encoding="utf-8")
    (product / "ignored.py").write_text("# ignored source", encoding="utf-8")
    (product / "tests").mkdir()
    (product / "tests/helper.py").write_text("# tracked test", encoding="utf-8")
    (product / "application_tests").mkdir()
    (product / "application_tests/helper.py").write_text("# tracked application test", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.py").write_text("# untracked external source", encoding="utf-8")
    (product / "linked.py").symlink_to(outside / "outside.py")
    (product / "redirected").symlink_to(outside, target_is_directory=True)

    def tracked_paths(command, *, cwd):
        assert command == ["git", "ls-files", "-z", "--", "liveprobe"]
        assert cwd == tmp_path
        return (b"liveprobe/tracked source.py\0liveprobe/tests/helper.py\0"
                b"liveprobe/application_tests/helper.py\0liveprobe/linked.py\0"
                b"liveprobe/redirected/outside.py\0")

    monkeypatch.setattr(subprocess, "check_output", tracked_paths)
    real_open = os.open
    opened_files = []

    def record_open(path, flags, **options):
        if not flags & os.O_DIRECTORY:
            opened_files.append(path)
            assert flags & os.O_NOFOLLOW
        return real_open(path, flags, **options)

    monkeypatch.setattr(os, "open", record_open)
    assert _product_sources(tmp_path) == {tracked.name: "# tracked source"}
    assert opened_files == [tracked.name, "linked.py"]


@pytest.mark.parametrize("sender", [
    # These calls previously needed a media type or an operation marker to be noticed.
    """def send(client):
    transmit = client.pool_manager.request
    return transmit('PATCH', raw_header='Content-Type: application/JSON-PATCH+JSON', body=[])
""",
    """def send(client):
    transmit = client.pool_manager.request
    return transmit("PATCH", body=[{"op": "replace", "path": "/x", "value": 1}])
""",
    """def send(apps):
    return apps.patch_namespaced_deployment("example", "dev", [{"op": "copy", "from": "/a", "path": "/b"}])
""",
    """def send(core, ops):
    return core.patch_node("example", body=ops)
""",
    """def send(client, path, ops):
    return client.call_api(path, "PATCH", body=ops)
""",
    """def send(client, path, ops):
    issue = client.call_api
    return issue(resource_path=path, method="PATCH", body=ops)
""",
    """def send(dynamic, resource, ops):
    return dynamic.patch(resource, body=ops)
""",
    """def send(dynamic, path, ops):
    return dynamic.request(method="patch", path=path, body=ops)
""",
    """def send(client, path, ops):
    pool = client.rest_client.pool_manager
    transmit = pool.request
    return transmit(method="PATCH", url=path, body=ops)
""",
    """def send(client, path, ops):
    return client.rest_client.pool_manager.request("PATCH", path, body=ops)
""",
    """def send(client, verb, path, ops):
    issue = getattr(client.rest_client.pool_manager, "request")
    return issue(verb, path, body=ops)
""",
], ids=["raw-alias-with-media", "raw-alias-with-replace", "sdk-copy", "sdk-cluster-scoped",
        "call-api-positional", "call-api-keyword-alias", "dynamic-patch", "dynamic-request",
        "raw-pool-alias-with-passed-ops", "raw-request", "raw-getattr-forwarded-method"])
def test_inventory_rejects_unlisted_sender(sender):
    rogue = "app/unlisted_sender.py"
    with pytest.raises(AssertionError) as exc:
        _assert_json_patch_inventory({rogue: sender}, json_senders={}, merge_senders={})
    assert exc.value.args[0] == {"uncovered": [rogue], "stale coverage": []}


def test_inventory_ignores_get_requests_and_patch_data():
    source = """def read(client, path):
    transmit = client.rest_client.pool_manager.request
    doc = client.call_api(path, method="GET")
    client._call(path, "GET")
    transmit("GET", path)
    return {"doc": doc, "delta": [{"op": "add", "line": "synthetic diff"}]}
"""
    _assert_json_patch_inventory({"app/reader.py": source}, json_senders={}, merge_senders={})


def test_inventory_requires_merge_media_on_the_patch_call():
    source = """def read(client, path):
    headers = {"Content-Type": "application/merge-patch+json"}
    return client.pool_manager.request("GET", path, headers=headers)

def send(client, path, ops, headers):
    return client.pool_manager.request("PATCH", path, headers=headers, body=ops)
"""
    path = "app/merge_sender.py"
    with pytest.raises(AssertionError, match="application/merge-patch"):
        _assert_json_patch_inventory({path: source}, json_senders={},
                                     merge_senders={path: "application/merge-patch+json"},
                                     patch_sites={path: (("send", "client.pool_manager.request", 1),)})


@pytest.fixture
def wire(monkeypatch):
    calls = []
    responses = defaultdict(deque)

    def request(_pool, method, url, *, headers, body=None, **kwargs):
        path = urlsplit(url).path
        calls.append((method, path, headers, body, kwargs))
        return HTTPResponse(status=200, headers={"Content-Type": "application/json"},
                            body=json.dumps(responses[method, path].popleft()).encode())

    monkeypatch.setattr("urllib3.PoolManager.request", request)
    monkeypatch.setenv("NO_PROXY", "*")
    return calls, responses


def assert_wire_patch(call, path, expected, *, single_attempt=True):
    method, actual_path, headers, body, options = call
    assert (method, actual_path) == ("PATCH", path)
    assert headers["Content-Type"] == "application/json-patch+json"
    assert isinstance(body, bytes) and WIRE_VALUE in body
    assert json.loads(body) == expected
    if single_attempt:
        assert options["retries"] is False and options["redirect"] is False
    else:
        assert "retries" not in options and "redirect" not in options


@pytest.mark.parametrize("target", ["deployment", "configmap", "mixed"])
def test_core_safe_executor_preserves_test_leaf_bytes(wire, tmp_path, monkeypatch, target):
    calls, responses = wire
    dep = mk_dep("inventory", 2, SAFE)
    dep["metadata"].update(namespace="dev", uid="uid-1", resourceVersion="1")
    dep["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/part-of"] = "liveprobe-target"
    dep["spec"]["template"]["metadata"]["annotations"] = {"note": VALUE}
    observer = SimpleNamespace(client=client, get_deployment=lambda *_: dep)
    token = tmp_path / "token"
    token.write_text("synthetic-token")
    executor = Kube.executor(observer, str(token), cfg=AppConfig(target_namespaces=["dev"]))

    if target == "configmap":
        path = "/api/v1/namespaces/dev/configmaps/settings"
        field = "/data/mode"
        send = executor.patch_configmap_json
        name = "settings"
        changed = cm(data={"mode": "new"})
        changed["metadata"]["namespace"] = "dev"
        responses["PATCH", path].append(changed)
    else:
        path = "/apis/apps/v1/namespaces/dev/deployments/inventory"
        field = "/spec/template/metadata/annotations/note"
        send = executor.patch_deployment_json
        name = "inventory"
        responses["PATCH", path].append(dep)

    conditions = []
    if target == "mixed":
        binding = {"uid": "uid-1", "image": SAFE, "service": "inventory",
                   "application_id": "test-app", "release_id": "test-release"}
        monkeypatch.setattr(mixed_remediation, "dev_target", lambda *_: binding)
        control = SimpleNamespace(store=SimpleNamespace(transaction=nullcontext))
        send = mixed_remediation.DevTarget(executor, control, {}, binding).patch_deployment_json
        conditions = [
            {"op": "test", "path": "/metadata/uid", "value": "uid-1"},
            {"op": "test", "path": "/metadata/resourceVersion", "value": "1"},
            {"op": "test", "path": "/spec/template/spec/containers/0/image", "value": SAFE},
        ]

    ops = [{"op": "test", "path": field, "value": VALUE},
           {"op": "replace", "path": field, "value": "new"}]
    with executor._core.api_client:
        send("dev", name, ops)
    assert len(calls) == 1
    assert_wire_patch(calls[0], path, conditions + ops)


def test_core_dynamic_operator_sends_compatible_json_patch(wire):
    calls, responses = wire
    before = cm()
    after = cm(data={"mode": VALUE})
    path = "/api/v1/namespaces/sandbox/configmaps/settings"
    responses["GET", "/api/v1"].append({"kind": "APIResourceList", "groupVersion": "v1", "resources": [
        {"name": "configmaps", "kind": "ConfigMap", "namespaced": True}]})
    responses["PATCH", path].append(after)
    guard_checkpoints = []

    def guard():
        guard_checkpoints.append(len(calls))

    with client.ApiClient(client.Configuration(host="https://synthetic.invalid")) as api:
        operator = OperatorKube(api)
        assert isinstance(api.rest_client.pool_manager, MutationTransport)
        assert operator._transport is api.rest_client.pool_manager
        out = operator.mutate(operation(), before, after, dry_run=True, request_guard=guard)
    assert out == after
    assert guard_checkpoints == [0, 1]
    assert_wire_patch(calls[-1], path, [
        {"op": "test", "path": "/metadata/uid", "value": "uid-1"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "1"},
        {"op": "replace", "path": "/data/mode", "value": VALUE},
    ])


def test_core_rollback_controller_sends_compatible_json_patch(wire):
    calls, responses = wire
    dep, rs = resources()
    dep["spec"]["template"]["spec"]["containers"][0]["image"] = VALUE
    rs["metadata"]["ownerReferences"][0]["apiVersion"] = "apps/v1"
    rs["spec"]["selector"] = dep["spec"]["selector"]
    path = "/apis/apps/v1/namespaces/liveprobe-target/deployments/inventory"
    responses["GET", path].append(dep)
    responses["GET", "/apis/apps/v1/namespaces/liveprobe-target/replicasets"].append({"items": [rs]})
    responses["PATCH", path].append(dep)
    with client.ApiClient(client.Configuration(host="https://synthetic.invalid")) as api:
        out = undo_json(client.AppsV1Api(api), api, "inventory", APPROVED, 2, "inventory-old")
    assert out["to_images"] == [SAFE]
    assert_wire_patch(calls[-1], path, [
        {"op": "test", "path": "/metadata/resourceVersion", "value": "11"},
        {"op": "test", "path": "/spec/template/spec/containers/0/image", "value": VALUE},
        {"op": "replace", "path": "/spec/template/spec/containers/0/image", "value": SAFE},
    ], single_attempt=False)


def test_core_release_template_test_uses_compatible_leaf_bytes(wire, tmp_path, monkeypatch):
    calls, responses = wire
    token = tmp_path / "token"
    token.write_text("synthetic-token")
    dep = mk_dep("inventory", 2, "old")
    dep["metadata"].update(uid="uid-1", resourceVersion="7")
    dep["spec"]["template"]["metadata"]["annotations"] = {"note": VALUE}
    updated = copy.deepcopy(dep)
    updated["spec"]["template"]["spec"]["containers"][0]["image"] = "new"
    path = "/apis/apps/v1/namespaces/dev/deployments/inventory"
    responses["GET", path].extend([dep, updated])
    responses["PATCH", path].append(updated)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "synthetic.invalid")
    release = ReleaseKube(str(token))
    try:
        out = release.patch_image("dev", "inventory", "old", "new", "7", expected_uid="uid-1",
                                  template_sha256=template_fingerprint(dep))
    finally:
        release.close()
    assert out == {"write_outcome": "written", "reconciled": False}
    assert [method for method, *_ in calls] == ["GET", "PATCH", "GET"]
    assert_wire_patch(calls[1], path, [
        {"op": "test", "path": "/metadata/uid", "value": "uid-1"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "7"},
        {"op": "test", "path": "/spec/template", "value": dep["spec"]["template"]},
        {"op": "test", "path": "/spec/template/spec/containers/0/image", "value": "old"},
        {"op": "replace", "path": "/spec/template/spec/containers/0/image", "value": "new"},
    ])
