"""Verify one-shot and persistent launches with synthetic auth and stub commands.

Run with `python3 -B scripts/test_codex_agent.py -v` to check the memory report,
launch decisions, and existing launcher guards without starting a model.
"""

from datetime import datetime
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import unittest


LAUNCHER = Path(__file__).resolve().parent / "agents" / "codex-agent.sh"
MEMORY_CHECK = LAUNCHER.with_name("mem-check.sh")
REVIEW = LAUNCHER.with_name("review.sh")
THREAD_ID = "019b3dd9-51ac-7000-a341-7908b5f7e523"


FAKE_CODEX = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
if "STUB_BINARY_TRACE" in os.environ:
    with open(os.environ["STUB_BINARY_TRACE"], "a") as trace:
        print(json.dumps([str(Path(__file__).parent), args]), file=trace)
if "STUB_HOME_TRACE" in os.environ:
    with open(os.environ["STUB_HOME_TRACE"], "a") as trace:
        print(json.dumps([args, os.environ.get("CODEX_HOME"), os.getcwd()]), file=trace)
if "STUB_REGISTRY_RECORD" in os.environ:
    record = json.loads(Path(os.environ["STUB_REGISTRY_RECORD"]).read_text())
    with open(os.environ["STUB_OBSERVATIONS"], "a") as observations:
        print(json.dumps([args, record]), file=observations)
if args == ["--version"] and "STUB_VERSION_RELEASE" in os.environ:
    deadline = time.monotonic() + 10
    while not Path(os.environ["STUB_VERSION_RELEASE"]).exists():
        if time.monotonic() >= deadline:
            sys.exit(98)
        time.sleep(0.02)
if args == ["--version"]:
    print("codex-cli", Path(__file__).parent.name)
    sys.exit(0)
if args == ["login", "status"]:
    print(os.environ.get("STUB_LOGIN_STATUS", "Logged in using ChatGPT"))
    sys.exit(0)
if args[:1] != ["exec"]:
    sys.exit(99)
with open(os.environ["STUB_CODEX_EXEC_CALLS"], "a") as calls:
    calls.write("exec\\n")
with open(os.environ["STUB_TURNS"], "a") as turns:
    turn = {"argv": args, "cwd": os.getcwd(), "prompt": sys.stdin.read()}
    if "--output-schema" in args:
        turn["schema"] = Path(args[args.index("--output-schema") + 1]).read_text(encoding="utf-8")
    print(json.dumps(turn), file=turns)
if "STUB_STDERR_EVENT" in os.environ:
    print(os.environ["STUB_STDERR_EVENT"], file=sys.stderr)
if "STUB_STDOUT_NOISE" in os.environ:
    print(os.environ["STUB_STDOUT_NOISE"])
if "--json" in args and os.environ.get("STUB_THREAD_ID"):
    print(json.dumps({"type": "thread.started", "thread_id": os.environ["STUB_THREAD_ID"]}))
if "STUB_RELEASE_FILE" in os.environ:
    deadline = time.monotonic() + 10
    while not Path(os.environ["STUB_RELEASE_FILE"]).exists():
        if time.monotonic() >= deadline:
            sys.exit(98)
        time.sleep(0.02)
if "-o" in args:
    Path(args[args.index("-o") + 1]).write_text("fake result\\n")
