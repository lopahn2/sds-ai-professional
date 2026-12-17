#!/usr/bin/env python3
"""Compare Rancher Desktop's current node logs with the files Alloy is tailing."""

import argparse
import json
import subprocess
import sys
import time
from urllib.parse import quote


NAMESPACE = "liveprobe-observability"
NODE_FILES = ("messages", "docker.log")
HOST_LOG_DIR = "/var/log"
COLLECTOR_LOG_DIR = "/host/var/log"
REOPEN_WAIT_SECONDS = 60
RECOVERY_WAIT_SECONDS = 60
RECHECK_INTERVAL_SECONDS = 2
STOP_POLL_SECONDS = 0.25
COLLECTOR_PENDING_EXIT = 75

# Alloy v1.19.2 keeps its input file open while waiting for new lines.
# Linux's /proc/<pid>/fd links resolve to those open files through renames.
TAILER_INODES_SCRIPT = r'''
proc_dir=$1
log_dir=$2
shift 2
alloy=
for comm in "$proc_dir"/[0-9]*/comm; do
    if IFS= read -r process 2>/dev/null < "$comm" && [ "$process" = alloy ]; then
        if [ -n "$alloy" ]; then
            echo "multiple Alloy processes in the collector container" >&2
            exit 1
        fi
        alloy=${comm%/comm}
    fi
done
# Use one proc directory for the entire scan, even if the numeric PID is reused.
if [ -z "$alloy" ] || ! cd "$alloy" 2>/dev/null; then
    echo "cannot find the Alloy process in the collector container" >&2
    exit 75
fi

inspected=no
for fd in fd/[0-9]*; do
    target=$(readlink -- "$fd" 2>/dev/null) || continue
    inspected=yes
    for file do
        path=$log_dir/$file
        case "$target" in
            "$path"|"$path".*|"$path"-*|"$path (deleted)")
                if ! inode=$(stat -L -c '%i' -- "$fd" 2>/dev/null); then
                    if [ "$(readlink -- "$fd" 2>/dev/null)" = "$target" ]; then
                        echo "cannot stat Alloy's open descriptor for $file" >&2
                        exit 1
                    fi
                    continue
                fi
                # Ignore a descriptor that changed between readlink and stat.
                [ "$(readlink -- "$fd" 2>/dev/null)" = "$target" ] || continue
                printf '%s %s\n' "$file" "$inode"
                ;;
        esac
    done
done
if ! IFS= read -r process 2>/dev/null < comm || [ "$process" != alloy ]; then
    echo "the Alloy process changed during the descriptor scan" >&2
    exit 75
fi
if [ "$inspected" != yes ]; then
    echo "cannot inspect Alloy's open file descriptors" >&2
    exit 1
fi
'''


class ObservationPending(RuntimeError):
    """An observation interrupted by rotation or a collector change."""


class DeadlineExpired(RuntimeError):
    """The check reached its shared deadline."""


class CheckStopped(Exception):
    """The caller stopped the check."""


def remaining(deadline, stop):
    if stop is not None and stop.is_set():
        raise CheckStopped
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise DeadlineExpired
    return seconds


def run(command, deadline, *, stop=None, input=None):
    timeout = remaining(deadline, stop)
    if stop is None:
        options = {} if input is None else {"input": input}
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=timeout, **options)
        except subprocess.TimeoutExpired as exc:
            raise DeadlineExpired from exc
        remaining(deadline, stop)
        return result.stdout

    stdin = subprocess.DEVNULL if input is None else subprocess.PIPE
    with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        try:
            while True:
                poll_timeout = min(STOP_POLL_SECONDS, remaining(deadline, stop))
                try:
                    stdout, stderr = process.communicate(input, timeout=poll_timeout)
                except subprocess.TimeoutExpired:
                    input = None
                else:
                    break
        finally:
            if process.poll() is None:
                process.kill()
    remaining(deadline, stop)
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command, stdout, stderr)
    return stdout


def kubectl(deadline, context, *args, stop=None, input=None):
    return run(["kubectl", "--context", context, "-n", NAMESPACE, *args], deadline, stop=stop, input=input)


def vm_shell(deadline, *args, stop=None):
    return run(["rdctl", "shell", "--", *args], deadline, stop=stop)


def owned_by(pod, daemonset):
    return any(ref.get("controller") and ref["uid"] == daemonset["metadata"]["uid"]
               for ref in pod["metadata"].get("ownerReferences", []))


