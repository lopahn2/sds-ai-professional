"""Application receipt provisioning with local fakes and real repository profiles."""
import io
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
from pathlib import Path
import shutil
import stat
import subprocess
import tarfile
from threading import Event
from types import SimpleNamespace

import pytest

from liveprobe.app.application.catalog import Catalog
from liveprobe.application_runner.deploy import summarize
from liveprobe.application_runner.executor import Executor
from liveprobe.application_runner.host import DockerHost, ProcessResult
from liveprobe.application_runner.profiles import Registry, digest
from liveprobe.application_runner.provenance import (pinned_source, receipt_path, record_receipt, source_hashes,
                                                      stage_source)
from liveprobe.application_runner.provision_proofs import (build_registered, export_registered, local_build_host, main,
                                                          provision, repository_source)
from liveprobe.application_runner.source import source_files


ROOT = Path(__file__).resolve().parents[2]


class Host:
    def __init__(self):
        self.builds = []
        self.images = set()

    def build_local(self, workspace, profile, tree, *, recipe, tag, record):
        assert (workspace / recipe).is_file()
        assert digest(source_hashes(source_files(workspace))) == tree
        self.builds.append((profile['service'], recipe))
        image = profile['image_repository'] + '@sha256:' + tree
        self.images.add(image)
        receipt = {'image': image, 'manifest_observed': True, 'source_tree_sha256': tree}
        record(receipt)
        return receipt

    def observe_manifest(self, image):
        if image not in self.images:
            raise ValueError('source_manifest_not_local')
        return image


@pytest.fixture
def registry():
    return Registry(ROOT)


def rebuilt_digest(registry, service):
    profile = registry.get(service)
    return 'sha256:' + digest(source_hashes(repository_source(registry, profile)))


def by_service(results):
    return {row['service']: row for row in results}


def test_api_and_runner_agree_on_dev_only_fixture_profiles(registry):
    directory = ROOT / 'deploy/samsung'
    api = Catalog(SimpleNamespace(catalog_file=directory / 'system-catalog.json',
                                  profiles_file=directory / 'application-profiles.json', testing=False))
    assert api.configured
    assert registry.profiles == api.profiles
    assert api.sha256 == registry.catalog_sha256
    for service in ('shop-stock', 'shop-order', 'lp-eval-reservation', 'lp-cpu',
                    'lp-process', 'lp-eval-pool', 'lp-eval-inventory-pulse', 'lp-eval-order-pulse', 'lp-eval-order-inventory', 'member'):
        assert service in api.dev_only
        assert service not in registry.catalog['service_to_system']
        assert registry.target({'service': service, 'environment': 'dev'})
        with pytest.raises(ValueError, match='target_group_mismatch'):
            registry.target({'service': service, 'environment': 'prd'})


def test_evaluation_profiles_are_checked_against_registration(tmp_path):
    directory = tmp_path / 'deploy/samsung'
    shutil.copytree(ROOT / 'deploy/samsung', directory)
    path = directory / 'application-profiles.json'
    document = json.loads(path.read_bytes())
    document['evaluation_profiles'].pop()
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match='evaluation_profile_catalog_mismatch'):
        Registry(tmp_path)


def test_provision_matches_reports_redeploy_and_reuses_proofs(registry, tmp_path):
    host = Host()
    directory = tmp_path / 'provenance'
    running = {'shop-stock': rebuilt_digest(registry, 'shop-stock'), 'shop-order': 'sha256:' + '0' * 64}
    rows = by_service(provision(registry, host, directory, 'dev', running))
    matched, changed = rows['shop-stock'], rows['shop-order']
    assert matched['status'] == 'matched'
    assert matched['rebuilt_image'] == matched['running_image']
    assert changed['status'] == 'redeploy_needed'
    assert changed['rebuilt_image'] != changed['running_image']
    assert rows['payment']['status'] == 'not_running'
    assert host.builds == [('shop-stock', 'Dockerfile.build'), ('shop-order', 'Dockerfile.build')]
    changed_path = Path(changed['proof_file'])
    before = changed_path.stat().st_ino, changed_path.read_bytes()
    assert not receipt_path(directory, registry.get('shop-order'), changed['running_image']).exists()

    second = by_service(provision(registry, host, directory, 'dev', running))
    assert second['shop-stock']['status'] == 'existing_receipt'
    assert second['shop-order'] == changed
    assert host.builds == [('shop-stock', 'Dockerfile.build'), ('shop-order', 'Dockerfile.build')]
    assert (changed_path.stat().st_ino, changed_path.read_bytes()) == before


