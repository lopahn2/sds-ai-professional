from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sys

import pytest
from sqlalchemy import select

from app import db, visibility
from app.application import visibility as application_visibility
from app.application.settings import ApplicationSettings
from app.application.storage import HiddenIncident, Incident as ApplicationIncident, Job, Store
from app.config import AppConfig
from app.models import Action, AuditLog, CodeActionLink, Incident, OperatorCommand
from conftest import needs_db

NOW = datetime.now(timezone.utc)
BATCH = 'rr-d-visibility'


def add_core(s, iid=1):
    s.add(Incident(id=iid, fingerprint=f'dev/rr-d-{iid}', namespace='dev', workload=f'rr-d-{iid}',
                   status='handed_off', title='Retirement test', created_at=NOW, closed_at=NOW))


def add_app(s, iid='app-1'):
    s.add(ApplicationIncident(id=iid, state='handoff', created_at=NOW.timestamp() - 1, document={}))


def seed_core():
    with db.session() as s:
        add_core(s)


@pytest.fixture
def store(monkeypatch, tmp_path):
    store = Store(ApplicationSettings(database_url=f'sqlite:///{tmp_path / "app.db"}', testing=True))
    assert store.bootstrap()
    monkeypatch.setattr(visibility, '_app_store', lambda: store)
    yield store
    store.engine.dispose()


def audits(event):
    with db.session() as s:
        return list(s.scalars(select(AuditLog.detail).where(AuditLog.event == event)))


@needs_db
@pytest.mark.parametrize('blocker,key', [('reservation', 'active_links'), ('projection', 'active_links'),
    ('proposed', 'live_actions'), ('indeterminate', 'live_actions'), ('uncertain_action', 'live_actions'),
    ('command_inflight', 'live_commands'), ('rollback_inflight', 'live_commands'), ('restarted', 'live_commands')])
def test_hide_refuses_each_unsettled_effect_on_its_own(db_url, store, blocker, key):
    with db.session() as s:
        add_core(s)
        s.flush()
        if key == 'active_links':
            s.add(CodeActionLink(action_id='action', incident_id=1, application_id='child', request_sha256='digest',
                                 request={}, state='requested' if blocker == 'reservation' else 'linked',
                                 projected_status='handed_off' if blocker == 'reservation' else 'analyzing',
                                 observation='observed', created_by='operator'))
        if key == 'live_actions':
            s.add(Action(incident_id=1, type='scale', target='dev/Deployment/rr-d-1', params={}, policy_mode='auto',
                         status=blocker if blocker != 'uncertain_action' else 'failed',
                         reason='write indeterminate' if blocker == 'uncertain_action' else None))
        if key == 'live_commands':
            s.add(OperatorCommand(incident_id=1, actor='operator', instruction='Inspect progress', status='failed',
                     result={'inflight': {}} if blocker == 'command_inflight' else None,
                     rollback={'inflight': {}} if blocker == 'rollback_inflight' else None,
                     error='process_restarted_outcome_requires_inspection' if blocker == 'restarted' else None))
    result = visibility.hide(1, BATCH, 'retire', apply=True)
    assert result['refused'] and result['core_blockers'][key] == 1
    with db.session() as s:
        assert s.get(Incident, 1).hidden_at is None
    assert not audits('incidents_hidden')


@needs_db
def test_hide_rechecks_command_created_after_preview_under_core_row_lock(db_url, store, monkeypatch):
    from app.commands import CommandService

    seed_core()
    with db.session() as s:
        add_core(s, 2)
        s.flush()
        s.add(OperatorCommand(incident_id=2, actor='operator', instruction='Another target', status='planning'))
    preview = visibility._preview
    command_service = CommandService(AppConfig.model_validate({'assist': {'command_enabled': True}}), None, None)

    def start_command(*args):
        report = preview(*args)
        assert report[0]['core_blockers']['live_commands'] == 0
        command_service.create(1, 'Inspect deployment progress')
        return report

    monkeypatch.setattr(visibility, '_preview', start_command)
    result = visibility.hide(1, BATCH, 'retire', apply=True)
    assert result['refused'] and result['core_blockers']['live_commands'] == 1
    with db.session() as s:
        assert s.get(Incident, 1).hidden_at is None
    assert not audits('incidents_hidden')


@needs_db
def test_hide_rechecks_application_job_created_after_preview_under_store_mutex(db_url, store, monkeypatch):
    seed_core()
    with store.transaction() as s:
        add_app(s)
    preview = visibility._preview

    def start_job(*args):
        report = preview(*args)
        assert report[0]['application_blockers']['active_jobs'] == 0
        with store.transaction() as s:
            s.add(Job(id='job', incident_id='app-1', kind='reconcile', payload={}, idempotency_key='job',
                      status='queued', created_at=NOW.timestamp()))
        return report

    monkeypatch.setattr(visibility, '_preview', start_job)
    result = visibility.hide(1, BATCH, 'retire', apply=True)
    assert result['refused'] and result['application_blockers']['active_jobs'] == 1
    with db.session() as s, store.read() as app:
        assert s.get(Incident, 1).hidden_at is None
        assert app.get(HiddenIncident, 'app-1') is None


