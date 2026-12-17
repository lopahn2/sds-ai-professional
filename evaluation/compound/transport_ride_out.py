"""Closing-59: ride out short host-side transport loss during a C2 or C3 B2 attempt.

On 2026-12-13 (C2 B2 off attempt 4, incident 2052) host memory overload stalled the Rancher Desktop VM for about two
minutes. One read of the local operator API failed with http.client.RemoteDisconnected, and the attempt was recorded
invalid for that reason alone. The product CLI then could not reach the Core DB inside kubectl exec.

The wrapper here retries only reads and outcome-verified idempotent writes, with backoff (5, 10, 20, 40, then 60 s)
for about five minutes per call, and never sleeps past the attempt's cap deadline. Each outage window is recorded in
an append-only sidecar under transport-outages/. Everything else, including every non-idempotent write, is passed
through unchanged. The frozen control modules are not edited: series.py installs this at run time."""

from contextlib import contextmanager
import http.client
import subprocess
import threading
import time
import urllib.error

from . import liveprobe_arm
from .artifacts import clean_text, publish_json
from .fixture_runtime import active_fixture

RIDE_OUT_RULE = "closing-59-ride-out"
WINDOW_SECONDS = 300
BACKOFF_SECONDS = (5, 10, 20, 40, 60)
OUTAGE_DIR = "transport-outages"
# Signatures of transport or DB-connect loss in kubectl exec stderr (which liveprobe_arm.k clips to 300 characters).
TRANSIENT_TEXT = (
    "Remote end closed connection", "Connection reset", "connection reset", "Connection refused",
    "connection refused", "Unable to connect to the server", "i/o timeout", "TLS handshake timeout",
    "error dialing backend", "unable to upgrade connection", "http2: client connection lost",
    "the server is currently unable to handle the request", "etcdserver: request timed out", "unexpected EOF",
    "No route to host", "OperationalError", "could not connect to server", "connection to server at",
    "server closed the connection unexpectedly", "engine.raw_connection()", "_dbapi_connection",
)
# Product CLI commands that only read, or (mark-run) set a flag idempotently and return the stored value.
READ_COMMANDS = {"mark-run", "corpus-check", "lock-status", "revision"}
READ_SUBCOMMANDS = {("corpus-epoch", "status"), ("corpus-epoch", "manifest")}


def transient(exc):
    """A transport or DB-connect failure that a later identical read can succeed after."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (502, 503, 504)
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, OSError) or any(text in str(exc.reason) for text in TRANSIENT_TEXT)
    if isinstance(exc, (http.client.RemoteDisconnected, http.client.IncompleteRead, ConnectionError, TimeoutError,
                        subprocess.TimeoutExpired)):
        return True
    if isinstance(exc, RuntimeError) and str(exc).startswith("kubectl "):
        return any(text in str(exc) for text in TRANSIENT_TEXT)
    return False


def fixture_deadline():
    """The running attempt's cap deadline, once the fault is injected."""
    context = active_fixture.get()
    marks = getattr(context, "marks", None) or {}
    deadline = marks.get("deadline")
    return deadline if type(deadline) in (int, float) else None


class RideOut:
    def __init__(self, path, attempt, *, clock=time.time, sleep=time.sleep, deadline=fixture_deadline,
                 window=WINDOW_SECONDS):
        self.path = path
        self.attempt = attempt
        self.clock = clock
        self.sleep = sleep
        self.deadline = deadline
        self.window = window
        self.outages = []
        self.lock = threading.Lock()

    def call(self, name, function, *args, **kwargs):
        start = first = None
        retries = 0
        while True:
            try:
                result = function(*args, **kwargs)
            except Exception as exc:
                if not transient(exc):
                    if start is not None:
                        self._record(name, start, retries, "failed", first, exc)
                    raise
                now = self.clock()
                if start is None:
                    start, first = now, exc
                delay = BACKOFF_SECONDS[min(retries, len(BACKOFF_SECONDS) - 1)]
                deadline = self.deadline() if self.deadline else None
                if now - start + delay > self.window or (deadline is not None and now + delay >= deadline):
                    self._record(name, start, retries, "gave_up", first, exc)
                    raise
                self.sleep(delay)
                retries += 1
                continue
            if start is not None:
                self._record(name, start, retries, "recovered", first)
            return result

    def _record(self, name, start, retries, outcome, first, last=None):
        row = {"call": name, "start": start, "end": self.clock(), "retries": retries, "outcome": outcome,
               "error": f"{type(first).__name__}: {clean_text(str(first))[:200]}"}
        if last is not None and last is not first:
            row["last_error"] = f"{type(last).__name__}: {clean_text(str(last))[:200]}"
        with self.lock:
            self.outages.append(row)
            if self.path is not None:
                self.path.parent.mkdir(mode=0o700, exist_ok=True)
                publish_json(self.path, {"rule": RIDE_OUT_RULE, "attempt": self.attempt, "outages": list(self.outages)})

    def api(self, original):
        def api(path, body=None, *, before_write=None):
            if body is None and before_write is None:
                return self.call(f"api GET {path}", original, path)
            return original(path, body, before_write=before_write)  # Operator writes are never repeated.
        api.ride_out = RIDE_OUT_RULE
        return api

    def product(self, product):
        return RideOutProduct(product, self)


class RideOutProduct:
    """Delegates to the series' product; retries its reads and its outcome-verified idempotent writes."""

    def __init__(self, product, ride_out):
        self._product = product
        self._ride_out = ride_out

    def __getattr__(self, name):
        return getattr(self._product, name)

    def probe(self, script, *args):
        # Every in-run probe script (product_snapshot, VERIFICATION_TIME, CONTINUATION_HINTS) only reads.
        return self._ride_out.call("product probe", self._product.probe, script, *args)

    def application_snapshot(self, incident_id):
        return self._ride_out.call("product application_snapshot", self._product.application_snapshot, incident_id)

    def terminal_application(self, incident_id):
        return self._ride_out.call("product terminal_application", self._product.terminal_application, incident_id)

    def record(self, payload):
        # record-resolution is keyed by run and receipt hash and Product.record verifies the stored receipt.
        return self._ride_out.call("product record-resolution", self._product.record, payload)

    def cli(self, command, *args, **kwargs):
        if command in READ_COMMANDS or (command, args[0] if args else None) in READ_SUBCOMMANDS:
            return self._ride_out.call(f"product cli {command}", self._product.cli, command, *args, **kwargs)
        return self._product.cli(command, *args, **kwargs)  # end, settle, apply-remedy, ...: never repeated.


@contextmanager
def ride_out_transport(path, attempt, *, clock=time.time, sleep=time.sleep, deadline=fixture_deadline):
    """Install the API read retry for one attempt and restore liveprobe_arm._api afterwards."""
    ride_out = RideOut(path, attempt, clock=clock, sleep=sleep, deadline=deadline)
    original = liveprobe_arm._api
    liveprobe_arm._api = ride_out.api(original)
    try:
        yield ride_out
    finally:
        liveprobe_arm._api = original
