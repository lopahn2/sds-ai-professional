"""등록 저장소를 읽어서만 확인하는 병합 gate. PR 생성·병합·Git 쓰기 권한 없음.

정책 v1(`human_merge_required_before_prd`): 사람이 GitHub에서 병합하고 그 병합을 확인한다.
정책 v2(`pr-policy/v2`, 2026-11-28): AI 실행기가 PR을 열고, 운영자 승인 1회 뒤 등록된 병합 계정(`merge_identity`)이
병합한다. 그 병합은 같은 릴리스의 승인과 묶일 때만 유효하고, 이 gate는 여전히 읽기만 한다.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import re
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field


class MergeReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    release_id: str
    artifact_sha256: str
    plan_sha256: str
    image: str
    pr_number: int = Field(strict=True, gt=0, lt=2**31)

from .safety import sha, source_path_error


class MergeBlocked(ValueError):
    """Carry a fixed code without HTTP responses, credentials, or source content."""


LOGIN = re.compile(r'[A-Za-z0-9-]{1,39}')
COMMIT = re.compile(r'[a-f0-9]{40}')


def merge_window_start(approval):
    """The first whole-second timestamp that can prove the merge followed approval."""
    occurred_at = approval.get('occurred_at')
    if type(occurred_at) not in (int, float) or not math.isfinite(occurred_at):
        return math.inf
    return math.ceil(occurred_at)


def registration_values(repo, base, subdir):
    if (not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo) or
            not re.fullmatch(r'[A-Za-z0-9_./-]+', base) or '..' in base or
            (subdir != '.' and (PurePosixPath(subdir).is_absolute() or
             any(x in ('', '.', '..') for x in subdir.split('/'))))):
        raise ValueError()
    return repo, base, subdir


def policy_mode(policy):
    """'human' (v1) or 'system' (v2); anything else is refused (fail closed)."""
    if not isinstance(policy, dict) or policy.get('auto_merge') is not False or policy.get('each_promotion_requires_confirmation') is not True:
        raise ValueError()
    if policy.get('schema') == 'pr-policy/v2':
        identity = (policy.get('merge_identity') or {}).get('login', '')
        if (policy.get('merge') != 'system_after_operator_approval' or policy.get('operator_approval_required_before_merge') is not True
                or policy.get('base_enforcement') != 'protected_up_to_date'
                or policy.get('merge_method') != 'squash' or not LOGIN.fullmatch(identity)):
            raise ValueError()
        return 'system'
    if policy.get('human_merge_required_before_prd') is not True:
        raise ValueError()
    return 'human'


class GitHubMergeObserver:
    def __init__(self, repositories_file, token_file=None, *, get_json=None):
        self.repositories_file = repositories_file
        self.token_file = token_file
        self.get_json = get_json or self._get

    def _get(self, path):
        # 주소는 아래 코드가 생성한다. 사용자 URL/redirect/proxy 환경은 사용하지 않는다.
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'}
        # The token Secret is mounted optionally (2026-11-29); until the owner creates it, reads stay unauthenticated.
        if self.token_file and Path(self.token_file).is_file():
            token = Path(self.token_file).read_text().strip()
            if not token or any(c.isspace() for c in token):
                raise MergeBlocked('merge_identity_unconfigured')
            headers['Authorization'] = 'Bearer ' + token
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=8) as client:
                with client.stream('GET', 'https://api.github.com' + path, headers=headers) as response:
                    if response.status_code != 200:
                        raise MergeBlocked('merge_observation_unavailable')
                    raw = bytearray()
                    for chunk in response.iter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 2_000_000:
                            raise MergeBlocked('merge_observation_too_large')
                    return json.loads(raw)
        except MergeBlocked:
            raise
        except Exception:
            raise MergeBlocked('merge_observation_unavailable') from None

    def policy(self, records=None):
        """{'mode': 'human'|'system', 'merge_identity': login or None} from the registered policy."""
        try:
            data = json.loads(Path(self.repositories_file).read_text()) if records is None else records
            policy = data['pull_request_policy']
            mode = policy_mode(policy)
        except Exception:
            raise MergeBlocked('repository_policy_unconfigured') from None
        return {'mode': mode, 'merge_identity': (policy.get('merge_identity') or {}).get('login') if mode == 'system' else None}

    def registration(self, service, records=None):
        try:
            data = json.loads(Path(self.repositories_file).read_text()) if records is None else records
            policy_mode(data['pull_request_policy'])
            matches = [v for v in data['systems'].values() if service in v.get('services', {})]
            if len(matches) != 1:
                raise ValueError()
            cfg = matches[0]
            repo, base = cfg['repository'], cfg.get('base_branch', 'main')
            subdir = cfg['services'][service]['source_subdir']
            return registration_values(repo, base, subdir)
        except Exception:
            raise MergeBlocked('repository_policy_unconfigured') from None

    def system_binding(self, service):
        try:
            records = json.loads(Path(self.repositories_file).read_text())
        except Exception:
            raise MergeBlocked('repository_policy_unconfigured') from None
        policy = self.policy(records)
        repo, base, subdir = self.registration(service, records)
        if policy['mode'] != 'system' or base != 'main':
            raise MergeBlocked('merge_not_allowed_by_policy')
        return {**policy, 'repository': repo, 'base_branch': base, 'source_subdir': subdir}

    def protected_system_binding(self, service):
        binding = self.system_binding(service)
        protection = self.get_json(f'/repos/{binding["repository"]}/branches/main/protection')
        checks = protection.get('required_status_checks') or {}
        reviews = protection.get('required_pull_request_reviews')
        if (checks.get('strict') is not True or not (checks.get('checks') or checks.get('contexts'))
                or not isinstance(reviews, dict) or any((reviews.get('bypass_pull_request_allowances') or {}).values())
                or (protection.get('enforce_admins') or {}).get('enabled') is not True
                or (protection.get('allow_force_pushes') or {}).get('enabled') is not False
                or (protection.get('allow_deletions') or {}).get('enabled') is not False):
            raise MergeBlocked('merge_base_protection_unverified')
        return binding

    def _source_tree(self, repo, commit, subdir):
        import base64
        result = self.get_json(f'/repos/{repo}/git/trees/{commit}?recursive=1')
        if result.get('truncated') is not False or not isinstance(result.get('tree'), list):
            raise MergeBlocked('merge_tree_incomplete')
        prefix = '' if subdir == '.' else subdir + '/'
        hashes = {}
        total = 0
        for entry in result['tree']:
            full = entry.get('path', '')
            if not full.startswith(prefix) or entry.get('type') == 'tree':
                continue
            name = full[len(prefix):]
            if entry.get('mode') in ('120000', '160000') or entry.get('type') != 'blob':
                raise MergeBlocked('merge_tree_unsafe')
            path_error = source_path_error(name)
            if path_error == 'unsafe_path':
                raise MergeBlocked('merge_tree_unsafe')
            if path_error:
                continue
            if name in hashes or len(hashes) >= 200:
                raise MergeBlocked('merge_tree_unsafe')
            blob_sha = entry.get('sha', '')
            if not re.fullmatch('[a-f0-9]{40}', blob_sha) or entry.get('size', 512001) > 512000:
                raise MergeBlocked('merge_tree_unsafe')
            blob = self.get_json(f'/repos/{repo}/git/blobs/{blob_sha}')
            if blob.get('encoding') != 'base64':
                raise MergeBlocked('merge_tree_incomplete')
            try:
                body = base64.b64decode(''.join(blob['content'].split()), validate=True)
                body.decode('utf-8')
            except Exception:
                raise MergeBlocked('merge_tree_incomplete') from None
            total += len(body)
            if len(body) > 512000 or total > 4_000_000 or blob.get('size') != len(body):
                raise MergeBlocked('merge_tree_unsafe')
            # GitHub 응답과 Git blob 지문도 대조한다.
            if hashlib.sha1(b'blob ' + str(len(body)).encode() + b'\0' + body).hexdigest() != blob_sha:
                raise MergeBlocked('merge_tree_incomplete')
            hashes[name] = hashlib.sha256(body).hexdigest()
        if not hashes:
            raise MergeBlocked('merge_tree_incomplete')
        return sha(hashes)

    def observe(self, *, service, pr_number, source_tree_sha256, merged_by=None, approval=None, issued_binding=None):
        """Verify a merge and flag historical proof whose commit is no longer verifiably current."""
        if type(pr_number) is not int or not 0 < pr_number < 2**31:
            raise MergeBlocked('pull_request_invalid')
        if not re.fullmatch('[a-f0-9]{64}', source_tree_sha256 or ''):
            raise MergeBlocked('tested_source_tree_required')
        if merged_by is None:
            if issued_binding is not None:
                raise MergeBlocked('merge_approval_mismatch')
            repo, base, subdir = self.registration(service)
        else:
            binding = self.protected_system_binding(service) if issued_binding is None else issued_binding
            if (binding.get('mode') != 'system' or binding.get('merge_identity') != merged_by or
                    not LOGIN.fullmatch(merged_by) or binding.get('base_branch') != 'main' or not approval):
                raise MergeBlocked('merge_approval_mismatch')
            repo, base, subdir = registration_values(binding['repository'], binding['base_branch'], binding['source_subdir'])
        pr = self.get_json(f'/repos/{repo}/pulls/{pr_number}')
        actor = pr.get('merged_by') or {}
        head, target = pr.get('head') or {}, pr.get('base') or {}
        commit = pr.get('merge_commit_sha')
        if merged_by is not None and (target.get('ref') != base or (target.get('repo') or {}).get('full_name') != repo):
            raise MergeBlocked('merge_target_changed')
        if merged_by is not None and pr.get('merged') is False:
            raise MergeBlocked('merge_outcome_unknown')
        if (pr.get('merged') is not True or pr.get('state') != 'closed' or not pr.get('merged_at') or
                actor.get('type') != 'User' or not LOGIN.fullmatch(actor.get('login', '')) or
                (merged_by is not None and actor.get('login') != merged_by) or
                target.get('ref') != base or (target.get('repo') or {}).get('full_name') != repo or
                (head.get('repo') or {}).get('full_name') != repo or
                not re.fullmatch('[a-f0-9]{40}', commit or '')):
            raise MergeBlocked('human_merge_required')
        system_proof = {}
        if merged_by is not None:
            approved_head, approved_base = approval.get('pr_head'), approval.get('pr_base')
            if (pr_number != approval.get('pr_number') or head.get('sha') != approved_head
                    or not COMMIT.fullmatch(str(approved_head)) or not COMMIT.fullmatch(str(approved_base))
                    or head.get('ref') != approval.get('pr_branch')):
                raise MergeBlocked('merge_approved_head_changed')
            try:
                merged_at = datetime.strptime(pr['merged_at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
                in_window = merge_window_start(approval) <= merged_at < approval['expires_at']
            except (KeyError, TypeError, ValueError, OverflowError):
                in_window = False
            if not in_window:
                raise MergeBlocked('merge_outside_approval_window')
            merged_commit = self.get_json(f'/repos/{repo}/git/commits/{commit}')
            squash_parents = merged_commit.get('parents') or []
            if len(squash_parents) != 1 or squash_parents[0].get('sha') != approved_base:
                raise MergeBlocked('merge_base_changed')
            head_commit = self.get_json(f'/repos/{repo}/git/commits/{approved_head}')
            parents = head_commit.get('parents') or []
            if len(parents) != 1 or parents[0].get('sha') != approved_base:
                raise MergeBlocked('merge_base_changed')
            squash_tree = (merged_commit.get('tree') or {}).get('sha')
            if not COMMIT.fullmatch(str(squash_tree)) or squash_tree != (head_commit.get('tree') or {}).get('sha'):
                raise MergeBlocked('merge_tree_differs_from_approved')
            system_proof = {'pr_head': approved_head, 'pr_base': approved_base, 'pr_branch': head['ref'],
                            'merged_at': merged_at, 'tree_sha': squash_tree}
        refpath = f'/repos/{repo}/git/ref/heads/{quote(base, safe="")}'
        if issued_binding is None and (self.get_json(refpath).get('object') or {}).get('sha') != commit:
            raise MergeBlocked('merged_main_changed')
        if self._source_tree(repo, commit, subdir) != source_tree_sha256:
            raise MergeBlocked('merged_source_differs_from_tested')
        if issued_binding is None:
            if (self.get_json(refpath).get('object') or {}).get('sha') != commit:
                raise MergeBlocked('merged_main_changed')
        else:
            # Preserve historical evidence even if the current main cannot be verified.
            try:
                main_matches = (self.get_json(refpath).get('object') or {}).get('sha') == commit
            except Exception:
                main_matches = False
            if not main_matches:
                system_proof['main_is_current'] = False
        return {'repository': repo, 'pr_number': pr_number,
                'url': f'https://github.com/{repo}/pull/{pr_number}', 'merge_commit': commit,
                'merged_by': actor['login'], 'source_tree_sha256': source_tree_sha256,
                'human_merge_observed': merged_by is None, 'system_merge_observed': merged_by is not None, **system_proof}


def install_merge_policy(app, control, identities, settings, *, human_actor=None):
    """권한이 있는 명시 조회만 proof를 저장한다. gate 재검사는 읽기만 수행한다."""
    from fastapi import Header, Request
    from .safety import fail

    def observer():
        path = getattr(settings, 'repositories_file', None)
        return GitHubMergeObserver(path, getattr(settings, 'github_read_token_file', None))

    def check(document):
        release = document.get('data', {}).get('release') or {}
        proof = document.get('data', {}).get('merge_review') or {}
        system = control.system_merge_release(release)
        if ((proof.get('system_merge_observed') is not True or proof.get('human_merge_observed') is not False) if system
                else (proof.get('human_merge_observed') is not True or proof.get('system_merge_observed', False) is not False)):
            return False
        if (proof.get('release_id') != release.get('release_id') or
                proof.get('artifact_sha256') != release.get('artifact_sha256') or
                proof.get('plan_sha256') != release.get('plan_sha256') or
                proof.get('image') != release.get('artifact', {}).get('image')):
            return False
        if system:
            # A system merge counts only for the operator approval that asked for it, by the registered identity.
            approval = release.get('approval') or {}
            policy = control.configured_pr_policy(document)
            if approval.get('invalidated') is not False or not control.system_proof_matches(release, proof, policy):
                return False
        try:
            fresh = observer().observe(service=document['service'], pr_number=proof['pr_number'],
                         source_tree_sha256=release['artifact']['source_tree_sha256'],
                         **({'merged_by': policy['merge_identity'], 'approval': approval} if system else {}))
            return all(proof.get(k, False if k == 'system_merge_observed' else None) == v for k, v in fresh.items())
        except Exception:
            return False

    control.merge_authorized = check
    control.merge_observer = observer

    def review(incident_id, body, actor):
        if not isinstance(body, MergeReview):
            body = MergeReview.model_validate(body)
        control.require_store()
        # 원격 조회 동안 공용 DB 쓰기 잠금을 유지하지 않는다.
        with control.store.read() as session:
            incident = control.get(session, incident_id)
            if incident.state not in ('awaiting_user_test', 'awaiting_prd_approval'):
                fail(409, 'merge_review_state_conflict', 'dev 검증이 끝난 버전만 병합을 확인할 수 있습니다.')
            release = control.matching_release(incident, body)
            if control.system_merge_release(release):
                fail(409, 'system_merge_review_forbidden', '시스템 병합으로 지정된 릴리스입니다.')
            service = incident.document['service']
            tree = release['artifact']['source_tree_sha256']
        try:
            proof = observer().observe(service=service, pr_number=body.pr_number, source_tree_sha256=tree)
        except MergeBlocked as exc:
            fail(409, str(exc), '등록 저장소에서 시험한 소스의 사람 병합을 확인하지 못했습니다.')
        except Exception:
            fail(503, 'merge_observation_unavailable', '병합 상태 조회를 완료하지 못했습니다.')
        with control.store.transaction() as session:
            incident = control.get(session, incident_id)
            if incident.state not in ('awaiting_user_test', 'awaiting_prd_approval'):
                fail(409, 'merge_review_state_conflict')
            current = control.matching_release(incident, body)
            if control.system_merge_release(current):
                fail(409, 'system_merge_review_forbidden', '시스템 병합으로 지정된 릴리스입니다.')
            if current['artifact']['source_tree_sha256'] != tree:
                fail(409, 'release_fingerprint_conflict')
            proof.update(release_id=body.release_id, artifact_sha256=body.artifact_sha256,
                         plan_sha256=body.plan_sha256, image=body.image, observed_at=control.clock(),
                         expires_at=control.clock() + 60)
            control.data(incident, 'merge_review', proof)
            control.event(session, incident, 'human_merge_observed', {
                'actor': actor['subject'], 'pr_number': body.pr_number, 'merge_commit': proof['merge_commit']})
            return {'incident_id': incident_id, 'state': incident.state, 'merge_review': proof}

    control.review_merge = review
    # FastAPI resolves annotation using globals; use the actual type on the function below.
    def endpoint(incident_id: str, body: MergeReview, request: Request, authorization: str | None = Header(default=None)):
        actor = human_actor(request, 'prd-approver') if human_actor else identities.authenticate(authorization, 'prd-approver')
        return review(incident_id, body, actor)
    endpoint.__annotations__['body'] = MergeReview
    endpoint.__annotations__['request'] = Request
    app.post('/api/application/v1/incidents/{incident_id}/review-merge')(endpoint)
