"""경로, 이미지와 소스 대조, 엄격 patch 회귀."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from liveprobe.application_runner.profiles import Registry, digest, manifest_image


class SourceTests(unittest.TestCase):
    def test_source_snapshot_matches_manifest_and_stack_paths(self):
        try:
            from liveprobe.application_runner.source import safe_path, snapshot, map_stack
        except ImportError:
            self.fail('소스 대조 구현이 없습니다')
        p = Registry(ROOT).get('trade-member')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root/'src/samsung_domain').mkdir(parents=True)
            (root/'src/samsung_domain/api.py').write_text('answer = 1\n')
            files = {'src/samsung_domain/api.py': digest(b'answer = 1\n')}
            image = 'liveprobe/samsung-domain@sha256:'+'a'*64
            proof = {'image':image, 'profile_id':p['id'], 'file_sha256':files, 'base_commit':None}
            actual = snapshot(root, p, image, proof)
            self.assertTrue(actual['provenance_verified'])
            self.assertEqual(map_stack('/opt/samsung-domain/src/samsung_domain/api.py:99', p, actual), 'src/samsung_domain/api.py')
            with self.assertRaises(ValueError):
                map_stack('/app/src/samsung_domain/api.py:99', p, actual)
            (root/'src/samsung_domain/api.py').write_text('answer = 2\n')
            with self.assertRaisesRegex(ValueError, 'source_mismatch'):
                snapshot(root, p, image, proof)
            for path in ('../x.py','/x.py','a/../../x.py','x\\y.py','.env','x.env','auth.json','google_oauth.json',
                         'secret/a.sql','private/key.toml','x.pem','x.key','x.crt','dump.sql',
                         'target/Generated.java','node_modules/module.js','lib/__pycache__/app.py'):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    safe_path(root, path)
            (root/'link.py').symlink_to(root/'src/samsung_domain/api.py')
            with self.assertRaises(ValueError):
                safe_path(root, 'link.py')
            for path in ('schema.sql','index.html','requirements.lock','pyproject.toml',
                         'auth.py','tests/conftest.py','private/Token.java','oauth/credential.js',
                         'config/authorization.properties','auth/oauth-mappings.xml'):
                self.assertEqual(safe_path(root,path), root/path)
        with self.assertRaises(ValueError):
            manifest_image('sha256:'+'a'*64)

    def test_patch_adds_test_then_code_without_shell_or_fuzzy_apply(self):
        try:
            from liveprobe.application_runner.source import parse_patch, apply_changes
        except ImportError:
            self.fail('격리 patch 구현이 없습니다')
        diff = '--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n--- /dev/null\n+++ b/tests/test_fix.py\n@@ -0,0 +1 @@\n+assert value == 2\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root/'app.py').write_text('value = 1\n')
            changes = parse_patch(diff, root, 'tests')
            self.assertEqual(set(changes), {'app.py','tests/test_fix.py'})
            apply_changes(root, changes, tests_only=True, test_root='tests')
            self.assertEqual((root/'app.py').read_text(), 'value = 1\n')
            self.assertTrue((root/'tests/test_fix.py').exists())
            apply_changes(root, changes, tests_only=False, test_root='tests')
            self.assertEqual((root/'app.py').read_text(), 'value = 2\n')
            with self.assertRaises(ValueError):
                parse_patch(diff.replace('value = 1','value = 9'),root,'tests')
            with self.assertRaises(ValueError):
                parse_patch(diff.replace('app.py','../app.py'),root,'tests')

    def test_discovery_admits_code_in_credential_named_paths_and_blocks_secret_files(self):
        from liveprobe.application_runner.source import source_files

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'private').mkdir()
            (root / 'config').mkdir()
            original = 'token = "synthetic-auth-value"\n'
            (root / 'private/Auth.py').write_text(original)
            (root / 'config/authorization.properties').write_text('enabled=true\n')
            for path in ('.env', 'private/config.env', 'google_oauth.json', 'client_secret_example.json',
                         'access_token.txt', 'server.key', 'server.crt'):
                (root / path).write_bytes(b'\xff')
            self.assertEqual(source_files(root), {
                'private/Auth.py': original,
                'config/authorization.properties': 'enabled=true\n',
            })

            (root / 'private/Auth.py').write_text('-----BEGIN PRIVATE KEY-----\nsynthetic-material\n')
            with self.assertRaisesRegex(ValueError, '^sensitive_source_content$'):
                source_files(root)

    def test_patch_cannot_introduce_a_credential_between_existing_lines(self):
        from liveprobe.application_runner.source import parse_patch

        original = 'password =\n# separator\n"synthetic-value"\n'
        diff = ('--- a/auth.py\n+++ b/auth.py\n@@ -1,3 +1,2 @@\n'
                ' password =\n-# separator\n "synthetic-value"\n')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'auth.py').write_text(original)
            with self.assertRaisesRegex(ValueError, '^sensitive_patch_content$'):
                parse_patch(diff, root, 'tests')

    def test_scrubbed_patch_cannot_detach_a_credential_from_its_label(self):
        from liveprobe.application_runner.source import parse_patch

        original = 'password =\n    "synthetic-value"\nvalue = 1\n'
        diff = ('--- a/auth.py\n+++ b/auth.py\n@@ -1 +1 @@\n'
                '-password =\n+public_label =\n')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'auth.py').write_text(original)
            with self.assertRaisesRegex(ValueError, '^sensitive_patch_content$'):
                parse_patch(diff, root, 'tests', allow_scrubbed_context=True)

    def test_displaced_hunk_requires_one_exact_source_anchor(self):
        from liveprobe.application_runner.source import parse_patch

        diff = '--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def calculate():\n-    return 1\n+    return 2\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            original = 'prefix = 0\ndef calculate():\n    return 1\n'
            (root/'app.py').write_text(original)
            self.assertEqual(parse_patch(diff, root, 'tests'), {'app.py': original.replace('return 1', 'return 2')})
            for text in (original.replace('return 1', 'return 3'), original + original):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'patch_context_mismatch'):
                    (root/'app.py').write_text(text)
                    parse_patch(diff, root, 'tests')

    def test_scrubbed_context_preserves_original_and_requires_a_unique_displaced_anchor(self):
        from liveprobe.application_runner.source import parse_patch

        diff = ('--- a/app.properties\n+++ b/app.properties\n@@ -1,2 +1,2 @@\n'
                ' password=[정제됨]\n-value=1\n+value=2\n')
        original = 'other=0\npassword=${SYNTHETIC_DB_PASSWORD}\nvalue=1\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root / 'app.properties'
            path.write_text(original)
            expected = {'app.properties': original.replace('value=1', 'value=2')}
            self.assertEqual(parse_patch(diff, root, 'tests', allow_scrubbed_context=True), expected)

            removal = diff.replace(' password=[정제됨]\n', '-password=[정제됨]\n+password=\n')
            wrong_context = diff.replace(' password=', ' passwd=')
            raw_context = diff.replace('[정제됨]', '${SYNTHETIC_DB_PASSWORD}')
            for invalid, reason in ((removal, 'patch_touches_sanitized_line'),
                                    (wrong_context, 'patch_context_mismatch'),
                                    (raw_context, 'patch_context_mismatch')):
                with self.subTest(diff=invalid), self.assertRaisesRegex(ValueError, f'^{reason}$'):
                    parse_patch(invalid, root, 'tests', allow_scrubbed_context=True)

            path.write_text(original + 'password=${OTHER_DB_PASSWORD}\nvalue=1\n')
            with self.assertRaisesRegex(ValueError, 'patch_context_mismatch'):
                parse_patch(diff, root, 'tests', allow_scrubbed_context=True)

    def test_lf_patch_preserves_untouched_crlf_lines(self):
        from liveprobe.application_runner.source import apply_changes, parse_patch

        diff = ('--- a/app.py\n+++ b/app.py\n@@ -2,3 +2,3 @@\n'
                ' # Keep this comment\n-value = 1\n+value = 2\n \n')
        original = b'prefix = 0\r\n# Keep this comment\r\nvalue = 1\r\n\r\nfinal = 3\r\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root / 'app.py'
            path.write_bytes(original)
            changes = parse_patch(diff, root, 'tests', allow_scrubbed_context=True)
            apply_changes(root, changes, tests_only=False, test_root='tests')
            self.assertEqual(path.read_bytes(), original.replace(b'value = 1\r\n', b'value = 2\n'))

    def test_patch_preserves_multiline_redactions_and_full_source_line_numbers(self):
        from liveprobe.app.application.safety import scrub_source
        from liveprobe.application_runner.source import apply_changes, parse_patch

        name = 'private/api_key.py'
        header = '# Long source stays line-addressable.\r\n' * 3000
        original = (header + 'token = """synthetic-first\r\nsynthetic-second""".strip()\r\n'
                    '# Bearer\r\nsynthetic-bearer-value\r\nvalue=1\r\n')
        hashes = {name: digest(original.encode())}
        source = scrub_source({'files': {name: original}, 'file_sha256': hashes})
        sanitized = ('token = [정제됨]\r\n[정제됨].strip()\r\n'
                     '# Bearer\r\n[정제됨]\r\nvalue=1\r\n')
        self.assertEqual(source['files'], {name: header + sanitized})
        self.assertEqual(source['file_sha256'], hashes)
        self.assertEqual(scrub_source(source), source)

        context = ''.join(f' {line}\n' for line in sanitized.splitlines()[:-1])
        diff = (f'--- a/{name}\n+++ b/{name}\n@@ -3001,5 +3001,5 @@\n{context}'
                '-value=1\n+value=2\n')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root / name
            path.parent.mkdir()
            path.write_bytes(original.encode())
            changes = parse_patch(diff, root, 'tests', allow_scrubbed_context=True)
            apply_changes(root, changes, tests_only=False, test_root='tests')
            self.assertEqual(path.read_bytes(), original.replace('value=1\r\n', 'value=2\n').encode())

    def test_source_redaction_consumes_escaped_credentials(self):
        from liveprobe.app.application.safety import scrub_source_text

        self.assertEqual(
            scrub_source_text(r'token = "synthetic \"escaped\" value".strip()' + '\n'),
            'token = [정제됨].strip()\n',
        )

    def test_source_redaction_consumes_unquoted_bearer_header_value(self):
        from liveprobe.app.application.safety import scrub_source_text

        self.assertEqual(
            scrub_source_text('Authorization: Bearer synthetic-bearer-value\nvalue=1\n'),
            'Authorization: [정제됨]\nvalue=1\n',
        )

if __name__ == '__main__':
    unittest.main()
