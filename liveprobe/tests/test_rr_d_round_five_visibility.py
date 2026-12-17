from contextlib import closing
from datetime import timedelta
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import make_url

from app import config, db, main, visibility
from app.application.settings import ApplicationSettings
from app.application.storage import HiddenIncident, Incident as ApplicationIncident, Job, Store
from app.models import CodeActionLink, Incident, Setting, WorkflowRun
from conftest import TEST_DB_ADMIN, needs_db
from test_premature_handoff import REASSESS, seed
from test_rr_d_legacy_visibility import DEPLOYED_BATCH, assert_legacy_batch_untouched, legacy_batch
from test_rr_d_round_four_reassess import reassess_http
from test_rr_d_unified_create import BODY, HUMAN, PREFIX, retire, unified
from test_rr_d_visibility import BATCH, add_app, audits, seed_core, store


def test_store_identity_binds_resolved_relations_and_excludes_password():
    url = make_url('postgresql+psycopg://test:synthetic@127.0.0.1:55432/liveprobe_application_test')
    application = SimpleNamespace(engine=SimpleNamespace(url=url))

    def identity(marker_schema):
        session = Mock()
        session.connection.return_value.connection.driver_connection.info = SimpleNamespace(host='127.0.0.1',
                                                                                            port=55432)
        session.execute.side_effect = [
            Mock(one=Mock(return_value=('127.0.0.1', 55432, 'liveprobe_application_test', 'test', 'test',
                                        'shared, original', ['pg_catalog', 'shared', 'original']))),
            Mock(scalars=Mock(return_value=['shared', marker_schema, 'shared', 'shared'])),
        ]
        return visibility.app_visibility.store_identity(application, session)

    original = identity('original')
    assert original != identity('shared')
    application.engine.url = url.set(password='different-synthetic')
    assert original == identity('original')


@needs_db
def test_unhide_refuses_identical_markers_on_another_postgres_search_path(db_url, monkeypatch):
    name = 'liveprobe_application_rr_d_' + uuid4().hex
    admin = create_engine(TEST_DB_ADMIN, isolation_level='AUTOCOMMIT')
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    url = make_url(TEST_DB_ADMIN).set(database=name)
    stores = []
    original_store = create_engine(url)
    try:
        with original_store.begin() as conn:
            conn.execute(text('CREATE SCHEMA rr_d_original'))
            conn.execute(text('CREATE SCHEMA rr_d_other'))
        for schema in ('rr_d_original', 'rr_d_other'):
            configured = url.update_query_dict({'options': f'-c search_path={schema}'})
            application = Store(ApplicationSettings(database_url=configured.render_as_string(hide_password=False),
                                                    isolated_database=True, testing=True))
            stores.append(application)
            assert application.bootstrap()
            with application.transaction() as s:
                add_app(s)
        original, other = stores
        monkeypatch.setattr(visibility, '_app_store', lambda: original)
        seed_core()
        assert visibility.hide(1, BATCH, 'retire', apply=True)['applied']
        with original.read() as s:
            marker = s.get(HiddenIncident, 'app-1')
            expected = (marker.batch, marker.hidden_at, marker.reason)
        with other.transaction() as s:
            s.add(HiddenIncident(incident_id='app-1', batch=expected[0], hidden_at=expected[1], reason=expected[2]))

        monkeypatch.setattr(visibility, '_app_store', lambda: other)
        for apply in (False, True):
            report = visibility.unhide(BATCH, apply=apply)
            assert report['refused'] and not report['applied']
        for application in stores:
            with application.read() as s:
                marker = s.get(HiddenIncident, 'app-1')
                assert (marker.batch, marker.hidden_at, marker.reason) == expected
        with db.session() as s:
            assert s.get(Incident, 1).hidden_batch == BATCH
            assert s.get(Setting, visibility._journal_key('unhide', BATCH)) is None
        assert not audits('incidents_unhidden')
        monkeypatch.setattr(visibility, '_app_store', lambda: original)
        assert visibility.unhide(BATCH, apply=True)['applied']
    finally:
        for application in stores:
            if application.engine is not None:
                application.engine.dispose()
        original_store.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


@needs_db
def test_legacy_unhide_cli_requires_adoption(db_url, legacy_batch, monkeypatch, capsys):
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: db_url))
    for mode in ('--dry-run', '--apply'):
        monkeypatch.setattr(sys, 'argv', ['visibility', 'unhide', '--batch', DEPLOYED_BATCH, mode])
        if mode == '--apply':
            with pytest.raises(SystemExit) as exc:
                visibility.main()
            assert exc.value.code == 1
        else:
            visibility.main()
        report = json.loads(capsys.readouterr().out)
        assert report['refused'] and not report['applied']
        assert report['error'] == 'legacy_adoption_required'
        assert 'adopt-legacy' in report['application_message']
        assert_legacy_batch_untouched(legacy_batch)


