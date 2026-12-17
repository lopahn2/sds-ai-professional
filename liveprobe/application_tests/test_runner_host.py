"""호스트 argv와 컨테이너 격리 회귀. subprocess transport만 대체한다."""
from pathlib import Path
import json
import os
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from liveprobe.application_runner.profiles import Registry


class HostTests(unittest.TestCase):
    def test_evaluation_sandbox_tests_use_job_lease_without_write_permits(self):
        from liveprobe.application_runner.deploy import EvaluationWriteRefused
        from liveprobe.application_runner.host import DockerHost, ProcessResult

        calls = []
        checks = []

        def process(argv, *, timeout):
            calls.append((argv[1:3], timeout))
            if argv[-1] == '/runner/unittest_harness.py':
                reports = next(arg for arg in argv if arg.endswith(',dst=/reports'))
                directory = Path(reports.split(',')[1].removeprefix('src='))
                (directory / 'unittest.json').write_text('{"total": 1, "failed": 0}')
            elif argv[-1] == 'test/sample.js':
                if '--test-name-pattern=^sample$' in argv:
                    return ProcessResult(0, 'TAP version 13\nok 1 - sample\n# tests 1\n# fail 0\n', '')
                return ProcessResult(1, 'TAP version 13\nnot ok 1 - sample\n# tests 1\n# fail 1\n', '')
            return ProcessResult(0, '[]', '')

        def refuse_write():
            raise EvaluationWriteRefused('evaluation_write_refused')

        def lease():
            checks.append(len(calls))
            return 30

        registry = Registry(ROOT)
        config = {'test_images': {'node': 'fixture/node@sha256:' + 'a' * 64,
                                  'domain': 'fixture/domain@sha256:' + 'b' * 64},
                  'database_image': 'fixture/postgres@sha256:' + 'c' * 64}
        host = DockerHost(config, process)
        host.guard = lease
        host.write_guard = host.evaluation_dispatch = refuse_write
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            (workspace / 'test').mkdir(parents=True)
            (workspace / 'test/sample.js').touch()
            node = host.tests(workspace, registry.get('delivery'), 'before', ['test/sample.js::sample'])
            self.assertEqual((node['total'], node['failed']), (1, 1))
            domain = host.tests(workspace, {**registry.get('trade-member'), 'mode': 'trade'}, 'after', [])
            self.assertEqual(domain['total'], 1)

        self.assertEqual([command[0] for command, _ in calls if command[0] in ('run', 'exec')],
                         ['run', 'run', 'run', 'exec', 'run'])
        self.assertIn((['network', 'create'], 30), calls)
        self.assertTrue(all(timeout == (5 if command[0] == 'exec' else 30)
                            for command, timeout in calls if command[0] in ('run', 'exec')))
        self.assertEqual(len(checks), 12)

    def test_reservation_jar_is_readable_by_the_image_user_with_a_private_umask(self):
        from liveprobe.app.application.catalog import DEV_RESERVATION_PROFILE
        from liveprobe.application_runner.host import DockerHost, ProcessResult

        def process(argv, cwd=None, timeout=0):
            if 'mvn' in argv:
                mount = next(arg for arg in argv if arg.endswith(',dst=/workspace/target'))
                output = Path(mount.split(',')[1].removeprefix('src='))
                (output / 'reservation-1.0.0.jar').write_bytes(b'x' * 100_001)
                report = output / 'surefire-reports' / 'TEST-example.RegressionTest.xml'
                report.parent.mkdir()
                report.write_text('<testsuite><testcase classname="example.RegressionTest" name="fault"/></testsuite>')
            return ProcessResult(0, '[]', '')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / 'workspace'
            workspace.mkdir()
            (workspace / 'Dockerfile').write_text('COPY target/reservation-1.0.0.jar /app.jar\n')
            host = DockerHost({
                'test_images': {'java': 'fixture/java@sha256:' + 'a' * 64},
                'reservation_maven_cache': tmp,
            }, process)

            def build_image(context, profile, tree_sha, *, tag, network, record, check_runtime):
                archive = context / 'target' / 'reservation-1.0.0.jar'
                self.assertTrue(check_runtime)
                for directory in (context, archive.parent):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE((context / 'Dockerfile').stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o644)
                self.assertEqual(archive.stat().st_size, 100_001)

            old_umask = os.umask(0o077)
            try:
                with patch.object(host, 'build_local', side_effect=build_image) as build:
                    host.build(workspace, DEV_RESERVATION_PROFILE, 'a' * 64, record=lambda _: None)
                    build.assert_called_once()
            finally:
                os.umask(old_umask)

    def test_node_before_runs_only_declared_files_and_after_runs_the_entire_suite(self):
        from liveprobe.application_runner.host import DockerHost, ProcessResult

        invocations = []

        def process(argv, cwd=None, timeout=0):
            if argv[:3] == ['docker', 'run', '--rm']:
                patterns = tuple(arg for arg in argv if arg.startswith('--test-name-pattern='))
                invocations.append((argv[-1], patterns))
                if 'APPLICATION_TEST_PHASE=before' in argv:
                    if argv[-1] == 'test/first.js' and patterns:
                        return ProcessResult(0, 'TAP version 13\nok 1 - actual test\n# tests 1\n# fail 0\n', '')
                    names = ['actual test', 'another test (v1.2)?'] if argv[-1] == 'test/first.js' else ['actual test']
                    tap = '\n'.join(f'not ok {i} - {name}' for i, name in enumerate(names, 1))
                    return ProcessResult(1, f'TAP version 13\n{tap}\n# tests {len(names)}\n# fail {len(names)}\n', '')
                return ProcessResult(0, 'TAP version 13\nok 1 - actual test\n# tests 1\n# fail 0\n', '')
            return ProcessResult(0, '[]', '')

        config = {'test_images': {'node': 'fixture/node@sha256:'+'a'*64}}
        profile = Registry(ROOT).get('delivery')
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / 'workspace'
            (workspace / 'test').mkdir(parents=True)
            for name in ('baseline.js', 'first.js', 'second.js'):
                (workspace / 'test' / name).write_text("require('node:test')('actual test',()=>{});\n")
            host = DockerHost(config, process)
            ids = ['test/second.js::actual test', 'test/first.js::actual test', 'test/first.js::another test (v1.2)?']
            before = host.tests(workspace, profile, 'before', ids)
            self.assertEqual(invocations, [
                ('test/first.js', ('--test-name-pattern=^actual test$', r'--test-name-pattern=^another test \(v1\.2\)\?$')),
                ('test/first.js', ()),
                ('test/second.js', ('--test-name-pattern=^actual test$',)),
            ])
            self.assertEqual(before['total'], 3)
            self.assertEqual(before['failed'], 3)
            invocations.clear()
            after = host.tests(workspace, profile, 'after', ids)
            self.assertEqual(invocations, [('test/baseline.js', ()), ('test/first.js', ()), ('test/second.js', ())])
            self.assertEqual(after['total'], 3)
            invocations.clear()
            with self.assertRaisesRegex(ValueError, '^added_regression_required$'):
                host.tests(workspace, profile, 'before', ['test/missing.js::actual test'])
            self.assertEqual(invocations, [])

    def test_java_compile_failure_is_not_reported_as_a_missing_test_receipt(self):
        from liveprobe.application_runner.host import DockerHost, ProcessResult

        def process(argv, cwd=None, timeout=0):
            if argv[1] == 'run':
                return ProcessResult(1, '[ERROR] Failed to execute goal '
                                     'org.apache.maven.plugins:maven-compiler-plugin:3.14.1:testCompile '
                                     '(default-testCompile) on project order: Compilation failure', '')
            return ProcessResult(0, '[]', '')

        with tempfile.TemporaryDirectory() as tmp:
            config = {'test_images': {'java': 'fixture/java@sha256:'+'a'*64}, 'java_maven_cache': tmp}
            workspace = Path(tmp) / 'workspace'
            source = workspace / 'src/test/java/example/RegressionTest.java'
            source.parent.mkdir(parents=True)
            source.touch()
            host = DockerHost(config, process)
            with self.assertRaisesRegex(ValueError, '^java_test_compile_failed$'):
                host.tests(workspace, Registry(ROOT).get('order'), 'before', ['example.RegressionTest#reproducesFault'])

    def test_java_before_selects_exact_classes_and_after_runs_the_entire_suite(self):
        from liveprobe.application_runner.host import DockerHost, ProcessResult

        commands = []

        def process(argv, cwd=None, timeout=0):
            if argv[:3] == ['docker', 'run', '--rm']:
                commands.append(argv[argv.index('mvn'):])
                return ProcessResult(1, '', '')
            return ProcessResult(0, '[]', '')

        profile = Registry(ROOT).get('order')
        with tempfile.TemporaryDirectory() as tmp:
            config = {'test_images': {'java': 'fixture/java@sha256:'+'a'*64}, 'java_maven_cache': tmp}
            workspace = Path(tmp) / 'workspace'
            for package in ('first', 'second', 'unrelated'):
                source = workspace / 'src/test/java' / package / 'RegressionTest.java'
                source.parent.mkdir(parents=True)
                source.touch()
            host = DockerHost(config, process)
            ids = ['second.RegressionTest#fault', 'first.RegressionTest#fault', 'first.RegressionTest#anotherFault']
            host.tests(workspace, profile, 'before', ids)
            host.tests(workspace, profile, 'after', ids)
            offline = ['mvn', '-s', '/reports/maven-settings.xml', '-gs', '/reports/maven-settings.xml',
                       '-Dmaven.repo.local=/reservation-deps', '-o', '-B', '-Dstyle.color=never']
            self.assertEqual(commands, [
                [*offline, '-Dtest=first/RegressionTest.java,second/RegressionTest.java', 'test'],
                [*offline, 'test'],
            ])
            with self.assertRaisesRegex(ValueError, '^added_regression_required$'):
                host.tests(workspace, profile, 'before', ['missing.RegressionTest#fault'])
            with self.assertRaisesRegex(ValueError, '^test_id_required$'):
                host.tests(workspace, profile, 'before', ['first.*#fault'])
            self.assertEqual(len(commands), 2)

    def test_manifest_observation_rejects_config_only_inspection(self):
        from liveprobe.application_runner.host import DockerHost,ProcessResult
        image='liveprobe/payment@sha256:'+'a'*64
        def process(argv,cwd=None,timeout=0):
            return ProcessResult(0,json.dumps([{'Id':'sha256:'+'a'*64,'RepoDigests':[]}]),'')
        host=DockerHost({},process)
        self.assertTrue(hasattr(host,'observe_manifest'),'소스 manifest 관측 함수가 없습니다')
        with self.assertRaisesRegex(ValueError,'manifest_digest_not_observed'):
            host.observe_manifest(image)

    def test_node_argv_no_socket_and_domain_own_network(self):
        try:
            from liveprobe.application_runner.host import DockerHost, ProcessResult
        except ImportError:
            self.fail('실제 호스트 transport 구현이 없습니다')
        calls=[]
        def process(argv,cwd=None,timeout=0):
            calls.append(argv)
            if argv[:3]==['docker','network','inspect']:
                owner=argv[-1]
                return ProcessResult(0,json.dumps([{'Labels':{'liveprobe.application.owner':owner}}]),'')
            if argv[:3]==['docker','run','--rm']:
                return ProcessResult(0,'TAP version 13\n# Subtest: 회귀\nok 1 - 회귀\n# tests 1\n# pass 1\n# fail 0\n','')
            return ProcessResult(0,'[]','')
        config={'test_images':{'node':'fixture/node@sha256:'+'a'*64,'domain':'fixture/domain@sha256:'+'b'*64},'database_image':'fixture/postgres@sha256:'+'c'*64}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'test').mkdir();(root/'test/fix.js').write_text("require('node:test')('회귀',()=>{});\n")
            host=DockerHost(config,process)
            report=host.tests(root,Registry(ROOT).get('delivery'),'after',['test/fix.js'])
            self.assertEqual(report['total'],1)
            self.assertEqual(report['executed_tests'][0]['file'],'test/fix.js')
            command=next(c for c in calls if c[:3]==['docker','run','--rm'])
            self.assertIn('--network=none',command)
            self.assertIn('--cap-drop=ALL',command)
            self.assertNotIn('/var/run/docker.sock',' '.join(command))
            self.assertEqual(command[-4:],['node','--test','--test-reporter=tap','test/fix.js'])
            (root/'tests').mkdir();(root/'tests/test_fix.py').write_text('import unittest\n')
            # DB fixture나 실제 실행 보고서가 없으면 성공을 합성하지 않는다.
            with self.assertRaises(ValueError):
                host.tests(root,Registry(ROOT).get('trade-member'),'after',['tests/test_fix.py'])
            self.assertTrue(any(c[:3]==['docker','network','create'] for c in calls))
            cleanup=[c for c in calls if c[:3]==['docker','network','rm']]
            self.assertTrue(cleanup)
            self.assertTrue(all(c[-1].startswith('application-') for c in cleanup))

