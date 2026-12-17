"""Diagnostics from the log pipeline."""
import json
import re
from dataclasses import dataclass


_DIAGNOSTIC = re.compile(
    r'(?:\[[a-z0-9][a-z0-9.-]*(?: previous container)?\] )?'
    r'(?ai:failed to create fsnotify watcher: too many open files)'
    r'(?: \(repeated \d+ times\))?'
)


def is_log_transport_diagnostic(line: str) -> bool:
    return _DIAGNOSTIC.fullmatch(line) is not None


_REDACTION_MARKER = r'\[REDACTED(?:_KEY_MATERIAL|_PRIVATE_KEY|_KEY|_JWT)?\]'
_POD_PATH_COMPONENT = rf'(?:[a-z0-9._-]|{_REDACTION_MARKER})+'
_POD_LOG_SYMLINK = re.compile(
    rf'failed to try resolving symlinks in path "/var/log/pods/{_POD_PATH_COMPONENT}/{_POD_PATH_COMPONENT}/[0-9]+\.log": (.*)'
)
_LSTAT_ERROR = re.compile(
    rf'lstat /(?:[a-zA-Z0-9._/-]|{_REDACTION_MARKER})+: (?:no such file or directory|permission denied|not a directory'
    r'|too many levels of symbolic links)'
)


def is_pod_log_reader_diagnostic(line: str) -> bool:
    match = _POD_LOG_SYMLINK.fullmatch(line)
    if not match:
        return False
    # Retained samples can stop in the middle of the syscall name.
    detail = match[1]
    return "lstat".startswith(detail) or _LSTAT_ERROR.fullmatch(detail) is not None


_KLOG_PREFIX = re.compile(
    r"^(?:[A-Z][a-z]{2} +\d{1,2} \d\d:\d\d:\d\d (?:\S+ ){1,3}\S+: +)?"
    r"[IWEF]\d{4} \d\d:\d\d:\d\d\.\d{1,6}\s+\d+\s+(?P<file>[\w.-]+):\d+\]\s+"
)

# Per-container rotation errors wrap failures to compress or clean up rotated files.
_CONTAINER_LOG_OPERATION = re.compile(
    r'''["']?(?:ReopenContainerLog\b[^"']*?\bfailed|Failed to rotate log for container)(?=$|[\s"':])'''
)
_LOG_MANAGER_FILE_OPERATION = re.compile(
    r'''["']?(?:Container log doesn't exist, reopen container log failed|Failed to rename rotated log)(?=$|[\s"':])'''
)


def is_kubelet_container_log_housekeeping(message: str, *, caller: str = "") -> bool:
    if prefix := _KLOG_PREFIX.match(message):
        caller = prefix["file"]
        message = message[prefix.end():]
    if _CONTAINER_LOG_OPERATION.match(message):
        return True
    filename = caller.partition(":")[0].rsplit("/", 1)[-1]
    return filename == "container_log_manager.go" and _LOG_MANAGER_FILE_OPERATION.match(message) is not None


_RUNTIME_CALLER = re.compile(r"(?:remote_runtime(?:_service)?|kuberuntime_[a-z_]+)\.go")
# Short-form messages omit "from runtime service". Distinguish CRI RuntimeService from ImageService.
_RUNTIME_METHODS = """
    Version Status RuntimeConfig UpdateRuntimeConfig RunPodSandbox StopPodSandbox RemovePodSandbox
    PodSandboxStatus ListPodSandbox StreamPodSandboxes CreateContainer StartContainer StopContainer
    RemoveContainer ListContainers StreamContainers ContainerStatus UpdateContainerResources ReopenContainerLog
    ExecSync Exec Attach PortForward ContainerStats ListContainerStats StreamContainerStats PodSandboxStats
    ListPodSandboxStats StreamPodSandboxStats CheckpointContainer CheckpointPod RestorePod GetContainerEvents
    ListMetricDescriptors ListPodSandboxMetrics StreamPodSandboxMetrics UpdatePodSandboxResources
""".split()
_RUNTIME_METHOD = re.compile(r"\b(?:" + "|".join(_RUNTIME_METHODS) + r")\b")
_RPC_CODE = re.compile(r"\bcode[ \t]*=[ \t]*(\w+)")
_KLOG_STAMP = r"[IWEF]\d{4} \d\d:\d\d:\d\d\.\d{1,6}[ \t]+\d+[ \t]+"
_KLOG_HEADER = re.compile(_KLOG_STAMP + r"(?P<file>[\w.-]+):\d+\][ \t]+")


