from copy import deepcopy

import pytest
from sqlalchemy import event, select

from app import db, visibility
from app.application.storage import HiddenIncident
from app.models import AuditLog, Incident, Setting
from conftest import needs_db
from test_rr_d_legacy_visibility import APP_IDS, CORE_IDS, DEPLOYED_BATCH, legacy_batch, legacy_history
from test_rr_d_visibility import BATCH, add_app, add_core, audits, seed_core, store


def _snapshot(application):
    with db.session() as s, application.read() as app:
        return (
            s.execute(select(Incident.id, Incident.hidden_batch, Incident.hidden_at).order_by(Incident.id)).all(),
            s.execute(select(Setting.key, Setting.value).order_by(Setting.key)).all(),
            s.execute(select(AuditLog.event, AuditLog.detail).order_by(AuditLog.id)).all(),
            app.execute(select(HiddenIncident.incident_id, HiddenIncident.batch, HiddenIncident.hidden_at,
                               HiddenIncident.reason).order_by(HiddenIncident.incident_id)).all(),
        )


def _move_application_marker(application, source, destination):
    with application.transaction() as app:
        marker = app.get(HiddenIncident, source)
        app.add(HiddenIncident(incident_id=destination, batch=marker.batch, hidden_at=marker.hidden_at,
                               reason=marker.reason))
        app.delete(marker)


@needs_db
@pytest.mark.parametrize('target', ['core', 'application'])
def test_legacy_adoption_rechecks_independent_ids_after_preview(db_url, legacy_batch, legacy_history, target):
    preview = visibility.adopt_legacy(DEPLOYED_BATCH, apply=False, **legacy_history)
    assert not preview['refused'] and not preview['applied']
    if target == 'core':
        with db.session() as s:
            replacement = CORE_IDS[-2] + 1
            add_core(s, replacement)
            s.flush()
            original = s.get(Incident, CORE_IDS[0])
            other = s.get(Incident, replacement)
            other.hidden_at, other.hidden_batch = original.hidden_at, original.hidden_batch
            original.hidden_at = original.hidden_batch = None
        error = 'visibility_targets_changed'
    else:
        with legacy_batch.transaction() as app:
            add_app(app, 'replacement-app')
        _move_application_marker(legacy_batch, APP_IDS[0], 'replacement-app')
        error = 'application_visibility_batch_changed'

    before = _snapshot(legacy_batch)
    refused = visibility.adopt_legacy(DEPLOYED_BATCH, apply=True, **legacy_history)
    assert refused['error'] == error and not refused['applied']
    assert _snapshot(legacy_batch) == before
    assert not audits('incidents_unhidden')


@needs_db
def test_adopted_unhide_refuses_a_replaced_id_then_restores_only_frozen_ids(db_url, legacy_batch, legacy_history):
    adopted = visibility.adopt_legacy(DEPLOYED_BATCH, apply=True, **legacy_history)
    assert adopted['applied']
    with legacy_batch.transaction() as app:
        add_app(app, 'replacement-app')
    _move_application_marker(legacy_batch, APP_IDS[0], 'replacement-app')

    before = _snapshot(legacy_batch)
    assert visibility.unhide(DEPLOYED_BATCH, apply=False)['error'] == 'application_visibility_batch_changed'
    assert visibility.unhide(DEPLOYED_BATCH, apply=True)['error'] == 'application_visibility_batch_changed'
    assert _snapshot(legacy_batch) == before

    _move_application_marker(legacy_batch, 'replacement-app', APP_IDS[0])
    with legacy_batch.transaction() as app:
        app.add(HiddenIncident(incident_id='replacement-app', batch='later-batch', hidden_at=1, reason='Later hide'))
    assert visibility.unhide(DEPLOYED_BATCH, apply=True)['applied']
    with db.session() as s, legacy_batch.read() as app:
        progress = s.get(Setting, visibility._journal_key('unhide', DEPLOYED_BATCH)).value
        assert progress['core_ids'] == CORE_IDS and progress['app_ids'] == APP_IDS
        assert not visibility._core_hidden_in_batch(s, DEPLOYED_BATCH)
        assert not visibility.app_visibility.hidden_in_batch(app, DEPLOYED_BATCH)
        assert app.get(HiddenIncident, 'replacement-app').batch == 'later-batch'
    assert audits('incidents_unhidden') == [dict(batch=DEPLOYED_BATCH, count=len(CORE_IDS), application=len(APP_IDS))]


@needs_db
def test_unhide_retries_after_core_update_rolls_back_with_application_committed(db_url, store):
    seed_core()
    with store.transaction() as app:
        add_app(app)
    assert visibility.hide(2, BATCH, 'Retire', apply=True)['applied']
    key = visibility._journal_key('unhide', BATCH)
    updates = []

    def fail_after_update(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE incidents SET ') and 'hidden_at=' in statement:
            updates.append(cursor.rowcount)
            raise RuntimeError('Synthetic failure after the Core visibility UPDATE')

    engine = db.engine()
    event.listen(engine, 'after_cursor_execute', fail_after_update)
    try:
        refused = visibility.unhide(BATCH, apply=True)
    finally:
        event.remove(engine, 'after_cursor_execute', fail_after_update)
    assert updates == [1]
    assert refused['error'] == 'completion_record_failed' and refused['retry_required']
    with db.session() as s, store.read() as app:
        progress = deepcopy(s.get(Setting, key).value)
        assert progress['state'] == 'application_committed'
        assert (progress['core_ids'], progress['app_ids']) == ([1], ['app-1'])
        assert s.get(Incident, 1).hidden_batch == BATCH
        assert app.get(HiddenIncident, 'app-1') is None
    assert not audits('incidents_unhidden')

    with db.session() as s:
        add_core(s, 2)
        s.flush()
        later = s.get(Incident, 2)
        later.hidden_at, later.hidden_batch = s.get(Incident, 1).hidden_at, 'later-batch'
    with store.transaction() as app:
        add_app(app, 'later-app')
        app.add(HiddenIncident(incident_id='later-app', batch='later-batch', hidden_at=1, reason='Later hide'))

    completed = visibility.unhide(BATCH, apply=True)
    assert completed['applied'] and completed == visibility.unhide(BATCH, apply=True)
    assert audits('incidents_unhidden') == [dict(batch=BATCH, count=1, application=1)]
    with db.session() as s, store.read() as app:
        journal = s.get(Setting, key).value
        assert journal['state'] == 'complete'
        assert (journal['core_ids'], journal['app_ids']) == (progress['core_ids'], progress['app_ids'])
        assert s.get(Incident, 1).hidden_at is None and s.get(Incident, 1).hidden_batch is None
        assert s.get(Incident, 2).hidden_batch == 'later-batch'
        assert app.get(HiddenIncident, 'app-1') is None
        assert app.get(HiddenIncident, 'later-app').batch == 'later-batch'
