"""버전된 runner JSON 통신, heartbeat, 실행 전 영구 중복 방지."""
from contextlib import contextmanager, nullcontext
import fcntl
import json
import math
import os
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from .profiles import digest
from .deploy import EvaluationWriteRefused

KINDS=['collect','source','test_build','deploy','verify','reconcile','qa','recovery']
# qa: browser + read-only dev reads only. recovery: read-only prd observation, so it stays with the cluster identity.
# publish_pr / merge_pr use the source host's repository login only (policy v2); they never reach the cluster.
ROLE_KINDS={'source':['source','test_build','investigate','publish_pr','merge_pr'], 'cluster':['collect','deploy','verify','reconcile','recovery','current_version_check'], 'qa':['qa'], 'legacy':KINDS}

_HTTP_URL = re.compile(r"""https?://[^\s<>"'\x60]+""", re.I)
_SIGNED_QUERY = re.compile(r'(?:^|[?&])(?:x-amz-[\w-]+|x-goog-[\w-]+|signature|sig)=', re.I)


def redact(text):
    text=str(text)
    def redact_signed_url(match):
        base, _, query = match[0].partition('?')
        return base + '?[정제]' if _SIGNED_QUERY.search(query) else match[0]
    text = _HTTP_URL.sub(redact_signed_url, text)
    text=re.sub(r'Authorization\s*:\s*Bearer\s+\S+','[정제]',text,flags=re.I)
    text=re.sub(r'''(?i)["']?\b(?:password|passwd|secret|token|api[_-]?key|authorization|credential)["']?\s*[:=]\s*(?:"[^"\n]*"|'[^'\n]*'|[^\s,;}]+)''','[정제]',text)
    text=re.sub(r'(?i)(?:postgres(?:ql)?|mysql)://\S+','[정제]',text)
    text=re.sub(r'-----BEGIN[^\n]*PRIVATE KEY-----[\s\S]*?-----END[^\n]*PRIVATE KEY-----','[정제]',text)
    return text[:32768]


def read_token(path):
    path=Path(path)
    if path.is_symlink():raise ValueError('identity_file_unsafe')
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        stat=os.fstat(fd)
        if stat.st_uid!=os.getuid() or stat.st_mode&0o077 or stat.st_size>16384:
            raise ValueError('identity_file_unsafe')
        value=os.read(fd,16385).decode().strip()
        if not value or any(x.isspace() for x in value):raise ValueError('identity_file_invalid')
        return value
    finally:os.close(fd)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise OSError('redirect_forbidden')


def safe_url(url):
    p=urllib.parse.urlsplit(url)
    if p.username or p.password or p.query or p.fragment or p.scheme not in ('http','https'):
        raise ValueError('invalid_endpoint')
    if p.scheme=='http' and p.hostname not in ('127.0.0.1','localhost','::1'):
        raise ValueError('tls_required')
    return url.rstrip('/')


class JobWithdrawn(ValueError):
    """The API refused to renew a job before its first write."""


def _unique_error_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate_error_field')
    return fields