def test_dry_run_makes_no_host_calls_or_writes(registry, tmp_path, capsys):
    directory = tmp_path / 'new'
    inputs = tmp_path / 'running.json'
    inputs.write_text(json.dumps({'shop-stock': rebuilt_digest(registry, 'shop-stock')}))
    assert main(['--repo-root', str(ROOT), '--running-images', str(inputs),
                 '--provenance-dir', str(directory), '--dry-run']) == 0
    document = json.loads(capsys.readouterr().out)
    assert document['dry_run'] is True
    assert by_service(document['results'])['shop-stock']['status'] == 'would_build'
    assert not directory.exists()


def test_never_replaces_a_receipt_for_a_different_tree(registry, tmp_path):
    directory = tmp_path / 'provenance'
    profile = registry.get('shop-stock')
    image = profile['image_repository'] + '@' + rebuilt_digest(registry, 'shop-stock')
    original = tmp_path / 'original'
    original.mkdir()
    files = {'Dockerfile': 'FROM scratch\n'}
    stage_source(original, files)
    path, _ = record_receipt(directory, profile, image, original, source_hashes(files))
    before = path.read_bytes()
    results = provision(registry, Host(), directory, 'dev', {'shop-stock': 'sha256:' + '0' * 64})
    assert by_service(results)['shop-stock']['error'] == 'existing_proof_mismatch'
    assert path.read_bytes() == before


def test_provisioned_receipts_pin_all_registered_sources(registry, tmp_path):
    host = Host()
    directory = tmp_path / 'provenance'
    running = {service: rebuilt_digest(registry, service) for service in registry.profiles}
    results = by_service(provision(registry, host, directory, 'dev', running))
    assert set(results) == set(registry.profiles)
    assert {row['status'] for row in results.values()} == {'matched', 'existing_receipt'}
    assert sum(service in ('trade-member', 'delivery-member', 'business-api')
               for service, _ in host.builds) == 1
    for service, row in results.items():
        profile = registry.get(service)
        path = Path(row['proof_file'])
        proof = json.loads(path.read_bytes())
        image = row['running_image']
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert proof['source_root'].startswith(str(directory))
        assert proof['provenance_kind'] == 'local_build_receipt'
        assert proof['image'] == image
        deployment = {
            'metadata': {'uid': 'deployment', 'resourceVersion': '1'},
            'spec': {'template': {'spec': {'containers': [
                {'name': profile.get('container', service), 'image': image},
            ]}}},
        }
        def source_pods(environment, current):
            spec = current['spec']['template']['spec']
            container, = spec['containers']
            return [{'spec': spec, 'status': {'containerStatuses': [
                {'name': container['name'], 'imageID': container['image']},
            ]}}]

        kube = SimpleNamespace(read=lambda environment, service: deployment, source_pods=source_pods)
        executor = Executor(registry, kube, host, tmp_path / 'state', {'provenance_dir': directory})
        target = summarize(deployment, 'dev', service, registry)
        payload = {'target': target, 'profile_id': profile['id']}
        snapshot = executor.source(payload)['source_snapshot']
        assert snapshot['provenance_verified'] is True
        assert snapshot['base_image'] == image
        assert snapshot['file_sha256'] == proof['file_sha256']
        assert snapshot['files'] == repository_source(registry, profile)
    image = results['shop-stock']['running_image']
    host.images.remove(image)
    deployment['spec']['template']['spec']['containers'] = [{'name': 'stock', 'image': image}]
    payload = {'target': summarize(deployment, 'dev', 'shop-stock', registry),
               'profile_id': registry.get('shop-stock')['id']}
    with pytest.raises(ValueError, match='source_manifest_not_local'):
        executor.source(payload)


def test_inventory_build_retains_operator_auth_and_verifies_equivalent_snapshots(registry, tmp_path):
    profile = registry.get('inventory')
    name = 'src/main/java/io/liveprobe/target/inventory/OperatorAuth.java'
    original = (ROOT / profile['source_root'] / name).read_bytes()

    class InventoryHost(Host):
        def build_local(self, workspace, profile, tree, **kwargs):
            assert (workspace / name).read_bytes() == original
            return super().build_local(workspace, profile, tree, **kwargs)

    image, _ = build_registered(registry, InventoryHost(), tmp_path, profile)
    for service in ('inventory', 'lp-eval-inventory-pulse'):
        source = pinned_source(tmp_path, registry.get(service), image)
        assert source['provenance_verified']
        assert source['files'][name].encode() == original
        assert source['file_sha256'][name] == digest(original)


