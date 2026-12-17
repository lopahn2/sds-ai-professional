import json
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import config, db, visibility
from app.models import AuditLog, Incident, Setting
from conftest import needs_db
from test_rr_d_visibility import NOW, add_core, audits, store

BATCH = 'legacy-core-only'


def snapshot():
    with db.session() as s:
        return (
            s.execute(select(Incident.id, Incident.hidden_at, Incident.hidden_batch).order_by(Incident.id)).all(),
            s.execute(select(AuditLog.event, AuditLog.detail).order_by(AuditLog.id)).all(),
            s.execute(select(Setting.key, Setting.value).order_by(Setting.key)).all(),
        )


def move_marker(source, destination):
    with db.session() as s:
        original, replacement = s.get(Incident, source), s.get(Incident, destination)
        replacement.hidden_at, replacement.hidden_batch = original.hidden_at, original.hidden_batch
        original.hidden_at = original.hidden_batch = None


@needs_db
@pytest.mark.parametrize('application_configured', [False, True])
def test_core_only_legacy_unhide_requires_independent_ids_and_adoption(
    db_url, request, monkeypatch, capsys, tmp_path, application_configured,
):
    store_args = []
    if application_configured:
        store = request.getfixturevalue('store')
        store_args = ['--legacy-application-store', visibility.app_visibility.store_identity(store)]
    else:
        monkeypatch.setattr(visibility, '_app_store', lambda: None)
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: db_url))
    with db.session() as s:
        for iid in (1, 2, 3):
            add_core(s, iid)
        s.flush()
        for iid in (1, 3):
            incident = s.get(Incident, iid)
            incident.hidden_at, incident.hidden_batch = NOW, BATCH
        db.audit(s, 'operator', 'incidents_hidden', None, batch=BATCH, through_id=3, count=2, application=0,
                 reason='Retire legacy incidents')
    record = tmp_path / 'independent-targets.json'
    record.write_text(json.dumps({'batch': BATCH, 'core_ids': [3, 1], 'app_ids': []}))
    adopt = ['visibility', 'adopt-legacy', '--batch', BATCH, '--legacy-targets', str(record), *store_args]

    original = snapshot()
    monkeypatch.setattr(sys, 'argv', [*adopt, '--dry-run'])
    visibility.main()
    assert not json.loads(capsys.readouterr().out)['refused']
    assert snapshot() == original

    move_marker(1, 2)
    swapped = snapshot()
    monkeypatch.setattr(sys, 'argv', ['visibility', 'unhide', '--batch', BATCH, '--apply'])
    with pytest.raises(SystemExit) as error:
        visibility.main()
    assert error.value.code == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'legacy_adoption_required'
    assert visibility.unhide(BATCH, apply=False)['error'] == 'legacy_adoption_required'
    assert snapshot() == swapped

    monkeypatch.setattr(sys, 'argv', [*adopt, '--apply'])
    with pytest.raises(SystemExit) as error:
        visibility.main()
    assert error.value.code == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'visibility_targets_changed'
    assert snapshot() == swapped

    move_marker(2, 1)
    visibility.main()
    assert json.loads(capsys.readouterr().out)['applied']
    with db.session() as s:
        progress = s.get(Setting, visibility._journal_key('hide', BATCH)).value
        assert progress['state'] == 'complete' and progress['adopted_at']
        assert (progress['core_ids'], progress['app_ids']) == ([1, 3], [])
        assert progress['app_configured'] is application_configured
        assert progress['app_store'] == (store_args[-1] if store_args else None)
    assert snapshot()[:2] == original[:2]

    move_marker(1, 2)
    swapped_after_adoption = snapshot()
    assert visibility.unhide(BATCH, apply=True)['error'] == 'visibility_targets_changed'
    assert snapshot() == swapped_after_adoption
    move_marker(2, 1)
    assert visibility.unhide(BATCH, apply=True)['applied']
    assert audits('incidents_unhidden') == [{'batch': BATCH, 'count': 2, 'application': 0}]
    assert all(marker is None and batch is None for _, marker, batch in snapshot()[0])
