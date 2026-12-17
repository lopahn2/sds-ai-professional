"""UID/RV/이미지/template CAS와 결과불명 재조회. 자동 원복/재쓰기는 없다."""
from contextlib import contextmanager, nullcontext
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
from .profiles import digest, manifest_image, registered_manifest, same_manifest

from liveprobe.app.application.catalog import container_name
from liveprobe.app.application.source_proof import deployment_owned_pods
from liveprobe.app.json_patch import encode_json_patch
from liveprobe.app.kube_transport import MutationTransport
from liveprobe.app.runtime_fencing import OWNER_ANNOTATION, LEASE_ANNOTATION, FENCE_ANNOTATION
MARKERS=(OWNER_ANNOTATION, LEASE_ANNOTATION, FENCE_ANNOTATION)
UID_PATH = '/metadata/uid'
VERSION_PATH = '/metadata/resourceVersion'
TEMPLATE_PATH = '/spec/template'
_IDENTITY_TEST_PATHS = (UID_PATH, VERSION_PATH)
_GENERIC_INVALID_MESSAGE = 'the server rejected our request due to an error in our request'
_MISSING = object()
_PATCH_TEST_ERRORS = (
    re.compile(r"testing value (/\S*) failed: test failed"),
    re.compile(r"test operation does not apply: is missing path: (/\S*): .*"),
    re.compile(r"error in test for path: '(/\S*)': .*"),
)


class Conflict(ValueError):
    status=409

    def __init__(self, code, error_path=None):
        super().__init__(code)
        self.error_path = error_path


def _value_at_pointer(doc, path):
    if path == '':
        return doc
    if not path.startswith('/'):
        return _MISSING
    try:
        for token in path[1:].split('/'):
            key = token.replace('~1', '/').replace('~0', '~')
            if isinstance(doc, dict):
                doc = doc[key]
            elif isinstance(doc, list) and re.fullmatch(r'0|[1-9][0-9]*', key):
                doc = doc[int(key)]
            else:
                return _MISSING
    except (KeyError, IndexError, ValueError):
        return _MISSING
    return doc


def _same_patch_value(current, expected):
    # Kubernetes compares object members by key, array elements in order, and JSON leaf bytes.
    if isinstance(current, dict) and isinstance(expected, dict):
        return current.keys() == expected.keys() and all(
            _same_patch_value(current[key], value) for key, value in expected.items())
    if isinstance(current, list) and isinstance(expected, list):
        return len(current) == len(expected) and all(
            _same_patch_value(item, value) for item, value in zip(current, expected))
    return encode_json_patch([{'value': current}]) == encode_json_patch([{'value': expected}])


def _readback_patch_conflict(operations, read_current):
    try:
        current = read_current()
    except Exception:
        # The rejection is definitive even when its cause cannot be checked.
        return Conflict('patch_rejected')
    if not isinstance(current, dict) or not isinstance(current.get('metadata'), dict):
        return Conflict('patch_rejected')
    tests = sorted((op for op in operations if op['op'] == 'test'),
                   key=lambda op: op['path'] not in _IDENTITY_TEST_PATHS)
    for op in tests:
        path = op['path']
        actual = _value_at_pointer(current, path)
        if actual is _MISSING or not _same_patch_value(actual, op['value']):
            code = 'cas_conflict' if path in _IDENTITY_TEST_PATHS else 'patch_test_failed'
            return Conflict(code, path)
    return Conflict('patch_rejected')


def patch_conflict(exc, operations, read_current):
    try:
        status = json.loads(getattr(exc, 'body', None))
    except (TypeError, ValueError):
        status = {}
    if not isinstance(status, dict):
        status = {}
    message = status.get('message')
    if not isinstance(message, str):
        message = ''
    if exc.status == 409:
        if 'the object has been modified; please apply your changes to the latest version and try again' in message:
            return Conflict('cas_conflict', VERSION_PATH)
        if 'UID in precondition:' in message:
            return Conflict('cas_conflict', UID_PATH)
        return Conflict('cas_conflict')
    if status.get('reason') == 'Invalid':
        for pattern in _PATCH_TEST_ERRORS:
            if match := pattern.fullmatch(message):
                # Copy the submitted pointer, never the API response or expected/current value.
                path = next((op['path'] for op in operations
                             if op['op'] == 'test' and op['path'] == match[1]), None)
                code = 'cas_conflict' if path in _IDENTITY_TEST_PATHS else 'patch_test_failed'
                return Conflict(code, path)
        if message == 'test failed':
            return Conflict('patch_test_failed')
        if message == _GENERIC_INVALID_MESSAGE or not message.strip():
            return _readback_patch_conflict(operations, read_current)
    return Conflict('patch_rejected')


class EvaluationWriteRefused(ValueError):
    """A synchronous denial before the Kubernetes request was sent."""


def pointer(key):
    return '/metadata/annotations/'+key.replace('~','~0').replace('/','~1')