def local_collector(deadline, context, node, stop=None):
    ds = json.loads(kubectl(deadline, context, "get", "daemonset", "alloy-node", "-o", "json", stop=stop))
    pods = json.loads(kubectl(deadline, context, "get", "pods", "-l", "app=alloy-node", "-o", "json",
                             stop=stop))["items"]
    collectors = {}
    for pod in pods:
        md, pod_node = pod["metadata"], pod["spec"].get("nodeName")
        if owned_by(pod, ds) and pod_node and not md.get("deletionTimestamp"):
            if pod_node in collectors:
                raise ObservationPending(f"multiple active node collectors on {pod_node}")
            collectors[pod_node] = pod
    if not collectors or len(collectors) != ds["status"]["desiredNumberScheduled"]:
        raise ObservationPending("node collector DaemonSet has missing or unscheduled Pods")
    if set(collectors) != {node}:
        raise RuntimeError(f"cannot match node collectors {sorted(collectors)} to Rancher Desktop VM {node!r}")
    return collectors[node]


def collector_identity(pod):
    md = pod["metadata"]
    if not md.get("deletionTimestamp"):
        for status in pod.get("status", {}).get("containerStatuses", []):
            if status.get("name") == "alloy" and status.get("ready") and status.get("containerID"):
                return md["uid"], status["containerID"]
    raise ObservationPending(f"no ready Alloy container in {md['name']}")


def read_host_inodes(deadline, stop):
    paths = [f"{HOST_LOG_DIR}/{file}" for file in NODE_FILES]
    missing = set()
    try:
        output = vm_shell(deadline, "env", "LC_ALL=C", "stat", "-L", "-c", "%i", *paths, stop=stop)
    except subprocess.CalledProcessError as exc:
        missing = {path for path in paths if any(
            path in line and line.endswith(": No such file or directory") for line in (exc.stderr or "").splitlines()
        )}
        if not missing:
            raise
        output = exc.stdout or ""
    inodes = [int(value) for value in output.split()]
    if len(inodes) != len(paths) - len(missing) or any(inode <= 0 for inode in inodes):
        raise RuntimeError(f"invalid inode output for {HOST_LOG_DIR}")
    values = iter(inodes)
    return {file: None if path in missing else next(values) for file, path in zip(NODE_FILES, paths)}


def read_tailer_inodes(deadline, context, name, stop):
    try:
        output = kubectl(deadline, context, "exec", name, "-c", "alloy", "--", "sh", "-c", TAILER_INODES_SCRIPT,
                         "alloy-tail-inodes", "/proc", COLLECTOR_LOG_DIR, *NODE_FILES, stop=stop)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == COLLECTOR_PENDING_EXIT:
            raise ObservationPending from exc
        raise
    candidates = {file: [] for file in NODE_FILES}
    for line in output.splitlines():
        file, value = line.split()
        inode = int(value)
        if file not in candidates or inode <= 0:
            raise RuntimeError("invalid Alloy file descriptor inode output")
        candidates[file].append(inode)
    return candidates


def observe(deadline, context, node, stop, expected_uid):
    pod = local_collector(deadline, context, node, stop)
    name = pod["metadata"]["name"]
    identity = collector_identity(pod)
    if expected_uid is not None and (identity[0] != expected_uid or not has_log_directory(pod["spec"])):
        raise ObservationPending

    # Bracket the descriptor scan with host stats to detect concurrent rotation.
    before = read_host_inodes(deadline, stop)
    observed = read_tailer_inodes(deadline, context, name, stop)
    after = read_host_inodes(deadline, stop)
    current = kubectl(deadline, context, "get", "pod", name, "--ignore-not-found", "-o", "json", stop=stop)
    if not current.strip() or identity != collector_identity(json.loads(current)):
        raise ObservationPending(f"the Alloy container in {name} changed during the inode comparison")
    sources = {}
    for file in NODE_FILES:
        inode = after[file]
        opened = inode if inode in observed[file] else next(iter(observed[file]), None)
        sources[file] = {"open_inode": opened, "current_inode": inode,
                         "verified": inode is not None and inode == before[file] == opened}
    # A concurrent rotation is reason to resample, even during operator recovery.
    return (pod if before == after and None not in after.values() else None), sources


def unknown_sources():
    return {file: {"open_inode": None, "current_inode": None, "verified": False} for file in NODE_FILES}


def inode_error(sources):
    for file, result in sources.items():
        if not result["verified"]:
            return (f"node_log_unverified: {file} open_inode={result['open_inode']} "
                    f"current_inode={result['current_inode']}")
    return None


