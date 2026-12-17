from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import event, select, text

from app import db, visibility
from app.application.settings import ApplicationSettings
from app.application.storage import HiddenIncident, Store
from app.change_models import ChangeRequest, RunnerJob
from app.commands import CommandError, CommandService
from app.config import AppConfig
from app.models import Incident, OperatorCommand, Setting
from conftest import needs_db
from test_rr_d_visibility import (BATCH, add_app, audits, clear_application_configuration,
                                  seed_core, store)

ORIGINAL_APP_STORE = visibility._app_store


def command_service():
    return CommandService(AppConfig.model_validate({'assist': {'command_enabled': True}}), None, None)


@needs_db
def test_command_creation_waits_on_incident_lock_between_visibility_commits(db_url, store, monkeypatch):
    seed_core()
    with store.transaction() as s:
        add_app(s)
    application_transaction = store.transaction
    command = command_service()

    with ThreadPoolExecutor(max_workers=1) as pool:
        attempted = []
        pids = []

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            if conn.info.get('rr_d_command') and 'FROM incidents' in statement and 'FOR UPDATE' in statement:
                pids.append(conn.connection.driver_connection.info.backend_pid)

        core_session = db.session

        def create_command():
            @contextmanager
            def command_transaction():
                with core_session() as s:
                    connection_info = s.connection().info
                    connection_info['rr_d_command'] = True
                    try:
                        yield s
                    finally:
                        connection_info.pop('rr_d_command')
                        s.rollback()

            # Roll back the test command even on the standalone D branch, which lacks A1's hidden check.
            with patch('app.commands.db', SimpleNamespace(session=command_transaction, audit=db.audit)):
                try:
                    return command.create(1, 'Inspect deployment progress')
                except CommandError as exc:
                    assert exc.status_code == 409

        @contextmanager
        def try_command_after_app_commit():
            with application_transaction() as s:
                yield s
            with store.read() as s:
                assert s.get(HiddenIncident, 'app-1').batch == BATCH
            with db.session() as s:
                assert s.get(Incident, 1).hidden_at is None
            future = pool.submit(create_command)
            attempted.append(future)
            deadline = monotonic() + 5
            with db.session() as s:
                while monotonic() < deadline and not future.done():
                    if pids and s.scalar(text('SELECT cardinality(pg_blocking_pids(:pid))'), {'pid': pids[0]}):
                        return
                    sleep(0.01)
            pytest.fail('CommandService.create did not wait for the Core incident row lock')

        event.listen(db.engine(), 'before_cursor_execute', before_cursor_execute)
        try:
            monkeypatch.setattr(store, 'transaction', try_command_after_app_commit)
            result = visibility.hide(1, BATCH, 'retire', apply=True)
            assert result['applied']
            assert len(attempted) == 1
            attempted[0].result(timeout=5)
        finally:
            event.remove(db.engine(), 'before_cursor_execute', before_cursor_execute)
    with db.session() as s:
        assert s.get(Incident, 1).hidden_batch == BATCH
        assert s.scalar(select(OperatorCommand.id)) is None


@needs_db
@pytest.mark.parametrize('legacy', [False, True])
def test_hide_retry_rechecks_new_core_work_on_frozen_targets(db_url, store, monkeypatch, legacy):
    seed_core()
    with store.transaction() as s:
        add_app(s)
    apply_locked = visibility.app_visibility.apply_locked

    def fail_write(*args):
        raise RuntimeError('Synthetic failure before Application commit')

    monkeypatch.setattr(visibility.app_visibility, 'apply_locked', fail_write)
    assert visibility.hide(1, BATCH, 'retire', apply=True)['retry_required']
    with db.session() as s:
        # Simulate work inserted by an older caller that did not check the hide journal.
        s.add(OperatorCommand(incident_id=1, actor='operator', instruction='Inspect deployment progress',
                              status='planning'))
        if legacy:
            count = visibility._write_core(s, 'hide', BATCH, [1])
            row = s.get(Setting, visibility._journal_key('hide', BATCH))
            row.value = {**row.value, 'state': 'core_committed', 'core_count': count}
    monkeypatch.setattr(visibility.app_visibility, 'apply_locked', apply_locked)
    refused = visibility.hide(1, BATCH, 'retire', apply=True)
    assert refused['error'] == 'incident_work_active' and refused['core_blockers']['live_commands'] == 1
    with store.read() as s:
        assert s.get(HiddenIncident, 'app-1') is None
    assert not audits('incidents_hidden')
    with db.session() as s:
        s.scalar(select(OperatorCommand)).status = 'succeeded'
    assert visibility.hide(1, BATCH, 'retire', apply=True)['applied']


