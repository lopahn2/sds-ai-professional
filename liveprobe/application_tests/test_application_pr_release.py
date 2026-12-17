"""Repository policy v2 (2026-11-28): the AI opens the PR, one operator approval merges it and deploys prd.

All transports are synthetic: the runner reports are fabricated, and the server's GitHub re-read is patched.
"""
import copy
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.application.contracts import Claim, Report
from app.application.merge_policy import GitHubMergeObserver
from app.application.qa_release import RISK_SCHEMA
from app.application.safety import sha
from app.application.storage import Incident, Job
from test_core_support import HUMAN, NEW_IMAGE, PREFIX, Harness, target

SOURCE = {'subject': 'code-account', 'runner_role': 'source'}
HEAD, BASE, MERGED = 'b' * 40, 'a' * 40, 'c' * 40
IDENTITY = 'liveprobe-runner'


def policy_file(path, version=2):
    policy = {'auto_merge': False, 'each_promotion_requires_confirmation': True, 'environments': ['dev', 'prd']}
    if version == 2:
        policy.update(schema='pr-policy/v2', merge='system_after_operator_approval', merge_method='squash',
                      operator_approval_required_before_merge=True, merge_identity={'login': IDENTITY},
                      base_enforcement='protected_up_to_date')
    else:
        policy['human_merge_required_before_prd'] = True
    path.write_text(json.dumps({'pull_request_policy': policy, 'systems': {'order': {
        'repository': 'owner/source', 'url': 'https://github.com/owner/source', 'base_branch': 'main',
        'services': {'order': {'source_subdir': 'services/order'}}}}}))
    return path


@pytest.fixture
def flow(tmp_path, monkeypatch):
    repositories = policy_file(tmp_path / 'repositories.json')
    protection = {'required_status_checks': {'strict': True, 'contexts': ['ci']}, 'required_pull_request_reviews': {},
                  'enforce_admins': {'enabled': True}, 'allow_force_pushes': {'enabled': False},
                  'allow_deletions': {'enabled': False}}
    synthetic_get = lambda _, path: protection if path.endswith('/branches/main/protection') else {}
    monkeypatch.setattr(GitHubMergeObserver, '_get', synthetic_get)
    h = Harness(repositories_file=str(repositories))
    c = h.app.state.control
    artifact = {'image': NEW_IMAGE, 'source_snapshot_id': 's' * 64, 'diff_sha256': 'd' * 64,
                'source_tree_sha256': '5' * 64, 'build_receipt_sha256': '6' * 64}
    release = {'protocol': 'dev-qa-prd/v3', 'release_id': 'release-one', 'artifact': artifact,
               'artifact_sha256': sha(artifact), 'affected_services': ['order'],
               'targets': {'dev': [target('dev')], 'prd': [dict(target('prd'), previous_image=target('prd')['image'])]},
               'valid': True, 'user_test': None, 'approval': None,
               'stage_results': {'dev': {'verified': True, 'verification': [{'image': NEW_IMAGE}]}},
               'summary_ko': '재고 조회의 0 나누기를 막습니다.', 'risk_ko': '조회 경로만 바뀝니다.',
               'rollback_ko': '이전 이미지로 되돌립니다.',
               'tests': {'before_failed': True, 'after_passed': True, 'regression_executed': True, 'total': 2, 'failed': 0,
                         'report_sha256': '4' * 64, 'executed_tests': [
                             {'id': 'tests/test_main.py::test_run', 'file': 'tests/test_main.py', 'status': 'failed', 'phase': 'before'},
                             {'id': 'tests/test_main.py::test_run', 'file': 'tests/test_main.py', 'status': 'passed', 'phase': 'after'}]}}
    release['risk'] = {'schema': RISK_SCHEMA, 'assessment': 'complete', 'missing': [], 'destructive': False, 'approval_blocked': False,
                       'preservation_ko': '데이터 경로가 관측되지 않았습니다.', 'rollback_ko': release['rollback_ko']}
    release['risk_sha256'] = sha(release['risk'])
    release['plan_sha256'] = c.release_fingerprint(release)
    with c.store.transaction() as session:
        session.add(Incident(id='f' * 32, created_at=h.now - 100, state='qa_queued', document={
            'service': 'order', 'environment': 'dev', 'system': 'samsung-trade', 'reason': 'order failed', 'stages': [],
            'data': {'release': release, 'unified_origin': {'incident_id': 1, 'root_incident_id': 1},
                     'patch': {'tests_added': ['tests/test_main.py::test_run']},
                     'source_snapshot': {'profile_id': 'order'}}}))
    yield SimpleNamespace(h=h, c=c, iid='f' * 32, repositories=repositories)
    h.close()


