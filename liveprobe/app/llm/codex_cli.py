"""Codex CLI provider (ChatGPT OAuth credentials in CODEX_HOME/auth.json)."""
from __future__ import annotations

from contextlib import suppress
import json
import os
import signal
import subprocess
import tempfile
import time
from typing import Any

from jsonschema import Draft202012Validator, SchemaError, ValidationError

from .base import LLMError, LLMResult, Usage, parse_json_object, strict_schema, validation_schema

_AUTH_HINTS = ("401", "403", "unauthorized", "not logged in", "login required",
               "token expired", "expired token", "refresh token", "authentication failed",
               "invalid credentials")

SYSTEM_PREAMBLE = (
    "You are a component of an automated Kubernetes incident-analysis system. "
    "Do NOT run any shell commands, do NOT read files, and do NOT call tools: "
    "answer only from the data in this prompt. Reply with a single JSON object that "
    "matches the provided output schema.\n\n"
)


class UnsentDeadline(Exception):
    """The guard did not release or the call expired before prompt delivery."""

    failure_code = "model_timeout"


class CodexCLIProvider:
    name = "codex_cli"

    def __init__(self, codex_bin: str = "codex", codex_home: str | None = None,
                 system_preamble: str | None = None):
        self.codex_bin = codex_bin
        self.codex_home = codex_home
        self.system_preamble = SYSTEM_PREAMBLE if system_preamble is None else system_preamble

    def _cmd(self, model: str, effort: str | None, schema_path: str, workdir: str) -> list[str]:
        cmd = [self.codex_bin, "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only",
               "--ignore-user-config", "--ignore-rules",
               "-C", workdir, "-m", model, "--output-schema", schema_path, "--json", "--color", "never"]
        # P15: read-only is NOT a no-read sandbox. These are prompt-only components, so remove the actual
        # tool channels as well as requesting no tools in the preamble. Flags were checked against the
        # deployed Codex feature catalog; the app must not inherit user MCP/plugins/hooks from CODEX_HOME.
        for feature in ("shell_tool", "unified_exec", "shell_snapshot", "view_image", "apps", "plugins", "remote_plugin",
                        "hooks", "multi_agent", "multi_agent_v2", "browser_use", "browser_use_external",
                        "browser_use_full_cdp_access", "computer_use", "code_mode_host", "image_generation",
                        "sleep_tool", "skill_search", "skill_mcp_dependency_install", "workspace_dependencies"):
            cmd += ["--disable", feature]
        if effort:
            cmd += ["-c", f"model_reasoning_effort={effort}"]
        cmd.append("-")
        return cmd

    def complete(self, role: str, prompt: str, schema: dict[str, Any], model: str,
                 effort: str | None, timeout: int, *, spawn_guard=None) -> LLMResult:
        # Do not pass API credentials or unrelated Secret environment values to the child.
        # CODEX_HOME is the approved, read-only OAuth Secret mount; never use API-key fallback.
        env = {k: v for k, v in os.environ.items() if k in (
            "PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
        )}
        if self.codex_home:
            env["CODEX_HOME"] = self.codex_home
        env["NO_COLOR"] = "1"
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="lp-codex-") as td:
            env["HOME"] = td  # no host dotfiles or other CLI credential stores
            schema_path = os.path.join(td, "schema.json")
            with open(schema_path, "w") as f:
                json.dump(strict_schema(schema), f)
            if spawn_guard is not None:
                # Emit the synchronous Application waiting event before the final fence,
                # so stdin delivery cannot queue behind an observer taking the mutex.
                from .progress import active
                if attempt := active():
                    attempt.mode_changed("messages")
            try:
                cmd = self._cmd(model, effort, schema_path, td)
                deadline = spawn_guard() if spawn_guard is not None else None
                if deadline is not None and time.monotonic() >= deadline:
                    raise UnsentDeadline()
                proc = subprocess.Popen(cmd, cwd=td, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, start_new_session=True)
            except FileNotFoundError as exc:
                raise LLMError("config", f"codex binary not found: {self.codex_bin}") from exc
            try:
                from .progress import active, PublicOutput, communicate_jsonl
                progress = active()
                payload = self.system_preamble + prompt
                if deadline is not None:
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        raise UnsentDeadline()
                if progress is None:
                    stdout, stderr = proc.communicate(payload, timeout=timeout)
                else:
                    if spawn_guard is None:
                        progress.mode_changed("messages")
                    public = PublicOutput()
                    def receive(line):
                        try:
                            ev = json.loads(line)
                            item = ev.get("item") or {}
                            # Reasoning, commands, raw errors and diagnostics never reach the observer.
                            if (ev.get("type") in ("item.updated", "item.completed")
                                    and item.get("type") == "agent_message"
                                    and isinstance(item.get("text"), str)):
                                public.add(item["text"], replace=True)
                        except (ValueError, TypeError, AttributeError):
                            pass
                    stdout, stderr = communicate_jsonl(proc, payload, timeout, receive,
                                                       **({'deadline': deadline} if deadline is not None else {}))
                if deadline is not None:
                    duration_ms = int((time.monotonic() - t0) * 1000)
                    return self._parse(stdout, stderr, proc.returncode, duration_ms, model, effort, schema)
            except BaseException as exc:
                timed_out = isinstance(exc, subprocess.TimeoutExpired)
                if deadline is None and not timed_out:
                    raise
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if deadline is None:
                    proc.communicate()  # Existing Core timeout cleanup.
                if not timed_out:
                    raise
                raise LLMError("timeout", f"codex exec exceeded {timeout}s",
                               duration_ms=int((time.monotonic() - t0) * 1000))
            finally:
                if deadline is not None:
                    # A selector or pipe failure also rules out using communicate() to clean up.
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            with suppress(OSError):
                                pipe.close()
                    proc.wait()
        duration_ms = int((time.monotonic() - t0) * 1000)
        return self._parse(stdout, stderr, proc.returncode, duration_ms, model, effort, schema)

    def _parse(self, stdout: str, stderr: str, rc: int, duration_ms: int, model: str,
               effort: str | None, schema: dict[str, Any]) -> LLMResult:
        usage = Usage()
        final_text: str | None = None
        errors: list[str] = []
        completed = False
        failed = False
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            t = ev.get("type")
            item = ev.get("item")
            if t == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
                final_text = item.get("text") if isinstance(item.get("text"), str) else None
            elif t == "turn.completed":
                completed = True
                u = ev.get("usage") or {}
                usage = Usage(
                    input_tokens=u.get("input_tokens"),
                    output_tokens=u.get("output_tokens"),
                    cached_input_tokens=u.get("cached_input_tokens"),
                    reasoning_output_tokens=u.get("reasoning_output_tokens"),
                )
            elif t in ("error", "turn.failed"):
                failed = failed or t == "turn.failed"
                error = ev.get("error")
                msg = ev.get("message") or (error.get("message") if isinstance(error, dict) else error)
                errors.append(str(msg or "provider error"))
        if rc != 0 or failed or not completed or final_text is None:
            # CLI diagnostics may contain arbitrary OAuth material (not necessarily a known
            # token shape). Classify from raw output, but never persist/return that output.
            diagnostic = " | ".join(errors) + " " + (stderr or "")
            low = diagnostic.lower()
            from .codex_pool import classify_quota, parse_reset_seconds
            # Usage-limit text is checked first: a limit message can also contain "429"/"token" words.
            if classify_quota(low) and not any(h in low for h in ("unauthorized", "not logged in", "login required", "token expired")):
                err = LLMError("quota", "codex usage limit reached", usage=usage, duration_ms=duration_ms)
                err.reset_seconds = parse_reset_seconds(low)   # a number only, never the raw text
                raise err
            kind = "auth" if any(h in low for h in _AUTH_HINTS) else "provider"
            raise LLMError(kind, "codex authentication failed" if kind == "auth" else
                           "codex execution failed or did not complete",
                           usage=usage, duration_ms=duration_ms)
        try:
            data = parse_json_object(final_text)
        except LLMError as e:
            e.usage, e.duration_ms = usage, duration_ms
            raise
        try:
            Draft202012Validator(validation_schema(schema)).validate(data)
        except SchemaError:
            raise LLMError("config", "invalid output schema", usage=usage,
                           duration_ms=duration_ms) from None
        except ValidationError:
            # Validation errors include raw model output; never chain their traceback.
            raise LLMError("invalid_output", "schema validation failed", usage=usage,
                           duration_ms=duration_ms) from None
        return LLMResult(text=final_text, data=data, usage=usage, duration_ms=duration_ms,
                         provider=self.name, model=model, effort=effort)
