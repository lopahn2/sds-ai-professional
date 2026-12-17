"""Verify question bindings, release risk and round archives with synthetic data."""
from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.application.contracts import Claim, Report, Supplement
from app.application.qa_release import application_question, risk_picture
from app.application.safety import sha, text_sha
from test_core_support import HUMAN, NEW_IMAGE, PREFIX, target
from test_rr_f_investigation import TeamTransport, calls, harness
from test_rr_f_round_two import human_merge_repository, record_human_merge

ACTOR = {'subject': 'synthetic-tester'}


def answer(question, request_id='answer-round-1', **overrides):
    fields = {key: question[key] for key in ('question_id', 'round', 'release_id', 'plan_sha256')}
    return Supplement.model_validate({**fields, 'request_id': request_id, 'kind': 'answer',
                                      'note_ko': '입력값 0에서 재현됩니다.', **overrides})


def test_answer_requires_question_and_round_and_complete_release_binding():
    question = {'question_id': 'q1', 'round': 1, 'release_id': None, 'plan_sha256': None}
    for fields in ({'question_id': None}, {'round': None}, {'round': '1'}, {'release_id': 'release-only'},
                   {'plan_sha256': 'e' * 64}, {'kind': 'revise'}):
        with pytest.raises(ValidationError):
            answer(question, **fields)


def test_answer_opens_one_round_and_stale_or_conflicting_replays_are_refused():
    provider = TeamTransport(['analyst', 'verifier'], risk='high')
    provider.citations = False
    with harness(provider) as (h, control, worker):
        incident = h.seed_source()
        assert worker.run_once()
        doc = h.detail(incident)
        assert doc['state'] == 'awaiting_operator'
        question = application_question(doc, doc['state'])
        assert question and question['round'] == 1 and question['release_id'] is None
        for fields in ({'question_id': 'old'}, {'round': 2}):
            with pytest.raises(HTTPException) as rejected:
                control.answer_question(incident, answer(question, **fields), ACTOR)
            assert rejected.value.detail['code'] == 'application_question_stale'
        body = answer(question)
        result = control.answer_question(incident, body, ACTOR)
        assert control.answer_question(incident, body, ACTOR) == result
        assert result['state'] == 'collecting' and result['supplement']['applied_round'] == 2
        for attempted, error in ((answer(question, 'stale-round-1'), 'application_question_stale'),
                                 (answer(question, question_id='other'), 'supplement_request_conflict')):
            with pytest.raises(HTTPException) as rejected:
                control.answer_question(incident, attempted, ACTOR)
            assert rejected.value.detail['code'] == error
        data = h.detail(incident)['data']
        assert data['round_request']['note_ko'] == body.note_ko
        assert data['rounds'][0]['application_question']['state'] == 'answered'
        assert 'application_question' not in data and 'analysis_lease' not in data
        assert h.claim(['collect'])['incident_id'] == incident
        assert h.claim(['collect', 'deploy']) is None


def passing_release(control, *, release_id='rel-one'):
    artifact = {'image': NEW_IMAGE}
    release = {'valid': True, 'protocol': 'dev-qa-prd/v3', 'release_id': release_id,
               'artifact': artifact, 'artifact_sha256': sha(artifact), 'affected_services': ['order'],
               'targets': {'prd': [dict(target('prd'), previous_image=target('prd')['image'])]},
               'rollback_ko': '이전 이미지를 배포합니다.'}
    old = 'SELECT value FROM items;\n'
    diff = f'--- a/up.sql\n+++ b/up.sql\n@@ -1 +1 @@\n-{old}+DELETE FROM items;\n'
    release['risk'] = risk_picture(release, {'service': 'order', 'data': {'patch': {'diff': diff, 'diff_sha256': sha(diff)},
        'source_snapshot': {'files': {'up.sql': old}},
        'analysis_routing': {'effective_level': 3, 'classification_risk': 'high'}}},
        {'test_root': 'tests', 'verification': {'kind': 'order', 'path': '/order'}})
    release['risk_sha256'] = sha(release['risk'])
    release['plan_sha256'] = control.release_fingerprint(release)
    release['qa'] = {**{key: release[key] for key in ('release_id', 'artifact_sha256', 'plan_sha256')},
                     'accepted': True, 'outcome': 'passed', 'receipt_id': 'e' * 64}
    return release


def approval(release, restore_evidence=None, **overrides):
    return SimpleNamespace(**{**{'qa_receipt_id': release['qa']['receipt_id'], 'risk_sha256': release['risk_sha256'],
                                'restore_evidence': restore_evidence}, **overrides})


