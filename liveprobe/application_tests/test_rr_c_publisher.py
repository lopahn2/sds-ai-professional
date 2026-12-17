"""Contract 5 at the runner's actual git and GitHub command boundary."""

import pytest

from liveprobe.application_runner.executor import Executor
from liveprobe.application_runner.publish_pr import PRWriteError
import test_unified_pr_publisher as fixtures


@pytest.fixture(params=[fixtures.PublisherTests, fixtures.MergeTests], ids=['v1', 'v2'])
def publisher(request):
    instance = request.param()
    instance.setUp()
    try:
        yield instance
    finally:
        instance.doCleanups()


@pytest.fixture
def system():
    instance = fixtures.MergeTests()
    instance.setUp()
    try:
        yield instance
    finally:
        instance.doCleanups()


def test_pr_create_uses_server_body_or_v1_default(publisher):
    raw = '## 시험 · QA · 위험\n\n- Synthetic digest'
    body = raw if isinstance(publisher, fixtures.MergeTests) else None
    publisher.publisher.publish('order', publisher.key, 'action-42', body=body)
    call = next(call for call in publisher.transport.calls if call[:3] == ['gh', 'pr', 'create'])
    assert call[call.index('--body') + 1] == (
        raw if body else '고정 산출물의 재현·회귀 시험을 통과했습니다. 사람이 검토·병합해야 합니다. 자동 병합하지 않습니다.'
    )


@pytest.mark.parametrize('lose_on', [1, 2], ids=['push', 'create'])
def test_executor_rechecks_lease_for_each_publication_write(system, monkeypatch, lose_on):
    publisher = system.publisher
    policy = publisher.system_binding('order')
    checks = []

    def guard():
        checks.append(len(system.transport.calls))
        if len(checks) == lose_on:
            raise ValueError('lease_lost')

    def factory(*args, write_guard=None, **kwargs):
        publisher.write_guard = write_guard
        return publisher

    monkeypatch.setattr('liveprobe.application_runner.publish_pr.Publisher', factory)
    executor = Executor(publisher.registry, object(), object(), system.state, {})
    executor.write_guard = guard
    result = executor.pull_request('publish_pr', {'service': 'order', 'artifact_key': system.key,
                                                  'action_id': 'action-42', 'policy': policy})
    assert not result['ok']
    assert result['write_outcome'] == 'unknown'
    assert len(checks) == lose_on
    assert len(system.transport.writes) == lose_on - 1


def test_merge_refuses_missing_and_unrelated_publication_receipts(system):
    with pytest.raises(ValueError, match='merge_publication_receipt_required'):
        system.merge()
    assert not system.transport.writes
    system.publish()
    with pytest.raises(ValueError, match='merge_publication_receipt_conflict'):
        system.publisher.merge('order', 8, fixtures.COMMIT, fixtures.BASE, 'action-42',
                               artifact_key=system.key, source_tree_sha256=system.artifact['source_tree_sha256'])
    assert len(system.transport.writes) == 2
    assert not any('PUT' in call or 'PATCH' in call for call in system.transport.writes)


def test_wrong_active_github_login_refuses_merge_before_intent(system):
    system.publish()
    system.transport.login = 'different-runner'
    with pytest.raises(ValueError, match='merge_identity_mismatch'):
        system.merge()
    assert not (system.state / 'publications' / 'action-42.merge.json').exists()
    assert len(system.transport.writes) == 2


def test_host_policy_mismatch_stops_before_publication(system):
    policy = system.publisher.system_binding('order')
    with pytest.raises(ValueError, match='merge_policy_mismatch'):
        system.publisher.publish('order', system.key, 'action-42',
                                 expected_policy={**policy, 'merge_identity': 'different-runner'})
    assert system.transport.calls == []


def test_merge_preflight_losing_lease_sends_no_put(system):
    system.publish()

    def lost():
        assert system.transport.calls[-1][-1].endswith('/pulls/7')
        raise ValueError('lease_lost')

    system.publisher.write_guard = lost
    with pytest.raises(ValueError, match='lease_lost'):
        system.merge()
    assert len(system.transport.writes) == 2


def test_stale_base_leaves_pr_open_without_a_remote_write(system):
    system.publish()
    system.transport.current_main = 'c' * 40
    system.transport.pr_state['mergeable'] = False
    guards = []
    system.publisher.write_guard = lambda: guards.append(len(system.transport.calls))
    with pytest.raises(PRWriteError, match='merge_base_changed') as error:
        system.merge()
    assert error.value.outcome == 'not_written'
    assert system.transport.pr_state['state'] == 'open'
    assert guards == []
    assert len(system.transport.writes) == 2


def test_refused_protected_merge_reports_blocked(system):
    system.publish()
    system.transport.api_status = 405
    with pytest.raises(PRWriteError, match='merge_blocked') as error:
        system.merge()
    assert error.value.outcome == 'not_written'
    assert sum('PUT' in call for call in system.transport.writes) == 1
    assert not system.transport.pr_state['merged']


def test_main_advances_after_final_precheck_and_protection_refuses_merge(system):
    system.publish()
    system.transport.advance_at_merge = True
    with pytest.raises(PRWriteError, match='merge_base_changed') as error:
        system.merge()
    assert error.value.outcome == 'not_written'
    assert not system.transport.pr_state['merged']
    assert sum('PUT' in call for call in system.transport.writes) == 1
    assert not any('PATCH' in call for call in system.transport.writes)


def test_disabled_admin_enforcement_stops_mutation(system):
    system.publish()
    system.transport.protection['enforce_admins']['enabled'] = False
    with pytest.raises(ValueError, match='merge_base_protection_unverified'):
        system.merge()
    assert len(system.transport.writes) == 2
