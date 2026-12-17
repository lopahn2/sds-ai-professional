"""모델 transport만 바꿔 실제 durable 분석 coordinator를 검증한다."""
import copy
import importlib
import json
import unittest
from app.llm.codex_cli import LLMResult, Usage
from test_core_support import Harness, digest

CITATIONS = [{'ref': 'E1-order', 'quote': 'order failed'},
             {'ref': 'source:src/main.py', 'quote': 'return 1 / 0'}]
DIFF = '--- a/src/main.py\n+++ b/src/main.py\n@@ -1,2 +1,2 @@\n def run():\n-    return 1 / 0\n+    return 0\n--- /dev/null\n+++ b/tests/test_main.py\n@@ -0,0 +1,2 @@\n+def test_run():\n+    assert run() == 0\n'


class SyntheticTransport:
    name = 'synthetic-transport'

    def __init__(self, level=1, confidence=.95, citations=True, risk='low'):
        self.level, self.confidence, self.citations, self.risk = level, confidence, citations, risk
        self.calls = []

    def complete(self, role, prompt, schema, model, effort, timeout):
        self.calls.append({'role': role, 'prompt': prompt, 'schema': schema, 'model': model, 'effort': effort})
        citations = copy.deepcopy(CITATIONS) if self.citations else []
        if role == 'classifier':
            data = {'level': self.level, 'risk': self.risk, 'reason_ko': '앱 계산 오류',
                    'confidence': .95, 'citations': citations}
        elif role == 'patch':
            data = {'source_snapshot_id': 'snapshot-one', 'diff': DIFF,
                    'summary_ko': '0 나눗셈 제거', 'risk_ko': '동작 확인 필요',
                    'tests_added': ['tests/test_main.py::test_run'], 'code_refs': ['src/main.py']}
        elif role in ('critic', 'verifier'):
            data = {'accepted': True, 'confidence': self.confidence, 'unresolved': [],
                    'summary_ko': '원인·수정 가능성 확인', 'citations': citations}
        else:
            data = {'summary_ko': '0으로 나누는 코드', 'confidence': self.confidence,
                    'fixable': True, 'unresolved': [], 'citations': citations}
        return LLMResult(text=json.dumps(data), data=data, usage=Usage(input_tokens=10, output_tokens=20),
                         provider=self.name, model=model, effort=effort)


