"""실제 API/worker/SQLite에서 승격과 사람 승인 경계를 검증한다."""
import copy
import unittest
from unittest.mock import patch

from sqlalchemy import select

from app.application.storage import Job
from app.config import AppConfig
from app.environments import RELEASE_PROTOCOL
from test_core_analysis import SyntheticTransport
from test_core_support import Harness, HUMAN, MACHINE, PREFIX, NEW_IMAGE, target


class CoreReleaseTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(SyntheticTransport())
        self.addCleanup(self.h.close)
        protocol = patch.object(self.h.app.state.control, 'new_release_protocol', return_value=RELEASE_PROTOCOL)
        protocol.start()
        self.addCleanup(protocol.stop)

    def built(self, *, legacy=True):
        if legacy:
            # These tests exercise persisted v2 release behavior after the v3 cutover.
            from app.environments import RELEASE_PROTOCOL
            self.h.app.state.control.new_release_protocol = lambda: RELEASE_PROTOCOL
        incident = self.h.seed_source()
        self.h.app.state.worker.run_once()
        job = self.h.claim(['test_build'])
        patch = job['payload']['patch']
        result = {'ok': True, 'tests': {'before_failed': True, 'after_passed': True,
            'regression_executed': True, 'total': 2, 'failed': 0, 'executed_tests': [
                {'id': 'tests/test_main.py::test_run', 'file': 'tests/test_main.py', 'status': 'failed', 'phase': 'before'},
                {'id': 'tests/test_main.py::test_run', 'file': 'tests/test_main.py', 'status': 'passed', 'phase': 'after'}],
            'report_sha256': '4' * 64}, 'artifact': {'image': NEW_IMAGE,
            'source_snapshot_id': 'snapshot-one', 'diff_sha256': patch['diff_sha256'],
            'source_tree_sha256': '5' * 64, 'build_receipt_sha256': '6' * 64}, 'error': None}
        return incident, job, result

    def collect_stage(self, stage):
        job = self.h.claim(['collect'])
        self.assertIsNotNone(job)
        self.assertEqual(job['payload']['environment'], stage)
        result = self.h.collect()
        result['target'] = target(stage)
        result['evidence'][0]['environment'] = stage
        self.assertEqual(self.h.report(job, result).status_code, 200)
        return job

    def deployed(self, stage, ok=True, unknown=False):
        job = self.h.claim(['deploy'])
        self.assertIsNotNone(job)
        self.assertEqual(job['payload']['stage'], stage)
        self.assertEqual(job['payload']['artifact']['image'], NEW_IMAGE)
        targets = [dict(t, image=NEW_IMAGE, resource_version='11') for t in job['payload']['targets']]
        result = {'ok': ok, 'write_outcome': 'unknown' if unknown else 'written' if ok else 'not_written',
                  'targets': targets if ok else [], 'verification': None, 'error': None if ok else {'code': 'write_failed'}}
        self.assertEqual(self.h.report(job, result).status_code, 200)
        return job

    def verified(self, stage):
        job = self.h.claim(['verify'])
        self.assertIsNotNone(job)
        self.assertEqual(job['payload']['stage'], stage)
        result = {'ok': True, 'write_outcome': 'not_written',
                  'targets': [dict(t, image=NEW_IMAGE, resource_version='11') for t in job['payload']['targets']],
                  'verification': [{'environment': stage, 'service': 'order', 'image': NEW_IMAGE,
                                    'business': {'ok': True, 'profile_id': 'order', 'body_sha256': 'a' * 64, 'status_code': 200}}], 'error': None}
        self.assertEqual(self.h.report(job, result).status_code, 200)

    def awaiting(self):
        incident, job, result = self.built()
        self.assertEqual(self.h.report(job, result).status_code, 200)
        self.collect_stage('dev')
        self.deployed('dev')
        self.verified('dev')
        self.collect_stage('prd')
        self.assertEqual(self.h.detail(incident)['state'], 'awaiting_user_test')
        self.assertTrue(self.h.claim(['deploy']) is None)
        return incident

    def release(self, incident):
        response = self.h.client.get(PREFIX + f'/incidents/{incident}/release', headers=HUMAN)
        self.assertEqual(response.status_code, 200)
        return response.json()['release']

    def test_paused_release_waits_without_jobs_and_resumes_once(self):
        incident, build, result = self.built()
        self.assertEqual(self.h.report(build, result).status_code, 200)
        self.collect_stage('dev')
        self.deployed('dev')
        with patch('app.config.get_app_config', return_value=AppConfig(
                target_namespaces=['dev'], historical_namespaces=['stg', 'prd'])):
            self.verified('dev')
            waiting = self.h.detail(incident)['data']['release_wait']
            self.assertEqual(waiting['environments'], ['prd'])
            release_path = f'{PREFIX}/incidents/{incident}/release'
            self.assertEqual(self.h.client.get(release_path, headers=HUMAN).json()['waiting_on_environments'], ['prd'])
            with self.h.app.state.store.read() as session:
                self.assertIsNone(session.scalar(select(Job.id).where(Job.status == 'queued')))
            self.assertIsNone(self.h.claim(['collect']))
        self.collect_stage('prd')
        self.assertEqual(self.h.detail(incident)['state'], 'awaiting_user_test')
        self.assertIsNone(self.h.detail(incident)['data']['release_wait'])
        self.assertIsNone(self.h.claim(['collect']))

    def test_operator_end_discards_deferred_promotion_even_after_unpause(self):
        incident, build, result = self.built()
        self.assertEqual(self.h.report(build, result).status_code, 200)
        self.collect_stage('dev')
        self.deployed('dev')
        with patch('app.config.get_app_config', return_value=AppConfig(
                target_namespaces=['dev'], historical_namespaces=['stg', 'prd'])):
            self.verified('dev')
            self.assertEqual(self.h.detail(incident)['data']['release_wait']['environments'], ['prd'])
            url = f'{PREFIX}/incidents/{incident}/end-release'
            body = {'release_id': self.release(incident)['release_id'], 'reason': 'Keep verified dev'}
            ended = self.h.client.post(url, headers=HUMAN, json=body)
            self.assertEqual(ended.status_code, 200, ended.text)
            self.assertEqual(ended.json()['termination']['outcome'], 'finished_at_dev')
            self.assertEqual(ended.json()['termination']['cancelled_job_ids'], [])
            replay = self.h.client.post(url, headers=HUMAN, json=body)
            self.assertEqual(replay.json(), ended.json())
        self.assertIsNone(self.h.claim(['collect', 'deploy', 'verify']))
        note = self.h.client.post(f'{PREFIX}/incidents/{incident}/supplements', headers=HUMAN,
                                  json={'request_id': 'followup-1', 'note_ko': 'Recorded the end of the release'})
        self.assertEqual(note.json()['followup']['effects'], 'none')
        self.assertEqual(self.h.detail(incident)['state'], 'handoff')

    def test_paused_dev_deploy_receipt_defers_verification_until_unpause(self):
        incident, build, result = self.built()
        self.assertEqual(self.h.report(build, result).status_code, 200)
        self.collect_stage('dev')
        deploy = self.h.claim(['deploy'])
        with patch('app.config.get_app_config', return_value=AppConfig(
                target_namespaces=['prd'], historical_namespaces=['stg', 'dev'])):
            receipt = {'ok': True, 'write_outcome': 'written', 'targets': [
                dict(target, image=NEW_IMAGE, resource_version='11') for target in deploy['payload']['targets']]}
            self.assertEqual(self.h.report(deploy, receipt).status_code, 200)
            wait = self.h.detail(incident)['data']['release_wait']
            self.assertEqual((wait['kind'], wait['environments']), ('verify', ['dev']))
            with self.h.app.state.store.read() as session:
                self.assertIsNone(session.scalar(select(Job.id).where(Job.kind == 'verify')))
            self.assertIsNone(self.h.claim(['verify']))
        self.verified('dev')
        self.assertEqual(self.h.detail(incident)['state'], 'prd_targets_collecting')

    def test_end_release_refuses_claim_then_cancels_after_unclaimed_work_is_queued(self):
        incident, build, result = self.built()
        self.assertEqual(self.h.report(build, result).status_code, 200)
        job = self.h.claim(['collect'])
        url = f'{PREFIX}/incidents/{incident}/end-release'
        body = {'release_id': self.release(incident)['release_id'], 'reason': 'Stop this release'}
        denied = self.h.client.post(url, headers=MACHINE, json=body)
        self.assertEqual(denied.status_code, 403)
        refused = self.h.client.post(url, headers=HUMAN, json=body)
        self.assertEqual((refused.status_code, refused.json().get('code')), (409, 'release_job_in_progress'))
        collection = self.h.collect()
        self.assertEqual(self.h.report(job, collection).status_code, 200)
        ended = self.h.client.post(url, headers=HUMAN, json=body)
        self.assertEqual(ended.status_code, 200, ended.text)
        self.assertEqual(ended.json()['termination']['outcome'], 'abandoned')
        with self.h.app.state.store.read() as session:
            job_ids = ended.json()['termination']['cancelled_job_ids']
            self.assertEqual(len(job_ids), 1)
            self.assertEqual(session.get(Job, job_ids[0]).status, 'cancelled')
        self.assertIsNone(self.h.claim(['deploy']))

    def attest(self, incident):
        release = self.release(incident)
        body = {k: release[k] for k in ('release_id', 'artifact_sha256', 'plan_sha256')}
        body.update(image=release['artifact']['image'], passed=True, notes_ko='합성 dev 사용자 기능 시험 통과')
        response = self.h.client.post(PREFIX + f'/incidents/{incident}/user-test', headers=HUMAN, json=body)
        self.assertEqual(response.status_code, 200)
        return response.json()['user_test'], body

    def approval_body(self, incident):
        test, body = self.attest(incident)
        body.pop('passed')
        body.pop('notes_ko')
        body['user_test_id'] = test['id']
        body['restore_evidence'] = {'release_id': body['release_id'], 'plan_sha256': body['plan_sha256'],
                                    'backup_ref': 'backups/order/fixture-1',
                                    'restore_check_ko': '복원 시험에서 주문 행 수를 대조했습니다.', 'confirmed': True}
        return body

    def test_build_dev_human_test_then_exact_manifest_prd(self):
        incident = self.awaiting()
        body = self.approval_body(incident)
        url = PREFIX + f'/incidents/{incident}/approve-prd'
        response = self.h.client.post(url, headers=HUMAN, json={k: v for k, v in body.items() if k != 'restore_evidence'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'destructive_change_evidence_missing')
        self.assertIsNone(self.h.claim(['deploy']))
        response = self.h.client.post(url, headers=HUMAN, json=body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['approval']['restore_evidence'], body['restore_evidence'])
        self.assertEqual(self.h.detail(incident)['state'], 'prd_deploy_queued')
        self.deployed('prd')
        self.verified('prd')
        self.assertEqual(self.h.detail(incident)['state'], 'recovery_review')
        url = PREFIX + f'/incidents/{incident}/accountability'
        review = self.h.client.get(url, headers=HUMAN).json()
        self.assertEqual(review['status'], 'pending_operator')
        decision = {'revision': review['revision'], 'note': '원래 요청의 관측 공백을 확인했습니다.'}
        self.assertEqual(self.h.client.post(url + '/confirm', headers=HUMAN, json=decision).status_code, 200)
        self.assertEqual(self.h.client.post(url + '/confirm', headers=HUMAN, json=decision).status_code, 409)
        self.assertEqual(self.h.detail(incident)['state'], 'completed')
        self.assertTrue(self.h.claim(['deploy']) is None)

    def test_failed_dev_never_enqueues_promotion(self):
        incident, job, result = self.built()
        self.assertEqual(self.h.report(job, result).status_code, 200)
        self.collect_stage('dev')
        self.deployed('dev', False)
        self.assertEqual(self.h.detail(incident)['state'], 'failed')
        self.assertTrue(self.h.claim(['collect', 'deploy', 'verify']) is None)

    def test_test_build_requires_real_regression_receipt(self):
        for field, value in [('before_failed', False), ('executed_tests', []), ('failed', 1)]:
            incident, job, result = self.built()
            result['tests'][field] = value
            self.assertEqual(self.h.report(job, result).status_code, 200)
            self.assertEqual(self.h.detail(incident)['state'], 'handoff')
            self.assertTrue(self.h.claim(['deploy', 'collect']) is None)

    def test_expired_deploy_is_reconcile_only_not_deploy_again(self):
        incident, job, result = self.built()
        self.h.report(job, result)
        self.collect_stage('dev')
        deploy = self.h.claim(['deploy'])
        self.h.now += 31
        self.assertTrue(self.h.claim(['deploy']) is None)
        reconcile = self.h.claim(['reconcile'])
        self.assertEqual(reconcile['payload']['original_job_id'], deploy['id'])
        self.assertEqual(self.h.detail(incident)['state'], 'reconciliation_required')
        self.assertEqual(self.h.report(deploy, {'ok': True}).status_code, 409)
        self.assertTrue(self.h.claim(['deploy']) is None)

    def test_wrong_image_expired_approval_and_target_change_block_prd(self):
        incident = self.awaiting()
        body = self.approval_body(incident)
        wrong = dict(body, image='other@sha256:' + 'a' * 64)
        self.assertEqual(self.h.client.post(PREFIX + f'/incidents/{incident}/approve-prd', headers=HUMAN, json=wrong).status_code, 409)
        self.assertTrue(self.h.claim(['deploy']) is None)
        self.assertEqual(self.h.client.post(PREFIX + f'/incidents/{incident}/approve-prd', headers=HUMAN, json=body).status_code, 200)
        self.h.now += self.h.settings.approval_seconds + 1
        self.assertTrue(self.h.claim(['deploy']) is None)
        self.assertEqual(self.h.detail(incident)['state'], 'handoff')

    def test_rebuild_invalidates_user_test_and_approval(self):
        incident = self.awaiting()
        body = self.approval_body(incident)
        self.assertEqual(self.h.client.post(PREFIX + f'/incidents/{incident}/approve-prd', headers=HUMAN, json=body).status_code, 200)
        self.h.app.state.control.invalidate_release(incident, 'artifact_rebuilt')
        self.assertTrue(self.h.claim(['deploy']) is None)
        release = self.release(incident)
        self.assertFalse(release['valid'])
        self.assertTrue(release['user_test']['invalidated'])
        self.assertTrue(release['approval']['invalidated'])


if __name__ == '__main__':
    unittest.main()