if __name__=='__main__':unittest.main()


def test_domain_build_installs_pinned_dependencies_before_copying_source():
    lines = (ROOT / 'services/samsung-domain/Dockerfile').read_text().splitlines()
    lock = lines.index('COPY requirements.lock ./')
    source = lines.index('COPY src ./src')
    dependency_install = next(i for i, line in enumerate(lines) if 'pip install' in line and '-r requirements.lock' in line)
    application_install = next(i for i, line in enumerate(lines) if line.endswith('--no-deps .'))
    offline_base = lines.index('FROM ${DOMAIN_DEPENDENCIES}')
    assert lock < dependency_install < offline_base < source < application_install
    assert any('cmp requirements.lock' in line for line in lines[offline_base:source])
    assert 'setuptools==' in lines[dependency_install] and 'wheel==' in lines[dependency_install]
    assert {'--no-index', '--no-build-isolation', '--no-deps'} <= set(lines[application_install].split())
    assert sum('pip install' in line for line in lines[source:]) == 1



def test_domain_code_fix_uses_the_local_dependency_manifest(tmp_path):
    import pytest

    from liveprobe.application_runner.host import DockerHost, ProcessResult

    profile = Registry(ROOT).get('business-api')
    dependencies = 'liveprobe/samsung-domain-deps@sha256:' + 'd' * 64
    image = 'liveprobe/samsung-domain@sha256:' + 'a' * 64
    observed = []

    def run(argv, *, timeout):
        if argv[1:3] == ['image', 'inspect']:
            reference = dependencies if argv[-1] == dependencies else image
            return ProcessResult(0, json.dumps([{'RepoDigests': [reference], 'Id': 'sha256:' + 'f' * 64}]), '')
        if argv[1] == 'build':
            assert '--network=none' in argv
            assert argv[argv.index('--build-arg') + 1] == 'DOMAIN_DEPENDENCIES=' + dependencies
            observed.append('built')
        if argv[1:3] == ['image', 'tag']:
            assert observed == ['built', 'receipt']
        return ProcessResult(0, '', '')

    host = DockerHost({}, run)
    with pytest.raises(ValueError, match='samsung_domain_dependency_image_required'):
        host.build_local(tmp_path, profile, 'tree', tag='test', network='none', record=lambda _: None)
    assert observed == []
    host.config['samsung_domain_dependency_image'] = dependencies
    result = host.build_local(tmp_path, profile, 'tree', tag='test', network='none',
                              record=lambda receipt: observed.append('receipt'))
    assert result['image'] == image


