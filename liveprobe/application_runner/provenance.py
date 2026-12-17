"""Read and publish durable Application source receipts."""
import os
from pathlib import Path
import shutil
import tempfile

if __package__.startswith('liveprobe.'):
    from ..app.application.source_proof import (pinned_source, read_receipt, receipt_path, sensitive_source_content,
                                                 source_executable_paths, source_hashes, validate_executable_paths,
                                                 verified_source)
else:
    from app.application.source_proof import (pinned_source, read_receipt, receipt_path, sensitive_source_content,
                                              source_executable_paths, source_hashes, validate_executable_paths,
                                              verified_source)
from .source import safe_path, source_files


def provenance_directory(configured=None):
    return Path(configured or os.environ.get('APPLICATION_PROVENANCE_DIR') or
                Path.home() / '.local/state/liveprobe/application/provenance').absolute()


def source_recipe(profile):
    return (profile['image_repository'], profile['source_root'],
            tuple(sorted(profile.get('source_overlay', {}).items())))


def record_equivalent_receipts(directory, profiles, profile, image, proof):
    for other in profiles.values():
        if other['service'] != profile['service'] and source_recipe(other) == source_recipe(profile):
            record_receipt(directory, other, image, proof['source_root'], proof['file_sha256'],
                           copy=False, executable_paths=proof.get('executable_paths'))


def stage_source(root, files, *, executable_paths=(), private=False):
    root = Path(root).resolve()
    executable = set(executable_paths)
    directory_mode, file_mode = (0o700, 0o600) if private else (0o755, 0o644)
    for name, body in files.items():
        path = safe_path(root, name)
        if sensitive_source_content(name, body):
            raise ValueError('sensitive_source_content')
        path.parent.mkdir(mode=directory_mode, parents=True, exist_ok=True)
        for parent in path.parents:
            if parent == root:
                break
            parent.chmod(directory_mode)
        with path.open('x', encoding='utf-8', newline='') as stream:
            mode = directory_mode if name in executable else file_mode
            os.fchmod(stream.fileno(), mode)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())


def record_receipt(directory, profile, image, root, hashes, *, copy=True, executable_paths=None):
    """Keep the first valid receipt even when builds finish concurrently."""
    from .worker import durable_write

    path = receipt_path(directory, profile, image)
    root = Path(root).resolve()
    files = source_files(root)
    if not hashes or source_hashes(files) != hashes:
        raise ValueError('source_mismatch')
    paths = (source_executable_paths(root, files) if executable_paths is None
             else validate_executable_paths(executable_paths, files))

    def existing(proof):
        source = verified_source(profile, image, proof)
        if source['file_sha256'] != hashes or source.get('executable_paths', []) != paths:
            raise ValueError('existing_proof_mismatch')
        return path, proof

    proof = read_receipt(path)
    if proof is not None:
        return existing(proof)
    retained = None
    if copy:
        snapshots = path.parent / 'sources'
        snapshots.mkdir(mode=0o700, parents=True, exist_ok=True)
        retained = Path(tempfile.mkdtemp(prefix=profile['service'] + '-', dir=snapshots))
        root = retained
    proof = {
        'image': image, 'profile_id': profile['id'], 'base_commit': None, 'file_sha256': hashes,
        'source_root': str(root), 'provenance_kind': 'local_build_receipt', 'executable_paths': paths,
    }
    try:
        if retained:
            stage_source(root, files, private=True)
            directories = [name for name, _, _ in os.walk(root, topdown=False)]
            for name in [*directories, snapshots]:
                fd = os.open(name, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        durable_write(path, proof, replace=False)
    except FileExistsError:
        if retained:
            shutil.rmtree(retained)
        return existing(read_receipt(path))
    except Exception:
        # A directory sync failure can occur after the proof has been published.
        if retained and not path.exists():
            shutil.rmtree(retained)
        raise
    return path, proof