sys.exit(int(os.environ.get("STUB_CODEX_STATUS", "0")))
"""


class LauncherFixture(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = root = Path(temp_dir.name).resolve()
        (root / "auth.json").write_text('{"auth_mode":"chatgpt"}', encoding="utf-8")
        prompt = root / "prompt.txt"
        prompt.touch()
        self.probe_calls = root / "probe-calls"
        self.codex_exec_calls = root / "codex-exec-calls"
        self.turns_file = root / "turns.jsonl"
        bin_dir = root / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "codex"
        stub.write_text(FAKE_CODEX, encoding="utf-8")
        stub.chmod(0o700)
        self.write_stub(
            bin_dir / "memory_pressure",
            'printf "%s\\n" memory_pressure >> "$STUB_PROBE_CALLS"\n'
            '[[ $# == 1 && $1 == -Q ]] || exit 99\n'
            'printf "%s\\n" "$STUB_MEMORY_PRESSURE"\n'
            'exit "$STUB_MEMORY_PRESSURE_STATUS"\n',
        )
        self.write_stub(
            bin_dir / "sysctl",
            'printf "%s\\n" sysctl >> "$STUB_PROBE_CALLS"\n'
            '[[ $# == 1 && $1 == vm.swapusage ]] || exit 99\n'
            'printf "%s\\n" "$STUB_SWAP_USAGE"\n',
        )
        self.write_stub(
            bin_dir / "df",
            'printf "%s\\n" df >> "$STUB_PROBE_CALLS"\n'
            '[[ $# == 2 && $1 == -Pk && $2 == / ]] || exit 99\n'
            "printf '%s\\n' 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
            'printf "/dev/disk1 31457280 10485760 %s 33%% /\\n" "$STUB_DISK_FREE_KIB"\n',
        )

        self.env = {
            key: value for key, value in os.environ.items()
            if key not in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_REVIEW_SESSION")
            and not key.startswith(("MEM_CHECK_", "STUB_"))
        }
        self.env.update(
            PATH=os.pathsep.join((str(bin_dir), os.environ.get("PATH", os.defpath))),
            CODEX_HOME=str(root),
            CODEX_BIN=str(stub),
            STUB_PROBE_CALLS=str(self.probe_calls),
            STUB_CODEX_EXEC_CALLS=str(self.codex_exec_calls),
            STUB_TURNS=str(self.turns_file),
            STUB_THREAD_ID=THREAD_ID,
            STUB_MEMORY_PRESSURE_STATUS="0",
            **self.host_memory(49, 1024, 20),
        )
        self.command = [
            str(LAUNCHER), "--model", "gpt-6.2-astra", "--effort", "high", "--cd", str(root),
            "--prompt", str(prompt), "--out", str(root / "out.txt"),
        ]

    @staticmethod
    def write_stub(path, script):
        path.write_text(f"#!/bin/bash\n{script}", encoding="utf-8")
        path.chmod(0o700)
        return path

    @staticmethod
    def host_memory(free_pct, swap_free_mib, disk_free_gib):
        return {
            "STUB_MEMORY_PRESSURE": f"System-wide memory free percentage: {free_pct}%",
            "STUB_SWAP_USAGE": (
                f"vm.swapusage: total = 10240.00M used = {10240 - swap_free_mib:.2f}M "
                f"free = {swap_free_mib:.2f}M (encrypted)"
            ),
            "STUB_DISK_FREE_KIB": str(int(disk_free_gib * 1024 ** 2)),
        }

    def run_command(self, command, *, cwd=None, **env):
        return subprocess.run(
            command, cwd=cwd, env={**self.env, **env},
            capture_output=True, text=True, check=False, timeout=10,
        )

    def launch(self, *options, print_args=True, **env):
        args = [*self.command, *options]
        if print_args:
            args.append("--print-args")
        return self.run_command(args, **env)

    def use_fake_installs(self, *installs):
        # Discovery may run every codex on PATH. Expose only the synthetic installs.
        utilities = self.root / "utilities"
        utilities.mkdir()
        for name in ("python3", "awk", "cat", "dirname", "grep", "sort", "tail", "which",
                     "mktemp", "rm", "git", "memory_pressure", "sysctl", "df"):
            utility = shutil.which(name, path=self.env["PATH"])
            self.assertIsNotNone(utility, name)
            (utilities / name).symlink_to(utility)
        del self.env["CODEX_BIN"]
        self.env["PATH"] = os.pathsep.join(map(str, (*installs, utilities)))


class CodexAgentTests(LauncherFixture):
    def test_defaults(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        args = shlex.split(result.stdout)
        self.assertEqual(args[args.index("agents.max_threads=8") - 1], "-c")
        self.assertNotIn("--ephemeral", args)

    def test_custom_thread_limit_and_ephemeral(self):
        for value, expected in (("1", "1"), ("12", "12"), ("16", "16"), ("08", "8")):
            with self.subTest(value=value):
                result = self.launch("--max-threads", value, "--ephemeral")
                self.assertEqual(result.returncode, 0, result.stderr)
                args = shlex.split(result.stdout)
                self.assertEqual(args[args.index(f"agents.max_threads={expected}") - 1], "-c")
                self.assertIn("--ephemeral", args)

    def test_invalid_thread_limit(self):
        for value in ("0", "17", "-1", "1.5", "eight", "999999999999999999999"):
            with self.subTest(value=value):
                result = self.launch("--max-threads", value)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("--max-threads must be an integer from 1 to 16", result.stderr)

    def test_evaluator_refuses_extra_threads_before_codex(self):
        trace = self.root / "thread-policy-trace"
        result = self.launch("--role", "evaluator", "--model", "gpt-6.2-sol", "--effort", "xhigh",
                             "--max-threads", "2", STUB_BINARY_TRACE=str(trace))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--max-threads 1", result.stderr)
        self.assertFalse(trace.exists())

    def test_forbidden_model_and_effort_refused_before_codex_discovery(self):
        git = self.run_command(["git", "init", "--quiet", self.root])
        self.assertEqual(git.returncode, 0, git.stderr)
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        trace = self.root / "policy-check.jsonl"
        for role in ("implementer", "evaluator", "ops", "ops-host", None, "review"):
            if role == "review":
                base = [REVIEW, "--cd", self.root, "--brief", self.root / "prompt.txt",
                        "--out", self.root / "review.json"]
            elif role is None:
                base = [*self.command, "--sandbox", "workspace-write"]
            else:
                base = [*self.command, "--role", role]
                if role == "ops-host":
                    base.append("--ack-host-access")
            evaluator = role in ("review", "evaluator")
            model, effort = ("gpt-6.2-sol", "xhigh") if evaluator else ("gpt-6.2-astra", "high")
            for requested in (("gpt-6.2-sol", "high"), ("gpt-6.2-astra", "xhigh"),
                              ("gpt-6.2-astra", "high") if evaluator else ("gpt-6.2-sol", "xhigh")):
                command = base.copy()
                for flag, value in zip(("--model", "--effort"), requested):
                    if flag in command:
                        command[command.index(flag) + 1] = value
                    else:
                        command.extend((flag, value))
                with self.subTest(role=role, requested=requested):
                    trace.unlink(missing_ok=True)
                    result = self.run_command(command, STUB_BINARY_TRACE=str(trace))
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(trace.exists(), "Codex ran before policy validation")
                    self.assertIn(model, result.stderr)
                    self.assertIn(effort, result.stderr)

    def test_api_key_is_refused(self):
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY"):
            with self.subTest(key=key):
                result = self.launch(print_args=False, **{key: ""}, **self.host_memory(10, 256, 5))
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("OPENAI_API_KEY or CODEX_API_KEY is set", result.stderr)
                self.assertFalse(self.probe_calls.exists())
                self.assertFalse(self.codex_exec_calls.exists())

    def test_memory_check_states_and_threshold_boundaries(self):
        cases = (
            (49, 1024, 20, 90, 0, "ok"),
            (25, 1024, 15, 90, 0, "ok"),
            (24, 1024, 20, 90, 1, "warn"),
            (44, 921.6, 20, 91, 1, "warn"),
            (25, 511.5, 20, 95, 1, "warn"),
            (49, 1024, 14.5, 90, 1, "warn"),
            (15, 512, 20, 95, 1, "warn"),
            (14, 1024, 20, 90, 2, "critical"),
            (24, 511.5, 20, 95, 2, "critical"),
        )
        for free_pct, swap_free, disk_free, swap_used_pct, status, state in cases:
            with self.subTest(free_pct=free_pct, swap_free=swap_free, disk_free=disk_free):
                result = self.run_command([str(MEMORY_CHECK)], **self.host_memory(free_pct, swap_free, disk_free))
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(
                    result.stdout,
                    f"free_pct={free_pct} swap_used_pct={swap_used_pct} swap_free_mib={int(swap_free)} "
                    f"disk_free_gib={int(disk_free)} state={state}\n",
                )

    def test_memory_check_reads_threshold_overrides(self):
        cases = (
            ({"MEM_CHECK_WARN_FREE_PCT": "50"}, 1, "warn"),
            ({"MEM_CHECK_WARN_FREE_PCT": "50", "MEM_CHECK_CRITICAL_FREE_PCT": "50"}, 2, "critical"),
            ({"MEM_CHECK_WARN_SWAP_FREE_MIB": "1025"}, 1, "warn"),
            ({"MEM_CHECK_WARN_FREE_PCT": "50", "MEM_CHECK_WARN_SWAP_FREE_MIB": "2048",
              "MEM_CHECK_CRITICAL_SWAP_FREE_MIB": "1025"}, 2, "critical"),
            ({"MEM_CHECK_WARN_DISK_FREE_GIB": "21"}, 1, "warn"),
        )
        for env, status, state in cases:
            with self.subTest(env=env):
                result = self.run_command([str(MEMORY_CHECK)], **env)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(
                    result.stdout,
                    f"free_pct=49 swap_used_pct=90 swap_free_mib=1024 disk_free_gib=20 state={state}\n",
                )

    def test_memory_check_reports_unknown_on_failed_or_unparseable_probe(self):
        cases = (
            {"STUB_MEMORY_PRESSURE_STATUS": "1"},
            {"STUB_MEMORY_PRESSURE": "no free percentage available"},
            {"STUB_SWAP_USAGE": "no swap usage available"},
            {"STUB_DISK_FREE_KIB": "n/a"},
        )
        for env in cases:
            with self.subTest(env=env):
                result = self.run_command([str(MEMORY_CHECK)], **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout,
                    "free_pct=-1 swap_used_pct=-1 swap_free_mib=-1 disk_free_gib=-1 state=unknown\n",
                )
                self.assertIn("memory warning:", result.stderr)

    def test_critical_memory_refuses_codex_exec(self):
        result = self.launch(print_args=False, **self.host_memory(10, 256, 5))
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("memory refused:", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertTrue(self.probe_calls.exists())
        self.assertFalse(self.codex_exec_calls.exists())

    def test_memory_warning_continues_to_codex_exec(self):
        result = self.launch(print_args=False, **self.host_memory(24, 1024, 20))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("memory warning:", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.codex_exec_calls.read_text(encoding="utf-8"), "exec\n")

    def test_healthy_memory_continues_to_codex_exec_silently(self):
        result = self.launch(print_args=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.codex_exec_calls.read_text(encoding="utf-8"), "exec\n")

    def test_unknown_memory_warns_and_continues_to_codex_exec(self):
        result = self.launch(print_args=False, STUB_MEMORY_PRESSURE_STATUS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("memory warning:", result.stderr)
        self.assertEqual(self.codex_exec_calls.read_text(encoding="utf-8"), "exec\n")

    def test_print_args_skips_memory_probe(self):
        result = self.launch(**self.host_memory(10, 256, 5))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(shlex.split(result.stdout)[0], "exec")
        self.assertFalse(self.probe_calls.exists())
        self.assertFalse(self.codex_exec_calls.exists())


class PersistentSessionTests(LauncherFixture):
    def setUp(self):
        super().setUp()
        self.work = self.root / "working directory"
        self.work.mkdir()
        self.name = "closing-round-2"
        self.registry = self.root / "claude-launcher-sessions"
        self.entry = self.registry / f"{self.name}.json"
        self.lock = self.registry / f"{self.name}.lock"
        self.prompt = self.root / "brief.txt"
        self.prompt.write_text("First turn—opening brief.\n", encoding="utf-8")
        self.out = self.root / "last message.txt"
        self.log = self.root / "turn log"

    def open_args(self, role="implementer"):
        return [
            LAUNCHER, "--role", role, "--cd", self.work, "--model", "gpt-6.2-astra",
            "--effort", "high", "--max-threads", "3", "--prompt", self.prompt,
            "--out", self.out, "--log", self.log, "--session", self.name,
        ]

    def resume_args(self, name=None):
        return [
            LAUNCHER, "--resume", self.name if name is None else name, "--prompt", self.prompt,
            "--out", self.out, "--log", self.log,
        ]

    def close_args(self, name=None):
        return [LAUNCHER, "--close", self.name if name is None else name]

    def run_ok(self, args, **env):
        result = self.run_command(args, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def metadata(self):
        self.assertEqual(stat.S_IMODE(self.registry.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o600)
        return json.loads(self.entry.read_text(encoding="utf-8"))

    def turns(self):
        if not self.turns_file.exists():
            return []
        return [json.loads(line) for line in self.turns_file.read_text(encoding="utf-8").splitlines()]

    def assert_spawning_disabled(self, argv):
        settings = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
        for key in ("agents.enabled", "features.multi_agent_v2"):
            self.assertEqual([s for s in settings if s.startswith(key + "=")], [key + "=false"])

    def test_resume_disables_spawning_for_pre_change_profile(self):
        # Write the old record directly so this test never depends on the current opener.
        self.registry.mkdir(mode=0o700)
        old = dict(name=self.name, session_id=THREAD_ID, status="open", turns=1,
                   opened_at="2026-12-08T00:00:00+00:00", role="implementer",
                   sandbox_mode="workspace-write", cwd=str(self.work), writable_roots=[str(self.work)],
                   network_access=False, model="gpt-6.2-astra", effort="high", max_threads=16)
        self.entry.write_text(json.dumps(old), encoding="utf-8")
        self.entry.chmod(0o600)
        self.run_ok(self.resume_args())
        resumed, = self.turns()
        argv = resumed["argv"]
        self.assertEqual(argv[:3], ["exec", "resume", THREAD_ID])
        self.assertIn("agents.max_threads=16", argv)
        self.assert_spawning_disabled(argv)

    def test_ops_profile_is_reapplied_to_real_resume_process(self):
        self.run_ok(["git", "init", "--quiet", self.work])
        extra = self.work / """operator's "quoted" root"""
        extra.mkdir()
        open_args = [*self.open_args("ops"), "--add-dir", extra.name]
        self.run_ok(open_args)
        opened = self.metadata()
        open_turn, = self.turns()
        open_argv = open_turn["argv"]
        self.assert_spawning_disabled(open_argv)
        open_roots = [open_argv[i + 1] for i, arg in enumerate(open_argv) if arg == "--add-dir"]
        expected_roots = [
            self.work / ".git",
            Path("/private/tmp/claude-501/-Users-user-sds-ai-professional/"
                 "0d218406-7250-466a-806f-74ec275c2abe/scratchpad"),
            Path.home() / "Library/Application Support/LiveProbe/runners", Path.home() / ".kube", extra,
        ]
        self.assertCountEqual(open_roots, [str(path.resolve()) for path in expected_roots])
        self.assertEqual(open_argv[open_argv.index("-s") + 1], "workspace-write")
        self.assertEqual(open_argv[open_argv.index("-C") + 1], str(self.work))
        self.assertIn("sandbox_workspace_write.network_access=true", open_argv)
        self.assertIn("--json", open_argv)
        self.assertEqual(open_turn["prompt"], self.prompt.read_text(encoding="utf-8"))
        self.assertIn(THREAD_ID, self.log.read_text(encoding="utf-8"))
        self.assertEqual(
            {key: opened[key] for key in ("status", "turns", "session_id", "role", "sandbox_mode",
                                          "network_access", "model", "effort", "max_threads", "cwd")},
            dict(status="open", turns=1, session_id=THREAD_ID, role="ops", sandbox_mode="workspace-write",
                 network_access=True, model="gpt-6.2-astra", effort="high", max_threads=3,
                 cwd=str(self.work)),
        )
        self.assertCountEqual(opened["writable_roots"], [str(self.work), *open_roots])

        self.prompt.write_text("Second turn.\nA different brief.\n", encoding="utf-8")
        preview = self.run_ok([*self.resume_args(), "--print-args"])
        self.run_ok(self.resume_args())
        _, resumed_turn = self.turns()
        argv = resumed_turn["argv"]
        self.assert_spawning_disabled(argv)
        self.assertEqual(argv, shlex.split(preview.stdout))
        self.assertEqual(argv[0], "exec")
        resume_options = argv[argv.index("resume") + 1:]
        for flag in ("-s", "--sandbox", "-C", "--cd", "--add-dir"):
            self.assertNotIn(flag, resume_options)
        self.assertEqual(resume_options[0], THREAD_ID)
        self.assertEqual(argv[-1], "-")
        self.assertEqual(resumed_turn["cwd"], str(self.work))
        self.assertEqual(resumed_turn["prompt"], self.prompt.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("-m") + 1], opened["model"])
        config = dict(argv[i + 1].split("=", 1) for i, arg in enumerate(argv) if arg == "-c")
        self.assertEqual(config["model_reasoning_effort"].strip('"'), "high")
        self.assertEqual(config["agents.max_threads"], "3")
        self.assertEqual(config["sandbox_mode"].strip('"'), "workspace-write")
        self.assertEqual(config["sandbox_workspace_write.network_access"], "true")
        self.assertCountEqual(json.loads(config["sandbox_workspace_write.writable_roots"]), opened["writable_roots"])
        resumed = self.metadata()
        self.assertEqual(resumed, {**opened, "turns": 2, "last_resumed_at": resumed["last_resumed_at"]})

        self.run_ok(self.close_args())
        closed = self.metadata()
        dates = [opened["opened_at"], resumed["last_resumed_at"], closed["closed_at"]]
        times = [datetime.fromisoformat(date.replace("Z", "+00:00")) for date in dates]
        self.assertEqual(times, sorted(times))
        self.assertEqual(closed, {**resumed, "status": "closed", "closed_at": closed["closed_at"]})
        self.assertNotEqual(self.run_command(self.resume_args()).returncode, 0)
        self.assertEqual(self.metadata(), closed)
        self.assertEqual(len(self.turns()), 2)

    def test_dry_runs_skip_exec_probes_and_state_changes(self):
        result = self.run_ok([*self.open_args(), "--print-args"])
        self.assertIn("--json", shlex.split(result.stdout))
        for path in (self.registry, self.log, self.out, self.probe_calls, self.turns_file):
            self.assertFalse(path.exists(), path)
        self.run_ok(self.open_args())
        before = self.entry.read_bytes()
        self.probe_calls.unlink()
        self.log.unlink()
        self.out.unlink()
        result = self.run_ok([*self.resume_args(), "--print-args"])
        self.assertIn(THREAD_ID, shlex.split(result.stdout))
        result = self.run_ok([*self.close_args(), "--print-args"])
        self.assertEqual(shlex.split(result.stdout), ["close", self.name])
        self.assertEqual(self.entry.read_bytes(), before)
        self.assertEqual(len(self.turns()), 1)
        for path in (self.lock, self.log, self.out, self.probe_calls):
            self.assertFalse(path.exists(), path)

    def test_private_record_and_caller_relative_files(self):
        # Leave owner write disabled in the umask to check the required exact record mode.
        for path in (self.turns_file, self.codex_exec_calls, self.probe_calls, self.log, self.out):
            path.touch()
        for command in (self.open_args(), self.resume_args(), self.close_args()):
            args = [os.path.relpath(value, self.root) if isinstance(value, Path) and value != LAUNCHER
                    else value for value in command]
            result = subprocess.run(args, cwd=self.root, env=self.env, umask=0o200,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            profile = self.metadata()
            self.assertFalse((self.root / self.name).exists())
            self.assertEqual(list(self.registry.iterdir()), [self.entry])
        self.assertEqual(profile["status"], "closed")
        self.assertEqual(self.out.read_text(), "fake result\n")
        self.assertTrue(self.log.is_file())
        self.assertFalse((self.work / self.out.name).exists())

    def test_relative_codex_home_is_absolute_for_login_and_model_across_cwds(self):
        home = self.root / "synthetic home"
        home.mkdir()
        (self.root / "auth.json").rename(home / "auth.json")
        caller = self.root / "another caller"
        caller.mkdir()
        trace = self.root / "homes.jsonl"
        for command, cwd in ((self.open_args(), self.root), (self.resume_args(), caller),
                             (self.close_args(), caller)):
            self.run_ok(command, cwd=cwd, CODEX_HOME=os.path.relpath(home, cwd),
                        STUB_HOME_TRACE=str(trace))
        calls = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual([args[:1] for args, _, _ in calls if args[:1] in (["login"], ["exec"])],
                         [["login"], ["exec"], ["login"], ["exec"], ["login"]])
        for args, codex_home, cwd in calls:
            self.assertEqual(codex_home, str(home), (args, cwd))
        resume, = [call for call in calls if call[0][:2] == ["exec", "resume"]]
        self.assertEqual(resume[2], str(self.work))
        self.assertEqual(json.loads((home / self.entry.relative_to(self.root)).read_text())["status"], "closed")

    def test_session_paths_traverse_symlinks_before_parent_segments(self):
        target = self.root / "resolved location"
        child = target / "child"
        child.mkdir(parents=True)
        alias = self.root / "alias"
        alias.symlink_to(child, target_is_directory=True)
        schema = "schema.json"
        (target / schema).write_text('{"title":"correct"}')
        (self.root / schema).write_text('{"title":"lexical decoy"}')
        for command in (self.open_args(), self.resume_args()):
            with self.subTest(operation=command[1]):
                out = alias / ".." / self.out.name
                log = alias / ".." / self.log.name
                command[command.index("--out") + 1] = out
                command[command.index("--log") + 1] = log
                command.extend(("--schema", alias / ".." / schema))
                self.run_ok(command, STUB_STDOUT_NOISE="from fake Codex")
                turn = self.turns()[-1]
                argv = turn["argv"]
                for flag, resolved in (("-o", target / self.out.name), ("--output-schema", target / schema)):
                    received = Path(argv[argv.index(flag) + 1])
                    self.assertTrue(received.is_absolute())
                    self.assertEqual(received.resolve(), resolved)
                self.assertEqual(turn["schema"], '{"title":"correct"}')
                self.assertEqual((target / self.out.name).read_text(), "fake result\n")
                self.assertIn("from fake Codex", (target / self.log.name).read_text())
                self.assertFalse(self.out.exists())
                self.assertFalse(self.log.exists())
                self.assertEqual(self.metadata()["session_id"], THREAD_ID)
                (target / self.out.name).unlink()
                (target / self.log.name).unlink()

        back = self.work / "back"
        back.symlink_to(self.registry, target_is_directory=True)
        before = self.entry.read_bytes()
        for flag in ("--log", "--out"):
            with self.subTest(physical_collision=flag):
                command = self.resume_args()
                command[command.index(flag) + 1] = back / ".." / self.registry.name / self.entry.name
                result = self.run_command(command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(self.entry.read_bytes(), before)
                self.assertEqual(len(self.turns()), 2)

    def test_ephemeral_open_is_refused(self):
        result = self.run_command([*self.open_args(), "--ephemeral"])
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.entry.exists())
        self.assertEqual(self.turns(), [])

    def test_persistent_open_requires_explicit_owner_model_and_effort(self):
        for model, effort in ((None, "high"), ("gpt-6.2-astra", None), ("gpt-6.2-sol", "xhigh")):
            with self.subTest(model=model, effort=effort):
                command = self.open_args()
                for flag, value in (("--model", model), ("--effort", effort)):
                    i = command.index(flag)
                    command[i:i + 2] = [flag, value] if value else []
                trace = self.root / "open-calls"
                result = self.run_command(command, STUB_BINARY_TRACE=str(trace))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(trace.exists())
                self.assertFalse(self.entry.exists())

    def test_open_cannot_reuse_a_closed_session_id(self):
        self.run_ok(self.open_args())
        self.run_ok(self.close_args())
        before = self.entry.read_bytes()
        other = "second-bundle"
        result = self.run_command([*self.open_args()[:-1], other])
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads((self.registry / f"{other}.json").read_text())["status"], "failed")
        self.assertEqual(self.entry.read_bytes(), before)
        self.assertFalse(self.lock.exists())

    def test_resume_refuses_opening_configuration_overrides(self):
        self.run_ok(self.open_args())
        before = self.entry.read_bytes()
        for options in (("--role", "evaluator"), ("--sandbox", "read-only"), ("--cd", self.root),
                        ("--model", "different"), ("--effort", "low"), ("--max-threads", "2"),
                        ("--add-dir", self.root), ("--ephemeral",)):
            with self.subTest(options=options):
                result = self.run_command([*self.resume_args(), *options])
                self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.entry.read_bytes(), before)
        self.assertEqual(len(self.turns()), 1)

    def test_registry_copies_and_missing_names_cannot_resume_or_close(self):
        self.run_ok(self.open_args())
        before = self.entry.read_bytes()
        other = "copied-bundle"
        shutil.copy2(self.entry, self.registry / f"{other}.json")
        trace = self.root / "alias-calls"
        for name in (other, "missing-bundle"):
            for command in (self.resume_args(name), self.close_args(name)):
                with self.subTest(name=name, operation=command[1]):
                    result = self.run_command(command, STUB_BINARY_TRACE=str(trace))
                    self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(trace.exists())
        self.assertEqual(self.entry.read_bytes(), before)
        self.assertEqual(len(self.turns()), 1)

    def test_forged_model_or_effort_fails_before_any_codex_call(self):
        self.run_ok([REVIEW, "--cd", self.work, "--session", self.name, "--brief", self.prompt, "--out", self.out])
        original_entry = self.metadata()
        trace = self.root / "forged-profile-trace"
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        for change in ({"model": "gpt-6.2-astra"}, {"effort": "high"}, {"max_threads": 8}):
            self.entry.write_text(json.dumps({**original_entry, **change}))
            before = self.entry.read_bytes()
            for command in (self.resume_args(), self.close_args(),
                            [REVIEW, "--resume", self.name, "--brief", self.prompt, "--out", self.out],
                            [REVIEW, "--close", self.name]):
                with self.subTest(change=change, launcher=command[0].name, operation=command[1]):
                    result = self.run_command(command, STUB_BINARY_TRACE=str(trace))
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(trace.exists(), "Codex ran before saved policy validation")
                    self.assertEqual(self.entry.read_bytes(), before)
                    self.assertEqual(len(self.turns()), 1)

    def test_ops_host_requires_fresh_ack_on_resume(self):
        self.assertNotEqual(self.run_command(self.open_args("ops-host")).returncode, 0)
        self.assertFalse(self.entry.exists())
        self.run_ok([*self.open_args("ops-host"), "--ack-host-access"])
        self.assertNotEqual(self.run_command(self.resume_args()).returncode, 0)
        self.assertEqual(self.metadata()["turns"], 1)
        preview = self.run_ok([*self.resume_args(), "--ack-host-access", "--print-args"])
        self.assertIn("sandbox_mode=danger-full-access", shlex.split(preview.stdout))
        self.assertIn(f"cwd: {shlex.quote(str(self.work))}", preview.stderr.splitlines())
        self.run_ok([*self.resume_args(), "--ack-host-access"])
        self.assertEqual(self.metadata()["turns"], 2)
        self.assertEqual(len(self.turns()), 2)
        for turn in self.turns():
            self.assert_spawning_disabled(turn["argv"])

    def test_legacy_sandbox_session_reapplies_offline_workspace(self):
        args = self.open_args()
        args[1:3] = ["--sandbox", "workspace-write"]
        self.run_ok(args)
        saved = self.metadata()
        self.assertIsNone(saved["role"])
        self.assertEqual(saved["sandbox_mode"], "workspace-write")
        self.assertEqual(saved["writable_roots"], [str(self.work)])
        self.assertIs(saved["network_access"], False)
        self.run_ok(self.resume_args())
        opened, resumed = self.turns()
        self.assert_spawning_disabled(opened["argv"])
        self.assert_spawning_disabled(resumed["argv"])
        self.assertIn("sandbox_mode=workspace-write", resumed["argv"])
        self.assertIn("sandbox_workspace_write.network_access=false", resumed["argv"])

    def test_newest_binary_selected_for_all_session_operations(self):
        old, new = [self.root / name for name in ("0.9.0", "0.172.0")]
        for install in (old, new):
            install.mkdir()
            shutil.copy2(self.env["CODEX_BIN"], install / "codex")
        self.use_fake_installs(old, new)
        trace = self.root / "binary selection.jsonl"
        self.env["STUB_BINARY_TRACE"] = str(trace)
        for operation in (self.open_args(), self.resume_args(), self.close_args()):
            self.run_ok(operation)
        calls = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([path for path, args in calls if args == ["login", "status"]], [str(new)] * 3)
        self.assertEqual([path for path, args in calls if args[0] == "exec"], [str(new)] * 2)
        self.assertEqual(self.metadata()["status"], "closed")

    def test_failed_opens_keep_their_names_and_release_the_lock(self):
        spoofed = {"type": "thread.started", "thread_id": THREAD_ID}
        wrong_event = {"type": "item.completed", "thread_id": THREAD_ID}
        cases = (
            {"STUB_CODEX_STATUS": "13"},
            {"STUB_THREAD_ID": ""},
            {"STUB_THREAD_ID": "", "STUB_STDERR_EVENT": json.dumps(spoofed),
             "STUB_STDOUT_NOISE": json.dumps(wrong_event)},
            {"STUB_STDOUT_NOISE": json.dumps(spoofed)},
            {"STUB_LOGIN_STATUS": "Logged out"},
            self.host_memory(10, 256, 5),
        )
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        trace = self.root / "post-failure-calls"
        for i, env in enumerate(cases):
            name = f"failed-{i}"
            with self.subTest(name=name, env=env):
                opening = [*self.open_args()[:-1], name]
                result = self.run_command(opening, **env)
                self.assertNotEqual(result.returncode, 0)
                entry = self.registry / f"{name}.json"
                before = entry.read_bytes()
                failed = json.loads(before)
                self.assertEqual((failed["status"], failed["turns"], failed["session_id"]),
                                 ("failed", 0, None))
                self.assertFalse((self.registry / f"{name}.lock").exists())
                for command in (opening, self.resume_args(name), self.close_args(name)):
                    result = self.run_command(command, STUB_BINARY_TRACE=str(trace))
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(trace.exists())
                    self.assertEqual(entry.read_bytes(), before)

    def test_failed_resume_releases_lock_and_preserves_state(self):
        self.run_ok(self.open_args())
        before = self.entry.read_bytes()
        result = self.run_command(self.resume_args(), STUB_CODEX_STATUS="13")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.entry.read_bytes(), before)
        self.assertFalse(self.lock.exists())
        self.run_ok(self.resume_args())
        self.assertEqual(self.metadata()["turns"], 2)

    def test_output_and_log_must_be_separate_from_registry_records_and_locks(self):
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        trace = self.root / "colliding-destination-calls"
        case_probe = self.root / "case-probe"
        case_probe.touch()
        case_insensitive = (self.root / "CASE-PROBE").exists()
        for args in (self.open_args(), self.resume_args()):
            is_resume = "--resume" in args
            if is_resume:
                self.run_ok(self.open_args())
            before = self.entry.read_bytes() if is_resume else None
            paths = []
            if case_insensitive:
                alternate_registry = self.registry.with_name(self.registry.name.upper())
                paths.extend((alternate_registry / self.entry.name, alternate_registry / self.lock.name))
            paths.extend((self.entry, self.lock))
            if is_resume:
                alias = self.root / "hard-linked record"
                os.link(self.entry, alias)
                paths.append(alias)
            for option in ("--out", "--log"):
                for path in paths:
                    with self.subTest(is_resume=is_resume, option=option, path=path):
                        colliding = list(args)
                        colliding[colliding.index(option) + 1] = path
                        result = self.run_command(colliding, STUB_BINARY_TRACE=str(trace))
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertFalse(trace.exists())
                        if is_resume:
                            self.assertEqual(self.entry.read_bytes(), before)
                        else:
                            self.assertFalse(self.entry.exists())
                        self.assertFalse(self.lock.exists())
                        self.assertEqual(len(self.turns()), int(is_resume))

    def test_guards_apply_to_all_session_operations(self):
        self.run_ok(self.open_args())
        before = self.entry.read_bytes()
        for i, (expected, env) in enumerate((
            (3, {"OPENAI_API_KEY": ""}), (3, {"CODEX_API_KEY": ""}),
            (3, {"STUB_LOGIN_STATUS": "Logged out"}), (4, self.host_memory(10, 256, 5)),
        )):
            name = f"blocked-{i}"
            for args in ([*self.open_args()[:-1], name], self.resume_args(), self.close_args()):
                with self.subTest(command=args[1], env=env):
                    result = self.run_command(args, **env)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertFalse(self.lock.exists())
                    self.assertEqual(self.entry.read_bytes(), before)
        self.assertEqual(len(self.turns()), 1)

    def test_invalid_auth_file_blocks_resume_and_close(self):
        self.run_ok(self.open_args())
        (self.root / "auth.json").write_text('{"auth_mode":"other"}', encoding="utf-8")
        before = self.entry.read_bytes()
        for args in (self.resume_args(), self.close_args()):
            result = self.run_command(args)
            self.assertEqual(result.returncode, 3, result.stderr)
            self.assertEqual(self.entry.read_bytes(), before)
        self.assertEqual(len(self.turns()), 1)

    def launcher_copy(self):
        directory = self.root / "second worktree" / "scripts" / "agents"
        shutil.copytree(LAUNCHER.parent, directory)
        return directory / LAUNCHER.name

    def test_open_reserves_before_first_codex_call_across_launcher_copies(self):
        other_launcher = self.launcher_copy()
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        release = self.root / "release-version"
        observations = self.root / "opening-observations"
        trace = self.root / "competing-calls"
        env = {**self.env, "STUB_REGISTRY_RECORD": str(self.entry),
               "STUB_OBSERVATIONS": str(observations), "STUB_VERSION_RELEASE": str(release)}
        with subprocess.Popen(self.open_args(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env, text=True) as run:
            try:
                deadline = time.monotonic() + 5
                while not observations.exists() and run.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(observations.exists(), "reservation missing at the first version probe")
                opening = self.metadata()
                self.assertEqual((opening["status"], opening["turns"], opening["session_id"]),
                                 ("opening", 0, None))
                self.assertTrue(self.lock.exists())
                before = self.entry.read_bytes()
                for command in (self.open_args(), self.resume_args(), self.close_args()):
                    command[0] = other_launcher
                    with self.subTest(operation=command[1]):
                        result = self.run_command(command, cwd=self.work, STUB_BINARY_TRACE=str(trace))
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertFalse(trace.exists())
                        self.assertEqual(self.entry.read_bytes(), before)
            finally:
                release.touch()
                _, stderr = run.communicate(timeout=5)
        self.assertEqual(run.returncode, 0, stderr)
        seen = [json.loads(line) for line in observations.read_text().splitlines()]
        self.assertIn(["--version"], [args for args, _ in seen])
        self.assertIn(["login", "status"], [args for args, _ in seen])
        self.assertIn("exec", [args[0] for args, _ in seen])
        self.assertTrue(all(record == opening for _, record in seen))
        self.assertEqual(self.metadata()["turns"], 1)
        self.assertFalse(self.lock.exists())

    def test_multiple_launchers_share_resume_lock_and_closed_state(self):
        self.run_ok(self.open_args())
        other_launcher = self.launcher_copy()
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        release = self.root / "release-exec"
        trace = self.root / "competing-calls"
        before = self.entry.read_bytes()
        with subprocess.Popen(self.resume_args(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env={**self.env, "STUB_RELEASE_FILE": str(release)}, text=True) as run:
            try:
                deadline = time.monotonic() + 5
                while len(self.turns()) < 2 and run.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(len(self.turns()), 2)
                for command in (self.open_args(), self.resume_args(), self.close_args()):
                    command[0] = other_launcher
                    with self.subTest(operation=command[1]):
                        result = self.run_command(command, cwd=self.work, STUB_BINARY_TRACE=str(trace))
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertEqual(self.entry.read_bytes(), before)
                        self.assertFalse(trace.exists())
                self.assertEqual(len(self.turns()), 2)
                self.assertTrue(self.lock.exists())
            finally:
                release.touch()
                _, stderr = run.communicate(timeout=5)
        self.assertEqual(run.returncode, 0, stderr)
        self.assertFalse(self.lock.exists())
        self.run_ok([other_launcher, *self.resume_args()[1:]], cwd=self.work)
        self.run_ok(self.close_args())
        closed = self.metadata()
        self.assertEqual((closed["status"], closed["turns"]), ("closed", 3))
        before = self.entry.read_bytes()
        for command in (self.open_args(), self.resume_args(), self.close_args()):
            command[0] = other_launcher
            result = self.run_command(command, cwd=self.work, STUB_BINARY_TRACE=str(trace))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse(trace.exists())
            self.assertEqual(self.entry.read_bytes(), before)
        self.assertEqual(len(self.turns()), 3)

    def test_open_and_closed_names_cannot_be_reopened_before_codex(self):
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        self.run_ok(self.open_args())
        trace = self.root / "duplicate-calls"
        for status in ("open", "closed"):
            if status == "closed":
                self.run_ok(self.close_args())
            with self.subTest(status=status):
                before = self.entry.read_bytes()
                result = self.run_command(self.open_args(), STUB_BINARY_TRACE=str(trace))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(trace.exists())
                self.assertEqual(self.entry.read_bytes(), before)
                self.assertEqual(len(self.turns()), 1)

    def test_resume_refuses_replaced_cwd_before_any_codex_call(self):
        self.run_ok(self.open_args())
        self.assert_resume_refuses_replaced_directory(self.work)

    def test_resume_refuses_replaced_extra_writable_root_before_any_codex_call(self):
        self.run_ok(["git", "init", "--quiet", self.work])
        extra = self.root / "extra"
        extra.mkdir()
        self.run_ok([*self.open_args("ops"), "--add-dir", extra])
        self.assert_resume_refuses_replaced_directory(extra)

    def assert_resume_refuses_replaced_directory(self, directory):
        before = self.entry.read_bytes()
        original = self.root / "original"
        directory.rename(original)
        replacement = self.root / "replacement"
        replacement.mkdir()
        directory.symlink_to(replacement, target_is_directory=True)
        trace = self.root / "redirected-calls"
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        for flags in ([], ["--print-args"]):
            with self.subTest(flags=flags):
                result = self.run_command([*self.resume_args(), *flags], STUB_BINARY_TRACE=str(trace))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(trace.exists())
                self.assertEqual(self.entry.read_bytes(), before)
                self.assertEqual(len(self.turns()), 1)
        directory.unlink()
        original.rename(directory)
        self.run_ok(self.resume_args())
        self.assertEqual(self.metadata()["turns"], 2)

    def test_session_names_accept_only_ascii_lowercase_digits_and_hyphens(self):
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        trace = self.root / "invalid-name-calls"
        for name in ("", "-leading", ".hidden", "CamelCase", "two_words", "two words", "a.b",
                     "a/b", "../bundle", str(self.root / "absolute"), "한글", "a" * 64, "x\n"):
            for command in ([*self.open_args()[:-1], name], self.resume_args(name), self.close_args(name)):
                with self.subTest(name=name, operation=command[1]):
                    result = self.run_command(command, STUB_BINARY_TRACE=str(trace))
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(trace.exists())
        self.assertFalse(list(self.registry.glob("*.json")))
        for i, name in enumerate(("0", "a" * 63, "ref-2-")):
            with self.subTest(valid=name):
                self.run_ok([*self.open_args()[:-1], name], STUB_THREAD_ID=f"unique-{i}")
                state = json.loads((self.registry / f"{name}.json").read_text())
                self.assertEqual(state["status"], "open")

    def test_removed_session_file_option_is_refused_by_both_launchers(self):
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        trace = self.root / "legacy-flag-calls"
        pointer = self.root / "old-pointer.json"
        for command in ([*self.open_args()[:-2], "--session-file", pointer],
                        [REVIEW, "--cd", self.work, "--brief", self.prompt, "--out", self.out,
                         "--session-file", pointer]):
            result = self.run_command(command, STUB_BINARY_TRACE=str(trace))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse(trace.exists())
            self.assertFalse(pointer.exists())
            self.assertFalse(self.entry.exists())

    def test_review_lifecycle_uses_evaluator_profile_and_schema(self):
        review_args = ["--brief", self.prompt, "--out", self.out]
        self.run_ok([REVIEW, "--cd", self.work, "--session", self.name, *review_args])
        opened = self.metadata()
        self.assertEqual((opened["role"], opened["sandbox_mode"], opened["model"], opened["effort"]),
                         ("evaluator", "read-only", "gpt-6.2-sol", "xhigh"))
        self.assertEqual(opened["max_threads"], 1)
        self.assertFalse(opened["network_access"])
        self.prompt.write_text("Verify the next revision.\n", encoding="utf-8")
        self.run_ok([REVIEW, "--resume", self.name, *review_args])
        self.assertEqual(self.metadata()["turns"], 2)
        self.run_ok([REVIEW, "--cd", self.work, *review_args])
        first, second, plain = self.turns()
        self.assertIn("First turn", first["prompt"])
        self.assertIn("Verify the next revision.", second["prompt"])
        for turn in (first, second, plain):
            self.assertIn("## What to evaluate", turn["prompt"])
            self.assertIn("Review alone. Do not spawn subagents.", turn["prompt"])
            argv = turn["argv"]
            self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.2-sol")
            configs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
            for setting in ("model_reasoning_effort=xhigh", "agents.max_threads=1",
                            "agents.enabled=false", "features.multi_agent_v2=false"):
                self.assertIn(setting, configs)
            self.assertEqual(Path(argv[argv.index("--output-schema") + 1]), REVIEW.with_name("review-schema.json"))
        before = self.entry.read_bytes()
        preview = self.run_ok([REVIEW, "--close", self.name, "--print-args"])
        self.assertEqual(shlex.split(preview.stdout), ["close", self.name])
        self.assertEqual(self.entry.read_bytes(), before)
        self.run_ok([REVIEW, "--close", self.name])
        self.assertEqual(self.metadata()["status"], "closed")
        self.assertEqual(len(self.turns()), 3)

    def test_concurrent_evaluator_turns_refused_across_launchers(self):
        review = [REVIEW, "--cd", self.work, "--brief", self.prompt, "--out", self.out]
        self.run_ok([*review, "--session", self.name])
        other = self.launcher_copy()
        self.use_fake_installs(Path(self.env["CODEX_BIN"]).parent)
        trace = self.root / "competing-calls"
        release = self.root / "release-review"
        with subprocess.Popen(review, env={**self.env, "STUB_RELEASE_FILE": str(release)},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as run:
            try:
                deadline = time.monotonic() + 5
                while len(self.turns()) < 2 and run.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(len(self.turns()), 2)
                direct = [other, "--role", "evaluator", "--cd", self.root, "--prompt", self.prompt,
                          "--out", self.out, "--model", "gpt-6.2-sol", "--effort", "xhigh"]
                for command in ([other.with_name("review.sh"), *review[1:]], direct,
                                [*direct, "--session", "another"], [other, *self.resume_args()[1:]]):
                    with self.subTest(command=command):
                        result = self.run_command(command, STUB_BINARY_TRACE=str(trace))
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn("evaluator", result.stderr)
                        self.assertFalse(trace.exists())
                self.assertFalse((self.registry / "another.json").exists())
                self.run_ok([*self.command, "--role", "implementer"])
            finally:
                release.touch()
                _, stderr = run.communicate(timeout=5)
        self.assertEqual(run.returncode, 0, stderr)
        self.run_ok(self.resume_args())
        self.assertEqual(self.metadata()["turns"], 2)

    def test_review_refuses_non_evaluator_session(self):
        self.run_ok(self.open_args())
        before = self.entry.read_bytes()
        for args in ([REVIEW, "--resume", self.name, "--brief", self.prompt, "--out", self.out],
                     [REVIEW, "--close", self.name]):
            result = self.run_command(args)
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.entry.read_bytes(), before)
        self.assertEqual(len(self.turns()), 1)


if __name__ == "__main__":
    unittest.main()
