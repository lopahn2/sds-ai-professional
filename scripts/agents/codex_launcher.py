"""Command construction and session lifecycle for the authenticated codex-agent.sh launcher."""

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile


ROLE_SANDBOX = {
    "implementer": "workspace-write", "ops": "workspace-write",
    "evaluator": "read-only", "ops-host": "danger-full-access",
}
SCRATCHPAD = "/private/tmp/claude-501/-Users-user-sds-ai-professional/0d218406-7250-466a-806f-74ec275c2abe/scratchpad"


def check_role_settings(role, model, effort, max_threads):
    required = ("gpt-6.2-sol", "xhigh") if role == "evaluator" else ("gpt-6.2-astra", "high")
    if (model, effort) != required:
        raise ValueError(f"{role or 'legacy sandbox'} requires --model {required[0]} --effort {required[1]}")
    if role == "evaluator" and max_threads != 1:
        raise ValueError("evaluator requires --max-threads 1")


def thread_limit(value):
    if not re.fullmatch(r"0*([1-9]|1[0-6])", value):
        raise argparse.ArgumentTypeError("--max-threads must be an integer from 1 to 16")
    return int(value.lstrip("0"))


def session_name(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", value):
        raise argparse.ArgumentTypeError("expected a session name matching [a-z0-9][a-z0-9-]{0,62}")
    return value


def options():
    parser = argparse.ArgumentParser(prog="codex-agent.sh", allow_abbrev=False)
    session = parser.add_mutually_exclusive_group()
    for name in ("session", "resume", "close"):
        session.add_argument("--" + name, metavar="NAME", type=session_name)
    policy = parser.add_mutually_exclusive_group()
    policy.add_argument("--role", choices=ROLE_SANDBOX)
    policy.add_argument("--sandbox", choices=("workspace-write", "read-only"))
    parser.add_argument("--add-dir", action="append")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--max-threads", type=thread_limit)
    for name in ("cd", "prompt", "out", "log", "schema"):
        parser.add_argument("--" + name)
    for name in ("ack-host-access", "ephemeral", "print-args"):
        parser.add_argument("--" + name, action="store_true")
    # argparse otherwise mistakes a single-dash prompt filename for an option.
    tokens = iter(sys.argv[1:])
    arguments = []
    for token in tokens:
        if token == "--prompt":
            value = next(tokens, None)
            if value is None or value.startswith("--"):
                parser.error("missing value for --prompt")
            token = "--prompt=" + value
        arguments.append(token)
    args = parser.parse_args(arguments)
    required_values = (value for key, value in vars(args).items() if key not in ("log", "schema"))
    if "" in required_values or "" in (args.add_dir or []):
        parser.error("option values must be nonempty")
    if args.resume or args.close:
        if args.resume and os.environ.get("CODEX_REVIEW_SESSION") == "1":
            # The wrapper asserts its fixed profile. The saved role and profile are checked separately.
            check_role_settings("evaluator", args.model, args.effort, 1)
        elif args.model or args.effort:
            parser.error("--model and --effort are only valid on an opening turn")
        for key in ("role", "sandbox", "cd", "add_dir", "max_threads", "ephemeral"):
            if getattr(args, key):
                parser.error(f"--{key.replace('_', '-')} is only valid on an opening turn")
    else:
        if not (args.model and args.effort and args.cd and Path(args.cd).is_dir()):
            parser.error("opening a turn requires --model, --effort and a valid --cd directory")
        if args.max_threads is None:
            args.max_threads = 1 if args.role == "evaluator" else 8
        check_role_settings(args.role, args.model, args.effort, args.max_threads)
        if args.add_dir and args.role != "ops":
            parser.error("--add-dir requires --role ops")
        if args.ephemeral and args.session:
            parser.error("--ephemeral and --session cannot be combined")
    if args.close:
        if any(value is not None for value in (args.prompt, args.out, args.log, args.schema)) or args.ack_host_access:
            parser.error("--close takes only a session name and optional --print-args")
    elif not (args.prompt and Path(args.prompt).is_file() and args.out):
        parser.error("a turn requires a --prompt file and --out")
    return args


def opening_profile(args):
    cwd = Path(args.cd).resolve(strict=True)
    sandbox = ROLE_SANDBOX.get(args.role, args.sandbox or "read-only")
    roots = [str(cwd)] if sandbox == "workspace-write" else []
    if args.role == "ops":
        git = subprocess.run(["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             stdout=subprocess.PIPE, text=True)
        if git.returncode:
            raise ValueError("--role ops requires a Git repository at --cd")
        extra = [git.stdout.rstrip("\n"), SCRATCHPAD, Path.home() / "Library/Application Support/LiveProbe/runners",
                 Path.home() / ".kube", *(args.add_dir or [])]
        if args.session:
            roots.extend(str((cwd / path).resolve()) for path in extra)
            roots = list(dict.fromkeys(roots))
        else:
            roots.extend(map(str, extra))
    return dict(role=args.role, sandbox_mode=sandbox, writable_roots=roots,
                network_access=args.role in ("ops", "ops-host"), model=args.model,
                effort=args.effort, max_threads=args.max_threads, cwd=str(cwd))


def check_saved_profile(profile):
    # Validate the role and its permissions together before using any saved values as CLI options.
    role, sandbox, roots = profile["role"], profile["sandbox_mode"], profile["writable_roots"]
    check_role_settings(role, profile["model"], profile["effort"], profile["max_threads"])
    if role is None:
        valid_mode = sandbox in ("workspace-write", "read-only")
    else:
        valid_mode = role in ROLE_SANDBOX and sandbox == ROLE_SANDBOX[role]
    if not valid_mode or profile["network_access"] is not (role in ("ops", "ops-host")):
        raise ValueError("invalid saved sandbox or network settings")
    cwd = profile["cwd"]
    if not (isinstance(cwd, str) and os.path.isabs(cwd) and isinstance(roots, list) and
            all(isinstance(p, str) and os.path.isabs(p) for p in roots)):
        raise ValueError("invalid saved cwd or writable roots")
    if (sandbox == "workspace-write" and cwd not in roots) or (sandbox != "workspace-write" and roots):
        raise ValueError("saved writable roots are inconsistent with the sandbox")
    if not (type(profile["max_threads"]) is int and 1 <= profile["max_threads"] <= 16):
        raise ValueError("invalid saved turn settings")
    if not valid_id(profile["session_id"]):
        raise ValueError("invalid saved session ID")
    if os.environ.get("CODEX_REVIEW_SESSION") == "1":
        if role != "evaluator":
            raise ValueError("review requires an evaluator session")


def command(args, profile):
    sandbox = profile["sandbox_mode"]
    roots = profile["writable_roots"]
    argv = ["exec"]
    if args.resume:
        argv += ["resume", profile["session_id"]]
    argv += ["-m", profile["model"], "-c", "model_reasoning_effort=" + profile["effort"],
             "-c", f"agents.max_threads={profile['max_threads']}"]
    # Codex 0.172 checks multi_agent_v2 before agents.enabled. Apply both on every turn.
    argv += ["-c", "agents.enabled=false", "-c", "features.multi_agent_v2=false"]
    if args.resume:
        argv += ["-c", "sandbox_mode=" + sandbox]
    else:
        argv += ["-s", sandbox]
    if sandbox == "workspace-write" and (args.session or args.resume):
        # JSON strings with literal Unicode are also TOML basic strings.
        array = json.dumps(roots, ensure_ascii=False).replace("\x7f", "\\u007f")
        argv += ["-c", "sandbox_workspace_write.writable_roots=" + array,
                 "-c", "sandbox_workspace_write.network_access=" + str(profile["network_access"]).lower()]
    elif profile["role"] == "ops":
        argv += ["-c", "sandbox_workspace_write.network_access=true"]
    if not args.resume:
        for root in roots[1:]:
            argv += ["--add-dir", root]
        argv += ["-C", profile["cwd"] if args.session else args.cd]
    argv += ["--skip-git-repo-check"]
    if args.ephemeral:
        argv += ["--ephemeral"]
    if args.session:
        argv += ["--json"]
    argv += ["-o", args.out]
    if args.schema:
        argv += ["--output-schema", args.schema]
    if args.resume:
        argv.append("-")
    return argv


def auth_fail(message):
    print(f"auth refused: {message}", file=sys.stderr)
    raise SystemExit(3)


def authenticated_home():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    os.environ["CODEX_HOME"] = str(home)
    if "OPENAI_API_KEY" in os.environ or "CODEX_API_KEY" in os.environ:
        auth_fail("OPENAI_API_KEY or CODEX_API_KEY is set. Unset both to use ChatGPT login.")
    os.environ.pop("OPENAI_BASE_URL", None)
    try:
        with (home / "auth.json").open(encoding="utf-8") as source:
            auth = json.load(source)
    except (OSError, ValueError):
        auth_fail("Could not verify auth.json. A readable ChatGPT login file is required.")
    if not isinstance(auth, dict):
        auth_fail("Could not verify auth.json. A readable ChatGPT login file is required.")
    if auth.get("OPENAI_API_KEY") not in (None, ""):
        auth_fail("auth.json contains an OPENAI_API_KEY field with a value.")
    if auth.get("auth_mode") != "chatgpt":
        auth_fail("auth.json must have auth_mode set to chatgpt.")
    return home


def select_binary(candidates):
    selected = candidates[0]
    if not os.environ.get("CODEX_BIN"):
        # Keep the shell launcher's version ordering, including the last install on ties.
        versions = {}
        for candidate in candidates:
            if not shutil.which(candidate):
                continue
            probe = subprocess.run([candidate, "--version"], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, check=True)
            fields = probe.stdout.split()
            if len(fields) >= 2:
                versions[fields[1]] = candidate
        selected = "codex"
        if versions:
            ordered = subprocess.check_output(["sort", "-V"], input="\n".join(versions) + "\n", text=True)
            selected = versions[ordered.splitlines()[-1]]
        if "CODEX_BIN" in os.environ:
            os.environ["CODEX_BIN"] = selected  # HEAD updates an explicitly exported empty value.
    try:
        status = subprocess.run([selected, "login", "status"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError:
        auth_fail("The selected Codex CLI could not run login status.")
    if status.returncode == 0 and b"Logged in using ChatGPT" in status.stdout.splitlines():
        return selected
    auth_fail("The selected Codex CLI must report that it is logged in using ChatGPT.")


def check_memory():
    result = subprocess.run([Path(__file__).with_name("mem-check.sh")], stdout=subprocess.PIPE, text=True)
    report = result.stdout.strip()
    if result.returncode == 2:
        print(f"memory refused: Free host memory before starting a new Codex agent. {report}", file=sys.stderr)
        raise SystemExit(4)
    if result.returncode == 1:
        print(f"memory warning: {report}", file=sys.stderr)
    elif result.returncode:
        print(f"memory warning: memory check failed with exit {result.returncode}.", file=sys.stderr)


@contextmanager
def session_lock(lock):
    if lock is None:
        yield
        return
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ValueError(f"session is locked: {lock}") from None
    try:
        os.close(fd)
        yield
    finally:
        lock.unlink()


@contextmanager
def evaluator_lock(directory):
    create_registry(directory)
    # Keep the inode in place so all worktrees contend on the same kernel lock.
    fd = os.open(directory / ".evaluator.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another evaluator turn is active") from None
        try:
            yield fd
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def save_session(path, profile, *, exclusive=False):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as target:
        temp = Path(target.name)
        try:
            os.fchmod(target.fileno(), 0o600)
            json.dump(profile, target, ensure_ascii=False, indent=2)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
            if exclusive:
                try:
                    os.link(temp, path)  # Atomically create the name with a complete opening record.
                except FileExistsError:
                    raise ValueError(f"session name already reserved: {path.stem}") from None
            else:
                os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", value) is not None


def run_turn(args, profile, argv, binary, evaluator_fd):
    if args.resume:
        # Resolve a relative executable against the caller before changing cwd.
        # Prefixing the cwd leaves symlinks followed by '..' for the OS to traverse.
        executable = shutil.which(binary)
        if executable is None:
            raise ValueError("selected Codex CLI is no longer executable")
        binary = os.path.join(os.getcwd(), executable)
    with open(args.prompt, "rb") as prompt, open(args.log, "wb", buffering=0) as log:
        kwargs = dict(stdin=prompt, stderr=log, cwd=profile["cwd"] if args.resume else None)
        if evaluator_fd is not None:
            # Keep the evaluator exclusive if the launcher dies while the CLI is still running.
            kwargs["pass_fds"] = (evaluator_fd,)
        if not args.session:
            subprocess.run([binary, *argv], stdout=log, check=True, **kwargs)
            return None

        # rust-v0.172.0 codex-rs/exec/src/exec_events.rs: ThreadEvent is tagged by "type".
        # Read stdout separately from stderr so diagnostics cannot supply the session ID.
        ids = []
        with subprocess.Popen([binary, *argv], stdout=subprocess.PIPE, **kwargs) as proc:
            for line in proc.stdout:
                log.write(line)
                try:
                    event = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(event, dict) and event.get("type") == "thread.started":
                    ids.append(event.get("thread_id"))
            status = proc.wait()
        if status:
            raise subprocess.CalledProcessError(status, argv)
        if len(ids) != 1 or not valid_id(ids[0]):
            raise ValueError("expected one thread.started event with a thread_id on Codex stdout")
        return ids[0]


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def turn_paths(args, persistent):
    # Resolve against the caller's cwd before resuming in the opening cwd. A
    # symlink followed by '..' must be traversed before '..' is interpreted.
    args.log = args.log or args.out + ".log"
    output = Path(args.out).resolve()
    log = Path(args.log).resolve()
    if persistent:
        args.out, args.log = str(output), str(log)
        if args.schema:
            args.schema = str(Path(args.schema).resolve())
    return output, log


def check_registry(directory):
    if directory.is_symlink():
        raise ValueError(f"session registry must be a private directory: {directory}")
    if directory.exists() and (not directory.is_dir() or stat.S_IMODE(directory.stat().st_mode) != 0o700):
        raise ValueError(f"session registry must be a directory with mode 0700: {directory}")


def create_registry(directory):
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        check_registry(directory)
    else:
        directory.chmod(0o700)  # Keep the directory usable under a restrictive caller umask.


def same_file(left, right):
    if left == right:
        return True
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False


def check_reserved(path, directory):
    if any(same_file(parent, directory) for parent in (path, *path.parents)):
        raise ValueError(f"path is inside the session registry: {path}")
    # A hard link outside the registry can still overwrite an authoritative record.
    if path.exists() and path.stat().st_nlink > 1 and directory.is_dir():
        if any(same_file(path, entry) for entry in directory.iterdir()):
            raise ValueError(f"path aliases session registry metadata or lock: {path}")


def read_record(path):
    with path.open(encoding="utf-8") as source:
        record = json.load(source)
    if not isinstance(record, dict):
        raise ValueError(f"expected a session record: {path}")
    return record


def open_state(path, name):
    state = read_record(path)
    if state["name"] != name:
        raise ValueError("session name differs from its registered name")
    if state["status"] != "open":
        raise ValueError("session is not open")
    check_saved_profile(state)
    if type(state["turns"]) is not int or state["turns"] < 1:
        raise ValueError("invalid registered turn count")
    return state


def finish_opening(path, state, session_id):
    # Different names may open concurrently. Serialize only the ID check and
    # publication so two names can never resume the same Codex thread.
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        for entry in path.parent.glob("*.json"):
            if read_record(entry).get("session_id") == session_id:
                raise ValueError("Codex thread ID is already registered")
        save_session(path, dict(state, session_id=session_id, status="open", turns=1))
    finally:
        os.close(directory_fd)


def print_preview(args, path, profile, argv):
    print("auth: chatgpt", file=sys.stderr)
    if path and not args.close:
        print(f"cwd: {shlex.quote(profile['cwd'])}", file=sys.stderr)
        print(f"sandbox: {profile['sandbox_mode']}, network: {profile['network_access']}, "
              f"writable roots: {json.dumps(profile['writable_roots'])}", file=sys.stderr)
    print(shlex.join(argv))


def main(candidates):
    home = authenticated_home()
    args = options()
    name = args.session or args.resume or args.close
    directory = home / "claude-launcher-sessions"
    path = directory / (name + ".json") if name else None
    if args.session and not args.print_args:
        create_registry(directory)
    elif name:
        check_registry(directory)
    if not args.close:
        for dest in turn_paths(args, persistent=bool(name)):
            check_reserved(dest, directory)

    lock = path.with_suffix(".lock") if path else None
    if args.session and args.print_args and not directory.exists():
        lock = None  # Preview of the first open leaves the registry absent.
    with session_lock(lock), ExitStack() as turn_locks:
        if args.resume or args.close:
            profile = open_state(path, name)
            if args.resume:
                for saved in (profile["cwd"], *profile["writable_roots"]):
                    if os.path.realpath(saved) != saved:
                        raise ValueError(f"registered path now resolves to a different location: {saved}")
        else:
            profile = opening_profile(args)
        if not args.close and profile["sandbox_mode"] == "danger-full-access" and not args.ack_host_access:
            raise ValueError("--role ops-host requires --ack-host-access")
        argv = ["close", name] if args.close else command(args, profile)
        if args.print_args:
            if args.session and os.path.lexists(path):
                raise ValueError(f"session name already reserved: {name}")
            select_binary(candidates)
            print_preview(args, path, profile, argv)
            return

        evaluator_fd = None
        if not args.close and profile["role"] == "evaluator":
            evaluator_fd = turn_locks.enter_context(evaluator_lock(directory))
        if args.session:
            profile.update(name=name, session_id=None, status="opening", turns=0, opened_at=timestamp())
            save_session(path, profile, exclusive=True)
        try:
            binary = select_binary(candidates)
            check_memory()
            if args.close:
                save_session(path, dict(profile, status="closed", closed_at=timestamp()))
                return
            session_id = run_turn(args, profile, argv, binary, evaluator_fd)
            if args.session:
                finish_opening(path, profile, session_id)
            elif args.resume:
                save_session(path, dict(profile, turns=profile["turns"] + 1, last_resumed_at=timestamp()))
        except (Exception, SystemExit, KeyboardInterrupt):
            if args.session:
                save_session(path, dict(profile, status="failed"))
            raise


if __name__ == "__main__":
    # The shell passes discovered binaries before the caller's public arguments.
    count = int(sys.argv[1])
    candidates = sys.argv[2:2 + count]
    del sys.argv[1:2 + count]
    try:
        main(candidates)
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode if error.returncode > 0 else 128 - error.returncode)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"launcher refused: {error}", file=sys.stderr)
        sys.exit(2)
