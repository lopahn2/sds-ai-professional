"""Public Application API regressions for the second package F review."""
from copy import deepcopy
from difflib import unified_diff
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.application.contracts import Approval, CreateIncident
from app.application.merge_policy import GitHubMergeObserver
from app.application.qa_release import prd_restore_evidence
from app.application.safety import sha, text_sha
from app.config import AppConfig, get_settings
from app.unified_api import unified_router
from test_application_pr_release import HEAD, MERGED, policy_file, published
from test_core_analysis import SyntheticTransport
from test_core_support import HUMAN, NEW_IMAGE, PREFIX, target
from test_rr_f_investigation import TeamTransport, calls, harness, source_with_order_java


def post(client, path, body, headers=HUMAN, status=200):
    response = client.post(path, json=body, headers=headers)
    assert response.status_code == status, response.json()
    return response.json()


def answer(question, **overrides):
    binding = {key: question[key] for key in ('question_id', 'round', 'release_id', 'plan_sha256')}
    return {**binding, 'kind': 'answer', 'request_id': 'answer-round-one',
            'note_ko': '주문 수량이 0일 때 재현됩니다.', **overrides}


@pytest.mark.parametrize('linked', [False, True], ids=['native', 'linked'])
def test_public_answer_starts_one_round_and_refuses_stale_binding(monkeypatch, linked):
    with harness(SyntheticTransport(citations=False)) as (h, control, worker):
        incident = h.seed_source()
        assert worker.run_once()
        detail = h.detail(incident)
        question = detail['data']['application_question']
        assert detail['state'] == 'awaiting_operator'
        assert question['state'] == 'open' and question['round'] == 1
        assert question['release_id'] is None and question['plan_sha256'] is None
        native_path = f'{PREFIX}/incidents/{incident}/supplements'

        def exercise(client, path):
            for stale in ({'question_id': 'old-question'}, {'round': 2}):
                rejected = post(client, path, answer(question, **stale), status=409)
                assert rejected.get('detail', rejected)['code'] == 'application_question_stale'
            accepted = post(client, path, answer(question))
            assert accepted['state'] == 'collecting'
            assert accepted['supplement']['status'] == 'applied'
            assert accepted['supplement']['applied_round'] == 2
            assert post(h.client, native_path, answer(question)) == accepted
            rejected = post(client, path, answer(question, request_id='late-answer-one'), status=409)
            assert rejected.get('detail', rejected)['code'] == 'application_question_stale'
            conflict = post(client, path, answer(question, round=2), status=409)
            assert conflict.get('detail', conflict)['code'] == 'supplement_request_conflict'

        if linked:
            # The linked route and Application transaction are real. Core link lookup is the test boundary.
            monkeypatch.delenv('LIVEPROBE_LOCAL_READ_KEY_FILE', raising=False)
            backend = SimpleNamespace(application=h.app, control=control, linked_document=lambda _: detail)
            server = FastAPI()
            server.dependency_overrides[get_settings] = lambda: SimpleNamespace(allowed_hosts=['testserver'])
            server.include_router(unified_router({'unified': backend}))
            with TestClient(server, headers={'X-LiveProbe-Client': 'dashboard'}) as client:
                exercise(client, '/api/incidents/17/code-action/supplements')
        else:
            exercise(h.client, native_path)
        data = h.detail(incident)['data']
        assert data['round'] == 2 and len(data['rounds']) == len(data['supplements']) == 1
        assert data['rounds'][0]['application_question']['state'] == 'answered'
        assert 'application_question' not in data
        assert h.claim(['collect'])['incident_id'] == incident
        assert h.claim(['collect', 'deploy']) is None


@pytest.mark.parametrize('expires', [False, True], ids=['duplicate-observation', 'collection-deadline'])
def test_exhausted_recollection_question_is_answerable_through_public_api(expires):
    provider = SyntheticTransport(confidence=.2)
    with harness(provider) as (h, _, worker):
        incident = h.seed_source()
        assert worker.run_once()
        job = h.claim(['collect'])
        assert job['payload']['purpose'] == 'review_evidence'
        if expires:
            h.now += 901
            assert h.claim(['collect']) is None
        else:
            assert h.report(job, h.collect()).status_code == 200
        detail = h.detail(incident)
        assert detail['state'] == 'awaiting_operator'
        assert detail['data']['evidence_inquiry']['state'] == 'exhausted'
        question = detail['data']['application_question']
        assert question['code'] == 'additional_observation_exhausted'
        response = post(h.client, f'{PREFIX}/incidents/{incident}/supplements', answer(question))
        assert response['supplement']['applied_round'] == 2
        new_job = h.claim(['collect'])
        assert 'purpose' not in new_job['payload']
        assert new_job['id'] != job['id']
        assert 'patch' not in calls(provider)


