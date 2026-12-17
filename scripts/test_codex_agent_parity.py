"""Compare plain launches against the shell launcher before persistent sessions."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

if __package__:
    from .test_codex_agent import LAUNCHER, LauncherFixture
else:
    from test_codex_agent import LAUNCHER, LauncherFixture


# Pin the reference so a future committed regression cannot change both sides of the comparison.
PLAIN_LAUNCHER_REVISION = "9466d49f5fed9e6b81b0b44e6680fdd8ded16d40"


FAKE_CODEX = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
keys = ("CODEX_BIN", "CODEX_HOME", "CODEX_REVIEW_SESSION", "HOME", "PATH", "OPENAI_BASE_URL",
        "OPENAI_API_KEY", "CODEX_API_KEY")
call = {"argv": sys.argv, "cwd": os.getcwd(), "install": "@INSTALL@",
        "env": {k: os.environ[k] for k in keys if k in os.environ}}
if args[:1] == ["exec"]:
    call["stdin"] = sys.stdin.buffer.read().hex()
with open(os.environ["STUB_TURNS"], "a", encoding="utf-8") as trace:
    print(json.dumps(call), file=trace)
if args == ["--version"]:
    print("codex-cli", Path(__file__).parent.name)
elif args == ["login", "status"]:
    print("Logged in using ChatGPT")
elif args[:1] == ["exec"]:
    Path(args[args.index("-o") + 1]).write_bytes(b"fake last message\n")
    os.write(1, b"fake stdout\n")
    os.write(2, b"fake stderr\n")
else:
    sys.exit(99)
"""


