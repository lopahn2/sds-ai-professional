#!/usr/bin/env python3
"""Ship Rancher Desktop's host k3s log to a loopback Loki endpoint."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import plistlib
import re
import sys
import tempfile
import time
import urllib.request
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if __package__:
    from liveprobe.app.redact import redact_log_record
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "liveprobe"))
    from app.redact import redact_log_record

LABEL = "io.liveprobe.k3s-log-shipper"
LOG_PATH = Path.home() / "Library/Logs/rancher-desktop/k3s.log"
STATE_PATH = Path.home() / "Library/Application Support/LiveProbe/k3s-offset.json"
LINE_BYTES = 48_000
READ_BYTES = 500_000
BATCH_LINES = 500
FUTURE_TOLERANCE_NS = 60 * 10**9
TIMESTAMP = re.compile(
    r'^(?:\[|time="?)?(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.(\d+))?(?:Z|[+-]\d\d:\d\d))(?=[ \t"\]]|$)')
KLOG_TIMESTAMP = re.compile(r'^[IWEF](\d{2})(\d{2}) (\d{2}:\d{2}:\d{2}\.\d{1,6})\s')
KLOG_HEADER = re.compile(r'[IWEF]\d{4} \d\d:\d\d:\d\d\.\d{1,6}\s+\d+\s+[\w.-]+:\d+\]')
_LOOPBACK_LOKI = re.compile(r"(?P<origin>http://(?:127\.0\.0\.1|\[::1\]|localhost):(?P<port>[1-9][0-9]{0,4}))/?",
                            re.IGNORECASE | re.ASCII)


def reject_json_constant(_value):
    raise ValueError("Non-JSON numeric constant")


# Framing needs only the end position, not converted numeric values.
JSON_DECODER = json.JSONDecoder(parse_int=str, parse_float=str, parse_constant=reject_json_constant)


def normalize_loki_origin(value: str) -> str | None:
    """Return the canonical loopback HTTP origin for a valid Loki URL."""
    match = _LOOPBACK_LOKI.fullmatch(value)
    if match is None or int(match["port"]) > 65535:
        return None
    return match["origin"].lower()


def endpoint(value):
    origin = normalize_loki_origin(value)
    if origin is None:
        raise argparse.ArgumentTypeError("Use an explicit loopback HTTP origin and port without leading zeros")
    return origin + "/loki/api/v1/push"


def klog_zone(value):
    try:
        return ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise argparse.ArgumentTypeError(f"Use an IANA time zone, such as Asia/Seoul: {value!r}") from exc


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def push(url, entries):
    streams = {}
    for stamp, line, parsed in entries:
        streams.setdefault(parsed, []).append([stamp, line])
    request = urllib.request.Request(url, data=json.dumps({
        "streams": [{"stream": {"source": "k3s", "original_time_parsed": str(parsed).lower()}, "values": values}
                    for parsed, values in streams.items()]
    }).encode(), headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=5) as response:
        if not 200 <= response.status < 300:
            raise OSError("Loki rejected the batch")


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            Path(tmp.name).replace(path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def stamp_for(line, now, klog_timezone=None, *, fallback_offset_ns=0):
    match = TIMESTAMP.match(line)
    if match:
        try:
            parsed = datetime.fromisoformat(match[1].replace("Z", "+00:00"))
            seconds = int(parsed.replace(microsecond=0).timestamp())
            return seconds * 10**9 + int((match[2] or "")[:9].ljust(9, "0")), True
        except ValueError:
            pass
    match = KLOG_TIMESTAMP.match(line)
    if match:
        # None uses the runtime host zone. The Rancher Desktop VM is assumed to share it.
        local_year = datetime.fromtimestamp(now // 10**9, klog_timezone).year
        closest = None
        for year in (local_year, local_year - 1, local_year + 1):
            try:
                date = datetime.fromisoformat(f"{year:04d}-{match[1]}-{match[2]}T{match[3]}")
            except ValueError:
                continue
            wall_time = date.replace(microsecond=0)
            folds = {int(wall_time.replace(tzinfo=klog_timezone, fold=fold).timestamp()) for fold in (0, 1)}
            valid = {seconds for seconds in folds
                     if datetime.fromtimestamp(seconds, klog_timezone).replace(tzinfo=None) == wall_time}
            # Check uniqueness before applying the future cutoff. During a gap,
            # use the nearest projected instant for operations and mark it unverified.
            for seconds in sorted(valid or folds):
                stamp = seconds * 10**9 + date.microsecond * 1_000
                if stamp > now + FUTURE_TOLERANCE_NS:
                    continue
                if closest is None or abs(stamp - now) < abs(closest[0] - now):
                    closest = stamp, len(valid) == 1
        if closest is not None:
            return closest
    return now + fallback_offset_ns, False


def identity(stat):
    return [stat.st_dev, stat.st_ino]


def split_source_records(line):
    start = 0
    while start < len(line) and line[start].isspace():
        start += 1
    try:
        _, end = JSON_DECODER.raw_decode(line, start)
    except (ValueError, RecursionError):
        return [line]
    header = end
    while header < len(line) and line[header].isspace():
        header += 1
    if KLOG_HEADER.match(line, header):
        return [line[start:end], line[header:]]
    return [line]


def read_batch(handle, offset, now, klog_timezone=None):
    entries = []
    extra_records = 0
    handle.seek(offset)
    start = offset
    skipping_long_line = offset > 0 and not _on_line_boundary(handle, offset)
    for i in range(BATCH_LINES):
        if handle.tell() - start >= READ_BYTES:
            break
        pos = handle.tell()
        raw = handle.readline(LINE_BYTES + 1)
        if not raw:
            break
        if len(raw) <= LINE_BYTES and not raw.endswith(b"\n"):
            handle.seek(pos)
            break
        if skipping_long_line or len(raw) > LINE_BYTES:
            skipping_long_line = not raw.endswith(b"\n")
            continue
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        records = split_source_records(line)
        for record_index, record in enumerate(records):
            safe = redact_log_record(record)
            stamp, parsed = stamp_for(record, now, klog_timezone,
                                      fallback_offset_ns=i + extra_records + record_index)
            if safe and now - 48 * 3600 * 10**9 < stamp <= now + FUTURE_TOLERANCE_NS:
                entries.append([str(stamp), safe, parsed])
        extra_records += len(records) - 1
    return entries, handle.tell()


def _on_line_boundary(handle, offset):
    handle.seek(offset - 1)
    return handle.read(1) == b"\n"


def checkpoint(handle, offset):
    start = max(0, offset - 64)
    handle.seek(start)
    return hashlib.sha256(handle.read(offset - start)).hexdigest()


def read_state(path):
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or type(value.get("offset")) is not int or value["offset"] < 0:
        raise ValueError("Invalid k3s cursor")
    return value


def ship(log, state_path, url, klog_timezone=None):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.with_suffix(".lock").open("a") as lock, ExitStack() as files:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        state = read_state(state_path)
        current = files.enter_context(log.open("rb"))
        handle = current
        file_stat = os.fstat(handle.fileno())
        saved = state.get("file")
        if saved and saved != identity(file_stat):
            # Drain common uncompressed rotations before switching to the new file.
            for rotated in sorted(log.parent.glob(log.name + ".*"))[:20]:
                if rotated.is_symlink() or not rotated.is_file():
                    continue
                try:
                    if identity(rotated.stat()) != saved:
                        continue
                    candidate = files.enter_context(rotated.open("rb"))
                except FileNotFoundError:
                    continue
                if identity(os.fstat(candidate.fileno())) == saved and state["offset"] < rotated.stat().st_size:
                    handle = candidate
                    file_stat = os.fstat(handle.fileno())
                    break
        previous_offset = state.get("offset", 0)
        same_file = (identity(file_stat) == saved and previous_offset <= file_stat.st_size
                     and state.get("checkpoint") == checkpoint(handle, previous_offset))
        offset = max(previous_offset, state.get("emit_from", 0)) if same_file else 0
        if not saved:
            offset = max(0, file_stat.st_size - READ_BYTES)
        # A partial final line cannot receive more bytes once rotated.
        entries, next_offset = read_batch(handle, offset, time.time_ns(), klog_timezone)
        if handle is not current and next_offset == offset:
            handle = current
            file_stat = os.fstat(current.fileno())
            entries, next_offset = read_batch(current, 0, time.time_ns(), klog_timezone)
        if entries:
            push(url, entries)
        next_state = {"file": identity(file_stat), "offset": next_offset,
                      "checkpoint": checkpoint(handle, next_offset)}
        if state != next_state:
            atomic_write(state_path, json.dumps(next_state).encode())


def install(args):
    plist = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    args.state.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, str(Path(__file__).resolve()), "--log", str(args.log),
               "--state", str(args.state), "--loki", args.loki.removesuffix("/loki/api/v1/push")]
    if args.klog_timezone is not None:
        command.extend(("--klog-timezone", args.klog_timezone.key))
    atomic_write(plist, plistlib.dumps({
        "Label": LABEL, "ProgramArguments": command, "RunAtLoad": True, "StartInterval": 5,
        "ThrottleInterval": 5,
    }))
    print(plist)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, default=LOG_PATH)
    parser.add_argument("--state", type=Path, default=STATE_PATH)
    parser.add_argument("--loki", type=endpoint, default="http://127.0.0.1:13100")
    parser.add_argument("--klog-timezone", type=klog_zone, metavar="ZONE",
                        help="IANA timezone for native klog timestamps (default: host local timezone)")
    parser.add_argument("--install-launch-agent", action="store_true", help="Write the per-user LaunchAgent plist")
    args = parser.parse_args()
    args.log, args.state = (p.expanduser().resolve() for p in (args.log, args.state))
    try:
        if args.install_launch_agent:
            install(args)
        else:
            ship(args.log, args.state, args.loki, args.klog_timezone)
    except FileNotFoundError:
        if args.install_launch_agent:
            raise
    except (OSError, ValueError) as exc:
        print(f"k3s shipment deferred: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