def marker_values(payload,fence):
    return dict(zip(MARKERS,('liveprobe-application',
                f"application:{payload['release_id']}:{payload['attempt_id']}",str(fence))))


def identity_tests(doc):
    return [{'op':'test','path':UID_PATH,'value':doc['metadata']['uid']},
            {'op':'test','path':VERSION_PATH,'value':doc['metadata']['resourceVersion']}]


def owned_tests(values):
    return [{'op':'test','path':pointer(key),'value':value} for key,value in values.items()]


def acquire_patch(doc,values):
    metadata=doc['metadata'];annotations=metadata.get('annotations') or {}
    if any(key in annotations for key in MARKERS):raise Conflict('target_owned')
    ops=identity_tests(doc)
    # RFC6902 has no absent-value test. Testing the complete map (or parent
    # metadata when annotations is absent) atomically proves all three absent.
    if isinstance(metadata.get('annotations'),dict):
        ops.append({'op':'test','path':'/metadata/annotations','value':annotations})
        ops.extend({'op':'add','path':pointer(k),'value':v} for k,v in values.items())
    else:
        ops.extend([{'op':'test','path':'/metadata','value':metadata},
                    {'op':'add','path':'/metadata/annotations','value':values}])
    return ops


def summarize(doc,environment,service,registry):
    p=registry.target({'environment':environment,'service':service})
    containers=doc['spec']['template']['spec']['containers']
    container=container_name(p)
    selected=[c for c in containers if c['name']==container]
    if len(selected)!=1:
        raise ValueError('container_not_registered')
    image=selected[0]['image']
    registered_manifest(image,p['image_repository'])
    return {'environment':environment,'service':service,'system':p['system'],'uid':doc['metadata']['uid'],
            'resource_version':doc['metadata']['resourceVersion'],'container':container,'image':image,
            'template_sha256':digest(doc['spec']['template'])}


def container_path(doc, container):
    containers = doc['spec']['template']['spec']['containers']
    index = next(i for i, value in enumerate(containers) if value['name'] == container)
    return f'{TEMPLATE_PATH}/spec/containers/{index}'


def check_deploy_target(doc, observed, target, *, evaluation):
    checks = [('uid', UID_PATH), ('container', None), ('template_sha256', TEMPLATE_PATH)]
    if not evaluation:
        checks.insert(1, ('resource_version', VERSION_PATH))
    for key, path in checks:
        if observed[key] != target[key]:
            raise Conflict('cas_conflict', path or container_path(doc, observed['container']) + '/name')
    if observed['image'] != target['previous_image']:
        raise Conflict('cas_conflict', container_path(doc, observed['container']) + '/image')


def validate_business(profile,response):
    if response.get('status')!=200 or not isinstance(response.get('body'),dict):
        raise ValueError('business_http_failed')
    b=response['body']; kind=profile['verification']['kind']
    valid=False
    if kind=='payment':
        rows=b.get('payments')
        valid=isinstance(rows,list) and bool(rows) and all(type(r.get('amount')) is int and r['amount']>0 and r.get('charged_amount')==r['amount'] for r in rows)
    elif kind=='catalog':
        rows=b.get('products')
        valid=isinstance(rows,list) and bool(rows) and all(type(r.get('price')) is int and r['price']>0 for r in rows)
    elif kind=='notification':
        rows=b.get('notifications')
        valid=isinstance(rows,list) and bool(rows) and type(b.get('queue_depth')) is int and b['queue_depth']>=0 and all(r.get('status') in ('queued','sent','failed','pending') for r in rows)
    elif kind=='delivery':
        rows=b.get('deliveries')
        steps=b.get('steps',[])
        valid=isinstance(rows,list) and bool(rows) and len(steps)==4 and all(r.get('status') in steps and r.get('events') and r['events'][-1].get('status')==r['status'] for r in rows)
    elif kind=='stock':
        valid=b.get('item')=='a' and type(b.get('quantity')) is int and b['quantity']>=0 and b.get('available')==(b['quantity']>0)
    elif kind=='fixture_read':
        valid=profile['verification'].get('method')=='GET' and b=={'status':'ok'}
    elif kind=='readiness':
        valid=b.get('status')=='UP'
    elif kind=='member':
        rows=b.get('members')
        valid=isinstance(rows,list) and all(isinstance(row,dict) and row.get('id') for row in rows)
    elif kind=='order':
        inv=b.get('inventory',{})
        valid=b.get('item')=='a' and type(b.get('orderable')) is bool and inv.get('item')=='a' and b['orderable']==inv.get('available') and type(inv.get('quantity')) is int and inv['quantity']>=0
    elif kind=='domain':
        sync=b.get('sync',{})
        expected_state='source' if profile.get('mode')=='business' else 'fresh'
        valid=b.get('db_ready') is True and type(b.get('read_only')) is bool and sync.get('state')==expected_state
        if expected_state=='source':valid=valid and type(sync.get('pending_outbox')) is int and sync['pending_outbox']==0
        else:valid=valid and type(sync.get('unresolved_quarantine')) is int and sync['unresolved_quarantine']==0 and sync.get('dependency_error') is False and sync.get('storage_rebuild_required') is False and sync.get('observed_offset_lag')==0
    if not valid:
        raise ValueError('business_invariant_failed')
    receipt = {'ok':True,'body_sha256':digest(b),'profile_id':profile['id'],'status_code':response['status']}
    if kind == 'fixture_read':
        receipt['method'] = 'GET'
        receipt['path'] = profile['verification']['path']
    return receipt


