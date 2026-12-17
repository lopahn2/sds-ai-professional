"""Watch the node log mounts for the lifetime of a series attempt or F7 trial."""

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import cache
from importlib.util import module_from_spec, spec_from_file_location
import json
import logging
from pathlib import Path
from threading import Event, Thread
import time

from evaluation.harness.fence import require_host_fence

from .artifacts import clean_text, publish_json
from .liveprobe_arm import KUBE


POLL_SECONDS = 5 * 60
ARTIFACT = "node-log-freshness.json"
LOKI_URL = "http://127.0.0.1:13100"
LOGGER = logging.getLogger(__name__)


def staged_artifact(path):
    return path.with_name(f"{path.name}.{ARTIFACT}")


@cache
def _checker():
    path = Path(__file__).resolve().parents[2] / "scripts" / "check-node-log-freshness.py"
    spec = spec_from_file_location("check_node_log_freshness", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.check


def _check(*, restarts, stop):
    _checker()(KUBE[KUBE.index("--context") + 1], LOKI_URL, True, restarts=restarts, stop=stop)


@contextmanager
def live_node_log_guard(path):
    require_host_fence()
    with node_log_guard(path) as report:
        yield report


@contextmanager
def node_log_guard(path, *, check=_check, interval=POLL_SECONDS):
    stop = Event()
    report = {"node_store_gap": [], "errors": []}
    # The series runner owns creation of the attempt directory. Checkpoint any
    # preflight evidence beside it until the runner has created it.
    staged = staged_artifact(path)

    def failure(exc):
        error = clean_text(str(exc)) or type(exc).__name__
        at = datetime.now(timezone.utc).isoformat()
        report["errors"].append({"time": at, "error": error})
        LOGGER.warning("Node log freshness guard for %s: %s", path.name, error)

    def save():
        try:
            if path.is_dir():
                publish_json(path / ARTIFACT, report)
                staged.unlink(missing_ok=True)
            elif report["node_store_gap"] or report["errors"]:
                publish_json(staged, report)
        except OSError as exc:
            failure(exc)

    def poll():
        try:
            check(restarts=report["node_store_gap"], stop=stop)
        except Exception as exc:
            failure(exc)
        finally:
            save()

    def monitor():
        due = time.monotonic() + interval
        while not stop.wait(max(0, due - time.monotonic())):
            poll()
            due += interval
            now = time.monotonic()
            if due <= now:
                due = now + interval

    if staged.exists():
        try:
            previous = json.loads(staged.read_text(encoding="utf-8"))
            report["node_store_gap"].extend(previous["node_store_gap"])
            report["errors"].extend(previous["errors"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            failure(exc)
    poll()
    worker = Thread(target=monitor, name="node-log-freshness")
    try:
        try:
            worker.start()
        except RuntimeError as exc:
            failure(exc)
        yield report
    finally:
        stop.set()
        if worker.ident is not None:
            worker.join()
        save()
