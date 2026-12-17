"""실제 배포 조정기를 돌리고 K8s/HTTP transport만 치환한다."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from contextlib import nullcontext
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from liveprobe.application_runner.profiles import Registry,digest


GENERIC_PATCH_STATUS = {
    'kind': 'Status', 'apiVersion': 'v1', 'metadata': {}, 'status': 'Failure',
    'message': 'the server rejected our request due to an error in our request',
    'reason': 'Invalid', 'details': {}, 'code': 422,
}


class DeployTests(unittest.TestCase):
    def setUp(self):
        self.registry = Registry(ROOT)
        self.image = self.registry.images['catalog']
        self.candidate = 'liveprobe/catalog@sha256:' + 'b' * 64
        self.command = "cat > /tmp/init.sql <<'SQL'\nSELECT '한국어 & > <\u2028\u2029';\nSQL"
        self.doc = {
            'metadata': {'uid': 'original-uid', 'resourceVersion': '7'},
            'spec': {'template': {'spec': {'containers': [
                {'name': 'catalog', 'image': self.image},
                {'name': 'postgres', 'command': ['/bin/sh', '-c', self.command]},
            ]}}},
        }

    def payload(self):
        from liveprobe.application_runner.deploy import summarize
        target = summarize(self.doc, 'dev', 'catalog', self.registry)
        target['previous_image'] = target.pop('image')
        return {'stage': 'dev', 'targets': [target], 'artifact': {'image': self.candidate},
                'authorization_kind': 'auto_dev', 'release_id': 'release',
                'attempt_id': 'attempt', 'idempotency_key': 'test'}

    def test_json_patch_encoder_preserves_ascii_and_literal_escape_sequences(self):
        from liveprobe.app.json_patch import encode_json_patch

        plain = [{'op': 'test', 'path': '/metadata/annotations', 'value': {'key': r'\u003c'}}]
        self.assertEqual(encode_json_patch(plain).encode(), json.dumps(plain).encode())
        mixed = [{'op': 'test', 'path': '/metadata/annotations', 'value': {'<>&': '한국어\u2028\u2029'}}]
        expected = r'[{"op": "test", "path": "/metadata/annotations", "value": {"\u003c\u003e\u0026": "한국어\u2028\u2029"}}]'
        self.assertEqual(encode_json_patch(mixed).encode(), expected.encode())
        self.assertEqual(json.loads(expected), mixed)

    def test_sdk_sends_whole_template_test_with_apiserver_string_encoding(self):
        from kubernetes import client
        from urllib3 import HTTPResponse
        from liveprobe.application_runner.deploy import Deployer, KubeTransport, identity_tests

        class Pool:
            def request(self, method, url, **kwargs):
                self.request_args = method, url, kwargs
                return HTTPResponse(body=b'{}', status=200, reason='OK')

        payload = self.payload()
        ops = identity_tests(self.doc) + Deployer.image_patch(self.doc, payload['targets'][0], payload)
        pool = Pool()
        with client.ApiClient(client.Configuration(host='https://example.invalid')) as api:
            api.rest_client.pool_manager = pool
            KubeTransport(api).patch('dev', 'catalog', ops)
        method, _, kwargs = pool.request_args
        self.assertEqual(method, 'PATCH')
        self.assertEqual(kwargs['headers']['Content-Type'], 'application/json-patch+json')
        body = kwargs['body']
        self.assertIsInstance(body, bytes)
        encoded_command = (
            r'''"cat \u003e /tmp/init.sql \u003c\u003c'SQL'\nSELECT '한국어 \u0026 \u003e \u003c\u2028\u2029';\nSQL"'''
        ).encode()
        self.assertIn(encoded_command, body)
        self.assertEqual(json.loads(body), ops)
        self.assertEqual(next(op['value'] for op in json.loads(body) if op['path'] == '/spec/template'),
                         self.doc['spec']['template'])

    def test_evaluation_patch_rejection_retries_and_persists_only_known_path(self):
        from kubernetes.client import ApiException
        from liveprobe.application_runner.deploy import Deployer, KubeTransport

        class API:
            def __init__(self, message, code):
                self.message = message
                self.code = code
                self.patches = 0

            def call_api(api, path, method, **kwargs):
                if method == 'GET':
                    return deepcopy(self.doc)
                api.patches += 1
                exc = ApiException(status=api.code)
                exc.body = json.dumps({'kind': 'Status', 'reason': 'Invalid' if api.code == 422 else 'Conflict',
                                       'message': api.message, 'code': api.code,
                                       'details': {'name': 'secret-value'}})
                raise exc

        cases = [
            (422, 'testing value /spec/template failed: test failed', 'patch_test_failed', '/spec/template'),
            (422, 'test operation does not apply: is missing path: /spec/template: missing value',
             'patch_test_failed', '/spec/template'),
            (422, 'testing value /metadata/resourceVersion failed: test failed', 'cas_conflict',
             '/metadata/resourceVersion'),
            (422, 'testing value /metadata/uid failed: test failed', 'cas_conflict', '/metadata/uid'),
            (422, 'testing value /unsubmitted/secret-value failed: test failed', 'patch_test_failed', None),
            (409, 'the object has been modified; please apply your changes to the latest version and try again',
             'cas_conflict', '/metadata/resourceVersion'),
            (409, 'the server reported a conflict', 'cas_conflict', None),
            (422, 'the server rejected our request due to an error in our request', 'patch_rejected', None),
            (422, 'spec.template: Invalid value: secret-value', 'patch_rejected', None),
        ]
        for status, message, code, error_path in cases:
            with self.subTest(status=status, code=code, error_path=error_path), tempfile.TemporaryDirectory() as tmp:
                api = API(message, status)
                transport = KubeTransport(api)
                transport.evaluation_origin = True
                transport.evaluation_dispatch = lambda target: nullcontext(lambda: 20)
                payload = self.payload()
                deployer = Deployer(self.registry, transport, tmp)
                result = deployer.deploy(payload, 3)
                self.assertEqual((result['write_outcome'], result['error']), ('not_written', code))
                self.assertNotIn('error_path', result)
                self.assertEqual(api.patches, 3)
                raw = deployer.state_path(payload).read_text()
                self.assertNotIn('secret-value', raw)
                journal = json.loads(raw)['result']
                self.assertEqual(journal.pop('error_path', None), error_path)
                self.assertEqual(journal, result)
                self.assertEqual(deployer.deploy(payload, 3), result)
                self.assertEqual(api.patches, 3)

    def test_sdk_generic_422_classifies_the_submitted_tests_from_readback(self):
        from kubernetes import client
        from urllib3 import HTTPResponse
        from liveprobe.application_runner.deploy import Conflict, KubeTransport, identity_tests, pointer

        class Pool:
            def __init__(self, readback, read_status, patch_status):
                self.readback = readback
                self.read_status = read_status
                self.patch_status = patch_status
                self.calls = []

            def request(self, method, url, **kwargs):
                self.calls.append((method, url))
                code = 422 if method == 'PATCH' else self.read_status
                value = self.patch_status if method == 'PATCH' else self.readback
                return HTTPResponse(body=json.dumps(value).encode(), status=code,
                                    headers={'Content-Type': 'application/json'})

        template = self.doc['spec']['template']
        template_test = {'op': 'test', 'path': '/spec/template', 'value': template}
        marker_path = pointer('liveprobe.io/test~marker')
        marker_test = {'op': 'test', 'path': marker_path, 'value': 'expected-marker-value'}
        marker_doc = deepcopy(self.doc)
        marker_doc['metadata']['annotations'] = {'liveprobe.io/test~marker': 'observed-marker-value'}
        missing_marker_doc = deepcopy(marker_doc)
        missing_marker_doc['metadata']['annotations'].clear()
        template_doc = deepcopy(self.doc)
        template_doc['spec']['template']['spec']['containers'][1]['command'][2] = 'changed-command-value'
        uid_doc = deepcopy(template_doc)
        uid_doc['metadata']['uid'] = 'changed-uid-value'
        version_doc = deepcopy(template_doc)
        version_doc['metadata']['resourceVersion'] = '8'
        reordered_doc = deepcopy(self.doc)
        reordered_containers = reordered_doc['spec']['template']['spec']['containers']
        reordered_containers[0] = dict(reversed(reordered_containers[0].items()))
        bool_doc = deepcopy(self.doc)
        bool_doc['spec']['template']['spec']['containers'][0]['securityContext'] = {'runAsUser': False}
        number_path = '/spec/template/spec/containers/0/securityContext/runAsUser'
        number_test = {'op': 'test', 'path': number_path, 'value': 0}
        no_message = dict(GENERIC_PATCH_STATUS, message='')
        detailed = dict(GENERIC_PATCH_STATUS, message='Deployment is invalid: spec.template: Invalid value')
        cases = [
            ('uid first', template_test, uid_doc, 200, GENERIC_PATCH_STATUS, 'cas_conflict', '/metadata/uid'),
            ('version first', template_test, version_doc, 200, GENERIC_PATCH_STATUS, 'cas_conflict',
             '/metadata/resourceVersion'),
            ('template', template_test, template_doc, 200, GENERIC_PATCH_STATUS, 'patch_test_failed', '/spec/template'),
            ('escaped annotation', marker_test, marker_doc, 200, GENERIC_PATCH_STATUS, 'patch_test_failed', marker_path),
            ('missing annotation', marker_test, missing_marker_doc, 200, GENERIC_PATCH_STATUS, 'patch_test_failed',
             marker_path),
            ('array index and JSON value type', number_test, bool_doc, 200, GENERIC_PATCH_STATUS, 'patch_test_failed',
             number_path),
            ('matching tests', template_test, self.doc, 200, GENERIC_PATCH_STATUS, 'patch_rejected', None),
            ('key order', template_test, reordered_doc, 200, GENERIC_PATCH_STATUS, 'patch_rejected', None),
            ('read failure', template_test, {}, 503, GENERIC_PATCH_STATUS, 'patch_rejected', None),
            ('empty message', template_test, version_doc, 200, no_message, 'cas_conflict', '/metadata/resourceVersion'),
            ('validation message', template_test, uid_doc, 200, detailed, 'patch_rejected', None),
        ]
        for label, test, readback, status, patch_status, code, path in cases:
            with self.subTest(label=label):
                operations = [test, *identity_tests(self.doc),
                              {'op': 'replace', 'path': '/spec/template/spec/containers/0/image',
                               'value': self.candidate}]
                pool = Pool(readback, status, patch_status)
                with client.ApiClient(client.Configuration(host='https://example.invalid')) as api:
                    api.rest_client.pool_manager = pool
                    with self.assertRaises(Conflict) as captured:
                        KubeTransport(api).patch_deploy('dev', 'catalog', operations)
                self.assertEqual((str(captured.exception), captured.exception.error_path), (code, path))
                url = 'https://example.invalid/apis/apps/v1/namespaces/dev/deployments/catalog'
                expected_calls = [('PATCH', url)] if label == 'validation message' else [('PATCH', url), ('GET', url)]
                self.assertEqual(pool.calls, expected_calls)

    def test_evaluation_generic_422_preserves_retries_and_rejection_certainty(self):
        from kubernetes.client import ApiException
        from liveprobe.application_runner.deploy import Deployer, KubeTransport, MARKERS, pointer

        class API:
            def __init__(self, fail_readback):
                self.calls = []
                self.fail_readback = fail_readback

            def call_api(api, path, method, **kwargs):
                is_readback = method == 'GET' and api.calls[-1:] == ['PATCH']
                api.calls.append(method)
                if method == 'PATCH':
                    exc = ApiException(status=422)
                    exc.body = json.dumps(GENERIC_PATCH_STATUS)
                    raise exc
                if is_readback and api.fail_readback:
                    raise ApiException(status=503)
                return deepcopy(doc)

        payload = self.payload()
        payload['prior_markers'] = dict.fromkeys(MARKERS, 'expected-marker-value')
        doc = deepcopy(self.doc)
        doc['metadata']['annotations'] = dict.fromkeys(MARKERS, 'observed-marker-value')
        for fail_readback, code, path in [(False, 'patch_test_failed', pointer(MARKERS[0])),
                                         (True, 'patch_rejected', None)]:
            with self.subTest(fail_readback=fail_readback), tempfile.TemporaryDirectory() as tmp:
                api = API(fail_readback)
                transport = KubeTransport(api)
                transport.evaluation_origin = True
                transport.evaluation_dispatch = lambda target: nullcontext(lambda: 20)
                deployer = Deployer(self.registry, transport, tmp)
                result = deployer.deploy(payload, 3)
                self.assertEqual((result['write_outcome'], result['error']), ('not_written', code))
                self.assertNotIn('error_path', result)
                self.assertEqual(api.calls, ['GET', 'PATCH', 'GET'] * 3)
                raw = deployer.state_path(payload).read_text()
                self.assertNotIn('expected-marker-value', raw)
                self.assertNotIn('observed-marker-value', raw)
                self.assertNotIn(GENERIC_PATCH_STATUS['message'], raw)
                journal = json.loads(raw)['result']
                self.assertEqual(journal.pop('error_path', None), path)
                self.assertEqual(journal, result)
                self.assertEqual(deployer.deploy(payload, 3), result)
                self.assertEqual(api.calls, ['GET', 'PATCH', 'GET'] * 3)

    def test_deploy_precheck_records_spec_or_identity_path_without_values(self):
        from liveprobe.application_runner.deploy import Deployer, KubeTransport

        class API:
            def call_api(api, path, method, **kwargs):
                self.assertEqual(method, 'GET')
                return deepcopy(self.doc)

        for key, error_path in {'uid': '/metadata/uid', 'resource_version': '/metadata/resourceVersion',
                                'template_sha256': '/spec/template'}.items():
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                payload = self.payload()
                payload['targets'][0][key] = 'stale-value'
                deployer = Deployer(self.registry, KubeTransport(API()), tmp)
                result = deployer.deploy(payload, 3)
                self.assertEqual((result['write_outcome'], result['error']), ('not_written', 'cas_conflict'))
                self.assertNotIn('error_path', result)
                raw = deployer.state_path(payload).read_text()
                self.assertEqual(json.loads(raw)['result']['error_path'], error_path)
                self.assertNotIn('stale-value', raw)

    def test_deploy_result_and_replay_omit_journal_pointer(self):
        from liveprobe.application_runner.deploy import Conflict, Deployer

        class RejectingTransport:
            def read(api, environment, service):
                return deepcopy(self.doc)
            def patch(api, environment, service, operations):
                raise Conflict('patch_test_failed', '/metadata')

        with tempfile.TemporaryDirectory() as tmp:
            payload = self.payload()
            deployer = Deployer(self.registry, RejectingTransport(), tmp)
            first = deployer.deploy(payload, 3)
            replay = deployer.deploy(payload, 3)
            journal = json.loads(deployer.state_path(payload).read_text())['result']
            self.assertEqual(journal['error_path'], '/metadata')
            self.assertNotIn('error_path', first)
            self.assertNotIn('error_path', replay)
            self.assertEqual(first, replay)
            self.assertEqual(first['error'], 'patch_test_failed')

    def test_deploy_rejection_pointer_stays_in_the_deployment_journal(self):
        from kubernetes.client import ApiException
        from liveprobe.application_runner.deploy import Deployer, KubeTransport
        from liveprobe.application_runner.executor import Executor
        from liveprobe.application_runner.worker import Worker, durable_write

        payload = self.payload()
        payload['artifact'].update(source_snapshot_id='snapshot', diff_sha256='d' * 64,
                                   source_tree_sha256='e' * 64, build_receipt_sha256='f' * 64)

        class KubernetesAPI:
            patches = 0

            def call_api(api, path, method, **kwargs):
                if method == 'GET':
                    return deepcopy(self.doc)
                api.patches += 1
                exc = ApiException(status=422)
                exc.body = json.dumps(dict(GENERIC_PATCH_STATUS, message='testing value /metadata failed: test failed'))
                raise exc

        class CoreAPI:
            def __init__(self):
                self.reports = []

            def post(api, path, body, timeout=20):
                expires = time.time() + 120
                if path.endswith('/claim'):
                    return {'job': {'id': 'deploy', 'kind': 'deploy', 'payload': payload, 'lease_token': 'lease',
                                    'fencing_token': 3, 'idempotency_key': payload['idempotency_key'],
                                    'lease_expires_at': expires}}
                if path.endswith('/result'):
                    api.reports.append(body['result'])
                    if len(api.reports) == 1:
                        raise OSError('result response lost')
                return {'ok': True, 'lease_expires_at': expires}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api, kube = CoreAPI(), KubernetesAPI()
            transport = KubeTransport(kube)
            executor = Executor(self.registry, transport, SimpleNamespace(), root, {'runner_role': 'cluster'})
            durable_write(executor.artifact_receipt(executor.artifact_key(payload['artifact'])), {'ok': True})
            worker = Worker(api, executor, root, 'fixture-worker', role='cluster')
            with self.assertRaisesRegex(OSError, 'result response lost'):
                worker.once()
            worker.once()
            deployer = Deployer(self.registry, transport, root / 'deployments')
            journal = json.loads(deployer.state_path(payload).read_text())['result']
            self.assertEqual(journal.pop('error_path'), '/metadata')
            self.assertEqual((journal['write_outcome'], journal['error']), ('not_written', 'patch_test_failed'))
            self.assertEqual(api.reports, [journal, journal])
            self.assertEqual(kube.patches, 1)

    def test_marker_removal_keeps_main_rejection_handling(self):
        from kubernetes.client import ApiException
        from liveprobe.application_runner.deploy import Conflict, Deployer, KubeTransport, marker_values

        payload = self.payload()
        markers = marker_values(payload, 3)
        doc = deepcopy(self.doc)
        doc['metadata']['annotations'] = markers
        doc['spec']['template']['spec']['containers'][0]['image'] = self.candidate

        class API:
            def __init__(self):
                self.calls = []

            def call_api(self, path, method, **kwargs):
                self.calls.append(method)
                if method == 'GET':
                    return deepcopy(doc)
                exc = ApiException(status=422)
                exc.body = json.dumps(GENERIC_PATCH_STATUS)
                raise exc

        with tempfile.TemporaryDirectory() as tmp:
            api = API()
            transport = KubeTransport(api)
            transport.evaluation_origin = True
            transport.evaluation_dispatch = lambda target: nullcontext(lambda: 20)
            deployer = Deployer(self.registry, transport, tmp)
            path = deployer.state_path(payload)
            deployer.store(path, {'payload_sha256': digest(payload), 'markers': markers,
                                  'result': {'ok': True, 'write_outcome': 'written', 'verification': [{}]}})
            with self.assertRaisesRegex(Conflict, '^cas_conflict$'):
                deployer.release_confirmed(payload)
            self.assertEqual(api.calls, ['GET', 'PATCH'] * 3)
            self.assertEqual(json.loads(path.read_text())['marker_removal'], 'not_sent')

    def test_cas_readback_unknown_and_cross_group_guards(self):
        try:
            from liveprobe.application_runner.deploy import Deployer, summarize, Conflict
        except ImportError:
            self.fail('배포 CAS 구현이 없습니다')
        image='liveprobe/payment@sha256:'+'a'*64
        new='liveprobe/payment@sha256:'+'b'*64
        doc={'metadata':{'uid':'u1','resourceVersion':'7','annotations':{}},'spec':{'template':{'metadata':{'labels':{'app':'payment'}},'spec':{'containers':[{'name':'payment','image':image}]}}},'status':{'observedGeneration':1,'updatedReplicas':1,'readyReplicas':1,'availableReplicas':1},'generation':1}
        class Transport:
            def __init__(self): self.doc=deepcopy(doc);self.patches=[];self.lose=False;self.conflict=False;self.unreadable=False
            def read(self,env,service):
                if self.unreadable: raise OSError('정적 오류')
                return deepcopy(self.doc)
            def patch(self,env,service,ops):
                self.patches.append(ops)
                if self.conflict: raise Conflict('cas_conflict')
                for op in ops:
                    if op['op']=='add' and op['path'].startswith('/metadata/annotations/'):
                        self.doc['metadata']['annotations'][op['path'].split('/')[-1].replace('~1','/')]=op['value']
                    if op['op']=='replace' and op['path'].endswith('/image'):
                        self.doc['spec']['template']['spec']['containers'][0]['image']=new
                self.doc['metadata']['resourceVersion']=str(int(self.doc['metadata']['resourceVersion'])+1)
                if self.lose and any(o['op']=='replace' for o in ops): self.unreadable=True;raise TimeoutError()
            def pods(self,env,service): return [{'image':new,'image_id':new,'ready':True,'owned':True}]
            def business(self,env,service,path): return {'status':200,'body':{'payments':[{'amount':100,'charged_amount':100}], 'processed':1}}
        registry=Registry(ROOT)
        target={**summarize(doc,'dev','payment',registry),'previous_image':image}
        payload={'stage':'dev','targets':[target],'artifact':{'image':new,'affected_services':['payment']},'authorization_kind':'auto_dev','release_id':'release','attempt_id':'attempt','idempotency_key':'idem'}
        with tempfile.TemporaryDirectory() as tmp:
            t=Transport();runner=Deployer(registry,t,Path(tmp))
            result=runner.deploy(payload,3)
            self.assertTrue(result['ok'])
            self.assertEqual(result['write_outcome'],'written')
            paths={op['path'] for op in t.patches[1] if op['op']=='test'}
            self.assertTrue({'/metadata/uid','/metadata/resourceVersion','/spec/template','/metadata/annotations/liveprobe.io~1application-owner','/metadata/annotations/liveprobe.io~1application-lease','/metadata/annotations/liveprobe.io~1application-fence'}.issubset(paths))
            runner.deploy(payload,3)
            self.assertEqual(len(t.patches),2)
        with tempfile.TemporaryDirectory() as tmp:
            t=Transport();t.lose=True;runner=Deployer(registry,t,Path(tmp))
            result=runner.deploy(payload,3)
            self.assertFalse(result['ok']);self.assertEqual(result['write_outcome'],'unknown')
            runner.deploy(payload,3)
            self.assertEqual(len(t.patches),2)
            t.unreadable=False
            self.assertTrue(runner.reconcile(payload,3)['ok'])
            self.assertEqual(len(t.patches),2)
        with tempfile.TemporaryDirectory() as tmp:
            t=Transport();t.conflict=True;runner=Deployer(registry,t,Path(tmp))
            out=runner.deploy(payload,3)
            self.assertEqual(out['error'],'cas_conflict');self.assertEqual(out['write_outcome'],'not_written')
            runner.deploy(payload,3);self.assertEqual(len(t.patches),1)
            bad=deepcopy(payload);bad['targets'][0]['system']='samsung-delivery'
            with self.assertRaises(ValueError): runner.deploy(bad,3)
            bad=deepcopy(payload);bad['stage']='prd';bad['authorization_kind']='auto_dev'
            with self.assertRaises(ValueError): runner.deploy(bad,3)

    def test_raw_sdk36_response_types_map_and_business_body_rejection(self):
        try:
            from liveprobe.application_runner.deploy import KubeTransport, validate_business
        except ImportError:
            self.fail('SDK 어댑터 구현이 없습니다')
        class API:
            def call_api(self,*args,**kwargs):
                self.args=args;self.kwargs=kwargs;return {}
        api=API();transport=KubeTransport(api)
        transport.patch('dev','payment',[{'op':'test','path':'/metadata/uid','value':'u'}])
        self.assertEqual(api.kwargs['response_types_map'],{200:'object',201:'object'})
        self.assertEqual(api.kwargs['header_params']['Content-Type'],'application/json-patch+json')
        p=Registry(ROOT).get('payment')
        with self.assertRaises(ValueError):validate_business(p,{'status':200,'body':{'healthy':True}})
        with self.assertRaises(ValueError):validate_business(p,{'status':200,'body':{'payments':[{'amount':100,'charged_amount':200}]}})

if __name__=='__main__':unittest.main()
