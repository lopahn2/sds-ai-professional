"""Durable PR leases and independent merge proof on the API entry points."""
import copy
import dataclasses
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from fastapi import HTTPException
import pytest

from app.application.contracts import Claim, Heartbeat, Lease
from app.application.merge_policy import GitHubMergeObserver, MergeBlocked
from app.application.storage import Job
from liveprobe.application_runner.executor import Executor
from liveprobe.application_runner.publish_pr import Publisher
from liveprobe.application_runner.worker import Worker, durable_write
from test_application_pr_release import (BASE, HEAD, IDENTITY, MERGED, SOURCE, approval_body, claim, flow,
                                         pass_qa, policy_file, published, report, system_proof)
from test_core_support import HUMAN, PREFIX
from test_unified_pr_publisher import MergeTransport, PROTECTION, Registry

CLUSTER = {'subject': 'cluster-account', 'runner_role': 'cluster'}
SUCCESS = {'ok': True, 'write_outcome': 'written', 'merge': {'state': 'merged', 'pr_number': 7, 'merge_commit': MERGED}}


def approve(f):
    return f.h.client.post(PREFIX + f'/incidents/{f.iid}/approve-prd', headers=HUMAN, json=approval_body(f))


def publish(f):
    pass_qa(f)
    job = claim(f, 'publish_pr')
    assert job
    report(f, job, published(job))


def approved(f):
    publish(f)
    response = approve(f)
    assert response.status_code == 200, response.text


def deploy_jobs(f):
    with f.c.store.read() as session:
        return session.query(Job).filter_by(incident_id=f.iid, kind='deploy').count()


def proof(f, kwargs):
    return system_proof(pr_head=HEAD, pr_base=BASE, pr_branch=kwargs['approval']['pr_branch'],
                        merged_at=f.h.now, tree_sha='e' * 40)


def lease(job):
    return Lease(lease_token=job['lease_token'], fencing_token=job['fencing_token'])


@pytest.mark.parametrize('defect', ['missing_rule', 'missing_marker'])
def test_v2_does_not_activate_without_verifiable_protection(flow, monkeypatch, defect):
    if defect == 'missing_rule':
        monkeypatch.setattr(GitHubMergeObserver, '_get', lambda *_: {})
    else:
        import json
        config = json.loads(flow.repositories.read_text())
        del config['pull_request_policy']['base_enforcement']
        flow.repositories.write_text(json.dumps(config))
    pass_qa(flow)
    assert flow.c.detail(flow.iid)['state'] == 'awaiting_prd_approval'
    assert claim(flow, 'publish_pr') is None


def test_downgrade_after_approval_blocks_report_and_human_review(flow):
    f = flow
    approved(f)
    job = claim(f, 'merge_pr')
    policy_file(f.repositories, version=1)
    with pytest.raises(HTTPException) as exc:
        report(f, job, SUCCESS)
    assert exc.value.detail['code'] == 'job_authorization_revoked'
    assert deploy_jobs(f) == 0
    reconciliation = claim(f, 'merge_pr')
    assert reconciliation['payload']['reconcile_only'] is True
    report(f, reconciliation, SUCCESS)
    assert deploy_jobs(f) == 0
    with f.c.store.transaction() as session:
        # Even a release restored to the reviewable phase retains its system-approval binding.
        f.c.get(session, f.iid).state = 'awaiting_prd_approval'
    body = approval_body(f)
    response = f.h.client.post(PREFIX + f'/incidents/{f.iid}/review-merge', headers=HUMAN,
                               json={k: body[k] for k in ('release_id', 'artifact_sha256', 'plan_sha256', 'image', 'pr_number')})
    assert response.status_code == 409
    assert response.json()['code'] == 'system_merge_review_forbidden'


@pytest.mark.parametrize('when', ['queued', 'leased'])
@pytest.mark.parametrize('cause', ['switch', 'approver', 'expiration', 'fingerprint'])
def test_invalid_merge_write_is_never_given_or_renewed(flow, when, cause):
    f = flow
    approved(f)
    job = claim(f, 'merge_pr') if when == 'leased' else None
    if cause == 'switch':
        f.c.settings = dataclasses.replace(f.c.settings, system_merge=False)
    elif cause == 'approver':
        f.c.human_authorized = lambda *_: False
    elif cause == 'expiration':
        f.h.now += f.c.settings.approval_seconds + 1
    else:
        with f.c.store.transaction() as session:
            row = f.c.get(session, f.iid)
            release = copy.deepcopy(row.document['data']['release'])
            release['approval']['artifact_sha256'] = 'f' * 64
            f.c.data(row, 'release', release)
    if job:
        with pytest.raises(HTTPException) as exc:
            f.c.heartbeat(job['id'], lease(job), SOURCE)
        assert exc.value.detail['code'] in ('job_authorization_revoked', 'job_lease_expired')
        retry = claim(f, 'merge_pr')
        assert retry['payload']['reconcile_only'] is True
        assert 'pr_number' not in retry['payload']
        assert retry['id'] != job['id']
    else:
        assert claim(f, 'merge_pr') is None
        with f.c.store.read() as session:
            row = session.query(Job).filter_by(incident_id=f.iid, kind='merge_pr').one()
            assert row.fence == 0 and row.status == 'cancelled'
    assert deploy_jobs(f) == 0


