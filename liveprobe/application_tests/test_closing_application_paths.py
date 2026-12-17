import copy
from contextlib import contextmanager, nullcontext
import difflib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from liveprobe.application_runner.deploy import Deployer, EvaluationWriteRefused, summarize
from liveprobe.application_runner.executor import Executor
from liveprobe.application_runner.host import DockerHost, ProcessResult
from liveprobe.application_runner.profiles import Registry, digest
from liveprobe.application_runner.provenance import pinned_source, record_receipt, source_hashes, stage_source
from test_core_analysis import SyntheticTransport
from test_core_support import Harness


ROOT = Path(__file__).resolve().parents[2]
ENV_REFERENCE = '${SYNTHETIC_DB_PASSWORD}'
CONFIG = 'src/main/resources/application.properties'
AUTH_FILE = 'src/SecretToken.py'
AUTH_SOURCE = 'token = "synthetic-auth-\\"비밀-value"\nvalue = 1\n'
AUTH_MODEL_SOURCE = 'token = [정제됨]\nvalue = 1\n'


@pytest.fixture
def source_flow(tmp_path, request):
    registry = Registry(ROOT)
    profile = registry.get('catalog')
    image = registry.images['catalog']
    assignment = 'spring.datasource.password=' + getattr(request, 'param', '')
    model_config = f'{assignment}[정제됨]\napp.value=1\n'
    files = {'src/main.py': 'def run():\n    return 1 / 0\n',
             CONFIG: f'{assignment}{ENV_REFERENCE}\napp.value=1\n',
             AUTH_FILE: AUTH_SOURCE,
             'Dockerfile': 'FROM scratch\n'}
    baseline = tmp_path / 'baseline'
    baseline.mkdir()
    proof_dir = tmp_path / 'provenance'
    stage_source(baseline, files)
    record_receipt(proof_dir, profile, image, baseline, source_hashes(files))
    deployment = {'metadata': {'uid': 'test', 'resourceVersion': '1'},
                  'spec': {'template': {'spec': {'containers': [{'name': 'catalog', 'image': image}]}}}}
    container = deployment['spec']['template']['spec']['containers'][0]
    kube = SimpleNamespace(read=lambda *_: deployment, source_pods=lambda *_: [{
        'spec': deployment['spec']['template']['spec'],
        'status': {'containerStatuses': [{'name': 'catalog', 'imageID': image}]},
    }])
    expected_id = pinned_source(proof_dir, profile, image)['id']

    class Provider(SyntheticTransport):
        edit_config = False
        edit_auth = False

        def complete(self, role, *args, **kwargs):
            result = super().complete(role, *args, **kwargs)
            if role == 'patch':
                result.data['source_snapshot_id'] = expected_id
                if self.edit_config or self.edit_auth:
                    prompt = self.calls[-1]['prompt'].split('\nRole: patch\n', 1)[1]
                    context, _ = json.JSONDecoder().raw_decode(prompt)
                    path, expected, before, after = (
                        (CONFIG, model_config, 'app.value=1', 'app.value=2') if self.edit_config else
                        (AUTH_FILE, AUTH_MODEL_SOURCE, 'value = 1', 'value = 2'))
                    excerpts = [entry['excerpt'] for entry in context['entry_points'] + context['source_reads']
                                if entry['path'] == path and 'excerpt' in entry]
                    if not excerpts:
                        result.data['read_files'] = [{'path': path, 'start_line': 1, 'end_line': 3}]
                        return result
                    [original] = excerpts
                    assert original == expected
                    updated = original.replace(before, after)
                    result.data['diff'] += ''.join(difflib.unified_diff(
                        original.splitlines(keepends=True), updated.splitlines(keepends=True),
                        fromfile='a/' + path, tofile='b/' + path))
                    result.data['code_refs'].append(path)
            return result

    class Transport:
        def observe_manifest(self, expected):
            assert expected == image
            return image

        def tests(self, workspace, profile, phase, added):
            failed = phase == 'before'
            expected = files[CONFIG]
            if provider.edit_config and not failed:
                expected = expected.replace('app.value=1', 'app.value=2')
            assert (workspace / CONFIG).read_text() == expected
            expected_auth = AUTH_SOURCE.replace('value = 1', 'value = 2') if provider.edit_auth and not failed else AUTH_SOURCE
            assert (workspace / AUTH_FILE).read_text() == expected_auth
            return {'exit_code': int(failed), 'total': 1, 'failed': int(failed),
                    'executed_tests': [{'id': added[0], 'file': 'tests/test_main.py', 'phase': phase,
                                        'status': 'failed' if failed else 'passed'}]}

        def build(self, workspace, profile, tree, *, record):
            expected = files[CONFIG]
            if provider.edit_config:
                expected = expected.replace('app.value=1', 'app.value=2')
            assert (workspace / CONFIG).read_text() == expected
            expected_auth = AUTH_SOURCE.replace('value = 1', 'value = 2') if provider.edit_auth else AUTH_SOURCE
            assert (workspace / AUTH_FILE).read_text() == expected_auth
            receipt = {'image': profile['image_repository'] + '@sha256:' + 'a' * 64,
                       'source_tree_sha256': tree, 'manifest_observed': True}
            record(receipt)
            return receipt

    provider = Provider()
    harness = Harness(provider, catalog_file=str(ROOT / 'deploy/samsung/system-catalog.json'),
                      profiles_file=str(ROOT / 'deploy/samsung/application-profiles.json'))
    executor = Executor(registry, kube, Transport(), tmp_path / 'runner', {'provenance_dir': proof_dir})

    def start(deployment_image):
        container['image'] = deployment_image
        iid = harness.create('catalog')
        collected = harness.collect()
        collected['target'] = summarize(deployment, 'dev', 'catalog', registry)
        for row in collected['logs'] + collected['evidence']:
            row['service'] = 'catalog'
        collected['evidence'][0]['text'] += "\nCould not resolve placeholder 'spring.datasource.password'"
        assert harness.report(harness.claim(['collect']), collected).json()['state'] == 'source_pinning'
        job = harness.claim(['source'])
        return iid, job, executor.execute(job)

    try:
        yield SimpleNamespace(harness=harness, provider=provider, executor=executor, start=start,
                              image=image, expected_id=expected_id, config=files[CONFIG], model_config=model_config)
    finally:
        harness.close()


