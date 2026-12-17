"""공통 JSON 작업의 실제 제한 실행 함수. 다른 제품 API를 import하지 않는다."""
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import re
import time
from .build import Builder, TestBuildFailure
from .deploy import Deployer,summarize
from .profiles import same_manifest, digest
from .provenance import pinned_source, read_receipt, receipt_path
from .worker import durable_write,redact

from liveprobe.app.application.source_proof import running_source_image

ARTIFACT_KEYS=('image','source_snapshot_id','diff_sha256','source_tree_sha256','build_receipt_sha256')


class Executor:
    def __init__(self,registry,kube,host,state_root,config):
        self.registry=registry;self.kube=kube;self.host=host;self.state_root=Path(state_root);self.config=config
        self.guard=lambda:None
        self.observe=lambda phase,file=None: None

    def artifact_key(self,artifact):
        return digest({k:artifact[k] for k in ARTIFACT_KEYS})

    def artifact_receipt(self, key):
        return Path(self.config.get('artifact_receipts_dir') or self.state_root/'artifacts') / (key+'.json')

    def execute(self,job):
        self.guard()
        # 쓰기 transport도 호출 직전에 같은 lease 가드를 검사한다.
        self.kube.guard=self.guard;self.host.guard=self.guard
        self.kube.write_guard=getattr(self,'write_guard',self.guard)
        self.kube.evaluation_origin = job.get('evaluation_origin') is True
        self.host.write_guard=getattr(self,'write_guard',self.guard)
        self.kube.evaluation_dispatch = self.host.evaluation_dispatch = getattr(self, 'evaluation_dispatch', None)
        kind=job['kind'];payload=job['payload']
        from .worker import ROLE_KINDS
        role=self.config.get('runner_role','legacy')
        if role not in ROLE_KINDS or kind not in ROLE_KINDS[role]:raise ValueError('runner_role_job_forbidden')
        if kind=='investigate':
            from .source import map_stack
            from liveprobe.app.source_investigation import read_file
            env,service=payload['environment'],payload['service']
            profile=self.registry.get(service,payload['profile_id'])
            target=summarize(self.kube.read(env,service),env,service,self.registry)
            if target['image']!=payload['image']:raise ValueError('source_target_changed')
            self.observe('pin_source')
            source=self.source({'target':target,'profile_id':profile['id']})['source_snapshot']
            findings=[]
            for frame in payload['frames']:
                self.guard()
                try:path=map_stack(frame['file'],profile,source)
                except ValueError:continue
                n=frame['line']
                try:
                    read = read_file(source, path, n, n, char_limit=700)
                except ValueError:
                    continue
                self.observe('read_file',path)
                findings.append({'file':path,'line':n,'file_sha256':read['file_sha256'],
                                 'excerpt':redact(read['excerpt'].splitlines()[0])})
            return {'ok':True,'image':source['base_image'],'snapshot_id':source['id'],'findings':findings}
        if kind=='collect':
            self.observe('inspect_resources')
            return self.collect(payload)
        if kind=='source':
            self.observe('pin_source')
            return self.source(payload)
        if kind=='test_build':return self.test_build(payload)
        if kind in ('publish_pr','merge_pr'):return self.pull_request(kind,payload)
        if kind=='qa':
            self.observe('test_journey')
            return self.qa(job)
        if kind=='current_version_check':
            from .current_version import check_current_version
            self.observe('observe_original_request')
            return check_current_version(self.registry, self.kube, job)
        if kind=='recovery':
            # Read-only prd observation of the incident's own attributed operation (runtime lane helper).
            from .recovery_probe import run_recovery
            self.observe('observe_original_request')
            return run_recovery(self.registry,self.kube,payload)
        if kind in ('deploy','verify','reconcile'):
            original=payload
            if kind=='reconcile':
                if (payload.get('original_kind') != 'deploy'
                        and not (self.kube.evaluation_origin and payload.get('original_kind') == 'verify')):
                    raise ValueError('unsupported_reconciliation')
                original=payload['original_payload']
            key=self.artifact_key(original['artifact'])
            saved=self.artifact_receipt(key)
            if not saved.is_file():raise ValueError('tested_artifact_receipt_required')
            if self.config.get('artifact_receipts_dir'):
                metadata = saved.lstat()
                if saved.is_symlink() or metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
                    raise ValueError('tested_artifact_receipt_untrusted')
            receipt=json.loads(saved.read_text())
            if receipt.get('ok') is not True:raise ValueError('tested_artifact_receipt_required')
            if self.config.get('artifact_receipts_dir') and receipt.get('artifact') != original['artifact']:
                raise ValueError('tested_artifact_receipt_mismatch')
            self.observe({'verify':'verify_release','reconcile':'reconcile_write','deploy':'apply_release'}[kind])
            deployer=Deployer(self.registry,self.kube,self.state_root/'deployments')
            if kind=='verify':
                deadline = time.monotonic() + 90
                while True:
                    self.guard()
                    try:
                        verification = deployer.verify(payload)
                        break
                    except ValueError as exc:
                        if str(exc) not in ('rollout_not_observed', 'pod_manifest_not_observed', 'business_http_failed') or time.monotonic() >= deadline:
                            raise
                        time.sleep(2)
                result={'ok':True,'write_outcome':'not_written','verification':verification,'error':None}
                durable_write(self.state_root/'promotions'/(key+'-'+payload['stage']+'.json'),result)
                return result
            if kind=='reconcile':
                if payload['original_kind'] == 'verify':
                    return deployer.reconcile_verification(original, job['fencing_token'])
                result=deployer.reconcile(original,job['fencing_token'])
                if (not self.kube.evaluation_origin and payload.get('confirm_metadata_only') is True and original.get('stage') == 'dev' and
                    result.get('error') == 'metadata_only_observed'):
                    deployer.release_confirmed(original)
                    result=dict(result,write_outcome='not_written',error='metadata_only_released')
                return result
            if payload['stage'] == 'prd':
                previous='dev'
                gate=self.state_root/'promotions'/(key+'-'+previous+'.json')
                if not gate.is_file() or not json.loads(gate.read_text()).get('ok'):
                    raise ValueError('previous_stage_not_verified')
            result = deployer.deploy(payload, job['fencing_token'])
            # The failed test pointer is local evidence in the deployment journal.
            result.pop('error_path', None)
            return result
        raise ValueError('unsupported_job')

    def collect(self,payload):
        service=payload['service'];env=payload['environment']
        self.registry.target({'service':service,'environment':env})
        if payload['catalog_sha256']!=self.registry.catalog_sha256:raise ValueError('catalog_mismatch')
        since=payload['since']
        if not isinstance(since,str) or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z',since):
            raise ValueError('invalid_log_since')
        datetime.fromisoformat(since.replace('Z','+00:00'))
        from .detect import exception_sample_keys
        from .observations import utc_now,bounded,deployment_text,rollout_text
        doc=self.kube.read(env,service)
        target=summarize(doc,env,service,self.registry)
        observed_at=utc_now()
        dependencies=set(self.registry.catalog['dependencies'].get(service,{}).values())
        logs=[];evidence=[]
        def evidence_row(selected,source,text,when):
            if not isinstance(text,str) or not text.strip():return
            clean,quality=bounded(text)
            row = {'id': f'E{len(evidence)+1}-{selected}', 'service': selected, 'environment': env,
                   'observed_at': when, 'source': source, 'text': clean, 'quality': quality}
            evidence.append(row)
            return row
        for selected in sorted({service,*dependencies}):
            self.registry.target({'service':selected,'environment':env})
            self.guard()
            selected_doc=doc if selected==service else self.kube.read(env,selected)
            selected_target=target if selected==service else summarize(selected_doc,env,selected,self.registry)
            when=observed_at if selected==service else utc_now()
            evidence_row(selected,'deployment',deployment_text(selected_doc,selected_target),when)
            evidence_row(selected,'rollout',rollout_text(selected_doc),when)
            self.observe('read_logs')
            for row in self.kube.logs(env, selected, since, deployment=selected_doc, window=True):
                if not isinstance(row.get('text'),str) or not row['text'].strip():continue
                when=row.get('observed_at') or utc_now()  # receipt time of actual HTTP observation
                prefix = ''
                if row.get('previous_pod'):
                    prefix = (f"Previous terminated container: pod={row['previous_pod']} "
                              f"container={selected_target['container']} finished_at={row['previous_finished_at']}\n")
                if row.get('log_attempt'):
                    # Keep the origin with the log through the existing text-only report contract.
                    prefix += f"Log source: pod={row['pod']} container={selected_target['container']} attempt={row['log_attempt']}\n"
                full = evidence_row(selected, 'pod_log', prefix + row['text'], when)
                logs.append({'service': selected, 'environment': env, 'observed_at': when, 'text': full['text']})
                # Keep a separate excerpt when the capped log does not already contain all of its lines.
                complete_lines = '\n' + full['text'][len(prefix):]
                if full['quality'] == 'observed' and not complete_lines.endswith('\n'):
                    complete_lines += '\n'
                # Recent-tail samples first; samples from the rest of the window since `since` fill the remaining slots.
                tail = exception_sample_keys(row['text'])
                keys, samples = {key for key, _ in tail}, [sample for _, sample in tail]
                for key, extra in row.get('window_samples') or ():
                    if len(samples) >= 4:
                        break
                    if key not in keys:
                        keys.add(key)
                        samples.append(extra)
                for sample in samples:
                    if f'\n{sample}\n' not in complete_lines:
                        evidence_row(selected, 'pod_log', prefix + sample, when)
            if hasattr(self.kube,'events'):
                events = self.kube.events(env, selected, selected_doc['metadata']['uid'])
                for row in events:
                    evidence_row(selected,'k8s_event',row['text'],row['observed_at'])
                if not events:
                    evidence_row(selected, 'k8s_event', '{"observed_empty":true}', utc_now())
        return {'ok':True,'target':target,'logs':logs,'evidence':evidence,'observed_at':observed_at}

    def source(self,payload):
        target=payload['target'];p=self.registry.target(target)
        self.registry.get(target['service'],payload['profile_id'])
        environment, service = target['environment'], target['service']
        deployment = self.kube.read(environment, service)
        current = summarize(deployment, environment, service, self.registry)
        if current!=target:raise ValueError('source_target_changed')
        image = running_source_image(target['image'], self.kube.source_pods(environment, deployment), p)
        if summarize(self.kube.read(environment, service), environment, service, self.registry) != target:
            raise ValueError('source_target_changed')
        directory=self.config.get('provenance_dir')
        if not directory:raise ValueError('source_proof_not_provisioned')
        result=pinned_source(directory,p,image)
        # Check that the exact manifest is still present in the runner's image store.
        if self.host.observe_manifest(image)!=image:raise ValueError('source_manifest_mismatch')
        durable_write(self.state_root/'snapshots'/(result['id']+'.json'),result)
        return {'ok':True,'source_snapshot':result,'error':None}

    def test_build(self,payload):
        snapshot_id=payload['source_snapshot'].get('id')
        p=next((x for x in self.registry.profiles.values() if x['id']==payload['profile_id']),None)
        if not p:raise ValueError('unregistered_profile')
        if not isinstance(snapshot_id, str) or not re.fullmatch('[a-f0-9]{64}',snapshot_id):
            raise ValueError('source_snapshot_invalid')
        path=self.state_root/'snapshots'/(snapshot_id+'.json')
        if not path.is_file() or path.is_symlink():
            raise ValueError('source_snapshot_not_observed')
        source=json.loads(path.read_text())
        if (not isinstance(source, dict) or source.get('id') != snapshot_id
                or digest({key: value for key, value in source.items() if key != 'id'}) != snapshot_id):
            raise ValueError('source_snapshot_not_observed')
        provenance = self.config.get('provenance_dir')
        builder=Builder(self.state_root/'workspaces',self.host,
                       provenance or self.state_root/'provenance',self.registry.profiles,
                       shared_provenance=bool(provenance))
        builder.observe=self.observe
        try:
            result=builder.run(source,payload['patch'],p)
        except TestBuildFailure as failure:
            return {'ok':False,'write_outcome':'not_written','error':str(failure),'tests':failure.tests}
        durable_write(self.artifact_receipt(self.artifact_key(result['artifact'])),result)
        return result

    def pull_request(self,kind,payload):
        """Open the PR of a tested artifact, or merge an operator-approved PR (repository policy v2 only)."""
        from .publish_pr import Publisher, PRWriteError
        read_only = payload.get('reconcile_only') is True
        if read_only:
            payload = payload['original_payload']
        write_guard = getattr(self, 'write_guard', None)
        if write_guard is None and not read_only:
            raise ValueError('lease_lost')
        publisher=Publisher(self.registry,self.state_root,self.config.get('provenance_dir') or self.state_root/'provenance',
                            artifacts_root=self.config.get('artifact_receipts_dir'), write_guard=write_guard,
                            repositories_file=self.config.get('repositories_file') or os.getenv('APPLICATION_REPOSITORIES_FILE'))
        self.guard()
        expected = payload.get('policy')
        if not isinstance(expected, dict):
            return {'ok': False, 'write_outcome': 'not_written', 'error': 'merge_policy_mismatch'}
        try:
            outcome = 'not_written' if read_only else 'written'
            if kind=='publish_pr':
                self.observe('publish_pull_request')
                record=publisher.publish(payload['service'],payload['artifact_key'],payload['action_id'],body=payload.get('body'),
                                         expected_policy=expected, read_only=read_only)
                return {'ok':record.get('state')=='published','write_outcome':outcome,'pull_request':
                        {k:record.get(k) for k in ('repository','branch','commit','base_commit','pr_number','pr_url',
                                                   'artifact_key','source_tree_sha256','state','policy')}}
            self.observe('merge_pull_request')
            record=publisher.merge(payload['service'],payload['pr_number'],payload['head_commit'],payload['base_commit'],
                                   payload['action_id'],expected_policy=expected,artifact_key=payload['artifact_key'],
                                   source_tree_sha256=payload['source_tree_sha256'],read_only=read_only)
            return {'ok':record.get('state')=='merged','write_outcome':outcome,'merge':
                    {k:record.get(k) for k in ('state','pr_number','merge_commit')}}
        except PRWriteError as exc:
            return {'ok': False, 'write_outcome': 'not_written' if read_only else exc.outcome, 'error': str(exc)}
        except ValueError as exc:
            code = str(exc) if re.fullmatch('[a-z][a-z0-9_]{1,100}', str(exc)) else 'pr_job_failed'
            return {'ok': False, 'write_outcome': 'not_written', 'error': code}

    def released_source(self,profile,image,artifact):
        """The build receipt's exact released tree. Only a hash-identical tree can ground developer tests."""
        directory=self.config.get('provenance_dir') or self.state_root/'provenance'
        path=Path(directory)/(profile['service']+'-'+image.rsplit(':',1)[1]+'.json')
        if path.is_symlink() or not path.is_file():raise ValueError('released_source_unobserved')
        stat=path.stat()
        if stat.st_uid!=os.getuid() or stat.st_mode&0o022:raise ValueError('released_source_untrusted')
        proof=json.loads(path.read_text())
        if (proof.get('provenance_kind')!='local_build_receipt' or proof.get('image')!=image or
                proof.get('profile_id')!=profile['id'] or digest(proof.get('file_sha256'))!=artifact.get('source_tree_sha256')):
            raise ValueError('released_source_mismatch')
        return {'root':proof['source_root'],'file_sha256':proof['file_sha256'],'image':image,'profile_id':profile['id']}

    def dev_identity(self,service,uid,image):
        """Pinned dev Deployment: UID, settled generation, all replicas ready, every owned ready Pod running exactly image."""
        profile=self.registry.get(service)
        doc=self.kube.read('dev',service)
        observed=summarize(doc,'dev',service,self.registry)
        md,st=doc['metadata'],doc.get('status') or {}
        count=doc['spec'].get('replicas',1);gen=md.get('generation')
        if (md.get('namespace')!='dev' or md.get('name')!=service or md.get('deletionTimestamp') or observed['uid']!=uid
                or not same_manifest(observed['image'], image, profile['image_repository']) or type(gen) is not int or st.get('observedGeneration',0)<gen or count<1
                or any(st.get(k)!=count for k in ('updatedReplicas','readyReplicas','availableReplicas'))):
            return None
        pods=self.kube.pods('dev',service)
        if len(pods)!=count or not all(p.get('owned') is True and p.get('ready') is True and same_manifest(p.get('image_id'), image, profile['image_repository']) for p in pods):
            return None
        return {'uid':uid,'generation':gen,'template_sha256':observed['template_sha256'],'replicas':count,'image':image}

    def qa(self,job):
        """Real dev UI QA via the QA lane's browser helper. Reads only: dev Deployment/Pods, registered UI, registered reads."""
        from .dev_ui_qa import run_dev_ui_qa
        payload=job['payload'];service=payload['service']
        profile=self.registry.get(service,payload.get('profile_id'))
        if payload.get('stage')!='dev':raise ValueError('qa_target_mismatch')
        image=payload['artifact']['image']
        target=next((t for t in payload.get('targets') or [] if t.get('environment')=='dev' and t.get('service')==service),{})
        # Desired template image is not enough during a rollout: pin UID, generation and actual ready Pod images.
        before=self.dev_identity(service,target.get('uid'),image) if target.get('uid') else None
        configured=dict(profile)
        configured['qa_source']=self.released_source(profile,image,payload['artifact'])
        origin=(self.config.get('qa_ui_origins') or {}).get(service)
        if origin:configured['qa_ui_origin']=origin
        if service=='order':
            def inventory(item):
                if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}',item):raise ValueError('qa_inventory_item_invalid')
                return self.kube.http_get('/api/v1/namespaces/dev/services/http:inventory:8080/proxy/api/stock/'+item)
            configured['qa_inventory_read']=inventory
        job_id, fence = job['id'], job['fencing_token']
        if not re.fullmatch(r'[A-Za-z0-9_-]+', job_id) or type(fence) is not int or fence < 1:
            raise ValueError('qa_attempt_invalid')
        evidence = self.state_root / 'qa-evidence' / job_id / str(fence)
        result=run_dev_ui_qa(job={**payload,'observed_image':image if before else None},profile=configured,evidence_dir=evidence)
        capture_dir = result.pop('_capture_dir', None)
        qa = result['qa']
        reason = None
        if before:
            try:
                after = self.dev_identity(service, target['uid'], image)
            except (OSError, ValueError, TypeError, KeyError):
                self.guard()
                reason = 'dev_deployment_observation_failed'
            else:
                if after != before and qa.get('outcome') != 'unverifiable':
                    reason = 'dev_deployment_changed_during_qa'
        result['_artifacts'] = self.qa_screenshots(capture_dir, qa) if capture_dir is not None else []
        if reason:
            if qa.get('reason'):
                qa['browser_reason'] = qa['reason']
            qa.update(outcome='unverifiable', reason=reason)
            qa['receipt_id'] = digest({key: value for key, value in qa.items() if key != 'receipt_id'})
            result.update(ok=False, error=reason)
        return result

    @staticmethod
    def qa_screenshots(directory,qa):
        """Read the browser's exact capture directory and retain only journal-bound images."""
        from .dev_ui_qa import _describe_steps

        root = Path(directory)
        observed, journal_read = Executor._qa_journal(root)
        contracts = (qa.get('qa_plan') or {}).get('flows') or []
        flow_indexes = {flow['id']: index for index, flow in enumerate(contracts)}
        stopped = qa.get('reason') == 'qa_browser_run_failed'
        flows = qa.get('flows') or []
        if stopped:
            flows = Executor._qa_recover_flows(observed, contracts)
        elif not any('journal' in flow for flow in flows):
            return []

        journal = [item for flow in flows for item in (flow.get('journal') or [])]
        matches = journal_read and observed == journal
        found = []
        if matches or stopped:
            for i, flow in enumerate(flows):
                flow_id = flow['id']
                index = flow_indexes.get(flow_id, i)
                flow_steps = flow.get('steps') or []
                if len(flow_steps) > 12:
                    continue
                for step in flow_steps:
                    step_id, expected = step.get('id'), step.get('screenshot_sha256')
                    if not isinstance(step_id, str) or not re.fullmatch(r'[a-z_]{1,32}', step_id) or not (stopped or expected):
                        continue
                    path = root / f'flow-{index}-{step_id}.png'
                    hashed = Executor._qa_capture_hash(path)
                    if not hashed or not (stopped or hashed == expected):
                        continue
                    if stopped:
                        step['screenshot_sha256'] = hashed
                    found.append({'sha256': hashed, 'path': str(path), 'flow_id': flow_id, 'step_id': step_id})

        if stopped and flows:
            for flow in flows:
                _describe_steps(flow, contracts[flow_indexes[flow['id']]], journal_only=True)
            qa['flows'] = flows
            qa['steps'] = [dict(step, id=f"{flow['id']}/{step['id']}")
                           for flow in flows for step in flow['steps']]
        expected_ids = [(row['flow_id'], row['step_id']) for row in journal]
        found_ids = [(row['flow_id'], row['step_id']) for row in found]
        qa['screenshot_journal_matched'] = not stopped and matches and expected_ids == found_ids
        qa['receipt_id'] = digest({key: value for key, value in qa.items() if key != 'receipt_id'})
        return found

    @staticmethod
    def _qa_journal(root):
        """Return the readable prefix even when the final record was interrupted."""
        path = root / 'steps.jsonl'
        if root.is_symlink() or path.is_symlink() or not path.is_file():
            return [], False
        rows = []
        try:
            with path.open('rb') as stream:
                raw = stream.read(64_001)
            if len(raw) > 64_000:
                return rows, False
            for line in raw.splitlines():
                row = json.loads(line)
                if not isinstance(row, dict) or set(row) != {'flow_id', 'step_id', 'outcome'} or not all(
                        isinstance(value, str) for value in row.values()):
                    return rows, False
                rows.append(row)
        except (OSError, ValueError):
            return rows, False
        return rows, True

    @staticmethod
    def _qa_recover_flows(journal, contracts):
        from .dev_ui_qa import browser_step_ids

        by_id = {contract['id']: contract for contract in contracts}
        recovered = {}
        for row in journal:
            flow_id, step_id, outcome = row['flow_id'], row['step_id'], row['outcome']
            contract = by_id.get(flow_id)
            if not contract:
                break
            flow = recovered.setdefault(flow_id, {'id': flow_id, 'journal': [], 'steps': []})
            steps = flow['steps']
            allowed = browser_step_ids(catalog='detail_path' in contract, has_input=bool(contract.get('input')))
            if len(steps) >= len(allowed) or step_id != allowed[len(steps)] or outcome not in ('passed', 'failed', 'unverifiable'):
                break
            flow['journal'].append(row)
            steps.append({'id': step_id, 'status': outcome})
        return [flow for flow in recovered.values() if flow['steps']]

    @staticmethod
    def _qa_capture_hash(path):
        import hashlib

        if path.is_symlink() or not path.is_file():
            return None
        try:
            with path.open('rb') as stream:
                png = stream.read(300_001)
        except OSError:
            return None
        if (len(png) <= 300_000 and png.startswith(b'\x89PNG\r\n\x1a\n')
                and png.endswith(b'\0\0\0\0IEND\xaeB\x60\x82')):
            return hashlib.sha256(png).hexdigest()
        return None