class API:
    def __init__(self,url,token_file):
        self.url=safe_url(url)+'/api/application/v1'
        self.token_file=token_file
        self.opener=urllib.request.build_opener(NoRedirect())

    def post(self,path,body,timeout=20):
        if not (path in ('/runner/claim','/incidents') or re.fullmatch(r'/runner/jobs/[A-Za-z0-9_-]+/(heartbeat|progress|result|artifacts)',path)):
            raise ValueError('machine_endpoint_forbidden')
        req=urllib.request.Request(self.url+path,data=json.dumps(body).encode(),method='POST',
                headers={'Authorization':'Bearer '+read_token(self.token_file),'Content-Type':'application/json'})
        return self._json_response(req, timeout)

    def active_environments(self):
        request = urllib.request.Request(self.url + '/catalog', method='GET')
        catalog = self._json_response(request, 5)
        environments = catalog.get('environments') if isinstance(catalog, dict) else None
        if (not isinstance(environments, list) or not all(env in ('dev', 'prd') for env in environments)
                or len(environments) != len(set(environments))):
            raise OSError('invalid_application_catalog_environments')
        return frozenset(environments)

    def _json_response(self, req, timeout):
        try:
            with self.opener.open(req,timeout=min(20,timeout)) as response:
                data=response.read(2000001)
                if len(data)>2000000:raise OSError('response_too_large')
                return json.loads(data)
        except urllib.error.HTTPError as error:
            with error:
                if error.code == 409 and req.selector.endswith('/heartbeat'):
                    try:
                        body = error.read(8193)
                        response = json.loads(body, object_pairs_hook=_unique_error_fields) if len(body) <= 8192 else None
                    except (OSError, ValueError, RecursionError):
                        response = None
                    if isinstance(response, dict) and response.keys() == {'detail'}:
                        response = response['detail']
                    if (isinstance(response, dict) and response.keys() == {'code', 'message_ko'}
                            and isinstance(response['message_ko'], str)):
                        if response['code'] == 'safe_mode':
                            raise JobWithdrawn('safe_mode') from None
                        if response['code'] == 'evaluation_write_refused':
                            raise EvaluationWriteRefused('evaluation_write_refused') from None
            raise OSError('application_api_transport_failed') from None
        except (urllib.error.URLError,ValueError):
            raise OSError('application_api_transport_failed') from None


