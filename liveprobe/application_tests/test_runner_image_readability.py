import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from liveprobe.application_runner.image_build import verify_runtime_readability
from liveprobe.application_runner.profiles import Registry


ROOT = Path(__file__).resolve().parents[2]
PRIVATE = 'liveprobe/candidate:liveprobe-build-private'


class ProbeHost:
    def __init__(self, result=0):
        self.result = result
        self.calls = []

    def invoke(self, argv, *, timeout, host_only=False):
        self.calls.append((argv, timeout))
        if argv[0] == 'run':
            assert host_only
            if isinstance(self.result, Exception):
                raise self.result
            return SimpleNamespace(returncode=self.result)
        return SimpleNamespace(returncode=0)


class RuntimeReadabilityTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.context = Path(scratch.name)
        self.profiles = Registry(ROOT)

    def stage_paths(self, paths):
        for name in paths:
            path = self.context / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def probe(self, service):
        host = ProbeHost()
        verify_runtime_readability(host, PRIVATE, self.context, self.profiles.get(service))
        return host.calls[0][0]

    def test_checks_python_assets_and_node_files_without_running_entrypoint(self):
        self.stage_paths(('static/nested/extra.js', 'new-module.js', 'test/not-runtime.js', 'not-copied.py'))
        for service in ('catalog', 'payment', 'notification'):
            with self.subTest(service=service):
                argv = self.probe(service)
                self.assertEqual(argv[argv.index('--entrypoint') + 1], '/bin/sh')
                self.assertEqual(set(argv[argv.index('probe') + 1:]), {
                    '/app/app.py', '/app/runtime.py', '/app/static/index.html', '/app/static/app.js',
                    '/app/static/styles.css', '/app/static/nested/extra.js',
                })
        for service in ('delivery', 'member'):
            with self.subTest(service=service):
                argv = self.probe(service)
                self.assertEqual(set(argv[argv.index('probe') + 1:]), {
                    '/app/server.js', '/app/package.json', '/app/new-module.js', '/app/static/index.html',
                    '/app/static/app.js', '/app/static/app.css', '/app/static/nested/extra.js',
                })

    def test_checks_the_actual_archive_and_caller_paths(self):
        paths_by_service = {
            '/app/app.jar': ('order', 'inventory', 'lp-eval-inventory-pulse', 'lp-eval-order-pulse',
                             'lp-eval-order-inventory'),
            '/app.jar': ('lp-eval-reservation', 'lp-eval-pool', 'lp-cpu', 'shop-stock', 'shop-order'),
            '/fixture/matched-caller.py': ('lp-process',),
        }
        for path, services in paths_by_service.items():
            for service in services:
                with self.subTest(service=service):
                    argv = self.probe(service)
                    self.assertEqual(argv[argv.index('probe') + 1:], [path])

    def test_checks_the_installed_domain_package_without_importing_it(self):
        self.stage_paths(('src/samsung_domain/subpackage/config.py', 'src/samsung_domain/api.py',
                          'src/samsung_domain/extra.sql', 'tests/test_api.py'))
        for service in ('trade-member', 'delivery-member', 'business-api'):
            with self.subTest(service=service):
                argv = self.probe(service)
                self.assertEqual(argv[argv.index('--entrypoint') + 1], '/usr/local/bin/python')
                self.assertEqual(argv[argv.index(PRIVATE) + 1:argv.index(PRIVATE) + 5], ['-I', '-S', '-B', '-c'])
                self.assertEqual(set(argv[argv.index('-c') + 2:]), {
                    '__init__.py', 'api.py', 'extra.sql', 'index.html', 'main.py', 'schema.sql', 'subpackage/config.py',
                })

        argv = self.probe('business-api')
        program = argv[argv.index('-c') + 1]
        package = self.context / 'site-packages/samsung_domain'
        package.mkdir(parents=True)
        (package / 'main.py').write_text('raise RuntimeError("application code ran")\n')
        with patch('sysconfig.get_path', return_value=str(package.parent)):
            with patch('sys.argv', ['probe', 'main.py']):
                exec(program, {})
            with patch('sys.argv', ['probe', 'missing.py']), self.assertRaises(SystemExit) as raised:
                exec(program, {})
            self.assertEqual(raised.exception.code, 1)

    def test_shell_probe_opens_regular_files_and_refuses_unreadable_files(self):
        argv = self.probe('catalog')
        file = self.context / 'app.py'
        file.write_text('raise RuntimeError("application code ran")\n')
        probe = ['/bin/sh', '-c', argv[argv.index('-c') + 1], 'probe', str(file)]
        result = subprocess.run(probe, capture_output=True, timeout=3)
        self.assertEqual((result.returncode, result.stdout), (0, b''))
        if os.geteuid() == 0:
            file.unlink()
        else:
            file.chmod(0)
        result = subprocess.run(probe, capture_output=True, timeout=3)
        self.assertEqual(result.returncode, 1)

    def test_uses_the_image_user_with_network_and_writes_disabled(self):
        host = ProbeHost()
        verify_runtime_readability(host, PRIVATE, self.context, self.profiles.get('catalog'))
        run, timeout = host.calls[0]
        self.assertEqual(run[:2], ['run', '--rm'])
        self.assertEqual(timeout, 15)
        self.assertTrue({'--pull=never', '--network=none', '--read-only', '--cap-drop=ALL',
                         '--security-opt=no-new-privileges'} <= set(run))
        self.assertTrue({'--user', '-u', '--mount', '-v', '--privileged', '-e'}.isdisjoint(run))
        name = run[run.index('--name') + 1]
        self.assertTrue(name.startswith('liveprobe-readability-'))
        self.assertEqual(host.calls[1], (['rm', '-f', name], 15))

    def test_refuses_unreadable_files_and_an_unavailable_probe(self):
        cases = (
            (1, 'runtime_application_files_unreadable'),
            (2, 'runtime_readability_check_failed'),
            (125, 'runtime_readability_check_failed'),
            (subprocess.TimeoutExpired('docker', 15), 'runtime_readability_check_failed'),
            (FileNotFoundError(2, 'No such file or directory', 'docker'), 'runtime_readability_check_failed'),
        )
        for result, reason in cases:
            with self.subTest(result=result):
                host = ProbeHost(result)
                with self.assertRaisesRegex(ValueError, f'^{reason}$'):
                    verify_runtime_readability(host, PRIVATE, self.context, self.profiles.get('catalog'))
                self.assertEqual([argv[0] for argv, _ in host.calls], ['run', 'rm'])

    def test_preserves_the_guard_failure_and_attempts_cleanup(self):
        lease_lost = ValueError('lease_lost')
        host = ProbeHost(lease_lost)
        with self.assertRaises(ValueError) as raised:
            verify_runtime_readability(host, PRIVATE, self.context, self.profiles.get('catalog'))
        self.assertIs(raised.exception, lease_lost)
        self.assertEqual([argv[0] for argv, _ in host.calls], ['run', 'rm'])
