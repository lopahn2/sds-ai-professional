"""Capture a build's private output, record its source, then publish it."""
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import uuid

from .build import final_manifest
from .profiles import digest, manifest_image
from .provenance import record_equivalent_receipts, record_receipt


_CHECK_RUNTIME_FILES = '''
for path do
    [ -f "$path" ] && true 2>/dev/null < "$path" || exit 1
done
'''

_CHECK_INSTALLED_PACKAGE = '''
from pathlib import Path
import sys
import sysconfig

package = Path(sysconfig.get_path('purelib')) / 'samsung_domain'
for name in sys.argv[1:]:
    path = package / name
    try:
        if not path.is_file():
            sys.exit(1)
        with path.open('rb'):
            pass
    except OSError:
        sys.exit(1)
'''


def _runtime_probe(context, profile):
    language = profile['language']
    source = profile.get('source_root')
    if language == 'domain':
        package = context / 'src/samsung_domain'
        files = {'__init__.py', 'main.py', 'index.html', 'schema.sql'}
        files.update(path.relative_to(package).as_posix() for path in package.rglob('*.py') if path.is_file())
        files.update(path.name for path in package.glob('*') if path.suffix in ('.html', '.sql') and path.is_file())
        # Resolve the installed package without importing it or executing site hooks.
        return '/usr/local/bin/python', ['-I', '-S', '-B', '-c', _CHECK_INSTALLED_PACKAGE, *sorted(files)]
    if language == 'java':
        # Reservation and Shopfront put the archive outside the stack's runtime root.
        paths = ['/app.jar' if source in ('evaluation/fixtures/jdbc-recovery/common',
                                         'evaluation/compound/fixture') else '/app/app.jar']
    elif source == 'evaluation/fixtures/k8s-upstream':
        paths = ['/fixture/matched-caller.py']
    elif language in ('node', 'python'):
        files = {'static/index.html', 'static/app.js'}
        files.update(path.relative_to(context).as_posix() for path in (context / 'static').rglob('*') if path.is_file())
        if language == 'node':
            files.update(('server.js', 'package.json', 'static/app.css'))
            files.update(path.name for path in context.glob('*.js') if path.is_file())
        else:
            files.update(('app.py', 'runtime.py', 'static/styles.css'))
        paths = [f'/app/{name}' for name in sorted(files)]
    else:
        raise ValueError('runtime_readability_check_failed')
    return '/bin/sh', ['-c', _CHECK_RUNTIME_FILES, 'probe', *paths]


def verify_runtime_readability(host, private, context, profile):
    """Open the application files under the candidate image's configured user."""
    entrypoint, arguments = _runtime_probe(context, profile)
    name = 'liveprobe-readability-' + uuid.uuid4().hex
    try:
        result = host.invoke(['run', '--rm', '--name', name, '--pull=never', '--network=none', '--read-only',
                              '--cap-drop=ALL', '--security-opt=no-new-privileges', '--pids-limit=32',
                              '--memory=128m', '--cpus=0.5', '--entrypoint', entrypoint, private, *arguments],
                             timeout=15, host_only=True)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('runtime_readability_check_failed') from None
    finally:
        # The CLI may time out or lose its lease before --rm removes the container.
        with suppress(OSError, ValueError, subprocess.TimeoutExpired):
            host.invoke(['rm', '-f', name], timeout=15)
    if result.returncode == 1:
        raise ValueError('runtime_application_files_unreadable')
    if result.returncode:
        raise ValueError('runtime_readability_check_failed')


def write_build_receipts(directory, profiles, profile, image, source, hashes, *, copy=True, executable_paths=None):
    path, proof = record_receipt(directory, profile, image, source, hashes, copy=copy,
                                 executable_paths=executable_paths)
    record_equivalent_receipts(directory, profiles, profile, image, proof)
    return path, proof


def inspect_image(host, reference, *, error='manifest_digest_not_observed'):
    result = host.invoke(['image', 'inspect', reference], timeout=15, host_only=True)
    if result.returncode:
        raise ValueError(error)
    inspection, = json.loads(result.stdout)
    return inspection