def test_publish_switch_change_revokes_lease_before_next_write(flow):
    pass_qa(flow)
    job = claim(flow, 'publish_pr')
    flow.c.settings = dataclasses.replace(flow.c.settings, system_merge=False)
    with pytest.raises(HTTPException, match='409') as failure:
        flow.c.heartbeat(job['id'], lease(job), SOURCE)
    assert failure.value.detail['code'] == 'job_authorization_revoked'
    assert claim(flow, 'publish_pr')['payload']['reconcile_only'] is True


def test_legacy_stale_close_report_requires_operator_review(flow, monkeypatch):
    f = flow
    approved(f)
    job = claim(f, 'merge_pr')
    branch = 'codex/liveprobe-' + job['payload']['action_id']
    repository = {'full_name': 'owner/source'}
    closed = {'state': 'closed', 'merged': False, 'head': {'sha': HEAD, 'ref': branch, 'repo': repository},
              'base': {'sha': 'd' * 40, 'ref': 'main', 'repo': repository}}
    monkeypatch.setattr(GitHubMergeObserver, '_get', lambda *_: closed)
    report(f, job, {'ok': False, 'error': 'merge_base_changed', 'write_outcome': 'written'})
    reconciliation = claim(f, 'merge_pr')
    assert reconciliation['payload']['reconcile_only'] is True
    report(f, reconciliation, {'ok': False, 'error': 'merge_outcome_unknown', 'write_outcome': 'not_written'})
    detail = f.c.detail(f.iid)
    assert detail['state'] == 'handoff'
    assert detail['data']['pr_question']['reason'] == 'merge_outcome_unknown'
    assert detail['data'].get('round', 1) == 1 and not detail['data'].get('rounds')
    assert deploy_jobs(f) == 0


@pytest.mark.parametrize('code', ['merge_base_changed', 'merge_target_changed', 'merge_blocked'])
def test_failed_merge_cannot_deploy_or_auto_restart(flow, code):
    f = flow
    approved(f)
    report(f, claim(f, 'merge_pr'), {'ok': False, 'write_outcome': 'not_written', 'error': code})
    detail = f.c.detail(f.iid)
    assert detail['error']['code'] == code
    assert not detail['data'].get('rounds')
    if code != 'merge_blocked':
        assert detail['data']['pr_question']['reason'] == code
    assert deploy_jobs(f) == 0


def test_legacy_human_proof_remains_valid_on_an_already_queued_prd_job(flow, monkeypatch):
    f = flow
    policy_file(f.repositories, version=1)
    pass_qa(f)
    human = system_proof(merged_by='human', human_merge_observed=True, system_merge_observed=False)
    monkeypatch.setattr(GitHubMergeObserver, 'observe', lambda *_a, **_k: dict(human))
    body = {k: v for k, v in approval_body(f).items() if k not in ('qa_receipt_id', 'risk_sha256', 'pr_head')}
    resp = f.h.client.post(PREFIX + f'/incidents/{f.iid}/review-merge', headers=HUMAN, json=body)
    assert resp.status_code == 200, resp.text
    assert approve(f).status_code == 200
    with f.c.store.transaction() as session:
        row = f.c.get(session, f.iid)
        pr_proof = copy.deepcopy(row.document['data']['merge_review'])
        del pr_proof['system_merge_observed']
        f.c.data(row, 'merge_review', pr_proof)
    deploy = f.c.claim(Claim(worker_id='cluster', capabilities=['deploy']), CLUSTER)['job']
    assert deploy['payload']['stage'] == 'prd'


def test_standalone_system_merge_rechecks_main_before_prd_claim(flow, monkeypatch):
    f = flow
    with f.c.store.transaction() as session:
        row = f.c.get(session, f.iid)
        f.c.drop(row, 'unified_origin')
    approved(f)
    calls = []

    def observe(_observer, **kwargs):
        calls.append(kwargs)
        if len(calls) > 1:
            raise MergeBlocked('merged_main_changed')
        return proof(f, kwargs)

    monkeypatch.setattr(GitHubMergeObserver, 'observe', observe)
    report(f, claim(f, 'merge_pr'), SUCCESS)
    assert deploy_jobs(f) == 1 and len(calls) == 1
    assert f.c.claim(Claim(worker_id='cluster', capabilities=['deploy']), CLUSTER)['job'] is None
    assert len(calls) == 2