@needs_db
@pytest.mark.parametrize('unavailable', ['missing_config', 'different_store', 'changed_targets'])
def test_first_unhide_requires_original_store_and_frozen_native_targets(db_url, store, monkeypatch, tmp_path,
                                                                       unavailable):
    seed_core()
    with store.transaction() as s:
        add_app(s)
    assert visibility.hide(1, BATCH, 'retire', apply=True)['applied']
    hide_audit = audits('incidents_hidden')
    with db.session() as s:
        inc = s.get(Incident, 1)
        core_marker = (inc.hidden_batch, inc.hidden_at, inc.updated_at)
    with store.read() as s:
        inc = s.get(HiddenIncident, 'app-1')
        app_marker = (inc.batch, inc.hidden_at, inc.reason)
    alternative = None
    if unavailable == 'missing_config':
        clear_application_configuration(monkeypatch)
        monkeypatch.setattr(visibility, '_app_store', ORIGINAL_APP_STORE)
    elif unavailable == 'different_store':
        alternative = Store(ApplicationSettings(database_url=f'sqlite:///{tmp_path / "other.db"}', testing=True))
        assert alternative.bootstrap()
        with alternative.transaction() as s:
            add_app(s)
            s.add(HiddenIncident(incident_id='app-1', batch=BATCH, hidden_at=1, reason='retire'))
        monkeypatch.setattr(visibility, '_app_store', lambda: alternative)
    else:
        with store.transaction() as s:
            add_app(s, 'app-extra')
            s.add(HiddenIncident(incident_id='app-extra', batch=BATCH, hidden_at=1, reason='retire'))

    try:
        for apply in (False, True):
            refused = visibility.unhide(BATCH, apply=apply)
            assert refused['refused'] and not refused['applied']
            assert refused['error'] == ('application_visibility_batch_changed' if unavailable == 'changed_targets'
                                        else 'application_unavailable')
        with db.session() as s:
            inc = s.get(Incident, 1)
            assert (inc.hidden_batch, inc.hidden_at, inc.updated_at) == core_marker
            assert s.get(Setting, visibility._journal_key('unhide', BATCH)) is None
        with store.read() as s:
            inc = s.get(HiddenIncident, 'app-1')
            assert (inc.batch, inc.hidden_at, inc.reason) == app_marker
        assert not audits('incidents_unhidden')
        assert audits('incidents_hidden') == hide_audit
    finally:
        if alternative is not None:
            with alternative.read() as s:
                assert s.get(HiddenIncident, 'app-1').batch == BATCH
            alternative.engine.dispose()


@needs_db
@pytest.mark.parametrize('job_status', [None, 'queued', 'claimed'])
def test_hide_refuses_legacy_change_or_build_job_in_isolation(db_url, store, job_status):
    seed_core()
    with db.session() as s:
        change = ChangeRequest(incident_id=1, system='test', service='rr-d-1', namespace_origin='dev',
                               status='awaiting_build' if job_status is None else 'build_failed', created_by='test')
        s.add(change)
        s.flush()
        if job_status is not None:
            s.add(RunnerJob(change_id=change.id, kind='build', status=job_status))
    result = visibility.hide(1, BATCH, 'retire', apply=True)
    assert result['error'] == 'incident_work_active'
    assert {key: count for key, count in result['core_blockers'].items() if count} == {
        'live_changes' if job_status is None else 'live_runner_jobs': 1,
    }
    with db.session() as s:
        assert s.get(Incident, 1).hidden_at is None
    assert not audits('incidents_hidden')