class CoreAnalysisTests(unittest.TestCase):
    def test_missing_controller_contract_uses_registered_service_and_test_root(self):
        from pathlib import Path
        from app.application.catalog import Catalog
        from app.application.settings import ApplicationSettings
        root = Path(__file__).resolve().parents[2] / 'deploy' / 'samsung'
        catalog = Catalog(ApplicationSettings(catalog_file=str(root / 'system-catalog.json'),
                                               profiles_file=str(root / 'application-profiles.json')))
        expected = {'order': ('src/test/java/io/liveprobe/target/order/OrderControllerTest.java', 'orderable'),
                    'catalog': ('tests/test_business.py', '상품 상세'),
                    'payment': ('tests/test_business.py', '결제 ID'),
                    'notification': ('tests/test_business.py', 'queue_depth'),
                    'delivery': ('test/index.js', 'delayed=true')}
        for service, (path, predicate) in expected.items():
            requirement = catalog.missing_controller_test(service)
            self.assertEqual(requirement['profile_id'], catalog.profiles[service]['id'])
            self.assertEqual(requirement['test_file'], path)
            self.assertTrue(requirement['test_cases'])
            self.assertIn(predicate, ' '.join(requirement['expectations_ko']))
        self.assertIsNone(catalog.missing_controller_test('inventory'))
        catalog.profiles['catalog']['test_root'] = '../outside'
        self.assertIsNone(catalog.missing_controller_test('catalog'))

    def worker(self, h):
        try:
            importlib.import_module('app.application.worker')
        except ModuleNotFoundError:
            self.fail('실제 Application 분석 worker가 필요하다')
        return h.app.state.worker

    def test_real_worker_roles_and_patch_enqueue(self):
        provider = SyntheticTransport(level=2)
        h = Harness(provider)
        self.addCleanup(h.close)
        incident = h.seed_source()
        self.assertTrue(self.worker(h).run_once())
        detail = h.detail(incident)
        self.assertEqual(detail['state'], 'test_build_queued')
        self.assertEqual([c['role'] for c in provider.calls], ['classifier', 'analyst', 'specialist', 'critic', 'verifier', 'patch'])
        self.assertEqual([(c['model'], c['effort']) for c in provider.calls], [
            ('gpt-6-luna', 'low'), ('gpt-6.2-sol', 'medium'), ('gpt-6.2-sol', 'medium'),
            ('gpt-6.2-astra', 'high'), ('gpt-6.2-sol', 'medium'), ('gpt-6.2-sol', 'medium')])
        self.assertTrue(all('synthetic-sensitive-value' not in c['prompt'] for c in provider.calls))
        job = h.claim(['test_build'])
        self.assertEqual(job['payload']['patch']['source_snapshot_id'], 'snapshot-one')
        self.assertEqual(job['payload']['patch']['tests_added'], ['tests/test_main.py::test_run'])
        self.assertTrue(detail['data']['analysis']['roles'])
        self.assertFalse(self.worker(h).run_once())

    def test_node_regression_names_are_corrected_before_any_build_job(self):
        invalid_test = ('--- /dev/null\n+++ b/test/repair.js\n@@ -0,0 +1,2 @@\n'
                        '+const name = "restore the profile";\n+test(name, () => assertHealthy());\n')
        valid_test = ('--- /dev/null\n+++ b/test/repair.js\n@@ -0,0 +1 @@\n'
                      '+test("restore the profile", () => assertHealthy());\n')

        class NodePatch(SyntheticTransport):
            def complete(self, role, prompt, schema, model, effort, timeout):
                result = super().complete(role, prompt, schema, model, effort, timeout)
                if role == 'patch':
                    source_edit, _ = DIFF.split('--- /dev/null', 1)
                    result.data['diff'] = source_edit + (valid_test if 'patch_node_test_not_declared' in prompt else invalid_test)
                    result.data['tests_added'] = ['test/repair.js::restore the profile']
                return result

        provider = NodePatch()
        h = Harness(provider)
        self.addCleanup(h.close)
        self.worker(h).control.catalog.profiles['order']['test_root'] = 'test'
        incident = h.seed_source()
        self.assertTrue(self.worker(h).run_once())
        self.assertEqual(h.detail(incident)['state'], 'test_build_queued')
        calls = [call for call in provider.calls if call['role'] == 'patch']
        self.assertEqual(len(calls), 2)
        self.assertIn('replace dynamic test names', calls[-1]['prompt'])
        job = h.claim(['test_build'])
        self.assertTrue(job['payload']['patch']['diff'].endswith(valid_test))
        self.assertIsNone(h.claim(['test_build']))

    def test_a_git_header_of_a_new_file_without_its_mode_line_is_stripped(self):
        """Closing-86: a model wrote "diff --git" before a new test file with no "new file mode" line. The header
        stayed in the diff, and the runner's parser refused the whole patch with invalid_hunk_line."""
        import tempfile
        from pathlib import Path
        from app.application.worker import _strip_git_text_file_headers
        from liveprobe.application_runner.source import parse_patch
        header = 'diff --git a/tests/test_main.py b/tests/test_main.py\n'
        new_file = '--- /dev/null\n+++ b/tests/test_main.py\n'
        self.assertEqual(DIFF.count(new_file), 1)
        bare = DIFF.replace(new_file, header + new_file)
        indexed = DIFF.replace(new_file, header + 'index 0000000..bbbbbbb\n' + new_file)
        moded = DIFF.replace(new_file, header + 'new file mode 100644\n' + new_file)
        for written in (bare, indexed, moded):
            with self.subTest(written=written):
                self.assertNotEqual(written, DIFF)
                self.assertEqual(_strip_git_text_file_headers(written), DIFF)
        # What the runner does with each form: the header left in place is a hunk line it cannot read.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'src').mkdir()
            (root / 'src/main.py').write_text('def run():\n    return 1 / 0\n')
            with self.assertRaisesRegex(ValueError, '^invalid_hunk_line$'):
                parse_patch(bare, root, 'tests')
            changes = parse_patch(_strip_git_text_file_headers(bare), root, 'tests')
            self.assertEqual(set(changes), {'src/main.py', 'tests/test_main.py'})
            self.assertEqual(changes, parse_patch(DIFF, root, 'tests'))
        # Still kept, as before: the header of another file, a mode line followed by an existing file's section, an
        # executable mode, and a header whose file section does not follow.
        other = DIFF.replace(new_file, 'diff --git a/tests/other.py b/tests/other.py\n' + new_file)
        renamed = DIFF.replace(new_file, 'diff --git a/tests/old_main.py b/tests/test_main.py\n' + new_file)
        existing = 'diff --git a/src/main.py b/src/main.py\nnew file mode 100644\n' + DIFF
        executable = moded.replace('new file mode 100644', 'new file mode 100755')
        detached = DIFF.replace(new_file, header + '\n' + new_file)
        for kept in (other, renamed, existing, executable, detached):
            with self.subTest(kept=kept):
                self.assertEqual(_strip_git_text_file_headers(kept), kept)
        # The whole intake: the patch the worker queues for the build is the plain diff.
        from app.application.safety import text_sha
        from app.application.worker import validate_patch
        source = {'id': 'snapshot-one', 'files': {'src/main.py': 'def run():\n    return 1 / 0\n'}}
        patch = {'source_snapshot_id': 'snapshot-one', 'diff': bare, 'summary_ko': '0 나눗셈 제거',
                 'risk_ko': '동작 확인 필요', 'tests_added': ['tests/test_main.py::test_run'],
                 'code_refs': ['src/main.py']}
        queued = validate_patch(patch, source, 'tests')
        self.assertEqual((queued['diff'], queued['diff_sha256']), (DIFF, text_sha(DIFF)))

    def test_a_diff_the_runner_cannot_read_allows_one_patch_revision(self):
        """Closing-86: a stray line inside a hunk (invalid_hunk_line) or before the first file header
        (patch_header_required) is a format slip like invalid_hunk. It gets the one revision, with a hint that names
        the format, and a second failure still hands the incident off."""
        for code in ('invalid_hunk_line', 'patch_header_required'):
            with self.subTest(code=code):
                provider = SyntheticTransport()
                h = Harness(provider)
                self.addCleanup(h.close)
                incident = h.seed_source()
                self.assertTrue(self.worker(h).run_once())
                job = h.claim(['test_build'])
                failure = {'ok': False, 'write_outcome': 'not_written', 'error': code}

                self.assertEqual(h.report(job, failure).status_code, 200)
                detail = h.detail(incident)
                self.assertEqual(detail['state'], 'analysis_queued')
                self.assertEqual([row['reason'] for row in detail['data']['patch_revisions']], [code])
                call_count = len(provider.calls)
                self.assertTrue(self.worker(h).run_once())
                self.assertEqual([call['role'] for call in provider.calls[call_count:]], ['patch'])
                prompt = provider.calls[-1]['prompt']
                for part in ('plain unified diff', 'diff --git', '--- /dev/null', 'single space', 'No newline'):
                    self.assertIn(part, prompt)
                self.assertNotIn('AutoCloseable', prompt)
                revised_job = h.claim(['test_build'])
                self.assertEqual(h.report(revised_job, failure).status_code, 200)
                self.assertEqual(h.detail(incident)['state'], 'handoff')
                self.assertIsNone(h.claim(['deploy']))

    def test_the_format_hint_is_given_for_a_format_slip_only(self):
        """Closing-86: another repairable failure keeps its own wording."""
        provider = SyntheticTransport()
        h = Harness(provider)
        self.addCleanup(h.close)
        incident = h.seed_source()
        self.assertTrue(self.worker(h).run_once())
        job = h.claim(['test_build'])
        self.assertEqual(h.report(job, {'ok': False, 'write_outcome': 'not_written',
                                        'error': 'hunk_count_mismatch'}).status_code, 200)
        self.assertEqual(h.detail(incident)['state'], 'analysis_queued')
        self.assertTrue(self.worker(h).run_once())
        self.assertNotIn('plain unified diff', provider.calls[-1]['prompt'])

    def test_a_write_of_unknown_outcome_is_not_revised_for_a_stray_hunk_line(self):
        """Closing-86 changes no other condition: a revision is asked only when nothing was written."""
        provider = SyntheticTransport()
        h = Harness(provider)
        self.addCleanup(h.close)
        incident = h.seed_source()
        self.assertTrue(self.worker(h).run_once())
        job = h.claim(['test_build'])
        self.assertEqual(h.report(job, {'ok': False, 'write_outcome': 'unknown',
                                        'error': 'invalid_hunk_line'}).status_code, 200)
        detail = h.detail(incident)
        self.assertEqual(detail['state'], 'handoff')
        self.assertNotIn('patch_revisions', detail['data'])

    def test_generated_java_test_compile_failure_allows_one_patch_revision(self):
        provider = SyntheticTransport()
        h = Harness(provider)
        self.addCleanup(h.close)
        incident = h.seed_source()
        self.assertTrue(self.worker(h).run_once())
        job = h.claim(['test_build'])
        failure = {'ok': False, 'write_outcome': 'not_written', 'error': 'java_test_compile_failed'}

        self.assertEqual(h.report(job, failure).status_code, 200)
        self.assertEqual(h.detail(incident)['state'], 'analysis_queued')
        call_count = len(provider.calls)
        self.assertTrue(self.worker(h).run_once())
        self.assertEqual([call['role'] for call in provider.calls[call_count:]], ['patch'])
        self.assertIn('AutoCloseable', provider.calls[-1]['prompt'])
        revised_job = h.claim(['test_build'])
        self.assertEqual(h.report(revised_job, failure).status_code, 200)
        self.assertEqual(h.detail(incident)['state'], 'handoff')
        self.assertIsNone(h.claim(['deploy']))

    def test_native_post_patch_failure_reuses_analysis_and_preserves_tests(self):
        failure_id = 'tests/test_compat.py::test_contract'
        regression_id = 'tests/test_main.py::test_run'
        original_failure = {'id': failure_id, 'file': 'tests/test_compat.py', 'phase': 'after', 'status': 'failed'}

        class RevisingTransport(SyntheticTransport):
            def __init__(self, scenario):
                super().__init__()
                self.scenario = scenario

            def complete(self, role, **kwargs):
                result = super().complete(role, **kwargs)
                if role == 'patch' and 'after_not_passed' in kwargs['prompt']:
                    result.data['diff'] = DIFF.replace('+    return 0\n', '+    return int(0)\n')
                    if self.scenario == 'changed_test':
                        result.data['diff'] = result.data['diff'].replace('assert run() == 0', 'assert True')
                    if self.scenario == 'unchanged_diff':
                        result.data['diff'] = DIFF
                return result

        for scenario in ('pass', 'skip', 'repeat_failure', 'changed_test', 'unchanged_diff', 'unknown_write', 'no_failure_row'):
            with self.subTest(scenario=scenario):
                provider = RevisingTransport(scenario)
                h = Harness(provider)
                try:
                    incident = h.seed_source()
                    worker = self.worker(h)
                    self.assertTrue(worker.run_once())
                    job = h.claim(['test_build'])
                    failed = {'ok': False, 'write_outcome': 'unknown' if scenario == 'unknown_write' else 'not_written',
                              'error': 'after_not_passed', 'tests': {'before_failed': True, 'after_passed': False,
                                  'regression_executed': True, 'total': 2, 'failed': 1, 'report_sha256': 'a' * 64,
                                  'executed_tests': [
                                      {'id': regression_id, 'file': 'tests/test_main.py', 'phase': 'before', 'status': 'failed'},
                                      {'id': regression_id, 'file': 'tests/test_main.py', 'phase': 'after', 'status': 'passed'},
                                  ]}}
                    if scenario != 'no_failure_row':
                        failed['tests']['executed_tests'].append({**original_failure, 'stdout': 'omitted-regression-raw-output'})
                    self.assertEqual(h.report(job, failed).status_code, 200)
                    if scenario in ('unknown_write', 'no_failure_row'):
                        self.assertEqual(h.detail(incident)['state'], 'handoff')
                        self.assertFalse(worker.run_once())
                        continue
                    detail = h.detail(incident)
                    self.assertEqual(detail['state'], 'analysis_queued')
                    self.assertEqual(detail['data']['patch_revisions'][0]['failed_tests'], [original_failure])
                    self.assertNotIn('release', detail['data'])
                    self.assertIsNone(h.claim(['deploy']))
                    call_count = len(provider.calls)
                    self.assertTrue(worker.run_once())
                    calls = provider.calls[call_count:]
                    self.assertEqual([call['role'] for call in calls], ['patch'])
                    self.assertIn(failure_id, calls[0]['prompt'])
                    self.assertNotIn('omitted-regression-raw-output', calls[0]['prompt'])
                    if scenario in ('changed_test', 'unchanged_diff'):
                        self.assertEqual(h.detail(incident)['error']['code'], 'patch_revision_invalid')
                        self.assertIsNone(h.claim(['test_build']))
                        continue
                    revised = h.claim(['test_build'])
                    if scenario == 'repeat_failure':
                        self.assertEqual(h.report(revised, failed).status_code, 200)
                        self.assertEqual(h.detail(incident)['state'], 'handoff')
                        self.assertFalse(worker.run_once())
                        continue
                    verified_tests = copy.deepcopy(failed['tests'])
                    verified_tests.update(after_passed=True, failed=0)
                    verified_tests['executed_tests'][-1] = {**original_failure, 'status': 'skipped' if scenario == 'skip' else 'passed'}
                    artifact = {'image': 'local/order@sha256:' + '2' * 64, 'source_snapshot_id': 'snapshot-one',
                                'diff_sha256': revised['payload']['patch']['diff_sha256'],
                                'source_tree_sha256': 'b' * 64, 'build_receipt_sha256': 'c' * 64}
                    self.assertEqual(h.report(revised, {'ok': True, 'tests': verified_tests, 'artifact': artifact}).status_code, 200)
                    self.assertEqual(h.detail(incident)['state'], 'dev_targets_collecting' if scenario == 'pass' else 'handoff')
                    self.assertIsNone(h.claim(['deploy']))
                finally:
                    h.close()

    def test_sensitive_patch_is_discarded_and_only_one_fresh_candidate_is_allowed(self):
        marker = 'synthetic-regression-marker'

        class SensitiveCandidate(SyntheticTransport):
            def __init__(self, repeat):
                super().__init__()
                self.repeat = repeat

            def complete(self, role, **kwargs):
                result = super().complete(role, **kwargs)
                patch_calls = sum(call['role'] == 'patch' for call in self.calls)
                if role == 'patch' and (self.repeat or patch_calls == 1):
                    result.data['diff'] += f'+    password = "{marker}"\n'
                return result

        for repeats in (False, True):
            with self.subTest(repeats=repeats):
                provider = SensitiveCandidate(repeats)
                h = Harness(provider)
                self.addCleanup(h.close)
                incident = h.seed_source()
                self.assertTrue(self.worker(h).run_once())
                patches = [call for call in provider.calls if call['role'] == 'patch']
                self.assertEqual(len(patches), 2)
                self.assertIn('patch_contains_sensitive_material', patches[1]['prompt'])
                self.assertNotIn(marker, patches[1]['prompt'])
                detail = h.detail(incident)
                self.assertNotIn(marker, json.dumps(detail, ensure_ascii=False))
                if repeats:
                    self.assertEqual(detail['state'], 'handoff')
                    self.assertIsNone(h.claim(['test_build']))
                else:
                    self.assertEqual(detail['state'], 'test_build_queued')
                    self.assertEqual(h.claim(['test_build'])['payload']['patch']['diff'], DIFF)

    def test_worker_normalizes_text_patch_metadata_before_queuing_native_build(self):
        from app.application.worker import _normalize_hunk_counts
        from app.application.worker import _strip_git_text_file_headers
        from app.application.safety import text_sha

        first = '@@ -1,2 +1,2 @@'
        displaced = DIFF.replace(first, '@@ -1,1 +1,1 @@')
        displaced = 'diff --git a/src/main.py b/src/main.py\nindex aaaaaaa..bbbbbbb 100644\n' + displaced
        displaced = displaced.replace('--- /dev/null\n+++ b/tests/test_main.py',
                                      'diff --git a/tests/test_main.py b/tests/test_main.py\n'
                                      'new file mode 100644\n--- /dev/null\n+++ b/tests/test_main.py')
        displaced = displaced.replace('@@ -0,0 +1,2 @@', '@@ -0,0 +1,1 @@')
        unbalanced = DIFF.replace(first, '@@ -1,1 +1,2 @@')
        self.assertEqual(_normalize_hunk_counts(unbalanced), unbalanced)
        original = 'def run():\n    return 1 / 0\n'
        self.assertEqual(_normalize_hunk_counts(unbalanced, {'src/main.py': original}), DIFF)
        self.assertEqual(_normalize_hunk_counts(unbalanced, {'src/main.py': original.replace('1 / 0', '2 / 0')}),
                         unbalanced)
        wrong_offset = unbalanced.replace('@@ -1,1 +1,2 @@', '@@ -2,1 +1,2 @@')
        self.assertEqual(_normalize_hunk_counts(wrong_offset, {'src/main.py': original}), wrong_offset)
        self.assertEqual(_normalize_hunk_counts(DIFF), DIFF)
        unsupported = displaced.replace('new file mode 100644', 'new file mode 100755')
        self.assertIn('new file mode 100755', _strip_git_text_file_headers(unsupported))
        renamed = 'diff --git a/src/other.py b/src/main.py\n' + DIFF
        self.assertEqual(_strip_git_text_file_headers(renamed), renamed)

        class WrongContextCount(SyntheticTransport):
            def __init__(self, diff):
                super().__init__()
                self.diff = diff

            def complete(self, role, **kwargs):
                result = super().complete(role, **kwargs)
                if role == 'patch':
                    result.data['diff'] = self.diff
                return result

        for diff in (displaced, unbalanced):
            with self.subTest(diff=diff):
                provider = WrongContextCount(diff)
                h = Harness(provider)
                self.addCleanup(h.close)
                incident = h.seed_source()
                self.assertTrue(self.worker(h).run_once())
                self.assertEqual(sum(call['role'] == 'patch' for call in provider.calls), 1)
                detail = h.detail(incident)
                self.assertEqual(detail['state'], 'test_build_queued')
                self.assertEqual(detail['data']['analysis']['roles'][-1]['result']['diff'], diff)
                queued = h.claim(['test_build'])['payload']['patch']
                self.assertEqual(queued['diff'], DIFF)
                self.assertEqual(queued['diff_sha256'], text_sha(DIFF))

    def test_low_confidence_and_uncited_analysis_cannot_build(self):
        for kwargs in ({'confidence': .2}, {'citations': False}):
            with self.subTest(kwargs=kwargs):
                provider = SyntheticTransport(**kwargs)
                h = Harness(provider)
                self.addCleanup(h.close)
                incident = h.seed_source()
                self.worker(h).run_once()
                if 'confidence' in kwargs:
                    self.assertEqual(h.detail(incident)['state'], 'collecting')
                    self.assertEqual(h.report(h.claim(['collect']), h.collect()).status_code, 200)
                self.assertEqual(h.detail(incident)['state'], 'awaiting_operator')
                self.assertTrue(h.claim(['test_build', 'deploy']) is None)
                self.assertFalse(any(c['role'] == 'patch' for c in provider.calls))

    def test_prompt_keeps_citable_observations_and_distinct_log_context(self):
        provider = SyntheticTransport()
        h = Harness(provider)
        self.addCleanup(h.close)
        incident = h.create()
        collection = h.collect()
        duplicate = {k: v for k, v in collection['evidence'][0].items() if k not in ('id', 'source', 'quality')}
        earlier = {**duplicate, 'observed_at': '2030-03-17T17:46:39Z'}
        collection['logs'].extend([duplicate, earlier])
        self.assertEqual(h.report(h.claim(['collect']), collection).status_code, 200)
        self.assertEqual(h.report(h.claim(['source']), h.source()).status_code, 200)
        self.assertTrue(self.worker(h).run_once())
        prompt = provider.calls[0]['prompt'].split('\nRole: classifier\n', 1)[1]
        context, _ = json.JSONDecoder().raw_decode(prompt)
        self.assertEqual(context['collection']['evidence'], collection['evidence'])
        self.assertEqual(context['collection']['logs'][1:], [earlier])
        self.assertEqual(len(context['collection']['logs']), 2)
        self.assertNotIn('synthetic-sensitive-value', prompt)
        self.assertEqual(h.detail(incident)['data']['collection']['logs'][1:], [duplicate, earlier])

    def test_cached_prompt_keeps_exact_bytes_for_new_roles_and_citation_retries(self):
        from app.application.safety import scrub
        from app.application.worker import _prompt_context

        pinned = {'source_snapshot': {'id': 'snapshot-one', 'profile_id': 'order', 'path_index': ['src/main.py']},
                  'collection': {'evidence': [{'id': 'E1', 'text': 'payload token=synthetic-only'}]}}
        prepared = scrub(pinned)
        for dynamic in ({}, {'analyst': {'citations': CITATIONS}},
                        {'prior_review': {'source_excerpts': [{'ref': 'E1', 'quote': 'payload'}]}}):
            context = {**pinned, **dynamic}
            self.assertEqual(_prompt_context(context, prepared),
                             json.dumps(scrub(context), ensure_ascii=False, sort_keys=True))

    def test_prompt_serializer_rejects_snapshot_files_even_when_nested_or_prepared(self):
        from app.application.worker import AnalysisBlocked, _prompt_context

        bulk = {'source_snapshot': {'id': 'snapshot-one', 'profile_id': 'order',
                                    'path_index': ['src/main.py'], 'files': {'src/main.py': 'private source'}}}
        for context, prepared in ((bulk, {}), ({}, bulk), ({'history': [{'data': bulk}]}, {})):
            with self.subTest(context=context, prepared=prepared), self.assertRaises(AnalysisBlocked) as blocked:
                _prompt_context(context, prepared)
            self.assertEqual(blocked.exception.code, 'analysis_source_context_invalid')

    def test_order_size_pin_sends_only_entry_excerpts_and_path_index_to_every_role(self):
        provider = SyntheticTransport()
        h = Harness(provider)
        self.addCleanup(h.close)
        incident = h.create()
        collection = h.collect()
        source = h.source()
        snapshot = source['source_snapshot']
        snapshot['files']['src/main.py'] += '# order-tail-marker\n' * 9100
        snapshot['files']['src/internal.py'] = '# never-requested-marker\n' * 1000
        snapshot['files']['pyproject.toml'] = '[project]\nname = "order-fixture"\n'
        snapshot['file_sha256'] = {path: digest(body) for path, body in snapshot['files'].items()}
        self.assertGreaterEqual(sum(map(len, snapshot['files'].values())), 190000)
        self.assertEqual(h.report(h.claim(['collect']), collection).status_code, 200)
        self.assertEqual(h.report(h.claim(['source']), source).status_code, 200)
        self.assertTrue(self.worker(h).run_once())
        self.assertEqual(h.detail(incident)['state'], 'test_build_queued')
        self.assertEqual(provider.calls[-1]['role'], 'patch')
        for call in provider.calls:
            with self.subTest(role=call['role']):
                prompt = call['prompt']
                payload = json.JSONDecoder().raw_decode(prompt.split(f"\nRole: {call['role']}\n", 1)[1])[0]
                self.assertLess(len(prompt), 15000)
                self.assertEqual(payload['source_snapshot'], {
                    'id': 'snapshot-one', 'profile_id': 'order', 'path_index': sorted(snapshot['files']),
                })
                self.assertEqual(payload['source_reads'], [])
                [frame] = [entry for entry in payload['entry_points'] if entry['kind'] == 'stack_frame']
                self.assertEqual((frame['path'], frame['line']), ('src/main.py', 2))
                self.assertIn('return 1 / 0', frame['excerpt'])
                self.assertNotIn('never-requested-marker', prompt)
                self.assertNotIn('# order-tail-marker\n' * 5, frame['excerpt'])
        self.assertEqual(h.claim(['test_build'])['payload']['source_snapshot'], {'id': 'snapshot-one'})

    def test_on_demand_read_gates_patch_and_reports_the_exact_range_and_hash(self):
        path = 'src/internal.py'
        body = 'def correction():\n    return 7\n# never-requested-line\n'
        edit = f'--- a/{path}\n+++ b/{path}\n@@ -1,2 +1,2 @@\n def correction():\n-    return 7\n+    return 8\n'
        read_ref = f'source:{path}:1-2'

        class SourceTransport(SyntheticTransport):
            def __init__(self, request_read):
                super().__init__()
                self.request_read = request_read

            def complete(self, role, prompt, **kwargs):
                result = super().complete(role, prompt, **kwargs)
                context = json.JSONDecoder().raw_decode(prompt.split(f'\nRole: {role}\n', 1)[1])[0]
                if role == 'analyst' and self.request_read:
                    if not context['source_reads']:
                        result.data['read_files'] = [{'path': path, 'start_line': 1, 'end_line': 2}]
                    else:
                        result.data['citations'].append({'ref': read_ref, 'quote': 'return 7'})
                if role == 'patch':
                    # Deliberately omit the file from code_refs. The actual diff must be checked.
                    result.data['diff'] += edit
                return result

        for request_read in (True, False):
            with self.subTest(request_read=request_read):
                provider = SourceTransport(request_read)
                h = Harness(provider)
                self.addCleanup(h.close)
                incident = h.create()
                self.assertEqual(h.report(h.claim(['collect']), h.collect()).status_code, 200)
                source = h.source()
                source['source_snapshot']['files'][path] = body
                source['source_snapshot']['file_sha256'][path] = digest(body)
                self.assertEqual(h.report(h.claim(['source']), source).status_code, 200)
                self.assertTrue(self.worker(h).run_once())
                detail = h.detail(incident)
                self.assertNotIn('return 7', provider.calls[0]['prompt'])
                self.assertTrue(all('never-requested-line' not in call['prompt'] for call in provider.calls))
                if request_read:
                    self.assertEqual(detail['state'], 'test_build_queued')
                    job = h.claim(['test_build'])
                    self.assertIn(edit, job['payload']['patch']['diff'])
                    self.assertIn(read_ref, job['payload']['patch']['source_refs'])
                    [read] = [event['data'] for event in self.worker(h).control.events(incident)
                              if event['kind'] == 'source_read' and event['data']['path'] == path]
                    self.assertEqual((read['phase'], read['start_line'], read['end_line'], read['file_sha256'], read['ref']),
                                     ('read_file', 1, 2, digest(body), read_ref))
                    self.assertNotIn('excerpt', read)
                else:
                    self.assertEqual(detail['error']['code'], 'patch_source_unread')
                    self.assertIsNone(h.claim(['test_build']))

    def test_last_resort_prompt_limit_opens_question_before_provider_call(self):
        from unittest.mock import patch

        provider = SyntheticTransport()
        h = Harness(provider)
        self.addCleanup(h.close)
        incident = h.seed_source()
        with patch('app.application.worker.PROMPT_LIMIT', 100):
            self.assertTrue(self.worker(h).run_once())
        detail = h.detail(incident)
        self.assertEqual(detail['state'], 'awaiting_operator')
        self.assertEqual(detail['data']['application_question']['code'], 'analysis_context_limit')
        self.assertEqual(provider.calls, [])

    def test_source_read_accepts_120_lines_and_clips_at_8000_characters(self):
        from app.source_investigation import read_file

        path = 'src/internal.py'
        line = '#' * 65 + '\n'
        first_range = line * 119 + '#' * 145 + '\n'
        long_line = '#' * 7999 + '\n'
        body = first_range + line + long_line + line
        snapshot = {'id': 'snapshot-one', 'files': {path: body}, 'file_sha256': {path: digest(body)}}

        read = read_file(snapshot, path, 1, 120)
        self.assertEqual((read['end_line'], read['excerpt']), (120, first_range))
        self.assertEqual(len(read['excerpt']), 8000)
        with self.assertRaisesRegex(ValueError, '^source_read_request_invalid$'):
            read_file(snapshot, path, 1, 121)
        clipped = read_file(snapshot, path, 122, 123)
        self.assertEqual((clipped['end_line'], clipped['excerpt']), (122, long_line))

    def test_source_read_rejects_outside_ranges_paths_and_attempt_budget(self):
        path = 'src/internal.py'
        body = '# Internal source line.\n' * 125

        class Reading(SyntheticTransport):
            def __init__(self, mode):
                super().__init__()
                self.mode = mode

            def complete(self, role, prompt, **kwargs):
                result = super().complete(role, prompt, **kwargs)
                if role != 'analyst':
                    return result
                context = json.JSONDecoder().raw_decode(prompt.split('\nRole: analyst\n', 1)[1])[0]
                count = len(context['source_reads'])
                if self.mode >= 3:
                    batch = min(4, 25 - count) if self.mode == 3 else 5
                    result.data['read_files'] = [
                        {'path': path, 'start_line': line, 'end_line': line}
                        for line in range(count + 1, count + batch + 1)
                    ]
                else:
                    start, end = [(1, 121), (126, 126), (1, 1)][self.mode]
                    result.data['read_files'] = [{'path': 'src/absent.py' if self.mode == 2 else path,
                                                  'start_line': start, 'end_line': end}]
                return result

        for mode, code in enumerate(('source_read_request_invalid', 'source_read_range_invalid',
                                     'source_read_path_not_pinned', 'source_read_budget_exhausted',
                                     'model_output_invalid')):
            with self.subTest(code=code):
                provider = Reading(mode)
                h = Harness(provider)
                self.addCleanup(h.close)
                incident = h.create()
                self.assertEqual(h.report(h.claim(['collect']), h.collect()).status_code, 200)
                source = h.source()
                source['source_snapshot']['files'][path] = body
                source['source_snapshot']['file_sha256'][path] = digest(body)
                self.assertEqual(h.report(h.claim(['source']), source).status_code, 200)
                self.assertTrue(self.worker(h).run_once())
                self.assertEqual(h.detail(incident)['data']['application_question']['code'], code)
                reads = [event['data'] for event in self.worker(h).control.events(incident)
                         if event['kind'] == 'source_read' and event['data']['path'] == path]
                self.assertEqual([read['start_line'] for read in reads], list(range(1, 25)) if mode == 3 else [])
                self.assertEqual(provider.calls[0]['schema']['properties']['read_files']['maxItems'], 4)
                self.assertIsNone(h.claim(['test_build']))

    def test_source_read_limits_follow_application_environment_settings(self):
        from unittest.mock import patch
        from app.application.settings import ApplicationSettings

        with patch.dict('os.environ', {'APPLICATION_SOURCE_READ_LINE_LIMIT': '3',
                                      'APPLICATION_SOURCE_READ_CHAR_LIMIT': '20',
                                      'APPLICATION_SOURCE_BATCH_LIMIT': '5',
                                      'APPLICATION_SOURCE_ATTEMPT_LIMIT': '5'}, clear=True):
            settings = ApplicationSettings.from_env()
        with patch.dict('os.environ', {'APPLICATION_SOURCE_ATTEMPT_LIMIT': '0'}, clear=True):
            with self.assertRaisesRegex(ValueError, '^source_attempt_limit must be a positive integer$'):
                ApplicationSettings.from_env()
        path = 'src/internal.py'
        line = '# comment\n'

        class Reading(SyntheticTransport):
            def __init__(self, oversized_range):
                super().__init__()
                self.oversized_range = oversized_range

            def complete(self, role, prompt, **kwargs):
                result = super().complete(role, prompt, **kwargs)
                if role == 'analyst':
                    context = json.JSONDecoder().raw_decode(prompt.split('\nRole: analyst\n', 1)[1])[0]
                    if self.oversized_range:
                        ranges = [(1, 4)]
                    elif not context['source_reads']:
                        ranges = [(start, start + 2) for start in range(1, 16, 3)]
                    else:
                        ranges = [(16, 16)]
                    result.data['read_files'] = [{'path': path, 'start_line': start, 'end_line': end}
                                                 for start, end in ranges]
                return result

        for oversized_range in (False, True):
            with self.subTest(oversized_range=oversized_range):
                provider = Reading(oversized_range)
                h = Harness(provider, source_read_line_limit=settings.source_read_line_limit,
                            source_read_char_limit=settings.source_read_char_limit,
                            source_batch_limit=settings.source_batch_limit,
                            source_attempt_limit=settings.source_attempt_limit)
                self.addCleanup(h.close)
                incident = h.create()
                self.assertEqual(h.report(h.claim(['collect']), h.collect()).status_code, 200)
                source = h.source()
                source['source_snapshot']['files'][path] = line * 16
                source['source_snapshot']['file_sha256'][path] = digest(line * 16)
                self.assertEqual(h.report(h.claim(['source']), source).status_code, 200)

                self.assertTrue(self.worker(h).run_once())
                code = 'source_read_request_invalid' if oversized_range else 'source_read_budget_exhausted'
                self.assertEqual(h.detail(incident)['data']['application_question']['code'], code)
                call = provider.calls[-1]
                self.assertEqual(call['schema']['properties']['read_files']['maxItems'], 5)
                self.assertIn('5 distinct path/start_line/end_line objects per request', call['prompt'])
                self.assertIn('3 inclusive lines and 20 characters per file range', call['prompt'])
                self.assertIn('The attempt can read up to 5 ranges', call['prompt'])
                context = json.JSONDecoder().raw_decode(call['prompt'].split('\nRole: analyst\n', 1)[1])[0]
                expected = [] if oversized_range else [(start, start + 1, line * 2) for start in range(1, 16, 3)]
                self.assertEqual([(read['start_line'], read['end_line'], read['excerpt'])
                                  for read in context['source_reads']], expected)

    def test_resumed_analysis_replays_previously_supplied_source_range(self):
        from dataclasses import replace
        from app.application.evidence_inquiry import read_source

        path = 'src/internal.py'
        body = ('#' * 69 + '\n') * 121
        provider = SyntheticTransport()
        h = Harness(provider, source_read_line_limit=121, source_read_char_limit=len(body))
        self.addCleanup(h.close)
        incident_id = h.create()
        self.assertEqual(h.report(h.claim(['collect']), h.collect()).status_code, 200)
        source = h.source()
        source['source_snapshot']['files'][path] = body
        source['source_snapshot']['file_sha256'][path] = digest(body)
        self.assertEqual(h.report(h.claim(['source']), source).status_code, 200)
        worker = self.worker(h)
        self.assertEqual(worker._claim()[0], incident_id)
        control = worker.control
        with control.store.transaction() as session:
            incident = control.get(session, incident_id)
            expected = read_source(control, session, incident, [
                {'path': path, 'start_line': 1, 'end_line': 121}
            ], 'analyst')
            control.data(incident, 'analysis_lease', {**incident.document['data']['analysis_lease'], 'until': h.now})
        control.settings = replace(h.settings, source_read_line_limit=1, source_read_char_limit=1)

        self.assertTrue(worker.run_once())
        self.assertEqual(h.detail(incident_id)['state'], 'test_build_queued')
        call = provider.calls[0]
        context = json.JSONDecoder().raw_decode(call['prompt'].split('\nRole: classifier\n', 1)[1])[0]
        self.assertEqual(context['source_reads'], expected)
        self.assertEqual(context['source_reads'][0]['excerpt'], body)

    def test_claim_returns_a_detached_view_of_the_pinned_source(self):
        h = Harness(SyntheticTransport())
        self.addCleanup(h.close)
        expected = h.source()['source_snapshot']['files']
        iid = h.seed_source()
        claimed_id, _, document = self.worker(h)._claim()
        self.assertEqual(claimed_id, iid)
        document['data']['source_snapshot']['files']['src/main.py'] = 'candidate-local-view'
        self.assertEqual(h.detail(iid)['data']['source_snapshot']['files'], expected)

    def test_citation_retry_names_rejected_refs_without_relaxing_the_verbatim_gate(self):
        class MisquotingTransport(SyntheticTransport):
            def __init__(self, correct_on_retry):
                super().__init__()
                self.correct_on_retry = correct_on_retry

            def complete(self, role, prompt, **kwargs):
                result = super().complete(role, prompt, **kwargs)
                if role == 'classifier':
                    payload = prompt.split('\nRole: classifier\n', 1)[1]
                    context, _ = json.JSONDecoder().raw_decode(payload)
                    prior = context.get('prior_review')
                    result.data['citations'] = (prior['source_excerpts'] if prior and self.correct_on_retry else [
                        {'ref': 'E1-order', 'quote': 'order was successful'},
                        {'ref': 'untrusted-not-a-source', 'quote': 'made up evidence'},
                        CITATIONS[1],
                    ])
                return result

        for corrected in (True, False):
            with self.subTest(corrected=corrected):
                provider = MisquotingTransport(corrected)
                h = Harness(provider)
                self.addCleanup(h.close)
                incident = h.seed_source()
                worker = self.worker(h)
                extra = {f'core:E{i}_observed': 'additional evidence' for i in range(1, 6)}
                with worker.control.store.transaction() as session:
                    worker.control.data(worker.control.get(session, incident), 'core_evidence', extra)
                self.assertTrue(worker.run_once())
                retried = provider.calls[1]['prompt'].split('\nRole: classifier\n', 1)[1]
                context, _ = json.JSONDecoder().raw_decode(retried)
                self.assertEqual(context['prior_review']['rejected_citations'], [
                    {'position': 1, 'ref': 'E1-order'}, {'position': 2, 'ref': None},
                ])
                self.assertEqual(context['prior_review']['source_excerpts'], CITATIONS[:1])
                valid_refs = context['prior_review']['valid_refs']
                expected = set(extra) | {row['id'] for row in context['collection']['evidence']}
                for entry in context['entry_points']:
                    if 'excerpt' in entry:
                        expected.update((entry['ref'], 'file_sha256:' + entry['path']))
                self.assertCountEqual(valid_refs, expected)
                self.assertIn('exactly as listed, including its core: or source: prefix', context['prior_review']['instruction'])
                self.assertNotIn('untrusted-not-a-source', retried)
                self.assertNotIn('order was successful', retried)
                detail = h.detail(incident)
                self.assertEqual(detail['data']['analysis']['roles'][0]['result']['citations'][0]['quote'],
                                 'order was successful')
                self.assertEqual(detail['state'], 'test_build_queued' if corrected else 'awaiting_operator')
                self.assertEqual(sum(call['role'] == 'classifier' for call in provider.calls), 2)
                self.assertEqual(bool(h.claim(['test_build'])), corrected)
                if not corrected:
                    self.assertEqual(detail['error']['code'], 'citation_not_grounded')

    def test_core_citations_bind_literal_prompt_quotes_and_record_canonical_refs(self):
        ref = 'core:E12_source'
        text = '{"setting.name": "zero"}'
        wire_quote = r'\"setting.name\": \"zero\"'

        class CoreTransport(SyntheticTransport):
            def complete(self, role, prompt, **kwargs):
                result = super().complete(role, prompt, **kwargs)
                if role != 'patch':
                    if wire_quote not in prompt:
                        raise AssertionError('expected the literal Core excerpt in the prompt')
                    result.data['citations'] = [{'ref': 'E12_source', 'quote': wire_quote}]
                    if role == 'analyst':
                        result.data['cause_candidates'] = [{'cause_ko': '관측 설정', 'evidence_refs': ['E12_source']}]
                return result

        h = Harness(CoreTransport())
        self.addCleanup(h.close)
        iid = h.seed_source()
        worker = self.worker(h)
        with worker.control.store.transaction() as session:
            worker.control.data(worker.control.get(session, iid), 'core_evidence', {ref: text})
        self.assertTrue(worker.run_once())
        detail = h.detail(iid)
        self.assertEqual(detail['state'], 'test_build_queued')
        data = detail['data']
        for role in data['analysis']['roles']:
            if role['role'] != 'patch':
                self.assertEqual(role['result']['citations'], [{'ref': ref, 'quote': wire_quote}])
        for check in data['claim_checks']:
            self.assertEqual(check['quotes'], [{'ref': ref, 'quote': wire_quote, 'verified': True,
                                                'unknown_ref': False, 'canonicalized_from': 'E12_source'}])
        self.assertTrue(any(c['accepted'] and c['evidence_refs'] == [ref] for c in data['claim_checks']))

    def test_citation_alias_never_overrides_an_exact_id_or_borrows_another_refs_text(self):
        from app.application.worker import AnalysisBlocked, AnalysisWorker

        evidence = {'E1': ['local evidence'], 'core:E1': ['core evidence'], 'source:E2': ['source evidence']}
        worker = AnalysisWorker(None)
        evidence.update({'core:E3': ['core evidence'], 'source:E3': ['source evidence']})
        for ref, quote in [('E1', 'core evidence'), ('E2', 'source evidence'), ('e1', 'local evidence'),
                           ('E3', 'core evidence')]:
            with self.subTest(ref=ref), self.assertRaises(AnalysisBlocked) as caught:
                worker._citations({'citations': [{'ref': ref, 'quote': quote}]}, evidence, {})
            self.assertEqual(caught.exception.rejected_citations, [(1, ref)])

    def test_python_worker_adds_a_specialist_for_independent_source_frames(self):
        fees = '  File "/fixture/src/main.py", line 12, in fees\n    1 / 0\nZeroDivisionError: zero divisor'
        receipt = '  File "/fixture/src/main.py", line 19, in receipt\nValueError: invalid amount format'
        unrelated = '  File "/fixture/dependency/format.py", line 19, in receipt\nValueError: invalid amount format'
        separator = '\nThe above exception was the direct cause of the following exception:\n'
        for traces, expected in (([fees, receipt], 2), ([fees, fees], 1),
                                 ([fees + separator + receipt], 1), ([fees, unrelated], 1)):
            with self.subTest(traces=traces):
                provider = SyntheticTransport(level=1)
                h = Harness(provider)
                self.addCleanup(h.close)
                incident = h.create()
                collection = h.collect()
                for index, trace in enumerate(traces, 2):
                    text = '\n'.join('2030-03-17T17:46:40.000Z ' + line for line in trace.splitlines())
                    collection['evidence'].append({**collection['evidence'][0], 'id': f'E{index}-order', 'text': text})
                self.assertEqual(h.report(h.claim(['collect']), collection).status_code, 200)
                self.assertEqual(h.report(h.claim(['source']), h.source()).status_code, 200)
                self.assertTrue(self.worker(h).run_once())
                detail = h.detail(incident)
                self.assertEqual(detail['state'], 'test_build_queued')
                routing = detail['data']['analysis_routing']
                self.assertEqual(routing['model_level'], 1)
                self.assertEqual(routing['effective_level'], expected)
                self.assertEqual(any(call['role'] == 'specialist' for call in provider.calls), expected == 2)
                if expected == 2:
                    self.assertEqual(routing['observed_exception_frames'],
                                     [['ValueError', 'src/main.py:19:receipt'], ['ZeroDivisionError', 'src/main.py:12:fees']])

    def test_unresolved_requires_new_scoped_observation_in_cause_and_independent_verifier(self):
        class Inquiring(SyntheticTransport):
            def complete(self, role, prompt, **kwargs):
                result = super().complete(role, prompt, **kwargs)
                if role in ('analyst', 'verifier'):
                    if '"review_evidence"' not in prompt:
                        result.data['unresolved'] = ['어떤 주문 입력이 실패했습니까?']
                    else:
                        import re
                        ref = re.search(r'followup:[a-f0-9]{64}', prompt).group()
                        result.data['citations'].append({'ref': ref, 'quote': 'quantity zero failed'})
                return result
        provider = Inquiring()
        h = Harness(provider)
        self.addCleanup(h.close)
        iid = h.seed_source()
        self.assertTrue(self.worker(h).run_once())
        job = h.claim(['collect'])
        self.assertEqual(job['payload']['purpose'], 'review_evidence')
        self.assertFalse(self.worker(h).run_once())
        outcome = h.collect()
        outcome['evidence'].append({**outcome['evidence'][0], 'text': 'quantity zero failed', 'id': 'E2-order'})
        self.assertEqual(h.report(job, outcome).status_code, 200)
        self.assertTrue(self.worker(h).run_once())
        detail = h.detail(iid)
        self.assertEqual(detail['state'], 'test_build_queued')
        data = detail['data']
        self.assertEqual(data['evidence_inquiry']['state'], 'reviewed')
        self.assertEqual(data['evidence_inquiry']['review_outcome'], 'patch_proposed')
        self.assertEqual(data['collection']['evidence'][0]['id'], 'E1-order')
        key = data['evidence_inquiry']['evidence_refs'][0]
        verified = next(r for r in data['analysis']['roles'] if r['role'] == 'verifier')
        self.assertTrue(any(x['ref'] == key for x in verified['result']['citations']))
        self.assertEqual(data['source_snapshot']['id'], 'snapshot-one')

    def test_fixability_uncertainty_can_request_one_observation_and_closes_with_evidence(self):
        class Unevaluable(SyntheticTransport):
            def complete(self, role, prompt, **kwargs):
                result = super().complete(role, prompt, **kwargs)
                if role in ('analyst', 'verifier'):
                    if role == 'analyst':
                        result.data['fixable'] = False
                    if role == 'analyst' and '"review_evidence"' not in prompt:
                        result.data['unresolved'] = ['실패 시점의 주문 수량은 무엇입니까?']
                    else:
                        import re
                        ref = re.search(r'followup:[a-f0-9]{64}', prompt).group()
                        result.data['citations'].append({'ref': ref, 'quote': 'quantity zero failed'})
                return result

        for expires in (False, True):
            with self.subTest(expires=expires):
                provider = Unevaluable()
                h = Harness(provider)
                self.addCleanup(h.close)
                iid = h.seed_source()
                self.assertTrue(self.worker(h).run_once())
                job = h.claim(['collect'])
                self.assertEqual(job['payload']['purpose'], 'review_evidence')
                self.assertIsNone(h.claim(['source', 'test_build', 'deploy']))
                followup = h.collect()
                followup['evidence'].append({**followup['evidence'][0], 'text': 'quantity zero failed', 'id': 'E2-order'})
                self.assertEqual(h.report(job, followup).status_code, 200)
                original = h.detail(iid)['data']['evidence_inquiry']
                self.assertEqual(original['state'], 'reviewing')
                self.assertEqual(len(original['evidence_refs']), 1)
                if expires:
                    h.now += 901
                self.assertEqual(self.worker(h).run_once(), not expires)
                detail = h.detail(iid)
                state = 'awaiting_operator' if expires else 'handoff'
                self.assertEqual(detail['state'], state)
                expected = 'additional_observation_exhausted' if expires else 'application_fix_not_supported'
                final = detail['data']['evidence_inquiry']
                self.assertEqual((final['state'], final['review_outcome'], final['review_code']),
                                 ('reviewed', state, expected))
                self.assertEqual(final['evidence_refs'], original['evidence_refs'])
                self.assertIsNone(h.claim(['collect', 'source', 'test_build', 'deploy']))
                self.assertTrue(all(call['role'] != 'patch' for call in provider.calls))

    def test_unsupported_source_repair_requires_a_grounded_independent_verdict(self):
        class ScopeReview(SyntheticTransport):
            def __init__(self, verdict):
                super().__init__()
                self.verdict = verdict

            def complete(self, role, **kwargs):
                result = super().complete(role, **kwargs)
                if role == 'analyst':
                    result.data.update(fixable=False, confidence=.4 if self.verdict == 'low_confidence' else .95)
                elif role == 'verifier':
                    if self.verdict == 'source_only':
                        result.data['citations'] = [CITATIONS[1]]
                    if self.verdict == 'disagree':
                        result.data.update(accepted=False, unresolved=['같은 주문의 목격된 오류에 입력 검증이 관여했습니까?'])
                return result

        for verdict in ('confirm', 'source_only', 'disagree', 'low_confidence'):
            with self.subTest(verdict=verdict):
                provider = ScopeReview(verdict)
                h = Harness(provider)
                self.addCleanup(h.close)
                iid = h.seed_source()
                self.assertTrue(self.worker(h).run_once())
                detail = h.detail(iid)
                calls = [call['role'] for call in provider.calls]
                if verdict == 'low_confidence':
                    self.assertEqual(calls, ['classifier', 'analyst'])
                else:
                    self.assertEqual(calls, ['classifier', 'analyst', 'verifier'])
                    self.assertIn('"source_fix_review"', provider.calls[-1]['prompt'])
                if verdict == 'confirm':
                    self.assertEqual((detail['state'], detail['error']['code']), ('handoff', 'application_fix_not_supported'))
                    self.assertIsNone(h.claim(['collect']))
                else:
                    self.assertEqual(detail['state'], 'collecting')
                    job = h.claim(['collect'])
                    self.assertEqual(job['payload']['purpose'], 'review_evidence')
                    if verdict == 'disagree':
                        self.assertIn('입력 검증', detail['data']['evidence_inquiry']['question'])
                self.assertIsNone(h.claim(['source', 'test_build', 'deploy']))

    def test_scope_disagreement_can_continue_to_code_repair_after_new_observation(self):
        class Reconsidering(SyntheticTransport):
            def __init__(self, can_correct):
                super().__init__()
                self.can_correct = can_correct

            def complete(self, role, prompt, **kwargs):
                import re
                result = super().complete(role, prompt, **kwargs)
                if role == 'analyst' and (not self.can_correct or '"review_evidence"' not in prompt):
                    result.data['fixable'] = False
                if role == 'verifier' and '"source_fix_review"' in prompt:
                    result.data.update(accepted=False, unresolved=['새 입력에서 같은 오류를 재현할 수 있습니까?'])
                if role in ('analyst', 'verifier') and '"review_evidence"' in prompt:
                    ref = re.search(r'followup:[a-f0-9]{64}', prompt).group()
                    result.data['citations'].append({'ref': ref, 'quote': 'quantity zero failed'})
                return result

        for can_correct in (True, False):
            with self.subTest(can_correct=can_correct):
                provider = Reconsidering(can_correct)
                h = Harness(provider)
                self.addCleanup(h.close)
                iid = h.seed_source()
                self.assertTrue(self.worker(h).run_once())
                job = h.claim(['collect'])
                evidence = h.collect()
                evidence['evidence'].append({**evidence['evidence'][0], 'text': 'quantity zero failed', 'id': 'E2-order'})
                self.assertEqual(h.report(job, evidence).status_code, 200)
                self.assertTrue(self.worker(h).run_once())
                detail = h.detail(iid)
                self.assertEqual(detail['state'], 'test_build_queued' if can_correct else 'awaiting_operator')
                inquiry = detail['data']['evidence_inquiry']
                self.assertEqual(inquiry['review_outcome'], 'patch_proposed' if can_correct else 'awaiting_operator')
                if not can_correct:
                    self.assertEqual(inquiry['review_code'], 'analysis_unresolved_or_low_confidence')
                    self.assertIsNone(h.claim(['test_build']))
                self.assertEqual([c['role'] for c in provider.calls].count('patch'), int(can_correct))
                self.assertIsNone(h.claim(['collect', 'deploy']))

    def test_stale_additional_collection_cannot_reopen_case(self):
        provider = SyntheticTransport(confidence=.2)
        h = Harness(provider)
        self.addCleanup(h.close)
        iid = h.seed_source()
        self.worker(h).run_once()
        job = h.claim(['collect'])
        self.assertIsNotNone(job)
        h.now += 901
        self.assertFalse(self.worker(h).run_once())
        self.assertEqual(h.detail(iid)['state'], 'awaiting_operator')
        self.assertEqual(h.report(job, h.collect()).status_code, 409)
        self.assertIsNone(h.claim(['source', 'test_build', 'deploy']))

    def test_observed_and_truncated_are_the_only_accepted_quality_strings(self):
        for quality in ('observed', 'truncated', .95, 1, True, '0.95', 'inferred', None):
            with self.subTest(quality=quality):
                provider = SyntheticTransport()
                h = Harness(provider)
                self.addCleanup(h.close)
                incident = h.create()
                collection = h.collect()
                collection['evidence'][0]['quality'] = quality
                h.report(h.claim(['collect']), collection)
                h.report(h.claim(['source']), h.source())
                h.app.state.worker.run_once()
                expected = 'test_build_queued' if quality in ('observed', 'truncated') else 'awaiting_operator'
                self.assertEqual(h.detail(incident)['state'], expected)
                if expected == 'awaiting_operator':
                    self.assertEqual(len(provider.calls), 0)
                    self.assertTrue(h.claim(['test_build', 'deploy']) is None)

    def test_role_environment_overrides_and_nullable_usage_are_recorded(self):
        from dataclasses import replace
        from unittest.mock import patch
        from app.application.settings import ApplicationSettings
        class MissingUsage(SyntheticTransport):
            def complete(self, *args, **kwargs):
                result = super().complete(*args, **kwargs)
                result.usage = Usage(input_tokens=0)
                return result
        with patch.dict('os.environ', {'APPLICATION_MODEL': 'synthetic-common',
                     'APPLICATION_CLASSIFIER_MODEL': 'synthetic-router',
                     'APPLICATION_CRITIC_EFFORT': 'medium'}, clear=True):
            config = ApplicationSettings.from_env()
        provider = MissingUsage()
        h = Harness(provider)
        self.addCleanup(h.close)
        h.app.state.control.settings = replace(h.settings, model=config.model,
            classifier_model=config.classifier_model, critic_model=config.critic_model,
            critic_effort=config.critic_effort)
        incident = h.seed_source()
        h.app.state.worker.run_once()
        calls = {row['role']: row for row in provider.calls}
        self.assertEqual(calls['classifier']['model'], 'synthetic-router')
        self.assertEqual(calls['analyst']['model'], 'synthetic-common')
        self.assertEqual(calls['critic']['model'], 'synthetic-common')
        self.assertEqual(calls['critic']['effort'], 'medium')
        roles = h.detail(incident)['data']['analysis']['roles']
        for row in roles:
            self.assertEqual(row['usage']['input_tokens'], 0)
            self.assertIsNone(row['usage']['output_tokens'])
            self.assertIsNone(row['usage']['cached_input_tokens'])
            self.assertEqual(row['model'], calls[row['role']]['model'])

    def test_evidence_quality_and_staleness_block_before_provider(self):
        for modifier in ('quality', 'time'):
            h = Harness(SyntheticTransport())
            self.addCleanup(h.close)
            incident = h.create()
            collect = h.collect()
            if modifier == 'quality':
                collect['evidence'][0]['quality'] = .1
            else:
                collect['evidence'][0]['observed_at'] = '2020-01-01T00:00:00Z'
            self.assertEqual(h.report(h.claim(['collect']), collect).status_code, 200)
            if h.detail(incident)['state'] == 'source_pinning':
                self.assertEqual(h.report(h.claim(['source']), h.source()).status_code, 200)
                self.worker(h).run_once()
            detail = h.detail(incident)
            self.assertEqual(detail['state'], 'awaiting_operator')
            self.assertEqual(detail['data']['application_question']['code'], 'evidence_quality_or_freshness_insufficient')
            self.assertEqual(len(h.app.state.worker.provider.calls), 0)


if __name__ == '__main__':
    unittest.main()
