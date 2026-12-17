"""Regression tests for the six package C round-two review findings."""
import copy
import dataclasses
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess

from fastapi import HTTPException
import pytest

from app.application.contracts import Claim
from app.application.merge_policy import GitHubMergeObserver
from app.application.storage import Job
from liveprobe.application_runner.executor import Executor
from liveprobe.application_runner.publish_pr import Publisher
from liveprobe.application_runner.worker import durable_write
from test_application_pr_release import (BASE, HEAD, IDENTITY, MERGED, SOURCE, approval_body, claim, flow,
                                         pass_qa, policy_file, report, system_proof)
from test_core_support import HUMAN, PREFIX
from test_rr_c_pr_leases import CLUSTER, approve, approved, deploy_jobs, lease, publish
from test_rr_c_publisher import system
from test_unified_pr_publisher import MergeTransport, PROTECTION, Registry


@pytest.mark.parametrize('fallback', ['policy_v1', 'switch_off', 'protection_unverified'])
def test_standalone_v3_fallback_requires_human_merge(flow, monkeypatch, fallback):
    with flow.c.store.transaction() as session:
        flow.c.drop(flow.c.get(session, flow.iid), 'unified_origin')
    assert flow.c.settings.unified_mode is False
    if fallback == 'policy_v1':
        policy_file(flow.repositories, version=1)
    elif fallback == 'switch_off':
        flow.c.settings = dataclasses.replace(flow.c.settings, system_merge=False)
    else:
        monkeypatch.setattr(GitHubMergeObserver, '_get', lambda *_: {})
    pass_qa(flow)
    assert flow.c.detail(flow.iid)['state'] == 'awaiting_prd_approval'
    assert claim(flow, 'publish_pr') is None
    response = approve(flow)
    assert response.status_code == 409 and response.json()['code'] == 'pull_request_merge_unobserved'
    assert deploy_jobs(flow) == 0
    assert flow.c.claim(Claim(worker_id='cluster', capabilities=['deploy']), CLUSTER)['job'] is None

    human = system_proof(merged_by='human', human_merge_observed=True, system_merge_observed=False)
    monkeypatch.setattr(GitHubMergeObserver, 'observe', lambda *_a, **_kw: dict(human))
    fields = ('release_id', 'artifact_sha256', 'plan_sha256', 'image', 'pr_number')
    body = {key: value for key, value in approval_body(flow).items() if key in fields}
    reviewed = flow.h.client.post(PREFIX + f'/incidents/{flow.iid}/review-merge', headers=HUMAN, json=body)
    assert reviewed.status_code == 200
    assert approve(flow).status_code == 200 and deploy_jobs(flow) == 1
    job = flow.c.claim(Claim(worker_id='cluster', capabilities=['deploy']), CLUSTER)['job']
    assert job and job['payload']['stage'] == 'prd'


def test_publication_refuses_replacement_between_registration_reads(system, monkeypatch):
    publisher = system.publisher
    config = publisher.repositories_file
    expected = {**publisher.system_binding('order'), 'repository': 'example/replacement'}
    records = json.loads(config.read_text())
    record = next(iter(records['systems'].values()))
    record.update(repository=expected['repository'], url='https://github.com/' + expected['repository'])
    replacement = config.with_suffix('.replacement')
    replacement.write_text(json.dumps(records))
    original_read = Path.read_text

    def read_then_replace(path, *args, **kwargs):
        content = original_read(path, *args, **kwargs)
        if path == config and replacement.exists():
            replacement.replace(config)
        return content

    monkeypatch.setattr(Path, 'read_text', read_then_replace)
    with pytest.raises(ValueError, match='merge_policy_mismatch'):
        publisher.publish('order', system.key, 'action-42', expected_policy=expected)
    assert not replacement.exists()
    assert system.transport.writes == []


def merge_executor(flow, job, transport, state, monkeypatch, *, writer=False):
    monkeypatch.setattr('liveprobe.application_runner.publish_pr.Publisher',
                        lambda *a, **kw: Publisher(*a, execute=transport, **kw))
    executor = Executor(Registry(state), object(), object(), state, {'repositories_file': str(flow.repositories)})
    if writer:
        pr = flow.c.detail(flow.iid)['data']['release']['pull_request']
        for side in ('head', 'base'):
            transport.pr_state[side]['repo'] = {'full_name': pr['repository']}
        transport.pr_state['head'].update(sha=HEAD, ref=pr['branch'])
        payload = job['payload']
        durable_write(state / 'publications' / (pr['action_id'] + '.json'), {
            'state': 'published', 'repository': pr['repository'], 'pr_number': pr['pr_number'],
            'branch': pr['branch'], 'pr_url': pr['url'], 'commit': HEAD, 'base_commit': BASE,
            'artifact_key': payload['artifact_key'], 'source_tree_sha256': payload['source_tree_sha256'],
            'policy': payload['policy'],
        })
        executor.write_guard = lambda: flow.c.heartbeat(job['id'], lease(job), SOURCE)
    return executor


