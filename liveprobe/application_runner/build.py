"""추가 시험을 먼저 실행한 후 소스 변경·재시험·한 번의 최종 빌드."""
import json
import ast
from hashlib import sha256
import os
import re
import shutil
from pathlib import Path
from stat import S_ISDIR, S_ISREG
import uuid
from .profiles import digest, manifest_image, registered_manifest
from .source import BUILD_RECIPES, parse_patch, apply_changes
from .provenance import stage_source, validate_executable_paths

if __package__.startswith("liveprobe."):
    from ..app.application.regression_names import node_test_definitions
else:
    from app.application.regression_names import node_test_definitions


def test_command(profile, paths, *, node_names=()):
    language = profile['language']
    if language == 'node':
        if not paths or any(not p.startswith('test/') or not p.endswith('.js') for p in paths):
            raise ValueError('node_test_path_required')
        patterns = ['--test-name-pattern=^' + re.sub(r'([\\^$.*+?()\[\]{}|])', r'\\\1', name) + '$'
                    for name in node_names]
        return ['node','--test','--test-reporter=tap',*patterns,*sorted(paths)]
    if language == 'java':
        command = ['mvn', '-o', '-B', '-Dstyle.color=never']
        if paths:
            classes = [path.removeprefix('src/test/java/') for path in paths]
            command.append('-Dtest=' + ','.join(classes))
        return command + ['test']
    if language=='domain':return ['python','-B','/runner/unittest_harness.py']
    return ['python','-B','-m','pytest','-q','-p','no:cacheprovider','-o','junit_family=xunit1','--junitxml=/reports/pytest.xml','tests']


def final_manifest(inspection, repository):
    candidates = set()
    for value in inspection.get('RepoDigests', []):
        try:
            candidates.add(registered_manifest(value, repository))
        except ValueError:
            continue
    if len(candidates) != 1:
        raise ValueError('manifest_digest_not_observed')
    return candidates.pop()



class TestBuildFailure(ValueError):
    def __init__(self, code, tests):
        super().__init__(code)
        self.tests = tests


def changed_test_ids(old,new,language):
    def ids(text):
        if language in ('python','domain'):
            result={}
            tree=ast.parse(text)
            for cls in tree.body:
                if isinstance(cls,(ast.FunctionDef,ast.AsyncFunctionDef)) and cls.name.startswith('test_'):
                    result[cls.name]=ast.dump(cls,include_attributes=False)
                if isinstance(cls,ast.ClassDef):
                    for node in cls.body:
                        if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name.startswith('test_'):
                            result[cls.name+'::'+node.name]=ast.dump(node,include_attributes=False)
            return result
        if language=='node':
            return node_test_definitions(text)
        return {m[1]:m[0] for m in re.finditer(r'@Test\b[\s\S]*?void\s+(\w+)\s*\([^)]*\)[\s\S]*?(?=@Test\b|\Z)',text)}
    previous=ids(old);current=ids(new)
    return sorted(name for name,body in current.items() if previous.get(name)!=body)


def cleanup_workspace(workspace,cleanup_root,proof_file=None):
    from .worker import durable_write
    status={'path':str(workspace.resolve())}
    if proof_file:
        status.update(status='retained',reason='provenance_source_reference',proof_file=str(Path(proof_file).resolve()))
    else:
        try:
            owner=workspace/'.application-owner'
            owned=not workspace.is_symlink() and not owner.is_symlink() and owner.read_text()==workspace.name
        except OSError:owned=False
        if not owned:status.update(status='unresolved',reason='workspace_ownership_mismatch')
        else:
            try:shutil.rmtree(workspace);status.update(status='removed',reason='no_provenance_reference')
            except OSError:status.update(status='unresolved',reason='workspace_cleanup_failed')
    durable_write(Path(cleanup_root)/(workspace.name+'.json'),{'workspace':status})


def _raise_scan_error(error):
    raise error


