"""Read-only Phase 0 and freeze checks for installed host and product inputs."""

from collections import Counter
import ctypes
import errno
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess
from xml.parsers.expat import ExpatError
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .artifacts import clean
from .copy_namespace import COPY_NAMESPACE
from .eval_settings_profile import CONTROL_NAMESPACE, CORE_DEPLOYMENT, verify_runtime_profile

MIN_DISK = 20_000_000_000
MIN_INOTIFY = (8192, 524288)
REQUIRED_IMAGES = {"api", "application_worker", "dashboard", "alloy", "node_collector"}
RUNTIME_ROLES = {"api", "application_worker"}
LOG_SHIPPER_LABEL = "io.liveprobe.k3s-log-shipper"
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}$")
_HASH = re.compile(r"[a-f0-9]{64}$")
_PYTHON_NAME = re.compile(r"python(?:3(?:\.[0-9]+t?)?)?")
# Use the checkout's installer rule. The installed release is inspected as data.
_normalize_loki_origin = import_module("scripts.ship-k3s-logs").normalize_loki_origin

POD_AUTH = r"""
import os, shutil, subprocess, sys
if sys.argv[1] == "application_worker":
    os.environ["CODEX_HOME"] = os.environ["APPLICATION_CODEX_HOME"]
if "OPENAI_API_KEY" in os.environ or not shutil.which("codex"):
    raise SystemExit(1)
result = subprocess.run(["codex", "login", "status"], capture_output=True, text=True, timeout=20)
if result.returncode != 0 or "Logged in using ChatGPT" not in (result.stdout + result.stderr).splitlines():
    raise SystemExit(1)
"""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def host_auth():
    if "OPENAI_API_KEY" in os.environ:
        return False
    response = subprocess.run(["codex", "login", "status"], capture_output=True, text=True, timeout=25)
    return response.returncode == 0 and "Logged in using ChatGPT" in (response.stdout + response.stderr).splitlines()


SERVING_DEPLOYMENTS = {"api": CORE_DEPLOYMENT, "application_api": "liveprobe-application-api",
                       "application_worker": "liveprobe-application-model-worker"}


def _controller(metadata, kind):
    owners = [ref for ref in metadata.get("ownerReferences", []) if ref.get("controller") is True]
    if (len(owners) != 1 or owners[0].get("kind") != kind or owners[0].get("apiVersion") != "apps/v1"
            or not owners[0].get("name") or not owners[0].get("uid")):
        raise RuntimeError(f"unverified {kind} controller for {metadata.get('name')}")
    return owners[0]


def _verify_serving_pods(kube, target, deployment, pods):
    namespace = target["namespace"]
    if namespace != CONTROL_NAMESPACE:
        raise RuntimeError(f"unexpected serving namespace for {deployment}")
    def get(kind, name):
        return json.loads(kube("-n", namespace, "get", kind, name, "-o", "json"))
    live = get("deployment", deployment)
    meta = live["metadata"]
    selector = live["spec"]["selector"]
    labels = selector.get("matchLabels", {})
    if (meta["name"] != deployment or meta["namespace"] != namespace or not meta["uid"]
            or meta.get("deletionTimestamp") or not labels or selector.get("matchExpressions")
            or target["selector"] != ",".join(f"{key}={labels[key]}" for key in sorted(labels))):
        raise RuntimeError(f"proof selector differs from serving Deployment {deployment}")
    for pod in pods:
        replica = _controller(pod["metadata"], "ReplicaSet")
        rs = get("replicaset", replica["name"])["metadata"]
        owner = _controller(rs, "Deployment")
        if (pod["metadata"]["namespace"] != namespace or rs["namespace"] != namespace
                or rs["name"] != replica["name"] or rs["uid"] != replica["uid"] or rs.get("deletionTimestamp")
                or owner["name"] != deployment or owner["uid"] != meta["uid"]):
            raise RuntimeError(f"Pod {pod['metadata']['name']} is outside serving Deployment {deployment}")