def _controller(metadata, kind):
    return next((ref.get('uid') for ref in metadata.get('ownerReferences', ())
                 if ref.get('kind') == kind and ref.get('controller') is True), None)


def _log_template(template):
    labels = {key: value for key, value in template.get('metadata', {}).get('labels', {}).items()
              if key != 'pod-template-hash'}
    return {**template, 'metadata': {**template.get('metadata', {}), 'labels': labels}}


def _container_status(pod, service):
    return next((row for row in pod.get('status', {}).get('containerStatuses', ())
                 if row.get('name') == service), {})


def _container_image(spec, service):
    return next((row.get('image') for row in spec.get('containers', ()) if row.get('name') == service), None)


class KubeTransport:
    def __init__(self,api,business_reader=None,read_only=False,registry=None):
        self.api=api;self.business_reader=business_reader
        self.read_only=read_only
        self.registry=registry
        self.guard=lambda:None
        self.mutation_transport = MutationTransport.install(api)

    def container(self,env,service):
        if self.registry is None:
            return service
        profile=self.registry.target({'environment':env,'service':service})
        return container_name(profile)

    def _call(self,path,method,body=None,query=None,*,allow_missing=False,write_target=None,
              classify_deploy_rejection=False):
        if self.read_only and method != 'GET':raise ValueError('source_runner_cluster_write_forbidden')
        guard = getattr(self, 'write_guard', self.guard) if method == 'PATCH' else self.guard
        dispatch = getattr(self, 'evaluation_dispatch', None) if write_target is not None else None
        if write_target is not None and dispatch is None:
            raise EvaluationWriteRefused('evaluation_write_refused')
        permit = dispatch(write_target) if dispatch else nullcontext(guard())
        try:
            with permit as authorization:
                remaining = authorization() if dispatch else authorization
                timeout=min(20,remaining) if isinstance(remaining,(int,float)) else 20
                send = self.mutation_transport.guarded(authorization) if dispatch and self.mutation_transport else nullcontext()
                with send:
                    result=self.api.call_api(path,method,body=body,query_params=query or [],
                        header_params={'Accept':'application/json','Content-Type':'application/json-patch+json' if method=='PATCH' else 'application/json'},
                        auth_settings=['BearerToken'],response_types_map={200:'object',201:'object'},
                        _return_http_data_only=True,_request_timeout=timeout)
            self.guard()
            return result
        except EvaluationWriteRefused:
            raise
        except Exception as exc:
            status = getattr(exc, 'status', None)
            if status == 404 and allow_missing:
                return None
            if classify_deploy_rejection and status in (409, 422):
                raise patch_conflict(exc, body, lambda: self._call(path, 'GET')) from None
            if status==409 or (method=='PATCH' and status==422):
                raise Conflict('cas_conflict') from None
            raise OSError('kubernetes_transport_failed') from None

    def http_get(self,path):
        try:
            body,status,_=self.api.call_api(path,'GET',header_params={'Accept':'application/json'},
                auth_settings=['BearerToken'],response_types_map={200:'object'},_return_http_data_only=False,_request_timeout=20)
            return {'status':status,'body':body}
        except Exception as exc:
            status=getattr(exc,'status',None)
            if type(status) is int and 400<=status<=599:return {'status':status,'body':{}}
            raise OSError('business_transport_failed') from None

    def read(self,env,service):
        return self._call(f'/apis/apps/v1/namespaces/{env}/deployments/{service}','GET')

    def patch(self,env,service,ops):
        return self._patch(env, service, ops, classify_deploy_rejection=False)

    def patch_deploy(self, env, service, ops):
        return self._patch(env, service, ops, classify_deploy_rejection=True)

    def _patch(self, env, service, ops, *, classify_deploy_rejection):
        target = None
        if getattr(self, 'evaluation_origin', False):
            tests = {op['path']: op['value'] for op in ops if op['op'] == 'test'}
            fields = []
            for op in ops:
                if op['op'] == 'test':
                    continue
                if op['path'] == '/metadata/annotations' and op['op'] == 'add' and isinstance(op['value'], dict):
                    fields.extend(pointer(key) for key in op['value'])
                else:
                    fields.append(op['path'])
            image = next((path for path in tests if path.startswith('/spec/template/spec/containers/')
                          and path.endswith('/image')), None)
            if image is None or not tests.get('/metadata/uid'):
                raise EvaluationWriteRefused('evaluation_write_refused')
            target = {'namespace': env, 'name': service, 'uid': tests['/metadata/uid'],
                      'image_field': image, 'fields': fields}
            if version := tests.get('/metadata/resourceVersion'):
                target['resource_version'] = version
        return self._call(f'/apis/apps/v1/namespaces/{env}/deployments/{service}', 'PATCH', ops,
                          write_target=target, classify_deploy_rejection=classify_deploy_rejection)

    def source_pods(self, env, deployment):
        replica_sets = self._call(f'/apis/apps/v1/namespaces/{env}/replicasets', 'GET')
        pods = self._call(f'/api/v1/namespaces/{env}/pods', 'GET')
        return deployment_owned_pods(deployment, replica_sets.get('items', []), pods.get('items', []))

    def pods(self,env,service):
        container=self.container(env,service)
        deployment=self.read(env,service)
        uid=deployment['metadata']['uid']
        sets=self._call(f'/apis/apps/v1/namespaces/{env}/replicasets','GET',query=[('labelSelector','app='+service)])
        owned={r['metadata']['uid'] for r in sets.get('items',[]) if any(o.get('uid')==uid for o in r['metadata'].get('ownerReferences',[]))}
        data=self._call(f'/api/v1/namespaces/{env}/pods','GET',query=[('labelSelector','app='+service)])
        result=[]
        for pod in data.get('items',[]):
            if pod['metadata'].get('deletionTimestamp'):
                continue
            is_owned=any(o.get('uid') in owned for o in pod['metadata'].get('ownerReferences',[]))
            for c in pod.get('status',{}).get('containerStatuses',[]):
                if c['name']==container:
                    result.append({'image':c.get('image'),'image_id':c.get('imageID','').removeprefix('docker-pullable://'),
                                   'ready':c.get('ready') is True,'owned':is_owned})
        return result

    # The display excerpt is the recent tail; exception scanning reads the whole window since `since` (2026-11-30: with
    # one access line a second, the last 200 lines held only ~3 minutes and missed a 6-minute-old KeyError trace).
    LOG_WINDOW_BYTES = 1 << 20

    def _container_logs(self, path, service, since, *, previous=False, waiting=False, window=False):
        limit = self.LOG_WINDOW_BYTES if window else 32768
        query = [('container', service), ('sinceTime', since), ('timestamps', True)]
        query += [('limitBytes', limit)] if window else [('tailLines', 200), ('limitBytes', limit)]
        if previous:
            query.append(('previous', True))
        remaining = self.guard()
        timeout = min(20, remaining) if isinstance(remaining, (int, float)) else 20
        try:
            response = self.api.call_api(path + '/log', 'GET', query_params=query,
                response_types_map={200: 'str'}, auth_settings=['BearerToken'], _return_http_data_only=True,
                _preload_content=False, _request_timeout=timeout)
            # The generated client's 'str' conversion uses str(bytes), escaping every line break.
            if hasattr(response, 'read'):
                try:
                    raw = response.read(limit)
                    text = raw.decode('utf-8', errors='replace')
                finally:
                    response.close()
                    response.release_conn()
            else:
                text = response.decode('utf-8', errors='replace') if isinstance(response, bytes) else response
        except Exception as exc:
            status = getattr(exc, 'status', None)
            if status == 404 or (status == 400 and (previous or waiting)):
                return None
            raise OSError('kubernetes_log_transport_failed') from None
        self.guard()
        return text if isinstance(text, str) and text.strip() else None

    def _window_logs(self, path, service, since, *, previous=False, waiting=False):
        """The whole window since `since` (up to LOG_WINDOW_BYTES) for exception scanning only. A failure here leaves
        the scan on the excerpt instead of failing the collection."""
        try:
            return self._container_logs(path, service, since, previous=previous, waiting=waiting, window=True)
        except OSError:
            return None

    def _active_replica_sets(self, env, service, deployment):
        uid = deployment['metadata']['uid']
        template = _log_template(deployment['spec']['template'])
        sets = self._call(f'/apis/apps/v1/namespaces/{env}/replicasets', 'GET',
                          query=[('labelSelector', 'app=' + service)])
        return {row['metadata']['uid'] for row in sets.get('items', ())
                if _controller(row['metadata'], 'Deployment') == uid
                and _log_template(row.get('spec', {}).get('template', {})) == template}

    def logs(self, env, service, since, *, deployment=None, window=False):
        """Recent-tail logs per container; with `window` (collection only) also `window_samples` from the whole
        window since `since`. The detector polls from its own checkpoint and keeps the tail only."""
        from .detect import window_samples
        from .observations import utc_now
        from .worker import redact

        container = self.container(env, service)
        path = f'/api/v1/namespaces/{env}/pods'
        data = self._call(path, 'GET', query=[('labelSelector', 'app=' + service)])
        cutoff = datetime.fromisoformat(since.replace('Z', '+00:00'))
        active_sets = None
        expected_image = None
        result = []
        for pod in [row for row in data.get('items', ()) if not row['metadata'].get('deletionTimestamp')][:4]:
            metadata = pod['metadata']
            pod_path = path + '/' + metadata['name']
            status = _container_status(pod, container)
            state = status.get('state', {})
            last = status.get('lastState', {}).get('terminated', {})
            waiting = 'waiting' in state
            pod_uid = metadata.get('uid') or metadata['name']
            # Without a current container ID, kubelet can fall back to the previous attempt.
            current_terminated = state.get('terminated', {}).get('containerID')
            if not (last and 'running' not in state and not current_terminated):
                text = self._container_logs(pod_path, container, since, waiting=waiting)
                if text:
                    attempt = current_terminated or status.get('containerID') or status.get('restartCount')
                    row = {'service': service, 'text': redact(text), 'observed_at': utc_now(),
                           'pod': metadata['name'], 'log_attempt': digest([pod_uid, service, attempt])}
                    scan = self._window_logs(pod_path, container, since, waiting=waiting) if window else None
                    if scan and status.get('containerID'):
                        # Use the window only if a re-read shows the same container attempt as the excerpt; any
                        # failure keeps the excerpt alone (the window is an aid, never a reason to fail collection).
                        try:
                            current = self._call(pod_path, 'GET', allow_missing=True)
                        except (OSError, Conflict):
                            current = None
                        now = _container_status(current, container) if current else {}
                        if (current and current['metadata'].get('uid') == metadata.get('uid')
                                and now.get('containerID') == status['containerID']
                                and now.get('restartCount') == status.get('restartCount')):
                            row['window_samples'] = window_samples(scan)
                    result.append(row)
            if not last.get('containerID') or not last.get('finishedAt') or not metadata.get('uid'):
                continue
            if datetime.fromisoformat(last['finishedAt'].replace('Z', '+00:00')) < cutoff:
                continue
            owner = _controller(metadata, 'ReplicaSet')
            if not owner:
                continue
            if active_sets is None:
                deployment = deployment or self.read(env, service)
                active_sets = self._active_replica_sets(env, service, deployment)
                expected_image = _container_image(deployment['spec']['template']['spec'], container)
            if (owner not in active_sets or not expected_image
                    or _container_image(pod.get('spec', {}), container) != expected_image):
                continue
            text = self._container_logs(pod_path, container, since, previous=True)
            if not text:
                continue
            scan = self._window_logs(pod_path, container, since, previous=True) if window else None
            current = self._call(pod_path, 'GET', allow_missing=True)
            # Recheck the previous attempt after streaming: the pod may have restarted or been replaced.
            if (not current or current['metadata']['uid'] != metadata['uid']
                    or current['metadata'].get('deletionTimestamp')
                    or _controller(current['metadata'], 'ReplicaSet') != owner
                    or _container_image(current.get('spec', {}), container) != expected_image
                    or _container_status(current, container).get('lastState', {}).get('terminated') != last):
                continue
            row = {'service': service, 'text': redact(text), 'observed_at': utc_now(),
                   'pod': metadata['name'], 'log_attempt': digest([pod_uid, service, last['containerID']]),
                   'previous_pod': metadata['name'], 'previous_finished_at': last['finishedAt']}
            if scan:
                row['window_samples'] = window_samples(scan)  # same attempt: checked against `last` above
            result.append(row)
        return result

    def events(self,env,service,uid):
        from .observations import utc_now
        from .worker import redact
        rows=self._call(f'/api/v1/namespaces/{env}/events','GET',query=[('fieldSelector','involvedObject.uid='+uid)])
        result=[]
        for event in rows.get('items',[]):
            if event.get('involvedObject',{}).get('uid')!=uid:continue
            safe={k:event[k] for k in ('type','reason','message','count','firstTimestamp','lastTimestamp','eventTime') if k in event}
            series = event.get('series')
            if isinstance(series, dict):
                safe['series'] = {key: series[key] for key in ('count', 'lastObservedTime') if key in series}
            event_uid = (event.get('metadata') or {}).get('uid')
            if event_uid:
                safe['uid'] = event_uid
            if safe:result.append({'text':redact(json.dumps(safe,ensure_ascii=False)),'observed_at':utc_now()})
        return result

    def business(self,env,service,path):
        if not self.business_reader:
            raise ValueError('business_reader_not_provisioned')
        return self.business_reader(env,service,path)


