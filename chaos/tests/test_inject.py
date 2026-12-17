"""MVP-0 injection contract tests; kubectl is replaced, no cluster calls."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

INJECT = Path(__file__).resolve().parents[1] / "inject.sh"


class InjectTests(unittest.TestCase):
    def test_legacy_launcher_refuses_both_families_before_kubectl(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            kubectl = root / "kubectl"
            kubectl.write_text('#!/bin/sh\ntouch "$KUBECTL_LOG"\n')
            kubectl.chmod(0o755)
            log = root / "touched"
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", KUBECTL_LOG=str(log))
            for family in ("family1", "family4"):
                run = subprocess.run(["bash", str(INJECT), family], env=env, capture_output=True, text=True)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("legacy fault injection is disabled", run.stderr)
            self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
