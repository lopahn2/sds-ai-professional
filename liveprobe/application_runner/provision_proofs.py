"""Provision source receipts for running workloads or build one registered local image."""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import platform
import re
import subprocess
import tarfile
import tempfile

from .build import Builder
from .host import local_build_host
from .image_build import oci_image, write_build_receipts
from .profiles import Registry, digest, manifest_image, registered_manifest
from .provenance import (provenance_directory, read_receipt, receipt_path, source_executable_paths, source_hashes,
                         source_recipe, stage_source, verified_source)
from .source import safe_path, source_files
from .worker import durable_write


def repository_source(registry, profile):
    root = registry.root / profile['source_root']
    if not root.resolve().is_relative_to(registry.root) or root.is_symlink():
        raise ValueError('source_root_invalid')
    files = source_files(root)
    for target, relative in profile.get('source_overlay', {}).items():
        origin = registry.root / relative
        if not origin.resolve().is_relative_to(registry.root):
            raise ValueError('source_root_invalid')
        files[target] = source_files(origin.parent)[origin.name]
    return files


def repository_executable_paths(registry, profile, files):
    overlay = profile.get('source_overlay', {})
    root = registry.root / profile['source_root']
    names = [name for name in files.keys() - overlay.keys() if safe_path(root, name).is_file()]
    paths = source_executable_paths(root, names)
    for target in files.keys() & overlay.keys():
        origin = registry.root / overlay[target]
        if source_executable_paths(origin.parent, [origin.name]):
            paths.append(target)
    return sorted(paths)


def build_registered(registry, host, directory, profile, *, tag=None, files=None):
    if files is None:
        files = repository_source(registry, profile)
    recipe = 'Dockerfile.build' if 'Dockerfile.build' in files else 'Dockerfile'
    if recipe not in files:
        raise ValueError('build_recipe_missing')
    hashes = source_hashes(files)
    tree = digest(hashes)
    with tempfile.TemporaryDirectory(prefix='application-proof-') as temporary:
        context = Path(temporary) / 'context'
        context.mkdir()
        context.chmod(0o755)
        stage_source(context, files, executable_paths=repository_executable_paths(registry, profile, files))
        def record(result):
            Builder.assert_tree(context, hashes)
            image = manifest_image(result['image'], profile['image_repository'])
            if result.get('manifest_observed') is not True or result.get('source_tree_sha256') != tree:
                raise ValueError('build_receipt_mismatch')
            write_build_receipts(directory, registry.profiles, profile, image, context, hashes)

        result = host.build_local(context, profile, tree, tag=tag or Path(temporary).name, recipe=recipe, record=record)
    image = result['image']
    return image, receipt_path(directory, profile, image)


def export_registered(registry, host, directory, profile, output, tag):
    files = repository_source(registry, profile)
    recipe = 'Dockerfile.build' if 'Dockerfile.build' in files else 'Dockerfile'
    hashes = source_hashes(files)
    if recipe not in files:
        raise ValueError('build_recipe_missing')
    with tempfile.TemporaryDirectory(prefix='application-proof-') as temporary:
        context = Path(temporary) / 'context'
        context.mkdir()
        context.chmod(0o755)
        stage_source(context, files, executable_paths=repository_executable_paths(registry, profile, files))

        def record(image):
            Builder.assert_tree(context, hashes)
            path, _ = write_build_receipts(directory, registry.profiles, profile, image, context, hashes)
            return {'rebuilt_image': image, 'proof_file': str(path)}

        return oci_image(host, profile['image_repository'], tag, context, recipe, output, record)


def running_image(value, profile):
    if not isinstance(value, str):
        raise ValueError('manifest_digest_required')
    value = value.removeprefix('docker-pullable://').removeprefix('docker://')
    repository = profile['image_repository']
    if re.fullmatch(r'sha256:[0-9a-f]{64}', value):
        value = repository + '@' + value
    return registered_manifest(value, repository)


