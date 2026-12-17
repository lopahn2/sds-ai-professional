import json
import sys
from types import SimpleNamespace

import pytest

from app import config, db, visibility
from app.application.storage import HiddenIncident, Incident as ApplicationIncident
from app.models import Incident, Setting
from conftest import needs_db
from test_rr_d_visibility import BATCH, add_app, audits, seed_core, store


@needs_db
@pytest.mark.parametrize('drift,error', [
    ('core_timestamp_missing', 'visibility_targets_changed'),
    ('application_incident_missing', 'application_targets_missing'),
])
def test_unhide_dry_run_and_apply_refuse_inconsistent_targets_without_writes(
        db_url, store, monkeypatch, capsys, drift, error):
    seed_core()
    with store.transaction() as s:
        add_app(s)
    assert visibility.hide(1, BATCH, 'retire', apply=True)['applied']
    hide_key = visibility._journal_key('hide', BATCH)
    unhide_key = visibility._journal_key('unhide', BATCH)
    hide_audit = audits('incidents_hidden')

    def snapshot():
        with db.session() as s, store.read() as app:
            core = s.get(Incident, 1)
            marker = app.get(HiddenIncident, 'app-1')
            app_incident = app.get(ApplicationIncident, 'app-1')
            return (
                (core.hidden_batch, core.hidden_at, core.updated_at),
                s.get(Setting, hide_key).value,
                s.get(Setting, unhide_key),
                (marker.batch, marker.hidden_at, marker.reason),
                (app_incident.state, app_incident.document) if app_incident else None,
            )

    assert visibility.unhide(BATCH, apply=False) == {
        'batch': BATCH, 'application_status': 'available', 'applied': False, 'refused': False,
        'core': 1, 'application': 1,
    }
    if drift == 'core_timestamp_missing':
        with db.session() as s:
            s.get(Incident, 1).hidden_at = None
    else:
        with store.transaction() as s:
            s.delete(s.get(ApplicationIncident, 'app-1'))
    before = snapshot()
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: db_url))

    reports = []
    for mode in ('--dry-run', '--apply'):
        monkeypatch.setattr(sys, 'argv', ['visibility', 'unhide', '--batch', BATCH, mode])
        if mode == '--apply' or drift == 'application_incident_missing':
            with pytest.raises(SystemExit) as exc:
                visibility.main()
            assert exc.value.code == 1
        else:
            visibility.main()
        report = json.loads(capsys.readouterr().out)
        assert report['refused'] and not report['applied'] and report['error'] == error
        reports.append(report)
        assert snapshot() == before
        assert not audits('incidents_unhidden')
        assert audits('incidents_hidden') == hide_audit
    assert reports[0] == reports[1]