def local_image(host, repository, tag, produce, record, *, validate=None):
    if (not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', tag) or
            tag.startswith(('liveprobe-build-', 'liveprobe-proof-'))):
        raise ValueError('invalid_image_tag')
    private = repository + ':liveprobe-build-' + uuid.uuid4().hex
    try:
        produce(private)
        info = inspect_image(host, private)
        if validate is not None:
            validate(private, info)
        if record is None:
            image = repository + ':' + tag
            if host.invoke(['image', 'tag', private, image]).returncode:
                raise ValueError('final_image_tag_failed')
            try:
                image = final_manifest(info, repository)
            except ValueError:
                pass
            return image, info
        image = final_manifest(info, repository)
        observed = inspect_image(host, image)
        if final_manifest(observed, repository) != image or observed.get('Id') != info.get('Id'):
            raise ValueError('source_manifest_mismatch')
        record(image)
        # Retain the verified manifest when another build moves the public tag.
        for destination in ('liveprobe-proof-' + image.rsplit(':', 1)[1], tag):
            if host.invoke(['image', 'tag', image, repository + ':' + destination]).returncode:
                raise ValueError('final_image_tag_failed')
        return image, info
    finally:
        with suppress(OSError, ValueError, subprocess.TimeoutExpired):
            host.invoke(['image', 'rm', '--no-prune', private])


def oci_manifests(archive, *, platforms=None):
    """Verify the exported index and its runnable platform manifests."""
    observed_platforms = set()
    with tarfile.open(archive) as tar:
        def walk(descriptor):
            image_digest = descriptor['digest']
            if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest):
                raise ValueError('invalid_oci_digest')
            with tar.extractfile('blobs/sha256/' + image_digest[7:]) as stream:
                raw = stream.read()
            if digest(raw) != image_digest[7:]:
                raise ValueError('oci_manifest_mismatch')
            document = json.loads(raw)
            if 'manifests' in document:
                yield image_digest
                for child in document['manifests']:
                    if child.get('platform', {}).get('os') != 'unknown':
                        yield from walk(child)
            elif 'config' in document and 'layers' in document:
                platform = descriptor.get('platform', {})
                observed_platforms.add(f"{platform.get('os')}/{platform.get('architecture')}")
                yield image_digest
            else:
                raise ValueError('invalid_oci_manifest')

        with tar.extractfile('index.json') as index:
            descriptors = json.load(index)['manifests']
        if len(descriptors) != 1:
            raise ValueError('one_oci_export_required')
        manifests = list(dict.fromkeys(walk(descriptors[0])))
    if platforms is not None and observed_platforms != set(platforms):
        raise ValueError('oci_platform_mismatch')
    return manifests


def oci_image(host, repository, tag, context, recipe, output, record):
    output = output.absolute()
    if ',' in str(output) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', tag):
        raise ValueError('invalid_oci_export')
    manifest_image(repository + '@sha256:' + '0' * 64)
    platforms = ('linux/amd64', 'linux/arm64')
    builder = 'liveprobe-oci-' + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix='.liveprobe-oci-', dir=output.parent) as scratch:
        archive = Path(scratch) / 'image.tar'
        try:
            created = host.invoke(['buildx', 'create', '--name', builder, '--driver', 'docker-container',
                                   host.config['docker_host']], timeout=30)
            if created.returncode:
                raise ValueError('oci_builder_create_failed')
            result = host.invoke(['buildx', 'build', '--builder', builder, '--platform', ','.join(platforms),
                                  '--tag', repository + ':' + tag, '--file', str(context / recipe),
                                  '--output', f'type=oci,dest={archive}', str(context)], timeout=1200)
            if result.returncode:
                raise ValueError('final_build_failed')
            rows = [record(repository + '@' + sha) for sha in oci_manifests(archive, platforms=platforms)]
            os.replace(archive, output)
        finally:
            with suppress(OSError, ValueError, subprocess.TimeoutExpired):
                host.invoke(['buildx', 'rm', builder], timeout=30)
    return rows