def test_destructive_release_is_pr_publishable_but_approval_needs_exact_restore_confirmation():
    with harness(None) as (_, control, _):
        release = passing_release(control)
        assert release['risk']['assessment'] == 'complete'
        assert release['risk']['destructive'] is True
        assert control.pr_publishable(release)
        assert not control.pr_publishable({**release, 'risk_sha256': '0' * 64})
        assert not control.pr_publishable({**release, 'qa': {**release['qa'], 'accepted': False}})
        assert control.v3_approval_ready(release, approval(release)) == 'destructive_change_evidence_missing'
        evidence = {key: release[key] for key in ('release_id', 'plan_sha256')}
        evidence.update(confirmed=True, backup_ref='backup record 17', restore_check_ko='복원 시험을 확인했습니다.')
        for change in ({'release_id': 'other'}, {'plan_sha256': '0' * 64}, {'confirmed': False},
                       {'backup_ref': ' '}, {'restore_check_ko': ''}):
            assert control.v3_approval_ready(release, approval(release, {**evidence, **change})) == 'destructive_change_evidence_missing'
        assert control.v3_approval_ready(release, approval(release, evidence, risk_sha256='0' * 64)) == 'approval_evidence_conflict'
        assert control.v3_approval_ready(release, approval(release, evidence)) is None
        release['approval'] = {'restore_evidence': evidence}
        assert control.v3_approval_ready(release) is None
        altered = {**release, 'approval': {'restore_evidence': {**evidence, 'plan_sha256': '0' * 64}}}
        assert control.v3_approval_ready(altered) == 'destructive_change_evidence_missing'
        another = passing_release(control, release_id='rel-two')
        another['approval'] = release['approval']
        assert control.pr_publishable(another)
        assert control.v3_approval_ready(another) == 'destructive_change_evidence_missing'


def test_release_question_uses_plan_and_release_and_answer_cannot_transfer_restore_evidence():
    with harness(None) as (h, control, _):
        iid = h.seed_source()
        with control.store.transaction() as session:
            incident = control.get(session, iid)
            first = passing_release(control, release_id='first')
            control.data(incident, 'release', first)
            control.transition(session, incident, 'awaiting_prd_approval')
        question = application_question(h.detail(iid), 'awaiting_prd_approval')
        assert question['code'] == 'destructive_change_evidence_missing'
        assert question['round'] == 1 and question['plan_sha256'] == first['plan_sha256']
        for invalid in ({'release_id': None, 'plan_sha256': None}, {'plan_sha256': 'f' * 64}):
            with pytest.raises(HTTPException) as err:
                control.answer_question(iid, answer(question, **invalid), ACTOR)
            assert err.value.detail['code'] == 'application_question_stale'
        result = control.answer_question(iid, answer(question), ACTOR)
        assert result['supplement']['release_id'] == first['release_id']
        assert h.detail(iid)['data']['rounds'][0]['release']['valid'] is False
        with control.store.transaction() as session:
            incident = control.get(session, iid)
            second = passing_release(control, release_id='second')
            control.data(incident, 'release', second)
            control.transition(session, incident, 'awaiting_prd_approval')
        updated = application_question(h.detail(iid), 'awaiting_prd_approval')
        assert updated['question_id'] != question['question_id']
        assert control.v3_approval_ready(second) == 'destructive_change_evidence_missing'
        with pytest.raises(HTTPException) as err:
            control.answer_question(iid, answer(question, 'answer-old-release'), ACTOR)
        assert err.value.detail['code'] == 'application_question_stale'


def test_start_round_archives_actual_team_and_resets_current_routing_and_budget():
    provider = TeamTransport(['analyst', 'verifier'])
    with harness(provider) as (h, control, worker):
        iid = h.seed_source()
        assert worker.run_once()
        first = h.detail(iid)['data']['analysis_routing']
        with control.store.transaction() as session:
            control.start_round(session, control.get(session, iid), 'operator_supplement', '확인', ACTOR)
        pending = h.detail(iid)['data']
        assert pending['round'] == 2
        assert 'analysis_routing' not in pending and 'analysis_lease' not in pending
        assert pending['rounds'][0]['analysis_routing'] == first

        provider.roles = ['verifier', 'analyst', 'critic']
        assert h.report(h.claim(['collect']), h.collect()).status_code == 200
        assert h.report(h.claim(['source']), h.source()).status_code == 200
        assert worker.run_once()
        analysed = h.detail(iid)['data']
        assert [role['role'] for role in analysed['analysis_routing']['team']['roles']] == ['analyst', 'critic', 'verifier']
        assert analysed['rounds'][0]['analysis_routing'] == first
        assert analysed['analysis_lease']['calls'] == len(calls(provider)) - 4 == 5


