"""Read and verify the source retained for an exact image build receipt."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat

from .catalog import container_name
from .safety import LANGUAGE_EXTENSIONS, excluded_source_part, source_path_error


def digest(value):
    data = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def manifest_image(image, repository=None):
    if not isinstance(image, str) or not re.fullmatch(r'[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}', image):
        raise ValueError('manifest_digest_required')
    if repository and image.split('@')[0] != repository:
        raise ValueError('image_repository_mismatch')
    return image


def canonical_repository(repository):
    first, separator, rest = repository.partition('/')
    if separator and ('.' in first or ':' in first or first == 'localhost'):
        registry, name = first, rest
        if registry == 'index.docker.io':
            registry = 'docker.io'
    else:
        registry, name = 'docker.io', repository
    if registry == 'docker.io' and '/' not in name:
        name = 'library/' + name
    return registry + '/' + name


def registered_manifest(image, repository):
    image = image.removeprefix('docker-pullable://').removeprefix('docker://') if isinstance(image, str) else image
    name, sha = manifest_image(image).split('@')
    if canonical_repository(name) != canonical_repository(repository):
        raise ValueError('image_repository_mismatch')
    return repository + '@' + sha


def same_manifest(observed, expected, repository):
    try:
        return registered_manifest(observed, repository) == registered_manifest(expected, repository)
    except ValueError:
        return False


def deployment_owned_pods(deployment, replica_sets, pods):
    def controller_uid(obj, kind):
        return next((ref.get('uid') for ref in (obj.get('metadata') or {}).get('ownerReferences') or []
                     if ref.get('kind') == kind and ref.get('controller') is True), None)

    uid = (deployment.get('metadata') or {}).get('uid')
    if not uid:
        return []
    owned = {rs['metadata']['uid'] for rs in replica_sets
             if (rs.get('metadata') or {}).get('uid') and controller_uid(rs, 'Deployment') == uid}
    return [pod for pod in pods if controller_uid(pod, 'ReplicaSet') in owned]


def running_source_image(image, pods, profile):
    """Require the pinned manifest across the Deployment's observed Pods, including during rollouts."""
    repository = profile['image_repository']
    image = registered_manifest(image, repository)
    container = container_name(profile)
    if not pods:
        raise ValueError('source_running_image_unobserved')
    missing_status = False
    for pod in pods:
        containers = (pod.get('spec') or {}).get('containers') or []
        spec_image = next((row.get('image') for row in containers if row.get('name') == container), None)
        statuses = (pod.get('status') or {}).get('containerStatuses') or []
        image_id = next((row.get('imageID') for row in statuses if row.get('name') == container), None)
        if spec_image and not same_manifest(spec_image, image, repository):
            raise ValueError('source_running_digest_mismatch')
        if not spec_image or not image_id:
            missing_status = True
            continue
        manifest_image(image_id.removeprefix('docker-pullable://').removeprefix('docker://'))
        if not same_manifest(image_id, image, repository):
            raise ValueError('source_running_digest_mismatch')
    if missing_status:
        raise ValueError('source_running_image_unobserved')
    return image


PRIVATE_KEY = re.compile(r'-----BEGIN .*PRIVATE KEY', re.I)
SENSITIVE = re.compile(PRIVATE_KEY.pattern + r'|(?:password|secret|token)\s*[:=]\s*[\"\'][^\"\'\n]{6,}[\"\']', re.I)


def sensitive_source_content(path, text):
    if PurePosixPath(path).suffix.lower() in LANGUAGE_EXTENSIONS:
        return PRIVATE_KEY.search(text) is not None
    return SENSITIVE.search(text) is not None


def safe_path(root, relative):
    error = source_path_error(relative)
    if error:
        raise ValueError(error)
    p = PurePosixPath(relative)
    root = Path(root).resolve()
    out = root.joinpath(*p.parts)
    if any(x.is_symlink() for x in [out, *list(out.parents)[:len(p.parts)-1]]):
        raise ValueError('symlink_forbidden')
    if not out.resolve().is_relative_to(root):
        raise ValueError('path_escape')
    return out


