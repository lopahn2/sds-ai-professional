"""Read-side proof rejects a changed approval or GitHub merge."""
import copy

import pytest

from app.application.merge_policy import MergeBlocked
from test_unified_merge_policy import observer, v2


@pytest.fixture
def protected(observer):
    obs = v2(observer)
    head, base, tree = 'b' * 40, 'c' * 40, 'd' * 40
    approval = {'pr_number': 1, 'pr_head': head, 'pr_base': base, 'pr_branch': 'codex/liveprobe-action',
                'occurred_at': 1794787199, 'expires_at': 1794787201}
    pr = obs.responses['/repos/owner/source/pulls/1']
    pr['head'].update(sha=head, ref=approval['pr_branch'])
    pr['merged_by']['login'] = 'liveprobe-runner'
    merged = pr['merge_commit_sha']
    for commit in (head, merged):
        obs.responses[f'/repos/owner/source/git/commits/{commit}'] = {'tree': {'sha': tree}, 'parents': [{'sha': base}]}
    args = dict(service='order', pr_number=1, source_tree_sha256=obs.expected, merged_by='liveprobe-runner', approval=approval)
    return obs, args, pr, obs.responses[f'/repos/owner/source/git/commits/{merged}']


@pytest.mark.parametrize('field, value, code', [
    ('head', {'sha': 'f' * 40}, 'merge_approved_head_changed'),
    ('merged_at', '2026-11-15T23:59:58Z', 'merge_outside_approval_window'),
    ('merged_at', '2026-11-16T00:00:01Z', 'merge_outside_approval_window'),
    ('base', {'ref': 'different'}, 'merge_target_changed'),
])
def test_server_refuses_wrong_head_merge_window_or_target(protected, field, value, code):
    obs, args, pr, _ = protected
    proof = obs.observe(**args)
    assert proof['pr_head'] == args['approval']['pr_head'] and proof['merged_at'] == 1794787200
    if isinstance(value, dict):
        pr[field].update(value)
    else:
        pr[field] = value
    with pytest.raises(MergeBlocked, match=code):
        obs.observe(**args)


@pytest.mark.parametrize('change, code', [
    ({'parents': [{'sha': 'e' * 40}]}, 'merge_base_changed'),
    ({'parents': [{'sha': 'c' * 40}, {'sha': 'e' * 40}]}, 'merge_base_changed'),
    ({'tree': {'sha': 'e' * 40}}, 'merge_tree_differs_from_approved'),
])
def test_server_refuses_wrong_squash_parent_or_full_tree(protected, change, code):
    obs, args, _, git_commit = protected
    git_commit.update(change)
    with pytest.raises(MergeBlocked, match=code):
        obs.observe(**args)


@pytest.mark.parametrize('field', ['required_status_checks', 'required_pull_request_reviews',
                                  'enforce_admins', 'allow_force_pushes', 'allow_deletions'])
def test_protection_must_be_proven_and_admin_enforced(protected, field):
    obs, _, _, _ = protected
    key = '/repos/owner/source/branches/main/protection'
    original = copy.deepcopy(obs.responses[key])
    del obs.responses[key][field]
    with pytest.raises(MergeBlocked, match='merge_base_protection_unverified'):
        obs.protected_system_binding('order')
    obs.responses[key] = original
    assert obs.protected_system_binding('order')['mode'] == 'system'