def inspect_pods(kube, targets, product, *, check_auth=False, verify_serving=False):
    images, settings = {}, {}
    for role, target in sorted(targets.items()):
        namespace, selector, container = (target[key] for key in ("namespace", "selector", "container"))
        items = json.loads(kube("-n", namespace, "get", "pods", "-l", selector, "-o", "json"))["items"]
        digests = set()
        idle_samples = []
        if not items:
            raise RuntimeError(f"no running pods for {role}")
        if verify_serving and role in SERVING_DEPLOYMENTS:
            _verify_serving_pods(kube, target, SERVING_DEPLOYMENTS[role], items)
        for pod in items:
            status = next((s for s in pod.get("status", {}).get("containerStatuses", [])
                           if s["name"] == container), None)
            matched = _DIGEST.search(status.get("imageID", "")) if status else None
            if not status or not status.get("ready") or not matched or pod["metadata"].get("deletionTimestamp"):
                raise RuntimeError(f"unverified image digest for {role}")
            digests.add(matched.group())
            if role in RUNTIME_ROLES:
                name = pod["metadata"]["name"]
                runtime = product.runtime_settings(role, namespace, name, container)
                key = "config_hash" if role == "api" else "settings_digest"
                value = runtime.get(key)
                if (not isinstance(value, str) or not _HASH.fullmatch(value)
                        or role == "application_worker" and runtime.get("ready") is not True):
                    raise RuntimeError(f"unverified runtime settings for {role}")
                if role == "api" and "idle" in runtime:
                    # Activity can change between pod reads. Compare the pinned settings separately.
                    runtime = dict(runtime)
                    idle_samples.append(runtime.pop("idle"))
                if role in settings and settings[role] != runtime:
                    raise RuntimeError(f"mixed runtime settings for {role}")
                settings[role] = runtime
                if check_auth:
                    try:
                        kube("-n", namespace, "exec", "-i", name, "-c", container,
                             "--", "python", "-", role, input=POD_AUTH)
                    except (RuntimeError, subprocess.TimeoutExpired, OSError):
                        raise RuntimeError(f"Codex CLI authentication check failed for {role}") from None
            else:
                spec = next(c for c in pod["spec"]["containers"] if c["name"] == container)
                if any(env["name"] == "OPENAI_API_KEY" for env in spec.get("env", [])):
                    raise RuntimeError(f"API-key environment entry for {role}")
        if len(digests) != 1:
            raise RuntimeError(f"mixed image digests for {role}")
        if idle_samples:
            if len(idle_samples) != len(items) or any(type(idle) is not bool for idle in idle_samples):
                raise RuntimeError("unverified API idle state")
            settings[role]["idle"] = all(idle_samples)
        images[role] = {"image": digests.pop(), "worker_settings": settings.get(role, {}).get("settings_digest")}
    return images, settings


def runner_set(paths):
    if not {"source", "execution"} <= paths.keys():
        raise ValueError("provide source and execution runner release files")
    result = {}
    for role, file in paths.items():
        path = Path(file).resolve(strict=True)
        result[role] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return result


RUNNER_AGENTS = {"execution": ("runner-cluster", "cluster"), "source": ("source-worker", "source"),
                 "qa": ("qa-worker", "qa")}


class RetryableRead(RuntimeError):
    """The observation is unavailable and can be retried at the same checkpoint."""


class ProductNotIdle(RetryableRead):
    def __init__(self, inputs):
        super().__init__("evaluation is not idle or an evaluation incident is still open")
        self.inputs = inputs


def _runner_payload(args):
    # sandbox-exec replaces itself with this command at the same PID.
    return args[3:] if args[:2] == ["/usr/bin/sandbox-exec", "-f"] else args


class _ProcBSDShortInfo(ctypes.Structure):
    # Darwin sys/proc_info.h, PROC_PIDT_SHORTBSDINFO.
    _fields_ = [("pid", ctypes.c_uint32), ("ppid", ctypes.c_uint32), ("pgid", ctypes.c_uint32),
                ("status", ctypes.c_uint32), ("comm", ctypes.c_char * 16), ("flags", ctypes.c_uint32),
                ("uid", ctypes.c_uint32), ("remaining_ids", ctypes.c_uint32 * 6)]


