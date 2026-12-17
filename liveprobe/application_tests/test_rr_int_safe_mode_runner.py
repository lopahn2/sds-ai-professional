"""Exercise safe-mode runner decisions through the real FastAPI routes."""

import io
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from app.application.merge_policy import GitHubMergeObserver, merge_window_start
from app.application.storage import Incident, Job
from liveprobe.application_runner import cli, executor, host
from liveprobe.application_runner.profiles import digest
from liveprobe.application_runner.worker import API, Worker
from test_application_pr_release import MERGED, approval_body, flow, pass_qa, published, system_proof
from test_core_support import HUMAN, PREFIX


ROLES = {'publish_pr': 'source', 'merge_pr': 'source', 'test_build': 'source',
         'deploy': 'cluster', 'verify': 'cluster', 'reconcile': 'cluster', 'qa': 'qa'}
GUARDED = ('deploy', 'verify', 'publish_pr', 'merge_pr')


def headers(role):
    return {'Authorization': f'Bearer synthetic-safe-mode-{role}'}


def claim_job(f, kind):
    response = f.h.client.post(PREFIX + '/runner/claim', headers=headers(ROLES[kind]),
                               json={'worker_id': 'safe-mode-test', 'capabilities': [kind]})
    assert response.status_code == 200, response.text
    return response.json()['job']


def job_request(f, job, action, **body):
    return f.h.client.post(f"{PREFIX}/runner/jobs/{job['id']}/{action}", headers=headers(ROLES[job['kind']]),
                           json={**{key: job[key] for key in ('lease_token', 'fencing_token')}, **body})


def report_job(f, job, result):
    response = job_request(f, job, 'result', result=result)
    assert response.status_code == 200, response.text
    return response.json()


def result_for(job):
    if job['kind'] == 'publish_pr':
        return published(job)
    if job['kind'] == 'merge_pr':
        return {'ok': True, 'write_outcome': 'written',
                'merge': {'state': 'merged', 'pr_number': 7, 'merge_commit': MERGED}}
    if job['kind'] == 'deploy':
        payload = job['payload']
        return {'ok': True, 'write_outcome': 'written',
                'targets': [dict(target, image=payload['artifact']['image']) for target in payload['targets']]}
    return {'ok': True, 'write_outcome': 'not_written', 'verification': [
        {'environment': 'prd', 'service': 'order', 'image': job['payload']['artifact']['image'],
         'business': {'ok': True, 'profile_id': 'order', 'body_sha256': 'a' * 64, 'status_code': 200}}]}


@pytest.fixture
def runner(flow, monkeypatch):
    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '0')
    Path(flow.h.settings.machine_identity_file).write_text(json.dumps({'principals': [
        {'subject': role + '-account', 'token': f'synthetic-safe-mode-{role}', 'scopes': ['runner', f'runner:{role}']}
        for role in set(ROLES.values())]}))

    def observe(_observer, *, approval, **_):
        return system_proof(pr_head=approval['pr_head'], pr_base=approval['pr_base'],
                            pr_branch=approval['pr_branch'], merged_at=merge_window_start(approval), tree_sha='e' * 40)

    monkeypatch.setattr(GitHubMergeObserver, 'observe', observe)
    return flow


def queue_job(f, kind):
    pass_qa(f)
    if kind != 'publish_pr':
        job = claim_job(f, 'publish_pr')
        report_job(f, job, result_for(job))
        response = f.h.client.post(f'{PREFIX}/incidents/{f.iid}/approve-prd', headers=HUMAN, json=approval_body(f))
        assert response.status_code == 200, response.text
    if kind in ('deploy', 'verify'):
        job = claim_job(f, 'merge_pr')
        assert report_job(f, job, result_for(job))['state'] == 'prd_deploy_queued'
    if kind == 'verify':
        job = claim_job(f, 'deploy')
        assert report_job(f, job, result_for(job))['state'] == 'prd_verifying'


def decisions(f, job_id, event_kind):
    return [row['data'] for row in f.c.events(f.iid)
            if row['kind'] == event_kind and row['data']['job_id'] == job_id]


def route_worker(f, role, executor, tmp_path):
    class RouteAPI:
        def post(self, path, body, timeout=20):
            response = f.h.client.post(PREFIX + path, headers=headers(role), json=body)
            response.raise_for_status()
            return response.json()

    return Worker(RouteAPI(), executor, tmp_path / 'runner', 'safe-mode-test', wall_clock=lambda: f.h.now, role=role)