def pass_qa(f):
    """Drive the real qa_result branch with an accepted, passing receipt (qa_verdict itself is covered elsewhere)."""
    c = f.c
    qa_actor = {'subject': 'qa-account', 'runner_role': 'qa'}
    with c.store.transaction() as session:
        incident = c.get(session, f.iid)
        release = incident.document['data']['release']
        record = {'protocol': 'qa/v1', 'outcome': 'passed', 'receipt_id': 'e' * 64, 'release_id': release['release_id'],
                  'artifact_sha256': release['artifact_sha256'], 'plan_sha256': release['plan_sha256'],
                  'flows': [{'outcome': 'passed', 'steps': [{'id': 'search_dom', 'status': 'passed',
                                                             'expected_ko': '검색 결과 1건을 표시해야 합니다.',
                                                             'summary_ko': '검색 결과 건수를 대조했습니다.'}]}]}
        c.enqueue(session, incident, 'qa', {'release_id': release['release_id'], 'plan_sha256': release['plan_sha256']})
    job = c.claim(Claim(worker_id='qa-worker', capabilities=['qa']), qa_actor)['job']
    with patch('app.application.qa_release.qa_verdict', lambda *a, **k: (copy.deepcopy(record), None)):
        c.report(job['id'], Report(lease_token=job['lease_token'], fencing_token=job['fencing_token'],
                                   result={'ok': True, 'write_outcome': 'not_written', 'qa': record}), qa_actor)


def claim(f, kind):
    return f.c.claim(Claim(worker_id='source-worker', capabilities=[kind]), SOURCE)['job']


def report(f, job, result):
    return f.c.report(job['id'], Report(result=result, lease_token=job['lease_token'], fencing_token=job['fencing_token']), SOURCE)


def published(job, **change):
    pr = {'state': 'published', 'repository': 'owner/source', 'branch': 'codex/liveprobe-' + job['payload']['action_id'],
          'commit': HEAD, 'base_commit': BASE, 'pr_number': 7, 'pr_url': 'https://github.com/owner/source/pull/7',
          'artifact_key': job['payload']['artifact_key'], 'source_tree_sha256': '5' * 64, 'policy': job['payload']['policy']}
    return {'ok': True, 'write_outcome': 'written', 'pull_request': {**pr, **change}}


def approval_body(f, **extra):
    extra = {'pr_number': 7, 'pr_head': HEAD, **extra}
    release = f.c.detail(f.iid)['data']['release']
    return {**{k: release[k] for k in ('release_id', 'artifact_sha256', 'plan_sha256', 'risk_sha256')},
            'image': release['artifact']['image'], 'qa_receipt_id': release['qa']['receipt_id'], **extra}


def system_proof(**change):
    return {'repository': 'owner/source', 'pr_number': 7, 'url': 'https://github.com/owner/source/pull/7',
            'merge_commit': MERGED, 'merged_by': IDENTITY, 'source_tree_sha256': '5' * 64,
            'human_merge_observed': False, 'system_merge_observed': True, **change}


