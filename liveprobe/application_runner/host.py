"""셸 없는 고정 Docker argv. 자격·호스트 socket은 시험 컨테이너에 전달하지 않는다."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import time
import uuid
import xml.etree.ElementTree as ET
from .build import Builder, test_command, final_manifest
from .profiles import digest, manifest_image
from .image_build import inspect_image, local_image, verify_runtime_readability
from .provenance import source_executable_paths, source_hashes, stage_source
from .source import source_files
if __package__.startswith('liveprobe.'):
    from ..app.application.catalog import DEV_RESERVATION_PROFILE
else:
    from app.application.catalog import DEV_RESERVATION_PROFILE


RANCHER_DOCKER_PLUGINS = Path('/Applications/Rancher Desktop.app/Contents/Resources/resources/darwin/docker-cli-plugins')
JAVA_APP_ROOTS = frozenset({'services/order', 'services/inventory'})


def credential_free_docker_config():
    # An explicit empty registry entry disables Docker's automatic credential store discovery.
    config = {'auths': {'https://index.docker.io/v1/': {}}}
    if RANCHER_DOCKER_PLUGINS.is_dir():
        config['cliPluginsExtraDirs'] = [str(RANCHER_DOCKER_PLUGINS)]
    return config


def offline_java_package(profile):
    if profile.get('source_root') in JAVA_APP_ROOTS:
        return 'app.jar', 'java_maven_cache'
    if profile.get('source_root') == DEV_RESERVATION_PROFILE['source_root']:
        return 'reservation-1.0.0.jar', 'reservation_maven_cache'
    if profile.get('source_root') == 'evaluation/compound/fixture':
        return 'shopfront-1.4.2.jar', 'shopfront_maven_cache'
    return None


@dataclass
class ProcessResult:
    returncode:int
    stdout:str
    stderr:str


def process(argv, cwd=None, timeout=300, *, execute=None):
    # 호출자 환경의 토큰/클라우드/DB 자격을 상속하지 않는다.
    env={'PATH':'/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin','PYTHONDONTWRITEBYTECODE':'1'}
    if '--config' in argv and argv[0]=='docker':
        client_dir = Path(argv[argv.index('--config')+1])
        env['BUILDX_CONFIG'] = str(client_dir.parent/'buildx')
        env['DOCKER_BUILDKIT'] = '1'
    result = (execute or subprocess.run)(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, timeout=timeout, shell=False)
    return ProcessResult(result.returncode,result.stdout,result.stderr)


@contextmanager
def local_build_host(config=None, *, run=None):
    config = config or {}
    run = run or process
    endpoint = config.get('docker_host')
    if not endpoint:
        if os.environ.get('DOCKER_CONTEXT') not in (None, '', 'default'):
            raise ValueError('explicit_local_docker_socket_required')
        endpoint = os.environ.get('DOCKER_HOST')
    with TemporaryDirectory(prefix='application-proof-docker-') as scratch:
        docker_config = Path(scratch) / 'client'
        docker_config.mkdir(mode=0o700)
        (docker_config / 'config.json').write_text(json.dumps(credential_free_docker_config()))
        if not endpoint:
            result = run(['docker', '--config', str(docker_config), 'context', 'inspect',
                              '--format', '{{.Endpoints.docker.Host}}', 'default'], timeout=15)
            if result.returncode:
                raise ValueError('local_docker_context_unavailable')
            endpoint = result.stdout.strip()
        if not isinstance(endpoint, str) or not endpoint.startswith('unix:///'):
            raise ValueError('local_docker_socket_required')
        yield DockerHost({**config, 'docker_host': endpoint, 'docker_config': str(docker_config)}, run=run)


class DockerHost:
    def __init__(self,config,run=process):
        self.config=config;self.run=run
        self.guard=lambda:None

    def observe_manifest(self,image):
        manifest_image(image)
        observed = final_manifest(inspect_image(self, image, error='source_manifest_not_local'), image.split('@')[0])
        if observed!=image:raise ValueError('source_manifest_mismatch')
        return observed

    def invoke(self, args, timeout=300, *, host_only=False):
        """Use the job lease for private host preparation and readback in evaluation jobs."""
        guarded=args[0] not in ('rm',) and args[:2] not in (['network','rm'],['container','inspect'],['network','inspect'],['image','rm'])
        # DOCKER_CONFIG은 부모가 준비한 인증 없는 전용 client 설정만 허용한다.
        prefix=['docker']
        if self.config.get('docker_config'):
            prefix+=['--config',str(self.config['docker_config'])]
        if self.config.get('docker_host'):
            host=self.config['docker_host']
            if not host.startswith('unix:///'):
                raise ValueError('local_docker_socket_required')
            prefix+=['--host',host]
        evaluation_dispatch = getattr(self, 'evaluation_dispatch', None) if guarded else None
        dispatch = evaluation_dispatch if not host_only else None
        lease_check = self.guard if evaluation_dispatch else getattr(self, 'write_guard', self.guard)
        permit = dispatch() if dispatch else nullcontext(lease_check() if guarded else None)
        with permit as authorization:
            remaining = authorization() if dispatch else authorization
            if isinstance(remaining, (int, float)):
                timeout = min(timeout, remaining)
            result=self.run(prefix+args,timeout=timeout)
        if guarded:self.guard()
        return result

    def tests(self,workspace,profile,phase,added,*,jar_destination=None):
        language=profile['language']
        packaging=offline_java_package(profile)
        if jar_destination is not None and (not packaging or phase != 'after'):
            raise ValueError('unexpected_reservation_package_request')
        java_paths = []
        if language == 'java' and phase == 'before':
            from .reports import test_file

            java_paths = sorted({test_file(identifier, 'java') for identifier in added})
            if not java_paths or any(not (workspace / path).is_file() for path in java_paths):
                raise ValueError('added_regression_required')
        image=self.config.get('test_images',{}).get(language)
        manifest_image(image)
        owner='application-'+uuid.uuid4().hex
        reports=workspace.parent/(owner+'-reports')
        reports.mkdir(mode=0o700)
        network=None;database=None
        try:
            if language=='domain':
                dbimage=manifest_image(self.config.get('database_image'))
                network=owner
                created=self.invoke(['network','create','--internal','--label','liveprobe.application.owner='+owner,owner],
                                    host_only=True)
                if created.returncode:raise ValueError('test_network_unavailable')
                database=owner+'-db'
                started=self.invoke(['run','-d','--name',database,'--label','liveprobe.application.owner='+owner,
                     '--network',network,'--network-alias','database','--memory=256m','--cpus=0.5',
                     '--cap-drop=ALL','--security-opt=no-new-privileges','--tmpfs','/var/lib/postgresql/data:rw,size=134217728',
                     '-e','POSTGRES_HOST_AUTH_METHOD=trust',dbimage,'-c','shared_buffers=16MB','-c','max_connections=30'],
                    host_only=True)
                if started.returncode:raise ValueError('test_database_unavailable')
                deadline=time.monotonic()+45
                while True:
                    check=self.invoke(['exec',database,'pg_isready','-U','postgres'],timeout=5,host_only=True)
                    if check.returncode==0:break
                    if time.monotonic()>=deadline:raise ValueError('test_database_not_ready')
                    time.sleep(0.5)
            runner_dir=Path(__file__).resolve().parent
            base=['run','--rm','--name',owner,'--label','liveprobe.application.owner='+owner,
                  '--network='+str(network or 'none'),'--memory=1g','--cpus=1','--pids-limit=128',
                  '--cap-drop=ALL','--security-opt=no-new-privileges','--read-only','--user',str(os.getuid())+':'+str(os.getgid()),
                  '--tmpfs','/tmp:rw,nosuid,size=268435456',
                  '--mount','type=bind,src='+str(workspace.resolve())+',dst=/workspace,readonly',
                  '--mount','type=bind,src='+str(runner_dir)+',dst=/runner,readonly',
                  '--mount','type=bind,src='+str(reports.resolve())+',dst=/reports',
                  '--workdir','/workspace','-e','PYTHONDONTWRITEBYTECODE=1','-e','PYTHONPATH=/workspace:/workspace/src:/workspace/tests',
                  '-e','SELF_TRAFFIC=0','-e','HOME=/tmp']
            if language=='java':
                # Maven 산출물만 별도 쓰기 mount다. 시험·pom·Dockerfile은 읽기 전용이다.
                (workspace/'target').mkdir(exist_ok=True)
                (reports/'java-target').mkdir()
                base+=['--mount','type=bind,src='+str((reports/'java-target').resolve())+',dst=/workspace/target']
            if packaging:
                cache=Path(self.config.get(packaging[1]) or '.')
                if not cache.is_absolute() or cache.is_symlink() or not cache.is_dir():
                    raise ValueError(packaging[1]+'_unconfigured')
                base+=['--pull=never','--mount','type=bind,src='+str(cache.resolve())+',dst=/reservation-deps,readonly',
                       '-e','MAVEN_OPTS=-Xmx256m -Duser.home=/tmp']
            if language=='domain':
                base+=['-e','TEST_DOMAIN_DSN=host=database user=postgres dbname=postgres connect_timeout=3',
                       '-e','APPLICATION_TEST_MODE='+profile['mode']]
            base+=['-e','APPLICATION_TEST_PHASE='+phase]
            if language=='node':
                from .reports import tap_rows, test_file

                paths=sorted(p.relative_to(workspace).as_posix() for p in (workspace/'test').rglob('*.js'))
                declared = {}
                if phase == 'before':
                    for identifier in added:
                        path = test_file(identifier, 'node')
                        declared.setdefault(path, []).append(identifier.split('::', 1)[1])
                    if not declared or not declared.keys() <= set(paths):
                        raise ValueError('added_regression_required')
                    paths = sorted(declared)
                # 파일별 프로세스를 실행하여 그 파일의 실제 native TAP 결과를 연결한다.
                rows=[];total=failed=errors=0;exit_code=0
                for path in paths:
                    names = declared.get(path, ())
                    result = self.invoke(base + [image, *test_command(profile, [path], node_names=names)],
                                         timeout=240, host_only=True)
                    tests_in_file = tap_rows(result.stdout, path, phase)
                    required = {f'{path}::{name}' for name in names}
                    observed_failures = {row['id'] for row in tests_in_file if row['status'] == 'failed'}
                    if (required and result.returncode in (0, 1)
                            and (result.returncode != 1 or not required <= observed_failures)):
                        # A test may depend on setup done by another test in this file.
                        result = self.invoke(base + [image, *test_command(profile, [path])],
                                             timeout=240, host_only=True)
                        tests_in_file = tap_rows(result.stdout, path, phase)
                    tests=re.findall(r'^# tests (\d+)$',result.stdout,re.M)
                    failures=re.findall(r'^# fail (\d+)$',result.stdout,re.M)
                    if len(tests)!=1 or len(failures)!=1:raise ValueError('native_test_report_missing')
                    count=int(tests[0]);bad=int(failures[0]);total+=count;failed+=bad
                    # TAP의 실제 leaf 시험 수가 없는 파일은 실행 증거로 인정하지 않는다.
                    if count>0:
                        rows.extend(tests_in_file)
                    if result.returncode not in (0,1):errors+=1
                    exit_code=max(exit_code,result.returncode)
                return {'exit_code':exit_code,'total':total,'failed':failed,'errors':errors,'executed_tests':rows,'phase':phase}
            command=test_command(profile,java_paths)
            if packaging:
                (reports / 'maven-settings.xml').write_text('<settings/>\n')
                settings = '/reports/maven-settings.xml'
                command[1:1] = ['-s', settings, '-gs', settings, '-Dmaven.repo.local=/reservation-deps']
                if jar_destination is not None:
                    command[-1]='package'
            result=self.invoke(base+[image,*command],timeout=300,host_only=True)
            from .reports import java_surefire_report,junit_rows,totals
            if language=='java':
                report=java_surefire_report(reports/'java-target/surefire-reports',result,phase)
            elif language=='python':
                path=reports/'pytest.xml'
                if not path.is_file() or path.is_symlink():raise ValueError('native_test_report_missing')
                report=totals(junit_rows(path.read_text(),'python',phase))
            else:
                path=reports/'unittest.json'
                if not path.is_file() or path.is_symlink():raise ValueError('native_test_report_missing')
                report=json.loads(path.read_text())
            report.update(exit_code=result.returncode,phase=phase,mode=profile.get('mode'))
            if jar_destination is not None and result.returncode == 0:
                archive=reports/'java-target'/packaging[0]
                if archive.is_symlink() or not archive.is_file() or not 100_000 < archive.stat().st_size < 48*1024*1024:
                    raise ValueError('reservation_build_archive_invalid')
                with archive.open('rb') as compiled, jar_destination.open('xb') as target:
                    shutil.copyfileobj(compiled,target)
                    # The image runs as UID 10001 and Docker preserves the staged JAR's mode.
                    os.fchmod(target.fileno(), 0o644)
            return report
        finally:
            from .worker import durable_write
            cleanup={'owner':owner,'containers':[],'network':{'status':'not_created'},
                     'reports':{'path':str(reports.resolve())}}
            # 실패한 생성/응답 유실도 이름으로 재조회한다. 타 소유 label은 지우지 않는다.
            def remove_owned(kind,name):
                row={'name':name,'status':'unresolved'}
                try:
                    inspected=self.invoke([kind,'inspect',name])
                    documents=json.loads(inspected.stdout)
                    if not documents:
                        row['status']='absent';return row
                    document=documents[0]
                    labels=(document['Config']['Labels'] if kind=='container' else document['Labels']) or {}
                    if labels.get('liveprobe.application.owner')!=owner:
                        row['status']='retained_foreign';return row
                    command=['rm','-f',name] if kind=='container' else ['network','rm',name]
                    removed=self.invoke(command)
                    if removed.returncode==0:
                        remaining=self.invoke([kind,'inspect',name])
                        if not json.loads(remaining.stdout):row['status']='removed'
                except (OSError,ValueError,KeyError,IndexError,TypeError):pass
                return row
            for name in [owner,database]:
                if name:cleanup['containers'].append(remove_owned('container',name))
            if network:cleanup['network']=remove_owned('network',network)
            try:
                shutil.rmtree(reports)
                cleanup['reports']['status']='removed'
            except OSError:cleanup['reports']['status']='unresolved'
            durable_write(workspace.parent/'cleanup'/(owner+'.json'),cleanup)

    def build(self,workspace,profile,tree_sha,*,record):
        recipe=workspace/'Dockerfile'
        if recipe.exists():
            text=re.sub(r'\\\r?\n',' ',recipe.read_text())
            if (re.search(r'--(?:network|mount|security|device|privileged)\b',text,re.I) or
                re.search(r'^\s*(?:ADD|COPY)\s+[^\n]*(?:https?://|git@|ssh://)',text,re.I|re.M) or
                re.search(r'^\s*#\s*syntax\s*=',text,re.I|re.M)):
                raise ValueError('unsafe_build_recipe')
        packaging=offline_java_package(profile)
        with TemporaryDirectory(prefix='application-build-',dir=workspace.parent) as scratch:
            context = Path(scratch) / 'context'
            context.mkdir()
            context.chmod(0o755)
            options = {}
            publish = record
            if packaging:
                (context/'target').mkdir()
                (context/'target').chmod(0o755)
                report=self.tests(workspace,profile,'after',[],jar_destination=context/'target'/packaging[0])
                if report['exit_code'] or report['failed'] or report.get('errors') or not report['total']:
                    raise ValueError('reservation_package_test_failed')
                shutil.copyfile(recipe,context/'Dockerfile')
                (context/'Dockerfile').chmod(0o644)
                if profile.get('source_root') in JAVA_APP_ROOTS:
                    options['target'] = 'prepackaged'
            else:
                files = source_files(workspace)
                hashes = source_hashes(files)
                if digest(hashes) != tree_sha:
                    raise ValueError('source_tree_changed')
                stage_source(context, files, executable_paths=source_executable_paths(workspace, files))

                def publish(receipt):
                    Builder.assert_tree(context, hashes)
                    record(receipt)

            return self.build_local(context,profile,tree_sha,tag=workspace.name,network='none',record=publish,
                                    check_runtime=True,**options)

    def build_local(self, context, profile, tree_sha, *, record, tag=None, network='default', recipe=None, target=None,
                    check_runtime=False):
        platform = self._build_platform()
        if network not in ('none', 'default'):
            raise ValueError('invalid_build_network')

        options = []
        if profile['language'] == 'domain' and network == 'none':
            dependencies = self.config.get('samsung_domain_dependency_image')
            if not dependencies:
                raise ValueError('samsung_domain_dependency_image_required')
            manifest_image(dependencies, 'liveprobe/samsung-domain-deps')
            if self.observe_manifest(dependencies) != dependencies:
                raise ValueError('source_manifest_mismatch')
            options += ['--build-arg', f'DOMAIN_DEPENDENCIES={dependencies}']
        if recipe is not None:
            options += ['--file', str(context / recipe)]
        if target is not None:
            options += ['--target', target]

        def receipt(image):
            return {'image': image, 'source_tree_sha256': tree_sha, 'manifest_observed': True, 'platform': platform}

        validate = None
        if check_runtime:
            def validate(private, _inspection):
                verify_runtime_readability(self, private, context, profile)

        image = self._build_local_image(context, profile['image_repository'], tag or context.name, platform, network, options,
                                        record=lambda image: record(receipt(image)), validate=validate)
        return receipt(image)

    def build_tool(self, context, repository):
        """Build an isolated toolchain image with no application source receipt."""
        return self._build_local_image(context, repository, context.name, self._build_platform(), 'none', [], record=None,
                                       validate=lambda _, info: final_manifest(info, repository))

    def _build_platform(self):
        platform = self.config.get('platform', 'linux/arm64')
        if platform not in ('linux/arm64', 'linux/amd64'):
            raise ValueError('platform_not_registered')
        return platform

    def _build_local_image(self, context, repository, tag, platform, network, options, *, record, validate=None):
        def produce(private):
            args = ['build', '--network=' + network, '--pull=false', '--platform', platform, '--tag', private]
            if self.invoke([*args, *options, str(context)], timeout=600, host_only=True).returncode:
                raise ValueError('final_build_failed')

        image, _ = local_image(self, repository, tag, produce, record, validate=validate)
        return image