class Builder:
    def __init__(self, workspace_root, transport, provenance_root=None, profiles=None, *, shared_provenance=False):
        self.workspace_root=Path(workspace_root)
        self.provenance_root=Path(provenance_root) if provenance_root else self.workspace_root/'provenance'
        self.transport=transport
        self.profiles=profiles or {}
        self.shared_provenance = shared_provenance
        self.observe=lambda phase,file=None: None

    def run(self, source, patch, profile):
        from .worker import durable_write
        workspace=self.workspace_root/('application-'+uuid.uuid4().hex)
        workspace.mkdir(mode=0o700,parents=True)
        (workspace/'.application-owner').write_text(workspace.name)
        retained={'proof':None}
        try:
            return self._run(source,patch,profile,workspace,retained)
        finally:cleanup_workspace(workspace,self.workspace_root/'cleanup',retained['proof'])

    @staticmethod
    def assert_tree(workspace, expected_hashes):
        # Match every file in the build context, including names excluded by snapshot discovery.
        observed = 0
        owner_hash = digest(workspace.name.encode())
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        buffer = bytearray(8 * 1024)
        content = memoryview(buffer)
        try:
            for directory, subdirs, files, fd in os.fwalk(workspace, follow_symlinks=False,
                                                           onerror=_raise_scan_error):
                if any(not S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode) for name in subdirs):
                    raise ValueError('source_tree_changed')
                relative = os.path.relpath(directory, workspace)
                prefix = '' if relative == '.' else relative + '/'
                for name in files:
                    path = prefix + name
                    marker = path == '.application-owner'
                    expected = owner_hash if marker else expected_hashes.get(path)
                    if expected is None:
                        raise ValueError('source_tree_changed')
                    with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb', buffering=0) as file:
                        if not S_ISREG(os.fstat(file.fileno()).st_mode):
                            raise ValueError('source_tree_changed')
                        checksum = sha256()
                        while length := file.readinto(buffer):
                            checksum.update(content[:length])
                    if checksum.hexdigest() != expected:
                        raise ValueError('source_tree_changed')
                    observed += not marker
        except (ValueError, OSError):
            raise ValueError('source_tree_changed') from None
        if observed != len(expected_hashes):
            raise ValueError('source_tree_changed')

    def _run(self, source, patch, profile, workspace, retained):
        if not source.get('provenance_verified') or source['profile_id'] != profile['id']:
            raise ValueError('source_unverified')
        if patch['source_snapshot_id'] != source['id'] or patch['diff_sha256'] != digest(patch['diff'].encode()):
            raise ValueError('patch_snapshot_mismatch')
        source_hashes = {}
        for name,text in source['files'].items():
            contents = text.encode('utf-8')
            source_hash = digest(contents)
            if source_hash != source['file_sha256'][name]:
                raise ValueError('source_mismatch')
            source_hashes[name] = source_hash
        executable_paths = validate_executable_paths(source.get('executable_paths', []), source_hashes)
        stage_source(workspace, source['files'], executable_paths=executable_paths, private=True)
        changes=parse_patch(patch['diff'],workspace,profile['test_root'],allow_scrubbed_context=True)
        if BUILD_RECIPES.intersection(changes):
            raise ValueError('build_recipe_patch_forbidden')
        from .reports import test_file
        added=patch.get('tests_added',[])
        if not added or len(set(added))!=len(added):raise ValueError('added_regression_required')
        files=sorted({test_file(identifier,profile['language']) for identifier in added})
        if any(name not in changes or not name.startswith(profile['test_root']+'/') for name in files):
            raise ValueError('added_regression_required')
        for identifier in added:
            file=test_file(identifier,profile['language'])
            name=identifier.split('#',1)[1] if profile['language']=='java' else identifier.split('::',1)[1]
            if name not in changed_test_ids(source['files'].get(file,''),changes[file],profile['language']):
                raise ValueError('added_test_method_required')
        modes=['trade','delivery','business'] if profile['language']=='domain' else [None]
        apply_changes(workspace,changes,True,profile['test_root'])
        changes_hashes = {path: digest(text.encode()) for path, text in changes.items()}
        expected_before = {**source_hashes, **{path: sha for path, sha in changes_hashes.items()
                                               if path.startswith(profile['test_root'] + '/')}}
        self.assert_tree(workspace,expected_before)
        self.observe('reproduce')
        before=[]
        for mode in modes:
            selected={**profile,'mode':mode} if mode else profile
            try:report=self.transport.tests(workspace,selected,'before',added)
            finally:self.assert_tree(workspace,expected_before)
            before.append(report)
        for report in before:
            self.validate_report(report,added,phase='before',regression_ids=None)
        # Runtime test errors count only when the exact added ID was observed;
        # collection/config failures have no matching rows and fail validation.
        if not all(r['exit_code']==1 and r['failed']+r.get('errors',0)>0 for r in before):
            raise ValueError('before_not_reproduced')
        apply_changes(workspace,changes,False,profile['test_root'],on_write=lambda path:self.observe('edit_file',path))
        expected_after = {**source_hashes, **changes_hashes}
        self.assert_tree(workspace,expected_after)
        self.observe('regression')
        after=[]
        for mode in modes:
            selected={**profile,'mode':mode} if mode else profile
            try:report=self.transport.tests(workspace,selected,'after',added)
            finally:self.assert_tree(workspace,expected_after)
            after.append(report)
        for report in after:
            self.validate_report(report,added,phase='after',regression_ids=None)
        after_passed = all(r['exit_code']==0 and r['failed']==0 and not r.get('errors',0) for r in after)
        reports={'before':before,'after':after,'modes':modes}
        tests={'before_failed':True,'after_passed':after_passed,'regression_executed':True,
               'total':sum(r['total'] for r in after),'failed':sum(r['failed']+r.get('errors',0) for r in after),
               'executed_tests':[t for r in before+after for t in r['executed_tests']],
               'report_sha256':digest(reports)}
        if not after_passed:
            raise TestBuildFailure('after_not_passed',tests)
        self.assert_tree(workspace,expected_after)
        tree=digest(expected_after)
        from .image_build import write_build_receipts
        from .provenance import read_receipt, receipt_path

        receipt_error = None

        def record(receipt):
            nonlocal receipt_error
            self.assert_tree(workspace, expected_after)
            image = manifest_image(receipt['image'], profile['image_repository'])
            if not receipt.get('manifest_observed') or receipt['source_tree_sha256'] != tree:
                raise ValueError('build_receipt_mismatch')
            proofpath = receipt_path(self.provenance_root, profile, image)
            try:
                write_build_receipts(self.provenance_root, self.profiles, profile, image, workspace,
                                     expected_after, copy=self.shared_provenance)
            except Exception as exc:
                receipt_error = exc
                raise
            finally:
                saved = read_receipt(proofpath)
                if saved and Path(saved['source_root']) == workspace.resolve():
                    retained['proof'] = str(proofpath.resolve())

        try:
            self.observe('build')
            receipt = self.transport.build(workspace, profile, tree, record=record)
        except Exception as exc:
            if exc is receipt_error:
                raise
            # Keep test proof distinct from a successful artifact receipt.
            code = str(exc) if isinstance(exc,ValueError) and re.fullmatch(r'[a-z][a-z0-9_]{1,100}', str(exc)) else 'runner_execution_failed'
            raise TestBuildFailure(code,tests) from None
        integrity={'status':'fixed_source_plus_exact_patch',
                   'before_file_sha256':expected_before,
                   'after_file_sha256':expected_after}
        (workspace/'.application-receipt.json').write_text(json.dumps({'tests':reports,'build':receipt,
            'source_integrity':integrity,'semantic_adequacy':'not_assessed'},ensure_ascii=False))
        return {'ok':True,'tests':tests,
                'artifact':{'image':receipt['image'],'source_snapshot_id':source['id'],'diff_sha256':patch['diff_sha256'],
                'source_tree_sha256':tree,'build_receipt_sha256':digest(receipt)},'error':None}

    @staticmethod
    def validate_report(report,added,phase=None,regression_ids=None):
        if not isinstance(report.get('total'),int) or report['total']<1:
            raise ValueError('empty_test_report')
        rows=report.get('executed_tests',[])
        # Legacy helper callers may describe a filename+method map, but native
        # pipeline always supplies canonical IDs, never filename-only evidence.
        expected=[file+'::'+name.replace('.','::') for file,names in regression_ids.items() for name in names] if regression_ids else added
        canonical=all('::' in identifier or '#' in identifier for identifier in expected)
        if not canonical:
            if not set(added).issubset({r.get('file') for r in rows if r.get('status') in ('passed','failed','error')}):
                raise ValueError('regression_not_executed')
            selected=[r for r in rows if r.get('file') in added]
        else:
            selected=[]
            for identifier in expected:
                matching=[r for r in rows if r.get('id')==identifier and r.get('phase')==phase]
                if not matching:
                    raise ValueError('regression_id_not_executed' if regression_ids else 'regression_not_executed')
                if len(matching)!=1:raise ValueError('duplicate_test_id')
                selected.extend(matching)
        if phase=='before' and not all(r.get('status') in ('failed','error') for r in selected):raise ValueError('regression_not_failed')
        if phase=='after' and not all(r.get('status')=='passed' for r in selected):raise ValueError('regression_not_passed')
