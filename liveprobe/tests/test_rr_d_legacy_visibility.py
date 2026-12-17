from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import config, db, visibility
from app.application.storage import HiddenIncident, Incident as ApplicationIncident, Store
from app.application.settings import ApplicationSettings
from app.change_models import ChangeRequest
from app.models import Incident, Setting
from conftest import needs_db
from test_rr_d_visibility import add_core, audits, clear_application_configuration, seed_core, store

DEPLOYED_BATCH = 'd1-20261128'
DEPLOYED_THROUGH_ID = 1802
DEPLOYED_CORE_COUNT = 1739
DEPLOYED_APP_COUNT = 11
CREATED_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)
HIDDEN_AT = CREATED_AT + timedelta(days=1)
REASON = 'Retire incidents before the stage-card rebuild'
CORE_IDS = [*range(1, DEPLOYED_CORE_COUNT), DEPLOYED_THROUGH_ID]
APP_IDS = [f'app-legacy-{i:02}' for i in range(DEPLOYED_APP_COUNT)]


@pytest.fixture
def legacy_batch(store):
    """Use the original CLI's rows and audit fields, with the deployed batch sizes and status counts."""
    states = ['handed_off'] * 1421 + ['resolved'] * 220 + ['closed'] * 60 + ['recovery_review'] * 23 + ['failed'] * 15
    with db.session() as s:
        s.add_all(Incident(id=iid, fingerprint=f'dev/legacy-{iid}', namespace='dev', workload=f'legacy-{iid}',
                           status=state, title='Legacy incident', created_at=CREATED_AT, updated_at=CREATED_AT,
                           closed_at=None if state == 'recovery_review' else CREATED_AT,
                           hidden_at=HIDDEN_AT, hidden_batch=DEPLOYED_BATCH)
                  for iid, state in zip(CORE_IDS, states, strict=True))
        add_core(s, DEPLOYED_THROUGH_ID + 1)
        db.audit(s, 'operator', 'incidents_hidden', None, batch=DEPLOYED_BATCH, through_id=DEPLOYED_THROUGH_ID,
                 count=DEPLOYED_CORE_COUNT, reason=REASON, application=DEPLOYED_APP_COUNT)
    with store.transaction() as s:
        for iid in [*APP_IDS, 'app-other-batch']:
            s.add(ApplicationIncident(id=iid, state='handoff', created_at=CREATED_AT.timestamp() - 1, document={}))
            batch = DEPLOYED_BATCH if iid in APP_IDS else 'other-batch'
            # The legacy CLI took a separate wall-clock timestamp for each marker.
            marker_time = HIDDEN_AT.timestamp() + (APP_IDS.index(iid) + 1) / 1000 if iid in APP_IDS else 0
            s.add(HiddenIncident(incident_id=iid, batch=batch, hidden_at=marker_time, reason=REASON))
    return store


@pytest.fixture
def legacy_history(legacy_batch):
    """Supply the independent fixture inventory and the original store fingerprint before restore."""
    return {'legacy_application_store': visibility.app_visibility.store_identity(legacy_batch),
            'legacy_targets': {'batch': DEPLOYED_BATCH, 'core_ids': CORE_IDS[::-1], 'app_ids': APP_IDS[::-1]}}


def assert_legacy_batch_untouched(store):
    with db.session() as s, store.read() as app:
        assert s.get(Setting, visibility._journal_key('hide', DEPLOYED_BATCH)) is None
        assert s.get(Setting, visibility._journal_key('unhide', DEPLOYED_BATCH)) is None
        assert all(row.hidden_batch == DEPLOYED_BATCH and row.hidden_at is not None
                   for row in s.scalars(select(Incident).where(Incident.id.in_(CORE_IDS))))
        assert visibility.app_visibility.hidden_in_batch(app, DEPLOYED_BATCH) == APP_IDS
    assert not audits('incidents_unhidden')