def inspect(context, stop=None, *, expected_uid=None):
    if context != "rancher-desktop":
        raise ValueError("node log inode checks require the rancher-desktop context")
    deadline = time.monotonic() + REOPEN_WAIT_SECONDS
    pod, sources = None, unknown_sources()
    try:
        node = vm_shell(deadline, "hostname", stop=stop).strip()
        if not node:
            return None, sources
        while True:
            # Expiry between samples preserves the last completed observation.
            remaining(deadline, stop)
            try:
                pod, sources = observe(deadline, context, node, stop, expected_uid)
            except DeadlineExpired:
                # An interrupted sample leaves the earlier inodes for diagnostics only.
                return None, sources
            except ObservationPending:
                pod, sources = None, unknown_sources()
            else:
                if inode_error(sources) is None:
                    return pod, sources
            wait_between_samples(deadline, stop)
    except DeadlineExpired:
        return pod, sources
    except (OSError, subprocess.SubprocessError, RuntimeError, KeyError, ValueError, TypeError):
        # An unreadable observation provides neither freshness evidence nor grounds for replacement.
        return None, unknown_sources()


def wait_between_samples(deadline, stop=None):
    delay = min(RECHECK_INTERVAL_SECONDS, remaining(deadline, stop))
    if stop is None:
        time.sleep(delay)
    elif stop.wait(delay):
        raise CheckStopped


def check(context, loki_url, restart_stale, *, restarts=None, stop=None):
    """Verify the open inodes without modifying the cluster.

    The harness still supplies loki_url, restart_stale, and restarts for
    compatibility. Inodes verify quiet files without querying Loki. Only the
    operator CLI can authorize replacement, so the restart list is untouched.
    """
    if stop is not None and stop.is_set():
        return
    try:
        _, sources = inspect(context, stop)
    except CheckStopped:
        return
    error = inode_error(sources)
    if error is not None and (stop is None or not stop.is_set()):
        raise RuntimeError(error)


def has_log_directory(spec):
    directories = {volume["name"] for volume in spec.get("volumes", [])
                   if volume.get("hostPath") == {"path": HOST_LOG_DIR, "type": "Directory"}}
    return any(mount["name"] in directories and mount.get("mountPath") == COLLECTOR_LOG_DIR
               and mount.get("readOnly") is True and not mount.get("subPath") and not mount.get("subPathExpr")
               for container in spec.get("containers", []) if container["name"] == "alloy"
               for mount in container.get("volumeMounts", []))


def recover(context, pod):
    """Replace the observed collector and wait for its mounted successor."""
    deadline = time.monotonic() + RECOVERY_WAIT_SECONDS
    daemonset = json.loads(kubectl(deadline, context, "get", "daemonset", "alloy-node", "-o", "json"))
    if not owned_by(pod, daemonset) or not has_log_directory(daemonset["spec"]["template"]["spec"]):
        raise RuntimeError("alloy-node recovery requires the read-only node log directory in the DaemonSet template")
    name, uid = pod["metadata"]["name"], pod["metadata"]["uid"]
    path = f"/api/v1/namespaces/{NAMESPACE}/pods/{quote(name, safe='')}"
    options = {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": {"uid": uid}}
    kubectl(deadline, context, "delete", "--raw", path, "-f", "-", input=json.dumps(options))
    while True:
        try:
            replacement = local_collector(deadline, context, pod["spec"]["nodeName"])
            new_uid, _ = collector_identity(replacement)
        except ObservationPending:
            pass
        else:
            if new_uid != uid and has_log_directory(replacement["spec"]):
                return new_uid
        wait_between_samples(deadline)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--context", required=True)
    parser.add_argument("--loki-url", default="http://127.0.0.1:13100", help="accepted for compatibility")
    parser.add_argument("--restart-stale", action="store_true", help="legacy no-op; operator recovery uses --recover")
    parser.add_argument("--recover", action="store_true", help="let an operator replace an observed stale Pod")
    parser.add_argument("--json", action="store_true", help="emit per-file inode verification as JSON")
    args = parser.parse_args()
    sources = unknown_sources()
    error = None
    try:
        pod, sources = inspect(args.context)
        if args.recover and pod is not None and any(
            source["open_inode"] is not None and source["open_inode"] != source["current_inode"]
            for source in sources.values()
        ):
            try:
                uid = recover(args.context, pod)
            except DeadlineExpired:
                error = "timed out waiting for the replacement Alloy container and read-only directory mount"
            except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError):
                error = "could not replace or inspect the Alloy collector"
            else:
                _, sources = inspect(args.context, expected_uid=uid)
    except (RuntimeError, ValueError) as exc:
        error = str(exc)
    error = error or inode_error(sources)
    if args.json:
        print(json.dumps({"sources": sources, "error": error}))
    elif error is not None:
        print(f"Node log freshness check failed: {error}", file=sys.stderr)
    else:
        print("Node log freshness check passed")
    return int(error is not None)


if __name__ == "__main__":
    raise SystemExit(main())
