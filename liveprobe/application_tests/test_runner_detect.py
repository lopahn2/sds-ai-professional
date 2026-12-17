"""detect는 로그 transport만 대체, 상태·서명·API 요청은 실제 경로."""
import json
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock
import pytest
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT))
from liveprobe.application_runner.profiles import Registry,digest

class DetectTests(unittest.TestCase):
    def test_watch_leaves_paused_environment_checkpoint_and_logs_alone(self):
        from liveprobe.application_runner.detect import Detector

        registry = Registry(ROOT)
        kube = Mock()
        kube.logs.return_value = []
        api = Mock()
        api.active_environments.return_value = {'dev'}
        first_since = '2026-11-23T00:00:00Z'
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            checkpoints = state / 'watch'
            checkpoints.mkdir()
            prd_path = checkpoints / 'prd-catalog.json'
            saved = '{"since":"2026-11-22T15:00:00Z","reported":1}\n'
            prd_path.write_text(saved)
            detector = Detector(registry, kube, api, state / 'detect')
            detector.watch_once(checkpoints, ['catalog'], first_since)
            kube.logs.assert_called_once_with('dev', 'catalog', first_since)
            api.post.assert_not_called()
            self.assertEqual(prd_path.read_text(), saved)
            dev_path = checkpoints / 'dev-catalog.json'
            dev_checkpoint = dev_path.read_bytes()

            api.active_environments.side_effect = OSError('unavailable')
            with self.assertRaises(OSError):
                detector.watch_once(checkpoints, ['catalog'], first_since)
            kube.logs.assert_called_once()
            self.assertEqual(dev_path.read_bytes(), dev_checkpoint)
            self.assertEqual(prd_path.read_text(), saved)

            api.active_environments.side_effect = None
            api.active_environments.return_value = {'dev', 'prd'}
            kube.logs.reset_mock()
            detector.watch_once(checkpoints, ['catalog'], first_since)
            self.assertIn(unittest.mock.call('prd', 'catalog', '2026-11-22T15:00:00Z'), kube.logs.call_args_list)

    def test_public_catalog_environment_lookup_uses_no_machine_credentials(self):
        from liveprobe.application_runner.worker import API

        api = API('http://127.0.0.1:4175', Path('/missing-test-credentials'))
        api.opener = Mock()
        for document, expected in (({'environments': ['dev'], 'historical_environments': ['prd']}, {'dev'}),
                                   ({'environments': []}, set())):
            api.opener.open.return_value = BytesIO(json.dumps(document).encode())
            self.assertEqual(api.active_environments(), expected)
            request = api.opener.open.call_args.args[0]
            self.assertEqual(request.full_url, 'http://127.0.0.1:4175/api/application/v1/catalog')
            self.assertEqual(request.get_method(), 'GET')
            self.assertFalse(request.has_header('Authorization'))
        api.opener.open.return_value = BytesIO(b'{"environments":["dev","stg"]}')
        with self.assertRaisesRegex(OSError, 'invalid_application_catalog_environments'):
            api.active_environments()

    def test_first_sanitized_signal_and_durable_signature_dedup(self):
        from liveprobe.application_runner.detect import Detector
        class Logs:
            calls=[]
            def logs(self,env,service,since):
                self.calls.append((env,service,since))
                return [{'observed_at':'2026-11-02T01:00:00Z','text':'2026-11-02T01:00:00Z ERROR\n2026-11-02T01:00:00Z Traceback (most recent call last):\n2026-11-02T01:00:00Z   File "/app/app.py", line 8, in handle\n2026-11-02T01:00:00Z KeyError: product_title token=never-export'}]
        class API:
            calls=[]
            def post(self,path,body):self.calls.append((path,body));return {'id':'incident-1','state':'collecting'}
        registry=Registry(ROOT);logs=Logs();api=API()
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)/'detect-state'
            detector=Detector(registry,logs,api,state)
            out=detector.run('dev',['catalog'],'2026-11-02T00:00:00Z')
            self.assertEqual(out['reported'],1);self.assertEqual(len(api.calls),1)
            path,body=api.calls[0];self.assertEqual(path,'/incidents')
            self.assertEqual(set(body),{'environment','service','reason','signal'})
            signal=body['signal'];self.assertEqual(set(signal),{'source','observed_at','sample','sha256'})
            self.assertEqual(signal['source'],'pod_log');self.assertEqual(signal['observed_at'],'2026-11-02T01:00:00Z')
            self.assertEqual(signal['sha256'],digest(signal['sample'].encode()))
            self.assertNotIn('never-export',json.dumps(body))
            self.assertTrue(state.exists())
            out=Detector(registry,logs,api,state).run('dev',['catalog'],'2026-11-02T00:01:00Z')
            self.assertEqual(out['reported'],0);self.assertEqual(out['duplicates'],1);self.assertEqual(len(api.calls),1)
            out=detector.run('prd',['catalog'],'2026-11-02T00:00:00Z')
            self.assertEqual(out['reported'],1);self.assertEqual(len(api.calls),2)
    def test_window_samples_strip_private_keys_across_chunks(self):
        from liveprobe.application_runner.detect import window_samples
        trace = ('2026-11-02T01:00:00Z Traceback (most recent call last):\n'
                 '2026-11-02T01:00:00Z   File "/app/app.py", line 8, in handle\n'
                 '2026-11-02T01:00:00Z KeyError: title\n')
        key = '-----BEGIN RSA PRIVATE KEY-----\n' + ''.join(f'SECRETLINE{i:04d}xyz\n' for i in range(60))
        for ending in ('-----END RSA PRIVATE KEY-----\n', ''):  # terminated, and cut off before its end marker
            samples = window_samples(trace + key + ending + trace.replace('KeyError: title', 'ValueError: later'),
                                     chunk_chars=400, overlap_lines=5)
            self.assertFalse(any('SECRETLINE' in sample for _, sample in samples), ending)
            self.assertTrue(any('KeyError: title' in sample for _, sample in samples))

    def test_window_samples_use_the_tail_parser_including_jvm_throwable(self):
        from liveprobe.application_runner.detect import exception_samples, window_samples
        jvm = ('2026-11-02T01:00:00Z java.lang.Throwable: boom\n'
               '2026-11-02T01:00:00Z \tat com.example.Catalog.list(Catalog.java:42)\n'
               '2026-11-02T01:00:00Z \tat com.example.Api.handle(Api.java:7)\n')
        noise = ''.join(f'2026-11-02T01:01:{i % 60:02d}Z {{"event": "http_access", "status": 200}}\n' for i in range(300))
        self.assertEqual([sample for _, sample in window_samples(jvm + noise, chunk_chars=2000)][:1], exception_samples(jvm)[:1])

    def test_window_samples_never_cut_a_credential_before_redaction(self):
        from liveprobe.application_runner.detect import window_samples
        long_token = 'tok-' + 'A' * 5000 + '-tail-secret-marker'
        line = ('2026-11-02T01:00:00Z ValueError: failed authorization="Bearer ' + long_token + '"\n'
                '2026-11-02T01:00:00Z   File "/app/app.py", line 9, in call\n')
        trace = '2026-11-02T01:00:00Z Traceback (most recent call last):\n' + line
        samples = window_samples(trace)
        self.assertTrue(samples)
        self.assertFalse(any('secret-marker' in sample or 'AAAAAAAAAA' in sample for _, sample in samples))

    def test_back_to_back_private_keys_on_one_line_are_both_removed(self):
        from liveprobe.application_runner.detect import strip_private_keys
        one = '-----BEGIN RSA PRIVATE KEY-----FIRSTBODY-----END RSA PRIVATE KEY-----'
        two = '-----BEGIN EC PRIVATE KEY-----SECONDBODY-----END EC PRIVATE KEY-----'
        out = strip_private_keys('before ' + one + two + ' after\n-----BEGIN PRIVATE KEY-----\nOPENBODY\n')
        self.assertNotIn('FIRSTBODY', out);self.assertNotIn('SECONDBODY', out);self.assertNotIn('OPENBODY', out)
        self.assertTrue(out.startswith('before ') and ' after' in out)

    def test_window_samples_are_distinct_by_exception_location(self):
        from liveprobe.application_runner.detect import window_samples
        def jvm(t, line):
            return (f'2026-11-02T01:{t}Z java.lang.IllegalStateException: boom\n'
                    f'2026-11-02T01:{t}Z \tat com.example.Catalog.list(Catalog.java:{line})\n')
        noise = ''.join(f'2026-11-02T01:30:{i % 60:02d}Z {{"event": "http_access", "status": 200}}\n' for i in range(40))
        text = jvm('00:00', 7) + noise + ''.join(jvm(f'{10 + i}:00', 42) + noise for i in range(6))
        keys = [key for key, _ in window_samples(text, chunk_chars=1500, overlap_lines=2)]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(any('Catalog.java:7' in key for key in keys))

    def test_detector_reads_only_the_tail(self):
        import json as _json
        from liveprobe.application_runner.deploy import KubeTransport
        from test_runner_observation import RestartLogHTTP
        api = RestartLogHTTP()
        api.add('crashed', waiting=True)
        KubeTransport(api).logs('dev', 'catalog', '2026-11-02T00:00:00Z')
        reads = [dict(kwargs.get('query_params') or []) for path, _, kwargs in api.calls if path.endswith('/log')]
        self.assertTrue(reads and all('tailLines' in query for query in reads), _json.dumps(reads))

    def test_window_samples_stop_within_their_time_budget(self):
        import time
        from liveprobe.application_runner.detect import window_samples
        dotted = ('a.' * 2000 + 'x\n') * 256  # ~1 MiB of long dotted identifiers without any exception
        started = time.monotonic()
        window_samples(dotted, budget_s=1.0)
        self.assertLess(time.monotonic() - started, 6)

    def test_signature_ignores_following_access_records_and_timestamp_changes(self):
        from liveprobe.application_runner.detect import exception_sample,signature
        first='2026-11-02T01:00:00Z ERROR\n2026-11-02T01:00:00Z Traceback (most recent call last):\n2026-11-02T01:00:00Z   File "/app/app.py", line 8, in handle\n2026-11-02T01:00:00Z KeyError: display_name\n2026-11-02T01:00:00Z INFO access duration=0.1'
        second=first.replace('01:00:00Z','01:01:00Z').replace('duration=0.1','duration=0.7')
        self.assertNotIn('INFO access',exception_sample(first))
        self.assertEqual(signature(exception_sample(first)),signature(exception_sample(second)))

    def test_detector_dry_run_zero_io_and_no_plain_error_signature(self):
        from liveprobe.application_runner.detect import Detector,exception_sample
        self.assertIsNone(exception_sample('ERROR http status=500\nINFO healthy'))
        self.assertIsNotNone(exception_sample('java.lang.IllegalStateException: broken\n\tat demo.Main.run(Main.java:4)'))
        class Forbidden:
            def __getattr__(self,name):raise AssertionError('dry run touched transport')
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)/'absent'
            out=Detector(Registry(ROOT),Forbidden(),Forbidden(),state).run('dev',['catalog'],'2026-11-02T00:00:00Z',dry_run=True)
            self.assertEqual(out['writes'],0);self.assertFalse(state.exists())
    def test_cli_detect_and_fixture_dry_run_need_no_runtime_or_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            for command in (['detect','--environment','dev','--service','catalog'],['build-fixture','--fixture','catalog-title-key','--environment','dev']):
                state=Path(tmp)/'absent'
                proc=subprocess.run([sys.executable,'-B',str(ROOT/'scripts/liveprobe-application-runner.py'),*command,'--dry-run','--state-dir',str(state)],capture_output=True,text=True,cwd=ROOT)
                self.assertEqual(proc.returncode,0,proc.stderr)
                self.assertEqual(json.loads(proc.stdout)['writes'],0);self.assertFalse(state.exists())