@needs_db
def test_core_write_failure_blocks_http_reassess_and_hide_retry_completes(db_url, store, reassess_http):
    client, executed = reassess_http
    iid = seed('handed_off', legacy=True)
    with store.transaction() as s:
        add_app(s)
    engine = db.engine()
    writes = []

    def fail_after_update(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE incidents SET ') and 'hidden_at=' in statement:
            writes.append(cursor.rowcount)
            raise RuntimeError('Synthetic failure after the Core visibility UPDATE')

    event.listen(engine, 'after_cursor_execute', fail_after_update)
    try:
        failed = visibility.hide(iid, BATCH, 'retire', apply=True)
    finally:
        event.remove(engine, 'after_cursor_execute', fail_after_update)
    assert writes == [1]
    assert failed['error'] == 'completion_record_failed' and failed['retry_required']
    with db.session() as s, store.read() as app:
        assert app.get(HiddenIncident, 'app-1').batch == BATCH
        assert s.get(Incident, iid).hidden_at is None
        journal = s.get(Setting, visibility._journal_key('hide', BATCH)).value
        assert journal['state'] == 'application_committed' and journal['core_ids'] == [iid]

    blocked = client.post(f'/api/incidents/{iid}/reassess', json=REASSESS)
    assert blocked.status_code == 409 and blocked.json()['detail'] == 'incident_hide_incomplete'
    with db.session() as s:
        assert s.get(Incident, iid).status == 'handed_off'
        assert list(s.scalars(select(WorkflowRun.phase).where(WorkflowRun.incident_id == iid))) == ['handed_off']
    assert not executed
    assert not audits('incidents_hidden')

    result = visibility.hide(iid, BATCH, 'retire', apply=True)
    assert result['applied'] and (result['core_hidden'], result['application_hidden']) == (1, 1)
    with db.session() as s:
        assert s.get(Setting, visibility._journal_key('hide', BATCH)).value['state'] == 'complete'
        assert s.get(Incident, iid).hidden_batch == BATCH
    assert len(audits('incidents_hidden')) == 1
    assert visibility.unhide(BATCH, apply=True)['applied']
    assert client.post(f'/api/incidents/{iid}/reassess', json=REASSESS).status_code == 200
    assert len(executed) == 1


@needs_db
@pytest.mark.parametrize('explicit', [False, True])
def test_partial_hide_refuses_unified_intake_replay(unified, monkeypatch, explicit):
    harness, service = unified
    application = service.control.store
    with closing(TestClient(main.app, base_url='http://liveprobe.localhost',
                            headers={**HUMAN, 'X-LiveProbe-Client': 'dashboard'})) as client:
        def post():
            if explicit:
                return client.post('/api/unified/incidents', json={**BODY, 'request_id': 'rr-d-partial-123'})
            return harness.client.post(PREFIX + '/incidents', json=BODY, headers=HUMAN)

        assert post().status_code == 201
        with db.session() as s:
            iid, child_id = s.execute(select(CodeActionLink.incident_id, CodeActionLink.application_id)).one()
            created_at = s.get(Incident, iid).created_at
        with application.transaction() as s:
            child = s.get(ApplicationIncident, child_id)
            child.state = 'failed'
            child.created_at = (created_at + timedelta(seconds=1)).timestamp()
            for job in s.scalars(select(Job).where(Job.incident_id == child_id)):
                job.status = 'completed'
        service.sync_one(iid)

        def fail_core(*args):
            raise RuntimeError('Synthetic Core write failure')

        with monkeypatch.context() as patch:
            patch.setattr(visibility, '_write_core', fail_core)
            assert visibility.hide(iid, BATCH, 'retire', apply=True)['retry_required']
        blocked = post()
        assert blocked.status_code == 409
        response = blocked.json()
        assert (response['detail'] if explicit else response)['code'] == 'incident_hide_incomplete'
        with db.session() as s, application.read() as app:
            assert list(s.scalars(select(Incident.id))) == [iid]
            assert list(app.scalars(select(Job.incident_id))) == [child_id]
        assert visibility.hide(iid, BATCH, 'retire', apply=True)['applied']


@needs_db
def test_partial_hide_of_older_root_preserves_the_newest_visible_replay(unified, monkeypatch):
    harness, service = unified

    def post():
        return harness.client.post(PREFIX + '/incidents', json=BODY, headers=HUMAN)

    first = post()
    assert first.status_code == 201
    first_child = first.json()['id']
    with db.session() as s:
        first_root = s.scalar(select(CodeActionLink.incident_id).where(CodeActionLink.application_id == first_child))
    retire(service, first_root, first_child, BATCH)
    second = post()
    assert second.status_code == 201 and second.json()['id'] != first_child
    assert visibility.unhide(BATCH, apply=True)['applied']

    def fail_core(*args):
        raise RuntimeError('Synthetic Core write failure')

    with monkeypatch.context() as patch:
        patch.setattr(visibility, '_write_core', fail_core)
        assert visibility.hide(first_root, 'rr-d-second-hide', 'retire', apply=True)['retry_required']
    replay = post()
    assert replay.status_code == 201 and replay.json()['id'] == second.json()['id']
    assert visibility.hide(first_root, 'rr-d-second-hide', 'retire', apply=True)['applied']