@pytest.mark.parametrize('kind', GUARDED)
def test_safe_mode_claim_leaves_queued_writes_for_normal_mode(runner, monkeypatch, kind):
    f = runner
    queue_job(f, kind)
    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '1')
    with monkeypatch.context() as blocked:
        blocked.setattr(f.c, 'observe_prd_gate', lambda _: pytest.fail('blocked claim checked the prd gate'))
        assert claim_job(f, kind) is None
        assert claim_job(f, kind) is None
    with f.c.store.read() as session:
        row = session.query(Job).filter_by(kind=kind, status='queued').one()
        job_id = row.id
        assert row.fence == 0 and row.lease_until is None
    assert decisions(f, job_id, 'runner_safe_mode_claim_blocked') == [
        {'job_id': job_id, 'kind': kind, 'attempt': 0}]
    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '0')
    assert claim_job(f, kind)['id'] == job_id


@pytest.mark.parametrize('kind', GUARDED)
def test_safe_mode_refuses_pre_write_renewal_and_reconciles_after_expiry(runner, monkeypatch, kind):
    f = runner
    queue_job(f, kind)
    job = claim_job(f, kind)
    f.h.now += 1
    pulse = job_request(f, job, 'heartbeat')
    assert pulse.status_code == 200, pulse.text
    deadline = pulse.json()['lease_expires_at']
    assert deadline > job['lease_expires_at']
    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '1')
    f.h.now += 1
    for body in ({}, {'start_write': True}):
        denied = job_request(f, job, 'heartbeat', **body)
        assert (denied.status_code, denied.json()['code']) == (409, 'safe_mode')
    with f.c.store.read() as session:
        row = session.get(Job, job['id'])
        assert row.status == 'leased' and row.lease_until == deadline
    assert not decisions(f, job['id'], 'runner_write_authorized')
    assert decisions(f, job['id'], 'runner_safe_mode_renewal_refused') == [
        {'job_id': job['id'], 'kind': kind, 'attempt': job['fencing_token']}]

    f.h.now = deadline + 1
    reconcile_kind = 'reconcile' if kind in ('deploy', 'verify') else kind
    observation = claim_job(f, reconcile_kind)
    assert observation['id'] != job['id']
    if reconcile_kind == 'reconcile':
        assert observation['payload']['original_kind'] == 'deploy'
        assert observation['payload']['original_payload']['stage'] == 'prd'
        assert observation['payload']['confirm_metadata_only'] is False
    else:
        assert observation['payload']['reconcile_only'] is True
        assert observation['payload']['original_job_id'] == job['id']
    assert job_request(f, observation, 'heartbeat').status_code == 200


@pytest.mark.parametrize('kind', GUARDED)
def test_safe_mode_renews_in_flight_writes_and_accepts_result(runner, monkeypatch, tmp_path, kind):
    f = runner
    queue_job(f, kind)

    class Executor:
        def execute(self, job):
            assert not decisions(f, job['id'], 'runner_write_authorized')
            self.write_guard()
            assert len(decisions(f, job['id'], 'runner_write_authorized')) == 1
            monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '1')
            f.h.now += 1
            renewed = job_request(f, job, 'heartbeat')
            assert renewed.status_code == 200, renewed.text
            assert renewed.json()['lease_expires_at'] > job['lease_expires_at']
            self.write_guard()
            assert len(decisions(f, job['id'], 'runner_safe_mode_in_flight_renewed')) == 1
            return result_for(job)

    worker = route_worker(f, ROLES[kind], Executor(), tmp_path)
    result = worker.once()
    assert result['claimed'] and result['result_ok'] and result['receipt_received']


def test_prd_verification_expiry_reconciles_without_a_heartbeat(runner, monkeypatch):
    f = runner
    queue_job(f, 'verify')
    job = claim_job(f, 'verify')
    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '1')
    f.h.now = job['lease_expires_at'] + 1
    assert claim_job(f, 'verify') is None
    observation = claim_job(f, 'reconcile')
    assert observation['payload']['original_kind'] == 'deploy'
    assert observation['payload']['confirm_metadata_only'] is False


@pytest.mark.parametrize('kind,refusal_at', [('publish_pr', 'initial_heartbeat'), ('publish_pr', 'background_heartbeat'),
                                            ('publish_pr', 'write_guard'), ('deploy', 'initial_heartbeat')])