def test_cli_detect_prd_defaults_to_production_profiles(tmp_path, monkeypatch, capsys):
    from liveprobe.application_runner import cli, deploy

    runtime = tmp_path / 'runtime.json'
    runtime.write_text('{"kube_api":"http://127.0.0.1:8001"}')
    logs = Mock(return_value=[])
    monkeypatch.setattr(deploy.KubeTransport, 'logs', logs)
    arguments = ['detect', '--environment', 'prd', '--state-dir', str(tmp_path / 'state'),
                 '--api-url', 'http://127.0.0.1:8000', '--machine-token-file', str(tmp_path / 'no-token'),
                 '--runtime-config', str(runtime), '--since', '2026-11-23T00:00:00Z']

    assert cli.main(arguments) == 0
    assert json.loads(capsys.readouterr().out)['ok'] is True
    assert [call.args for call in logs.call_args_list] == [
        ('prd', service, '2026-11-23T00:00:00Z')
        for service in sorted(Registry(ROOT).catalog['service_to_system'])
    ]
    with pytest.raises(ValueError, match='target_group_mismatch'):
        cli.main([*arguments, '--service', 'lp-eval-order-pulse'])
    assert logs.call_count == 9
    assert cli.main(['detect', '--environment', 'prd', '--dry-run']) == 0
    registry = Registry(ROOT)
    assert set(json.loads(capsys.readouterr().out)['profiles']) == {
        registry.get(service)['id'] for service in registry.catalog['service_to_system']
    }


if __name__=='__main__':unittest.main()
