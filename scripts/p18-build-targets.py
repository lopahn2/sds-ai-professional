#!/usr/bin/env python3
"""Parent verification/build of seven P18 targets. No deploy, credentials, registry push or merge.

Logs/results survive each service. Every command has a deadline, and one failed service makes the run fail.
"""
import argparse
import concurrent.futures
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from liveprobe.application_runner.host import local_build_host
from liveprobe.application_runner.image_build import inspect_image, local_image, write_build_receipts
from liveprobe.application_runner.profiles import Registry
from liveprobe.application_runner.provenance import provenance_directory, source_hashes as receipt_hashes, stage_source
from liveprobe.application_runner.source import source_files
SERVICES = ('payment','catalog','notification','member','delivery','order','inventory')
PYTHON = 'python:3.12-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e'
NODE = 'node:22-alpine@sha256:0a7108bf6c7bf5de370ffb1a3ed6be93d405b43ff159f681a8d18c0e2bc2e402'


def pin_local_runtime(host, service, reference):
    """Resolve the inspected local runtime without a registry lookup by config digest."""
    identity = inspect_image(host, reference)['Id']
    tag = f'liveprobe/{service}:p18-runtime-{identity.removeprefix("sha256:")}'
    if host.invoke(['image', 'tag', identity, tag], timeout=15).returncode:
        raise ValueError('runtime alias failed')
    if inspect_image(host, tag)['Id'] != identity:
        raise RuntimeError('runtime alias identity mismatch')
    return tag, {'source_reference': reference, 'image_id': identity, 'local_alias': tag}


def run(host, command, log, deadline=240):
    start = time.monotonic()
    with log.open('w') as out:
        try:
            result = host.invoke(command, timeout=deadline)
            out.write(result.stdout + result.stderr)
            code = result.returncode
        except subprocess.TimeoutExpired:
            code = 124
    return {'exit': code, 'seconds': round(time.monotonic()-start, 2), 'log': str(log.relative_to(ROOT) if log.is_relative_to(ROOT) else log)}


def source_hashes(directory):
    return {str(p.relative_to(directory)):hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.rglob('*')
            if p.is_file() and (p.suffix in ('.py','.js','.java','.xml','.properties','.json','.html','.css') or p.name.startswith('Dockerfile'))
            and not set(p.relative_to(directory).parts)&{'target','node_modules','__pycache__'}
            and not any(x.startswith('.') for x in p.relative_to(directory).parts)}


def verify_build(service, tag, output, provenance=None):
    with local_build_host() as host:
        return verify_on_host(host, service, tag, output, provenance)


def verify_on_host(host, service, tag, output, provenance):
    directory=ROOT/'services'/service
    source=source_hashes(directory)
    registry=Registry(ROOT)
    profile=registry.get(service)
    files = source_files(directory)
    hashes = receipt_hashes(files)
    java = service in ('order', 'inventory')
    with tempfile.TemporaryDirectory(prefix='p18-build-') as scratch:
        context = Path(scratch) / "source"
        context.mkdir(mode=0o755)
        stage_source(context, files)
        if java:
            target = context / 'target'
            target.mkdir()
            command = ['run', '--rm', '--pull=never', '--network=none', '-e', 'JAVA_TOOL_OPTIONS=-XX:ActiveProcessorCount=2',
                       '-v', 'liveprobe-m2:/root/.m2', '-v', f'{context}:/src:ro', '-v', f'{target}:/src/target', '-w', '/src',
                       'maven:3.9-eclipse-temurin-21', 'mvn', '-B', '-o', 'package']
        else:
            test_image = NODE if service in ('member', 'delivery') else PYTHON
            command = ['run', '--rm', '--pull=never', '--network=none', '--tmpfs', '/scratch:mode=1777',
                       '-e', 'TMPDIR=/scratch', '-e', 'SELF_TRAFFIC=0', '-e', 'PYTHONDONTWRITEBYTECODE=1',
                       '-v', f'{context}:/app:ro', '-w', '/app', test_image]
            command += ['node', '--test', 'test'] if test_image == NODE else ['python', '-m', 'unittest', 'discover', '-s', 'tests', '-v']
        test = run(host, command, output / f'{service}-parent-test.log')
        result = {'service': service, 'source_sha256': source, 'test': test, 'status': 'failed'}
        if test['exit'] == 0:
            options = []
            if java:
                reference = ('liveprobe/order:p18-ui-fixed' if service == 'order' else
                             'liveprobe/inventory@sha256:62a2889b1794c81cea4ddd72260b5f5c20ec64ce1741429d62c114ed363e4edf')
                local_base, receipt = pin_local_runtime(host, service, reference)
                result['runtime_base'] = receipt
                options = ['--file', str(context / 'Dockerfile.campaign-runtime'), '--build-arg', f'RUNTIME_BASE={local_base}']
                result['jar_sha256'] = hashlib.sha256((context / 'target/app.jar').read_bytes()).hexdigest()

            def produce(private):
                if receipt_hashes(source_files(context)) != hashes:
                    raise ValueError('source_changed_during_tests')
                command = ['build', '--pull=false', '--network=none', '--tag', private, *options, str(context)]
                result['build'] = run(host, command, output / f'{service}-parent-build.log')
                if result['build']['exit']:
                    raise ValueError('final_build_failed')

            def validate(private, info):
                result['image_id'] = info['Id']
                result['release_env'] = [s for s in info['Config'].get('Env', []) if s.startswith('RELEASE_FAULTS=')]
                if java:
                    packaged = host.invoke(['run', '--rm', '--network=none', '--entrypoint', 'sha256sum',
                                            private, '/app/app.jar'], timeout=15)
                    if packaged.returncode or packaged.stdout.split()[:1] != [result['jar_sha256']]:
                        raise ValueError('packaged_jar_image_mismatch')
                if source_hashes(directory) != source or receipt_hashes(source_files(directory)) != hashes:
                    raise ValueError('source_changed_during_build')

            def record(image):
                path, _ = write_build_receipts(provenance_directory(provenance), registry.profiles, profile,
                                               image, context, hashes)
                result['proof_file'] = str(path)

            try:
                result['image'], _ = local_image(host, profile['image_repository'], tag, produce, record, validate=validate)
            except ValueError as exc:
                if str(exc) != 'final_build_failed':
                    raise
            else:
                result['status'] = 'passed'
    (output/f'{service}-build.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(service,result['status'],flush=True)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--tag',required=True);p.add_argument('--workers',type=int,default=2);p.add_argument('--output',type=Path,default=ROOT/'docs/evidence/P18/campaign/build')
    p.add_argument('--provenance-dir',type=Path)
    args=p.parse_args()
    args.output.mkdir(parents=True,exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as e:
        rows=list(e.map(lambda n:verify_build(n,args.tag,args.output,args.provenance_dir),SERVICES))
    (args.output/'build-summary.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2)+'\n')
    if not all(x['status']=='passed' for x in rows):raise SystemExit(1)
    (args.output/'images.json').write_text(json.dumps({x['service']:x['image'] for x in rows},indent=2)+'\n')
    print('7개 대상 부모 시험·빌드·실제 배포 digest 저장 완료',flush=True)


if __name__=='__main__':main()