@needs_db
def test_legacy_unhide_cli_restores_the_deployed_batch_and_freezes_targets(db_url, legacy_batch, legacy_history,
                                                                        monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: db_url))
    record = tmp_path / 'ops-record.json'
    record.write_text(json.dumps(legacy_history['legacy_targets']))
    before = datetime.now(timezone.utc)
    for mode in ('--dry-run', '--apply'):
        monkeypatch.setattr(sys, 'argv', ['visibility', 'adopt-legacy', '--batch', DEPLOYED_BATCH,
                                         '--legacy-application-store', legacy_history['legacy_application_store'],
                                         '--legacy-targets', str(record), mode])
        visibility.main()
        report = json.loads(capsys.readouterr().out)
        assert not report['refused'] and report['applied'] == (mode == '--apply')
        assert (report['core'], report['application']) == (DEPLOYED_CORE_COUNT, DEPLOYED_APP_COUNT)
        if mode == '--dry-run':
            assert_legacy_batch_untouched(legacy_batch)
    with db.session() as s, legacy_batch.read() as app:
        adopted = s.get(Setting, visibility._journal_key('hide', DEPLOYED_BATCH)).value
        assert adopted['state'] == 'complete' and adopted['core_ids'] == CORE_IDS and adopted['app_ids'] == APP_IDS
        assert before <= datetime.fromisoformat(adopted['adopted_at']) <= datetime.now(timezone.utc)
        assert adopted['adopted_at'] == report['adopted_at']
        assert s.get(Incident, 1).hidden_batch == DEPLOYED_BATCH
        assert visibility.app_visibility.hidden_in_batch(app, DEPLOYED_BATCH) == APP_IDS
    assert not audits('incidents_unhidden') and len(audits('incidents_hidden')) == 1
    assert visibility.adopt_legacy(DEPLOYED_BATCH, apply=True, **legacy_history)['error'] == 'legacy_batch_already_journaled'
    monkeypatch.setattr(sys, 'argv', ['visibility', 'unhide', '--batch', DEPLOYED_BATCH, '--apply'])
    visibility.main()
    report = json.loads(capsys.readouterr().out)
    assert report['applied']
    assert visibility.unhide(DEPLOYED_BATCH, apply=True) == report
    assert audits('incidents_unhidden') == [dict(batch=DEPLOYED_BATCH, count=DEPLOYED_CORE_COUNT,
                                               application=DEPLOYED_APP_COUNT)]
    with db.session() as s, legacy_batch.read() as app:
        progress = s.get(Setting, visibility._journal_key('unhide', DEPLOYED_BATCH)).value
        assert progress['state'] == 'complete' and progress['core_ids'] == CORE_IDS and progress['app_ids'] == APP_IDS
        assert all(row.hidden_batch is None and row.hidden_at is None and row.updated_at == row.created_at
                   for row in s.scalars(select(Incident).where(Incident.id.in_(CORE_IDS))))
        assert s.get(Incident, DEPLOYED_THROUGH_ID + 1).hidden_at is None
        assert visibility.app_visibility.hidden_in_batch(app, DEPLOYED_BATCH) == []
        assert app.get(HiddenIncident, 'app-other-batch') is not None


@needs_db
@pytest.mark.parametrize('problem', ['missing_config', 'empty_store', 'different_marker', 'another_store'])
def test_legacy_unhide_refuses_when_the_application_store_cannot_be_verified(db_url, legacy_batch, legacy_history,
                                                                           monkeypatch, tmp_path, problem):
    alternative = None
    history = dict(legacy_history)
    if problem == 'missing_config':
        clear_application_configuration(monkeypatch)
        monkeypatch.setattr(visibility, '_app_store', lambda: None)
    else:
        alternative = Store(ApplicationSettings(database_url=f'sqlite:///{tmp_path / "other.db"}', testing=True))
        assert alternative.bootstrap()
        if problem != 'empty_store':
            with alternative.transaction() as s:
                for iid in APP_IDS:
                    s.add(ApplicationIncident(id=iid, state='handoff', created_at=CREATED_AT.timestamp(), document={}))
                    s.add(HiddenIncident(incident_id=iid, batch=DEPLOYED_BATCH, hidden_at=HIDDEN_AT.timestamp(),
                                         reason='Different audit reason' if problem == 'different_marker' else REASON))
        if problem != 'another_store':
            history['legacy_application_store'] = visibility.app_visibility.store_identity(alternative)
        monkeypatch.setattr(visibility, '_app_store', lambda: alternative)
    expected = {'missing_config': 'application_unavailable', 'empty_store': 'application_visibility_batch_changed',
                'different_marker': 'application_visibility_batch_changed',
                'another_store': 'application_visibility_store_changed'}
    try:
        for apply in (False, True):
            refused = visibility.adopt_legacy(DEPLOYED_BATCH, apply=apply, **history)
            assert refused['refused'] and not refused['applied']
            assert refused['error'] == expected[problem]
        assert_legacy_batch_untouched(legacy_batch)
    finally:
        if alternative is not None:
            alternative.engine.dispose()


