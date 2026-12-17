"""One canonical root through the real split queue/release pipeline; all transports synthetic."""
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from sqlalchemy import BigInteger, Integer, JSON, MetaData, create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import sessionmaker

from app.application.merge_policy import GitHubMergeObserver
from app.application.safety import sha
from app.models import (Incident as CoreIncident, CodeActionLink, Evidence, AgentRun, Action,
                        IncidentEvent, OperatorCommand, RemediationPlan, RunEvent, WorkflowRun, AuditLog, Setting)
from app.change_models import ChangeRequest
from app.unified import UnifiedService, effective_status_expr
from test_core_analysis import SyntheticTransport
from test_core_support import Harness, NEW_IMAGE, PREFIX, target

SOURCE = {'Authorization': 'Bearer synthetic-code-runner'}
CLUSTER = {'Authorization': 'Bearer synthetic-deploy-runner'}
TESTER = {'Authorization': 'Bearer synthetic-human-tester'}
APPROVER = {'Authorization': 'Bearer synthetic-human-approver'}


class UnifiedReleaseFlowTests(unittest.TestCase):
    def test_one_root_positive_dev_test_merge_prd_flow_preserves_native_history(self):
        self.run_release_flow()

    def test_end_release_waiting_on_paused_prd_releases_core_ownership(self):
        self.run_release_flow(end_while_paused=True)

    def test_both_end_release_routes_return_recheckable_status_under_mutex(self):
        from dataclasses import replace
        import time
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app import application_io, local_operator
        from app.application.storage import Incident
        from app.unified_api import unified_router
        from test_core_support import HUMAN
        from test_loopback_operator import credentials, signed

        h = Harness()
        self.addCleanup(h.close)
        coordinator = self.core_coordinator(h)
        self.seed_verified_core_incident(coordinator.sessions)
        child = coordinator.continue_incident(1, {'subject': 'test', 'kind': 'human'})['application_id']
        with h.app.state.store.transaction() as s:
            coordinator.control.data(s.get(Incident, child), 'release', {'release_id': 'rel', 'valid': True})
        read, write = credentials(h.path)
        h.app.state.settings = replace(h.settings, local_read_key_file=str(read), local_operator_key_file=str(write))
        api = FastAPI()
        api.include_router(unified_router({'unified': coordinator}))
        api.mount('/application-history', h.app)
        root = '/api/incidents/1/code-action/end-release'
        native = f'/application-history{PREFIX}/incidents/{child}/end-release'
        headers = signed('POST', root, local_operator.new_token(b'w' * 64), 'liveprobe.localhost')
        body = {'release_id': 'rel', 'reason': 'End the release'}
        with TestClient(api, base_url='http://liveprobe.localhost') as client, patch.dict(
                'os.environ', {'LIVEPROBE_LOCAL_OPERATOR_KEY_FILE': str(write), 'LIVEPROBE_LOCAL_READ_KEY_FILE': str(read)}):
            with h.app.state.store.transaction(), patch.object(application_io, 'SECONDS', .25):
                for path, auth in ((native, HUMAN), (root, headers)):
                    start = time.monotonic()
                    response = client.post(path, headers=auth, json=body)
                    self.assertLess(time.monotonic() - start, 1)
                    self.assertEqual(response.status_code, 503, response.text)
                    detail = response.json().get('detail', response.json())
                    self.assertEqual(detail, {'code': 'release_end_unconfirmed', 'recheck': True, 'release_id': 'rel'})
                with application_io._lock:
                    pending = list(application_io._active.values())
            for future in pending:
                future.exception(timeout=3)
            replay = client.post(native, headers=HUMAN, json=body)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()['termination']['outcome'], 'abandoned')
            self.assertEqual(sum(e['kind'] == 'release_ended' for e in coordinator.control.events(child)), 1)

    def core_coordinator(self, h):
        # Separate disposable core DB. Clone only the schema types unsupported by SQLite;
        # ORM models/queries/transactions and UnifiedService remain the production ones.
        core_engine = create_engine('sqlite:///' + str(h.path / 'core-only-tests.db'))
        self.addCleanup(core_engine.dispose)
        metadata = MetaData()
        for model in (CoreIncident, CodeActionLink, Evidence, AgentRun, Action, IncidentEvent, OperatorCommand,
                      RunEvent, WorkflowRun, AuditLog, ChangeRequest, RemediationPlan, Setting):
            table = model.__table__.to_metadata(metadata)
            for column in table.columns:
                if isinstance(column.type, JSONB):
                    column.type = JSON()
                if column.primary_key and isinstance(column.type, BigInteger):
                    column.type = Integer()
        metadata.create_all(core_engine)
        sessions = sessionmaker(core_engine, expire_on_commit=False)
        @contextmanager
        def core_session():
            with sessions() as session:
                try:
                    yield session
                    session.commit()
                except Exception:
                    session.rollback()
                    raise
        return UnifiedService(h.app, 'synthetic-release-installation', session_factory=core_session)

    def seed_verified_core_incident(self, core_session):
        refs = [{'file': 'src/main.py', 'line': 2, 'symbol': 'run'}]
        remediation = {'kind': 'code_fix', 'why': 'verified synthetic code exception', 'code_refs': refs, 'repro': None}
        with core_session() as session:
            session.add(CoreIncident(id=1, fingerprint='synthetic/root', namespace='dev', workload='order',
                status='handed_off', severity_level='COMPLEX', title='원본 K8s 장애',
                handoff={'workflow_status': 'verified', 'remediation': {**remediation, 'source': 'llm'}}))
            session.flush()
            session.add(Evidence(id=1, incident_id=1, source='code_refs', payload={'frames': refs}))
            session.add(AgentRun(id=1, incident_id=1, role='group_verifier', provider='synthetic', model='synthetic',
                                 status='succeeded', output={'verdict': 'supported', 'remediation': remediation}))

    def install_runner_identities(self, h):
        Path(h.settings.machine_identity_file).write_text(json.dumps({'principals': [
            {'subject': 'code-account', 'token': 'synthetic-code-runner', 'scopes': ['runner', 'runner:source']},
            {'subject': 'deploy-account', 'token': 'synthetic-deploy-runner', 'scopes': ['runner', 'runner:cluster']}]}))

    def test_quiet_linked_analysis_uses_frozen_redacted_core_evidence_across_dispatch_retry(self):
        from app.evidence import Bundle

        ref = 'core:E7_error_logs'
        quote = 'Order parser rejected the request'

        class FrozenEvidenceTransport(SyntheticTransport):
            def complete(self, *args, **kwargs):
                result = super().complete(*args, **kwargs)
                if 'citations' in result.data:
                    result.data['citations'] = [{'ref': ref, 'quote': quote}]
                if kwargs['role'] == 'analyst':
                    result.data['read_files'] = [{'path': 'src/main.py', 'start_line': 1, 'end_line': 2}]
                    if 'source:src/main.py:1-2' in kwargs['prompt']:
                        result.data.pop('read_files')
                return result

        provider = FrozenEvidenceTransport()
        h = Harness(provider)
        self.addCleanup(h.close)
        self.install_runner_identities(h)
        coordinator = self.core_coordinator(h)
        self.seed_verified_core_incident(coordinator.sessions)
        synthetic_secret = 'ghp_' + 'z' * 32
        frozen = Bundle('dev', 'order', logs=[f'{quote} {synthetic_secret} ' + 'detail ' * 500 + 'outside the cap'])
        with coordinator.sessions() as session:
            session.add(WorkflowRun(incident_id=1, phase='handed_off', status='succeeded', snapshot={
                'collection': {'namespace': 'dev', 'workload': 'order', 'logs': ['planner observation']},
                'observations': [{'phase': 'pre_group', 'collection': vars(frozen)}]}))

        actor = {'subject': 'operator', 'kind': 'human'}
        with patch.object(h.app.state.control, 'create_linked', side_effect=RuntimeError('dispatch unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'dispatch unavailable'):
                coordinator.continue_incident(1, actor)
        with coordinator.sessions() as session:
            session.add(WorkflowRun(incident_id=1, phase='handed_off', status='succeeded', snapshot={
                'collection': {'namespace': 'dev', 'workload': 'order', 'logs': ['later Core evidence']}}))
        child = coordinator.continue_incident(1, actor)['application_id']
        self.assertEqual(coordinator.continue_incident(1, actor)['application_id'], child)

        def report(auth, kind, result):
            job = h.client.post(PREFIX + '/runner/claim', headers=auth,
                json={'worker_id': 'synthetic-runner', 'capabilities': [kind]}).json()['job']
            self.assertEqual(job['incident_id'], child)
            response = h.client.post(f"{PREFIX}/runner/jobs/{job['id']}/result", headers=auth,
                json={'lease_token': job['lease_token'], 'fencing_token': job['fencing_token'], 'result': result})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()['state']

        quiet = dict(h.collect(), logs=[], evidence=[], core_evidence={ref: 'runner supplied evidence'})
        self.assertEqual(report(CLUSTER, 'collect', quiet), 'source_pinning')
        self.assertEqual(report(SOURCE, 'source', h.source()), 'analysis_queued')
        self.assertTrue(h.app.state.worker.run_once())
        saved = h.app.state.control.detail(child)
        self.assertEqual(saved['state'], 'test_build_queued')
        self.assertEqual(len(saved['data']['core_evidence'][ref]), 2000)
        prompt = provider.calls[0]['prompt']
        self.assertIn(ref, prompt)
        self.assertIn(quote, prompt)
        for excluded in (synthetic_secret, 'outside the cap', 'later Core evidence',
                         'planner observation', 'runner supplied evidence'):
            self.assertNotIn(excluded, prompt)

    def run_release_flow(self, *, end_while_paused=False):
        h = Harness(SyntheticTransport(level=2), repositories_file='synthetic-policy-no-network')
        self.addCleanup(h.close)
        # Keep the historical linked v2 manual-proof path under test.
        from app.environments import RELEASE_PROTOCOL
        h.app.state.control.new_release_protocol = lambda: RELEASE_PROTOCOL
        self.install_runner_identities(h)
        Path(h.settings.identity_file).write_text(json.dumps({'principals': [
            {'subject': 'tester-person', 'token': 'synthetic-human-tester', 'scopes': ['incident:read', 'incident:create', 'tester']},
            {'subject': 'approver-person', 'token': 'synthetic-human-approver', 'scopes': ['incident:read', 'prd-approver']}]}))
        coordinator = self.core_coordinator(h)
        core_session = coordinator.sessions
        self.seed_verified_core_incident(core_session)
        with core_session() as session:
            native_handoff = copy.deepcopy(session.get(CoreIncident, 1).handoff)
            native_evidence = copy.deepcopy(session.get(Evidence, 1).payload)
        summary = coordinator.continue_incident(1, {'subject': 'operator', 'kind': 'human'})
        child = summary['application_id']
        root_action = summary['action_id']
        c = h.app.state.control

        def observe(state, status):
            self.assertEqual(c.detail(child)['state'], state)
            coordinator.sync_one(1)
            summary = coordinator.summary(1)
            self.assertEqual(summary['incident_id'], 1)
            self.assertEqual(summary['application_id'], child)
            self.assertEqual(summary['action_id'], root_action)
            with core_session() as session:
                self.assertEqual(session.scalar(select(effective_status_expr()).where(CoreIncident.id == 1)), status)
                self.assertEqual(session.get(CoreIncident, 1).handoff, native_handoff)
                self.assertEqual(session.get(CoreIncident, 1).status, 'handed_off')
                self.assertEqual(session.get(Evidence, 1).payload, native_evidence)
                self.assertEqual(session.scalar(select(func.count()).select_from(CodeActionLink)), 1)

        def claim(auth, kind):
            response = h.client.post(PREFIX + '/runner/claim', headers=auth,
                                    json={'worker_id': 'untrusted-shared-worker-label', 'capabilities': [kind]})
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()['job']
            self.assertIsNotNone(job)
            self.assertEqual(job['incident_id'], child)
            self.assertEqual(job['kind'], kind)
            return job

        def report(auth, job, result):
            response = h.client.post(PREFIX + '/runner/jobs/' + job['id'] + '/result', headers=auth,
                json={'lease_token': job['lease_token'], 'fencing_token': job['fencing_token'], 'result': result})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['incident_id'], child)
            return response.json()

        def collect_stage(stage):
            job = claim(CLUSTER, 'collect')
            self.assertEqual(job['payload']['environment'], stage)
            collection = h.collect()
            collection['target'] = target(stage)
            for row in collection['logs'] + collection['evidence']:
                row['environment'] = stage
            report(CLUSTER, job, collection)

        def deploy(stage):
            job = claim(CLUSTER, 'deploy')
            self.assertEqual(job['payload']['stage'], stage)
            self.assertEqual(job['payload']['artifact']['image'], NEW_IMAGE)
            report(CLUSTER, job, {'ok': True, 'write_outcome': 'written',
                'targets': [dict(t, image=NEW_IMAGE, resource_version='11') for t in job['payload']['targets']], 'error': None})

        def verify(stage):
            job = claim(CLUSTER, 'verify')
            report(CLUSTER, job, {'ok': True, 'write_outcome': 'not_written',
                'targets': [dict(t, image=NEW_IMAGE, resource_version='11') for t in job['payload']['targets']],
                'verification': [{'environment': stage, 'service': 'order', 'image': NEW_IMAGE,
                                  'business': {'ok': True, 'profile_id': 'order', 'body_sha256': 'a' * 64, 'status_code': 200}}],
                'error': None})

        observe('collecting', 'analyzing')
        report(CLUSTER, claim(CLUSTER, 'collect'), h.collect())
        observe('source_pinning', 'analyzing')
        report(SOURCE, claim(SOURCE, 'source'), h.source())
        self.assertTrue(h.app.state.worker.run_once())  # synthetic provider, production coordinator
        observe('test_build_queued', 'analyzing')
        build = claim(SOURCE, 'test_build')
        report(SOURCE, build, {'ok': True, 'tests': {
            'before_failed': True, 'after_passed': True, 'regression_executed': True, 'total': 2, 'failed': 0,
            'executed_tests': [
                {'id': 'tests/test_main.py::test_run', 'file': 'tests/test_main.py', 'status': 'failed', 'phase': 'before'},
                {'id': 'tests/test_main.py::test_run', 'file': 'tests/test_main.py', 'status': 'passed', 'phase': 'after'}],
            'report_sha256': '4' * 64}, 'artifact': {'image': NEW_IMAGE, 'source_snapshot_id': 'snapshot-one',
            'diff_sha256': build['payload']['patch']['diff_sha256'], 'source_tree_sha256': '5' * 64,
            'build_receipt_sha256': '6' * 64}, 'error': None})
        observe('dev_targets_collecting', 'analyzing')
        collect_stage('dev')
        deploy('dev')
        verify('dev')
        if end_while_paused:
            self.end_paused_release(h, coordinator, core_session, child)
            return
        collect_stage('prd')
        observe('awaiting_user_test', 'action_pending')
        release = c.release_get(child)['release']
        fingerprints = {key: release[key] for key in ('release_id', 'artifact_sha256', 'plan_sha256')}
        fingerprints['image'] = release['artifact']['image']
        premature = h.client.post(PREFIX + '/incidents/' + child + '/approve-prd', headers=APPROVER,
                                 json={**fingerprints, 'user_test_id': 'not-tested'})
        self.assertEqual(premature.status_code, 409)
        test = h.client.post(PREFIX + '/incidents/' + child + '/user-test', headers=TESTER,
                            json={**fingerprints, 'passed': True, 'notes_ko': '합성 dev 시험 결과'})
        self.assertEqual(test.status_code, 200, test.text)
        self.assertEqual(test.json()['user_test']['subject'], 'tester-person')
        observe('awaiting_prd_approval', 'action_pending')
        approval = {**fingerprints, 'user_test_id': test.json()['user_test']['id']}
        approval['restore_evidence'] = {'release_id': release['release_id'], 'plan_sha256': release['plan_sha256'],
                                        'backup_ref': 'backups/order/linked-fixture',
                                        'restore_check_ko': '복원 시험에서 주문 행 수를 대조했습니다.', 'confirmed': True}
        self.assertEqual(h.client.post(PREFIX + '/incidents/' + child + '/approve-prd',
                                      headers=TESTER, json=approval).status_code, 403)
        self.assertEqual(h.client.post(PREFIX + '/incidents/' + child + '/approve-prd',
                                      headers=SOURCE, json=approval).status_code, 403)
        self.assertEqual(h.client.post(PREFIX + '/incidents/' + child + '/approve-prd',
                                      headers=APPROVER, json=approval).status_code, 409)
        calls = []
        def merged(observer, **kwargs):
            calls.append(kwargs)
            return {'repository': 'owner/source', 'pr_number': 3, 'url': 'https://github.com/owner/source/pull/3',
                    'merge_commit': 'a' * 40, 'merged_by': 'human-reviewer',
                    'source_tree_sha256': release['artifact']['source_tree_sha256'], 'human_merge_observed': True}
        with patch.object(GitHubMergeObserver, 'observe', merged):
            checked = h.client.post(PREFIX + '/incidents/' + child + '/review-merge', headers=APPROVER,
                                    json={**fingerprints, 'pr_number': 3})
            self.assertEqual(checked.status_code, 200, checked.text)
            approved = h.client.post(PREFIX + '/incidents/' + child + '/approve-prd', headers=APPROVER, json=approval)
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json()['approval']['subject'], 'approver-person')
            observe('prd_deploy_queued', 'analyzing')
            deploy('prd')
            verify('prd')
        self.assertGreaterEqual(len(calls), 4)  # review, approve, queue, claim, report rechecks
        observe('recovery_review', 'recovery_review')
        review_url = PREFIX + '/incidents/' + child + '/accountability'
        review = h.client.get(review_url, headers=TESTER).json()
        self.assertEqual(review['status'], 'pending_operator')
        self.assertEqual(h.client.post(review_url + '/confirm', headers=TESTER,
            json={'revision': review['revision']}).status_code, 200)
        observe('completed', 'resolved')
        self.assertFalse(coordinator.summary(1)['blocks_cluster'])
        with c.store.read() as session:
            from app.application.storage import Job
            self.assertEqual({job.worker_id for job in session.scalars(select(Job))}, {
                'subject:' + sha('code-account'),
                'subject:' + sha('deploy-account')})
        self.assertEqual(c.detail(child)['data']['unified_origin']['incident_id'], 1)

    def end_paused_release(self, h, coordinator, core_session, child):
        from dataclasses import replace
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app import local_operator
        from app.application.settings import ApplicationSettings
        from app.application.storage import Job
        from app.config import AppConfig
        from app.evalguard import _target_busy
        from app.main import close_incident
        from app.unified_api import unified_router
        from test_loopback_operator import credentials, signed

        control = h.app.state.control
        release = control.release_get(child)['release']
        read, write = credentials(h.path)
        h.app.state.settings = replace(h.settings, local_read_key_file=str(read), local_operator_key_file=str(write))
        api = FastAPI()
        api.include_router(unified_router({'unified': coordinator}))
        api.post('/api/incidents/{iid}/close')(close_incident)
        token = local_operator.new_token(b'w' * 64)
        end_path, close_path = '/api/incidents/1/code-action/end-release', '/api/incidents/1/close'
        body = {'release_id': release['release_id'], 'reason': 'PRD promotion paused for the window'}
        closing = {'reason': 'Dev remediation verified', 'confirm': True}
        config = AppConfig(target_namespaces=['dev'], historical_namespaces=['stg', 'prd'])
        with TestClient(api, base_url='http://liveprobe.localhost') as client, \
                patch('app.config.get_app_config', return_value=config), patch('app.db.session', core_session), \
                patch('app.unified._SERVICE', coordinator), patch.object(ApplicationSettings, 'from_env', return_value=h.settings), \
                patch.dict('os.environ', {'LIVEPROBE_LOCAL_OPERATOR_KEY_FILE': str(write),
                                          'LIVEPROBE_LOCAL_READ_KEY_FILE': str(read)}):
            close_headers = signed('POST', close_path, token, 'liveprobe.localhost')
            end_headers = signed('POST', end_path, token, 'liveprobe.localhost')
            blocked = client.post(close_path, headers=close_headers, json=closing)
            self.assertEqual((blocked.status_code, blocked.json()['detail']['code']), (409, 'code_action_owns_target'))
            with core_session() as session:
                self.assertTrue(_target_busy(session, 'dev', 'order'))
            self.assertEqual(client.post(end_path, headers={**end_headers, local_operator.CSRF: 'wrong'},
                                         json=body).status_code, 403)
            self.assertIsNone(h.client.post(PREFIX + '/runner/claim', headers=CLUSTER,
                json={'worker_id': 'worker', 'capabilities': ['collect']}).json()['job'])
            with ThreadPoolExecutor(max_workers=1) as pool:
                observed, finished = threading.Event(), threading.Event()
                from contextvars import ContextVar
                stale_poll = ContextVar('stale_poll', default=False)
                read_application = coordinator.linked_document

                def delayed_poll(iid):
                    document = read_application(iid)
                    if stale_poll.get():
                        observed.set()
                        self.assertTrue(finished.wait(5))
                    return document

                def poll():
                    stale_poll.set(True)
                    coordinator.sync_one(1)

                with patch.object(coordinator, 'linked_document', delayed_poll):
                    pending = pool.submit(poll)
                    try:
                        self.assertTrue(observed.wait(5))
                        ended = client.post(end_path, headers=end_headers, json=body)
                    finally:
                        finished.set()
                    pending.result(timeout=5)
            self.assertEqual(ended.status_code, 200, ended.text)
            termination = ended.json()['termination']
            self.assertEqual(termination['outcome'], 'finished_at_dev')
            self.assertEqual(termination['reason'], body['reason'])
            self.assertEqual(termination['subject'], local_operator.SUBJECT)
            with control.store.read() as session:
                jobs = list(session.scalars(select(Job).where(Job.incident_id == child, Job.status != 'completed')))
                self.assertEqual([(job.status, job.payload['environment'], job.fence) for job in jobs], [('cancelled', 'prd', 0)])
                self.assertEqual(termination['cancelled_job_ids'], [jobs[0].id])
            events = [event['data'] for event in control.events(child) if event['kind'] == 'release_ended']
            self.assertEqual(events, [{'release_id': release['release_id'], **termination}])
            self.assertEqual(control.release_get(child)['release']['stage_results'], release['stage_results'])
            self.assertFalse(coordinator.blocks_target(child))
            with core_session() as session:
                link = session.scalar(select(CodeActionLink))
                self.assertEqual((link.application_state, link.projected_status, link.observation),
                                 ('handoff', 'handed_off', 'observed'))
                self.assertFalse(_target_busy(session, 'dev', 'order'))
            closed = client.post(close_path, headers=close_headers, json=closing)
            self.assertEqual(closed.status_code, 200, closed.text)
            self.assertFalse(closed.json()['cluster_changed'])


if __name__ == '__main__':
    unittest.main()
