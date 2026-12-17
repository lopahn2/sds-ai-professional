"""Exercise production approvals through both FastAPI routes with local release stores."""

from contextlib import ExitStack
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app.application.merge_policy import GitHubMergeObserver
from app.application.qa_release import RISK_SCHEMA
from app.application.safety import sha
from app.application.storage import Incident, Job
from app.config import get_settings
from app.environments import QA_RELEASE_PROTOCOL
from app.models import CodeActionLink, Incident as CoreIncident
from app.unified import UnifiedService
from app.unified_api import unified_router
from test_application_pr_release import BASE, HEAD, policy_file
from test_console_release_acceptance import core_sessions
from test_core_support import HUMAN, NEW_IMAGE, PREFIX, Harness, target


def approval_release(control, document, job_kind, monkeypatch):
    artifact = {'image': NEW_IMAGE, 'source_tree_sha256': '5' * 64}
    risk = {'schema': RISK_SCHEMA, 'assessment': 'complete', 'destructive': False, 'approval_blocked': False}
    prd = target('prd')
    prd['previous_image'] = prd.pop('image')
    release = {'protocol': QA_RELEASE_PROTOCOL, 'release_id': 'synthetic-release', 'valid': True,
               'artifact': artifact, 'artifact_sha256': sha(artifact), 'affected_services': ['order'],
               'targets': {'prd': [prd]}, 'stage_results': {'dev': {'verified': True}},
               'risk': risk, 'risk_sha256': sha(risk), 'approval': None}
    release['plan_sha256'] = control.release_fingerprint(release)
    binding = {key: release[key] for key in ('release_id', 'artifact_sha256', 'plan_sha256')}
    release['qa'] = {**binding, 'accepted': True, 'outcome': 'passed', 'receipt_id': 'e' * 64}
    body = {**binding, 'image': NEW_IMAGE, 'qa_receipt_id': release['qa']['receipt_id'],
            'risk_sha256': release['risk_sha256']}
    if job_kind == 'merge_pr':
        policy = control.configured_pr_policy(document)
        assert policy is not None
        remote_read = Mock(return_value=policy)
        monkeypatch.setattr(GitHubMergeObserver, 'protected_system_binding', remote_read)
        release['pull_request'] = {'state': 'published', 'pr_number': 7, 'head_commit': HEAD, 'base_commit': BASE,
                                   'branch': 'codex/liveprobe-synthetic', 'action_id': 'synthetic', 'policy': policy}
        body.update(pr_number=7, pr_head=HEAD)
    else:
        proof = {'pr_number': 7, 'merge_commit': 'c' * 40, 'human_merge_observed': True}
        remote_read = Mock(return_value=proof)
        monkeypatch.setattr(GitHubMergeObserver, 'observe', remote_read)
        document['data']['merge_review'] = {**proof, **binding, 'image': NEW_IMAGE,
                                            'expires_at': control.clock() + 60}
    document['data']['release'] = release
    return body, remote_read


@pytest.mark.parametrize('linked', [True, False], ids=['linked', 'standalone'])
@pytest.mark.parametrize('job_kind', ['deploy', 'merge_pr'])
def test_safe_mode_refuses_production_approval_before_writing(tmp_path, monkeypatch, linked, job_kind):
    repositories = policy_file(tmp_path / 'repositories.json', version=2 if job_kind == 'merge_pr' else 1)
    monkeypatch.delenv('LIVEPROBE_LOCAL_READ_KEY_FILE', raising=False)
    with ExitStack() as stack:
        stack.callback(get_settings.cache_clear)
        harness = Harness(repositories_file=str(repositories), unified_mode=True)
        stack.callback(harness.close)
        control = harness.app.state.control
        sessions = stack.enter_context(core_sessions(tmp_path))
        service = UnifiedService(harness.app, 'synthetic-installation', session_factory=sessions)
        app = FastAPI()
        app.include_router(unified_router({'unified': service}))
        app.router.routes.extend(route for route in harness.app.routes if isinstance(route, APIRoute))
        client = stack.enter_context(TestClient(app, base_url='http://liveprobe.localhost',
                                                headers={'X-LiveProbe-Client': 'dashboard'}))

        document = {'service': 'order', 'environment': 'dev', 'system': 'samsung-trade',
                    'data': {'source_snapshot': {'profile_id': 'order'}}}
        iid = 'synthetic-native'
        url = f'{PREFIX}/incidents/{iid}/approve-prd'
        if linked:
            origin = {'installation_id': service.instance, 'incident_id': 1, 'action_id': 'synthetic-action'}
            iid = sha(origin)
            request_sha = sha({})
            document['data']['unified_origin'] = {**origin, 'request_sha256': request_sha}
            with sessions() as session:
                session.add(CoreIncident(id=1, fingerprint='synthetic/root', namespace='dev', workload='order',
                                         title='Synthetic incident', status='handed_off'))
                session.add(CodeActionLink(incident_id=1, action_id=origin['action_id'], application_id=iid,
                                           request_sha256=request_sha, request={}, state='linked', created_by='synthetic'))
            url = '/api/incidents/1/code-action/approve-prd'

        body, remote_read = approval_release(control, document, job_kind, monkeypatch)
        with control.store.transaction() as session:
            session.add(Incident(id=iid, state='awaiting_prd_approval', document=document))
        before = control.detail(iid)

        monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '1')
        response = client.post(url, headers=HUMAN, json=body)
        assert response.status_code == 503, response.text
        assert response.json()['detail']['code'] == 'safe_mode'
        remote_read.assert_not_called()
        assert control.detail(iid) == before
        assert control.detail(iid)['data']['release']['approval'] is None
        assert control.events(iid) == []
        with control.store.read() as session:
            assert session.scalars(select(Job).where(Job.kind.in_(['deploy', 'merge_pr']))).all() == []

        monkeypatch.delenv('LIVEPROBE_SAFE_MODE')
        get_settings.cache_clear()
        response = client.post(url, headers=HUMAN, json=body)
        assert response.status_code == 200, response.text
        assert response.json()['state'] == ('prd_deploy_queued' if job_kind == 'deploy' else 'merge_queued')
        approval = response.json()['approval']
        assert approval['subject'] == 'synthetic-tester'
        assert control.detail(iid)['data']['release']['approval'] == approval
        assert [event['data']['approval_id'] for event in control.events(iid)
                if event['kind'] == 'human_prd_approved'] == [approval['id']]
        with control.store.read() as session:
            job = session.scalars(select(Job)).one()
            assert (job.incident_id, job.kind, job.status) == (iid, job_kind, 'queued')
            if job_kind == 'deploy':
                assert job.payload['stage'] == 'prd'
                assert approval['consumed_by_job_id'] == job.id
            else:
                assert job.payload['approval_id'] == approval['id']
