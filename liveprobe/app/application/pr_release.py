"""AI-opened PR and one operator approval that merges it and deploys prd (repository policy v2, 2026-11-28).

For v3 releases, when the registered repository policy is `pr-policy/v2` and APPLICATION_SYSTEM_MERGE is not 'false':

    qa_passed -> pr_publishing     the source runner opens the PR of the exact tested artifact
    -> awaiting_prd_approval       the PR link, tests, dev UI E2E and risk are shown; one approval is asked
    -> merge_queued                the approval binds the PR number and head; the source runner merges it once
    -> prd_deploy_queued           only after the server re-reads the merge itself (merged tree == tested tree,
                                   merged by the registered identity) and stores a proof bound to that approval

The runner's report is never proof of a merge. Policy v1 keeps the human merge (`review-merge`) unchanged.
"""
from __future__ import annotations

import copy
import re

from sqlalchemy import select

from .merge_policy import MergeBlocked, merge_window_start
from .qa_release import text
from .result_evidence import error_code
from .safety import fail, scrub, sha
from .storage import Job

PR_URL = re.compile(r'^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]{0,9})$')
COMMIT = re.compile(r'^[a-f0-9]{40}$')
PR_JOB_STATES = {'publish_pr': 'pr_publishing', 'merge_pr': 'merge_queued'}
STEP_KO = {'passed': '통과', 'failed': '실패', 'unverifiable': '확인 불가', 'not_run': '미실행'}


def unresolved_pr_write(session, incident_id):
    """Keep the linked target reserved while a dispatched PR write is unsettled."""
    return session.scalar(select(Job.id).where(Job.incident_id == incident_id, Job.kind.in_(PR_JOB_STATES),
                                               Job.status == 'reconciliation_required').limit(1)) is not None


def action_id(incident, round_no) -> str:
    return f'a-{incident.id[:32]}-r{int(round_no)}'


def _qa_steps(qa: dict) -> list[dict]:
    flows = [f for f in qa.get('flows') or [] if isinstance(f, dict)]
    steps = [s for f in flows for s in f.get('steps') or [] if isinstance(s, dict)] if flows else \
        [s for s in qa.get('steps') or [] if isinstance(s, dict)]
    return steps[:12]


def pr_body(incident, release: dict) -> str:
    """Fixed-shape PR description from server data only (scrubbed, at most 8000 characters)."""
    doc = incident.document
    tests = release.get('tests') or {}
    rows = [r for r in tests.get('executed_tests') or [] if isinstance(r, dict)]
    added = list(dict.fromkeys(((doc.get('data') or {}).get('patch') or {}).get('tests_added') or []))
    after = [r for r in rows if r.get('phase') == 'after']
    qa = release.get('qa') or {}
    risk = release.get('risk') or {}
    artifact = release.get('artifact') or {}
    lines = [
        '## LiveProbe 코드 조치',
        '',
        f"- 서비스: {doc.get('service')} ({doc.get('environment')})",
        f"- LiveProbe 사건: {incident.id}",
        f"- 변경 요약: {text(release.get('summary_ko'), 600) or '없음'}",
        f"- 위험: {text(release.get('risk_ko'), 400) or '없음'}",
        '',
        '### 시험',
        f"- 실행 {tests.get('total')}개 · 실패 {tests.get('failed')}개 · 수정 전 재현 실패 확인 "
        f"{'예' if tests.get('before_failed') else '아니오'} · 수정 후 통과 {'예' if tests.get('after_passed') else '아니오'}",
    ]
    if added:
        lines.append('- 추가한 회귀 시험:')
        lines.extend(f'  - `{text(t, 200)}`' for t in added[:10])
    if after:
        lines.append(f"- 수정 후 통과한 시험 {sum(1 for r in after if r.get('status') == 'passed')}개")
    steps = _qa_steps(qa)
    if steps:
        lines += ['', '### dev 화면 E2E']
        for s in steps:
            lines.append(f"- {STEP_KO.get(s.get('status'), '확인 불가')} · 기대: {text(s.get('expected_ko'), 200) or s.get('id')}"
                         f" · 관측: {text(s.get('summary_ko'), 200) or '-'}")
    if risk:
        lines += ['', '### prd 위험', f"- {text(risk.get('preservation_ko'), 400)}"]
        if risk.get('rollback_ko'):
            lines.append(f"- 되돌리기: {text(risk.get('rollback_ko'), 400)}")
    lines += ['', '### 산출물',
              f"- release `{release.get('release_id')}`",
              f"- artifact sha256 `{release.get('artifact_sha256')}`",
              f"- image `{artifact.get('image')}`",
              f"- source tree sha256 `{artifact.get('source_tree_sha256')}`",
              '',
              '운영자가 LiveProbe 사건 화면에서 prd 배포를 승인하면 이 PR이 병합되고, 같은 시험 산출물이 prd에 배포됩니다. '
              '승인 전에는 병합하지 않습니다.']
    return scrub('\n'.join(lines))[:8000]