def test_source_report_redacts_model_and_storage_but_build_uses_verified_original(source_flow):
    flow = source_flow
    iid, job, result = flow.start(flow.image)
    assert ENV_REFERENCE in result['source_snapshot']['files'][CONFIG]
    assert flow.harness.report(job, result).json()['state'] == 'analysis_queued'
    assert flow.harness.app.state.worker.run_once()
    detail = flow.harness.detail(iid)
    assert detail['state'] == 'test_build_queued', detail
    snapshot = detail['data']['source_snapshot']
    assert snapshot['id'] == flow.expected_id
    assert snapshot['files'][CONFIG] == 'spring.datasource.password=[정제됨]\napp.value=1\n'
    assert ENV_REFERENCE.encode() not in (flow.harness.path / 'only-tests.db').read_bytes()
    assert flow.provider.calls
    assert all(ENV_REFERENCE not in call['prompt'] for call in flow.provider.calls)
    assert any('spring.datasource.password=' in call['prompt'] for call in flow.provider.calls)

    build = flow.harness.claim(['test_build'])
    assert build['payload']['source_snapshot'] == {'id': flow.expected_id}
    local = flow.executor.state_root / 'snapshots' / (flow.expected_id + '.json')
    original = json.loads(local.read_text())
    changed = copy.deepcopy(original)
    changed['files'][CONFIG] += 'app.value=1\n'
    changed['file_sha256'] = source_hashes(changed['files'])
    local.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match='source_snapshot_not_observed'):
        flow.executor.execute(build)
    local.write_text(json.dumps(original))
    built = flow.executor.execute(build)
    assert built['ok'] and built['artifact']['source_snapshot_id'] == flow.expected_id
    assert flow.harness.report(build, built).json()['state'] == 'dev_targets_collecting'


