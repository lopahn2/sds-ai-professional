"""Package B tests for the named-Pod RBAC and websocket exit boundary."""
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha1
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import shutil
import socket
import subprocess
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from kubernetes import client
from websocket import ABNF, WebSocket

from app import dependency_exec
from app.config import Settings
from app.dependency_exec import DependencyError, KubeExec

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "deploy/environments/liveprobe-config.yaml"


def renderer():
    spec = importlib.util.spec_from_file_location("dependency_rbac", ROOT / "scripts/gen-dependency-rbac.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rbac_is_limited_to_registered_names_inside_same_namespace():
    registry = yaml.safe_load(CONFIG.read_text())
    generator = renderer()
    manifests = generator.render(registry)
    assert manifests.keys() == {generator.MANIFEST, generator.ENVIRONMENT_MANIFEST}
    for path, manifest in manifests.items():
        assert path.read_text() == manifest
    roles = [doc for manifest in manifests.values() for doc in yaml.safe_load_all(manifest) if doc["kind"] == "Role"]
    pods_by_namespace = {}
    for service in registry["autonomy"]["dependency_services"]:
        pods_by_namespace.setdefault(service["namespace"], set()).add(service["pod_name"])
    assert pods_by_namespace == {
        "liveprobe-data": {"trade-db-0", "business-db-0", "delivery-db-0"},
        "dev": {"shop-db-0", "shop-db-node-0", "shop-db-node-1", "shop-db-node-2"},
    }
    assert sorted(role["metadata"]["namespace"] for role in roles) == sorted(pods_by_namespace)
    for role in roles:
        assert {(tuple(rule["resources"]), tuple(rule["verbs"])) for rule in role["rules"]} == {
            (("pods",), ("get",)), (("pods/exec",), ("get", "create")),
        }
        for rule in role["rules"]:
            assert set(rule["resourceNames"]) == pods_by_namespace[role["metadata"]["namespace"]]
            assert "unregistered-db-0" not in rule["resourceNames"]
    with pytest.raises(SystemExit, match="exact pod_name"):
        renderer().documents({"autonomy": {"dependency_services": [{"namespace": "liveprobe-data"}]}})
    with pytest.raises(SystemExit, match="protected namespaces"):
        renderer().documents({"autonomy": {"dependency_services": [{"namespace": "kube-system", "pod_name": "db-0"}]}})


def test_rendered_overlay_mounts_token_of_named_pod_executor():
    kubectl = shutil.which("kubectl")
    assert kubectl, "kubectl is required for local Kustomize rendering"
    rendered = subprocess.run([kubectl, "kustomize", str(ROOT / "deploy/overlays/rancher-desktop")],
                              check=True, capture_output=True, text=True).stdout
    resources = {(r["kind"], r["metadata"].get("namespace"), r["metadata"]["name"]): r
                 for r in yaml.safe_load_all(rendered)}
    dep = resources["Deployment", "liveprobe-system", "liveprobe-api"]["spec"]["template"]["spec"]
    api = next(c for c in dep["containers"] if c["name"] == "api")
    mount = next(m for m in api["volumeMounts"] if m["name"] == "dependency-executor")
    volume = next(v["secret"] for v in dep["volumes"] if v["name"] == mount["name"])
    assert mount["readOnly"]
    assert mount["mountPath"] + "/" + volume["items"][0]["path"] == Settings.model_fields[
        "dependency_executor_token_file"].default
    assert volume["items"] == [{"key": "token", "path": "token"}]
    assert not volume.get("optional", False)
    token = resources["Secret", "liveprobe-system", volume["secretName"]]
    assert token["type"] == "kubernetes.io/service-account-token"
    role = resources["Role", "liveprobe-data", "liveprobe-dependency-executor"]
    binding = resources["RoleBinding", "liveprobe-data", "liveprobe-dependency-executor"]
    assert role["metadata"]["namespace"] == binding["metadata"]["namespace"] == "liveprobe-data"
    assert binding["roleRef"]["name"] == role["metadata"]["name"]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "namespace": token["metadata"]["namespace"],
                                    "name": token["metadata"]["annotations"]["kubernetes.io/service-account.name"]}]


def test_pod_lookup_is_named_get_only():
    def named_get(name, namespace, *, _request_timeout):
        assert (name, namespace) == ("trade-db-0", "liveprobe-data")
        return SimpleNamespace(metadata=SimpleNamespace(name=name, uid="uid", labels={}, deletion_timestamp=None),
                               status=SimpleNamespace(phase="Running",
                                                      conditions=[SimpleNamespace(type="Ready", status="True")]))

    assert KubeExec(SimpleNamespace(read_namespaced_pod=named_get)).pods("liveprobe-data", "trade-db-0") == {
        "name": "trade-db-0", "uid": "uid", "labels": {}, "deleting": False, "phase": "Running", "pod_ip": None,
        "ready": True,
    }


EXEC = ("liveprobe-data", "trade-db-0", "postgres", ["safe-command", "arg 2"])
SUCCESS = b'{"status":"Success"}'
FAILURE = b'{"status":"Failure","reason":"NonZeroExitCode","details":{"causes":[{"reason":"ExitCode","message":"1"}]}}'


