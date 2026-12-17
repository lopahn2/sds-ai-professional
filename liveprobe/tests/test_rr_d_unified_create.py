from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db, visibility
from app.application import main as application_main
from app.application.contracts import CreateIncident
from app.application.storage import HiddenIncident, Incident as ApplicationIncident, Job
from app.main import STATE, app
from app.models import CodeActionLink, Incident
from app.unified_api import prepare_unified
from conftest import needs_db
from test_core_support import Harness, HUMAN, PREFIX

BODY = {'environment': 'dev', 'service': 'order', 'reason': 'Synthetic checkout error'}
ACTOR = {'subject': 'synthetic-tester', 'kind': 'human'}


@pytest.fixture
def unified(monkeypatch, db_url):
    harness = Harness()
    try:
        monkeypatch.setenv('LIVEPROBE_UNIFIED_ENABLED', 'true')
        monkeypatch.setenv('LIVEPROBE_INSTALLATION_ID', 'rr-d-test')
        monkeypatch.delenv('LIVEPROBE_LOCAL_READ_KEY_FILE', raising=False)
        monkeypatch.setattr(application_main, 'create_app', lambda **_: harness.app)
        monkeypatch.setattr('app.unified._SERVICE', None)
        state = {}
        prepare_unified(state)
        service = state['unified']
        monkeypatch.setitem(STATE, 'unified', service)
        monkeypatch.setattr(visibility, '_app_store', lambda: harness.app.state.store)
        yield harness, service
    finally:
        harness.close()


def retire(service, iid, appid, batch):
    store = service.control.store
    with db.session() as s:
        cutoff = s.get(Incident, iid).created_at
    with store.transaction() as s:
        child = s.get(ApplicationIncident, appid)
        child.state = 'failed'
        child.created_at = (cutoff + timedelta(seconds=1)).timestamp()
        for job in s.scalars(select(Job).where(Job.incident_id == appid)):
            job.status = 'completed'
    service.sync_one(iid)
    assert visibility.hide(iid, batch, 'retire', apply=True)['applied']
    with store.read() as s:
        assert s.get(HiddenIncident, appid).batch == batch


@needs_db
@pytest.mark.parametrize('legacy', [False, True])
def test_application_http_body_retry_creates_new_visible_root_after_hiding(unified, legacy):
    from app.application.safety import sha

    harness, service = unified

    def post():
        response = harness.client.post(PREFIX + '/incidents', headers=HUMAN, json=BODY)
        assert response.status_code == 201, response.text
        return response.json()['id']

    seeded_app = None
    if legacy:
        # Freeze the fields and defaults hashed by the Application API before source_image was added.
        legacy_body = {**BODY, 'reproduction': None, 'signal': None}
        seeded = service.create(CreateIncident.model_validate(legacy_body), sha(legacy_body), ACTOR)
        seeded_app = seeded['code_action']['application_id']
    first_app = post()
    if seeded_app is not None:
        assert first_app == seeded_app
    assert post() == first_app
    conflict = harness.client.post(PREFIX + '/incidents', headers=HUMAN,
                                   json={**BODY, 'reason': 'Different incident on the same target'})
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()['code'] == 'code_action_owns_target'
    with db.session() as s:
        first_core = s.scalar(select(CodeActionLink.incident_id).where(CodeActionLink.application_id == first_app))
    retire(service, first_core, first_app, 'rr-d-unified')
    second_app = post()
    assert second_app != first_app and post() == second_app
    visible = harness.client.get(PREFIX + '/incidents', headers=HUMAN)
    assert visible.status_code == 200
    assert [item['id'] for item in visible.json()['incidents']] == [second_app]
    with db.session() as s:
        second_core = s.scalar(select(CodeActionLink.incident_id).where(CodeActionLink.application_id == second_app))
        assert second_core != first_core and s.get(Incident, second_core).hidden_at is None
        assert s.get(Incident, first_core).hidden_at is not None
    with service.control.store.read() as s:
        assert len(list(s.scalars(select(Job)))) == 2


@needs_db
def test_explicit_unified_http_request_id_replays_original_hidden_incident(unified):
    _, service = unified
    body = {**BODY, 'request_id': 'explicit-rr-d-123'}
    url = '/api/unified/incidents'
    with closing(TestClient(app, base_url='http://liveprobe.localhost',
                            headers={**HUMAN, 'X-LiveProbe-Client': 'dashboard'})) as client:
        first = client.post(url, json=body)
        assert first.status_code == 201, first.text
        result = first.json()
        retire(service, result['incident_id'], result['code_action']['application_id'], 'rr-d-explicit')
        retry = client.post(url, json=body)
        assert retry.status_code == first.status_code and retry.json()['incident_id'] == result['incident_id']
        assert client.post(url, json={**body, 'reason': 'Different input'}).status_code == 409
    with service.control.store.read() as s:
        assert len(list(s.scalars(select(Job)))) == 1