@pytest.mark.parametrize('trace, locations', [
    ('  File "/fixture/src/main.py", line 2, in reserve\nValueError: invalid quantity\n'
     '  File "/fixture/src/main.py", line 4, in reserve\nValueError: invalid price',
     ['src/main.py:2:reserve', 'src/main.py:4:reserve']),
    ('java.lang.IllegalStateException: invalid quantity\n\tat inventory.Order.reserve(Order.java:11)\n'
     'java.lang.IllegalStateException: invalid price\n\tat inventory.Order.reserve(Order.java:18)',
     ['inventory.Order.reserve(Order.java:11)', 'inventory.Order.reserve(Order.java:18)']),
], ids=['python', 'jvm'])
def test_independent_errors_on_different_lines_of_one_function_require_specialist(trace, locations):
    provider = TeamTransport(['analyst', 'verifier'])
    with harness(provider) as (h, _, worker):
        incident = h.create()
        evidence = h.collect()
        evidence['evidence'].append({**evidence['evidence'][0], 'id': 'E2-order', 'text': trace})
        assert h.report(h.claim(['collect']), evidence).status_code == 200
        assert h.report(h.claim(['source']), source_with_order_java(h)).status_code == 200
        assert worker.run_once()
        assert 'specialist' in calls(provider)
        stage = h.client.get(f'{PREFIX}/incidents/{incident}?view=stage', headers=HUMAN)
        assert stage.status_code == 200
        assert [row['frame'] for row in stage.json()['data']['exception_frames']] == locations


def test_default_team_retains_role_models_and_efforts_in_worker_and_stage_with_shared_config(monkeypatch):
    monkeypatch.setattr('app.application.worker._scoring_config', lambda **_: AppConfig())
    provider = SyntheticTransport(level=2)
    expected = [('analyst', 'gpt-6.2-astra', 'low'), ('specialist', 'gpt-6-luna', 'high'),
                ('critic', 'gpt-6.2-sol', 'xhigh'), ('verifier', 'gpt-6-luna', 'low')]
    settings = {f'{role}_{key}': value for role, model, effort in expected
                for key, value in [('model', model), ('effort', effort)]}
    with harness(provider, **settings) as (h, _, worker):
        incident = h.seed_source()
        assert worker.run_once()
        stage = h.client.get(f'{PREFIX}/incidents/{incident}?view=stage', headers=HUMAN)
        assert stage.status_code == 200
        assert stage.json()['state'] == 'test_build_queued'
        team = stage.json()['data']['analysis_routing']['team']
        assert team['proposed_by'] == 'rule'
        assert [(r['role'], r['model'], r['effort']) for r in team['roles']] == expected
        assert [(r['role'], r['model'], r['effort']) for r in provider.calls[1:-1]] == expected


def test_default_team_rejects_wrong_provider_with_shared_config(monkeypatch):
    monkeypatch.setattr('app.application.worker._scoring_config', lambda **_: AppConfig())
    provider = SyntheticTransport(level=2)
    with harness(provider, critic_model='claude-opus-demo') as (h, _, worker):
        incident = h.seed_source()
        assert worker.run_once()
        detail = h.detail(incident)
        assert calls(provider) == ['classifier']
        assert detail['data']['analysis_routing']['team_error'] == {
            'code': 'application_model_provider_mismatch', 'role': 'critic'}


def human_merge_repository(tmp_path, monkeypatch):
    path = policy_file(tmp_path / 'repositories.json', version=1)
    trees = {}

    def get(_observer, path):
        repo = {'full_name': 'owner/source'}
        if path == '/repos/owner/source/pulls/7':
            return {'state': 'closed', 'merged': True, 'merge_commit_sha': MERGED,
                    'merged_at': '2030-03-17T17:46:40Z', 'merged_by': {'type': 'User', 'login': 'human-reviewer'},
                    'head': {'sha': HEAD, 'repo': repo}, 'base': {'ref': 'main', 'repo': repo}}
        if path == '/repos/owner/source/git/ref/heads/main':
            return {'object': {'sha': MERGED}}
        if path == '/repos/owner/source/branches/main/protection':
            return {'required_status_checks': {'strict': True, 'contexts': ['ci']}, 'required_pull_request_reviews': {},
                    'enforce_admins': {'enabled': True}, 'allow_force_pushes': {'enabled': False},
                    'allow_deletions': {'enabled': False}}
        pytest.fail(f'unexpected GitHub read: {path}')

    def source_tree(_observer, repository, commit, subdir):
        assert (repository, commit, subdir) == ('owner/source', MERGED, 'services/order')
        return trees[MERGED]

    monkeypatch.setattr(GitHubMergeObserver, '_get', get)
    monkeypatch.setattr(GitHubMergeObserver, '_source_tree', source_tree)
    return path, trees