def test_qa_pass_opens_the_pr_then_one_approval_merges_and_queues_prd(flow):
    f = flow
    pass_qa(f)
    assert f.c.detail(f.iid)['state'] == 'pr_publishing'
    job = claim(f, 'publish_pr')
    body = job['payload']['body']
    assert job['payload']['action_id'] == 'a-' + f.iid + '-r1' and job['payload']['artifact_key'] == f.c.detail(f.iid)['data']['release']['artifact_sha256']
    assert '`tests/test_main.py::test_run`' in body and '검색 결과 1건을 표시해야 합니다.' in body and 'release-one' in body
    report(f, job, published(job))
    detail = f.c.detail(f.iid)
    pr = detail['data']['release']['pull_request']
    assert detail['state'] == 'awaiting_prd_approval'
    assert (pr['pr_number'], pr['head_commit'], pr['base_commit'], pr['url']) == (7, HEAD, BASE, 'https://github.com/owner/source/pull/7')

    url = PREFIX + f'/incidents/{f.iid}/approve-prd'
    wrong = f.h.client.post(url, headers=HUMAN, json=approval_body(f, pr_number=8))
    assert wrong.status_code == 409 and wrong.json()['code'] == 'pull_request_changed', wrong.text   # not the PR shown
    approved = f.h.client.post(url, headers=HUMAN, json=approval_body(f, pr_number=7, pr_head=HEAD))
    assert approved.status_code == 200, approved.text
    approval = approved.json()['approval']
    assert (approval['pr_number'], approval['pr_head'], approval['merge']) == (7, HEAD, 'system')
    assert f.c.detail(f.iid)['state'] == 'merge_queued'

    merge = claim(f, 'merge_pr')
    assert {k: merge['payload'][k] for k in ('pr_number', 'head_commit', 'base_commit', 'approval_id')} == {
        'pr_number': 7, 'head_commit': HEAD, 'base_commit': BASE, 'approval_id': approval['id']}
    calls = []
    def observed(_observer, **kwargs):
        calls.append(kwargs)
        return system_proof(pr_head=HEAD, pr_base=BASE, pr_branch=kwargs['approval']['pr_branch'],
                            merged_at=f.h.now, tree_sha='e' * 40)
    with patch.object(GitHubMergeObserver, 'observe', observed):
        report(f, merge, {'ok': True, 'write_outcome': 'written', 'merge': {'state': 'merged', 'pr_number': 7, 'merge_commit': MERGED}})
        detail = f.c.detail(f.iid)
        assert detail['state'] == 'prd_deploy_queued', (detail.get('error'), detail['stages'][-3:])
        assert calls and all(call['merged_by'] == IDENTITY for call in calls)      # the server re-read it itself
        proof = detail['data']['merge_review']
        assert proof['system_merge_observed'] is True and proof['approval_id'] == approval['id']
        assert detail['data']['release']['pull_request']['state'] == 'merged'
        assert f.c.merge_authorized(detail) is True
        forged = copy.deepcopy(detail)
        forged['data']['merge_review']['approval_id'] = 'other-approval'
        assert f.c.merge_authorized(forged) is False
        forged = copy.deepcopy(detail)
        forged['data']['merge_review']['merged_by'] = 'someone-else'
        assert f.c.merge_authorized(forged) is False
    with f.c.store.read() as session:
        deploy = session.query(Job).filter_by(incident_id=f.iid, kind='deploy').one()
        assert deploy.payload['stage'] == 'prd' and deploy.payload['artifact']['image'] == NEW_IMAGE


def test_policy_v1_keeps_the_human_merge_and_opens_no_pr(flow):
    f = flow
    policy_file(f.repositories, version=1)
    pass_qa(f)
    assert f.c.detail(f.iid)['state'] == 'awaiting_prd_approval'
    with f.c.store.read() as session:
        assert session.query(Job).filter_by(incident_id=f.iid, kind='publish_pr').count() == 0


def test_kill_switch_keeps_v1_even_with_policy_v2(flow):
    f = flow
    import dataclasses
    f.c.settings = dataclasses.replace(f.c.settings, system_merge=False)
    pass_qa(f)
    assert f.c.detail(f.iid)['state'] == 'awaiting_prd_approval'


@pytest.mark.parametrize('change', [{'pr_url': 'https://github.com/attacker/source/pull/7'}, {'repository': 'attacker/source'},
                                    {'source_tree_sha256': '9' * 64}, {'commit': 'not-a-commit'}, {'pr_number': 8}])
def test_a_forged_pr_report_stops_instead_of_asking_for_approval(flow, change):
    f = flow
    pass_qa(f)
    job = claim(f, 'publish_pr')
    report(f, job, published(job, **change))
    detail = f.c.detail(f.iid)
    assert detail['state'] == 'handoff' and detail['error']['code'] == 'pr_report_invalid'


def test_unconfirmed_merge_never_deploys(flow):
    f = flow
    pass_qa(f)
    job = claim(f, 'publish_pr')
    report(f, job, published(job))
    assert f.h.client.post(PREFIX + f'/incidents/{f.iid}/approve-prd', headers=HUMAN, json=approval_body(f)).status_code == 200
    merge = claim(f, 'merge_pr')
    def human_merge(_observer, **kwargs):
        from app.application.merge_policy import MergeBlocked
        raise MergeBlocked('human_merge_required')
    with patch.object(GitHubMergeObserver, 'observe', human_merge):
        report(f, merge, {'ok': True, 'write_outcome': 'written', 'merge': {'state': 'merged', 'pr_number': 7, 'merge_commit': MERGED}})
    detail = f.c.detail(f.iid)
    assert detail['state'] == 'handoff' and detail['error']['code'] == 'human_merge_required'
    with f.c.store.read() as session:
        assert session.query(Job).filter_by(incident_id=f.iid, kind='deploy').count() == 0


def test_policy_reverted_after_the_pr_was_opened_refuses_the_system_approval(flow):
    f = flow
    pass_qa(f)
    job = claim(f, 'publish_pr')
    report(f, job, published(job))
    policy_file(f.repositories, version=1)
    response = f.h.client.post(PREFIX + f'/incidents/{f.iid}/approve-prd', headers=HUMAN, json=approval_body(f))
    assert response.status_code == 409 and response.json()['code'] == 'repository_policy_changed'