class Deployer:
    def __init__(self,registry,transport,state_root):
        self.registry=registry;self.transport=transport;self.state_root=Path(state_root)
        self.state_root.mkdir(mode=0o700,parents=True,exist_ok=True)

    def validate(self,payload,fence):
        stage=payload['stage']
        if stage not in ('dev','prd') or type(fence) is not int or fence<1:
            raise ValueError('invalid_deployment')
        expected='user_prd' if stage=='prd' else 'auto_dev'
        if payload['authorization_kind']!=expected:
            raise ValueError('approval_required')
        for key in ('release_id','attempt_id','idempotency_key'):
            if not isinstance(payload.get(key),str) or not payload[key] or len(payload[key])>200:
                raise ValueError('deployment_identifier_required')
        targets=payload['targets']
        if not targets or len({t['service'] for t in targets})!=len(targets):
            raise ValueError('duplicate_or_empty_targets')
        affected=set()
        for t in targets:
            p=self.registry.target(t)
            if t['environment']!=stage or t['container']!=container_name(p):
                raise ValueError('deployment_target_mismatch')
            registered_manifest(t['previous_image'],p['image_repository'])
            manifest_image(payload['artifact']['image'],p['image_repository'])
            affected.update(p['affected_services'])
        if {t['service'] for t in targets}!=affected or set(payload['artifact'].get('affected_services',affected))!=affected:
            raise ValueError('affected_services_mismatch')

    @contextmanager
    def lock(self,key):
        path=self.state_root/(digest(key)+'.lock')
        fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'a+') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX)
            yield

    def state_path(self,payload):
        return self.state_root/(digest(payload['idempotency_key'])+'.json')

    def store(self,path,value):
        tmp=path.with_suffix('.new')
        fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'w') as f:
            json.dump(value,f,ensure_ascii=False);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
        fd=os.open(path.parent,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)

    @staticmethod
    def image_patch(doc, target, payload):
        containers = doc['spec']['template']['spec']['containers']
        index = next(i for i, container in enumerate(containers) if container['name'] == target['container'])
        path = f'{TEMPLATE_PATH}/spec/containers/{index}'
        return [
            {'op': 'test', 'path': path + '/name', 'value': target['container']},
            {'op': 'test', 'path': TEMPLATE_PATH, 'value': doc['spec']['template']},
            {'op': 'test', 'path': path + '/image', 'value': containers[index]['image']},
            {'op': 'replace', 'path': path + '/image', 'value': payload['artifact']['image']},
        ]

    @staticmethod
    def public_result(result):
        return {key: value for key, value in result.items() if key != 'error_path'}

    def deploy(self,payload,fence):
        self.validate(payload,fence)
        with self.lock(payload['idempotency_key']):
            path=self.state_path(payload)
            if path.exists():
                saved=json.loads(path.read_text())
                if saved['payload_sha256']!=digest(payload):raise Conflict('idempotency_payload_conflict')
                return self.public_result(saved['result'])  # never retry an uncertain external write
            values=marker_values(payload,fence)
            state={'payload_sha256':digest(payload),'markers':values,
                   'result':{'ok':False,'write_outcome':'not_written','targets':[],'verification':[],'error':None}}
            self.store(path,state)
            patch = self.transport.patch
            if hasattr(self.transport, 'patch_deploy'):
                patch = self.transport.patch_deploy
            for target in payload['targets']:
                env,service=target['environment'],target['service']
                acquired_here=False
                try:
                    doc=self.transport.read(env,service)
                    current=summarize(doc,env,service,self.registry)
                    evaluation = getattr(self.transport, 'evaluation_origin', False)
                    check_deploy_target(doc, current, target, evaluation=evaluation)
                    if evaluation:
                        # The ownership intent and the image change share a single UID/RV CAS.
                        # A stop between permission and an unsent image cannot strand an owner.
                        for attempt in range(3):
                            if attempt:
                                doc = self.transport.read(env, service)
                                observed = summarize(doc, env, service, self.registry)
                                check_deploy_target(doc, observed, target, evaluation=evaluation)
                            prior = payload.get('prior_markers') or {}
                            if prior:
                                if set(prior) != set(MARKERS):
                                    raise Conflict('target_owned')
                                ops = identity_tests(doc) + owned_tests(prior)
                                ops.extend({'op': 'replace', 'path': pointer(key), 'value': value}
                                           for key, value in values.items())
                            else:
                                ops = acquire_patch(doc, values)
                            ops.extend(self.image_patch(doc, target, payload))
                            state['result']['write_outcome'] = 'unknown'
                            self.store(path, state)
                            try:
                                patch(env, service, ops)
                                break
                            except Conflict:
                                if attempt == 2:
                                    raise
                    else:
                        ops=acquire_patch(doc,values)
                        state['result']['write_outcome']='unknown';self.store(path,state)
                        patch(env,service,ops)
                        acquired_here=True
                        # A rejected CAS made no workload write. Re-read ownership, template
                        # and old image before retrying a resourceVersion race with status updates.
                        for cas_attempt in range(3):
                            acquired=self.transport.read(env,service)
                            if acquired['metadata']['uid'] != target['uid']:
                                raise Conflict('cas_conflict', UID_PATH)
                            if any(acquired['metadata'].get('annotations',{}).get(k)!=v for k,v in values.items()):
                                raise Conflict('target_owned')
                            if summarize(acquired,env,service,self.registry)['template_sha256']!=target['template_sha256']:
                                raise Conflict('cas_conflict', TEMPLATE_PATH)
                            ops = (identity_tests(acquired) + owned_tests(values)
                                   + self.image_patch(acquired, target, payload))
                            try:
                                patch(env,service,ops)
                                break
                            except Conflict:
                                if cas_attempt == 2:raise
                    observed=self.transport.read(env,service)
                    row=summarize(observed,env,service,self.registry)
                    if row['uid']!=target['uid'] or row['image']!=payload['artifact']['image']:
                        raise OSError('write_readback_unknown')
                    row={k:row[k] for k in ('environment','service','uid','resource_version','image')}
                    row.update(previous_image=target['previous_image'],write_outcome='written')
                    state['result']['targets'].append(row)
                    state['result']['write_outcome']='written';self.store(path,state)
                except EvaluationWriteRefused as exc:
                    state['result']['write_outcome'] = 'written' if state['result']['targets'] else 'not_written'
                    state['result']['error'] = str(exc)
                    self.store(path, state)
                    return self.public_result(state['result'])
                except Conflict as exc:
                    state['result']['write_outcome']='unknown' if acquired_here else ('written' if state['result']['targets'] else 'not_written')
                    state['result']['error'] = str(exc)
                    if exc.error_path is not None:
                        state['result']['error_path'] = exc.error_path
                    self.store(path, state)
                    return self.public_result(state['result'])
                except Exception:
                    state['result']['error']='write_result_unknown' if state['result']['write_outcome']=='unknown' else 'target_read_failed'
                    self.store(path,state);return self.public_result(state['result'])
            state['result'].update(ok=True,error=None)
            self.store(path,state)
            return self.public_result(state['result'])

    def observe_verification(self,payload,business=True):
        result=[]
        for target in payload['targets']:
            env=target['environment'];service=target['service'];p=self.registry.target(target)
            doc=self.transport.read(env,service)
            observed=summarize(doc,env,service,self.registry)
            if target['container'] != container_name(p):
                raise ValueError('container_not_registered')
            if observed['uid']!=target['uid'] or not same_manifest(observed['image'], payload['artifact']['image'], p['image_repository']):
                raise ValueError('image_readback_mismatch')
            status=doc.get('status',{});replicas=doc['spec'].get('replicas',1)
            generation=doc['metadata'].get('generation',doc.get('generation',0))
            if replicas<1 or status.get('observedGeneration',0)<generation or any(status.get(k,0)!=replicas for k in ('updatedReplicas','readyReplicas','availableReplicas')):
                raise ValueError('rollout_not_observed')
            pods=self.transport.pods(env,service)
            if len(pods)!=replicas or not all(x['owned'] and x['ready'] and same_manifest(x['image_id'], payload['artifact']['image'], p['image_repository']) for x in pods):
                raise ValueError('pod_manifest_not_observed')
            if business:
                checked=validate_business(p,self.transport.business(env,service,p['verification']['path']))
                result.append({'environment':env,'service':service,'image':payload['artifact']['image'],'business':checked})
        return result

    def verify(self,payload):
        # Business and immutable-image observations must all succeed before any
        # ownership release. Release is metadata-only, never a second deployment.
        result=self.observe_verification(payload)
        with self.lock(payload['idempotency_key']):
            path=self.state_path(payload)
            if not path.is_file():raise ValueError('write_journal_missing')
            state=json.loads(path.read_text())
            state['result']['verification']=result
            self.store(path,state)
        self.release_confirmed(payload)
        return result

    def release_confirmed(self,payload):
        # A distinct metadata-only finalization after verification/reconciliation.
        # reconcile itself remains strictly read-only at the Kubernetes boundary.
        with self.lock(payload['idempotency_key']):
            path=self.state_path(payload)
            if not path.is_file():raise ValueError('write_journal_missing')
            state=json.loads(path.read_text());values=state['markers']
            if state['payload_sha256']!=digest(payload):raise Conflict('idempotency_payload_conflict')
            metadata_only=state.get('metadata_only_confirmed') is True
            if not metadata_only and not state.get('reconciled') and not state['result'].get('verification'):
                raise ValueError('ownership_release_unconfirmed')
            expected=marker_values(payload,int(values[FENCE_ANNOTATION]))
            if values!=expected:raise Conflict('target_owned')
            evaluation = getattr(self.transport, 'evaluation_origin', False)
            for target in payload['targets']:
                for attempt in range(3):
                    doc=self.transport.read(target['environment'],target['service'])
                    if doc['metadata']['uid']!=target['uid']:raise Conflict('cas_conflict')
                    observed=summarize(doc,target['environment'],target['service'],self.registry)
                    expected_image=target['previous_image'] if metadata_only else payload['artifact']['image']
                    if observed['image']!=expected_image:raise Conflict('cas_conflict')
                    if metadata_only and observed['template_sha256']!=target['template_sha256']:raise Conflict('cas_conflict')
                    annotations=doc['metadata'].get('annotations') or {}
                    if not any(k in annotations for k in MARKERS):break
                    if any(annotations.get(k)!=v for k,v in values.items()):raise Conflict('target_owned')
                    index=next(i for i,c in enumerate(doc['spec']['template']['spec']['containers']) if c['name']==observed['container'])
                    if evaluation:
                        state['marker_removal'] = 'pending'
                        self.store(path, state)
                    try:
                        self.transport.patch(target['environment'],target['service'],identity_tests(doc)+owned_tests(values)+[
                            {'op':'test','path':f'/spec/template/spec/containers/{index}/image','value':expected_image},
                            {'op':'test','path':'/spec/template','value':doc['spec']['template']},
                            *[{'op':'remove','path':pointer(k)} for k in MARKERS]])
                        if evaluation:
                            state['marker_removal'] = 'acknowledged'
                            self.store(path, state)
                        break
                    except (Conflict, EvaluationWriteRefused) as exc:
                        if evaluation:
                            state['marker_removal'] = 'not_sent'
                            self.store(path, state)
                        if isinstance(exc, EvaluationWriteRefused):
                            raise
                        if attempt == 2:raise
            state['released']=True
            self.store(path,state)
        return {'ok':True}

    def reconcile_verification(self, payload, fence):
        self.validate(payload, fence)
        outcome = 'unknown'
        marker_state = None
        targets = []
        with self.lock(payload['idempotency_key']):
            path = self.state_path(payload)
            if path.is_file() and len(payload['targets']) == 1:
                state = json.loads(path.read_text())
                if state['payload_sha256'] != digest(payload):
                    raise Conflict('idempotency_payload_conflict')
                target, = payload['targets']
                try:
                    doc = self.transport.read(target['environment'], target['service'])
                    row = summarize(doc, target['environment'], target['service'], self.registry)
                    if row['uid'] == target['uid']:
                        targets.append({key: row[key] for key in ('environment', 'service', 'uid', 'resource_version', 'image')})
                        annotations = doc['metadata'].get('annotations') or {}
                        if not any(key in annotations for key in MARKERS):
                            marker_state = 'absent'
                            if state.get('marker_removal') in ('pending', 'acknowledged'):
                                outcome = 'written'
                        elif all(annotations.get(key) == state['markers'][key] for key in MARKERS):
                            marker_state = 'retained'
                            if state.get('marker_removal') == 'not_sent':
                                outcome = 'not_written'
                except (OSError, ValueError, KeyError):
                    pass
        return {'ok': outcome != 'unknown', 'write_outcome': outcome, 'targets': targets,
                'marker_state': marker_state, 'error': 'write_outcome_unresolved' if outcome == 'unknown' else None}

    def reconcile(self,payload,fence):
        # The new reconciliation fence must never replace the original ownership
        # values. No PATCH (including release) and no call back to deploy here.
        self.validate(payload,fence)
        with self.lock(payload['idempotency_key']):
            path=self.state_path(payload)
            if not path.exists():
                return {'ok':False,'write_outcome':'unknown','targets':[],'verification':[],'error':'write_journal_missing'}
            state=json.loads(path.read_text())
            if state['payload_sha256']!=digest(payload):raise Conflict('idempotency_payload_conflict')
            rows=[];metadata_rows=[]
            state['metadata_only_confirmed']=False
            try:
                for target in payload['targets']:
                    doc=self.transport.read(target['environment'],target['service'])
                    row=summarize(doc,target['environment'],target['service'],self.registry)
                    if row['uid']!=target['uid']:raise Conflict('cas_conflict')
                    annotations=doc['metadata'].get('annotations') or {}
                    has_markers=any(k in annotations for k in MARKERS)
                    own_markers=all(annotations.get(k)==v for k,v in state['markers'].items())
                    if has_markers and not own_markers:raise Conflict('target_owned')
                    metadata_only=(row['image']==target['previous_image'] and own_markers and
                                   row['template_sha256']==target['template_sha256'])
                    metadata_rows.append(metadata_only)
                    row={k:row[k] for k in ('environment','service','uid','resource_version','image')}
                    outcome='written' if row['image']==payload['artifact']['image'] else ('unknown' if has_markers else 'not_written')
                    row.update(previous_image=target['previous_image'],write_outcome=outcome)
                    rows.append(row)
                outcomes={r['write_outcome'] for r in rows}
                if outcomes=={'written'}:
                    if not getattr(self.transport, 'evaluation_origin', False):
                        self.observe_verification(payload,business=False)
                    result={'ok':True,'write_outcome':'written','targets':rows,'verification':[],'error':None}
                    state['reconciled']=True
                elif all(metadata_rows):
                    result={'ok':False,'write_outcome':'unknown','targets':rows,'verification':[],'error':'metadata_only_observed'}
                    state['metadata_only_confirmed']=True
                elif all(r['image']==t['previous_image'] for r,t in zip(rows,payload['targets'])) and not any(metadata_rows):
                    outcome='not_written' if state['result']['write_outcome']=='not_written' else 'unknown'
                    result={'ok':False,'write_outcome':outcome,'targets':rows,'verification':[],'error':'deployment_not_observed'}
                else:raise ValueError('partial_or_foreign_write')
            except Exception:
                result={'ok':False,'write_outcome':'unknown','targets':rows,'verification':[],'error':'write_outcome_unresolved'}
            state['result']=result;self.store(path,state)
            return result