def test_source_report_builds_patch_next_to_credential_in_auth_source(source_flow):
    flow = source_flow
    flow.provider.edit_auth = True
    iid, job, result = flow.start(flow.image)
    assert result['source_snapshot']['files'][AUTH_FILE] == AUTH_SOURCE
    assert flow.harness.report(job, result).json()['state'] == 'analysis_queued'
    assert flow.harness.app.state.worker.run_once()
    snapshot = flow.harness.detail(iid)['data']['source_snapshot']
    assert snapshot['files'][AUTH_FILE] == AUTH_MODEL_SOURCE
    assert snapshot['file_sha256'][AUTH_FILE] == digest(AUTH_SOURCE.encode())
    for fragment in ('synthetic-auth-', '비밀-value'):
        assert all(fragment not in call['prompt'] for call in flow.provider.calls)
        assert fragment.encode() not in (flow.harness.path / 'only-tests.db').read_bytes()

    build = flow.harness.claim(['test_build'])
    assert ' token = [정제됨]\n-value = 1\n+value = 2\n' in build['payload']['patch']['diff']
    built = flow.executor.execute(build)
    assert built['ok'] and built['artifact']['source_snapshot_id'] == flow.expected_id
    profile = flow.executor.registry.get('catalog')
    final = pinned_source(flow.executor.config['provenance_dir'], profile, built['artifact']['image'])
    assert final['files'][AUTH_FILE] == AUTH_SOURCE.replace('value = 1', 'value = 2')
    assert flow.harness.report(build, built).json()['state'] == 'dev_targets_collecting'


@pytest.mark.parametrize('source_flow', ['', '\n'], indirect=True, ids=['same-line', 'next-line'])
def test_source_report_builds_patch_next_to_redacted_environment_reference(source_flow):
    flow = source_flow
    flow.provider.edit_config = True
    iid, job, result = flow.start(flow.image)
    assert flow.harness.report(job, result).json()['state'] == 'analysis_queued'
    assert flow.harness.app.state.worker.run_once()
    assert flow.harness.detail(iid)['state'] == 'test_build_queued'

    build = flow.harness.claim(['test_build'])
    diff = build['payload']['patch']['diff']
    context = ''.join(' ' + line for line in flow.model_config.splitlines(keepends=True)[:-1])
    assert context + '-app.value=1\n+app.value=2\n' in diff
    assert ENV_REFERENCE not in diff
    built = flow.executor.execute(build)
    assert built['ok'] and built['artifact']['source_snapshot_id'] == flow.expected_id
    profile = flow.executor.registry.get('catalog')
    final = pinned_source(flow.executor.config['provenance_dir'], profile, built['artifact']['image'])
    assert final['files'][CONFIG] == flow.config.replace('app.value=1', 'app.value=2')
    assert flow.harness.report(build, built).json()['state'] == 'dev_targets_collecting'


@pytest.mark.parametrize('tamper', ['file', 'snapshot-id'])
def test_source_report_checks_the_original_hashes(source_flow, tamper):
    flow = source_flow
    iid, job, result = flow.start(flow.image)
    snapshot = result['source_snapshot']
    if tamper == 'file':
        snapshot['files'][CONFIG] += 'app.value=1\n'
        snapshot['id'] = digest({k: v for k, v in snapshot.items() if k != 'id'})
    else:
        snapshot['files'][CONFIG] = 'app.value=1\n'
        snapshot['file_sha256'] = source_hashes(snapshot['files'])
        snapshot['id'] = 'f' * 64
    assert flow.harness.report(job, result).json()['state'] == 'handoff'
    assert flow.harness.detail(iid)['error']['code'] == 'source_integrity_invalid'