def test_node_and_domain_candidate_contexts_use_modes_independent_of_private_workspace(tmp_path):
    from liveprobe.application_runner.host import DockerHost, ProcessResult
    from liveprobe.application_runner.profiles import digest
    from liveprobe.application_runner.provenance import source_hashes, stage_source

    registry = Registry(ROOT)
    dependencies = 'liveprobe/samsung-domain-deps@sha256:' + 'd' * 64
    for service, filename in [('delivery', 'server.js'), ('business-api', 'src/samsung_domain/main.py')]:
        profile = registry.get(service)
        image = profile['image_repository'] + '@sha256:' + 'a' * 64
        files = {filename: '#!/usr/bin/env launcher\n', 'Dockerfile': 'FROM scratch\n'}
        workspace = tmp_path / service
        workspace.mkdir(mode=0o700)
        stage_source(workspace, files, executable_paths=[filename], private=True)
        (workspace / '.application-owner').write_text(workspace.name)
        events = []

        def docker(argv, *, timeout):
            args = argv[1:]
            if args[0] == 'build':
                context = Path(args[-1])
                assert context != workspace
                assert not (context / '.application-owner').exists()
                assert stat.S_IMODE(context.stat().st_mode) == 0o755
                assert stat.S_IMODE((context / 'Dockerfile').stat().st_mode) == 0o644
                assert stat.S_IMODE((context / filename).stat().st_mode) == 0o755
                assert (context / filename).read_text() == files[filename]
                events.append('build')
            elif args[:2] == ['image', 'inspect']:
                reference = dependencies if args[-1] == dependencies else image
                return ProcessResult(0, json.dumps([{'RepoDigests': [reference], 'Id': 'sha256:' + 'f' * 64}]), '')
            elif args[0] == 'run':
                events.append('probe')
            return ProcessResult(0, '', '')

        host = DockerHost({'samsung_domain_dependency_image': dependencies}, docker)
        host.build(workspace, profile, digest(source_hashes(files)), record=lambda _: events.append('receipt'))
        assert events == ['build', 'probe', 'receipt']
        assert stat.S_IMODE((workspace / 'Dockerfile').stat().st_mode) == 0o600
        assert stat.S_IMODE((workspace / filename).stat().st_mode) == 0o700
