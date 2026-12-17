"""불변 산출물 승격과 사람 시험/승인. runner는 승인 레코드를 만들 수 없다."""
import copy
from datetime import datetime, timezone
import re
import uuid
from sqlalchemy import select
from ..environments import ACTIVE_RELEASE_PROTOCOLS, QA_RELEASE_PROTOCOL, RELEASE_PROTOCOL, release_protocol
from .catalog import EVALUATION_SYSTEMS, container_name
from .contracts import Target
from .safety import fail, scrub, sha, test_file
from .source_proof import same_manifest
from .storage import Incident, Job
from .visibility import TERMINAL_STATES
from .result_evidence import error_code, post_patch_failures, report_test_file, tests_evidence, target_rows, verification_rows, OUTCOMES
from .qa_release import QAReleaseControl, prd_restore_evidence
from .pr_release import PRReleaseControl

HEX = re.compile(r'^[a-f0-9]{64}$')
IMAGE = re.compile(r'^\S+@sha256:[a-f0-9]{64}$')


def identifier():
    return uuid.uuid4().hex


class ReleaseControl(PRReleaseControl, QAReleaseControl):
    def release_fingerprint(self, release):
        fields = {'release_id': release['release_id'], 'artifact_sha256': release['artifact_sha256'],
                    'targets': release['targets'], 'affected_services': release['affected_services']}
        if 'protocol' in release:
            fields['protocol'] = release['protocol']
        if release.get('risk_sha256') is not None:
            # v3: the approved prd plan includes the exact risk picture the operator reviewed.
            fields['risk_sha256'] = release['risk_sha256']
        return sha(fields)

    def new_release_protocol(self):
        return QA_RELEASE_PROTOCOL

    def release_get(self, incident_id):
        detail = self.detail(incident_id)
        release = detail['data'].get('release')
        direct_prd_approval = (detail['state'] == 'awaiting_prd_approval' and release is not None
                               and not self.prd_gate_required(detail)
                               and not self.environment_paused('prd'))
        return {'incident_id': incident_id, 'state': detail['state'], 'release': release,
                'direct_prd_approval_available': direct_prd_approval,
                'waiting_on_environments': (detail['data'].get('release_wait') or {}).get('environments', []),
                'test_build': detail['data'].get('test_build')}

    def end_release(self, incident_id, body, actor):
        from ..unified import unknown_write

        self.require_store()
        reason = body.reason.strip()
        if not reason:
            fail(422, 'release_end_reason_required')
        with self.store.transaction() as session:
            incident = self.get(session, incident_id)
            release = copy.deepcopy(incident.document['data'].get('release') or {})
            if release.get('release_id') != body.release_id:
                fail(409, 'release_fingerprint_conflict')
            response = {'incident_id': incident_id, 'release_id': body.release_id, 'state': 'handoff'}
            if release.get('termination'):
                return {**response, 'termination': release['termination']}
            if incident.state in TERMINAL_STATES:
                fail(409, 'release_already_terminal')
            jobs = list(session.scalars(select(Job).where(Job.incident_id == incident_id,
                Job.status.in_(['queued', 'leased', 'running', 'claimed', 'reconciliation_required']))
                .order_by(Job.created_at, Job.id)))
            if any(job.status in ('leased', 'running', 'claimed') or
                   (job.status == 'queued' and job.lease_hash is not None) for job in jobs):
                fail(409, 'release_job_in_progress', '실행기가 진행 중인 작업을 완료한 뒤 릴리스를 종료할 수 있습니다.')
            if (incident.state == 'reconciliation_required' or unknown_write(incident.document) or
                    any(job.status == 'reconciliation_required' or job.kind == 'reconcile' for job in jobs)):
                fail(409, 'release_write_outcome_unresolved', '실제 변경 결과를 확인한 뒤 릴리스를 종료할 수 있습니다.')
            if incident.state == 'dev_infra_pending' and release.get('infra_gate') == 'verified':
                fail(409, 'release_infra_decision_in_progress', 'dev 인프라 조치 확인이 끝난 뒤 릴리스를 종료할 수 있습니다.')
            for job in jobs:
                self.cancel_job(session, job)
                job.lease_hash = job.lease_until = None
                self.event(session, incident, 'job_cancelled', {'job_id': job.id, 'reason': 'operator_ended_release'})
            results = release.get('stage_results') or {}
            verified = next((stage for stage in ('prd', 'dev') if (results.get(stage) or {}).get('verified') is True), None)
            termination = scrub({'outcome': f'finished_at_{verified}' if verified else 'abandoned',
                                 'verified_stage': verified, 'prior_state': incident.state,
                                 'reason': reason, 'subject': actor['subject'], 'ended_at': self.clock(),
                                 'cancelled_job_ids': [job.id for job in jobs]})
            release.update(valid=False, invalidation_reason='operator_ended_release', termination=termination)
            for key in ('user_test', 'approval'):
                if release.get(key):
                    release[key]['invalidated'] = True
            self.data(incident, 'release', release)
            self.transition(session, incident, 'handoff', {'code': 'operator_ended_release', 'verified_stage': verified})
            self.event(session, incident, 'release_ended', {'release_id': body.release_id, **termination})
            self.apply_pending_supplements(session, incident)
            return {**response, 'termination': termination}

    def defer_release_work(self, session, incident, stage, kind, **binding):
        environments = sorted(env for env in {incident.document['environment'], stage} if self.environment_paused(env))
        if not environments:
            return False
        release_id = incident.document['data']['release']['release_id']
        self.data(incident, 'release_wait', {'release_id': release_id, 'environments': environments,
                                            'stage': stage, 'kind': kind, **binding})
        self.event(session, incident, 'release_waiting_on_paused_environment',
                   {'release_id': release_id, 'environments': environments, 'kind': kind})
        return True

    def resume_release_jobs(self, session):
        # The same store lock covers resumption, job claim and operator termination.
        waiting = select(Incident).where(Incident.document['data']['release_wait']['release_id'].as_string().is_not(None))
        for incident in session.scalars(waiting):
            data = incident.document['data']
            wait, release = data['release_wait'], data.get('release') or {}
            if release.get('valid') is not True or wait['release_id'] != release.get('release_id'):
                self.data(incident, 'release_wait', None)
                continue
            kind, stage = wait['kind'], wait['stage']
            if any(self.environment_paused(env) for env in (incident.document['environment'], stage)):
                continue
            self.data(incident, 'release_wait', None)
            self.event(session, incident, 'release_resumed', {'release_id': release['release_id'], 'kind': kind})
            if kind == 'deploy':
                if wait.get('approval_id') == (release.get('approval') or {}).get('id'):
                    # Scheduling already observed the gate. The runner claim observes it again before granting a lease.
                    self.queue_deploy(session, incident, stage, observed=True)
            elif kind == 'collect':
                self.collect_release_targets(session, incident, stage)
            elif kind == 'verify':
                deploy = session.get(Job, wait['deploy_job_id'])
                if deploy is None:
                    self.stop(session, incident, 'verification_deployment_unavailable')
                else:
                    self.queue_verification(session, incident, deploy)
            elif kind == 'qa':
                self.queue_qa(session, incident)
            elif kind == 'recovery':
                self.queue_recovery(session, incident)

    def _invalidate(self, session, incident, reason):
        release = copy.deepcopy(incident.document['data'].get('release'))
        if release:
            release['valid'] = False
            release['invalidation_reason'] = reason
            for key in ('user_test', 'approval'):
                if release.get(key):
                    release[key]['invalidated'] = True
            self.data(incident, 'release', release)
        for job in session.scalars(select(Job).where(Job.incident_id == incident.id, Job.status.in_(['queued', 'leased']))):
            evaluation = incident.document['data'].get('evaluation_origin')
            if job.status == 'leased' and (job.kind == 'deploy' or evaluation and job.kind == 'verify'):
                # 이미 외부 쓰기 중이면 취소를 성공으로 가장하지 않는다.
                job.status = 'reconciliation_required'
                self.enqueue(session, incident, 'reconcile', {'original_job_id': job.id, 'original_kind': job.kind,
                    'original_payload': job.payload, 'idempotency_key': job.idempotency_key})
            elif job.kind != 'reconcile':
                self.cancel_job(session, job)
        self.stop(session, incident, reason)

    def invalidate_release(self, incident_id, reason):
        self.require_store()
        allowed = {'artifact_rebuilt', 'targets_changed', 'plan_changed', 'source_changed'}
        if reason not in allowed:
            fail(422, 'invalidation_reason_invalid')
        with self.store.transaction() as session:
            incident = self.get(session, incident_id)
            self._invalidate(session, incident, reason)

    @staticmethod
    def test_rows(executed, added):
        if not isinstance(executed, list) or not executed:
            return None
        rows, observed = [], {}
        for row in executed:
            if isinstance(row, str):
                # Legacy names can be normalized, but carry no pass/fail proof.
                rows.append({'id': row, 'file': test_file(row) or row, 'status': None, 'phase': None})
                continue
            if not isinstance(row, dict):
                return None
            test_id, file = row.get('id'), row.get('file')
            status, phase = row.get('status'), row.get('phase')
            if (not isinstance(test_id, str) or not isinstance(file, str) or report_test_file(test_id) != file or
                status not in ('passed', 'failed', 'skipped', 'error') or phase not in ('before', 'after')):
                return None
            if (test_id, phase) in observed:
                if observed[test_id, phase] != status:
                    return None
                continue  # identical aggregate rows across registered runtime modes
            observed[test_id, phase] = status
            if phase == 'after' and status in ('failed', 'error'):
                return None
            rows.append({'id': test_id, 'file': file, 'status': status, 'phase': phase})
        if not added or any(test_file(test_id) is None or
            observed.get((test_id, 'before')) not in ('failed', 'error') or
            observed.get((test_id, 'after')) != 'passed' for test_id in added):
            return None
        return rows

    def test_build_result(self, session, incident, job, result):
        source = incident.document['data']['source_snapshot']
        reference = bool(incident.document['data'].get('evaluation_remedy'))
        patch = job.payload['patch'] if reference else incident.document['data']['patch']
        tests, artifact = result.get('tests'), result.get('artifact')
        record = {'job_id': job.id, 'ok': result.get('ok') if type(result.get('ok')) is bool else None,
                  'accepted': False, 'rejection_code': 'test_build_evidence_invalid',
                  'error_code': error_code(result.get('error')), 'tests': tests_evidence(tests)}
        self.data(incident, 'test_build', record)
        revisions = incident.document['data'].get('patch_revisions', [])
        failure_code = record['error_code']
        failed_tests = []
        if failure_code == 'after_not_passed' and artifact is None and not revisions:
            failed_tests = post_patch_failures(record['tests'], patch['tests_added'])
        # Revisions concern a local patch only. No deployment or unknown external write is replayed.
        repairable = {'regression_not_failed', 'regression_not_passed', 'before_not_reproduced',
                      'after_tests_failed', 'patch_context_mismatch', 'hunk_count_mismatch',
                      'added_test_method_required', 'added_regression_required', 'hunk_offset',
                      'missing_hunk', 'invalid_hunk', 'source_test_report_missing', 'java_test_compile_failed',
                      # Closing-86: a stray line inside a hunk or before the first file header is a format slip of
                      # the same kind as invalid_hunk.
                      'invalid_hunk_line', 'patch_header_required'}
        if (result.get('ok') is False and result.get('write_outcome') == 'not_written'
            and record['error_code'] in ('lease_lost', 'runner_execution_failed') and
            not incident.document['data'].get('isolated_build_retry')):
            self.data(incident, 'isolated_build_retry', {'prior_job_id':job.id, 'code':record['error_code']})
            self.enqueue(session, incident, 'test_build', copy.deepcopy(job.payload))
            self.transition(session, incident, 'test_build_queued', {'reason':'isolated_build_retry'})
            return
        if (not reference and result.get('ok') is False and result.get('write_outcome') == 'not_written' and not revisions
                and (failure_code in repairable or failed_tests)):
            revision = {'job_id': job.id, 'reason': failure_code, 'diff_sha256': patch['diff_sha256']}
            if failed_tests:
                revision['failed_tests'] = failed_tests
            self.data(incident, 'patch_revisions', [revision])
            self.transition(session, incident, 'analysis_queued', {'reason': 'patch_revision_requested'})
            return
        if not isinstance(tests, dict) or not isinstance(artifact, dict):
            return self.stop(session, incident, 'test_build_evidence_invalid')
        required = ('image', 'source_snapshot_id', 'diff_sha256', 'source_tree_sha256', 'build_receipt_sha256')
        executed = self.test_rows(tests.get('executed_tests'), patch['tests_added'])
        required_after = {row['id'] for row in revisions[-1].get('failed_tests', [])} if revisions else set()
        passed_after = {row['id'] for row in executed if row['phase'] == 'after' and row['status'] == 'passed'} if required_after and executed else set()
        if (result.get('ok') is not True or tests.get('before_failed') is not True or
            tests.get('after_passed') is not True or tests.get('regression_executed') is not True or
            type(tests.get('total')) is not int or tests['total'] < 1 or
            type(tests.get('failed')) is not int or tests['failed'] != 0 or
            executed is None or not required_after.issubset(passed_after) or
            not HEX.fullmatch(str(tests.get('report_sha256', ''))) or
            any(not artifact.get(k) for k in required) or not IMAGE.fullmatch(str(artifact.get('image', ''))) or
            artifact.get('source_snapshot_id') != source['id'] or artifact.get('diff_sha256') != patch['diff_sha256'] or
            not HEX.fullmatch(str(artifact.get('source_tree_sha256', ''))) or
            not HEX.fullmatch(str(artifact.get('build_receipt_sha256', '')))):
            return self.stop(session, incident, 'test_build_evidence_invalid')
        if incident.document['data'].get('release'):
            return self._invalidate(session, incident, 'artifact_rebuilt')
        record.update(accepted=True, rejection_code=None)
        record['tests']['executed_tests'] = executed
        self.data(incident, 'test_build', record)
        tests = record['tests']
        artifact = {k: artifact[k] for k in required}
        release = {'protocol': self.new_release_protocol(), 'release_id': identifier(), 'artifact': artifact, 'artifact_sha256': sha(artifact),
            'affected_services': source['affected_services'], 'targets': {}, 'plan_sha256': None,
            'valid': True, 'user_test': None, 'approval': None, 'stage_results': {},
            'summary_ko': patch['summary_ko'], 'risk_ko': patch['risk_ko'],
            'rollback_ko': '각 대상의 이전 image digest로 UID/RV·현재 이미지·구성 지문을 다시 확인한 뒤 같은 CAS 교체를 수행합니다. 데이터 안전성을 확인할 수 없으면 자동 원복하지 않고 이관합니다.',
            'tests': {k: tests[k] for k in ('before_failed', 'after_passed', 'regression_executed', 'total', 'failed', 'executed_tests', 'report_sha256')}}
        if self.qa_protocol(release):
            # Fixed per release from server data only; the coordinator reports, it never chooses the gate.
            release['infra_gate'] = self.infra_gate_for(incident.document['data'])
        self.data(incident, 'release', release)
        self.transition(session, incident, 'test_build_passed', {'artifact_sha256': release['artifact_sha256']})
        self.collect_release_targets(session, incident, 'dev')

    def collect_release_targets(self, session, incident, stage):
        data = incident.document['data']
        release = data['release']
        if stage == 'prd' and (data.get('evaluation_remedy') or incident.document['service'] in self.catalog.dev_only):
            if (release['stage_results'].get('dev') or {}).get('verified') is not True:
                return self.stop(session, incident, 'dev_release_unverified')
            if data.get('evaluation_remedy') or incident.document['service'] in EVALUATION_SYSTEMS:
                release = copy.deepcopy(release)
                reason = 'dev_only_evaluation_remedy' if data.get('evaluation_remedy') else 'dev_only_evaluation_profile'
                release['qa'] = {'outcome': 'skipped', 'reason': reason}
                self.data(incident, 'release', release)
            self.transition(session, incident, 'completed', {'environment': 'dev', 'reason': 'dev_only_service'})
            return
        if incident.state != stage + '_targets_collecting':
            self.transition(session, incident, stage + '_targets_collecting')
        if self.defer_release_work(session, incident, stage, 'collect'):
            return
        since = datetime.fromtimestamp(self.clock() - 900, timezone.utc).isoformat().replace('+00:00', 'Z')
        for service in release['affected_services']:
            self.enqueue(session, incident, 'collect', {'environment': stage, 'service': service, 'since': since,
                'catalog_sha256': data.get('catalog_sha256', ''), 'purpose': 'release_target',
                'release_id': release['release_id']})

    def collect_release_result(self, session, incident, job, result):
        release = copy.deepcopy(incident.document['data']['release'])
        stage, service = job.payload['environment'], job.payload['service']
        if not release['valid'] or job.payload['release_id'] != release['release_id']:
            return self.stop(session, incident, 'release_generation_conflict')
        try:
            observed = Target.model_validate(result['target']).model_dump()
        except Exception:
            return self.stop(session, incident, 'release_target_invalid')
        if (result.get('ok') is not True or observed['environment'] != stage or observed['service'] != service or
            observed['system'] != self.catalog.services[service] or
            observed['container'] != container_name(self.catalog.profiles[service])):
            return self.stop(session, incident, 'release_target_mismatch')
        data = incident.document['data']
        if stage == 'dev' and data.get('evaluation_remedy'):
            approved = data['collection']['target']
            if (any(observed[key] != approved[key] for key in ('uid', 'container', 'template_sha256'))
                    or not same_manifest(observed['image'], approved['image'], self.catalog.profiles[service]['image_repository'])):
                return self.stop(session, incident, 'approved_remedy_target_changed')
        targets = release['targets'].setdefault(stage, [])
        new = dict(observed)
        new['previous_image'] = new.pop('image')
        old = next((target for target in targets if target['service'] == service), None)
        if old and old != new:
            return self._invalidate(session, incident, 'targets_changed')
        if old is None:
            targets.append(new)
        targets.sort(key=lambda target: target['service'])
        self.data(incident, 'release', release)
        if len(targets) != len(release['affected_services']):
            return
        if stage == 'prd' and self.qa_protocol(release):
            self.finish_prd_plan(session, incident, release)
        elif stage == 'prd':
            release['plan_sha256'] = self.release_fingerprint(release)
            self.data(incident, 'release', release)
            self.transition(session, incident, 'awaiting_user_test')
        else:
            self.queue_deploy(session, incident, stage)

    def prd_gate_required(self, document):
        data = document.get('data', {})
        release = data.get('release') or {}
        # The release and installation mode determine when a merge proof is required.
        return bool(data.get('unified_origin') or self.settings.unified_mode or self.system_merge_release(release)
                    or self.qa_protocol(release))

    def prd_gate_key(self, incident):
        data = incident.document.get('data', {})
        return incident.state, incident.document['service'], data.get('release'), data.get('merge_review'), data.get('unified_origin')

    def observe_prd_gate(self, document):
        try:
            return not self.prd_gate_required(document) or self.merge_authorized(document) is True
        except Exception:
            return False

    def unified_prd_gate(self, incident, *, observed=None):
        if not self.prd_gate_required(incident.document):
            return True
        if observed is None:
            observed = getattr(incident, 'verified_prd_gate', False)
        if observed is not True:
            return False
        data = incident.document['data']
        if self.system_merge_release(data.get('release')):
            approval = data['release'].get('approval') or {}
            return (approval.get('invalidated') is False and
                    self.system_proof_matches(data['release'], data.get('merge_review') or {},
                                              self.configured_pr_policy(incident.document)))
        return True

    def prd_authorized(self, release, consumed_by=None):
        approval, test = release.get('approval') or {}, release.get('user_test') or {}
        if self.qa_protocol(release):
            qa = release.get('qa') or {}
            return bool(release.get('valid') is True and release.get('plan_sha256') == self.release_fingerprint(release) and
                sha(release['artifact']) == release.get('artifact_sha256') and
                release.get('stage_results', {}).get('dev', {}).get('verified') is True and
                self.prd_approval_ready(release) is None and
                approval.get('kind') == 'human' and approval.get('invalidated') is False and
                approval.get('consumed_by_job_id') == consumed_by and approval.get('expires_at', 0) > self.clock() and
                self.human_authorized(approval.get('subject'), 'prd-approver') and
                approval.get('artifact_sha256') == release['artifact_sha256'] and
                approval.get('plan_sha256') == release['plan_sha256'] and approval.get('qa_receipt_id') == qa.get('receipt_id') and
                approval.get('risk_sha256') == release.get('risk_sha256'))
        return bool(release_protocol(release) == RELEASE_PROTOCOL and release.get('valid') is True and
            release.get('plan_sha256') == self.release_fingerprint(release) and
            sha(release['artifact']) == release.get('artifact_sha256') and
            release.get('stage_results', {}).get('dev', {}).get('verified') is True and
            self.prd_approval_ready(release) is None and
            approval.get('kind') == 'human' and approval.get('invalidated') is False and
            approval.get('consumed_by_job_id') == consumed_by and approval.get('expires_at', 0) > self.clock() and
            self.human_authorized(approval.get('subject'), 'prd-approver') and
            approval.get('artifact_sha256') == release['artifact_sha256'] and
            approval.get('plan_sha256') == release['plan_sha256'] and approval.get('user_test_id') == test.get('id') and
            test.get('kind') == 'human' and test.get('passed') is True and test.get('invalidated') is False and
            self.human_authorized(test.get('subject'), 'tester') and test.get('expires_at', 0) > self.clock() and
            test.get('release_id') == release['release_id'] and test.get('image') == release['artifact']['image'] and
            test.get('artifact_sha256') == release['artifact_sha256'] and test.get('plan_sha256') == release['plan_sha256'])

    def queue_deploy(self, session, incident, stage, *, observed=None):
        release = copy.deepcopy(incident.document['data']['release'])
        if stage == 'prd' and not self.unified_prd_gate(incident, observed=observed):
            fail(409, 'pull_request_merge_unobserved', '시험한 소스의 PR·사람 병합 확인이 필요합니다.')
        # Policy v2: the approval queued the merge first; prd follows the observed system merge.
        expected = 'merge_queued' if stage == 'prd' and self.system_merge_release(release) else 'awaiting_prd_approval'
        if stage == 'prd' and (incident.state != expected or not self.prd_authorized(release)):
            return self._invalidate(session, incident, 'approval_or_release_invalid')
        targets = release['targets'][stage]
        if not release['valid'] or sha(release['artifact']) != release['artifact_sha256']:
            return self._invalidate(session, incident, 'artifact_rebuilt')
        if self.release_target_quarantined(incident.document, targets):
            return self.stop(session, incident, 'evaluation_quarantined')
        if self.defer_release_work(session, incident, stage, 'deploy', approval_id=(release.get('approval') or {}).get('id')):
            return
        # 이 제품 내부 대상 경합을 차단한다. 제품 간 lease는 외부 runner가 별도로 검증한다.
        for active in session.scalars(select(Job).where(Job.kind == 'deploy', Job.status.in_(['queued', 'leased', 'reconciliation_required']))):
            active_targets = {(target['environment'], target['service']) for target in active.payload['targets']}
            if active_targets.intersection((target['environment'], target['service']) for target in targets):
                return self.stop(session, incident, 'target_owned_by_other_release')
        attempt = identifier()
        payload = {'stage': stage, 'targets': targets, 'artifact': release['artifact'],
            'authorization_kind': 'user_prd' if stage == 'prd' else 'auto_dev', 'protocol': release_protocol(release),
            'release_id': release['release_id'], 'attempt_id': attempt,
            'idempotency_key': 'application-release:' + release['release_id'] + ':' + stage + ':' + attempt,
            'profile_id': incident.document['data']['source_snapshot']['profile_id'],
            'artifact_sha256': release['artifact_sha256'], 'plan_sha256': release['plan_sha256']}
        data = incident.document['data']
        if data.get('evaluation_remedy') and data.get('evaluation_prior_markers'):
            payload['prior_markers'] = data['evaluation_prior_markers']
        job = self.enqueue(session, incident, 'deploy', payload)
        job.idempotency_key = payload['idempotency_key']
        if stage == 'prd':
            release['approval']['consumed_by_job_id'] = job.id
            self.data(incident, 'release', release)
        self.transition(session, incident, stage + '_deploy_queued', {'authorization_kind': payload['authorization_kind']})

    def deployment_authorized(self, incident, job):
        release = incident.document['data'].get('release') or {}
        stage = job.payload['stage']
        if not self.job_phase_valid(incident, job):
            return False
        valid = (release_protocol(release) in ACTIVE_RELEASE_PROTOCOLS and stage in ('dev', 'prd') and release.get('valid') is True and release.get('release_id') == job.payload['release_id'] and
                 release.get('artifact') == job.payload['artifact'] and sha(release['artifact']) == release['artifact_sha256'] and
                 release['artifact_sha256'] == job.payload['artifact_sha256'] and
                 release.get('targets', {}).get(stage) == job.payload['targets'])
        if stage == 'prd':
            valid = (valid and self.unified_prd_gate(incident) and incident.state == 'prd_deploy_queued' and self.prd_authorized(release, job.id) and
                     release.get('plan_sha256') == job.payload['plan_sha256'])
        return valid

    def deploy_claim_valid(self, session, incident, job):
        valid = self.deployment_authorized(incident, job)
        if not valid:
            job.status = 'cancelled'
            self._invalidate(session, incident, 'approval_or_release_invalid')
        return valid

    def observed_targets_valid(self, targets, payload):
        if not isinstance(targets, list) or len(targets) != len(payload['targets']):
            return False
        expected = {(t['environment'], t['service']): t for t in payload['targets']}
        seen = set()
        for target in targets:
            if not isinstance(target, dict):
                return False
            key = (target.get('environment'), target.get('service'))
            pinned = expected.get(key)
            if not pinned or key in seen or target.get('image') != payload['artifact']['image']:
                return False
            if any(field in target and target[field] != pinned.get(field) for field in ('uid', 'container', 'system')) or target.get('uid') != pinned.get('uid'):
                return False
            if not target.get('resource_version'):
                return False
            seen.add(key)
        return len(seen) == len(expected)

    def deploy_result(self, session, incident, job, result):
        release = copy.deepcopy(incident.document['data']['release'])
        stage = job.payload['stage']
        outcome = result.get('write_outcome')
        safe_outcome = outcome if outcome in OUTCOMES else None
        safe_targets = target_rows(result.get('targets'))
        stage_result = {'deployed': False, 'verified': False, 'deploy_job_id': job.id,
                        'write_outcome': safe_outcome, 'targets': safe_targets,
                        'error_code': error_code(result.get('error'))}
        if outcome == 'unknown':
            release['stage_results'][stage] = stage_result
            self.data(incident, 'release', release)
            self.preserve_unknown_write(session, incident, job, 'write_result_unknown')
            return
        if result.get('ok') is not True or outcome != 'written':
            written = outcome == 'written'
            stage_result['error'] = 'deploy_failed'
            release['stage_results'][stage] = stage_result
            data = incident.document['data']
            if (stage == 'dev' and data.get('unified_origin') and data.get('evaluation_origin') is True
                    and result.get('ok') is False and outcome == 'not_written' and result.get('targets') == []
                    and result.get('error') == 'evaluation_write_refused'):
                release['core_continuation'] = 'deploy_refused'
            self.data(incident, 'release', release)
            return self.stop(session, incident, stage + '_partial_deploy_requires_review' if written else stage + '_deploy_failed',
                             'handoff' if written else 'failed')
        if not self.observed_targets_valid(result.get('targets'), job.payload):
            release['stage_results'][stage] = stage_result
            self.data(incident, 'release', release)
            return self.stop(session, incident, 'deploy_readback_mismatch')
        stage_result['deployed'] = True
        release['stage_results'][stage] = stage_result
        self.data(incident, 'release', release)
        self.transition(session, incident, stage + '_verifying')
        self.queue_verification(session, incident, job)

    def queue_verification(self, session, incident, job):
        if not self.defer_release_work(session, incident, job.payload['stage'], 'verify', deploy_job_id=job.id):
            self.enqueue(session, incident, 'verify', job.payload)

    def verification_valid(self, rows, payload):
        if not isinstance(rows, list) or len(rows) != len(payload['targets']):
            return False
        expected = {(target['environment'], target['service']) for target in payload['targets']}
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                return False
            environment, service = row.get('environment'), row.get('service')
            if not isinstance(environment, str) or not isinstance(service, str):
                return False
            key = (environment, service)
            business = row.get('business')
            if (key not in expected or key in seen or row.get('image') != payload['artifact']['image'] or
                not isinstance(business, dict) or business.get('ok') is not True or
                business.get('profile_id') != self.catalog.profiles[service]['id'] or
                not isinstance(business.get('body_sha256'), str) or not HEX.fullmatch(business['body_sha256']) or
                type(business.get('status_code')) is not int or business['status_code'] != 200):
                return False
            contract = self.catalog.profiles[service].get('verification') or {}
            if contract.get('kind') == 'fixture_read' and (
                payload['stage'] != 'dev' or environment != 'dev' or service not in self.catalog.dev_only
                or business.get('method') != contract['method'] or business.get('path') != contract['path']
                or business['body_sha256'] != sha({'status': 'ok'})):
                return False
            seen.add(key)
        return seen == expected

    def verify_result(self, session, incident, job, result):
        release = copy.deepcopy(incident.document['data']['release'])
        verification = result.get('verification')
        stage = job.payload['stage']
        stage_result = release['stage_results'][stage]
        stage_result.update(verification=verification_rows(verification), verify_job_id=job.id,
                            error_code=error_code(result.get('error')))
        self.data(incident, 'release', release)
        if incident.document['data'].get('evaluation_origin') and result.get('write_outcome') == 'unknown':
            return self.preserve_unknown_write(session, incident, job, 'verification_write_outcome_unknown')
        if (result.get('ok') is not True or result.get('write_outcome') != 'not_written' or
            not self.verification_valid(verification, job.payload)):
            stage_result['error'] = stage + '_business_verification_failed'
            self.data(incident, 'release', release)
            return self.stop(session, incident, stage + '_business_verification_failed', 'failed')
        stage_result['verified'] = True
        self.data(incident, 'release', release)
        self.transition(session, incident, stage + '_verified')
        if stage == 'dev':
            self.after_dev_verified(session, incident)
        elif self.qa_protocol(release):
            # A successful prd rollout is not recovery. Observe the original business path first.
            self.queue_recovery(session, incident)
        else:
            from .accountability import conclude
            conclude(self,session,incident)

    def reconcile_result(self, session, incident, job, result):
        payload = job.payload['original_payload']
        release = copy.deepcopy(incident.document['data'].get('release') or {})
        original = session.get(Job, job.payload['original_job_id'])
        if incident.document['data'].get('evaluation_origin') and original is not None:
            return self.reconcile_evaluation_result(session, incident, job, original, result)
        confirmed = (result.get('ok') is True and result.get('write_outcome') == 'written' and
                     self.observed_targets_valid(result.get('targets'), payload))
        # 무효화된 승인도 이미 발생한 쓰기 사실을 지우는 근거가 될 수 없다.
        # 원래 payload의 읽기 재조회 결과를 보존하고, 확정 전에는 원래 deploy의 대상 잠금을 해제하지 않는다.
        stage = payload['stage']
        release.setdefault('stage_results', {})[stage] = {
            'deployed': confirmed, 'verified': False,
            'deploy_job_id': job.payload['original_job_id'], 'reconcile_job_id': job.id,
            'write_outcome': result.get('write_outcome') if result.get('write_outcome') in OUTCOMES else None,
            'targets': target_rows(result.get('targets')), 'verification': verification_rows(result.get('verification')),
            'error_code': error_code(result.get('error'))}
        if confirmed and original is not None:
            original.status = 'reconciled'
        self.data(incident, 'release', release)
        if (not release.get('valid') or
            stage == 'prd' and not self.prd_authorized(release, job.payload['original_job_id'])):
            return self.stop(session, incident, 'release_invalidated_during_write')
        if not confirmed:
            if (stage == 'dev' and release.get('protocol') in ACTIVE_RELEASE_PROTOCOLS and original and
                payload.get('release_id') == release['release_id'] and
                job.payload.get('confirm_metadata_only') is True and result.get('error') == 'metadata_only_released' and
                result.get('write_outcome') == 'not_written' and not release.get('metadata_retry') and
                self.observed_original_targets(result.get('targets'), payload)):
                original.status='completed'
                release['metadata_retry'] = {'original_job_id':original.id, 'reconcile_job_id':job.id}
                release['targets'].pop('dev',None)
                self.data(incident,'release',release)
                updated = dict(incident.document)
                updated['error'] = None
                updated.pop('handoff_classification', None)
                incident.document = updated
                self.collect_release_targets(session,incident,'dev')
                return
            return self.stop(session, incident, 'write_outcome_unresolved')
        # 조정은 읽기만 수행하며 원래 배포를 새 lease로 재실행하지 않는다.
        class Original:
            pass
        observed = Original()
        observed.payload = payload
        observed.id = original.id if original else job.payload['original_job_id']
        observed.idempotency_key = job.payload['idempotency_key']
        self.deploy_result(session, incident, observed, result)

    def reconcile_evaluation_result(self, session, incident, job, original, result):
        from ..evaluation_application import reconcile_dispatch

        payload = job.payload['original_payload']
        outcome = result.get('write_outcome')
        if original.kind == 'verify':
            rows = result.get('targets') or []
            identity = {(t['environment'], t['service'], t['uid']) for t in payload['targets']}
            matched = len(rows) == len(identity) and {
                (r.get('environment'), r.get('service'), r.get('uid')) for r in rows if isinstance(r, dict)} == identity
            written = matched and outcome == 'written' and result.get('marker_state') == 'absent'
            untouched = matched and outcome == 'not_written' and result.get('marker_state') == 'retained'
        else:
            written = outcome == 'written' and self.observed_targets_valid(result.get('targets'), payload)
            untouched = outcome == 'not_written' and self.observed_original_targets(result.get('targets'), payload)
        if not (written or untouched) or not reconcile_dispatch(incident.document, original, result):
            return self.stop(session, incident, 'write_outcome_unresolved')
        original.status = 'reconciled'
        if original.kind == 'deploy':
            release = copy.deepcopy(incident.document['data']['release'])
            release.setdefault('stage_results', {})['dev'] = {
                'deployed': written, 'verified': False, 'deploy_job_id': original.id,
                'reconcile_job_id': job.id, 'write_outcome': outcome, 'targets': target_rows(result['targets'])}
            self.data(incident, 'release', release)
        return self.stop(session, incident, 'evaluation_write_reconciled')

    @staticmethod
    def observed_original_targets(rows, payload):
        if not isinstance(rows, list) or len(rows) != len(payload['targets']):
            return False
        expected = {(t['environment'],t['service'],t['uid'],t['previous_image']) for t in payload['targets']}
        return {(r.get('environment'),r.get('service'),r.get('uid'),r.get('image'))
                for r in rows if isinstance(r,dict)} == expected

    def review_dev_metadata(self, incident_id):
        self.require_store()
        with self.store.transaction() as session:
            incident=self.get(session,incident_id)
            release=incident.document.get('data',{}).get('release') or {}
            stage=release.get('stage_results',{}).get('dev',{})
            if (incident.state!='handoff' or release.get('protocol') not in ACTIVE_RELEASE_PROTOCOLS or not release.get('valid')
                or release.get('metadata_retry') or stage.get('error_code')!='metadata_only_observed'):
                fail(409,'metadata_review_unavailable')
            original=session.get(Job,stage['deploy_job_id'])
            if not original or original.status!='reconciliation_required' or original.payload['stage']!='dev':
                fail(409,'metadata_review_unavailable')
            self.enqueue(session,incident,'reconcile',{'original_job_id':original.id,'original_kind':'deploy',
                'original_payload':original.payload,'idempotency_key':original.idempotency_key,'confirm_metadata_only':True})
            self.transition(session,incident,'reconciliation_required',{'reason':'verify_prior_metadata_only'})
            return {'incident_id':incident.id,'state':incident.state}

    def matching_release(self, incident, body):
        release = copy.deepcopy(incident.document['data'].get('release') or {})
        if (not release.get('valid') or release.get('release_id') != body.release_id or
            release.get('artifact_sha256') != body.artifact_sha256 or release.get('plan_sha256') != body.plan_sha256 or
            release.get('artifact', {}).get('image') != body.image or
            sha(release['artifact']) != release['artifact_sha256'] or self.release_fingerprint(release) != release['plan_sha256']):
            fail(409, 'release_fingerprint_conflict', '시험·승인할 버전 또는 대상이 변경되었습니다.')
        return release

    def user_test(self, incident_id, body, actor):
        self.require_store()
        with self.store.transaction() as session:
            incident = self.get(session, incident_id)
            if incident.state != 'awaiting_user_test':
                fail(409, 'user_test_state_conflict', 'dev 사용자 시험 대기 상태가 아닙니다.')
            release = self.matching_release(incident, body)
            if self.qa_protocol(release):
                fail(409, 'user_test_not_applicable', '이 버전은 실제 dev 화면 QA 영수증으로 확인합니다.')
            if release_protocol(release) != RELEASE_PROTOCOL:
                fail(409, 'legacy_release_read_only')
            if not release['stage_results'].get('dev', {}).get('verified'):
                fail(409, 'dev_verification_required')
            from .safety import scrub
            test = {'id': identifier(), 'subject': actor['subject'], 'kind': 'human', 'passed': body.passed,
                'notes_ko': scrub(body.notes_ko), 'occurred_at': self.clock(), 'expires_at': self.clock() + self.settings.approval_seconds,
                'release_id': body.release_id, 'artifact_sha256': body.artifact_sha256,
                'plan_sha256': body.plan_sha256, 'image': body.image, 'invalidated': False}
            release['user_test'] = test
            self.data(incident, 'release', release)
            if body.passed:
                self.transition(session, incident, 'awaiting_prd_approval', {'user_test_id': test['id'], 'subject': actor['subject']})
            else:
                self.stop(session, incident, 'user_test_failed', 'failed')
            return {'incident_id': incident_id, 'state': incident.state, 'user_test': test}

    def approve(self, incident_id, body, actor):
        from ..remediation_plans import safe_mode

        if safe_mode():
            fail(503, 'safe_mode')
        self.require_store()
        with self.store.read() as session:
            incident = self.get(session, incident_id)
            scope = copy.deepcopy(self.prd_gate_key(incident))
            document = copy.deepcopy(incident.document)
        release = document['data'].get('release') or {}
        system = self.system_merge_release(release)
        policy = self.observe_pr_policy(document) if system and scope[0] == 'awaiting_prd_approval' else None
        observed = not system and scope[0] == 'awaiting_prd_approval' and self.observe_prd_gate(document)
        with self.store.transaction() as session:
            incident = self.get(session, incident_id)
            from .current_version import pending
            if pending(session, incident, self.clock()):
                fail(409, 'current_version_check_pending', '현재 버전 재검증이 진행 중입니다.')
            if self.prd_gate_key(incident) != scope:
                fail(409, 'release_fingerprint_conflict', '시험·승인할 버전 또는 대상이 변경되었습니다.')
            if not system and not self.unified_prd_gate(incident, observed=observed):
                fail(409, 'pull_request_merge_unobserved', '시험한 소스의 PR·사람 병합 확인이 필요합니다.')
            if incident.state != 'awaiting_prd_approval':
                fail(409, 'approval_state_conflict', '사용자 시험 후 명시 승인이 필요합니다.')
            release = self.matching_release(incident, body)
            if system:
                incident.verified_pr_policy = policy
                if not self.pr_automation(incident) or policy != (release.get('pull_request') or {}).get('policy'):
                    fail(409, 'repository_policy_changed', '저장소 병합 정책이 바뀌어 이 승인을 받을 수 없습니다.')
                self.approval_pr_check(release, body)
            if release_protocol(release) in ACTIVE_RELEASE_PROTOCOLS:
                blocked = self.prd_approval_ready(release, body)
                if blocked:
                    fail(409, blocked, {'qa_receipt_required': '현재 버전의 통과한 dev 화면 QA 영수증이 필요합니다.',
                        'destructive_change_evidence_missing': '데이터를 바꾸는 변경의 보존·복원 근거가 없어 승인할 수 없습니다.',
                        'risk_picture_invalid': 'prd 위험 그림을 다시 계산해야 합니다.'}.get(blocked, '확인한 QA·위험 근거가 현재 버전과 다릅니다.'))
            if self.qa_protocol(release):
                approval = {'id': identifier(), 'subject': actor['subject'], 'kind': 'human', 'user_test_id': None,
                    'qa_receipt_id': release['qa']['receipt_id'], 'risk_sha256': release['risk_sha256'],
                    'occurred_at': self.clock(), 'expires_at': self.clock() + self.settings.approval_seconds,
                    'artifact_sha256': release['artifact_sha256'], 'plan_sha256': release['plan_sha256'], 'invalidated': False,
                    'consumed_by_job_id': None}
            else:
                test = release.get('user_test') or {}
                if (test.get('id') != body.user_test_id or test.get('invalidated') is not False or
                    test.get('kind') != 'human' or test.get('passed') is not True or test.get('expires_at', 0) <= self.clock()):
                    fail(409, 'user_test_invalid_or_expired')
                approval = {'id': identifier(), 'subject': actor['subject'], 'kind': 'human', 'user_test_id': test['id'],
                    'occurred_at': self.clock(), 'expires_at': min(test['expires_at'], self.clock() + self.settings.approval_seconds),
                    'artifact_sha256': release['artifact_sha256'], 'plan_sha256': release['plan_sha256'], 'invalidated': False,
                    'consumed_by_job_id': None}
            restore = prd_restore_evidence(release, body.restore_evidence)
            if restore is not None:
                approval['restore_evidence'] = restore
            if system:
                pr = release['pull_request']
                approval.update(pr_number=pr['pr_number'], pr_head=pr['head_commit'], pr_base=pr['base_commit'],
                                pr_branch=pr['branch'], merge='system')
            release['approval'] = approval
            self.data(incident, 'release', release)
            self.event(session, incident, 'human_prd_approved', {'approval_id': approval['id'], 'subject': actor['subject'],
                                                                 **({'pr_number': approval['pr_number']} if system else {})})
            if system:
                self.queue_merge(session, incident, release)
            else:
                self.queue_deploy(session, incident, 'prd', observed=observed)
            return {'incident_id': incident_id, 'state': incident.state,
                    'approval': incident.document['data']['release']['approval']}