def record_human_merge(h, incident, trees):
    release = h.detail(incident)['data']['release']
    trees[MERGED] = release['artifact']['source_tree_sha256']
    binding = {key: release[key] for key in ('release_id', 'plan_sha256', 'artifact_sha256')}
    proof = post(h.client, f'{PREFIX}/incidents/{incident}/review-merge',
                 {**binding, 'image': release['artifact']['image'], 'pr_number': 7})
    assert proof['merge_review']['human_merge_observed'] is True


@pytest.fixture
def release_api(tmp_path_factory, monkeypatch):
    repository, trees = human_merge_repository(tmp_path_factory.mktemp('rr-f-repositories'), monkeypatch)
    with harness(None, qa_required=True, repositories_file=str(repository)) as (h, control, _):
        h.merge_trees = trees
        roles = ('qa', 'source', 'cluster')
        tokens = {role: f'synthetic-{role}-machine' for role in roles}
        Path(h.settings.machine_identity_file).write_text(json.dumps({'principals': [
            {'subject': role, 'token': tokens[role], 'scopes': ['runner', 'runner:' + role]} for role in roles]}))
        control.catalog.profiles['order']['verification'] = {'kind': 'order', 'path': '/orders'}

        def runner_post(role, path, body):
            return post(h.client, f'{PREFIX}/runner/{path}', body, {'Authorization': f'Bearer {tokens[role]}'})

        def claim(role, kind):
            return runner_post(role, 'claim', {'worker_id': role, 'capabilities': [kind]})['job']

        def report(role, job, result):
            lease = {key: job[key] for key in ('lease_token', 'fencing_token')}
            return runner_post(role, f"jobs/{job['id']}/result", {**lease, 'result': result})

        yield h, control, claim, report


def qa_release(api, old, new, *, legacy_risk=None, path='db/migration/up.sql', incident=None, origin=None,
               release_id='release-one', other_changes=None,
               rollback_ko='이전 이미지로 되돌립니다.', source_result=None):
    """Seed the immutable build and dev verification, then report a passing receipt through the public runner API."""
    h, control, claim, report = api
    if incident is None:
        if origin:
            request = CreateIncident(environment='dev', service='order', reason='합성 주문 오류')
            incident = control.create_linked(request, {'subject': 'synthetic-bridge'}, origin=origin)['id']
        else:
            incident = h.create()
    report('cluster', claim('cluster', 'collect'), h.collect())
    report('source', claim('source', 'source'), source_result or h.source())
    with control.store.transaction() as session:
        row = control.get(session, incident)
        test_root = control.catalog.profiles['order']['test_root']
        test_file, test_body = ('test/check_order.js', 'console.assert(true);\n') if test_root == 'test' else (
            f'{test_root}/test_order.py', 'def test_order():\n    assert True\n')
        test_sha = text_sha(test_body)
        changes = {path: (old, new), **(other_changes or {})}
        diff = ''.join(''.join(unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                            'a/' + name, 'b/' + name, n=0))
                       for name, (before, after) in changes.items())
        if source_result is None:
            files = {name: before for name, (before, _) in changes.items()}
            hashes = {**{name: text_sha(body) for name, body in files.items()}, test_file: test_sha}
            control.data(row, 'source_snapshot', {'profile_id': 'order', 'files': files, 'file_sha256': hashes})
        else:
            pinned = row.document['data']['source_snapshot']
            assert pinned['files'] == source_result['source_snapshot']['files']
            hashes = pinned['file_sha256']
            assert hashes[test_file] == test_sha
        control.data(row, 'patch', {'diff': diff, 'diff_sha256': text_sha(diff), 'summary_ko': '주문 보정'})
        patched_hashes = {name: text_sha(after) for name, (_, after) in changes.items()}
        artifact = {'image': NEW_IMAGE, 'source_tree_sha256': sha({**hashes, **patched_hashes})}
        release = {'valid': True, 'protocol': 'dev-qa-prd/v3', 'release_id': release_id, 'artifact': artifact,
                   'artifact_sha256': sha(artifact), 'affected_services': ['order'],
                   'stage_results': {'dev': {'verified': True, 'verification': [{'image': NEW_IMAGE}]}},
                   'targets': {'dev': [target()], 'prd': [dict(target('prd'), previous_image=target('prd')['image'])]},
                   'rollback_ko': rollback_ko}
        if legacy_risk is None:
            control.finish_prd_plan(session, row, release)
        else:
            release['risk'] = legacy_risk
            release['risk_sha256'] = sha(legacy_risk)
            release['plan_sha256'] = control.release_fingerprint(release)
            control.data(row, 'release', release)
            control.queue_qa(session, row)
    job = claim('qa', 'qa')
    assert job['incident_id'] == incident
    receipt = {**{key: job['payload'][key] for key in ('release_id', 'plan_sha256', 'artifact_sha256')},
               'protocol': 'qa-browser/v1', 'outcome': 'passed', 'image': NEW_IMAGE, 'observed_image': NEW_IMAGE,
               'ui_url': next(iter(control.qa_origins('order'))), 'observed_at': h.now,
               'developer_tests': [{'test_id': test_file + '::test_order', 'file': test_file, 'file_sha256': test_sha}],
               'steps': [{'id': 'order', 'status': 'passed', 'http_status': 200,
                          **{key: 'a' * 64 for key in ('dom_sha256', 'network_sha256', 'independent_sha256', 'screenshot_sha256')}}]}
    report('qa', job, {'ok': True, 'write_outcome': 'not_written', 'qa': {**receipt, 'receipt_id': sha(receipt)}})
    assert h.detail(incident)['data']['release']['qa']['accepted'] is True
    return incident