@needs_db
@pytest.mark.parametrize('operation,commit_lost', [('hide', False), ('unhide', False), ('hide', True), ('unhide', True)])
def test_partial_visibility_apply_replays_frozen_targets_and_audits_commits(db_url, store, monkeypatch, operation,
                                                                         commit_lost):
    seed_core()
    with store.transaction() as s:
        add_app(s)
    if operation == 'unhide':
        assert visibility.hide(2, BATCH, 'retire', apply=True)['applied']
    action = (lambda: visibility.hide(2, BATCH, 'retire', apply=True)) if operation == 'hide' else (
        lambda: visibility.unhide(BATCH, apply=True))
    event = 'incidents_hidden' if operation == 'hide' else 'incidents_unhidden'
    apply = application_visibility.apply_locked
    transaction = store.transaction
    if commit_lost:
        @contextmanager
        def lose_commit_response():
            with transaction() as s:
                yield s
            raise RuntimeError('Synthetic commit response loss')

        monkeypatch.setattr(store, 'transaction', lose_commit_response)
    else:
        def fail_write(*args):
            apply(*args)
            raise RuntimeError('Synthetic failure before Application commit')

        monkeypatch.setattr(application_visibility, 'apply_locked', fail_write)
    failed = action()
    assert failed['refused'] and failed['error'] == 'application_write_failed' and failed['retry_required']
    assert not audits(event)
    with db.session() as s, store.read() as app:
        assert (s.get(Incident, 1).hidden_batch == BATCH) == (operation == 'unhide')
        assert (app.get(HiddenIncident, 'app-1') is not None) == ((operation == 'hide') == commit_lost)
    monkeypatch.setattr(store, 'transaction', transaction)
    monkeypatch.setattr(application_visibility, 'apply_locked', apply)
    with db.session() as s:
        add_core(s, 2)
    with store.transaction() as s:
        add_app(s, 'app-late')
    completed = action()
    assert completed['applied'] and completed == action()
    assert [(row['count'], row['application']) for row in audits(event)] == [(1, 1)]
    with db.session() as s, store.read() as app:
        assert (s.get(Incident, 1).hidden_batch == BATCH) == (operation == 'hide')
        assert (app.get(HiddenIncident, 'app-1') is not None) == (operation == 'hide')
        assert s.get(Incident, 2).hidden_at is None and app.get(HiddenIncident, 'app-late') is None


def clear_application_configuration(monkeypatch):
    for key in ('APPLICATION_DATABASE_URL', 'APPLICATION_DATABASE_URL_FILE', 'APPLICATION_DATABASE_ISOLATED',
                'APPLICATION_UNIFIED_MODE', 'LIVEPROBE_UNIFIED_ENABLED', 'APPLICATION_WORKER_ENABLED',
                'APPLICATION_EXTERNAL_MODEL_WORKER'):
        monkeypatch.delenv(key, raising=False)


def test_missing_application_configuration_is_distinct_from_failed_configuration(monkeypatch, tmp_path):
    clear_application_configuration(monkeypatch)
    assert visibility._app_store() is None
    monkeypatch.setenv('APPLICATION_DATABASE_URL_FILE', str(tmp_path / 'unreadable-synthetic-db-config'))
    monkeypatch.setattr(db, 'session', lambda: pytest.fail('Core must be untouched'))
    for apply in (False, True):
        for result in (visibility.hide(1, BATCH, 'retire', apply=apply), visibility.unhide(BATCH, apply=apply)):
            assert result['application_status'] == 'unavailable'
            assert result['refused'] and not result['applied']


@needs_db
def test_unreachable_application_refuses_hide_and_unhide_before_any_core_change(db_url, store, monkeypatch):
    seed_core()
    with store.transaction() as s:
        add_app(s)
    assert visibility.hide(1, BATCH, 'retire', apply=True)['applied']
    def unreadable():
        raise OSError('Synthetic Application database failure')

    monkeypatch.setattr(store, 'read', unreadable)
    assert visibility.unhide(BATCH, apply=True)['application_status'] == 'unavailable'
    assert visibility.hide(1, 'another-batch', 'retire', apply=True)['application_status'] == 'unavailable'
    with db.session() as s:
        assert s.get(Incident, 1).hidden_batch == BATCH
    assert not audits('incidents_unhidden')


def test_application_frozen_targets_are_idempotent_under_store_mutex(store):
    with store.transaction() as s:
        add_app(s)
    with store.read() as s:
        ids, already_hidden = application_visibility.hide_targets(s, NOW.timestamp(), [])
    assert ids == ['app-1'] and already_hidden == 0
    with store.transaction() as s:
        add_app(s, 'app-late')
    for operation in ('hide', 'unhide'):
        for _ in range(2):
            with store.transaction() as s:
                rows = application_visibility.hidden_rows(s, ids)
                assert application_visibility.apply_locked(s, operation, BATCH, ids, 'retire', rows) == 1
            with store.read() as s:
                assert application_visibility.hidden_in_batch(s, BATCH) == (ids if operation == 'hide' else [])
                assert s.get(HiddenIncident, 'app-late') is None


@pytest.mark.parametrize('command', ['hide', 'unhide'])
def test_cli_dry_run_exact_apply_and_refusal_exit_status(monkeypatch, capsys, command):
    from types import SimpleNamespace
    from app import config

    inputs = ['--batch', BATCH]
    if command == 'hide':
        inputs += ['--through-id', '1', '--reason', 'retire']
    called = []
    monkeypatch.setattr(db, 'init_db', lambda url: None)
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: 'synthetic'))

    def invoke(*args, apply):
        called.append(apply)
        return {'applied': False, 'refused': True, 'error': 'incident_work_active'}

    monkeypatch.setattr(visibility, command, invoke)
    for flags in ([], ['--dry-run']):
        monkeypatch.setattr(sys, 'argv', ['visibility', command, *inputs, *flags])
        visibility.main()
        assert json.loads(capsys.readouterr().out)['refused']
    for flag, expected in (('--app', 2), ('--apply', 1)):
        monkeypatch.setattr(sys, 'argv', ['visibility', command, *inputs, flag])
        with pytest.raises(SystemExit) as exc:
            visibility.main()
        assert exc.value.code == expected
    assert called == [False, False, True]