@needs_db
def test_legacy_unhide_rejects_inconsistent_core_markers_before_writing(db_url, legacy_batch):
    with db.session() as s:
        s.get(Incident, 1).hidden_at = None
    for apply in (False, True):
        assert visibility.unhide(DEPLOYED_BATCH, apply=apply)['error'] == 'visibility_targets_changed'
    with db.session() as s:
        assert s.get(Incident, 1).hidden_batch == DEPLOYED_BATCH
        assert s.get(Incident, 2).hidden_at is not None
        assert s.get(Setting, visibility._journal_key('unhide', DEPLOYED_BATCH)) is None
    with legacy_batch.read() as s:
        assert visibility.app_visibility.hidden_in_batch(s, DEPLOYED_BATCH) == APP_IDS
    assert not audits('incidents_unhidden')


@needs_db
def test_legacy_unhide_retries_after_application_commit_response_is_lost(db_url, legacy_batch, legacy_history,
                                                                        monkeypatch):
    assert visibility.adopt_legacy(DEPLOYED_BATCH, apply=True, **legacy_history)['applied']
    transaction = legacy_batch.transaction

    @contextmanager
    def lose_response():
        with transaction() as s:
            yield s
        raise RuntimeError('Synthetic missing commit response')

    monkeypatch.setattr(legacy_batch, 'transaction', lose_response)
    first = visibility.unhide(DEPLOYED_BATCH, apply=True)
    assert first['retry_required'] and first['error'] == 'application_write_failed'
    with db.session() as s, legacy_batch.read() as app:
        assert s.get(Incident, 1).hidden_batch == DEPLOYED_BATCH
        assert visibility.app_visibility.hidden_in_batch(app, DEPLOYED_BATCH) == []
        assert s.get(Setting, visibility._journal_key('unhide', DEPLOYED_BATCH)).value['state'] == 'prepared'
    assert not audits('incidents_unhidden')
    monkeypatch.setattr(legacy_batch, 'transaction', transaction)
    assert visibility.unhide(DEPLOYED_BATCH, apply=True)['applied']
    assert [(row['count'], row['application']) for row in audits('incidents_unhidden')] == [(1739, 11)]


@needs_db
@pytest.mark.parametrize('stage', ['dev', 'stg', 'prd'])
def test_hide_refuses_unconfirmed_legacy_stage_rollback_in_isolation(db_url, store, stage):
    seed_core()
    failed = {'status': 'failed', 'verification': {'ok': False}, 'reverted': False,
              'rollback': {'ok': False, 'status': '미확정', 'error': '원복 상태를 확정하지 못했습니다. 사람이 확인해야 합니다.'},
              'error': '단계 검증 실패'}
    with db.session() as s:
        s.add(ChangeRequest(incident_id=1, system='test', service='rr-d-1', namespace_origin='dev',
                            status=f'{stage}_failed', stages={stage: failed}, error='단계 검증 실패', created_by='test'))
    result = visibility.hide(1, 'rollback-test', 'retire', apply=True)
    assert result['error'] == 'incident_work_active'
    assert {key: count for key, count in result['core_blockers'].items() if count} == {'live_changes': 1}
    with db.session() as s:
        assert s.get(Incident, 1).hidden_at is None
        s.scalar(select(ChangeRequest)).stages = {stage: {**failed, 'reverted': True, 'rollback': {'ok': True}}}
    assert not audits('incidents_hidden')
    assert visibility.hide(1, 'rollback-test', 'retire', apply=True)['applied']