def source_files(root):
    root = Path(root)
    result = {}
    def walk(directory):
        for p in sorted(directory.iterdir()):
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                raise ValueError('symlink_forbidden')
            if excluded_source_part(p.name, at_root=directory == root):
                continue
            if p.is_dir():
                walk(p)
            else:
                try:
                    safe_path(root, rel)
                except ValueError:
                    continue
                data = p.read_bytes()
                if len(data) > 512000:
                    raise ValueError('source_too_large')
                text = data.decode('utf-8')
                if sensitive_source_content(rel, text):
                    raise ValueError('sensitive_source_content')
                result[rel] = text
    walk(root)
    return result


def source_executable_paths(root, files):
    return sorted(name for name in files if safe_path(root, name).stat().st_mode & 0o111)


def validate_executable_paths(paths, files):
    if (not isinstance(paths, list) or any(not isinstance(path, str) or path not in files for path in paths)
            or paths != sorted(set(paths))):
        raise ValueError('source_executable_paths_invalid')
    return paths


def snapshot(root, profile, image, proof):
    manifest_image(image, profile['image_repository'])
    if not proof or proof.get('image') != image or proof.get('profile_id') != profile['id']:
        raise ValueError('source_proof_required')
    files = source_files(root)
    hashes = {path:digest(text.encode()) for path,text in files.items()}
    if not hashes or hashes != proof.get('file_sha256'):
        raise ValueError('source_mismatch')
    commit = proof.get('base_commit')
    if commit is not None and not re.fullmatch('[0-9a-f]{40}', commit):
        raise ValueError('invalid_source_commit')
    result = {'base_commit':commit,'base_image':image,'files':files,'file_sha256':hashes,
              'profile_id':profile['id'],'affected_services':profile['affected_services'],'provenance_verified':True}
    paths = (validate_executable_paths(proof['executable_paths'], files) if 'executable_paths' in proof
             else source_executable_paths(root, files))
    if paths:
        result['executable_paths'] = paths
    result['id'] = digest(result)
    return result


def receipt_path(directory, profile, image):
    manifest_image(image, profile['image_repository'])
    return Path(directory) / (profile['service'] + '-' + image.rsplit(':', 1)[1] + '.json')


def source_hashes(files):
    return {name: digest(body.encode()) for name, body in files.items()}


def read_receipt(path, *, owner_uid=None):
    owner_uid = os.getuid() if owner_uid is None else owner_uid
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError('source_proof_not_trusted') from None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or info.st_mode & 0o022:
            raise ValueError('source_proof_not_trusted')
        proof = json.load(stream)
    if not isinstance(proof, dict) or proof.get('provenance_kind') != 'local_build_receipt':
        raise ValueError('source_proof_not_trusted')
    return proof


def verified_source(profile, image, proof):
    root = Path(proof['source_root'])
    if not root.is_absolute() or root.is_symlink():
        raise ValueError('source_root_invalid')
    return snapshot(root, profile, image, proof)


def pinned_source(directory, profile, image, *, owner_uid=None, writer_directory=None):
    path = receipt_path(directory, profile, image)
    proof = read_receipt(path, owner_uid=owner_uid)
    if proof is None:
        raise ValueError('source_proof_not_provisioned')
    if writer_directory is not None:
        # The same receipt store can have different absolute paths on the runner and the API node.
        writer_root = Path(writer_directory)
        if not writer_root.is_absolute():
            raise ValueError('source_root_invalid')
        try:
            relative = Path(proof['source_root']).relative_to(writer_root)
        except ValueError:
            raise ValueError('source_root_invalid') from None
        root = Path(directory) / relative
        if ('..' in relative.parts or not root.resolve().is_relative_to(Path(directory).resolve()) or
                any((Path(directory) / parent).is_symlink() for parent in (relative, *relative.parents))):
            raise ValueError('source_root_invalid')
        proof = {**proof, 'source_root': str(root)}
    return verified_source(profile, image, proof)