def _darwin_process_args(pid, uid):
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    info = _ProcBSDShortInfo()
    size = ctypes.sizeof(info)
    if (lib.proc_pidinfo(pid, 13, ctypes.c_uint64(0), ctypes.byref(info), size) != size
            or info.pid != pid or info.uid != uid or info.status == 5):  # SZOMB
        return None

    # Darwin CTL_KERN/KERN_PROCARGS2 returns argc, executable path, padding and argv.
    # Read exactly argc strings. Anything after argv is outside the identity check.
    mib = (ctypes.c_int * 3)(1, 49, pid)
    data = bytearray(os.sysconf("SC_ARG_MAX"))
    buffer = (ctypes.c_char * len(data)).from_buffer(data)
    length = ctypes.c_size_t(len(data))
    if lib.sysctl(mib, 3, buffer, ctypes.byref(length), None, ctypes.c_size_t(0)) != 0:
        return None
    end = length.value
    if not 4 < end <= len(data):
        return None
    argc, = struct.unpack_from("=i", data)
    offset = data.find(b"\0", 4, end)
    if offset < 0 or not 0 < argc <= end:
        return None
    while offset < end and data[offset] == 0:
        offset += 1
    args = []
    for _ in range(argc):
        boundary = data.find(b"\0", offset, end)
        if boundary < 0:
            return None
        args.append(os.fsdecode(bytes(data[offset:boundary])))
        offset = boundary + 1
    return args


def _matches_runner_command(actual, loaded):
    if actual == loaded:
        return True
    payload = _runner_payload(loaded)
    if not actual or not payload or actual[1:] != payload[1:]:
        return False
    if actual[0] == payload[0]:
        return True
    if not Path(actual[0]).is_absolute() or not Path(payload[0]).is_absolute():
        return False
    executable = Path(actual[0]).resolve(strict=True)
    interpreter = Path(payload[0]).resolve(strict=True)
    if interpreter == executable:
        return True
    # A macOS framework Python re-execs its own version's Python.app binary.
    version = interpreter.parent.parent
    return (interpreter.parent.name == "bin" and version.parent.name == "Versions"
            and version.parent.parent.name in ("Python.framework", "Python3.framework")
            and executable == (version / "Resources/Python.app/Contents/MacOS/Python").resolve(strict=True))


def _runner_pid_matches(pid, args):
    try:
        os.kill(pid, 0)
        return True
    except OverflowError:
        return False
    except OSError as exc:
        if exc.errno != errno.EPERM:
            return False
    try:
        return _matches_runner_command(_darwin_process_args(pid, os.getuid()), args)
    except (AttributeError, OSError, RuntimeError, ValueError):
        return False