def durable_write(path,value,*,replace=True):
    path=Path(path)
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.new')
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(value,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
        if replace:
            os.replace(tmp,path)
        else:
            os.link(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)
    fd=os.open(path.parent,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


@contextmanager
def dispatch_receipt_lock(path):
    fd = os.open(path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def submit_dispatch_finish(api, heartbeat, body, receipt):
    try:
        response = api.post(heartbeat, body, timeout=5)
    except (EvaluationWriteRefused, JobWithdrawn):
        # Refusing a finish cannot prove the preceding transport was never sent.
        raise OSError('evaluation_dispatch_not_acknowledged') from None
    if not isinstance(response, dict) or response.get('finished_dispatch') != body['dispatch_id']:
        raise OSError('evaluation_dispatch_not_acknowledged')
    if receipt is not None:
        receipt.unlink(missing_ok=True)
        receipt.with_suffix('.lock').unlink(missing_ok=True)


class LeaseGuard:
    """서버 승인 재검증과 로컬 단조 deadline을 함께 적용한다. 잃은 lease는 부활하지 않는다."""
    def __init__(self,api,path,auth,initial,wall_clock=time.time,monotonic=time.monotonic,*,track_writes=False,
                 dispatch_root=None):
        self.api=api;self.path=path;self.auth=auth
        self.wall_clock=wall_clock;self.monotonic=monotonic
        self.write_authorized = False
        self.track_writes = track_writes
        self.dispatch_root = dispatch_root
        self.origin_wall=wall_clock();self.origin_mono=monotonic()
        self.lost=threading.Event();self.withdrawn=threading.Event();self.lock=threading.Lock()
        self.deadline=self._deadline(initial,self.origin_wall,self.origin_mono)

    def _deadline(self,response,sent_wall,sent_mono):
        value=response.get('lease_expires_at') if isinstance(response,dict) else None
        if type(value) not in (int,float) or not math.isfinite(value):
            self.lost.set();raise ValueError('lease_lost')
        deadline=min(sent_mono+value-sent_wall,self.origin_mono+value-self.origin_wall)
        if value<=self.wall_clock() or deadline<=self.monotonic():
            self.lost.set();raise ValueError('lease_lost')
        return deadline

    def check_withdrawn(self):
        if self.withdrawn.is_set():
            raise JobWithdrawn('safe_mode')

    def __call__(self):
        self.check_withdrawn()
        remaining=self.deadline-self.monotonic()
        if self.lost.is_set() or remaining<=0:
            self.lost.set();raise ValueError('lease_lost')
        return remaining

    def refresh(self, *, wait=False, start_write=False, write_target=None):
        # 쓰기 직전 확인이 지연 heartbeat 뒤에서 기다리며 시간창을 연장하지 않는다.
        # A foreground request may wait only within its already-valid local lease.
        # It always performs its own authenticated heartbeat and rechecks expiry before writing.
        remaining = self()
        acquired = self.lock.acquire(timeout=min(2, remaining)) if wait else self.lock.acquire(blocking=False)
        if not acquired:return False
        try:
            remaining=self()
            sent_wall=self.wall_clock();sent_mono=self.monotonic()
            body = {**self.auth, 'start_write': True} if start_write else self.auth
            if write_target is not None:
                body = {**body, 'write_target': write_target}
            response=self.api.post(self.path,body,timeout=min(20,remaining))
            self()  # 이전 lease가 응답을 기다리는 동안 만료됐으면 갱신 응답도 거부한다.
            deadline=self._deadline(response,sent_wall,sent_mono)
            self.deadline=deadline
            self()
            return True
        except EvaluationWriteRefused:
            raise
        except JobWithdrawn:
            self.withdrawn.set()
            raise
        except Exception:
            self.lost.set();return False
        finally:self.lock.release()

    def confirm_write(self, write_target=None):
        self()
        if not self.refresh(wait=True, start_write=self.track_writes, write_target=write_target):raise ValueError('lease_lost')
        if write_target is not None:
            self.write_authorized = True
        return self()

    def _evaluation_permit(self, body):
        remaining = self()
        sent_wall, sent_mono = self.wall_clock(), self.monotonic()
        response = self.api.post(self.path, {**self.auth, **body}, timeout=min(20, remaining))
        deadline = response.get('lease_expires_at') if isinstance(response, dict) else None
        if type(deadline) not in (float, int) or not math.isfinite(deadline):
            raise EvaluationWriteRefused('evaluation_write_refused')
        return deadline, min(sent_mono + deadline - sent_wall, self.origin_mono + deadline - self.origin_wall)

    @contextmanager
    def evaluation_dispatch(self, write_target=None):
        body = {'write_target': write_target} if write_target is not None else {'start_write': True}
        dispatch_id = uuid.uuid4().hex
        with self.lock:
            expires_at, deadline = self._evaluation_permit(body)
            if expires_at <= self.wall_clock() or deadline <= self.monotonic():
                raise EvaluationWriteRefused('evaluation_write_expired')
        receipt = self.dispatch_root / ('dispatch-' + dispatch_id + '.json') if self.dispatch_root else None
        with dispatch_receipt_lock(receipt) if receipt else nullcontext(True) as acquired:
            if not acquired:
                raise EvaluationWriteRefused('evaluation_dispatch_busy')
            # An interrupted process may have sent its request. Replay that uncertainty after releasing the file lock.
            finish = {**self.auth, 'dispatch_id': dispatch_id, 'finish_dispatch': True, 'dispatch_transport_unknown': True}
            if receipt:
                durable_write(receipt, {'heartbeat': self.path, 'body': finish})
            transport_started = confirmed = False
            try:
                with self.lock:
                    permit_expires_at, permit_deadline = self._evaluation_permit({**body, 'dispatch_id': dispatch_id})
                    expires_at, deadline = min(expires_at, permit_expires_at), min(deadline, permit_deadline)

                    def check():
                        remaining = min(expires_at - self.wall_clock(), deadline - self.monotonic())
                        if remaining <= 0:
                            raise EvaluationWriteRefused('evaluation_write_expired')
                        return min(remaining, self())

                    check()
                    self.write_authorized = True
                transport_started = True
                yield check
                confirmed = True
            except EvaluationWriteRefused:
                confirmed = True
                raise
            except Exception as exc:
                # Kubernetes rejects an unsuccessful JSON Patch CAS without applying it.
                confirmed = getattr(exc, 'status', None) in (409, 422)
                raise
            finally:
                finish['dispatch_transport_unknown'] = transport_started and not confirmed
                if receipt:
                    durable_write(receipt, {'heartbeat': self.path, 'body': finish})
                submit_dispatch_finish(self.api, self.path, finish, receipt)


class Worker:
    def __init__(self,api,executor,state_root,worker_id,heartbeat_seconds=10,
                 wall_clock=time.time,monotonic=time.monotonic,role='legacy'):
        if role not in ROLE_KINDS:raise ValueError('runner_role_invalid')
        self.capabilities=list(ROLE_KINDS[role])
        self.role=role
        self.api=api;self.executor=executor;self.state_root=Path(state_root);self.worker_id=worker_id
        self.heartbeat_seconds=heartbeat_seconds;self.wall_clock=wall_clock;self.monotonic=monotonic

    def retry_dispatch_finishes(self):
        for receipt in sorted(self.state_root.glob('dispatch-*.json')):
            try:
                with dispatch_receipt_lock(receipt) as acquired:
                    if not acquired or receipt.is_symlink() or not receipt.is_file():
                        continue
                    pending = json.loads(receipt.read_text())
                    heartbeat, body = pending['heartbeat'], pending['body']
                    if (not re.fullmatch(r'/runner/jobs/[A-Za-z0-9_-]+/heartbeat', heartbeat)
                            or not isinstance(body, dict) or body.get('finish_dispatch') is not True
                            or receipt.stem != 'dispatch-' + body['dispatch_id']):
                        continue
                    submit_dispatch_finish(self.api, heartbeat, body, receipt)
            except (OSError, KeyError, TypeError, ValueError):
                # A damaged receipt or unavailable heartbeat must not block read-only reconciliation.
                continue

    def upload_artifacts(self,job,auth,artifacts):
        """Upload bounded receipt images and report which hashes the server acknowledged."""
        import base64
        import hashlib

        uploaded = set()
        per_flow = {}
        for item in artifacts:
            flow, step = item.get('flow_id'), item.get('step_id')
            if not flow or not step:
                continue
            slots = per_flow.setdefault(flow, set())
            if step in slots or len(slots) >= 12:
                continue
            try:
                path = Path(item['path'])
                if path.is_symlink() or path.stat().st_size > 300_000:
                    continue
                data = path.read_bytes()
                if len(data) > 300_000 or hashlib.sha256(data).hexdigest() != item['sha256']:
                    continue
                slots.add(step)
                receipt = self.api.post('/runner/jobs/'+job['id']+'/artifacts',
                                        {**auth,'sha256':item['sha256'],'png_base64':base64.b64encode(data).decode(),
                                         'flow_id':flow,'step_id':step},
                                        timeout=10)
                if receipt and receipt.get('sha256') == item['sha256'] and receipt.get('status') == 'pending':
                    uploaded.add(item['sha256'])
            except (OSError, ValueError, RuntimeError):
                # Settlement compares persisted uploads with the journal even when a response was lost.
                continue
        return uploaded

    def once(self,dry_run=False):
        if dry_run:return {'ok':True,'claimed':False,'dry_run':True,'capabilities':self.capabilities}
        self.retry_dispatch_finishes()
        response=self.api.post('/runner/claim',{'worker_id':self.worker_id,'capabilities':self.capabilities,
                                               'evaluation_write_guard':True, 'evaluation_dispatch_fence':True})
        job=response.get('job') if response else None
        if job is None:return {'ok':True,'claimed':False}
        if not re.fullmatch(r'[A-Za-z0-9_-]+',job['id']) or job['kind'] not in self.capabilities or type(job['fencing_token']) is not int or job['fencing_token']<1:
            raise ValueError('invalid_job_contract')
        auth={'lease_token':job['lease_token'],'fencing_token':job['fencing_token']}
        heartbeat='/runner/jobs/'+job['id']+'/heartbeat'
        pr_read_only = job['kind'] in ('publish_pr', 'merge_pr') and job['payload'].get('reconcile_only') is True
        track_writes = ((job['kind'] in ('deploy', 'verify') and job['payload'].get('stage') == 'prd')
                        or (job['kind'] in ('publish_pr', 'merge_pr') and not pr_read_only)
                        or (job.get('evaluation_origin') and job['kind'] == 'test_build'))
        guard=LeaseGuard(self.api,heartbeat,auth,job,self.wall_clock,self.monotonic,track_writes=track_writes,
                        dispatch_root=self.state_root)
        stopped=threading.Event()
        def pulse():
            while not stopped.wait(self.heartbeat_seconds):
                try:
                    guard.refresh()
                    guard()
                except ValueError:
                    return
        seq=0
        def observe(phase, file=None):
            nonlocal seq
            guard()
            # Telemetry is advisory. Skip it if a heartbeat is deciding the lease.
            if not guard.lock.acquire(blocking=False):
                return
            try:
                guard()
                seq+=1
                try:
                    self.api.post('/runner/jobs/'+job['id']+'/progress',{**auth,'seq':seq,'phase':phase,'file':file},timeout=3)
                except Exception:
                    return
            finally:
                guard.lock.release()
        self.executor.observe=observe
        self.executor.guard=guard
        self.executor.write_guard=guard.confirm_write
        self.executor.evaluation_dispatch = guard.evaluation_dispatch if job.get('evaluation_origin') else None
        thread=threading.Thread(target=pulse,daemon=True)
        try:
            if not guard.refresh():raise ValueError('lease_lost')
            thread.start()
            self.state_root.mkdir(mode=0o700,parents=True,exist_ok=True)
            key=digest(job['idempotency_key'])
            # Read-only reconciliation must observe again on a fresh lease instead of reusing an interrupted receipt.
            if job['kind']=='current_version_check' or pr_read_only:
                key += '-'+str(job['fencing_token'])
            path=self.state_root/(key+'.json')
            fd=os.open(self.state_root/(key+'.lock'),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'a+') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                fingerprint=digest({'kind':job['kind'],'payload':job['payload'],'idempotency_key':job['idempotency_key']})
                has_receipt = path.exists()
                if has_receipt:
                    saved=json.loads(path.read_text())
                    if saved['input_sha256']!=fingerprint:raise ValueError('job_payload_conflict')
                    result=saved['result']
                else:
                    # 실행 중 죽으면 재claim이 이 영수증을 보고 이관/조정만 한다.
                    result={'ok':False,'write_outcome':'unknown','error':'execution_interrupted_reconcile_required'}
                    durable_write(path,{'input_sha256':fingerprint,'result':result})
                    try:
                        guard();result=self.executor.execute(job)
                        guard.check_withdrawn()
                        artifacts=result.pop('_artifacts',None) if isinstance(result,dict) else None
                        if artifacts:self.upload_artifacts(job,auth,artifacts)
                    except JobWithdrawn:
                        raise
                    except Exception as exc:
                        code=str(exc) if isinstance(exc,ValueError) and re.fullmatch('[a-z][a-z0-9_]{1,100}',str(exc)) else 'runner_execution_failed'
                        uncertain = ((job['kind'] in ('deploy','publish_pr','merge_pr') and not pr_read_only)
                                     or (job.get('evaluation_origin') and job['kind'] == 'verify'
                                         and guard.write_authorized))
                        result={'ok':False,'write_outcome':'unknown' if uncertain else 'not_written','error':code}
                # Finish only after an outstanding heartbeat has settled.
                with guard.lock:
                    guard.check_withdrawn()
                    if not has_receipt:
                        durable_write(path,{'input_sha256':fingerprint,'result':result})
                    guard()
                    receipt=self.api.post('/runner/jobs/'+job['id']+'/result',{**auth,'result':result})
                return {'ok':True,'claimed':True,'job_id':job['id'],'result_ok':result.get('ok') is True,'receipt_received':receipt is not None}
        except JobWithdrawn:
            return {'ok':True,'claimed':True,'job_id':job['id'],'withdrawn':True,'reason':'safe_mode'}
        finally:
            stopped.set()
            if thread.ident is not None:
                thread.join(timeout=21)
