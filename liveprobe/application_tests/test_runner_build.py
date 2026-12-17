"""실행 transport만 대체하여 등록 argv·전후시험·추가 회귀 증거를 검사한다."""
from pathlib import Path
import io
import json
import os
import stat
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest

import pytest
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from liveprobe.application_runner.profiles import Registry, digest


class BuildTests(unittest.TestCase):
    def test_workspace_recheck_uses_exact_digest_and_never_reads_unexpected_files(self):
        import os
        from liveprobe.application_runner.build import Builder
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            expected_file = workspace / "app.py"
            expected_file.write_bytes(b"value = 1\n")
            expected = {"app.py": digest(expected_file.read_bytes())}
            Builder.assert_tree(workspace, expected)

            extra = workspace / "extra.txt"
            extra.touch()
            open_file = os.open

            def approved_open(path, *args, **kwargs):
                self.assertNotEqual(Path(path).name, extra.name)
                return open_file(path, *args, **kwargs)

            with patch.object(os, "open", approved_open):
                with self.assertRaisesRegex(ValueError, "^source_tree_changed$"):
                    Builder.assert_tree(workspace, expected)
            extra.unlink()
            linked_directory = workspace / "linked"
            linked_directory.symlink_to(workspace, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "^source_tree_changed$"):
                Builder.assert_tree(workspace, expected)
            linked_directory.unlink()
            expected_file.write_bytes(b"value = 2\n")
            with self.assertRaisesRegex(ValueError, "^source_tree_changed$"):
                Builder.assert_tree(workspace, expected)
            expected_file.unlink()
            with self.assertRaisesRegex(ValueError, "^source_tree_changed$"):
                Builder.assert_tree(workspace, expected)

    def test_skipped_added_method_cannot_reuse_existing_method_result(self):
        from liveprobe.application_runner.build import Builder
        report={'exit_code':0,'total':1,'failed':0,'executed_tests':[{'id':'test_fix.Old.test_old','file':'tests/test_fix.py','status':'passed'}]}
        expected={'tests/test_fix.py':['Added.test_regression']}
        with self.assertRaisesRegex(ValueError,'regression_id_not_executed'):
            Builder.validate_report(report,['tests/test_fix.py'],phase='after',regression_ids=expected)

    def test_unrelated_failure_cannot_be_regression_evidence(self):
        from liveprobe.application_runner.build import Builder
        report={'exit_code':1,'total':2,'failed':1,'executed_tests':[{'id':'test_old','file':'tests/test_old.py','status':'failed'},{'id':'test_fix','file':'tests/test_fix.py','status':'passed'}]}
        with self.assertRaisesRegex(ValueError,'regression_not_failed'):
            Builder.validate_report(report,['tests/test_fix.py'],phase='before')

    def test_real_pipeline_requires_before_failure_after_pass_and_added_execution(self):
        try:
            from liveprobe.application_runner.build import Builder, test_command, final_manifest
        except ImportError:
            self.fail('격리 시험 빌드 구현이 없습니다')
        p = Registry(ROOT).get('payment')
        class Transport:
            def __init__(self): self.calls=[]; self.skip=False; self.fail_build=False; self.fail_regression=False
            def tests(self, workspace, profile, phase, added):
                self.calls.append((phase, (workspace/'app.py').read_text(), added))
                failed = phase=='before'
                rows = [{'id':'tests/test_fix.py::Added::test_fix','file':'tests/test_fix.py',
                         'status':'failed' if failed else 'passed','phase':phase}]
                if phase=='after' and self.fail_regression:
                    failed = True
                    rows.append({'id':'tests/test_existing.py::test_other','file':'tests/test_existing.py',
                                 'status':'failed','phase':'after'})
                return {'exit_code':int(failed),'total':len(rows),'failed':int(failed),'executed_tests':[] if self.skip else rows}
            def build(self, workspace, profile, tree_sha, *, record):
                if self.fail_build:
                    raise ValueError('final_build_failed')
                receipt = {'image':'liveprobe/payment@sha256:'+'b'*64,'source_tree_sha256':tree_sha,'manifest_observed':True}
                record(receipt)
                return receipt
        source = {'id':'snapshot','base_image':'liveprobe/payment@sha256:'+'a'*64,'provenance_verified':True,'profile_id':p['id'],'files':{'app.py':'value = 1\n'},'file_sha256':{'app.py':digest(b'value = 1\n')}}
        diff = '--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n--- /dev/null\n+++ b/tests/test_fix.py\n@@ -0,0 +1,4 @@\n+import unittest\n+from app import value\n+class Added(unittest.TestCase):\n+ def test_fix(self): self.assertEqual(value,2)\n'
        patch = {'source_snapshot_id':'snapshot','diff':diff,'diff_sha256':digest(diff.encode()),'tests_added':['tests/test_fix.py::Added::test_fix']}
        with tempfile.TemporaryDirectory() as tmp:
            transport=Transport()
            builder=Builder(Path(tmp),transport)
            out=builder.run(source,patch,p)
            self.assertTrue(out['ok'])
            self.assertEqual([x[1] for x in transport.calls], ['value = 1\n','value = 2\n'])
            self.assertTrue(out['tests']['regression_executed'])
            self.assertTrue(out['artifact']['image'].startswith('liveprobe/payment@sha256:'))
            from types import SimpleNamespace
            from liveprobe.application_runner.executor import Executor
            from liveprobe.application_runner.worker import durable_write

            executor=Executor(Registry(ROOT),SimpleNamespace(),transport,Path(tmp)/'failed',{'runner_role':'source'})
            transport.fail_build=True
            frozen={**source,'id':digest({key: value for key, value in source.items() if key != 'id'})}
            durable_write(executor.state_root/'snapshots'/(frozen['id']+'.json'),frozen)
            job={'kind':'test_build','payload':{'profile_id':p['id'],'source_snapshot':frozen,
                'patch':{**patch,'source_snapshot_id':frozen['id']}}}
            refused=executor.execute(job)
            self.assertEqual(refused,{'ok':False,'write_outcome':'not_written','error':'final_build_failed','tests':out['tests']})
            transport.fail_regression=True
            refused=executor.execute(job)
            self.assertEqual(refused['error'],'after_not_passed')
            self.assertFalse(refused['tests']['after_passed'])
            self.assertEqual(refused['tests']['failed'],1)
            self.assertEqual(refused['tests']['executed_tests'][-1]['id'],'tests/test_existing.py::test_other')
            self.assertFalse((executor.state_root/'artifacts').exists())
            transport.skip=True
            with self.assertRaisesRegex(ValueError,'regression_not_executed'):
                builder.run(source,patch,p)
        self.assertEqual(test_command(Registry(ROOT).get('delivery'), ['test/fix.js']), ['node','--test','--test-reporter=tap','test/fix.js'])
        command=test_command(Registry(ROOT).get('order'),[])
        self.assertIn('test',command)
        self.assertNotIn('shell',command)
        with self.assertRaises(ValueError):
            final_manifest({'Id':'sha256:'+'a'*64,'RepoDigests':[]}, 'liveprobe/payment')
        self.assertEqual(final_manifest({'Id':'sha256:'+'c'*64,'RepoDigests':['liveprobe/payment@sha256:'+'b'*64]},'liveprobe/payment'),'liveprobe/payment@sha256:'+'b'*64)