def _probe_marker(result: str, message: str, field: str = "(?:probeResult|result)") -> str:
    # The same failure markers are used by the Loki selector and the detector.
    return (rf'(?:"{message}"|\b{field}=(?:"{result}"|{result}(?:[ \t\r\n]|$))'
            rf'|"{field}"\s*:\s*"{result}")')


_PROBE_FAILURE = _probe_marker("(?i:failure|failed)", "Probe failed")
_PROBE_SUCCESS = re.compile(_probe_marker("(?i:success)", "Probe succeeded"))
_FAILED_PROBE = re.compile(_PROBE_FAILURE)
# The explicit marker also identifies probe results relayed by another kubelet caller.
_EXPLICIT_PROBE = re.compile(r'\bprobeResult=|"probeResult"\s*:|"Probe (?:succeeded|failed)"')
EXPLICIT_FAILED_PROBE = _probe_marker("(?i:failure|failed)", "Probe failed", "probeResult")
KLOG_FAILED_PROBE = _KLOG_STAMP + r'prober\.go:\d+\][ \t]+(?s:.*?)' + _PROBE_FAILURE
_PROBER_CALLER = r'"caller"\s*:\s*"(?:[^"\\]*/)?prober\.go(?::[0-9]+)?"'
JSON_FAILED_PROBE = rf"(?:{_PROBER_CALLER}(?s:.*?){_PROBE_FAILURE}|{_PROBE_FAILURE}(?s:.*?){_PROBER_CALLER})"

# Only attribution needs top-level fields. Skip quoted values and indented
# klog blocks so a Pod mentioned by a probe's command cannot take ownership.
_KLOG_PROBE_IDENTITY = re.compile(
    r'(?:^|[ \t])(?P<key>pod|podUID)=(?:"(?P<quoted>(?:\\.|[^"\\])*)"|(?P<bare>[^"<\s]+))'
    r'|"(?:\\.|[^"\\])*"?|=<[ \t]*\r?\n(?s:.*?)(?:^[ \t]*>(?=[ \t\r\n]|$)|\Z)', re.MULTILINE,
)


@dataclass(frozen=True)
class ProbeIdentity:
    pod: str | None
    uid: str | None
    confirmed_failure: bool


def _probe_identity(record, fields, *, confirmed_failure):
    if fields is None:
        fields = {}
        for match in _KLOG_PROBE_IDENTITY.finditer(record):
            if key := match["key"]:
                value = match["quoted"] if match["quoted"] is not None else match["bare"]
                fields[key] = value if fields.get(key, value) == value else ""
    pod = fields.get("pod")
    if isinstance(pod, dict):
        name, namespace = pod.get("name"), pod.get("namespace")
        pod = f"{namespace}/{name}" if namespace else name
    uid = fields.get("podUID")
    return ProbeIdentity(pod if isinstance(pod, str) or "pod" not in fields else "",
                         uid if isinstance(uid, str) or "podUID" not in fields else "", confirmed_failure)


def kubelet_error_result(record: str) -> tuple[str | None, ProbeIdentity | None]:
    """Return error text (empty for noise, None for normal severity checks) and probe identity."""
    fields = None
    if header := _KLOG_HEADER.match(record):
        caller = header["file"]
    elif record.startswith("{"):
        try:
            fields = json.loads(record, strict=False)
        except ValueError:
            return None, None
        caller = str(fields.get("caller", "")).partition(":")[0].rsplit("/", 1)[-1]
    elif _RUNTIME_METHOD.match(record):
        caller = ""
    else:
        return None, None

    probe_pod = None
    if caller == "prober.go" or _EXPLICIT_PROBE.search(record):
        if _FAILED_PROBE.search(record):
            detail = record.partition("\n")[0]
            if fields is not None:
                detail = str(fields.get("message") or fields.get("msg") or fields.get("log") or detail)
            return detail, _probe_identity(record, fields, confirmed_failure=True)
        if _PROBE_SUCCESS.search(record):
            return "", None
        if caller == "prober.go":
            probe_pod = _probe_identity(record, fields, confirmed_failure=False)

    if (set(_RPC_CODE.findall(record)) == {"Canceled"}
            and (_RUNTIME_CALLER.fullmatch(caller) or _RUNTIME_METHOD.search(record))):
        return "", None
    return None, probe_pod