@pytest.mark.parametrize('paths', [['src/main.py'], ['missing.py']])
def test_source_report_validates_executable_paths_as_snapshot_metadata(source_flow, paths):
    iid, job, result = source_flow.start(source_flow.image)
    snapshot = result['source_snapshot']
    snapshot['executable_paths'] = paths
    snapshot['id'] = digest({key: value for key, value in snapshot.items() if key != 'id'})
    response = source_flow.harness.report(job, result).json()
    if paths == ['src/main.py']:
        assert response['state'] == 'analysis_queued'
        stored = source_flow.harness.detail(iid)['data']['source_snapshot']
        assert stored['id'] == snapshot['id']
        assert stored['executable_paths'] == paths
    else:
        assert response['state'] == 'handoff'
        assert source_flow.harness.detail(iid)['error']['code'] == 'source_integrity_invalid'


@pytest.mark.parametrize('mismatch', [None, 'repository', 'digest'])
def test_source_report_checks_manifest_identity_across_notation(source_flow, mismatch):
    flow = source_flow
    iid, job, result = flow.start('docker.io/' + flow.image)
    snapshot = result['source_snapshot']
    assert snapshot['base_image'] == flow.image
    if mismatch == 'repository':
        snapshot['base_image'] = 'other.example/' + flow.image
    elif mismatch == 'digest':
        snapshot['base_image'] = flow.image.rsplit(':', 1)[0] + ':' + 'f' * 64
    snapshot['id'] = digest({k: v for k, v in snapshot.items() if k != 'id'})
    receipt = flow.harness.report(job, result).json()
    if mismatch:
        assert receipt['state'] == 'handoff'
        assert flow.harness.detail(iid)['error']['code'] == 'source_image_mismatch'
    else:
        assert receipt['state'] == 'analysis_queued'
        assert flow.harness.app.state.worker.run_once()
        assert any('"base_image_matches_observed_deployment": true' in call['prompt'] for call in flow.provider.calls)


def test_deploy_validates_notation_and_cas_uses_literal_observed_image(tmp_path):
    registry = Registry(ROOT)
    old = registry.images['order']
    observed = 'docker.io/' + old
    new = 'liveprobe/order@sha256:' + 'a' * 64
    doc = {'metadata': {'uid': 'order', 'resourceVersion': '1', 'annotations': {}},
           'spec': {'template': {'spec': {'containers': [{'name': 'order', 'image': observed}]}}}}
    container = doc['spec']['template']['spec']['containers'][0]
    patches = []

    def patch(env, service, ops):
        patches.append(ops)
        for op in ops:
            if op['path'].startswith('/metadata/annotations/') and op['op'] == 'add':
                doc['metadata']['annotations'][op['path'].split('/')[-1].replace('~1', '/')] = op['value']
            if op['path'].endswith('/image'):
                if op['op'] == 'test':
                    assert op['value'] == observed == container['image']
                else:
                    container['image'] = op['value']

    target = summarize(doc, 'dev', 'order', registry)
    payload = {'stage': 'dev', 'authorization_kind': 'auto_dev', 'release_id': 'release',
               'attempt_id': 'attempt', 'idempotency_key': 'deploy', 'artifact': {'image': new},
               'targets': [{**target, 'previous_image': observed}]}
    deployer = Deployer(registry, SimpleNamespace(read=lambda *_: copy.deepcopy(doc), patch=patch), tmp_path)
    deployer.validate(payload, 1)
    payload['targets'][0]['previous_image'] = 'other.example/' + old
    with pytest.raises(ValueError, match='image_repository_mismatch'):
        deployer.validate(payload, 1)
    payload['targets'][0]['previous_image'] = new
    assert deployer.deploy({**payload, 'idempotency_key': 'different-digest'}, 1)['error'] == 'cas_conflict'
    assert not patches
    payload['targets'][0]['previous_image'] = observed
    assert deployer.deploy(payload, 1)['ok']
    assert len(patches) == 2


@pytest.mark.parametrize('service', ['order', 'inventory', 'lp-eval-order-pulse', 'lp-eval-order-inventory',
                                    'lp-eval-inventory-pulse'])