def cached_rebuild(path, directory, profile, host, hashes, dry_run):
    try:
        image = json.loads(path.read_bytes())['image']
        proof_path = receipt_path(directory, profile, image)
        proof = read_receipt(proof_path)
        if (proof is not None and verified_source(profile, image, proof)['file_sha256'] == hashes and
                (dry_run or host.observe_manifest(image) == image)):
            return image, proof_path
    except (KeyError, OSError, TypeError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def provision(registry, host, directory, environment, running, *, dry_run=False, build_platform=None):
    if environment not in registry.catalog['environments']:
        raise ValueError('target_group_mismatch')
    if not isinstance(running, dict) or not running:
        raise ValueError('running_images_map_required')
    images = {
        service: running_image(image, registry.target({'environment': environment, 'service': service}))
        for service, image in running.items()
    }
    results = []
    rebuilt_images = {}
    for service, profile in registry.profiles.items():
        if environment != 'dev' and service in registry.dev_only:
            continue
        image = images.get(service)
        row = {'service': service, 'running_image': image}
        results.append(row)
        if image is None:
            row['status'] = 'not_running'
            continue
        try:
            path = receipt_path(directory, profile, image)
            proof = read_receipt(path)
            if proof is not None:
                verified_source(profile, image, proof)
                if not dry_run and host.observe_manifest(image) != image:
                    raise ValueError('source_manifest_mismatch')
                row.update(status='existing_receipt', proof_file=str(path))
            else:
                files = repository_source(registry, profile)
                hashes = source_hashes(files)
                tree = digest(hashes)
                modes = repository_executable_paths(registry, profile, files)
                recipe = source_recipe(profile), tree, tuple(modes)
                cache_id = digest([profile['id'], image, tree, build_platform, *modes])
                cache = Path(directory) / '.provisioned' / (cache_id + '.json')
                cached = cached_rebuild(cache, directory, profile, host, hashes, dry_run)
                if cached:
                    rebuilt, path = cached
                    rebuilt_images[recipe] = rebuilt
                elif dry_run:
                    row.update(status='would_build', source_root=profile['source_root'])
                    continue
                else:
                    known = rebuilt_images.get(recipe)
                    previous = read_receipt(receipt_path(directory, profile, known)) if known else None
                    if previous is None:
                        rebuilt_images[recipe], _ = build_registered(registry, host, directory, profile, files=files)
                    elif verified_source(profile, known, previous)['file_sha256'] != hashes:
                        raise ValueError('existing_proof_mismatch')
                    rebuilt = rebuilt_images[recipe]
                    path = receipt_path(directory, profile, rebuilt)
                    if rebuilt != image:
                        durable_write(cache, {'image': rebuilt})
                row.update(status='matched' if rebuilt == image else 'redeploy_needed',
                           rebuilt_image=rebuilt, proof_file=str(path))
        except (KeyError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            row.update(status='error', error=str(exc))
    return results


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate_running_image_key')
        result[key] = value
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--provenance-dir', type=Path)
    parser.add_argument('--runtime-config', type=Path, help="Read Docker settings and the source runner's provenance_dir.")
    parser.add_argument('--platform', choices=('linux/amd64', 'linux/arm64'))
    parser.add_argument('--environment', choices=('dev', 'prd'), default='dev')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--running-images', type=Path, help='JSON object mapping each running service to its manifest digest.')
    mode.add_argument('--build-service', help='Build a registered service and write its receipt.')
    parser.add_argument('--tag', help='Local tag for --build-service.')
    parser.add_argument('--oci-output', type=Path, help='Export an amd64/arm64 OCI archive with --build-service.')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    if (args.tag or args.oci_output) and not args.build_service:
        parser.error('--tag and --oci-output require --build-service')
    try:
        registry = Registry(args.repo_root)
        config = json.loads(args.runtime_config.read_bytes()) if args.runtime_config else {}
        directory = provenance_directory(args.provenance_dir or config.get('provenance_dir'))
        architecture = 'arm64' if platform.machine() in ('arm64', 'aarch64') else 'amd64'
        config['platform'] = args.platform or config.get('platform', 'linux/' + architecture)
        if args.running_images:
            running = json.loads(args.running_images.read_bytes(), object_pairs_hook=unique_keys)
            with (nullcontext() if args.dry_run else local_build_host(config)) as host:
                results = provision(registry, host, directory, args.environment, running, dry_run=args.dry_run,
                                    build_platform=config['platform'])
        else:
            profile = registry.target({'environment': args.environment, 'service': args.build_service})
            row = {'service': args.build_service}
            if args.dry_run:
                row.update(status='would_build', source_root=profile['source_root'])
            elif args.oci_output:
                with local_build_host(config) as host:
                    manifests = export_registered(registry, host, directory, profile, args.oci_output,
                                                  args.tag or 'multiarch')
                row.update(status='exported', manifests=manifests)
            else:
                with local_build_host(config) as host:
                    image, proof = build_registered(registry, host, directory, profile, tag=args.tag)
                row.update(status='built', rebuilt_image=image, proof_file=str(proof))
            results = [row]
    except (KeyError, OSError, TypeError, ValueError, subprocess.TimeoutExpired, tarfile.TarError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps({'environment': args.environment, 'dry_run': args.dry_run, 'results': results}, indent=2))
    return int(any(row['status'] == 'error' for row in results))


if __name__ == '__main__':
    raise SystemExit(main())
