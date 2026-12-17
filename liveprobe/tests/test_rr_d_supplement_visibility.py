import pytest
from fastapi import HTTPException

from app.application import visibility
from app.application.storage import HiddenIncident
from test_rr_d_visibility import BATCH, add_app, store  # noqa: F401


def test_supplement_visibility_guard_reads_committed_hide_marker_under_store_mutex(store):
    with store.transaction() as s:
        add_app(s)
        visibility.require_visible_for_supplement(s, 'app-1')
        visibility.apply_locked(s, 'hide', BATCH, ['app-1'], 'Retire', {})

    with store.transaction() as s:
        with pytest.raises(HTTPException) as denied:
            visibility.require_visible_for_supplement(s, 'app-1')
        assert denied.value.status_code == 409 and denied.value.detail['code'] == 'incident_hidden'
        s.delete(s.get(HiddenIncident, 'app-1'))

    with store.transaction() as s:
        visibility.require_visible_for_supplement(s, 'app-1')