def test_java_build_packages_with_offline_tests_and_passes_only_verified_jar_to_runtime(service, tmp_path):
    check_java_build(service, tmp_path)


@pytest.mark.parametrize('permit', ['refused', 'granted'])
def test_evaluation_private_build_uses_job_lease_until_tag_publication(tmp_path, permit):
    check_java_build('order', tmp_path, permit=permit)


def check_java_build(service, tmp_path, *, permit=None):
    profile = Registry(ROOT).get(service)
    workspace = tmp_path / 'candidate'
    workspace.mkdir()
    recipe = (ROOT / profile['source_root'] / 'Dockerfile').read_text()
    (workspace / 'Dockerfile').write_text(recipe)
    cache = tmp_path / 'cache'
    cache.mkdir()
    image = profile['image_repository'] + '@sha256:' + 'a' * 64
    jar = b'verified' * 20_000
    phases = []
    inspected = []
    tags = []
    authorizations = []
    receipts = []
    lease_checks = []

    def run(argv, **kwargs):
        args = argv[1:]
        if args[0] == 'run' and '--entrypoint' in args:
            assert '--network=none' in args and '--pull=never' in args
            assert '--user' not in args and args[-1] == '/app/app.jar'
            phases.append('probe')
        elif args[0] == 'run':
            assert '--network=none' in args and '--pull=never' in args and '-o' in args and args[-1] == 'package'
            assert f'type=bind,src={cache.resolve()},dst=/reservation-deps,readonly' in args
            output = Path(next(arg for arg in args if arg.endswith(',dst=/workspace/target')).split(',')[1][4:])
            (output / 'app.jar').write_bytes(jar)
            reports = output / 'surefire-reports'
            reports.mkdir()
            (reports / 'TEST-example.RegressionTest.xml').write_text(
                '<testsuite><testcase classname="example.RegressionTest" name="fault"/></testsuite>')
            phases.append('package')
        elif args[0] == 'build':
            context = Path(args[-1])
            assert '--network=none' in args
            assert args[args.index('--target') + 1] == 'prepackaged'
            assert 'FROM runtime-base AS prepackaged\nCOPY target/app.jar /app/app.jar' in recipe
            assert {path.relative_to(context).as_posix() for path in context.rglob('*') if path.is_file()} == {
                'Dockerfile', 'target/app.jar'}
            assert (context / 'target/app.jar').read_bytes() == jar
            phases.append('build')
        elif args[:2] == ['image', 'inspect']:
            inspected.append(args[2])
            return ProcessResult(0, json.dumps([{'RepoDigests': [image], 'Id': 'image-id'}]), '')
        elif args[:2] == ['image', 'tag']:
            tags.append(args[-1])
            assert kwargs['timeout'] == (9 if permit else 60)
            if permit:
                assert len(authorizations) == len(tags)
        return ProcessResult(0, '[]', '')

    host = DockerHost({'test_images': {'java': 'fixture/maven@sha256:' + 'b' * 64},
                       'java_maven_cache': str(cache)}, run)

    def lease():
        lease_checks.append('lease')
        return 60

    def ordinary_guard():
        assert permit is None
        lease_checks.append('ordinary')
        return 60

    @contextmanager
    def dispatch():
        assert len(receipts) == 1
        if permit == 'refused':
            raise EvaluationWriteRefused('evaluation_write_refused')

        def check():
            authorizations.append('checked')
            return 9

        yield check

    host.guard = lease
    host.write_guard = ordinary_guard
    if permit:
        host.evaluation_dispatch = dispatch
    if permit == 'refused':
        with pytest.raises(EvaluationWriteRefused, match='evaluation_write_refused'):
            host.build(workspace, profile, 'c' * 64, record=receipts.append)
        assert tags == []
    else:
        receipt = host.build(workspace, profile, 'c' * 64, record=receipts.append)
        assert receipts == [receipt] and receipt['image'] == image
        assert tags == [profile['image_repository'] + ':liveprobe-proof-' + 'a' * 64,
                        profile['image_repository'] + ':' + workspace.name]
        assert authorizations == (['checked', 'checked'] if permit else [])
    assert phases == ['package', 'build', 'probe']
    assert len(inspected) == 2 and inspected[-1] == image
    assert len(receipts) == 1 and receipts[0]['image'] == image
    if permit:
        assert lease_checks == ['lease'] * (10 + len(tags))
    else:
        assert lease_checks == ['ordinary', 'lease'] * 7