def test_registered_build_carries_repository_exec_bits_to_private_equivalent_proofs(registry, tmp_path):
    profile = registry.get('business-api')
    origin = tmp_path / profile['source_root']
    package = origin / 'src/samsung_domain'
    package.mkdir(parents=True)
    (origin / 'Dockerfile').write_text('FROM scratch\n')
    script = package / 'main.py'
    script.write_text('#!/usr/bin/env python\n')
    script.chmod(0o710)
    source = SimpleNamespace(root=tmp_path, profiles=registry.profiles)

    class ModeHost(Host):
        def build_local(self, workspace, profile, tree, **kwargs):
            assert stat.S_IMODE(workspace.stat().st_mode) == 0o755
            assert stat.S_IMODE((workspace / 'Dockerfile').stat().st_mode) == 0o644
            assert stat.S_IMODE((workspace / script.relative_to(origin)).stat().st_mode) == 0o755
            return super().build_local(workspace, profile, tree, **kwargs)

    directory = tmp_path / 'provenance'
    image, _ = build_registered(source, ModeHost(), directory, profile)
    for service in ('business-api', 'trade-member', 'delivery-member'):
        registered = registry.get(service)
        saved = json.loads(receipt_path(directory, registered, image).read_bytes())
        retained = Path(saved['source_root'])
        assert stat.S_IMODE((retained / script.relative_to(origin)).stat().st_mode) == 0o600
        assert pinned_source(directory, registered, image)['executable_paths'] == ['src/samsung_domain/main.py']


def test_compound_build_emits_receipts_for_both_deployable_roles(tmp_path, monkeypatch):
    from evaluation.compound import infra
    from liveprobe.application_runner import provision_proofs

    host = Host()
    monkeypatch.setattr(provision_proofs, 'local_build_host', lambda config: nullcontext(host))
    monkeypatch.setattr(infra, 'ROLE_IMAGES', {})
    images = infra.build_registered_images(tmp_path)
    assert set(images) == {'shop-stock', 'shop-order'}
    assert host.builds == [('shop-stock', 'Dockerfile.build'), ('shop-order', 'Dockerfile.build')]
    for service, image in images.items():
        path = tmp_path / (service + '-' + image.rsplit(':', 1)[1] + '.json')
        assert json.loads(path.read_bytes())['image'] == image
        assert infra.ROLE_IMAGES[service.removeprefix('shop-')] == image


def test_overlapping_oci_exports_publish_two_platforms_only_after_receipts(registry, tmp_path, monkeypatch):
    from liveprobe.application_runner import image_build, provision_proofs

    archive = tmp_path / 'inventory.oci.tar'
    directory = tmp_path / 'provenance'
    profile = registry.get('inventory')
    manifests = {}
    builders = set()
    private_outputs = set()
    socket = 'unix:///tmp/buildx-test.sock'
    first_exported = Event()
    second_published = Event()
    source = {'Dockerfile': 'FROM scratch\n', 'version.txt': 'first'}
    monkeypatch.setattr(provision_proofs, 'repository_source', lambda *_: dict(source))

    def invoke(argv, *, timeout):
        if argv[:2] == ['buildx', 'create']:
            assert argv[2] == '--name' and argv[4:] == ['--driver', 'docker-container', socket]
            builders.add(argv[3])
            return ProcessResult(0, '', '')
        if argv[:2] == ['buildx', 'rm']:
            builders.remove(argv[2])
            return ProcessResult(0, '', '')
        assert argv[:3] == ['buildx', 'build', '--builder'] and argv[3] in builders
        assert argv[4:6] == ['--platform', 'linux/amd64,linux/arm64']
        private = Path(argv[argv.index('--output') + 1].split('dest=')[1])
        assert private != archive and not archive.exists()
        private_outputs.add(private)
        version = (Path(argv[-1]) / 'version.txt').read_text()
        with tarfile.open(private, 'w') as tar:
            def add(name, raw):
                info = tarfile.TarInfo(name)
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))

            def blob(document):
                raw = json.dumps(document).encode()
                sha = digest(raw)
                add('blobs/sha256/' + sha, raw)
                manifests.setdefault(version, set()).add('sha256:' + sha)
                return {'digest': 'sha256:' + sha}

            descriptors = []
            for arch in ('amd64', 'arm64'):
                item = blob({'config': {'version': version, 'architecture': arch}, 'layers': []})
                descriptors.append({**item, 'platform': {'os': 'linux', 'architecture': arch}})
            index = blob({'manifests': descriptors})
            add('index.json', json.dumps({'manifests': [index]}).encode())
        if version == 'first':
            first_exported.set()
            assert second_published.wait(10)
        return ProcessResult(0, '', '')

    replace = image_build.os.replace

    def publish(private, destination):
        if destination == archive:
            for sha in image_build.oci_manifests(private):
                image = profile['image_repository'] + '@' + sha
                assert receipt_path(directory, profile, image).is_file()
                assert receipt_path(directory, registry.get('lp-eval-inventory-pulse'), image).is_file()
        replace(private, destination)

    monkeypatch.setattr(image_build.os, 'replace', publish)
    host = SimpleNamespace(invoke=invoke, config={'docker_host': socket})
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(export_registered, registry, host, directory, profile, archive, 'multiarch')
        assert first_exported.wait(10)
        source['version.txt'] = 'second'
        second = pool.submit(export_registered, registry, host, directory, profile, archive, 'multiarch')
        try:
            second_rows = second.result(timeout=10)
            assert set(image_build.oci_manifests(archive)) == manifests['second']
        finally:
            second_published.set()
        first_rows = first.result(timeout=10)

    assert set(image_build.oci_manifests(archive)) == manifests['first']
    assert len(private_outputs) == 2 and not any(path.exists() for path in private_outputs)
    assert not builders
    for version, rows in [('first', first_rows), ('second', second_rows)]:
        assert {row['rebuilt_image'].split('@')[1] for row in rows} == manifests[version]
        assert len(rows) == 3
        for row in rows:
            proof = json.loads(Path(row['proof_file']).read_bytes())
            assert (Path(proof['source_root']) / 'version.txt').read_text() == version


