"""격리 fixture workspace·실제 소스·fake Docker 명령 경계 검증."""
import importlib.util
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT))
from liveprobe.application_runner.profiles import Registry,digest
from liveprobe.application_runner.source import source_files,snapshot

class FixtureTests(unittest.TestCase):
    def test_fixture_copy_patch_build_manifest_and_provenance_match_without_source_mutation(self):
        from liveprobe.application_runner.fixture import FixtureBuilder
        from liveprobe.application_runner.host import DockerHost,ProcessResult
        calls=[];image='liveprobe/catalog@sha256:'+'d'*64
        def run(argv,timeout=0):
            calls.append(argv)
            if argv[1] == 'build':
                context = Path(argv[-1])
                self.assertEqual(stat.S_IMODE(context.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE((context / 'app.py').stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE((context / 'static').stat().st_mode), 0o755)
            if 'inspect' in argv:return ProcessResult(0,json.dumps([{'RepoDigests':[image]}]),'')
            return ProcessResult(0,'','')
        registry=Registry(ROOT);profile=registry.get('catalog');original=source_files(ROOT/profile['source_root'])
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)/'state'
            builder=FixtureBuilder(registry,DockerHost({},run),state)
            dry=builder.run('catalog-title-key','dev',dry_run=True)
            self.assertEqual(dry['writes'],0);self.assertFalse(state.exists());self.assertEqual(calls,[])
            result=builder.run('catalog-title-key','dev')
            self.assertEqual(result['image'],image)
            proof=json.loads(Path(result['proof_file']).read_text())
            workspace=Path(proof['source_root'])
            self.assertTrue(workspace.is_relative_to(state.resolve()));self.assertTrue((workspace/'.application-owner').is_file())
            self.assertIn("name=row['display_name']",(workspace/'app.py').read_text())
            self.assertEqual(proof['provenance_kind'],'local_build_receipt')
            pinned=snapshot(workspace,profile,image,proof)
            self.assertTrue(pinned['provenance_verified']);self.assertIsNone(pinned['base_commit'])
            self.assertEqual(proof['file_sha256'],{p:digest(t.encode()) for p,t in source_files(workspace).items()})
            self.assertEqual(Path(result['proof_file']).name,'catalog-'+'d'*64+'.json')
            self.assertEqual(Path(result['proof_file']).stat().st_mode&0o077,0)
            self.assertTrue(any('build' in c for c in calls));self.assertTrue(any('inspect' in c for c in calls))
            self.assertLess(next(i for i, c in enumerate(calls) if c[1] == 'run'),
                            next(i for i, c in enumerate(calls) if c[1:3] == ['image', 'tag']))
            self.assertTrue(all('push' not in c for c in calls))
            self.assertEqual(original,source_files(ROOT/profile['source_root']))
    def test_fixture_business_read_fails_then_exact_reverse_patch_passes_without_network(self):
        from liveprobe.application_runner.fixture import FixtureBuilder
        from liveprobe.application_runner.deploy import validate_business
        from liveprobe.application_runner.source import parse_patch,apply_changes
        class Host:
            def build(self, workspace, profile, tree, *, record):
                receipt = {'image':'liveprobe/catalog@sha256:'+'e'*64,'manifest_observed':True,'source_tree_sha256':tree}
                record(receipt)
                return receipt
            def observe_manifest(self,image):return image
        with tempfile.TemporaryDirectory() as tmp:
            result=FixtureBuilder(Registry(ROOT),Host(),tmp).run('catalog-title-key','dev')
            proof=json.loads(Path(result['proof_file']).read_text());workspace=Path(proof['source_root'])
            # Load the real isolated service modules, but no HTTP socket/background.
            code="import app; from runtime import Runtime; r=Runtime('catalog','catalog',{}); b=app.Catalog(r); print(b.handle('GET','/api/products',{},{}))"
            broken=subprocess.run([sys.executable,'-B','-c',code],cwd=workspace,capture_output=True,text=True)
            self.assertNotEqual(broken.returncode,0);self.assertIn("KeyError: 'display_name'",broken.stderr)
            (workspace/'app.py').write_text((ROOT/'services/catalog/app.py').read_text())
            fixed=subprocess.run([sys.executable,'-B','-c',code],cwd=workspace,capture_output=True,text=True)
            self.assertEqual(fixed.returncode,0,fixed.stderr);self.assertIn("'price': 79000",fixed.stdout)
    def test_fixture_deploy_uses_same_two_cas_patches_and_keeps_lock_until_confirmation(self):
        from liveprobe.application_runner.fixture import FixtureBuilder
        from test_runner_fencing import KubeHTTP,KEYS
        class Host:
            def build(self, workspace, profile, tree, *, record):
                receipt = {'image':'liveprobe/catalog@sha256:'+'b'*64,'manifest_observed':True,'source_tree_sha256':tree}
                record(receipt)
                return receipt
            def observe_manifest(self,image):return image
        api=KubeHTTP()
        with tempfile.TemporaryDirectory() as tmp:
            builder=FixtureBuilder(api.registry,Host(),tmp)
            result=builder.run('catalog-title-key','dev')
            deployed=builder.deploy(result,api.transport())
            self.assertTrue(deployed['ok']);self.assertEqual(len(api.patches),2)
            self.assertTrue(all(k in api.doc['metadata']['annotations'] for k in KEYS))
            self.assertTrue(hasattr(builder,'confirm_deployment'),'intentional failing fixture requires read-only confirmation before unlock')
            confirmed=builder.confirm_deployment(api.transport())
            self.assertTrue(confirmed['ok'])
            self.assertEqual(len(api.patches),3)
            self.assertFalse(any(k in api.doc['metadata']['annotations'] for k in KEYS))
            self.assertFalse(any(o['op']=='replace' and o['path'].endswith('/image') for o in api.patches[-1]))

    def test_fixture_non_dev_unknown_and_missing_digest_fail_closed(self):
        from liveprobe.application_runner.fixture import FixtureBuilder
        from liveprobe.application_runner.host import DockerHost,ProcessResult
        calls=[]
        def run(argv,timeout=0):calls.append(argv);return ProcessResult(0,'[{"Id":"sha256:config-only","RepoDigests":[]}]','')
        with tempfile.TemporaryDirectory() as tmp:
            builder=FixtureBuilder(Registry(ROOT),DockerHost({},run),Path(tmp)/'state')
            for env in ('stg','prd'):
                with self.assertRaisesRegex(ValueError,'fixture_dev_only'):builder.run('catalog-title-key',env)
            with self.assertRaisesRegex(ValueError,'fixture_unregistered'):builder.run('../catalog','dev')
            self.assertEqual(calls,[])
            with self.assertRaisesRegex(ValueError,'manifest_digest_not_observed'):builder.run('catalog-title-key','dev')
            self.assertFalse(any((Path(tmp)/'state/provenance').glob('*.json')))

    def test_split_runners_source_builds_and_cluster_deploys_from_the_receipt(self):
        # Source runner: Docker build, proof into the shared provenance directory, receipt next to artifact receipts.
        # Cluster runner: no Docker at all; deploys from the receipt and confirms read-only.
        from liveprobe.application_runner.fixture import FixtureBuilder
        from test_runner_fencing import KubeHTTP,KEYS
        api=KubeHTTP();image=api.new  # the fake cluster's Pods run this image after the rollout
        class SourceHost:
            def build(self, workspace, profile, tree, *, record):
                receipt = {'image':image,'manifest_observed':True,'source_tree_sha256':tree}
                record(receipt)
                return receipt
            def observe_manifest(self,observed):return observed
        class NoDocker:
            def build(self,*args):raise AssertionError('the cluster runner never builds')
            def observe_manifest(self,*args):raise AssertionError('the cluster runner has no Docker')
        with tempfile.TemporaryDirectory() as tmp:
            exchange=Path(tmp)/'exchange'
            source=FixtureBuilder(api.registry,SourceHost(),Path(tmp)/'source',provenance_root=exchange/'provenance',
                                  receipts_root=exchange/'artifacts')
            built=source.run('catalog-title-key','dev')
            self.assertEqual(Path(built['proof_file']).parent,(exchange/'provenance').resolve())
            retained=Path(json.loads(Path(built['proof_file']).read_text())['source_root'])
            self.assertTrue(retained.is_relative_to((exchange/'provenance'/'sources').resolve()))
            self.assertTrue((retained/'app.py').is_file())
            receipt=Path(built['receipt_file'])
            self.assertEqual(receipt.name,'fixture-catalog-title-key.json');self.assertEqual(receipt.stat().st_mode&0o077,0)
            self.assertEqual(json.loads(receipt.read_text())['image'],image)
            self.assertEqual(api.patches,[])
            cluster=FixtureBuilder(api.registry,NoDocker(),Path(tmp)/'cluster',receipts_root=exchange/'artifacts')
            deployed=cluster.deploy_built('catalog-title-key',api.transport())
            self.assertTrue(deployed['ok']);self.assertEqual(len(api.patches),2)
            self.assertTrue(any(o['op']=='replace' and o['path'].endswith('/image') and o['value']==image
                                for patch in api.patches for o in patch))
            # A retry before confirmation would overwrite the only record of the first attempt.
            with self.assertRaisesRegex(ValueError,'fixture_deployment_unconfirmed'):
                cluster.deploy_built('catalog-title-key',api.transport())
            self.assertEqual(len(api.patches),2)
            confirmed=cluster.confirm_deployment(api.transport())
            self.assertTrue(confirmed['ok']);self.assertFalse(any(k in api.doc['metadata']['annotations'] for k in KEYS))
            self.assertTrue(json.loads((Path(tmp)/'cluster'/'last-fixture-deployment.json').read_text())['settled'])

    def test_cluster_fixture_deploy_refuses_a_missing_untrusted_or_foreign_receipt(self):
        import os
        from liveprobe.application_runner.fixture import FixtureBuilder
        from test_runner_fencing import KubeHTTP
        api=KubeHTTP()
        with tempfile.TemporaryDirectory() as tmp:
            receipts=Path(tmp)/'artifacts';receipts.mkdir()
            cluster=FixtureBuilder(api.registry,None,Path(tmp)/'cluster',receipts_root=receipts)
            with self.assertRaisesRegex(ValueError,'fixture_receipt_missing'):cluster.deploy_built('catalog-title-key',api.transport())
            path=receipts/'fixture-catalog-title-key.json'
            good={'ok':True,'fixture':'catalog-title-key','environment':'dev','service':'catalog',
                  'image':'liveprobe/catalog@sha256:'+'c'*64}
            for bad,code in (({**good,'service':'order'},'fixture_receipt_invalid'),
                             ({**good,'environment':'prd'},'fixture_receipt_invalid'),
                             ({**good,'ok':False},'fixture_receipt_invalid'),
                             ({**good,'image':'evil/catalog@sha256:'+'c'*64},'.'),):
                path.write_text(json.dumps(bad));os.chmod(path,0o600)
                with self.assertRaisesRegex(ValueError,code):cluster.deploy_built('catalog-title-key',api.transport())
            path.write_text(json.dumps(good));os.chmod(path,0o666)
            with self.assertRaisesRegex(ValueError,'fixture_receipt_untrusted'):cluster.deploy_built('catalog-title-key',api.transport())
            path.unlink();(receipts/'elsewhere.json').write_text(json.dumps(good));os.chmod(receipts/'elsewhere.json',0o600)
            path.symlink_to(receipts/'elsewhere.json')
            with self.assertRaisesRegex(ValueError,'fixture_receipt_untrusted'):cluster.deploy_built('catalog-title-key',api.transport())
            path.unlink();os.mkfifo(path,0o600)  # no writer: must be refused at once, not block
            with self.assertRaisesRegex(ValueError,'fixture_receipt_untrusted'):cluster.deploy_built('catalog-title-key',api.transport())
            with self.assertRaisesRegex(ValueError,'fixture_unregistered'):cluster.deploy_built('../catalog',api.transport())
            self.assertEqual(api.patches,[])
            with self.assertRaisesRegex(ValueError,'fixture_receipt_not_provisioned'):
                FixtureBuilder(api.registry,None,Path(tmp)/'x').deploy_built('catalog-title-key',api.transport())

    def test_fixture_deployment_record_states(self):
        import fcntl,os
        from liveprobe.application_runner.fixture import FixtureBuilder
        from test_runner_fencing import KubeHTTP
        api=KubeHTTP()
        with tempfile.TemporaryDirectory() as tmp:
            receipts=Path(tmp)/'artifacts';receipts.mkdir();state=Path(tmp)/'cluster';state.mkdir()
            path=receipts/'fixture-catalog-title-key.json'
            path.write_text(json.dumps({'ok':True,'fixture':'catalog-title-key','environment':'dev','service':'catalog',
                                        'image':api.new}));os.chmod(path,0o600)
            cluster=FixtureBuilder(api.registry,None,state,receipts_root=receipts)
            last=state/'last-fixture-deployment.json'
            # A record from the previous version (no `settled`) was confirmed before it could deploy again.
            last.write_text(json.dumps({'fixture':'catalog-title-key','payload':{'stage':'dev'}}))
            # Another deploy or confirmation of the same state directory holds the lock.
            holder=os.open(state/'.fixture-deployment.lock',os.O_RDWR|os.O_CREAT,0o600)
            fcntl.flock(holder,fcntl.LOCK_EX|fcntl.LOCK_NB)
            try:
                with self.assertRaisesRegex(ValueError,'fixture_deployment_busy'):cluster.deploy_built('catalog-title-key',api.transport())
                with self.assertRaisesRegex(ValueError,'fixture_deployment_busy'):cluster.confirm_deployment(api.transport())
            finally:os.close(holder)
            self.assertEqual(api.patches,[])
            self.assertTrue(cluster.deploy_built('catalog-title-key',api.transport())['ok'])
            self.assertIs(json.loads(last.read_text())['settled'],False)
            # Stopped after the record but before the Deployer's journal: nothing was written, so it settles.
            saved=json.loads(last.read_text());saved['payload']=dict(saved['payload'],attempt_id='fixture-'+'0'*32,
                                                                       idempotency_key='fixture-'+'0'*32,release_id='fixture-'+'0'*32)
            last.write_text(json.dumps(saved))
            result=cluster.confirm_deployment(api.transport())
            self.assertEqual(result.get('error'),'write_journal_missing')
            self.assertTrue(json.loads(last.read_text())['settled'])

    def test_legacy_cli_keeps_its_own_fixture_paths(self):
        from unittest import mock
        from liveprobe.application_runner import cli, fixture
        seen={}
        class Recorder(fixture.FixtureBuilder):
            def __init__(self,*args,**kwargs):
                seen.update(kwargs);raise ValueError('stop_after_construction')
        with tempfile.TemporaryDirectory() as tmp:
            runtime=Path(tmp)/'runtime.json'
            runtime.write_text(json.dumps({'kube_api':'http://127.0.0.1:1','provenance_dir':str(Path(tmp)/'x'),
                                           'artifact_receipts_dir':str(Path(tmp)/'y')}))
            argv=['build-fixture','--fixture','catalog-title-key','--state-dir',str(Path(tmp)/'state'),'--api-url',
                  'http://127.0.0.1:1','--machine-token-file',str(Path(tmp)/'token'),'--runtime-config',str(runtime)]
            with mock.patch.object(fixture,'FixtureBuilder',Recorder),mock.patch('kubernetes.client.ApiClient'),\
                    mock.patch('liveprobe.application_runner.host.DockerHost'):
                for role,expected in (('legacy',(None,None)),('source',(str(Path(tmp)/'x'),str(Path(tmp)/'y')))):
                    seen.clear();cli.main(argv+['--role',role])
                    self.assertEqual((seen.get('provenance_root'),seen.get('receipts_root')),expected,role)

    def test_fixture_cli_keeps_deploy_pointer_only_in_journal(self):
        import contextlib, io, os
        from copy import deepcopy
        from unittest import mock
        from liveprobe.application_runner import cli, fixture
        from liveprobe.application_runner.deploy import Conflict, Deployer
        from test_runner_fencing import KubeHTTP

        api = KubeHTTP()
        class RejectingKube:
            def read(self, environment, service):
                return deepcopy(api.doc)
            def patch(self, environment, service, operations):
                raise Conflict('patch_test_failed', '/metadata')

        for role in ('legacy', 'cluster'):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipts = root / 'receipts'
                receipts.mkdir()
                receipt = receipts / 'fixture-catalog-title-key.json'
                receipt.write_text(json.dumps({'ok': True, 'fixture': 'catalog-title-key', 'environment': 'dev',
                                               'service': 'catalog', 'image': api.new}))
                os.chmod(receipt, 0o600)
                runtime = root / 'runtime.json'
                runtime.write_text(json.dumps({'kube_api': 'http://127.0.0.1:1',
                                               'artifact_receipts_dir': str(receipts)}))
                args = ['build-fixture', '--fixture', 'catalog-title-key', '--deploy', '--role', role,
                        '--state-dir', str(root / 'state'), '--api-url', 'http://127.0.0.1:1',
                        '--machine-token-file', str(root / 'token'), '--runtime-config', str(runtime)]
                proof = root / 'proof.json'
                proof.write_text(json.dumps({'source_root': str(root)}))
                built = {'ok': True, 'fixture': 'catalog-title-key', 'environment': 'dev', 'image': api.new,
                         'proof_file': str(proof)}
                kube = RejectingKube()
                output = io.StringIO()
                with mock.patch('kubernetes.client.ApiClient'), \
                     mock.patch('liveprobe.application_runner.host.DockerHost') as host, \
                     mock.patch.object(fixture, 'snapshot'), \
                     mock.patch('liveprobe.application_runner.deploy.KubeTransport', return_value=kube), \
                     mock.patch.object(fixture.FixtureBuilder, 'run', return_value=built), \
                     contextlib.redirect_stdout(output):
                    host.return_value.observe_manifest.return_value = api.new
                    self.assertEqual(cli.main(args), 1)
                self.assertNotIn('error_path', output.getvalue())
                self.assertNotIn('/metadata', output.getvalue())
                saved = json.loads((root / 'state' / 'execution' / 'last-fixture-deployment.json').read_text())
                payload = saved['payload']
                deployer = Deployer(api.registry, kube, root / 'state' / 'execution' / 'deployments')
                journal = json.loads(deployer.state_path(payload).read_text())['result']
                self.assertEqual(journal['error_path'], '/metadata')
                self.assertNotIn('error_path', deployer.deploy(payload, 1))

    def test_cli_fixture_roles(self):
        import contextlib,io
        from liveprobe.application_runner import cli
        with tempfile.TemporaryDirectory() as tmp:
            runtime=Path(tmp)/'runtime.json';runtime.write_text('{}')
            base=['build-fixture','--fixture','catalog-title-key','--state-dir',str(Path(tmp)/'state'),'--api-url',
                  'http://127.0.0.1:1','--machine-token-file',str(Path(tmp)/'token'),'--runtime-config',str(runtime)]
            def error(*extra):
                stream=io.StringIO()
                with contextlib.redirect_stderr(stream):self.assertEqual(cli.main(base+list(extra)),1)
                return json.loads(stream.getvalue())['error']
            for extra in (('--role','qa'),('--role','source','--deploy'),('--role','source','--confirm-deployment'),
                          ('--role','cluster')):
                self.assertEqual(error(*extra),'runner_role_job_forbidden',extra)
            # Allowed combinations get past the role gate (and stop at the missing local Kubernetes proxy here).
            for extra in (('--role','source'),('--role','cluster','--deploy'),('--role','cluster','--confirm-deployment')):
                self.assertNotEqual(error(*extra),'runner_role_job_forbidden',extra)

if __name__=='__main__':unittest.main()