@pytest.mark.parametrize('service', ['order', 'inventory'])
def test_p18_java_entry_point_stages_and_hashes_read_only_runtime_recipe(service, monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location('p18_build_targets', ROOT / 'scripts/p18-build-targets.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    image = f'liveprobe/{service}@sha256:' + 'a' * 64
    jar = b'verified jar'
    recipe_name = 'Dockerfile.campaign-runtime'

    def invoke(args, **kwargs):
        if args[0] == 'run' and args[-1] == 'package':
            context = Path(next(arg for arg in args if ':/src' in arg).split(':/src')[0])
            # Delay asserting the mount until the build checks that the recipe exists.
            assert args[-2] == '-o'
            (context / 'target').mkdir(exist_ok=True)
            (context / 'target/app.jar').write_bytes(jar)
            maven_mounts.extend(args)
        elif args[0] == 'build':
            flag = '-f' if '-f' in args else '--file'
            recipe = Path(args[args.index(flag) + 1])
            assert recipe.is_file() and recipe.name == recipe_name
            assert f'{recipe.parent}:/src:ro' in maven_mounts
        elif args[:2] == ['image', 'inspect']:
            return ProcessResult(0, json.dumps([{'Id': 'sha256:' + 'b' * 64, 'RepoDigests': [image],
                                                 'Config': {'Env': []}}]), '')
        elif args[0] == 'run' and args[-1] == '/app/app.jar':
            return ProcessResult(0, digest(jar) + '  /app/app.jar\n', '')
        return ProcessResult(0, '', '')

    maven_mounts = []
    monkeypatch.setattr(module, 'local_build_host', lambda: nullcontext(SimpleNamespace(invoke=invoke)))
    proof_dir = tmp_path / 'proofs'
    assert module.verify_build(service, 'fixture', tmp_path, proof_dir)['image'] == image
    profile = Registry(ROOT).get(service)
    snapshot = pinned_source(proof_dir, profile, image)
    recipe = ROOT / profile['source_root'] / recipe_name
    assert snapshot['file_sha256'][recipe_name] == digest(recipe.read_bytes())
    from liveprobe.application_runner.build import Builder

    content = snapshot['files'][recipe_name].splitlines(keepends=True)
    diff = ''.join(difflib.unified_diff(content, [*content, '# edited\n'],
                                        fromfile='a/' + recipe_name, tofile='b/' + recipe_name))
    with pytest.raises(ValueError, match='build_recipe_patch_forbidden'):
        Builder(tmp_path / 'workspaces', None).run(snapshot, {
            'source_snapshot_id': snapshot['id'], 'diff': diff, 'diff_sha256': digest(diff.encode()),
        }, profile)


@pytest.mark.parametrize('case', ['payment-12', 'order-11'])
def test_native_release_build_records_baseline_and_cleans_baseline_and_tool_tags(case, monkeypatch, tmp_path):
    from evaluation import application_release_trial as release, order_native

    java = case.startswith('order-')
    profile = release.OTHER_PROFILES.get(case, release.PROFILE)
    workspace = tmp_path / 'trial'
    fixture = tmp_path / 'generated' / 'fixture'
    fixture.mkdir(parents=True)
    source = release.ORDER_SOURCE if java else 'app.py'
    test_source = release.ORDER_TEST if java else 'tests/test_contract.py'
    for name in (source, test_source, 'Dockerfile'):
        path = fixture / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('FROM scratch\n' if name == 'Dockerfile' else '// fixture\n')
    trace = {'path': source, 'line': 1, 'function': 'run', 'exception': 'SyntheticError', 'key': 'foo',
             'message': 'synthetic failure'}
    closed = []
    trial = SimpleNamespace(fixture=fixture, java_home=tmp_path, close_process=lambda: None,
                            close=lambda: closed.append(True), traces=[trace], trace_observation=trace,
                            trace_observed_at='2030-03-17T17:46:40Z')
    monkeypatch.setitem(release.RELEASE_TRIALS, case, lambda: trial)
    monkeypatch.setattr(release, 'prepare_trial', lambda _: {'case': case, 'initial_error_log': 'failed',
                                                           'fault_before': {}})
    monkeypatch.setattr(release, 'remote_replay', lambda *_args, **_kwargs: {'queued_patch': None})
    monkeypatch.setattr(release, 'order_release_failed', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(order_native.subprocess, 'run', lambda *_args, **_kwargs: None)

    images = {profile['image_repository']: profile['image_repository'] + '@sha256:' + 'a' * 64,
              order_native.MAVEN_CACHE_REPOSITORY: order_native.MAVEN_CACHE_REPOSITORY + '@sha256:' + 'b' * 64}
    built = []
    aliases = {}
    published = []
    baseline_proof = workspace / 'provenance' / (profile['service'] + '-' + 'a' * 64 + '.json')

    def run(argv, **kwargs):
        args = argv[5:]
        if args[0] == 'run' and '--read-only' in args:
            assert '--network=none' in args and '--pull=never' in args and '--user' not in args
            assert ('/app/app.jar' if java else '/app/app.py') in args
        elif args[0] == 'run':
            cache_mount = next(arg for arg in args if arg.endswith(',dst=/out'))
            (Path(cache_mount.split(',')[1][4:]) / 'repository/org/springframework/boot').mkdir(parents=True)
        elif args[:2] == ['rm', '-f']:
            assert args[-1].startswith('liveprobe-readability-')
        elif args[0] == 'build':
            assert '--network=none' in args
            tag = args[args.index('--tag') + 1]
            repo = tag.split(':', 1)[0]
            aliases[tag] = repo
            built.append(repo)
            assert ('--build-context' in args) == (java and repo == profile['image_repository'])
        elif args[:2] == ['image', 'inspect']:
            image = args[-1]
            if image == 'eclipse-temurin:21-jre':
                digest_ref = 'eclipse-temurin@sha256:' + 'e' * 64
            else:
                repo = aliases[image] if image in aliases else image.split('@')[0]
                digest_ref = images[repo]
            return ProcessResult(0, json.dumps([{'Id': digest_ref, 'RepoDigests': [digest_ref]}]), '')
        elif args[:2] == ['image', 'tag']:
            repo = args[-1].split(':', 1)[0]
            if repo == profile['image_repository']:
                assert baseline_proof.is_file()
            aliases[args[-1]] = repo
            published.append(args[-1])
        elif args[:2] == ['image', 'rm']:
            del aliases[args[-1]]
        else:
            pytest.fail(f'unexpected Docker command: {args}')
        return ProcessResult(0, '', '')

    host = release.FixtureHost(workspace)
    host.run = run
    monkeypatch.setattr(release, 'FixtureHost', lambda _: host)
    samples = [{'ready': 200, 'business': 500}] * 2
    monkeypatch.setattr(host, 'verify', lambda *_: {'runtime_faults': [], 'samples' if java else 'paid': samples})
    result = release.run(workspace, case=case)
    assert built == ([order_native.MAVEN_CACHE_REPOSITORY] if java else []) + [profile['image_repository']]
    assert result['baseline_image'] == images[profile['image_repository']]
    assert result['image_cleanup'] == dict.fromkeys(published, True)
    assert not aliases and closed == [True]
    assert len(list(baseline_proof.parent.glob('*.json'))) == 1
    if java:
        assert host.config['test_images']['java'] == images[order_native.MAVEN_CACHE_REPOSITORY]
