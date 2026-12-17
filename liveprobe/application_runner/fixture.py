"""직접 등록한 읽기 오류 fixture만 격리 복사하고 로컬 빌드한다.

Split runners (2026-11-30): the source runner builds (it has Docker) and publishes the provenance proof where the
source runner later pins incident sources (`provenance_dir`) plus a fixture receipt next to tested-artifact receipts
(`artifact_receipts_dir`). The cluster runner, which has no Docker, deploys from that receipt the way it deploys a
tested artifact; the rollout check still observes the running image. A legacy single runner builds and deploys in one
process as before."""
import json
import os
from pathlib import Path
import uuid
from .profiles import digest,manifest_image
from .image_build import write_build_receipts
from .provenance import read_receipt, receipt_path, source_executable_paths, stage_source
from .source import source_files,parse_patch,apply_changes,snapshot
from .worker import durable_write

FIXTURES={'catalog-title-key':{'service':'catalog','patch':'deploy/samsung/application-fixtures/catalog-title-key.patch'}}


class FixtureBuilder:
    def __init__(self,registry,host,state_root,provenance_root=None,receipts_root=None):
        self.registry=registry;self.host=host;self.state_root=Path(state_root).resolve()
        self.provenance_root=Path(provenance_root).resolve() if provenance_root else self.state_root/'provenance'
        self.shared_provenance = provenance_root is not None
        self.receipts_root=Path(receipts_root).resolve() if receipts_root else None

    def receipt_path(self,fixture):
        if self.receipts_root is None:raise ValueError('fixture_receipt_not_provisioned')
        return self.receipts_root/('fixture-'+fixture+'.json')

    def run(self,fixture,environment,dry_run=False):
        if environment!='dev':raise ValueError('fixture_dev_only')
        if fixture not in FIXTURES:raise ValueError('fixture_unregistered')
        registration=FIXTURES[fixture];profile=self.registry.get(registration['service'])
        if dry_run:return {'ok':True,'fixture':fixture,'environment':environment,'writes':0,'dry_run':True}
        workspace=self.state_root/'workspaces'/('fixture-'+uuid.uuid4().hex)
        workspace.mkdir(mode=0o700,parents=True)
        (workspace/'.application-owner').write_text(workspace.name)
        retained={'proof':None}
        from .build import cleanup_workspace
        try:return self._run(fixture,environment,registration,profile,workspace,retained)
        finally:cleanup_workspace(workspace,workspace.parent/'cleanup',retained['proof'])

    def _run(self,fixture,environment,registration,profile,workspace,retained):
        root=self.registry.root/profile['source_root']
        files=source_files(root)
        original={p:digest(t.encode()) for p,t in files.items()}
        stage_source(workspace, files, executable_paths=source_executable_paths(root, files), private=True)
        diff=(self.registry.root/registration['patch']).read_text()
        changes=parse_patch(diff,workspace,profile['test_root'])
        if set(changes)!={'app.py'}:raise ValueError('fixture_patch_scope_invalid')
        apply_changes(workspace,changes,False,profile['test_root'])
        files=source_files(workspace);hashes={p:digest(t.encode()) for p,t in files.items()};tree=digest(hashes)
        from .build import Builder

        def record(receipt):
            Builder.assert_tree(workspace, hashes)
            image = manifest_image(receipt['image'], profile['image_repository'])
            if not receipt.get('manifest_observed') or receipt.get('source_tree_sha256') != tree:
                raise ValueError('build_receipt_mismatch')
            if original != {p: digest(t.encode()) for p, t in source_files(root).items()}:
                raise ValueError('fixture_original_source_changed')
            proofpath = receipt_path(self.provenance_root, profile, image)
            try:
                write_build_receipts(self.provenance_root, self.registry.profiles, profile, image, workspace,
                                     hashes, copy=self.shared_provenance)
            finally:
                saved = read_receipt(proofpath)
                if saved and Path(saved['source_root']) == workspace:
                    retained['proof'] = str(proofpath)

        receipt = self.host.build(workspace, profile, tree, record=record)
        image = receipt['image']
        proofpath = receipt_path(self.provenance_root, profile, image)
        proof = read_receipt(proofpath)
        durable_write(workspace/'.application-receipt.json',{'fixture':fixture,'diff_sha256':digest(diff.encode()),
                      'original_file_sha256':original,'build':receipt,'proof':proof})
        result={'ok':True,'fixture':fixture,'environment':environment,'image':image,'proof_file':str(proofpath)}
        if self.receipts_root is not None:
            # Read by the cluster runner, which cannot observe the manifest itself.
            durable_write(self.receipt_path(fixture),{**result,'service':profile['service'],'proof_sha256':digest(proof),
                                                      'source_tree_sha256':tree})
            result['receipt_file']=str(self.receipt_path(fixture))
        return result

    def deploy(self,result,kube):
        from .deploy import Deployer,summarize
        if result.get('environment')!='dev' or result.get('fixture') not in FIXTURES:raise ValueError('fixture_dev_only')
        service=FIXTURES[result['fixture']]['service']
        profile=self.registry.get(service);proof=json.loads(Path(result['proof_file']).read_text())
        snapshot(proof['source_root'],profile,result['image'],proof)
        if self.host.observe_manifest(result['image'])!=result['image']:raise ValueError('source_manifest_mismatch')
        return self._deploy(result['fixture'],service,result['image'],kube)

    def deploy_built(self,fixture,kube):
        """Cluster role: deploy the fixture the source runner built, trusting its receipt like a tested artifact."""
        if fixture not in FIXTURES:raise ValueError('fixture_unregistered')
        receipt=self._trusted_receipt(self.receipt_path(fixture))
        service=FIXTURES[fixture]['service'];profile=self.registry.get(service)
        if (receipt.get('ok') is not True or receipt.get('fixture')!=fixture or receipt.get('environment')!='dev'
                or receipt.get('service')!=service or not isinstance(receipt.get('image'),str)):
            raise ValueError('fixture_receipt_invalid')
        image=manifest_image(receipt['image'],profile['image_repository'])
        return self._deploy(fixture,service,image,kube)

    @staticmethod
    def _trusted_receipt(path):
        # One open without following links; type, owner and mode come from the same descriptor that is read.
        import stat as stat_module
        try:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)  # a FIFO must not block the runner
        except FileNotFoundError:raise ValueError('fixture_receipt_missing') from None
        except OSError:raise ValueError('fixture_receipt_untrusted') from None
        with os.fdopen(fd,'rb') as stream:
            info=os.fstat(stream.fileno())
            if (not stat_module.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o022
                    or info.st_size>65536):
                raise ValueError('fixture_receipt_untrusted')
            return json.loads(stream.read())

    def _state_lock(self):
        """Fixture deploys and confirmations of one state directory run one at a time."""
        import contextlib,fcntl
        self.state_root.mkdir(mode=0o700,parents=True,exist_ok=True)
        fd=os.open(self.state_root/'.fixture-deployment.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd);raise ValueError('fixture_deployment_busy') from None
        @contextlib.contextmanager
        def held():
            try:yield
            finally:os.close(fd)
        return held()

    def _deploy(self,fixture,service,image,kube):
        with self._state_lock():
            return self._deploy_locked(fixture,service,image,kube)

    def _deploy_locked(self,fixture,service,image,kube):
        from .deploy import Deployer,summarize
        last=self.state_root/'last-fixture-deployment.json'
        # Keep an unconfirmed attempt confirmable: a retry would overwrite the only record of it. Records written
        # before 2026-11-30 carry no `settled` key; that version confirmed before it could deploy again.
        if last.is_file() and json.loads(last.read_text()).get('settled') is False:
            raise ValueError('fixture_deployment_unconfirmed')
        target=summarize(kube.read('dev',service),'dev',service,self.registry)
        target['previous_image']=target.pop('image')
        release='fixture-'+uuid.uuid4().hex
        payload={'stage':'dev','targets':[target],'artifact':{'image':image,'affected_services':[service]},
                 'authorization_kind':'auto_dev','release_id':release,'attempt_id':release,'idempotency_key':release}
        deployer=Deployer(self.registry,kube,self.state_root/'deployments')
        durable_write(self.state_root/'fixture-deployments'/(release+'.json'),payload)
        durable_write(self.state_root/'last-fixture-deployment.json',{'fixture':fixture,'payload':payload,'settled':False})
        return deployer.deploy(payload,1)

    def confirm_deployment(self,kube):
        with self._state_lock():
            return self._confirm_locked(kube)

    def _confirm_locked(self,kube):
        from .deploy import Deployer
        path=self.state_root/'last-fixture-deployment.json'
        if path.is_symlink() or not path.is_file():raise ValueError('fixture_deployment_missing')
        saved=json.loads(path.read_text());payload=saved['payload']
        if saved['fixture'] not in FIXTURES or payload['stage']!='dev':raise ValueError('fixture_dev_only')
        deployer=Deployer(self.registry,kube,self.state_root/'deployments')
        result=deployer.reconcile(payload,1)  # read-only UID/manifest/rollout confirmation
        if result['ok'] and result['write_outcome']=='written':deployer.release_confirmed(payload)
        # The Deployer journals before its first PATCH, so a missing journal means this attempt wrote nothing.
        if result['ok'] or result.get('write_outcome')=='not_written' or result.get('error')=='write_journal_missing':
            durable_write(path,{**saved,'settled':True})
        return result