def test_runner_keeps_polling_after_safe_mode_withdrawal(runner, monkeypatch, tmp_path, capsys, kind, refusal_at):
    f = runner
    queue_job(f, kind)
    role = ROLES[kind]
    if kind == 'publish_pr':
        dev_incident_id = f.h.create()
    writes = []
    traffic = []
    jobs = {}
    refused = Event()
    github_timeouts = []

    def timed_out_lookup(*args, **kwargs):
        github_timeouts.append(True)
        raise TimeoutError('simulated GitHub lookup timeout')

    class Executor:
        def execute(self, job):
            if job['kind'] == kind:
                assert refusal_at != 'initial_heartbeat'
                monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '1')
                if refusal_at == 'background_heartbeat':
                    assert refused.wait(timeout=5), 'background heartbeat was not refused'
                self.write_guard()
                writes.append(job['id'])
                return result_for(job)
            if job['kind'] == 'collect':
                return f.h.collect()
            assert job['kind'] == 'test_build'
            return {'ok': False, 'write_outcome': 'not_written', 'error': 'synthetic_build_failure'}

    class RouteOpener:
        def open(self, request, timeout):
            path = request.selector
            response = f.h.client.post(path, headers=dict(request.header_items()), content=request.data)
            traffic.append((path, response.status_code))
            body = io.BytesIO(response.content)
            if response.status_code >= 400:
                if response.status_code == 409 and path.endswith('/heartbeat'):
                    assert response.json()['code'] == 'safe_mode'
                    refused.set()
                raise HTTPError(request.full_url, response.status_code, response.reason_phrase, {}, body)
            if path == PREFIX + '/runner/claim' and (job := response.json()['job']):
                jobs[job['kind']] = job
                if job['kind'] == kind and refusal_at == 'initial_heartbeat':
                    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '1')
                    if kind == 'deploy':
                        assert job['payload']['stage'] == 'prd'
                        monkeypatch.setattr(GitHubMergeObserver, 'observe', timed_out_lookup)
            return body

    token = tmp_path / 'runner-token'
    token.touch(mode=0o600)
    token.write_text(f'synthetic-safe-mode-{role}')
    api = API('http://localhost', token)
    api.opener = RouteOpener()
    monkeypatch.setattr(cli, 'API', lambda *_: api)
    heartbeat_seconds = 0.05 if refusal_at == 'background_heartbeat' else 10
    monkeypatch.setattr(cli, 'Worker', lambda *args, **kwargs: Worker(
        *args, heartbeat_seconds=heartbeat_seconds, wall_clock=lambda: f.h.now, **kwargs))
    monkeypatch.setattr(executor, 'Executor', lambda *_: Executor())
    monkeypatch.setattr(host, 'DockerHost', lambda _: None)
    polls = 0

    def next_poll(_):
        nonlocal polls
        polls += 1
        if polls == 2:
            if kind == 'deploy':
                f.h.create()
            else:
                with f.c.store.transaction() as session:
                    incident = session.get(Incident, dev_incident_id)
                    incident.state = 'test_build_queued'
                    f.c.data(incident, 'source_snapshot', {})
                    f.c.data(incident, 'patch', {})
                    f.c.enqueue(session, incident, 'test_build', {})
        if polls == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, 'time', SimpleNamespace(sleep=next_poll))
    state = tmp_path / 'state'
    config = tmp_path / 'runtime.json'
    config.write_text(json.dumps({'kube_api': 'http://localhost'}))
    assert cli.main(['--role', role, '--state-dir', str(state), '--api-url', 'http://localhost',
                     '--machine-token-file', str(token), '--runtime-config', str(config)]) == 130

    output = capsys.readouterr()
    assert not output.err
    withdrawn, idle, dev = map(json.loads, output.out.splitlines())
    job = jobs[kind]
    assert withdrawn['job_id'] == job['id'] and withdrawn['withdrawn'] is True
    assert idle == {'ok': True, 'claimed': False}
    dev_kind = 'collect' if kind == 'deploy' else 'test_build'
    assert dev['claimed'] and dev['job_id'] == jobs[dev_kind]['id'] and dev['receipt_received']
    assert github_timeouts == []
    assert writes == []
    job_path = f"{PREFIX}/runner/jobs/{job['id']}/"
    refusal = traffic.index((job_path + 'heartbeat', 409))
    assert all(not path.startswith(job_path) for path, _ in traffic[refusal + 1:])
    assert not decisions(f, job['id'], 'runner_write_authorized')
    receipt = state / 'jobs' / (digest(job['idempotency_key']) + '.json')
    if refusal_at == 'initial_heartbeat':
        assert not receipt.exists()
    else:
        assert json.loads(receipt.read_text())['result']['error'] == 'execution_interrupted_reconcile_required'


@pytest.mark.parametrize('kind,state', [('test_build', 'test_build_queued'), ('deploy', 'dev_deploy_queued'),
                                        ('qa', 'qa_queued')])
def test_safe_mode_keeps_dev_jobs_claimable_and_renewable(runner, monkeypatch, kind, state):
    f = runner
    with f.c.store.transaction() as session:
        incident = session.get(Incident, f.iid)
        if kind == 'deploy':
            f.c.queue_deploy(session, incident, 'dev')
        else:
            incident.state = state
            f.c.enqueue(session, incident, kind, {})
    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', '1')
    job = claim_job(f, kind)
    f.h.now += 1
    pulse = job_request(f, job, 'heartbeat')
    assert pulse.status_code == 200, pulse.text
    assert pulse.json()['lease_expires_at'] > job['lease_expires_at']
