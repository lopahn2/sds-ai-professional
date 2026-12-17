from contextlib import contextmanager
from copy import deepcopy
import json
import sys
from types import SimpleNamespace

import pytest

from app import config, db, visibility
from app.models import Setting
from conftest import needs_db
from test_rr_d_legacy_visibility import (
    DEPLOYED_BATCH, DEPLOYED_APP_COUNT, DEPLOYED_CORE_COUNT, legacy_batch, legacy_history,
)
from test_rr_d_visibility import BATCH, add_app, audits, seed_core, store


@needs_db
@pytest.mark.parametrize('legacy', [False, True])
def test_unhide_cli_preview_resumes_frozen_targets_after_lost_commit(db_url, request, monkeypatch, capsys, legacy):
    if legacy:
        application = request.getfixturevalue('legacy_batch')
        batch, count = DEPLOYED_BATCH, (DEPLOYED_CORE_COUNT, DEPLOYED_APP_COUNT)
        assert visibility.adopt_legacy(batch, apply=True, **request.getfixturevalue('legacy_history'))['applied']
    else:
        application = request.getfixturevalue('store')
        seed_core()
        with application.transaction() as s:
            add_app(s)
        assert visibility.hide(1, BATCH, 'Retire', apply=True)['applied']
        batch, count = BATCH, (1, 1)
    transaction = application.transaction

    @contextmanager
    def lose_commit_response():
        with transaction() as s:
            yield s
        raise RuntimeError('Synthetic response loss after commit')

    monkeypatch.setattr(application, 'transaction', lose_commit_response)
    assert visibility.unhide(batch, apply=True)['error'] == 'application_write_failed'
    key = visibility._journal_key('unhide', batch)
    with db.session() as s:
        prepared = deepcopy(s.get(Setting, key).value)
    assert prepared['state'] == 'prepared'

    monkeypatch.setattr(application, 'transaction', lambda: pytest.fail('Dry run opened a write transaction'))
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: db_url))
    monkeypatch.setattr(sys, 'argv', ['visibility', 'unhide', '--batch', batch, '--dry-run'])
    visibility.main()
    report = json.loads(capsys.readouterr().out)
    assert report['retry_required'] and not report['refused'] and not report['applied']
    assert (report['core'], report['application']) == count
    with db.session() as s, application.read() as app:
        assert s.get(Setting, key).value == prepared
        assert visibility._core_hidden_in_batch(s, batch) == prepared['core_ids']
        assert visibility.app_visibility.hidden_in_batch(app, batch) == []
    assert not audits('incidents_unhidden')
    monkeypatch.setattr(application, 'transaction', transaction)
    assert visibility.unhide(batch, apply=True)['applied']
    assert [(row['count'], row['application']) for row in audits('incidents_unhidden')] == [count]
