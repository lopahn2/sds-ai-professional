from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic, sleep
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app import db, main, visibility
from app.application.storage import HiddenIncident
from app.config import AppConfig
from app.models import Incident, WorkflowRun
from conftest import needs_db
from test_premature_handoff import REASSESS, seed
from test_rr_d_visibility import BATCH, add_app, store


@pytest.fixture
def reassess_http(operator_gateway, monkeypatch):
    executed = []
    engine = SimpleNamespace(cfg=AppConfig(), reassess_read_only=lambda *args: executed.append(args))
    monkeypatch.setitem(main.STATE, 'engine', engine)
    client = TestClient(main.app, base_url='http://liveprobe.localhost', headers={'X-LiveProbe-Client': 'dashboard'})
    try:
        yield client, executed
    finally:
        client.close()


def _assert_reassessment_refused(iid, response, executed):
    assert response.status_code == 409 and response.json()['detail'] == 'incident_hidden'
    assert not executed
    with db.session() as s:
        incident = s.get(Incident, iid)
        assert incident.hidden_batch == BATCH and incident.status == 'handed_off'
        assert 'reassessments' not in incident.handoff
        assert list(s.scalars(select(WorkflowRun.phase).where(WorkflowRun.incident_id == iid))) == ['handed_off']


@needs_db
def test_reassess_http_refuses_an_already_hidden_incident(db_url, store, reassess_http):
    client, executed = reassess_http
    iid = seed('handed_off', legacy=True)
    assert visibility.hide(iid, BATCH, 'Retire', apply=True)['applied']

    response = client.post(f'/api/incidents/{iid}/reassess', json=REASSESS)

    _assert_reassessment_refused(iid, response, executed)


@needs_db
def test_reassess_http_waits_for_hide_then_refuses_without_a_new_run(db_url, store, reassess_http, monkeypatch):
    client, executed = reassess_http
    iid = seed('handed_off', legacy=True)
    with store.transaction() as s:
        add_app(s)
    transaction = store.transaction
    engine = db.engine()
    pids = []
    previously_loaded = []

    def keep_loaded_incident(session, obj):
        # Keep the route's initial unlocked read in the identity map until its locking read refreshes it.
        if isinstance(obj, Incident) and obj.id == iid:
            previously_loaded.append((obj, obj.hidden_at))

    def capture_waiter(conn, cursor, statement, parameters, context, executemany):
        if 'FROM incidents' in statement and 'FOR UPDATE' in statement:
            pids.append(conn.connection.driver_connection.info.backend_pid)

    with ThreadPoolExecutor(max_workers=1) as pool:
        requests = []

        @contextmanager
        def begin_reassessment_after_application_commit():
            with transaction() as s:
                yield s
            with store.read() as s:
                assert s.get(HiddenIncident, 'app-1').batch == BATCH
            event.listen(engine, 'before_cursor_execute', capture_waiter)
            event.listen(Session, 'loaded_as_persistent', keep_loaded_incident)
            request = pool.submit(client.post, f'/api/incidents/{iid}/reassess', json=REASSESS)
            requests.append(request)
            deadline = monotonic() + 5
            with db.session() as s:
                while monotonic() < deadline and not request.done():
                    if pids and s.scalar(text('SELECT cardinality(pg_blocking_pids(:pid))'), {'pid': pids[0]}):
                        return
                    sleep(0.01)
            pytest.fail('The reassessment request did not wait on the incident row lock')

        monkeypatch.setattr(store, 'transaction', begin_reassessment_after_application_commit)
        try:
            assert visibility.hide(iid, BATCH, 'Retire', apply=True)['applied']
            [request] = requests
            response = request.result(timeout=5)
        finally:
            if event.contains(engine, 'before_cursor_execute', capture_waiter):
                event.remove(engine, 'before_cursor_execute', capture_waiter)
                event.remove(Session, 'loaded_as_persistent', keep_loaded_incident)
    [(_, original_hidden_at)] = previously_loaded
    assert original_hidden_at is None
    _assert_reassessment_refused(iid, response, executed)
