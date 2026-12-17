"""Parent image provenance guards; Docker command fixtures are not workload evidence."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


def module():
    spec = importlib.util.spec_from_file_location('build_targets', Path(__file__).with_name('p18-build-targets.py'))
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class BuildGuards(unittest.TestCase):
    def test_pin_local_runtime_uses_verified_image_id(self):
        m = module()
        image_id = 'sha256:' + 'a' * 64
        host = SimpleNamespace(invoke=Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps([{'Id': image_id}]))))
        tag, receipt = m.pin_local_runtime(host, 'inventory', 'local/inventory@sha256:' + 'b' * 64)
        self.assertEqual(receipt['image_id'], image_id)
        self.assertEqual(tag, 'liveprobe/inventory:p18-runtime-' + 'a' * 64)
        self.assertEqual(host.invoke.call_args_list[1].args[0], ['image', 'tag', image_id, tag])

    def test_changed_local_alias_is_rejected(self):
        m = module()
        def invoke(argv, **kwargs):
            image_id = 'sha256:' + ('a' if argv[-1] == 'local/inventory:base' else 'b') * 64
            return SimpleNamespace(returncode=0, stdout=json.dumps([{'Id': image_id}]))

        with self.assertRaisesRegex(RuntimeError, 'identity'):
            m.pin_local_runtime(SimpleNamespace(invoke=invoke), 'inventory', 'local/inventory:base')


if __name__ == '__main__':
    unittest.main()