def test_overlapping_builds_bind_receipts_before_moving_the_same_public_tag(registry, tmp_path):
    profile = registry.get('order')
    repository = profile['image_repository']
    public = repository + ':shared'
    directory = tmp_path / 'provenance'
    first_tagged = Event()
    second_completed = Event()
    tags = {}
    build_tags = []
    trees = {
        name: {'Dockerfile': 'FROM scratch\n', 'source.txt': name}
        for name in ('first', 'second')
    }
    images = {name: repository + '@sha256:' + digest(source_hashes(files)) for name, files in trees.items()}

    def run(argv, timeout):
        args = argv[1:]
        if args[0] == 'build':
            build_tag = args[args.index('--tag') + 1]
            build_tags.append(build_tag)
            name = (Path(args[-1]) / 'source.txt').read_text()
            tags[build_tag] = images[name]
            if name == 'first':
                first_tagged.set()
                assert second_completed.wait(10)
        elif args[:2] == ['image', 'inspect']:
            reference = args[-1]
            image = tags.get(reference, reference if reference in tags.values() else None)
            return ProcessResult(0, json.dumps([{'RepoDigests': [image]}]), '') if image else ProcessResult(1, '', '')
        elif args[:2] == ['image', 'tag']:
            assert args[-2] in tags.values()
            if args[-1] == public:
                assert receipt_path(directory, profile, args[-2]).is_file()
            tags[args[-1]] = args[-2]
        elif args[:3] == ['image', 'rm', '--no-prune']:
            del tags[args[-1]]
        else:
            pytest.fail(f'unexpected Docker command: {args}')
        return ProcessResult(0, '', '')

    host = DockerHost({}, run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(build_registered, registry, host, directory, profile, tag='shared', files=trees['first'])
        assert first_tagged.wait(10)
        second = pool.submit(build_registered, registry, host, directory, profile, tag='shared', files=trees['second'])
        try:
            second_result = second.result(timeout=10)
        finally:
            second_completed.set()
        first_result = first.result(timeout=10)

    assert len(set(build_tags)) == 2 and public not in build_tags
    assert tags[public] == images['first']
    for name, (image, path) in [('first', first_result), ('second', second_result)]:
        assert image == images[name] == host.observe_manifest(image)
        proof = json.loads(path.read_bytes())
        assert proof['file_sha256'] == source_hashes(trees[name])
        assert (Path(proof['source_root']) / 'source.txt').read_text() == name
        for alias in ('lp-eval-order-pulse', 'lp-eval-order-inventory'):
            assert receipt_path(directory, registry.get(alias), image).is_file()


def test_provision_context_and_build_use_only_isolated_docker_settings(monkeypatch, registry, tmp_path):
    user_config = tmp_path / 'user-config'
    user_config.mkdir()
    (user_config / 'config.json').write_text('{"credsStore":"user-helper"}')
    for key, value in {'DOCKER_CONFIG': str(user_config), 'DOCKER_CONTEXT': 'default',
                       'BUILDX_CONFIG': str(user_config), 'AWS_SECRET_ACCESS_KEY': 'synthetic-secret',
                       'HTTP_PROXY': 'http://synthetic-user:synthetic-secret@proxy'}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv('DOCKER_HOST', raising=False)
    config_dirs = set()
    commands = []
    image = 'liveprobe/order@sha256:' + 'a' * 64

    def run(argv, *, env, **kwargs):
        assert argv[:2] == ['docker', '--config']
        directory = Path(argv[2])
        assert directory != user_config
        config_dirs.add(directory)
        config = json.loads((directory / 'config.json').read_bytes())
        assert set(config) <= {'auths', 'cliPluginsExtraDirs'}
        assert all(not values for values in config['auths'].values())
        assert set(env) == {'PATH', 'PYTHONDONTWRITEBYTECODE', 'BUILDX_CONFIG', 'DOCKER_BUILDKIT'}
        assert env['BUILDX_CONFIG'] == str(directory.parent / 'buildx')
        assert kwargs['stdin'] == subprocess.DEVNULL
        args = argv[3:]
        if args[:2] == ['context', 'inspect']:
            commands.append('context')
            return ProcessResult(0, 'unix:///tmp/test-docker.sock\n', '')
        assert args[:2] == ['--host', 'unix:///tmp/test-docker.sock']
        commands.append(args[2])
        return ProcessResult(0, json.dumps([{'RepoDigests': [image]}]), '')

    monkeypatch.setattr(subprocess, 'run', run)
    with local_build_host({'docker_config': str(user_config)}) as host:
        result = host.build_local(tmp_path, registry.get('order'), 'tree', tag='test', record=lambda _: None)
        assert result['image'] == image
    assert commands[:2] == ['context', 'build']
    isolated, = config_dirs
    assert not isolated.exists()
    executed = commands[:]
    monkeypatch.setenv('DOCKER_CONTEXT', 'unavailable-in-isolated-config')
    monkeypatch.setenv('DOCKER_HOST', 'unix:///tmp/wrong-daemon.sock')
    with pytest.raises(ValueError, match='explicit_local_docker_socket_required'):
        with local_build_host({}):
            pytest.fail('a configured context must not silently fall back to another daemon')
    assert commands == executed


@pytest.mark.parametrize('service', ['shop-stock', 'shop-order', 'lp-eval-order-pulse'])
def test_fixture_rollout_verifies_profile_container_and_get_receipt(service, tmp_path):
    from liveprobe.app.application.releases import ReleaseControl
    from liveprobe.app.application.result_evidence import verification_rows
    from liveprobe.application_runner.cli import business_reader
    from liveprobe.application_runner.deploy import Deployer, KubeTransport

    registry = Registry(ROOT)
    profile = registry.get(service)
    image = profile['image_repository'] + '@sha256:' + 'a' * 64
    old_image = profile['image_repository'] + '@sha256:' + 'b' * 64
    container = profile['container']
    pod_image = 'docker.io/' + image if service == 'lp-eval-order-pulse' else image
    sidecar = {'name': service, 'image': 'other/sidecar@sha256:' + 'c' * 64}
    reads = []
    running = [pod_image]
    old = {'metadata': {'uid': 'deploy', 'resourceVersion': '1'},
           'spec': {'template': {'spec': {'containers': [sidecar, {'name': container, 'image': old_image}]}}}}
    target = summarize(old, 'dev', service, registry)
    assert (target['container'], target['image']) == (container, old_image)
    doc = {'metadata': {'uid': 'deploy', 'resourceVersion': '2', 'generation': 1},
           'status': {'observedGeneration': 1, 'updatedReplicas': 1, 'readyReplicas': 1, 'availableReplicas': 1},
           'spec': {'template': {'spec': {'containers': [sidecar, {'name': container, 'image': image}]}}}}

    class Transport(KubeTransport):
        def read(self, env, name):
            return doc

        def _call(self, path, method, body=None, query=None, *, allow_missing=False):
            assert method == 'GET'
            if path.endswith('/replicasets'):
                return {'items': [{'metadata': {'uid': 'rs', 'ownerReferences': [
                    {'uid': 'deploy', 'kind': 'Deployment', 'controller': True}]}}]}
            assert path.endswith('/pods')
            return {'items': [{'metadata': {'name': 'pod', 'ownerReferences': [
                {'uid': 'rs', 'kind': 'ReplicaSet', 'controller': True}]}, 'status': {'containerStatuses': [
                {'name': service, 'ready': False, 'imageID': sidecar['image']},
                {'name': container, 'ready': True, 'imageID': 'docker-pullable://' + running[0]},
            ]}}]}

        def http_get(self, path):
            reads.append(path)
            return {'status': 200, 'body': {'status': 'ok'}}

    transport = Transport(None, registry=registry)
    transport.business_reader = business_reader(registry, transport)
    payload = {'stage': 'dev', 'targets': [target], 'artifact': {'image': image}}
    deployer = Deployer(registry, transport, tmp_path)
    if service == 'lp-eval-order-pulse':
        assert deployer.observe_verification(payload, business=False) == []
        for incorrect in ('other.example/' + image, image[:-1] + 'b'):
            running[0] = incorrect
            with pytest.raises(ValueError, match='pod_manifest_not_observed'):
                deployer.observe_verification(payload, business=False)
        return
    verification = deployer.observe_verification(payload)
    contract = profile['verification']
    assert reads == [f'/api/v1/namespaces/dev/services/http:{service}:8080/proxy{contract["path"]}']
    control = ReleaseControl()
    control.catalog = registry
    assert control.verification_valid(verification, payload)
    assert verification_rows(verification) == verification
    assert not control.verification_valid(verification, {**payload, 'stage': 'prd'})
    for incorrect in ('other.example/' + image, image[:-1] + 'b'):
        running[0] = incorrect
        with pytest.raises(ValueError, match='pod_manifest_not_observed'):
            Deployer(registry, transport, tmp_path).observe_verification(payload)
    for key, bad_value in [('method', 'POST'), ('path', '/actuator/health/readiness'), ('body_sha256', 'a' * 64)]:
        bad = [{**verification[0], 'business': {**verification[0]['business'], key: bad_value}}]
        assert not control.verification_valid(bad, payload)


@pytest.mark.parametrize('paused', [False, True], ids=['prd-active', 'prd-paused'])
@pytest.mark.parametrize('infra_gate', [None, 'decision'])
def test_dev_only_profile_skips_browser_qa_with_reason_after_required_gates(infra_gate, paused):
    from liveprobe.app.application.qa_release import projection
    from liveprobe.app.application.releases import ReleaseControl
    from liveprobe.app.environments import QA_RELEASE_PROTOCOL

    transitions = []

    class Control(ReleaseControl):
        catalog = Registry(ROOT)
        data = staticmethod(lambda incident, key, value: incident.document['data'].update({key: value}))
        environment_paused = staticmethod(lambda environment: paused and environment == 'prd')

        def transition(self, session, incident, state, detail=None):
            transitions.append(state)

        def enqueue(self, *args):
            pytest.fail('A dev-only fixture must not enqueue browser QA or collect prd targets')

    release = {'protocol': QA_RELEASE_PROTOCOL, 'release_id': 'fixture', 'infra_gate': infra_gate,
               'stage_results': {'dev': {'verified': True}}}
    incident = SimpleNamespace(state='dev_verified', document={'environment': 'dev', 'service': 'shop-stock',
                                                                'data': {'release': release}})
    control = Control()
    control.after_dev_verified(None, incident)
    if infra_gate:
        assert transitions == ['dev_infra_pending']
        assert 'qa' not in incident.document['data']['release']
        control.collect_release_targets(None, incident, 'prd')
    assert transitions[-1] == 'completed'
    assert 'release_wait' not in incident.document['data']
    assert incident.document['data']['release']['qa'] == {
        'outcome': 'skipped', 'reason': 'dev_only_evaluation_profile',
    }
    assert projection(incident.document, 'completed')['qa']['reason'] == 'dev_only_evaluation_profile'


@pytest.mark.parametrize('entry', ['provision', 'oci', 'application-fixture', 'p18-targets', 'legacy-runner',
                                  'p18-derived', 'sealed-reservation'])
def test_receipt_entry_points_isolate_credentials_and_refuse_remote_daemons(entry, monkeypatch, registry, tmp_path):
    import importlib.util
    import sys
    from zipfile import ZipFile

    from evaluation import reservation_runtime_image
    from liveprobe.application_runner import cli

    def script(name):
        spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'scripts' / (name + '.py'))
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        return module

    endpoint = 'unix:///tmp/local-test-docker.sock'
    user_config = tmp_path / 'user-docker'
    user_config.mkdir()
    (user_config / 'config.json').write_text('{"credsStore":"synthetic-helper","auths":{"registry":{"auth":"fake"}}}')
    remote = 'tcp://remote.invalid:2376'
    for key, value in {
        'DOCKER_CONFIG': str(user_config),
        'BUILDX_CONFIG': str(user_config),
        'DOCKER_HOST': remote,
        'DOCKER_TLS_VERIFY': '1',
        'DOCKER_CERT_PATH': str(user_config),
        'AWS_SECRET_ACCESS_KEY': 'synthetic-build-secret',
        'GH_TOKEN': 'test-gh-token',
        'HTTP_PROXY': 'http://test-secret@proxy.invalid',
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('DOCKER_CONTEXT', 'default')

    service = 'lp-eval-reservation' if entry == 'sealed-reservation' else 'catalog'
    profile = registry.get(service)
    repository = profile['image_repository']
    image = repository + '@sha256:' + 'a' * 64
    base = repository + '@sha256:' + 'b' * 64
    store = tmp_path / 'provenance'
    parent_layers = ['base']
    inspection = {'RepoDigests': [image], 'Id': 'sha256:' + 'c' * 64,
                  'Config': {'Env': ['RELEASE_FAULTS={"faults":{}}']}, 'RootFS': {'Layers': parent_layers}}
    published = []
    builds = []
    builder = None

    def execute(argv, *, env, **kwargs):
        nonlocal builder
        if argv[0] == 'git':
            return ProcessResult(0, 'd' * 40, '')
        assert argv[:2] == ['docker', '--config']
        folder = Path(argv[2])
        assert folder != user_config
        config = json.loads((folder / 'config.json').read_bytes())
        assert set(config) <= {'auths', 'cliPluginsExtraDirs'} and list(config['auths'].values()) == [{}]
        assert set(env) == {'PATH', 'PYTHONDONTWRITEBYTECODE', 'BUILDX_CONFIG', 'DOCKER_BUILDKIT'}
        assert env['BUILDX_CONFIG'] == str(folder.parent / 'buildx')
        assert argv[3:5] == ['--host', endpoint]
        args = argv[5:]
        if args[:2] == ['buildx', 'create']:
            builder = args[3]
            assert args[2:] == ['--name', builder, '--driver', 'docker-container', endpoint]
        elif args[:2] == ['buildx', 'build']:
            assert builder and args[2:6] == ['--builder', builder, '--platform', 'linux/amd64,linux/arm64']
            output = Path(args[args.index('--output') + 1].split('dest=')[1])
            with tarfile.open(output, 'w') as archive:
                def add(name, document):
                    raw = json.dumps(document).encode()
                    info = tarfile.TarInfo(name or 'blobs/sha256/' + digest(raw))
                    info.size = len(raw)
                    archive.addfile(info, io.BytesIO(raw))
                    return {'digest': 'sha256:' + digest(raw)}

                descriptors = [{**add(None, {'layers': [], 'config': {'arch': arch}}),
                                'platform': {'os': 'linux', 'architecture': arch}} for arch in ('amd64', 'arm64')]
                add('index.json', {'manifests': [add(None, {'manifests': descriptors})]})
        elif args[:2] == ['buildx', 'rm']:
            assert args[2] == builder
            builder = None
        if args[0] == 'buildx':
            return ProcessResult(0, '', '')
        if args[0] == 'run':
            if entry == 'application-fixture':
                assert '/app/app.py' in args and '--network=none' in args and '--user' not in args
            return ProcessResult(0, 'Ran 1 test\nOK\n', '')
        if args[:2] == ['rm', '-f'] and entry == 'application-fixture':
            assert args[-1].startswith('liveprobe-readability-')
            return ProcessResult(0, '', '')
        if args[0] == 'build':
            private = args[args.index('--tag') + 1]
            assert private.startswith(repository + ':liveprobe-build-')
            builds.append(private)
            return ProcessResult(0, '', '')
        if args[:2] == ['image', 'inspect']:
            ref = args[-1]
            if ref in (base, reservation_runtime_image.RUNTIME):
                return ProcessResult(0, json.dumps([{**inspection, 'RepoDigests': [ref],
                                                     'RootFS': {'Layers': parent_layers}}]), '')
            assert ref in [image, *builds], 'inspection must use the build-owned alias or manifest'
            return ProcessResult(0, json.dumps([inspection]), '')
        if args[:2] == ['image', 'tag']:
            assert args[-2] == image and receipt_path(store, profile, image).is_file()
            published.append(args[-1])
        elif args[:2] == ['image', 'rm']:
            assert args[-1] in builds
        else:
            pytest.fail(f'unexpected Docker command: {args}')
        return ProcessResult(0, '', '')

    monkeypatch.setattr(subprocess, 'run', execute)
    config = tmp_path / 'runtime.json'
    config.write_text(json.dumps({'docker_host': endpoint, 'provenance_dir': str(store),
                                  'kube_api': 'http://127.0.0.1:12345'}))
    if entry == 'provision':
        def build():
            assert main(['--build-service', service, '--tag', 'shared', '--runtime-config', str(config)]) == 0
    elif entry == 'oci':
        from liveprobe.application_runner.image_build import oci_manifests

        archive = tmp_path / 'published.oci.tar'
        def build():
            assert main(['--build-service', service, '--tag', 'shared', '--runtime-config', str(config),
                         '--oci-output', str(archive)]) == 0
            assert builder is None and archive.is_file()
            for sha in oci_manifests(archive):
                assert receipt_path(store, profile, repository + '@' + sha).is_file()
    elif entry == 'application-fixture':
        token = tmp_path / 'token'
        token.write_text('synthetic-token')
        def build():
            assert cli.main(['build-fixture', '--fixture', 'catalog-title-key', '--role', 'source',
                             '--state-dir', str(tmp_path / 'state'), '--api-url', 'http://127.0.0.1:12346',
                             '--machine-token-file', str(token), '--runtime-config', str(config)]) == 0
    elif entry == 'p18-targets':
        module = script('p18-build-targets')
        def build():
            assert module.verify_build(service, 'shared', tmp_path, store)['image'] == image
    elif entry == 'legacy-runner':
        module = script('liveprobe-runner')
        runner = module.Runner({'docker_host': endpoint, 'provenance_dir': store}, execute=execute)
        def build():
            result = runner.tests_and_image({
                'test_image': 'python@sha256:' + '1' * 64, 'test_cmd': 'python -m unittest',
                'build_cmd': 'docker build -t {image} {dir}', 'image_repo': repository,
            }, ROOT / 'services' / service, '.', repository + ':shared', service)
            assert result['image'] == image
    elif entry == 'p18-derived':
        module = script('p18-campaign-run')
        harness = object.__new__(module.Harness)
        harness.args = SimpleNamespace(provenance_dir=store)
        source = ROOT / profile['source_root']
        record_receipt(store, profile, base, source, source_hashes(source_files(source)), executable_paths=['app.py'])
        template = {'spec': {'template': {'spec': {'containers': [{'name': service, 'image': base}]}}}}
        def build():
            assert harness.release_image({'service': service, 'injections': [], 'id': 'shared'}, template, tmp_path) == image
            assert json.loads(receipt_path(store, profile, image).read_bytes())['executable_paths'] == ['app.py']
    else:
        source = tmp_path / 'reservation-src'
        target = source / 'target'
        target.mkdir(parents=True)
        (source / 'pom.xml').write_text('<project/>')
        jar = target / 'reservation.jar'
        with ZipFile(jar, 'w') as archive:
            for name in ('ReservationApplication', 'ReservationQuery'):
                archive.writestr(f'BOOT-INF/classes/io/liveprobe/trial/{name}.class', b'a' * 60_000)
        jar_hash = digest(jar.read_bytes())
        inspection['Config'] = {
            'Labels': {reservation_runtime_image.LABEL: jar_hash}, 'Entrypoint': ['java'],
            'Cmd': ['-XX:ActiveProcessorCount=2', '-jar', '/app.jar'], 'User': '10001',
        }
        inspection['RootFS']['Layers'] = [*parent_layers, 'jar']
        def build():
            assert reservation_runtime_image.package(jar, hashes=source_hashes(source_files(source)),
                                                     provenance=store)['image'] == image

    if entry in ('p18-targets', 'p18-derived', 'sealed-reservation'):
        with pytest.raises(ValueError, match='local_docker_socket_required'):
            build()
        assert not builds and not published
        monkeypatch.setenv('DOCKER_HOST', endpoint)
    build()
    if entry != 'oci':
        assert len(builds) == 1 and len(published) == 2
        assert receipt_path(store, profile, image).is_file()
