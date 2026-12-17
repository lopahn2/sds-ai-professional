"""Codex JSONL failure fixtures: never persist raw CLI diagnostics."""
import json
import stat

import pytest

from app.llm import LLMError
from app.llm.codex_cli import CodexCLIProvider


@pytest.fixture
def fake_codex(tmp_path):
    def build(events, rc=0, stderr=""):
        output = tmp_path / "events"
        output.write_text("\n".join(json.dumps(event) for event in events))
        script = tmp_path / "codex"
        script.write_text(f"#!/bin/sh\ncat > /dev/null\ncat '{output}'\nprintf '%s' '{stderr}' >&2\nexit {rc}\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        return CodexCLIProvider(str(script), str(tmp_path))
    return build


SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}}}
GOOD = {"type": "item.completed", "item": {"type": "agent_message", "text": '{"summary":"ok"}'}}


@pytest.mark.parametrize("events,rc,stderr,kind", [
    ([GOOD, {"type": "turn.failed", "error": {"message": "401 token expired opaque-value"}}], 1, "", "auth"),
    ([GOOD], 0, "", "provider"),
    ([GOOD, {"type": "turn.completed"}], 1, "opaque-value", "provider"),
    ([{"type": "turn.failed", "error": "403 unauthorized opaque-value"}], 1, "", "auth"),
])
def test_failed_or_incomplete_turn_is_safe(fake_codex, events, rc, stderr, kind):
    with pytest.raises(LLMError) as caught:
        fake_codex(events, rc, stderr).complete("r", "prompt", SCHEMA, "m", None, 5)
    assert caught.value.kind == kind
    assert "opaque-value" not in str(caught.value)


def test_schema_violation_is_classified_without_echoing_output(fake_codex):
    bad = {"type": "item.completed", "item": {"type": "agent_message", "text":
           '{"summary":"ok","extra":"opaque-value"}'}}
    with pytest.raises(LLMError) as caught:
        fake_codex([bad, {"type": "turn.completed", "usage": {"input_tokens": 7}}]).complete(
            "r", "prompt", SCHEMA, "m", None, 5)
    assert caught.value.kind == "invalid_output" and caught.value.usage.input_tokens == 7
    assert "opaque-value" not in str(caught.value)


def test_child_env_excludes_other_secret_sources(fake_codex, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "opaque-value")
    monkeypatch.setenv("LIVEPROBE_DB_PASSWORD", "opaque-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "opaque-value")
    provider = fake_codex([GOOD, {"type": "turn.completed"}])
    script = tmp_path / "codex"
    env_path = tmp_path / "child-env"
    script.write_text(script.read_text().replace("cat > /dev/null", f"env > '{env_path}'; cat > /dev/null"))
    provider.complete("r", "prompt", SCHEMA, "m", None, 5)
    child_env = env_path.read_text()
    assert "opaque-value" not in child_env
    assert "CODEX_HOME=" + str(tmp_path) in child_env
    assert "LIVEPROBE_DB_PASSWORD" not in child_env
    assert "OPENAI_API_KEY" not in child_env
    assert all(not line.startswith("HOME=" + str(tmp_path) + "\n") for line in child_env.splitlines(keepends=True))


@pytest.mark.parametrize('stream', [False, True])
def test_guarded_popen_delay_reduces_stdin_timeout(fake_codex, monkeypatch, stream):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from app.llm import codex_cli, progress

    provider = fake_codex([GOOD, {'type': 'turn.completed'}])
    now = 10
    monkeypatch.setattr(codex_cli, 'time', SimpleNamespace(monotonic=lambda: now))
    def spawn(*args, **kwargs):
        nonlocal now
        now += 2
        return SimpleNamespace(communicate=exchange, returncode=0, stdin=None, stdout=None, stderr=None, wait=lambda: 0)

    sent = []
    def exchange(prompt, timeout):
        sent.append((prompt, timeout))
        return json.dumps(GOOD) + '\n{"type":"turn.completed"}', ''

    def jsonl(proc, prompt, timeout, receive, *, deadline):
        assert deadline == 13
        return proc.communicate(prompt, timeout)

    monkeypatch.setattr(codex_cli.subprocess, 'Popen', spawn)
    monkeypatch.setattr(progress, 'communicate_jsonl', jsonl)
    with progress.observe(lambda *_: None) if stream else nullcontext(), progress.provider_attempt('patch', 'm', 'app'):
        result = provider.complete('patch', 'prompt', SCHEMA, 'm', None, 300, spawn_guard=lambda: now + 3)
    assert result.data == {'summary': 'ok'}
    assert sent == [(provider.system_preamble + 'prompt', 1)]


@pytest.mark.parametrize('error_type', [OSError, KeyboardInterrupt])
def test_guarded_read_failure_kills_group_closes_pipes_and_reaps(tmp_path, monkeypatch, error_type):
    import os
    import signal
    import subprocess
    import sys
    import time
    from types import SimpleNamespace
    from app.llm import progress

    receipt = tmp_path / 'prompt'
    cli = tmp_path / 'cli'
    cli.write_text(f'#!{sys.executable}\nfrom pathlib import Path\nimport sys, time\n'
                   f'Path({str(receipt)!r}).write_bytes(sys.stdin.buffer.read())\n'
                   'print("ready", flush=True)\ntime.sleep(30)\n')
    cli.chmod(0o700)
    proc = None
    pipes = ()
    popen, killpg = subprocess.Popen, os.killpg
    kills = []
    def spawn(*args, **kwargs):
        nonlocal proc, pipes
        proc = popen(*args, **kwargs)
        pipes = (proc.stdin, proc.stdout, proc.stderr)
        return proc

    fault = error_type('synthetic pipe error')
    def fail_read(fd, size):
        assert receipt.read_bytes() == b'actual prompt'
        raise fault

    def kill(pid, sig):
        kills.append((pid, sig))
        killpg(pid, sig)

    monkeypatch.setattr(progress, 'os', SimpleNamespace(read=fail_read, write=os.write, set_blocking=os.set_blocking))
    monkeypatch.setattr(subprocess, 'Popen', spawn)
    monkeypatch.setattr(os, 'killpg', kill)
    try:
        with progress.observe(lambda *_: None), progress.provider_attempt('patch', 'm', 'app'):
            with pytest.raises(error_type) as caught:
                CodexCLIProvider(str(cli), system_preamble='').complete(
                    'patch', 'actual prompt', SCHEMA, 'm', None, 5, spawn_guard=lambda: time.monotonic() + 5)
        assert caught.value is fault
        assert kills == [(proc.pid, signal.SIGKILL)]
        assert proc.returncode == -signal.SIGKILL and all(pipe.closed for pipe in pipes)
        with pytest.raises(ChildProcessError):
            os.waitpid(proc.pid, os.WNOHANG)
    finally:
        if proc and proc.poll() is None:
            killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        for pipe in pipes:
            pipe.close()