def github_merge(flow, monkeypatch, approval, pr, *, protected=True, main=MERGED):
    repository = {'full_name': pr['repository']}
    prefix = '/repos/' + pr['repository']
    calls = []
    row = {
        'merged': True, 'state': 'closed', 'merge_commit_sha': MERGED,
        'merged_at': datetime.fromtimestamp(int(approval['occurred_at']) + 1, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'merged_by': {'type': 'User', 'login': IDENTITY},
        'head': {'sha': HEAD, 'ref': pr['branch'], 'repo': repository},
        'base': {'sha': BASE, 'ref': 'main', 'repo': repository},
    }

    def get(_observer, path):
        calls.append(path)
        if path == prefix + '/branches/main/protection':
            return PROTECTION if protected else {}
        assert path.startswith(prefix + '/'), path
        section = path.removeprefix(prefix)
        if section == '/pulls/7':
            return copy.deepcopy(row)
        if section in ('/git/commits/' + HEAD, '/git/commits/' + MERGED):
            return {'parents': [{'sha': BASE}], 'tree': {'sha': 'e' * 40}}
        assert section == '/git/ref/heads/main', section
        return {'object': {'sha': main}}

    def source_tree(_observer, repo, commit, subdir):
        assert (repo, commit, subdir) == (pr['repository'], MERGED, 'services/order')
        return flow.c.detail(flow.iid)['data']['release']['artifact']['source_tree_sha256']

    monkeypatch.setattr(GitHubMergeObserver, '_get', get)
    monkeypatch.setattr(GitHubMergeObserver, '_source_tree', source_tree)
    return row, calls


@pytest.mark.parametrize('changed, code', [
    ('policy_v1', 'repository_policy_changed'),
    ('switch_off', 'repository_policy_changed'),
    ('protection_lost', 'repository_policy_changed'),
    ('approval_expired', 'merge_approval_invalid'),
    ('main_advanced', 'merged_main_changed'),
])
def test_reconcile_lost_merge_records_fact_without_prd(flow, monkeypatch, tmp_path, changed, code):
    class LostResponse(MergeTransport):
        def __call__(self, args, **kwargs):
            if args[-1].endswith('/pulls/7') and self.pr_state['merged'] and self.uncertain_merge:
                raise subprocess.TimeoutExpired(args, 1)
            return super().__call__(args, **kwargs)

    approved(flow)
    first = claim(flow, 'merge_pr')
    release = flow.c.detail(flow.iid)['data']['release']
    approval, pr = release['approval'], release['pull_request']
    transport = LostResponse()
    transport.uncertain_merge = True
    writer = merge_executor(flow, first, transport, tmp_path / 'writer', monkeypatch, writer=True)
    assert writer.pull_request('merge_pr', first['payload']) == {
        'ok': False, 'error': 'merge_outcome_unknown', 'write_outcome': 'unknown'}
    assert transport.pr_state['merged'] and sum('PUT' in call for call in transport.writes) == 1
    # No report arrived from the writer. The server must reconcile after its lease expires.
    flow.h.now = first['lease_expires_at'] + 1
    if changed == 'policy_v1':
        policy_file(flow.repositories, version=1)
        records = json.loads(flow.repositories.read_text())
        records['systems']['order']['repository'] = 'owner/replacement'
        records['systems']['order']['services']['order']['source_subdir'] = 'services/replacement'
        flow.repositories.write_text(json.dumps(records))
    elif changed == 'switch_off':
        flow.c.settings = dataclasses.replace(flow.c.settings, system_merge=False)
    elif changed == 'approval_expired':
        flow.h.now = approval['expires_at'] + 1
    _, reads = github_merge(flow, monkeypatch, approval, pr, protected=changed != 'protection_lost',
                            main=HEAD if changed == 'main_advanced' else MERGED)

    second = claim(flow, 'merge_pr')
    assert second['payload']['reconcile_only'] is True
    # The reader's failed read is also inconclusive. The API makes its own authoritative observation.
    reader = merge_executor(flow, second, transport, tmp_path / 'reader', monkeypatch)
    report(flow, second, reader.pull_request('merge_pr', second['payload']))
    with flow.c.store.read() as session:
        assert session.get(Job, first['id']).status == 'completed'
        assert session.get(Job, second['id']).status == 'completed'
    detail = flow.c.detail(flow.iid)
    assert detail['error']['code'] == code
    assert detail['data']['merge_review']['merge_commit'] == MERGED
    assert detail['data']['merge_review']['approval_id'] == approval['id']
    assert detail['data']['release']['pull_request']['state'] == 'merged'
    assert f'/repos/{pr["repository"]}/pulls/7' in reads
    assert len(transport.writes) == 1 and deploy_jobs(flow) == 0


@pytest.mark.parametrize('moved', ['head', 'base'])
def test_stale_pr_changed_after_last_read_is_never_closed_or_restarted(flow, monkeypatch, tmp_path, moved):
    class ConcurrentRetarget(MergeTransport):
        def __call__(self, args, **kwargs):
            if args[-1].endswith('/pulls/7') and 'PATCH' not in args:
                # Serve the snapshot from immediately before the remote edit.
                if not hasattr(self, 'snapshot'):
                    self.snapshot = copy.deepcopy(self.pr_state)
                self.calls.append(args)
                response = copy.deepcopy(self.snapshot)
                response['base']['sha'] = self.current_main
                if moved == 'head':
                    self.pr_state['head']['sha'] = 'd' * 40
                else:
                    self.pr_state['base']['ref'] = 'retargeted'
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(response))
            return super().__call__(args, **kwargs)

    approved(flow)
    job = claim(flow, 'merge_pr')
    transport = ConcurrentRetarget()
    transport.current_main = 'f' * 40
    executor = merge_executor(flow, job, transport, tmp_path, monkeypatch, writer=True)
    result = executor.pull_request('merge_pr', job['payload'])
    assert transport.pr_state[moved] != transport.snapshot[moved]
    assert transport.writes == [] and transport.pr_state['state'] == 'open'
    assert result == {'ok': False, 'write_outcome': 'not_written', 'error': 'merge_base_changed'}
    report(flow, job, result)
    detail = flow.c.detail(flow.iid)
    assert detail['data']['pr_question']['reason'] == 'merge_base_changed'
    assert detail['data'].get('round', 1) == 1 and not detail['data'].get('rounds')
    assert claim(flow, 'merge_pr') is None and deploy_jobs(flow) == 0


