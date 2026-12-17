"""The model-only process uses the existing durable claim. No external runner or HTTP server is started."""
from dataclasses import replace
import errno
import json
import os
import socket
import stat
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from app.application import model_worker
from app.application.control import ControlPlane
from app.application.main import create_app
from app.application.settings import ApplicationSettings
from app.application.worker import AnalysisWorker
from test_core_analysis import SyntheticTransport
from test_core_support import Harness, PREFIX


def test_runtime_settings_are_from_the_running_model_worker(tmp_path, monkeypatch):
    from app.config import AppConfig

    monkeypatch.setenv("APPLICATION_ANALYST_MODEL", "gpt-6.2-sol")
    settings = ApplicationSettings.from_env()
    cfg = AppConfig()
    ready = Event()
    path = tmp_path / "settings.sock"
    listening = None

    class LocalServer:
        def __init__(self, address, handler):
            assert address == str(path)
            self.stopping = Event()
            self.handler = handler

        def __enter__(self):
            nonlocal listening
            path.touch()
            listening = self
            return self

        def __exit__(self, *_):
            nonlocal listening
            listening = None

        def serve_forever(self, poll_interval):
            self.stopping.wait()

        def shutdown(self):
            self.stopping.set()

    monkeypatch.setattr(model_worker, "UnixStreamServer", LocalServer)

    def query():
        client, listener = socket.socketpair()
        with client:
            with listener:
                listening.handler(listener, None, listening)
            with client.makefile() as stream:
                return json.load(stream)

    with model_worker.serve_runtime_settings(settings, ready, path, scoring_config=cfg):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert query() == {"ready": False}
        ready.set()
        initial = query()
        assert initial["ready"] and len(initial["settings_digest"]) == 64
        monkeypatch.setenv("APPLICATION_ANALYST_MODEL", "gpt-6.2-astra")
        assert query() == initial
    assert listening is None and not path.exists()
    with model_worker.serve_runtime_settings(ApplicationSettings.from_env(), ready, path, scoring_config=cfg):
        assert query()["settings_digest"] != initial["settings_digest"]
    cfg.router.throughput_weight += 0.1
    with model_worker.serve_runtime_settings(settings, ready, path, scoring_config=cfg):
        assert query()["settings_digest"] != initial["settings_digest"]


@pytest.mark.parametrize("stale", [True, False])
def test_runtime_server_recovers_an_owned_stale_socket_without_removing_a_live_one(monkeypatch, stale):
    path = Mock()
    path.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=os.geteuid(), st_dev=1, st_ino=2)
    server = object()
    bind = Mock(side_effect=[OSError(errno.EADDRINUSE, "in use"), server])
    connection = Mock()
    if stale:
        connection.connect.side_effect = ConnectionRefusedError
    transport = Mock()
    transport.__enter__ = Mock(return_value=connection)
    transport.__exit__ = Mock(return_value=None)
    monkeypatch.setattr(model_worker, "UnixStreamServer", bind)
    monkeypatch.setattr(model_worker.socket, "socket", Mock(return_value=transport))
    if stale:
        assert model_worker._settings_server(path, Mock()) is server
        path.unlink.assert_called_once()
    else:
        with pytest.raises(OSError, match="in use"):
            model_worker._settings_server(path, Mock())
        path.unlink.assert_not_called()


def test_model_only_reuses_claim_without_runner_or_api_credentials(tmp_path, monkeypatch):
    harness = Harness()
    try:
        iid = harness.seed_source()
        scoped = replace(harness.settings, identity_file=None, machine_identity_file=None,
                         worker_enabled=True, codex_home=str(tmp_path), github_read_token_file=None)
        login = tmp_path/'auth.json'
        login.touch(mode=0o600)
        control = ControlPlane(harness.app.state.store, scoped, lambda: harness.now)
        transport = SyntheticTransport(level=2)
        worker = AnalysisWorker(control, transport)
        stop = Event()
        class Once:
            def run_once(self):
                try:
                    assert worker.run_once()
                finally:
                    stop.set()
        monkeypatch.setattr(model_worker, 'cli_configured', lambda _: True)
        model_worker.run(control, stop, worker=Once(), marker=tmp_path/'ready')
        assert [call['role'] for call in transport.calls] == ['classifier','analyst','specialist','critic','verifier','patch']
        assert harness.detail(iid)['state'] == 'test_build_queued'
        assert not worker.run_once() and not (tmp_path/'ready').exists()
        # A current model pulse never impersonates the host runner's independent identity.
        assert model_worker.observed(control.store, harness.now)
        assert not model_worker.observed(control.store, harness.now + model_worker.FRESH_SECONDS)
        assert not control.runner_recent('qa')
        api = create_app(replace(scoped, worker_enabled=False, external_model_worker=True, codex_home=None),
                         clock=lambda: harness.now)
        client = TestClient(api)
        try:
            checks = client.get(PREFIX+'/readyz').json()['checks']
            assert checks['model'] and not checks['machine_identity']
        finally:
            client.close()
            api.state.store.engine.dispose()
    finally:
        harness.close()
