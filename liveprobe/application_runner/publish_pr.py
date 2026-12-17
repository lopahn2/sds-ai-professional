"""Source-account-only PR publication of an already tested artifact, and its merge after operator approval.

No Kubernetes, incident API, model or main push transport exists here. Policy v1 never merges; policy v2
(`pr-policy/v2`, 2026-11-28) lets the server queue one merge of an approved PR, which is checked against the expected
head and base before a single REST merge pinned to the approved head. An uncertain remote write is reconciled by reads,
never sent again automatically.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .profiles import Registry, digest
from .source import safe_path, source_files
from .worker import durable_write

HEX = re.compile(r'^[a-f0-9]{64}$')
COMMIT = re.compile(r'^[a-f0-9]{40}$')
PR_ACTION = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')


class PRWriteError(ValueError):
    def __init__(self, code, outcome):
        super().__init__(code)
        self.outcome = outcome


class Publisher:
    def __init__(self, registry, state_root, provenance_root, *, execute=subprocess.run, artifacts_root=None,
                 repositories_file=None, write_guard=None):
        self.registry = registry
        self.root = Path(state_root).resolve()
        self.provenance = Path(provenance_root).resolve()
        self.artifacts = Path(artifacts_root).resolve() if artifacts_root else self.root / 'artifacts'
        self.execute = execute
        self.repositories_file = Path(repositories_file or registry.root / 'repositories.json')
        self.write_guard = write_guard if write_guard is not None else lambda: None

    @staticmethod
    def trusted_json(path):
        path = Path(path)
        if path.is_symlink():
            raise ValueError('publication_receipt_unsafe')
        stat = path.stat()
        if stat.st_uid != os.getuid() or stat.st_mode & 0o022 or stat.st_size > 4_000_000:
            raise ValueError('publication_receipt_unsafe')
        return json.loads(path.read_text())

    def run(self, args, cwd=None, *, write=False, accepted_statuses=()):
        # No inherited Git directory/config/exec redirection or alternate GitHub host.
        inherited = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env = {**inherited, 'GIT_TERMINAL_PROMPT': '0', 'GH_PROMPT_DISABLED': '1', 'GH_HOST': 'github.com',
               'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_ATTR_NOSYSTEM': '1', 'GIT_CONFIG_COUNT': '3',
               'GIT_CONFIG_KEY_0': 'core.hooksPath', 'GIT_CONFIG_VALUE_0': '/dev/null',
               'GIT_CONFIG_KEY_1': 'credential.helper', 'GIT_CONFIG_VALUE_1': '!gh auth git-credential',
               'GIT_CONFIG_KEY_2': 'commit.gpgsign', 'GIT_CONFIG_VALUE_2': 'false'}
        if write:
            self.write_guard()
        try:
            result = self.execute(args, cwd=cwd, env=env, text=True, capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            raise OSError('publication_transport_failed') from None
        if accepted_statuses:
            status = re.match(r'^HTTP/\S+ (\d{3})\b', result.stdout or '')
            if status and int(status[1]) in accepted_statuses:
                return int(status[1])
        if result.returncode != 0:
            raise OSError('publication_transport_failed')
        return result.stdout or ''

    @staticmethod
    def policy(records):
        """'human' (v1) or the v2 merge identity login; anything else is refused."""
        policy = records.get('pull_request_policy', {})
        if policy.get('auto_merge') is not False or policy.get('each_promotion_requires_confirmation') is not True:
            raise ValueError('publication_policy_invalid')
        if policy.get('schema') == 'pr-policy/v2':
            login = (policy.get('merge_identity') or {}).get('login', '')
            if (policy.get('merge') != 'system_after_operator_approval' or policy.get('merge_method') != 'squash'
                    or policy.get('operator_approval_required_before_merge') is not True
                    or policy.get('base_enforcement') != 'protected_up_to_date'
                    or not re.fullmatch(r'[A-Za-z0-9-]{1,39}', login)):
                raise ValueError('publication_policy_invalid')
            return {'mode': 'system', 'merge_identity': login}
        if policy.get('human_merge_required_before_prd') is not True:
            raise ValueError('publication_policy_invalid')
        return {'mode': 'human', 'merge_identity': None}

    def repository_binding(self, service, expected=None):
        """Validate and return the policy and destination from one file snapshot."""
        records = json.loads(self.repositories_file.read_text())
        policy = self.policy(records)
        if expected is not None and policy['mode'] != 'system':
            raise ValueError('merge_not_allowed_by_policy')
        matches = [(name, record) for name, record in records.get('systems', {}).items()
                   if service in record.get('services', {})]
        if len(matches) != 1:
            raise ValueError('publication_service_unregistered')
        _, record = matches[0]
        repo = record.get('repository', '')
        subdir = record['services'][service].get('source_subdir', '.')
        if (not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo) or
                record.get('url') != 'https://github.com/' + repo or record.get('base_branch') != 'main' or
                (subdir != '.' and (subdir.startswith('/') or any(p in ('', '.', '..') or p.startswith('.')
                                                                          for p in subdir.split('/'))))):
            raise ValueError('publication_repository_invalid')
        binding = {**policy, 'repository': repo, 'base_branch': 'main', 'source_subdir': subdir}
        if expected is not None and binding != expected:
            raise ValueError('merge_policy_mismatch')
        return binding

    def api(self, path):
        raw = self.run(['gh', 'api', '--hostname', 'github.com', path])
        try:
            result = json.loads(raw)
        except ValueError:
            raise OSError('publication_transport_failed') from None
        if not isinstance(result, dict):
            raise OSError('publication_transport_failed')
        return result

    def system_binding(self, service, expected=None):
        binding = self.repository_binding(service, expected)
        if binding['mode'] != 'system':
            raise ValueError('merge_not_allowed_by_policy')
        return binding

    def verify_system_binding(self, service, binding):
        self.system_binding(service, binding)
        if self.api('user').get('login') != binding['merge_identity']:
            raise ValueError('merge_identity_mismatch')
        try:
            protection = self.api(f'/repos/{binding["repository"]}/branches/main/protection')
        except (OSError, ValueError):
            raise ValueError('merge_base_protection_unverified') from None
        checks = protection.get('required_status_checks') or {}
        reviews = protection.get('required_pull_request_reviews')
        if (checks.get('strict') is not True or not (checks.get('checks') or checks.get('contexts'))
                or not isinstance(reviews, dict) or any((reviews.get('bypass_pull_request_allowances') or {}).values())
                or (protection.get('enforce_admins') or {}).get('enabled') is not True
                or (protection.get('allow_force_pushes') or {}).get('enabled') is not False
                or (protection.get('allow_deletions') or {}).get('enabled') is not False):
            raise ValueError('merge_base_protection_unverified')

    def prepared(self, service, artifact_key):
        if not HEX.fullmatch(artifact_key):
            raise ValueError('publication_artifact_invalid')
        profile = self.registry.get(service)
        result = self.trusted_json(self.artifacts / (artifact_key + '.json'))
        artifact, tests = result.get('artifact', {}), result.get('tests', {})
        fields = ('image', 'source_snapshot_id', 'diff_sha256', 'source_tree_sha256', 'build_receipt_sha256')
        if (result.get('ok') is not True or set(artifact) != set(fields) or
                artifact_key != digest({key: artifact[key] for key in fields}) or
                any(not HEX.fullmatch(str(artifact[key])) for key in fields if key != 'image') or
                not all(tests.get(k) is True for k in ('before_failed', 'after_passed', 'regression_executed')) or
                type(tests.get('total')) is not int or tests['total'] < 1 or type(tests.get('failed')) is not int or tests['failed'] != 0 or
                not HEX.fullmatch(artifact['source_snapshot_id'])):
            raise ValueError('publication_tested_artifact_required')
        source = self.trusted_json(self.root / 'snapshots' / (artifact['source_snapshot_id'] + '.json'))
        if (source.get('id') != artifact['source_snapshot_id'] or source.get('profile_id') != profile['id'] or
                source.get('provenance_verified') is not True or
                (source.get('base_commit') is not None and not COMMIT.fullmatch(str(source['base_commit']))) or
                digest({k: v for k, v in source.items() if k != 'id'}) != source['id'] or
                {name: digest(body.encode()) for name, body in source['files'].items()} != source['file_sha256']):
            raise ValueError('publication_git_source_proof_required')
        image = artifact['image']
        if not re.fullmatch(re.escape(profile['image_repository']) + r'@sha256:[a-f0-9]{64}', image):
            raise ValueError('publication_image_mismatch')
        proof = self.trusted_json(self.provenance / (service + '-' + image.rsplit(':', 1)[1] + '.json'))
        workspace = Path(proof['source_root'])
        if (not workspace.is_absolute() or workspace.is_symlink() or
                not workspace.resolve().is_relative_to(self.root / 'workspaces') or
                self.trusted_owner(workspace) is False or proof.get('image') != image or
                proof.get('profile_id') != profile['id'] or proof.get('provenance_kind') != 'local_build_receipt'):
            raise ValueError('publication_workspace_unsafe')
        files = source_files(workspace)
        hashes = {name: digest(body.encode()) for name, body in files.items()}
        receipt = self.trusted_json(workspace / '.application-receipt.json')
        # Builder runs added/changed regression tests against original production code first.
        # Its 'before' tree therefore includes the final test files, not just the original snapshot.
        test_prefix = profile['test_root'] + '/'
        expected_before = {**source['file_sha256'], **{name: value for name, value in hashes.items()
                                                      if name.startswith(test_prefix)}}
        if (hashes != proof.get('file_sha256') or digest(hashes) != artifact['source_tree_sha256'] or
                digest(receipt.get('build')) != artifact['build_receipt_sha256'] or
                digest(receipt.get('tests')) != tests.get('report_sha256') or
                receipt.get('source_integrity', {}).get('before_file_sha256') != expected_before or
                receipt.get('source_integrity', {}).get('after_file_sha256') != hashes or
                receipt.get('build', {}).get('manifest_observed') is not True or
                receipt['build'].get('image') != image or receipt['build'].get('source_tree_sha256') != artifact['source_tree_sha256']):
            raise ValueError('publication_receipt_conflict')
        return artifact, source, files

    @staticmethod
    def trusted_owner(workspace):
        owner = workspace / '.application-owner'
        if owner.is_symlink() or not owner.is_file():
            return False
        return owner.read_text() == workspace.name

    def observe(self, record):
        """Read-only reconciliation. No absent-branch/PR result authorizes another write."""
        repo, branch = record['repository'], record['branch']
        remote = self.run(['git', 'ls-remote', '--heads', 'https://github.com/' + repo,
                           'refs/heads/' + branch]).strip().split()
        if len(remote) != 2 or remote[0] != record['commit'] or remote[1] != 'refs/heads/' + branch:
            raise ValueError('publication_outcome_unknown')
        rows = json.loads(self.run(['gh', 'pr', 'list', '--repo', repo, '--head', branch, '--base', 'main',
                                   '--state', 'all', '--json', 'number,url,headRefOid,baseRefName,state']))
        if len(rows) != 1:
            raise ValueError('publication_outcome_unknown')
        pr = rows[0]
        allowed_states = ('OPEN',) if record.get('policy') else ('OPEN', 'MERGED')
        if (pr.get('headRefOid') != record['commit'] or pr.get('baseRefName') != 'main' or
                pr.get('state') not in allowed_states or type(pr.get('number')) is not int or not 0 < pr['number'] < 2**31 or
                pr.get('url') != f'https://github.com/{repo}/pull/{pr["number"]}'):
            raise ValueError('publication_pr_head_unconfirmed')
        return {**record, 'state': 'published', 'pr_number': pr['number'], 'pr_url': pr['url']}

    def publish(self, service, artifact_key, action_id, body=None, *, expected_policy=None, read_only=False):
        if not PR_ACTION.fullmatch(action_id):
            raise ValueError('publication_action_id_invalid')
        directory = self.root / 'publications'
        receipt = directory / (action_id + '.json')
        if read_only:
            # Another runner may have no local intent. GitHub alone cannot prove which tree it attempted to publish.
            if not receipt.is_file():
                raise PRWriteError('publication_outcome_unknown', 'unknown')
            saved = self.trusted_json(receipt)
            if (not expected_policy or saved.get('policy') != expected_policy or saved.get('artifact_key') != artifact_key
                    or saved.get('repository') != expected_policy.get('repository')
                    or saved.get('branch') != 'codex/liveprobe-' + action_id):
                raise PRWriteError('publication_outcome_unknown', 'unknown')
            observed = self.observe(saved)
            durable_write(receipt, observed)
            return observed
        binding = self.repository_binding(service, expected_policy)
        repo, subdir = binding['repository'], binding['source_subdir']
        policy = binding if binding['mode'] == 'system' else None
        artifact, source, files = self.prepared(service, artifact_key)
        fingerprint = digest({'service': service, 'artifact': artifact, 'action_id': action_id, 'repository': repo,
                              'source_subdir': subdir, 'base_commit': source['base_commit']})
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        descriptor = os.open(directory / (action_id + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if receipt.exists():
                saved = self.trusted_json(receipt)
                if saved.get('input_sha256') != fingerprint or saved.get('policy') != policy:
                    raise ValueError('publication_request_conflict')
                observed = self.observe(saved)
                durable_write(receipt, observed)
                return observed
            if policy is not None:
                self.verify_system_binding(service, policy)
            branch = 'codex/liveprobe-' + action_id
            work = directory / (action_id + '-repository')
            if work.exists() or work.is_symlink():
                raise ValueError('publication_workspace_exists')
            work.mkdir(mode=0o700)
            self.run(['git', 'init', '--quiet', '--template='], work)
            # Repository-controlled attributes must never invoke host filter programs.
            info = work / '.git' / 'info'
            info.mkdir(parents=True, exist_ok=True)
            (info / 'attributes').write_text('* -filter -diff -merge -text\n')
            self.run(['git', 'remote', 'add', 'origin', 'https://github.com/' + repo], work)
            self.run(['git', 'fetch', '--no-tags', 'origin', 'main'], work)
            current = self.run(['git', 'rev-parse', 'FETCH_HEAD'], work).strip()
            # A fixture-built image records no commit; then main's tree must equal the tested baseline exactly (below).
            if not COMMIT.fullmatch(current) or (source['base_commit'] is not None and current != source['base_commit']):
                raise ValueError('publication_base_main_changed')
            self.run(['git', 'checkout', '--detach', current], work)
            if work.is_symlink():
                raise ValueError('symlink_forbidden')
            target = work
            for part in Path(subdir).parts:
                target = target / part
                if target.is_symlink():
                    raise ValueError('symlink_forbidden')
            if not target.resolve().is_relative_to(work.resolve()):
                raise ValueError('path_escape')
            baseline = source_files(target)
            if {name: digest(content.encode()) for name, content in baseline.items()} != source['file_sha256']:
                raise ValueError('publication_repository_source_mismatch')
            for name, content in files.items():
                path = safe_path(target, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            if source_files(target) != files:
                raise ValueError('publication_source_tree_changed')
            changed = sorted(name for name in files if files[name] != baseline.get(name))
            if not changed:
                raise ValueError('publication_no_change')
            paths = [name if subdir == '.' else subdir + '/' + name for name in changed]
            self.run(['git', 'add', '--', *paths], work)
            self.run(['git', '-c', 'user.name=LiveProbe Source Runner', '-c', 'user.email=runner@liveprobe.local',
                      'commit', '--quiet', '-m', 'LiveProbe tested code action ' + action_id], work)
            commit = self.run(['git', 'rev-parse', 'HEAD'], work).strip()
            if not COMMIT.fullmatch(commit):
                raise ValueError('publication_commit_invalid')
            for name, content in files.items():
                git_path = name if subdir == '.' else subdir + '/' + name
                if self.run(['git', 'show', 'HEAD:' + git_path], work) != content:
                    raise ValueError('publication_commit_tree_changed')
            if self.run(['git', 'ls-remote', '--heads', 'https://github.com/' + repo, 'refs/heads/' + branch]).strip():
                raise ValueError('publication_branch_already_exists')
            record = {'input_sha256': fingerprint, 'state': 'write_intent', 'repository': repo,
                      'branch': branch, 'commit': commit, 'base_commit': current, 'artifact_key': artifact_key,
                      'source_tree_sha256': artifact['source_tree_sha256'], 'policy': policy}
            # Persist before the first remote write; never replay it after an uncertain response.
            durable_write(receipt, record)
            try:
                self.run(['git', 'push', '--force-with-lease=refs/heads/' + branch + ':', 'origin',
                          'HEAD:refs/heads/' + branch], work, write=True)
                text = (body if isinstance(body, str) and body.strip() else
                        '고정 산출물의 재현·회귀 시험을 통과했습니다. 사람이 검토·병합해야 합니다. 자동 병합하지 않습니다.')
                self.run(['gh', 'pr', 'create', '--repo', repo, '--base', 'main', '--head', branch,
                          '--title', 'LiveProbe 코드 조치 ' + action_id, '--body', text[:8000]], work, write=True)
            except (OSError, ValueError):
                # A read may prove both writes completed. Otherwise leave the intent intact.
                pass
            try:
                observed = self.observe(record)
            except (OSError, ValueError):
                raise PRWriteError('publication_outcome_unknown', 'unknown') from None
            durable_write(receipt, observed)
            return observed


    def merge(self, service, pr_number, head_commit, base_commit, action_id, *, expected_policy=None,
              artifact_key=None, source_tree_sha256=None, read_only=False):
        """Send a head-pinned merge once, using the receipt of this action's publication."""
        if (type(pr_number) is not int or not 0 < pr_number < 2**31 or not COMMIT.fullmatch(str(head_commit))
                or not COMMIT.fullmatch(str(base_commit)) or not PR_ACTION.fullmatch(action_id)):
            raise ValueError('merge_request_invalid')
        branch = 'codex/liveprobe-' + action_id
        if read_only:
            repo = (expected_policy or {}).get('repository', '')
            if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo):
                raise ValueError('merge_request_invalid')
            return self.observe_merge(repo, pr_number, head_commit, branch)
        policy = self.system_binding(service, expected_policy)
        repo = policy['repository']
        directory = self.root / 'publications'
        published = directory / (action_id + '.json')
        if not published.is_file():
            raise ValueError('merge_publication_receipt_required')
        record = self.trusted_json(published)
        if (not HEX.fullmatch(str(artifact_key)) or not HEX.fullmatch(str(source_tree_sha256)) or
                any(record.get(k) != v for k, v in {
                    'state': 'published', 'repository': repo, 'pr_number': pr_number, 'branch': branch,
                    'pr_url': f'https://github.com/{repo}/pull/{pr_number}', 'commit': head_commit,
                    'base_commit': base_commit, 'artifact_key': artifact_key,
                    'source_tree_sha256': source_tree_sha256, 'policy': policy,
                }.items())):
            raise ValueError('merge_publication_receipt_conflict')

        path = f'repos/{repo}/pulls/{pr_number}'
        receipt = directory / (action_id + '.merge.json')
        fingerprint = digest({'publication': record, 'policy': policy})
        descriptor = os.open(directory / (action_id + '.merge.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if receipt.exists():
                saved = self.trusted_json(receipt)
                if saved.get('input_sha256') != fingerprint:
                    raise ValueError('merge_request_conflict')
                return self.observe_merge(repo, pr_number, head_commit, branch)

            self.verify_system_binding(service, policy)
            pr = self.api(path)
            self.check_remote_pr(pr, repo, head_commit, branch)
            if pr.get('state') != 'open' or pr.get('merged') is not False:
                raise ValueError('merge_pr_changed')
            observed_base = (pr.get('base') or {}).get('sha')
            if not COMMIT.fullmatch(str(observed_base)):
                raise ValueError('merge_base_unavailable')
            if observed_base != base_commit:
                # GitHub cannot make a PR close conditional on its head and target.
                raise PRWriteError('merge_base_changed', 'not_written')
            if pr.get('mergeable') is False:
                raise ValueError('merge_blocked')

            intent = {'input_sha256': fingerprint, 'state': 'write_intent', 'repository': repo,
                      'pr_number': pr_number, 'head': head_commit}
            durable_write(receipt, intent)
            try:
                status = self.run(['gh', 'api', '--hostname', 'github.com', '--include', '--method', 'PUT',
                                   path + '/merge', '-f', 'merge_method=squash', '-f', 'sha=' + head_commit],
                                  write=True, accepted_statuses=(200, 405, 409, 422))
            except OSError:
                status = None
            if status in (405, 409, 422):
                # GitHub refused the write. An updated base after the precheck requires operator review.
                try:
                    current = self.api(path)
                    self.check_remote_pr(current, repo, head_commit, branch)
                    current_base = (current.get('base') or {}).get('sha')
                    moved = COMMIT.fullmatch(str(current_base)) and current_base != base_commit
                except OSError:
                    moved = False
                raise PRWriteError('merge_base_changed' if moved else 'merge_blocked', 'not_written')

            observed = self.observe_merge(repo, pr_number, head_commit, branch)
            durable_write(receipt, {**intent, **observed})
            return observed

    @staticmethod
    def check_remote_pr(pr, repo, head_commit, branch):
        target, head = pr.get('base') or {}, pr.get('head') or {}
        if target.get('ref') != 'main' or (target.get('repo') or {}).get('full_name') != repo:
            raise ValueError('merge_target_changed')
        if (head.get('sha') != head_commit or head.get('ref') != branch
                or (head.get('repo') or {}).get('full_name') != repo):
            raise ValueError('merge_pr_changed')

    def observe_merge(self, repo, pr_number, head_commit, branch):
        try:
            pr = self.api(f'repos/{repo}/pulls/{pr_number}')
            self.check_remote_pr(pr, repo, head_commit, branch)
        except OSError:
            raise PRWriteError('merge_outcome_unknown', 'unknown') from None
        except ValueError as exc:
            raise PRWriteError(str(exc), 'unknown') from None
        commit = pr.get('merge_commit_sha')
        if pr.get('state') != 'closed' or pr.get('merged') is not True or not COMMIT.fullmatch(str(commit or '')):
            raise PRWriteError('merge_outcome_unknown', 'unknown')
        return {'state': 'merged', 'pr_number': pr_number, 'merge_commit': commit}


def main(argv=None):
    parser = argparse.ArgumentParser(description='시험한 코드 조치의 PR만 게시 (병합·클러스터 변경 없음)')
    parser.add_argument('--repo-root', type=Path, required=True)
    parser.add_argument('--repositories-file', type=Path, default=os.getenv('APPLICATION_REPOSITORIES_FILE'))
    parser.add_argument('--state-dir', type=Path, required=True, help='source runner의 state/execution')
    parser.add_argument('--provenance-dir', type=Path, required=True)
    parser.add_argument('--service', required=True)
    parser.add_argument('--artifact-key', required=True)
    parser.add_argument('--action-id', required=True)
    parser.add_argument('--role', choices=('source',), required=True)
    args = parser.parse_args(argv)
    try:
        result = Publisher(Registry(args.repo_root), args.state_dir, args.provenance_dir,
                           repositories_file=args.repositories_file).publish(
            args.service, args.artifact_key, args.action_id)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        code = str(exc) if isinstance(exc, ValueError) and re.fullmatch(r'[a-z][a-z0-9_]{1,100}', str(exc)) else 'publication_failed'
        print(json.dumps({'ok': False, 'error': code}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