@pytest.mark.parametrize('at', ['same_second', 'next_second'])
def test_fractional_approval_waits_then_checks_github_merge_timestamp(flow, monkeypatch, at):
    publish(flow)
    flow.h.now += 0.25
    approval = approve(flow).json()['approval']
    assert claim(flow, 'merge_pr') is None
    flow.h.now += 0.5
    assert claim(flow, 'merge_pr') is None
    flow.h.now += 0.25
    job = claim(flow, 'merge_pr')
    assert job is not None
    pr = flow.c.detail(flow.iid)['data']['release']['pull_request']
    row, _ = github_merge(flow, monkeypatch, approval, pr)
    if at == 'same_second':
        row['merged_at'] = datetime.fromtimestamp(int(approval['occurred_at']), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    report(flow, job, {'ok': True, 'write_outcome': 'written',
                       'merge': {'state': 'merged', 'pr_number': 7, 'merge_commit': MERGED}})
    detail = flow.c.detail(flow.iid)
    if at == 'same_second':
        assert detail['error']['code'] == 'merge_outside_approval_window'
        assert deploy_jobs(flow) == 0
    else:
        assert detail['data']['merge_review']['merged_at'] == flow.h.now
        assert deploy_jobs(flow) == 1


def test_claim_and_heartbeat_cap_merge_lease_at_approval_expiry(flow):
    approved(flow)
    expires = flow.c.detail(flow.iid)['data']['release']['approval']['expires_at']
    flow.h.now = expires - 2
    uncapped = flow.h.now + flow.c.settings.lease_seconds
    job = claim(flow, 'merge_pr')
    assert job['lease_expires_at'] == expires < uncapped
    flow.h.now = expires - 1
    heartbeat = flow.c.heartbeat(job['id'], lease(job), SOURCE)
    assert heartbeat['lease_expires_at'] == expires < flow.h.now + flow.c.settings.lease_seconds
    flow.h.now = expires + 1
    assert flow.h.now < uncapped
    with pytest.raises(HTTPException) as exc:
        flow.c.heartbeat(job['id'], lease(job), SOURCE)
    assert exc.value.detail['code'] == 'job_lease_expired'
    assert claim(flow, 'merge_pr')['payload']['reconcile_only'] is True
    assert deploy_jobs(flow) == 0