@pytest.mark.parametrize('unreadable', [False, True], ids=['readable', 'unreadable'])
def test_private_snapshot_builds_normalized_tar_and_only_records_readable_image(tmp_path, monkeypatch, unreadable):
    from liveprobe.application_runner.executor import Executor
    from liveprobe.application_runner.host import DockerHost, ProcessResult
    from liveprobe.application_runner.provenance import pinned_source, record_receipt, source_hashes
    from liveprobe.application_runner.worker import durable_write

    registry = Registry(ROOT)
    profile = registry.get('catalog')
    base = registry.images['catalog']
    candidate = profile['image_repository'] + '@sha256:' + 'b' * 64
    files = {'Dockerfile': 'FROM scratch\n', 'app.py': 'value = 1\n', 'runtime.py': 'pass\n',
             'static/index.html': '<p>Catalog</p>\n', 'static/task.js': '#!/usr/bin/env node\n'}
    original = tmp_path / 'original'
    (original / 'static').mkdir(parents=True)
    for name, body in files.items():
        (original / name).write_text(body)
        (original / name).chmod(0o600)
    (original / 'static/task.js').chmod(0o610)

    provenance = tmp_path / 'provenance'
    path, proof = record_receipt(provenance, profile, base, original, source_hashes(files))
    source = pinned_source(provenance, profile, base)
    assert source['file_sha256'] == source_hashes(files)
    assert source['executable_paths'] == ['static/task.js']
    diff = ('--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n'
            '--- /dev/null\n+++ b/tests/regressions/test_catalog.py\n@@ -0,0 +1,2 @@\n'
            '+def test_catalog():\n+    assert True\n')
    test_id = 'tests/regressions/test_catalog.py::test_catalog'
    expected = {**files, 'app.py': 'value = 2\n',
                'tests/regressions/test_catalog.py': 'def test_catalog():\n    assert True\n'}
    steps = []

    def docker(argv, *, timeout):
        args = argv[1:]
        if args[0] == 'build':
            steps.append('build')
            context = Path(args[-1])
            assert stat.S_IMODE(context.stat().st_mode) == 0o755
            assert stat.S_IMODE(context.parent.stat().st_mode) == 0o700
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode='w') as builder:
                builder.add(context, arcname='context')
            archive.seek(0)
            with tarfile.open(fileobj=archive) as tar:
                assert {row.name.removeprefix('context/') for row in tar if row.isfile()} == expected.keys()
                for name, body in expected.items():
                    member = tar.getmember('context/' + name)
                    assert member.mode == (0o755 if name == 'static/task.js' else 0o644)
                    assert tar.extractfile(member).read() == body.encode()
                for directory in ('context', 'context/static', 'context/tests', 'context/tests/regressions'):
                    assert tar.getmember(directory).mode == 0o755
        elif args[:2] == ['image', 'inspect']:
            return ProcessResult(0, json.dumps([{'RepoDigests': [candidate], 'Id': 'sha256:' + 'f' * 64}]), '')
        elif args[0] == 'run':
            steps.append('probe')
            assert not list(provenance.glob('catalog-' + 'b' * 64 + '.json'))
            return ProcessResult(int(unreadable), '', '')
        elif args[:2] == ['image', 'tag']:
            steps.append('tag')
        return ProcessResult(0, '', '')

    def tests(workspace, _profile, phase, added):
        assert stat.S_IMODE((workspace / 'app.py').stat().st_mode) == 0o600
        assert added == [test_id]
        status = 'failed' if phase == 'before' else 'passed'
        return {'exit_code': int(phase == 'before'), 'total': 1, 'failed': int(phase == 'before'),
                'executed_tests': [{'id': test_id, 'file': test_id.split('::')[0], 'status': status, 'phase': phase}]}

    host = DockerHost({}, docker)
    monkeypatch.setattr(host, 'tests', tests)
    executor = Executor(registry, SimpleNamespace(), host, tmp_path / 'state',
                        {'runner_role': 'source', 'provenance_dir': provenance})
    stored = executor.state_root / 'snapshots' / (source['id'] + '.json')
    durable_write(stored, source)
    job = {'kind': 'test_build', 'payload': {'profile_id': profile['id'], 'source_snapshot': {'id': source['id']},
           'patch': {'source_snapshot_id': source['id'], 'diff': diff, 'diff_sha256': digest(diff.encode()),
                     'tests_added': [test_id]}}}
    old_umask = os.umask(0o077)
    try:
        result = executor.execute(job)
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(stored.stat().st_mode) == stat.S_IMODE(path.stat().st_mode) == 0o600
    retained = Path(proof['source_root'])
    assert stat.S_IMODE(retained.stat().st_mode) == stat.S_IMODE((retained / 'static').stat().st_mode) == 0o700
    assert all(stat.S_IMODE((retained / name).stat().st_mode) == 0o600 for name in files)
    assert json.loads(stored.read_text()) == source
    assert result['tests']['after_passed']
    if unreadable:
        assert result['ok'] is False
        assert result['write_outcome'] == 'not_written'
        assert result['error'] == 'runtime_application_files_unreadable'
        assert not (executor.state_root / 'artifacts').exists()
        assert len(list(provenance.glob('catalog-*.json'))) == 1
        assert steps == ['build', 'probe']
    else:
        assert result['ok'] is True
        assert result['artifact']['source_tree_sha256'] == digest(source_hashes(expected))
        saved = executor.artifact_receipt(executor.artifact_key(result['artifact']))
        assert saved.is_file()
        assert steps == ['build', 'probe', 'tag', 'tag']


if __name__=='__main__': unittest.main()