def approve(h, incident, *, status=200, human_merge=True, **extra):
    if human_merge:
        record_human_merge(h, incident, h.merge_trees)
    release = h.detail(incident)['data']['release']
    binding = {key: release[key] for key in ('release_id', 'plan_sha256', 'artifact_sha256', 'risk_sha256')}
    response = h.client.post(f'{PREFIX}/incidents/{incident}/approve-prd', headers=HUMAN,
                             json={**binding, 'qa_receipt_id': release['qa']['receipt_id'],
                                   'image': NEW_IMAGE, **extra})
    assert response.status_code == status, response.json()
    return response.json()


def restore(h, incident, **overrides):
    release = h.detail(incident)['data']['release']
    return {'release_id': release['release_id'], 'plan_sha256': release['plan_sha256'],
            'backup_ref': 'backups/order/fixture-1', 'restore_check_ko': '복원 시험에서 주문 행 수를 대조했습니다.',
            'confirmed': True, **overrides}


@pytest.mark.parametrize('tamper', [False, True], ids=['matching-plan', 'changed-plan'])
def test_passing_destructive_qa_queues_pr_but_prd_approval_stays_blocked(release_api, tamper):
    h, control, claim, report = release_api
    policy_file(Path(h.settings.repositories_file))
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    assert h.detail(incident)['state'] == 'pr_publishing'
    job = claim('source', 'publish_pr')
    assert job['incident_id'] == incident
    release = h.detail(incident)['data']['release']
    report('source', job, published(job, source_tree_sha256=release['artifact']['source_tree_sha256']))
    detail = h.detail(incident)
    assert detail['state'] == 'awaiting_prd_approval'
    assert approve(h, incident, status=409, human_merge=False, pr_number=7, pr_head=HEAD)['code'] == 'destructive_change_evidence_missing'
    assert claim('source', 'merge_pr') is None
    assert claim('cluster', 'deploy') is None
    evidence = restore(h, incident)
    approved = approve(h, incident, human_merge=False, pr_number=7, pr_head=HEAD, restore_evidence=evidence)
    assert approved['state'] == 'merge_queued' and approved['approval']['restore_evidence'] == evidence
    if tamper:
        with control.store.transaction() as session:
            row = control.get(session, incident)
            release = deepcopy(row.document['data']['release'])
            release['approval']['restore_evidence']['plan_sha256'] = '1' * 64
            control.data(row, 'release', release)
        assert claim('source', 'merge_pr') is None
    else:
        assert claim('source', 'merge_pr')['incident_id'] == incident
    assert claim('cluster', 'deploy') is None