class PlainLaunchParityTests(LauncherFixture):
    @classmethod
    def setUpClass(cls):
        # A pre-fix launcher may live in a temporary scripts tree outside Git.
        for directory in (LAUNCHER.parent, Path.cwd()):
            git_root = subprocess.run(
                ["git", "-C", directory, "rev-parse", "--show-toplevel"],
                capture_output=True, text=True,
            )
            if git_root.returncode == 0:
                break
        else:
            raise RuntimeError("Run from the source checkout to locate the HEAD launcher")
        git = ["git", "-C", git_root.stdout.strip()]
        cls.head_files = {
            name: subprocess.check_output(
                [*git, "show", f"{PLAIN_LAUNCHER_REVISION}:scripts/agents/{name}"]
            )
            for name in ("codex-agent.sh", "mem-check.sh")
        }

    def setUp(self):
        super().setUp()
        oracle_dir = self.root / "head"
        oracle_dir.mkdir()
        for name, contents in self.head_files.items():
            script = oracle_dir / name
            script.write_bytes(contents)
            script.chmod(0o700)
        self.oracle = oracle_dir / "codex-agent.sh"

        # Restrict even version and login probes to the two synthetic CLIs.
        utilities = self.root / "utilities"
        utilities.mkdir()
        for name in ("python3", "awk", "cat", "dirname", "git", "grep", "sort", "tail",
                     "which", "memory_pressure", "sysctl", "df"):
            utility = shutil.which(name, path=self.env["PATH"])
            self.assertIsNotNone(utility, name)
            (utilities / name).symlink_to(utility)
        old, new = [self.root / version for version in ("0.9.0", "0.172.0")]
        for install in (old, new):
            install.mkdir()
            stub = install / "codex"
            stub.write_text(FAKE_CODEX.replace("@INSTALL@", install.name), encoding="utf-8")
            stub.chmod(0o700)
        self.env.update(
            HOME=str(self.root), PATH=os.pathsep.join(map(str, (old, new, utilities))),
            CODEX_BIN=str(old / "codex"), OPENAI_BASE_URL="https://unused.invalid",
        )
        self.auto_binary = str(new / "codex")
        self.prompt = "A prompt with spaces — 안녕\r\nsecond line".encode()
        self.prompt_file = "prompt.txt"
        (self.root / self.prompt_file).write_bytes(self.prompt)
        (self.root / "output schema.json").write_text("{}", encoding="utf-8")
        self.output_dir = self.root / "artifacts"
        self.output_dir.mkdir()
        self.work = "work tree"
        subprocess.run(["git", "init", "--quiet", self.work], cwd=self.root, env=self.env, check=True)
        self.out = "artifacts/last message"

    def observe(self, launcher, options):
        self.turns_file.unlink(missing_ok=True)
        for artifact in self.output_dir.iterdir():
            artifact.unlink()
        command = [launcher, "--model", "gpt-6.2-astra", "--effort", "high", "--cd", self.work,
                   "--prompt", self.prompt_file, "--out", self.out, *options]
        if "evaluator" in options:
            command[command.index("--model") + 1] = "gpt-6.2-sol"
            command[command.index("--effort") + 1] = "xhigh"
            if launcher == self.oracle:
                # Supply the current evaluator default to the shell that predates it.
                command += ["--max-threads", "1"]
        result = subprocess.run(command, cwd=self.root, env=self.env, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in self.turns_file.read_text(encoding="utf-8").splitlines()]
        files = {str(path.relative_to(self.root)): path.read_bytes() for path in self.output_dir.iterdir()}
        return calls, files, result.stdout, result.stderr

    def assert_matches_head(self, options, log=None, binary=None, install=None):
        expected = self.observe(self.oracle, options)
        calls, files, _, _ = expected
        turn, = [call for call in calls if call["argv"][1] == "exec"]
        self.assertEqual(turn["argv"][0], binary or self.env["CODEX_BIN"])
        if install is not None:
            self.assertEqual([call["install"] for call in calls], [install, install])
        self.assertEqual(turn["argv"][turn["argv"].index("-o") + 1], self.out)
        if "--schema" in options and options[options.index("--schema") + 1]:
            self.assertEqual(turn["argv"][turn["argv"].index("--output-schema") + 1],
                             options[options.index("--schema") + 1])
        self.assertEqual(turn["cwd"], str(self.root))
        self.assertEqual(bytes.fromhex(turn["stdin"]), self.prompt)
        expected_env = {key: self.env[key] for key in ("CODEX_HOME", "HOME", "PATH")}
        if "CODEX_BIN" in self.env:
            expected_env["CODEX_BIN"] = self.env["CODEX_BIN"] or self.auto_binary
        self.assertEqual(turn["env"], expected_env)
        out_file = (self.root / self.out).resolve().relative_to(self.root)
        log_file = (self.root / (log or self.out + ".log")).resolve().relative_to(self.root)
        self.assertEqual(files, {str(out_file): b"fake last message\n",
                                 str(log_file): b"fake stdout\nfake stderr\n"})
        argv = turn["argv"]
        sandbox = argv.index("-s")
        expected_argv = [*argv[:sandbox], "-c", "agents.enabled=false", "-c",
                         "features.multi_agent_v2=false", *argv[sandbox:]]
        actual = self.observe(LAUNCHER, options)
        actual_turn, = [call for call in actual[0] if call["argv"][1] == "exec"]
        self.assertEqual(actual_turn["argv"], expected_argv)
        turn["argv"] = expected_argv
        self.assertEqual(actual, expected)

    def test_plain_roles_match_head(self):
        log = "artifacts/explicit log"
        cases = (
            ("implementer", ["--role", "implementer", "--ephemeral", "--max-threads", "03"]),
            ("evaluator", ["--role", "evaluator", "--schema", "output schema.json", "--log", log]),
            ("ops", ["--role", "ops", "--add-dir", "./extra root", "--add-dir", "second root"]),
            ("ops-host", ["--role", "ops-host", "--ack-host-access"]),
            ("legacy", ["--sandbox", "workspace-write"]),
        )
        for name, options in cases:
            with self.subTest(name=name), patch.dict(self.env):
                if name == "legacy":
                    del self.env["CODEX_BIN"]
                    self.assert_matches_head(options, binary=self.auto_binary)
                else:
                    self.assert_matches_head(options, log if "--log" in options else None)

    def test_plain_auto_selected_binary_environment_matches_head(self):
        for incoming in ("absent", "empty"):
            with self.subTest(incoming=incoming):
                if incoming == "absent":
                    self.env.pop("CODEX_BIN", None)
                else:
                    self.env["CODEX_BIN"] = ""
                self.assert_matches_head(["--role", "implementer"], binary=self.auto_binary)

    def test_plain_empty_log_matches_head(self):
        self.assert_matches_head(["--role", "evaluator", "--log", ""])

    def test_plain_empty_schema_matches_head(self):
        self.assert_matches_head(["--role", "evaluator", "--schema", ""])

    def test_plain_binary_with_symlink_parent_matches_head(self):
        old = Path(self.env["CODEX_BIN"]).parent
        new = Path(self.auto_binary).parent
        (new / "child").mkdir()
        (old / "link").symlink_to(new / "child", target_is_directory=True)
        self.env["CODEX_BIN"] = str(old / "link" / ".." / "codex")
        self.assert_matches_head(["--role", "implementer"], install=new.name)

    def test_plain_symlinked_output_and_schema_match_head(self):
        (self.root / "linked artifacts").symlink_to(self.output_dir, target_is_directory=True)
        (self.root / "linked schema").symlink_to("output schema.json")
        self.out = "linked artifacts/last message"
        self.assert_matches_head(["--role", "evaluator", "--schema", "linked schema"])

    def test_plain_single_dash_prompt_filename_matches_head(self):
        self.prompt_file = "-brief.txt"
        (self.root / "prompt.txt").rename(self.root / self.prompt_file)
        self.assert_matches_head(["--role", "implementer"])


if __name__ == "__main__":
    unittest.main()