def _running_agent_args(service, role):
    try:
        output = subprocess.run(["launchctl", "print", service], check=True, capture_output=True,
                                text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise RetryableRead(f"cannot read active {role} runner LaunchAgent") from None
    pid = _launchctl_field(output, "pid") or ""
    if _launchctl_field(output, "state") != "running" or not re.fullmatch(r"[1-9][0-9]{0,9}", pid):
        raise RetryableRead(f"active {role} runner LaunchAgent has no running PID")
    blocks = re.findall(r"^\targuments = \{\n((?:\t\t[^\n]*\n)*)\t\}$", output, re.MULTILINE)
    program = _launchctl_field(output, "program")
    if len(blocks) != 1 or not program:
        raise RetryableRead(f"cannot read active {role} runner LaunchAgent arguments")
    args = [line[2:] for line in blocks[0].splitlines()]
    if not args or args[0] != program:
        raise RuntimeError(f"active {role} runner LaunchAgent program differs from its arguments")
    if not _runner_pid_matches(int(pid), args):
        raise RetryableRead(f"cannot confirm live PID for active {role} runner LaunchAgent")
    return args


def active_runner_releases(bound):
    """Resolve the runner entry point and its imported worker from the loaded job."""
    active = {}
    for key, (label, role) in RUNNER_AGENTS.items():
        service = f"gui/{os.getuid()}/local.liveprobe.{label}"
        args = _runner_payload(_running_agent_args(service, role))
        try:
            interpreter = Path(args.pop(0))
            if not interpreter.is_absolute() or not _PYTHON_NAME.fullmatch(interpreter.name):
                raise ValueError
            if args[:1] == ["-IB"]:
                args.pop(0)
            if (args[1:2] != ["run"] or args.count("--repo-root") != 1 or args.count("--role") != 1
                    or args[args.index("--role") + 1] != role):
                raise ValueError
            script = Path(args[0])
            root = Path(args[args.index("--repo-root") + 1])
            if not root.is_absolute() or not script.is_absolute() or script.resolve(strict=True) != (
                    root.resolve(strict=True) / "scripts/liveprobe-application-runner.py"):
                raise ValueError
            active[key] = script
            active[key + "_worker"] = script.resolve().parents[1] / "liveprobe/application_runner/worker.py"
        except (OSError, IndexError, ValueError, RuntimeError):
            raise RuntimeError(f"cannot verify active {role} runner LaunchAgent") from None
    if runner_set(active) != {key: bound.get(key) for key in active}:
        raise RuntimeError("active runner releases differ from the bound freeze")


class LogShipperError(RuntimeError):
    """The installed host log shipper could not be verified."""


def _valid_log_shipper_arguments(arguments):
    # Match the argument vector emitted by scripts/ship-k3s-logs.py's installer.
    if (not isinstance(arguments, list) or len(arguments) not in (8, 10)
            or not all(isinstance(arg, str) and arg and arg.isprintable() for arg in arguments)
            or arguments[2::2] not in (["--log", "--state", "--loki"],
                                      ["--log", "--state", "--loki", "--klog-timezone"])):
        return False
    interpreter, script, log, state = map(Path, (arguments[0], arguments[1], arguments[3], arguments[5]))
    if (not all(path.is_absolute() for path in (interpreter, script, log, state))
            or not _PYTHON_NAME.fullmatch(interpreter.name) or script.name != "ship-k3s-logs.py"
            or _normalize_loki_origin(arguments[7]) is None
            or clean(arguments) != arguments):
        return False
    if len(arguments) == 10:
        try:
            ZoneInfo(arguments[9])
        except (ValueError, ZoneInfoNotFoundError):
            return False
    return True


def _log_shipper_schedule(agent):
    schedule = {"start_interval": agent.get("StartInterval"), "run_at_load": agent.get("RunAtLoad", False),
                "keep_alive": agent.get("KeepAlive", False)}
    start_interval = schedule["start_interval"]
    if (type(start_interval) is not int or start_interval <= 0
            or type(schedule["run_at_load"]) is not bool or type(schedule["keep_alive"]) is not bool):
        raise LogShipperError("invalid scheduling settings in the installed log shipper LaunchAgent plist")
    return schedule


def _launchctl_field(output, key):
    values = re.findall(rf"^\t{key} = ([^\n]*)$", output, re.MULTILINE)
    return values[0] if len(values) == 1 else None


def _check_active_log_shipper(plist, arguments, schedule):
    service = f"gui/{os.getuid()}/{LOG_SHIPPER_LABEL}"
    try:
        result = subprocess.run(["launchctl", "print", service], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise LogShipperError("active log shipper LaunchAgent is unavailable") from None
    if result.returncode != 0:
        raise LogShipperError("active log shipper LaunchAgent is unavailable")
    # launchctl print is diagnostic output. An unrecognized layout cannot verify the job.
    output = result.stdout
    if _launchctl_field(output, "path") != str(plist):
        raise LogShipperError("active log shipper LaunchAgent does not match the installed plist path")
    block = re.search(r"^\targuments = \{\n((?:\t\t[^\n]*\n)*)\t\}$", output, re.MULTILINE)
    if (block is None or _launchctl_field(output, "arguments") != "{"
            or [line[2:] for line in block[1].splitlines()] != arguments
            or _launchctl_field(output, "program") != arguments[0]):
        raise LogShipperError("active log shipper LaunchAgent does not match the installed ProgramArguments")
    properties = _launchctl_field(output, "properties")
    flags = properties.split(" | ") if properties is not None else []
    if (_launchctl_field(output, "run interval") != f"{schedule['start_interval']} seconds"
            or properties is None
            or ("runatload" in flags) != schedule["run_at_load"]
            or ("keepalive" in flags) != schedule["keep_alive"]
            # Conditional KeepAlive can appear in a separate block without the keepalive property.
            or re.search(r"^\t(?:semaphores|event triggers) = ", output, re.MULTILINE)):
        raise LogShipperError("active log shipper LaunchAgent does not match the installed scheduling settings")


def log_shipper_inputs():
    plist = Path.home() / "Library" / "LaunchAgents" / f"{LOG_SHIPPER_LABEL}.plist"
    try:
        agent = plistlib.loads(plist.read_bytes())
    except (OSError, ValueError, ExpatError, AttributeError, IndexError, OverflowError):
        raise LogShipperError("cannot read the installed log shipper LaunchAgent plist") from None
    arguments = agent.get("ProgramArguments") if isinstance(agent, dict) else None
    if (not _valid_log_shipper_arguments(arguments)
            or agent.get("Label") != LOG_SHIPPER_LABEL
            or agent.get("Program", arguments[0]) != arguments[0]):
        raise LogShipperError("invalid ProgramArguments in the installed log shipper LaunchAgent plist")
    schedule = _log_shipper_schedule(agent)
    _check_active_log_shipper(plist, arguments, schedule)
    try:
        script = Path(arguments[1]).resolve(strict=True)
        # Match ship-k3s-logs.py's import root, including when its path is a symlink.
        redactor = script.parents[1] / "liveprobe" / "app" / "redact.py"
        if not script.is_file() or not redactor.is_file():
            raise FileNotFoundError
        return {"script_sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
                "redactor_sha256": hashlib.sha256(redactor.read_bytes()).hexdigest(),
                "program_arguments_sha256": digest(arguments), "plist_path": str(plist), "schedule": schedule}
    except (OSError, ValueError, IndexError, RuntimeError):
        raise LogShipperError("cannot read the installed log shipper release script or redactor") from None


def freeze_inputs(spec, kube, product, *, auth=host_auth, verify_serving=False):
    if not auth():
        raise RuntimeError("host Codex CLI ChatGPT login check failed")
    if not REQUIRED_IMAGES <= spec["images"].keys():
        raise ValueError("phase spec must list all product images and collectors")
    images, runtime = inspect_pods(kube, spec["images"], product, check_auth=True, verify_serving=verify_serving)
    settings = runtime["api"]
    if settings["provider"] != "codex_cli" or settings["past_analysis_enabled"] is not True:
        raise RuntimeError("effective settings violate F1/F1a")
    profile = verify_runtime_profile(spec, settings, runtime["application_worker"]["settings_digest"])
    if type(settings.get("idle")) is not bool:
        raise RuntimeError("unverified API idle state")
    if COPY_NAMESPACE in settings["namespaces"]:
        raise RuntimeError("copy-test namespace is visible to LiveProbe")
    inputs = {"images": images, "runner_releases": runner_set(spec["runner_releases"]),
              "log_shipper": log_shipper_inputs(),
              "settings_hash": settings["settings_hash"], "config_hash": settings["config_hash"],
              "settings": clean(settings["settings"]), "evaluation_profile": profile,
              "prices": settings["prices"], "general_documents": settings["general_documents"],
              "required_sources": settings.get("required_sources", [])}
    if not settings["idle"]:
        raise ProductNotIdle(inputs)
    return inputs


def phase_zero(spec, kube, product, *, auth=host_auth, free=None, inotify=None, verify_serving=False):
    free = free or (lambda: shutil.disk_usage(Path.cwd()).free)
    inotify = inotify or read_inotify
    available = free()
    limits = inotify()
    if available < MIN_DISK:
        raise RuntimeError("host free disk below 20 GB")
    if len(limits) != len(MIN_INOTIFY) or any(value < minimum for value, minimum in zip(limits, MIN_INOTIFY)):
        raise RuntimeError("inotify bounds below the frozen thresholds")
    return freeze_inputs(spec, kube, product, auth=auth, verify_serving=verify_serving), {"free_disk_bytes": available, "inotify": limits}


def read_inotify():
    result = subprocess.run(["rdctl", "shell", "sysctl", "-n", "fs.inotify.max_user_instances",
                             "fs.inotify.max_user_watches"], text=True, capture_output=True, check=True, timeout=30)
    return tuple(int(value) for value in result.stdout.split())


def expected_counts(freeze, valid_runs):
    counts = Counter(dict.fromkeys(freeze.get("required_sources", []), 0))
    counts.update(row["source"] for row in freeze["general_documents"])
    counts.update({
        "past-analysis": sum(row["product"]["has_analysis"] for row in valid_runs),
        "verified-resolution": sum(row["resolution"]["verified"] for row in valid_runs),
        "observed-resolution": 0,
    })
    return dict(counts)