@pytest.fixture
def websocket_peer(monkeypatch):
    config = client.Configuration(host="https://127.0.0.1:6443", api_key={"authorization": "Bearer synthetic"})
    api = client.CoreV1Api(client.ApiClient(config))
    transport = KubeExec(api)
    calls = []
    with ThreadPoolExecutor(max_workers=1) as workers:
        left, right = socket.socketpair()
        with left, right:
            right.settimeout(2)

            def connect(host, port, configuration, deadline):
                assert (host, port, configuration) == ("127.0.0.1", 6443, config)
                assert not calls
                calls.append(deadline)
                return left

            monkeypatch.setattr(dependency_exec, "_exec_tls_socket", connect)
            yield transport, workers, right, calls


def read_upgrade(peer):
    raw = b""
    while not raw.endswith(b"\r\n\r\n"):
        data = peer.recv(4096)
        assert data
        raw += data
    request, *headers = raw.decode().split("\r\n")
    method, url, version = request.split(" ")
    assert (method, version) == ("GET", "HTTP/1.1")
    target = urlsplit(url)
    assert target.path == "/api/v1/namespaces/liveprobe-data/pods/trade-db-0/exec"
    args = parse_qs(target.query)
    assert args["command"] == EXEC[-1] and args["stdin"] == ["False"]
    return {key.lower(): value for key, value in (line.split(": ", 1) for line in headers if line)}


def answer_upgrade(peer):
    headers = read_upgrade(peer)
    # Header field names are case-insensitive, but the handshake key's value is not.
    accept = b64encode(sha1((headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
    peer.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 b"Sec-WebSocket-Protocol: v4.channel.k8s.io\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")


def send_frame(peer, data, opcode=ABNF.OPCODE_BINARY):
    frame = ABNF.create_frame(data, opcode)
    frame.mask_value = 0
    peer.sendall(frame.format())


@pytest.mark.parametrize("status,output,broken,error", [
    (None, b"partial", False, "exec_exit_status_missing"),
    (SUCCESS, b"x" * 200_001, False, "exec_output_limit"),
    (None, b"", True, "exec_exit_status_unconfirmed"),
    (b"malformed status", b"partial", False, "exec_exit_status_unconfirmed"),
    (SUCCESS, b"complete", False, None),
    (FAILURE, b"", False, None),
])
def test_exec_requires_explicit_exit_status_and_complete_stdout(websocket_peer, status, output, broken, error):
    transport, workers, peer, calls = websocket_peer
    result = workers.submit(transport.run, *EXEC)
    answer_upgrade(peer)
    if output:
        send_frame(peer, b"\x01" + output)
    if broken:
        peer.close()
    elif len(output) <= 200_000:
        if status is not None:
            send_frame(peer, b"\x03" + status)
        send_frame(peer, b"", opcode=ABNF.OPCODE_CLOSE)
    if error:
        with pytest.raises(DependencyError, match=error):
            result.result(timeout=2)
    else:
        assert result.result(timeout=2) == (1 if status == FAILURE else 0, output.decode())
    assert len(calls) == 1


def test_exec_timeout_is_not_a_success(websocket_peer, monkeypatch):
    transport, workers, peer, calls = websocket_peer
    monkeypatch.setattr(dependency_exec, "EXEC_TIMEOUT", 0.3)
    result = workers.submit(transport.run, *EXEC)
    answer_upgrade(peer)
    # A readable socket with a partial frame still needs a deadline in the frame parser.
    peer.sendall(b"\x82\x07\x01part")
    with pytest.raises(DependencyError, match="exec_timed_out"):
        result.result(timeout=2)
    assert peer.recv(1) == b"" and len(calls) == 1


def test_guarded_exec_cannot_send_after_the_product_deadline_during_tls(websocket_peer, monkeypatch):
    transport, workers, peer, calls = websocket_peer
    deadline = 2_000_000_000.25
    clock = SimpleNamespace(time=lambda: deadline - 1, monotonic=dependency_exec.time.monotonic)
    transport.evaluation_deadline = deadline
    connect = dependency_exec._exec_tls_socket

    def slow_tls(*args):
        sock = connect(*args)
        clock.time = lambda: deadline
        return sock

    monkeypatch.setattr(dependency_exec, "time", clock)
    monkeypatch.setattr(dependency_exec, "_exec_tls_socket", slow_tls)
    result = workers.submit(transport.run, *EXEC, before_send=lambda: None)
    with pytest.raises(DependencyError, match="skipped_after_deadline"):
        result.result(timeout=2)
    assert peer.recv(1) == b"" and len(calls) == 1


@pytest.mark.parametrize("timeout_kwargs,expected_error", [
    pytest.param({}, "exec_timed_out", id="default"),
    pytest.param({"timeout": 3.0}, None, id="extended"),
])
def test_exec_timeout_override_accepts_late_exit_frame(websocket_peer, monkeypatch, timeout_kwargs, expected_error):
    transport, workers, peer, calls = websocket_peer
    now = 100.0
    monkeypatch.setattr(dependency_exec, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(dependency_exec, "EXEC_TIMEOUT", 1.0)
    connect = WebSocket.connect

    def connect_then_deliver_exit(ws, *args, **kwargs):
        nonlocal now
        connect(ws, *args, **kwargs)
        # Queue the same frames after the upgrade, two seconds into each call.
        now += 2.0
        send_frame(peer, b"\x03" + SUCCESS)
        send_frame(peer, b"", opcode=ABNF.OPCODE_CLOSE)

    monkeypatch.setattr(WebSocket, "connect", connect_then_deliver_exit)
    result = workers.submit(transport.run, *EXEC, **timeout_kwargs)
    answer_upgrade(peer)
    if expected_error:
        with pytest.raises(DependencyError, match=expected_error):
            result.result(timeout=2)
    else:
        assert result.result(timeout=2) == (0, "")
    assert len(calls) == 1