@pytest.mark.parametrize('old,new', [
    ('SELECT id FROM orders;\n', 'DELETE\n/* business check */\nFROM\norders;\n'),
    ('DELETE\nFROM\norders\nWHERE id = 12;\n', 'DELETE\nFROM\norders\nWHERE id = 15;\n'),
    ('SELECT id FROM orders;\n', 'WITH changed AS (\nUPDATE orders\nSET status = 0 RETURNING id\n) SELECT id FROM changed;\n'),
], ids=['multiline-delete', 'unchanged-command', 'data-changing-cte'])
def test_multiline_sql_requires_restore_evidence_at_public_approval(release_api, old, new):
    h, _, claim, _ = release_api
    incident = qa_release(release_api, old, new)
    release = h.detail(incident)['data']['release']
    assert release['risk']['destructive'] is True
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


def test_opaque_sql_needs_restore_confirmation_at_prd_approval(release_api):
    h, control, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DO $$\nBEGIN\nCALL run_migration();\nEND\n$$;\n')
    release = h.detail(incident)['data']['release']
    assert release['risk']['destructive'] is True
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    body = Approval(**{key: release[key] for key in ('release_id', 'plan_sha256', 'artifact_sha256', 'risk_sha256')},
                    qa_receipt_id=release['qa']['receipt_id'], image=NEW_IMAGE, restore_evidence=restore(h, incident))
    assert control.v3_approval_ready(release, body) is None
    assert claim('cluster', 'deploy') is None


def test_legacy_line_based_migration_risk_requires_reassessment_for_public_approval(release_api):
    h, _, claim, _ = release_api
    legacy = {'schema': 'prd-risk/v2', 'assessment': 'complete', 'destructive': False, 'approval_blocked': False,
              'changed_files': [{'file': 'db/migration/up.sql', 'kind': 'migration'}]}
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE\nFROM\norders;\n', legacy_risk=legacy)
    assert approve(h, incident, status=409)['code'] == 'risk_assessment_incomplete'
    assert claim('cluster', 'deploy') is None


def test_sql_literals_do_not_count_as_executed_statements_or_expose_the_literal(release_api):
    h, _, claim, _ = release_api
    unchanged = '-- DELETE FROM obsolete_orders;\n'
    old = unchanged + "SELECT 'old';\n"
    incident = qa_release(release_api, old, unchanged + "SELECT 'DROP TABLE orders;';\n")
    risk = h.detail(incident)['data']['release']['risk']
    assert risk['assessment'] == 'complete' and risk['destructive'] is True
    assert risk['changed_files'][0]['statements'] == ['SELECT']
    assert approve(h, incident, status=409)['code'] == 'destructive_change_evidence_missing'
    assert claim('cluster', 'deploy') is None


def test_approval_api_rejects_restore_evidence_for_another_release_or_plan(release_api):
    h, _, claim, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    for wrong_binding in ({'release_id': 'previous-release'}, {'plan_sha256': '1' * 64}, {'confirmed': False}):
        rejected = approve(h, incident, status=409, restore_evidence=restore(h, incident, **wrong_binding))
        assert rejected['code'] == 'destructive_change_evidence_missing'
    approve(h, incident, status=422, restore_evidence=restore(h, incident, confirmed='true'))
    assert claim('cluster', 'deploy') is None


def test_detail_projects_release_bound_question_and_rejects_stale_answer(release_api):
    h, _, _, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    detail = h.detail(incident)
    release = detail['data']['release']
    question = detail['data']['application_question']
    assert question['code'] == 'destructive_change_evidence_missing'
    assert question['release_id'] == release['release_id'] and question['plan_sha256'] == release['plan_sha256']
    path = f'{PREFIX}/incidents/{incident}/supplements'
    stale = post(h.client, path, answer(question, plan_sha256='1' * 64), status=409)
    assert stale['code'] == 'application_question_stale'
    assert post(h.client, path, answer(question))['supplement']['applied_round'] == 2
    assert 'application_question' not in h.detail(incident)['data']


def test_approval_model_passes_bound_restore_evidence_to_storage_interface(release_api):
    h, control, _, _ = release_api
    incident = qa_release(release_api, 'SELECT id FROM orders;\n', 'DELETE FROM orders;\n')
    evidence = restore(h, incident)
    release = h.detail(incident)['data']['release']
    submission = {**evidence, 'backup_ref': f" {evidence['backup_ref']} "}
    body = Approval(**{key: release[key] for key in ('release_id', 'plan_sha256', 'artifact_sha256', 'risk_sha256')},
                    qa_receipt_id=release['qa']['receipt_id'], image=NEW_IMAGE, restore_evidence=submission)
    assert control.v3_approval_ready(release, body) is None
    assert prd_restore_evidence(release, body.restore_evidence) == evidence
    assert prd_restore_evidence({**release, 'plan_sha256': '1' * 64}, body.restore_evidence) is None
