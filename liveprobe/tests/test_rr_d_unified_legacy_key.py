from contextlib import closing

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db
from app.application.contracts import CreateIncident
from app.application.safety import sha
from app.main import app
from app.models import CodeActionLink
from conftest import needs_db
from test_rr_d_unified_create import BODY, HUMAN, PREFIX, unified


@needs_db
def test_implicit_http_intake_ignores_explicit_id_colliding_with_legacy_body_key(unified):
    harness, service = unified
    body_key = sha(CreateIncident.model_validate(BODY).model_dump(mode='json'))
    explicit = {**BODY, 'service': 'inventory', 'reason': 'Separate synthetic incident', 'request_id': body_key}
    url = '/api/unified/incidents'
    with closing(TestClient(app, base_url='http://liveprobe.localhost',
                            headers={**HUMAN, 'X-LiveProbe-Client': 'dashboard'})) as client:
        initial = client.post(url, json=explicit)
        assert initial.status_code == 201, initial.text
        explicit_id = initial.json()['incident_id']
        first = harness.client.post(PREFIX + '/incidents', headers=HUMAN, json=BODY)
        assert first.status_code == 201, first.text
        app_id = first.json()['id']
        assert app_id != initial.json()['code_action']['application_id']
        assert harness.client.post(PREFIX + '/incidents', headers=HUMAN, json=BODY).json()['id'] == app_id
        retry = client.post(url, json=explicit)
        assert retry.status_code == 201 and retry.json()['incident_id'] == explicit_id
    with db.session() as s:
        link = s.scalar(select(CodeActionLink).where(CodeActionLink.application_id == app_id))
        assert link.request_id.startswith(service.instance + '::') and link.incident_id != explicit_id