def test_merge_result_remote_read_does_not_block_unrelated_heartbeat(flow, monkeypatch):
    f = flow
    approved(f)
    job = claim(f, 'merge_pr')
    f.h.create()
    collect = f.c.claim(Claim(worker_id='cluster', capabilities=['collect']), CLUSTER)['job']
    started, release_read = Event(), Event()
    calls = []

    def observe(_observer, **kwargs):
        calls.append(kwargs)
        started.set()
        assert release_read.wait(6)
        return proof(f, kwargs)

    monkeypatch.setattr(GitHubMergeObserver, 'observe', observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = pool.submit(report, f, job, SUCCESS)
        try:
            assert started.wait(3)
            pulse = pool.submit(f.c.heartbeat, collect['id'], lease(collect), CLUSTER)
            assert pulse.result(timeout=3)['job_id'] == collect['id']
        finally:
            release_read.set()
        assert reading.result(timeout=3)['state'] == 'prd_deploy_queued'
    assert len(calls) == 1


def test_changed_approval_during_observation_prevents_queue_and_preserves_write(flow, monkeypatch):
    f = flow
    approved(f)
    job = claim(f, 'merge_pr')

    def observe(_observer, **kwargs):
        with f.c.store.transaction() as session:
            row = f.c.get(session, f.iid)
            release = copy.deepcopy(row.document['data']['release'])
            release['approval']['id'] = 'different-approval'
            f.c.data(row, 'release', release)
        return proof(f, kwargs)

    monkeypatch.setattr(GitHubMergeObserver, 'observe', observe)
    with pytest.raises(HTTPException) as exc:
        report(f, job, SUCCESS)
    assert exc.value.detail['code'] == 'job_state_conflict'
    assert deploy_jobs(f) == 0


def test_lost_report_and_merge_response_on_two_runner_state_directories(flow, monkeypatch, tmp_path):
    f = flow
    approved(f)
    release = f.c.detail(f.iid)['data']['release']
    pr = release['pull_request']
    transport = MergeTransport()
    transport.uncertain_merge = True
    transport.merge_lands = False
    transport.pr_state['head'].update(sha=HEAD, ref=pr['branch'], repo={'full_name': pr['repository']})
    transport.pr_state['base']['repo'] = {'full_name': pr['repository']}

    def github(_self, path):
        if path.endswith('/protection'):
            return PROTECTION
        assert path.endswith('/pulls/7')
        return {**transport.pr_state, 'base': {**transport.pr_state['base'], 'sha': BASE}}

    def publisher(*args, **kwargs):
        return Publisher(*args, execute=transport, **kwargs)

    monkeypatch.setattr(GitHubMergeObserver, '_get', github)
    monkeypatch.setattr('liveprobe.application_runner.publish_pr.Publisher', publisher)

    class API:
        def __init__(self, lose_result=False):
            self.lose_result = lose_result

        def post(self, path, body, timeout=20):
            if path == '/runner/claim':
                return {'job': claim(f, 'merge_pr')}
            job_id, action = path.rsplit('/', 2)[1:]
            if action == 'heartbeat':
                return f.c.heartbeat(job_id, Heartbeat(**body), SOURCE)
            if action == 'result':
                if self.lose_result:
                    raise OSError('synthetic response loss')
                jobs = {'id': job_id, **body}
                return report(f, jobs, body['result'])
            return None

    def runner(name, api):
        state = tmp_path / name
        executor = Executor(Registry(tmp_path), type('Kube', (), {})(), type('Host', (), {})(), state,
                            {'runner_role': 'source', 'repositories_file': str(f.repositories)})
        return Worker(api, executor, state / 'jobs', name, role='source', wall_clock=lambda: f.h.now,
                      monotonic=lambda: f.h.now)

    first = runner('writer', API(lose_result=True))
    intent = {'state': 'published', 'repository': pr['repository'], 'pr_number': pr['pr_number'],
              'branch': pr['branch'], 'pr_url': pr['url'], 'commit': HEAD, 'base_commit': BASE,
              'artifact_key': release['artifact_sha256'], 'source_tree_sha256': release['artifact']['source_tree_sha256'],
              'policy': pr['policy']}
    durable_write(Path(first.executor.state_root) / 'publications' / (pr['action_id'] + '.json'), intent)
    with pytest.raises(OSError, match='synthetic response loss'):
        first.once()
    assert sum('PUT' in call for call in transport.writes) == 1
    f.h.now += f.c.settings.lease_seconds + 1
    second = runner('reader', API())
    assert second.once()['receipt_received']
    assert not (second.executor.state_root / 'publications').exists()
    assert sum('PUT' in call for call in transport.writes) == 1
    assert f.c.detail(f.iid)['data']['pr_question']['reason'] == 'merge_outcome_unknown'
    assert deploy_jobs(f) == 0


def test_protected_server_refusal_in_the_final_gap_asks_without_deployment(flow, monkeypatch, tmp_path):
    f = flow
    approved(f)
    job = claim(f, 'merge_pr')
    payload = job['payload']
    pr = f.c.detail(f.iid)['data']['release']['pull_request']
    transport = MergeTransport()
    transport.advance_at_merge = True
    transport.pr_state['head']['ref'] = pr['branch']
    for side in ('head', 'base'):
        transport.pr_state[side]['repo'] = {'full_name': pr['repository']}
    original = Publisher
    monkeypatch.setattr('liveprobe.application_runner.publish_pr.Publisher',
                        lambda *a, **kw: original(*a, execute=transport, **kw))
    durable_write(tmp_path / 'publications' / (pr['action_id'] + '.json'), {
        'state': 'published', 'repository': pr['repository'], 'pr_number': pr['pr_number'],
        'branch': pr['branch'], 'pr_url': pr['url'], 'commit': HEAD, 'base_commit': BASE,
        'artifact_key': payload['artifact_key'], 'source_tree_sha256': payload['source_tree_sha256'],
        'policy': payload['policy'],
    })
    executor = Executor(Registry(tmp_path), object(), object(), tmp_path, {'repositories_file': str(f.repositories)})
    executor.write_guard = lambda: f.c.heartbeat(job['id'], lease(job), SOURCE)
    result = executor.pull_request('merge_pr', payload)
    assert result == {'ok': False, 'write_outcome': 'not_written', 'error': 'merge_base_changed'}
    assert len(transport.writes) == 1 and not transport.pr_state['merged']
    report(f, job, result)
    assert f.c.detail(f.iid)['data']['pr_question']['reason'] == 'merge_base_changed'
    assert deploy_jobs(f) == 0


def test_late_confirmed_merge_is_settled_by_a_read_only_job(flow, monkeypatch):
    f = flow
    approved(f)
    first = claim(f, 'merge_pr')
    reads = []

    def observe(_self, **kwargs):
        reads.append(kwargs)
        if len(reads) == 1:
            raise MergeBlocked('merge_outcome_unknown')
        return proof(f, kwargs)

    monkeypatch.setattr(GitHubMergeObserver, 'observe', observe)
    report(f, first, {'ok': False, 'write_outcome': 'unknown', 'error': 'merge_outcome_unknown'})
    assert deploy_jobs(f) == 0
    second = claim(f, 'merge_pr')
    assert second['payload']['reconcile_only'] is True
    report(f, second, {'ok': True, 'write_outcome': 'not_written', 'merge': SUCCESS['merge']})
    assert deploy_jobs(f) == 1
    with f.c.store.read() as session:
        assert session.get(Job, first['id']).status == 'completed'
    assert len(reads) == 2


def test_preupgrade_queued_pr_job_with_a_fence_can_only_be_reconciled(flow):
    f = flow
    approved(f)
    old = claim(f, 'merge_pr')
    with f.c.store.transaction() as session:
        job = session.get(Job, old['id'])
        job.status = 'queued'
        job.lease_hash = None
    attempts = [claim(f, 'merge_pr'), claim(f, 'merge_pr')]
    issued = [job for job in attempts if job is not None]
    assert len(issued) == 1 and issued[0]['payload']['reconcile_only'] is True
    assert issued[0]['id'] != old['id']
    with f.c.store.read() as session:
        original = session.get(Job, old['id'])
        assert original.status == 'reconciliation_required'
        assert original.fence == 1


def test_server_observed_retarget_after_send_raises_question_without_deployment(flow, monkeypatch):
    f = flow
    approved(f)
    job = claim(f, 'merge_pr')

    def github(_self, path):
        if path.endswith('/protection'):
            return PROTECTION
        assert path.endswith('/pulls/7')
        return {'base': {'ref': 'other-branch', 'repo': {'full_name': 'owner/source'}}, 'merged': True}

    monkeypatch.setattr(GitHubMergeObserver, '_get', github)
    report(f, job, {'ok': False, 'write_outcome': 'unknown', 'error': 'merge_target_changed'})
    detail = f.c.detail(f.iid)
    assert detail['data']['pr_question']['reason'] == 'merge_target_changed'
    assert deploy_jobs(f) == 0
    assert claim(f, 'merge_pr') is None
    with f.c.store.read() as session:
        assert session.get(Job, job['id']).status == 'reconciliation_required'