class PRReleaseControl:
    """Mixed into ReleaseControl. Uses control.merge_observer (installed with the merge gate)."""

    def configured_pr_policy(self, document):
        """Read the local policy binding without contacting GitHub."""
        if getattr(self.settings, 'system_merge', True) is False:
            return None
        try:
            return self.merge_observer().system_binding(document['service'])
        except Exception:
            return None

    def observe_pr_policy(self, document):
        policy = self.configured_pr_policy(document)
        if policy is None:
            return None
        try:
            verified = self.merge_observer().protected_system_binding(document['service'])
        except Exception:
            return None
        return policy if verified == policy else None

    def pr_automation(self, incident):
        """Use the verified policy supplied by the caller outside the write transaction."""
        release = (incident.document.get('data') or {}).get('release') or {}
        policy = getattr(incident, 'verified_pr_policy', None)
        if policy and self.qa_protocol(release) and policy == self.configured_pr_policy(incident.document):
            return policy
        return None

    def system_merge_release(self, release):
        release = release or {}
        approval, pr = release.get('approval'), release.get('pull_request')
        return ((isinstance(approval, dict) and approval.get('merge') == 'system') or
                (isinstance(pr, dict) and pr.get('state') in ('published', 'merged')))

    def queue_publish_pr(self, session, incident):
        data = incident.document['data']
        release = data['release']
        policy = self.pr_automation(incident)
        if policy is None:
            return self.stop(session, incident, 'repository_policy_changed')
        payload = {'service': incident.document['service'], 'artifact_key': release['artifact_sha256'],
                   'action_id': action_id(incident, data.get('round', 1)), 'body': pr_body(incident, release),
                   'release_id': release['release_id'], 'plan_sha256': release['plan_sha256'], 'policy': policy}
        self.transition(session, incident, 'pr_publishing', {'release_id': release['release_id']})
        self.enqueue(session, incident, 'publish_pr', payload)

    def pr_payload(self, job):
        return job.payload['original_payload'] if job.payload.get('reconcile_only') is True else job.payload

    def pr_job_current(self, incident, job):
        data = incident.document.get('data', {})
        release = data.get('release') or {}
        payload = self.pr_payload(job)
        return (incident.state == PR_JOB_STATES[job.kind] and release.get('valid') is True
                and payload.get('service') == incident.document['service']
                and payload.get('release_id') == release.get('release_id')
                and payload.get('plan_sha256') == release.get('plan_sha256')
                and payload.get('artifact_key', release.get('artifact_sha256')) == release.get('artifact_sha256')
                and payload.get('action_id') == action_id(incident, data.get('round', 1))
                and (job.kind != 'merge_pr' or payload.get('approval_id') == (release.get('approval') or {}).get('id')))

    def pr_write_authorized(self, incident, job):
        payload = self.pr_payload(job)
        if (not self.pr_job_current(incident, job) or not payload.get('policy')
                or self.configured_pr_policy(incident.document) != payload['policy']
                or self.environment_paused(incident.document.get('environment')) or self.environment_paused('prd')):
            return False
        release = incident.document['data']['release']
        if job.kind == 'publish_pr':
            return (self.qa_protocol(release) and release['plan_sha256'] == self.release_fingerprint(release)
                    and release['artifact_sha256'] == sha(release['artifact'])
                    and self.pr_publishable(release))
        approval, pr = release.get('approval') or {}, release.get('pull_request') or {}
        return (approval.get('merge') == 'system' and pr.get('state') == 'published'
                and self.clock() >= merge_window_start(approval)
                and all(approval.get(field) == pr.get(key) is not None for field, key in (
                    ('pr_number', 'pr_number'), ('pr_head', 'head_commit'), ('pr_base', 'base_commit'), ('pr_branch', 'branch')))
                and self.prd_authorized(release) and payload == self.merge_payload(incident, release))

    def preserve_pr_write(self, session, incident, job, reason):
        """A dispatched PR write can only be followed by a read, regardless of the runner's local state."""
        job.status = 'reconciliation_required'
        self.event(session, incident, 'pr_write_reconciliation_required', {'job_id': job.id, 'kind': job.kind, 'reason': reason})
        if self.pr_job_current(incident, job):
            # The original parameters are nested so an older worker cannot interpret this as a write.
            self.enqueue(session, incident, job.kind, {'reconcile_only': True, 'original_job_id': job.id,
                                                      'original_payload': self.pr_payload(job)})

    def settle_pr_write(self, session, incident, job):
        if job.payload.get('reconcile_only') is not True:
            return
        original = session.get(Job, job.payload['original_job_id'])
        if (original and original.incident_id == incident.id and original.kind == job.kind
                and original.status == 'reconciliation_required' and original.payload == self.pr_payload(job)):
            original.status = 'completed'
            self.event(session, incident, 'pr_write_reconciled', {'job_id': original.id, 'observation_job_id': job.id})

    def pr_question(self, session, incident, code, *, unknown_write=False):
        messages = {
            'merge_base_changed': 'main이 승인한 기준 커밋에서 변경되었습니다. 현재 PR과 main을 확인해 주세요.',
            'merge_target_changed': 'PR의 대상 브랜치가 변경되었습니다. GitHub에서 실제 병합 대상을 확인해 주세요.',
            'merge_outcome_unknown': 'PR 병합 또는 종료 결과를 확인하지 못했습니다. GitHub에서 실제 상태를 확인해 주세요.',
            'publication_outcome_unknown': 'PR 게시 결과를 확인하지 못했습니다. GitHub에서 실제 상태를 확인해 주세요.',
        }
        self.stop(session, incident, code)
        document = copy.deepcopy(incident.document)
        document['error']['message_ko'] = messages[code]
        if unknown_write:
            document['handoff_classification'].update(unknown_write=True, basis='unknown_write')
        incident.document = document
        round_no = incident.document['data'].get('round', 1)
        question = {'id': f'{incident.id}-r{round_no}-{code}', 'kind': 'decision', 'state': 'open', 'reason': code,
                    'text_ko': messages[code], 'round': round_no}
        self.data(incident, 'pr_question', question)
        self.event(session, incident, 'operator_question', question)

    def pr_result(self, session, incident, job, result):
        if not self.pr_job_current(incident, job):
            return
        release = copy.deepcopy(incident.document['data']['release'])
        payload = self.pr_payload(job)
        pr = result.get('pull_request') if isinstance(result.get('pull_request'), dict) else {}
        url = PR_URL.fullmatch(str(pr.get('pr_url') or ''))
        policy = payload.get('policy') or {}
        repository = policy.get('repository')
        read_only = job.payload.get('reconcile_only') is True
        if result.get('ok') is not True or pr.get('state') != 'published':
            if read_only:
                return self.pr_question(session, incident, 'publication_outcome_unknown')
            code = error_code(result.get('error')) or 'pr_publication_failed'
            self.event(session, incident, 'pr_publication_failed', {'code': code, 'job_id': job.id})
            self.stop(session, incident, code)
            config_errors = {'merge_policy_mismatch', 'merge_not_allowed_by_policy', 'publication_policy_invalid',
                             'merge_identity_mismatch', 'merge_base_protection_unverified'}
            if code in config_errors:
                document = copy.deepcopy(incident.document)
                document['error']['message_ko'] = 'API와 소스 실행기의 저장소 정책, 병합 계정 및 main 보호 설정을 확인해 주세요.'
                incident.document = document
            return
        if (not policy or not url or url.group(1) != repository or pr.get('repository') != repository
                or type(pr.get('pr_number')) is not int or not 0 < pr['pr_number'] < 2**31 or int(url.group(2)) != pr['pr_number']
                or not COMMIT.fullmatch(str(pr.get('commit'))) or not COMMIT.fullmatch(str(pr.get('base_commit')))
                or pr.get('artifact_key') != payload.get('artifact_key')
                or sha(release['artifact']) != payload.get('artifact_key')
                or pr.get('source_tree_sha256') != release['artifact']['source_tree_sha256']
                or pr.get('branch') != 'codex/liveprobe-' + payload['action_id'] or pr.get('policy') != policy):
            self.event(session, incident, 'pr_publication_failed', {'code': 'pr_report_invalid', 'job_id': job.id})
            if read_only:
                return self.pr_question(session, incident, 'publication_outcome_unknown')
            return self.stop(session, incident, 'pr_report_invalid')
        release['pull_request'] = {'state': 'published', 'repository': repository, 'pr_number': pr['pr_number'],
                                   'url': pr['pr_url'], 'head_commit': pr['commit'], 'base_commit': pr['base_commit'],
                                   'branch': pr['branch'], 'action_id': payload['action_id'], 'policy': policy,
                                   'opened_at': self.clock(), 'job_id': job.id}
        self.data(incident, 'release', release)
        self.settle_pr_write(session, incident, job)
        self.event(session, incident, 'pr_opened', {'pr_number': pr['pr_number'], 'url': pr['pr_url']})
        # The issued job establishes the write's outcome. The current policy governs the next approval.
        if self.configured_pr_policy(incident.document) != policy:
            return self.stop(session, incident, 'repository_policy_changed')
        self.transition(session, incident, 'awaiting_prd_approval', {'pr_number': pr['pr_number']})

    def merge_payload(self, incident, release):
        pr, approval = release['pull_request'], release['approval']
        return {'service': incident.document['service'], 'pr_number': pr['pr_number'], 'head_commit': pr['head_commit'],
                'base_commit': pr['base_commit'], 'action_id': pr['action_id'], 'release_id': release['release_id'],
                'plan_sha256': release['plan_sha256'], 'approval_id': approval['id'],
                'artifact_key': release['artifact_sha256'], 'source_tree_sha256': release['artifact']['source_tree_sha256'],
                'policy': pr.get('policy')}

    def queue_merge(self, session, incident, release):
        payload = self.merge_payload(incident, release)
        self.transition(session, incident, 'merge_queued', {'pr_number': payload['pr_number'], 'approval_id': payload['approval_id']})
        self.enqueue(session, incident, 'merge_pr', payload)

    def system_proof_matches(self, release, proof, policy):
        pr, approval = release.get('pull_request') or {}, release.get('approval') or {}
        merged_at = proof.get('merged_at')
        return bool(policy and pr.get('policy') == policy and approval.get('merge') == 'system'
                    and approval.get('id') and proof.get('approval_id') == approval['id']
                    and proof.get('system_merge_observed') is True and proof.get('human_merge_observed') is False
                    and proof.get('merged_by') == policy['merge_identity'] and proof.get('repository') == policy['repository']
                    and proof.get('source_tree_sha256') == release.get('artifact', {}).get('source_tree_sha256')
                    and type(merged_at) in (int, float)
                    and merged_at % 1 == 0 and merge_window_start(approval) <= merged_at < approval.get('expires_at', 0)
                    and COMMIT.fullmatch(str(proof.get('tree_sha')))
                    and COMMIT.fullmatch(str(proof.get('merge_commit')))
                    and (pr.get('state') != 'merged' or proof['merge_commit'] == pr.get('merge_commit'))
                    and all(proof.get(key) is not None and proof[key] == approval.get(key) == pr.get(field)
                            for key, field in (('pr_number', 'pr_number'), ('pr_head', 'head_commit'),
                                               ('pr_base', 'base_commit'), ('pr_branch', 'branch'))))

    def observe_merge_result(self, document, payload, result, *, read_only=False):
        """Perform remote reads before taking the write lock."""
        code = error_code(result.get('error')) or 'merge_failed'
        if not read_only and result.get('ok') is not True and result.get('write_outcome') == 'not_written':
            return None, code
        release = document['data']['release']
        pr, approval = release['pull_request'], release.get('approval') or {}
        policy = payload.get('policy')
        if not policy or policy != pr.get('policy'):
            return None, 'merge_approval_mismatch'
        try:
            proof = self.merge_observer().observe(
                service=payload['service'], pr_number=payload['pr_number'],
                source_tree_sha256=payload['source_tree_sha256'],
                merged_by=policy['merge_identity'], approval=approval, issued_binding=policy)
        except MergeBlocked as exc:
            return None, str(exc)
        except Exception:
            return None, 'merge_observation_unavailable'
        if proof.pop('main_is_current', True) is False:
            return proof, 'merged_main_changed'
        if not self.prd_authorized(release):
            return proof, 'merge_approval_invalid'
        if self.observe_pr_policy(document) != policy:
            return proof, 'repository_policy_changed'
        return proof, None

    def merge_result(self, session, incident, job, result, observation):
        if not self.pr_job_current(incident, job):
            return
        release = copy.deepcopy(incident.document['data']['release'])
        approval, pr = release['approval'], release['pull_request']
        proof, code = observation
        read_only = job.payload.get('reconcile_only') is True
        if proof is None:
            if code == 'merge_target_changed' and (read_only or result.get('write_outcome') != 'not_written'):
                self.pr_question(session, incident, code, unknown_write=True)
                if not read_only:
                    self.preserve_pr_write(session, incident, job, code)
                return
            if (not read_only and (result.get('write_outcome') == 'unknown'
                    or code in ('merge_outcome_unknown', 'merge_observation_unavailable'))):
                return self.preserve_pr_write(session, incident, job, 'merge_outcome_unknown')
            self.event(session, incident, 'merge_unconfirmed', {'code': code, 'job_id': job.id})
            if code in ('merge_base_changed', 'merge_target_changed', 'merge_outcome_unknown', 'merge_observation_unavailable'):
                return self.pr_question(session, incident, 'merge_outcome_unknown' if code == 'merge_observation_unavailable' else code)
            return self.stop(session, incident, code)
        proof = {**proof, 'release_id': release['release_id'], 'artifact_sha256': release['artifact_sha256'],
                 'plan_sha256': release['plan_sha256'], 'image': release['artifact']['image'], 'approval_id': approval['id'],
                 'observed_at': self.clock(), 'expires_at': self.clock() + 60}
        payload = self.pr_payload(job)
        policy = payload.get('policy')
        if (payload != self.merge_payload(incident, release) or
                not self.system_proof_matches(release, proof, policy)):
            return self.stop(session, incident, 'merge_approval_mismatch')
        self.settle_pr_write(session, incident, job)
        self.data(incident, 'merge_review', proof)
        release['pull_request'] = {**pr, 'state': 'merged', 'merge_commit': proof['merge_commit'],
                                   'merged_by': proof['merged_by'], 'merged_at': proof['merged_at']}
        self.data(incident, 'release', release)
        self.event(session, incident, 'system_merge_observed', {'pr_number': pr['pr_number'], 'merge_commit': proof['merge_commit'],
                                                                'merged_by': proof['merged_by'], 'approval_id': approval['id']})
        if code:
            return self.stop(session, incident, code)
        if self.configured_pr_policy(incident.document) != policy:
            return self.stop(session, incident, 'repository_policy_changed')
        if not self.prd_authorized(release):
            return self.stop(session, incident, 'merge_approval_invalid')
        merge = result.get('merge')
        if not read_only and result.get('ok') is True and (not isinstance(merge, dict) or merge.get('state') != 'merged'
                or merge.get('pr_number') != pr['pr_number'] or proof['merge_commit'] != merge.get('merge_commit')):
            return self.stop(session, incident, 'merge_report_conflict')
        self.queue_deploy(session, incident, 'prd', observed=True)

    def approval_pr_check(self, release, body):
        """Require the PR number and head the operator reviewed."""
        pr = release.get('pull_request') or {}
        if (pr.get('state') != 'published' or type(pr.get('pr_number')) is not int
                or not COMMIT.fullmatch(str(pr.get('head_commit'))) or not COMMIT.fullmatch(str(pr.get('base_commit')))
                or getattr(body, 'pr_number', None) != pr['pr_number']
                or getattr(body, 'pr_head', None) != pr.get('head_commit')):
            fail(409, 'pull_request_changed', '확인한 PR과 현재 PR이 다릅니다. 화면을 새로 고친 뒤 다시 확인하세요.')
