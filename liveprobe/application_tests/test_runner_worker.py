"""claim/heartbeat/result·dry-run·지속 결과 영수증 회귀."""
from pathlib import Path
import sys
import tempfile
import time
import unittest
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))


class WorkerTests(unittest.TestCase):
    def test_only_structured_heartbeat_refusals_have_definite_meaning(self):
        import io
        import json
        from unittest.mock import Mock
        from urllib.error import HTTPError
        from urllib.request import Request
        from liveprobe.application_runner.worker import API, EvaluationWriteRefused, JobWithdrawn

        api = API('http://localhost', None)
        def check(body, expected, message, path='heartbeat', status=409):
            request = Request(api.url + '/runner/jobs/abc/' + path)
            api.opener = Mock()
            api.opener.open.side_effect = HTTPError(request.full_url, status, '', {}, io.BytesIO(body))
            with self.subTest(body=body[:100], path=path, status=status), self.assertRaisesRegex(expected, message):
                api._json_response(request, 5)

        for code, expected in [('evaluation_write_refused', EvaluationWriteRefused), ('safe_mode', JobWithdrawn)]:
            detail = {'code': code, 'message_ko': '거부'}
            for envelope in (detail, {'detail': detail}):
                body = json.dumps(envelope).encode()
                check(body, expected, code)
                check(body, OSError, 'application_api_transport_failed', path='result')
                check(body, OSError, 'application_api_transport_failed', status=403)
        for malformed in (None, [], {}, {'detail': 'evaluation_write_refused'}, {'detail': []},
                          {'code': ['safe_mode']}, {'detail': {'code': 'job_fence_conflict'}},
                          {'code': 'job_fence_conflict', 'detail': {'code': 'evaluation_write_refused'}}):
            check(json.dumps(malformed).encode(), OSError, 'application_api_transport_failed')
        duplicate = b'{"code":"job_fence_conflict","code":"evaluation_write_refused","message_ko":"denied"}'
        valid = b'{"code":"evaluation_write_refused","message_ko":"denied"}'
        for body in (b'{', valid.ljust(8192) + b'!', duplicate, b'{"detail":' + duplicate + b'}',
                     b'{"detail":null,"detail":' + valid + b'}', b'{"detail":' + valid + b',"extra":true}',
                     b'{"code":"safe_mode"}', b'{"code":"safe_mode","message_ko":null}',
                     b'{"code":"safe_mode","message_ko":"denied","extra":true}'):
            check(body, OSError, 'application_api_transport_failed')

    def test_a_refused_finish_keeps_the_dispatch_receipt_for_reconciliation(self):
        from unittest.mock import Mock
        from liveprobe.application_runner.worker import EvaluationWriteRefused, submit_dispatch_finish

        api = Mock()
        api.post.side_effect = EvaluationWriteRefused('evaluation_write_refused')
        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / 'dispatch.json'
            receipt.write_text('{}')
            with self.assertRaisesRegex(OSError, 'evaluation_dispatch_not_acknowledged'):
                submit_dispatch_finish(api, '/heartbeat', {'dispatch_id': 'd'}, receipt)
            self.assertTrue(receipt.exists())

    def test_dry_run_zero_claims_and_result_contract(self):
        try:
            from liveprobe.application_runner.worker import Worker, redact
        except ImportError:
            self.fail('호스트 worker 구현이 없습니다')
        class API:
            def __init__(self):self.calls=[]
            def post(self,path,body,timeout=20):
                self.calls.append((path,body))
                if path.endswith('/claim'):
                    return {'job':{'id':'job-1','kind':'collect','incident_id':'i','payload':{},'lease_token':'synthetic-lease','fencing_token':4,'idempotency_key':'job-key','lease_expires_at':time.time()+120}}
                return {'ok':True,'lease_expires_at':time.time()+120}
        class Executor:
            def __init__(self):self.calls=[]
            def execute(self,job):self.calls.append(job);return {'ok':True,'evidence':[]}
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)/'state';api=API();executor=Executor()
            worker=Worker(api,executor,state,'worker-1',heartbeat_seconds=0.01)
            self.assertEqual(worker.once(dry_run=True)['claimed'],False)
            self.assertFalse(state.exists());self.assertEqual(api.calls,[]);self.assertEqual(executor.calls,[])
            worker.once()
            paths=[c[0] for c in api.calls]
            self.assertEqual(paths[0],'/runner/claim')
            self.assertIn('/runner/jobs/job-1/heartbeat',paths)
            result=next(body for path,body in api.calls if path.endswith('/result'))
            self.assertEqual(set(result),{'lease_token','fencing_token','result'})
            self.assertEqual(result['fencing_token'],4)
            self.assertTrue(result['result']['ok'])
            worker.once()
            self.assertEqual(len(executor.calls),1)
            self.assertEqual(redact('Authorization: Bearer sensitive-value password=hidden-value'), '[정제] [정제]')

    def test_json_log_credentials_are_redacted_before_evidence_and_signal(self):
        from liveprobe.application_runner.worker import redact
        raw='{"password":"synthetic-do-not-export", "token": "synthetic-do-not-export", "Authorization":"Bearer synthetic-do-not-export"}'
        clean=redact(raw)
        self.assertTrue('synthetic-do-not-export' not in clean,'JSON credential value survived redaction')
        self.assertEqual(clean.count('[정제]'),3)

    def test_result_delivery_failure_never_reexecutes_job(self):
        try:
            from liveprobe.application_runner.worker import Worker
        except ImportError:self.fail('호스트 worker 구현이 없습니다')
        class API:
            fail=True
            def post(self,path,body,timeout=20):
                if path.endswith('claim'):return {'job':{'id':'j','kind':'deploy','payload':{},'lease_token':'lease','fencing_token':1,'idempotency_key':'key','lease_expires_at':time.time()+120}}
                if path.endswith('result') and self.fail:raise OSError('전송 실패')
                return {'ok':True,'lease_expires_at':time.time()+120}
        class Executor:
            count=0
            def execute(self,job):self.count+=1;return {'ok':False,'write_outcome':'unknown'}
        with tempfile.TemporaryDirectory() as tmp:
            api=API();executor=Executor();worker=Worker(api,executor,Path(tmp),'w')
            with self.assertRaises(OSError):worker.once()
            api.fail=False;worker.once()
            self.assertEqual(executor.count,1)

if __name__=='__main__':unittest.main()