def test_high_risk_release_passes_dev_qa_and_reaches_prd_gate_without_production_write(tmp_path, monkeypatch):
    provider = TeamTransport(['analyst', 'verifier'], risk='high')
    repository, trees = human_merge_repository(tmp_path, monkeypatch)
    with harness(provider, qa_required=True, repositories_file=str(repository)) as (h, control, worker):
        control.catalog.profiles['order']['database'] = 'none'
        control.catalog.profiles['order']['verification'] = {'kind': 'order', 'path': '/api/orders/check'}
        incident = h.create()

        def next_job(role, kind, data):
            actor = {'subject': f'synthetic-{role}', 'runner_role': role}
            job = control.claim(Claim(worker_id='fake-runner', capabilities=[kind]), actor)['job']
            assert job and job['incident_id'] == incident
            contents = data(job['payload']) if callable(data) else data
            control.report(job['id'], Report(lease_token=job['lease_token'], fencing_token=job['fencing_token'],
                                             result=contents), actor)

        next_job('cluster', 'collect', h.collect())
        next_job('source', 'source', h.source())
        assert worker.run_once()
        assert h.detail(incident)['state'] == 'test_build_queued'
        test_file = 'tests/test_main.py'
        test_id = test_file + '::test_run'
        file_sha = text_sha('def test_run():\n    assert run() == 0\n')
        built_tree = {'src/main.py': text_sha('def run():\n    return 0\n'), test_file: file_sha}
        next_job('source', 'test_build', lambda body: {'ok': True, 'tests': {
            'before_failed': True, 'after_passed': True, 'regression_executed': True, 'total': 2, 'failed': 0,
            'executed_tests': [{'id': test_id, 'file': test_file, 'status': status, 'phase': phase}
                               for phase, status in [('before', 'failed'), ('after', 'passed')]],
            'report_sha256': '4' * 64}, 'artifact': {'image': NEW_IMAGE, 'source_snapshot_id': 'snapshot-one',
            'diff_sha256': body['patch']['diff_sha256'], 'source_tree_sha256': sha(built_tree), 'build_receipt_sha256': '6' * 64}})
        next_job('cluster', 'collect', {'ok': True, 'target': target('dev')})
        next_job('cluster', 'deploy', lambda body: {'ok': True, 'write_outcome': 'written', 'targets': [
            dict(t, image=NEW_IMAGE, resource_version='11') for t in body['targets']]})
        next_job('cluster', 'verify', {'ok': True, 'write_outcome': 'not_written', 'verification': [
            {'environment': 'dev', 'service': 'order', 'image': NEW_IMAGE,
             'business': {'ok': True, 'profile_id': 'order', 'body_sha256': 'a' * 64, 'status_code': 200}}]})
        next_job('cluster', 'collect', {'ok': True, 'target': target('prd')})
        assert h.detail(incident)['state'] == 'qa_queued'

        def qa_result(body):
            evidence = {**{key: body[key] for key in ('release_id', 'artifact_sha256', 'plan_sha256')},
                        'protocol': 'qa-browser/v1', 'outcome': 'passed', 'image': NEW_IMAGE, 'observed_image': NEW_IMAGE,
                        'ui_url': next(iter(control.qa_origins('order'))), 'observed_at': h.now,
                        'developer_tests': [{'file': test_file, 'test_id': test_id, 'file_sha256': file_sha}],
                        'steps': [{'id': 'business_read', 'status': 'passed', 'http_status': 200,
                                   **{key: 'a' * 64 for key in ('dom_sha256', 'network_sha256', 'independent_sha256', 'screenshot_sha256')}}]}
            return {'ok': True, 'write_outcome': 'not_written', 'qa': {**evidence, 'receipt_id': sha(evidence)}}

        next_job('qa', 'qa', qa_result)
        detail = h.detail(incident)
        assert detail['state'] == 'awaiting_prd_approval'
        release = detail['data']['release']
        assert release['qa']['accepted'] is True
        assert release['risk']['assessment'] == 'complete', release['risk']['missing']
        assert release['risk']['classification_risk'] == 'high' and release['risk']['analysis_level'] == 3
        question = detail['data']['application_question']
        assert question['code'] == 'destructive_change_evidence_missing'
        assert question['release_id'] == release['release_id'] and question['plan_sha256'] == release['plan_sha256']
        cluster = {'subject': 'synthetic-cluster', 'runner_role': 'cluster'}
        deploy = Claim(worker_id='fake-runner', capabilities=['deploy'])
        assert control.claim(deploy, cluster)['job'] is None
        record_human_merge(h, incident, trees)
        endpoint = f'{PREFIX}/incidents/{incident}/approve-prd'
        body = {**{key: release[key] for key in ('release_id', 'artifact_sha256', 'plan_sha256', 'risk_sha256')},
                'image': NEW_IMAGE, 'qa_receipt_id': release['qa']['receipt_id']}
        rejected = h.client.post(endpoint, json={**body, 'risk_sha256': '0' * 64}, headers=HUMAN)
        assert rejected.status_code == 409
        assert rejected.json()['code'] == 'approval_evidence_conflict'
        missing_restore = h.client.post(endpoint, json=body, headers=HUMAN)
        assert missing_restore.status_code == 409
        assert missing_restore.json()['code'] == 'destructive_change_evidence_missing'
        assert control.claim(deploy, cluster)['job'] is None
