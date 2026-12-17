"""Host-side exclusion shared by every live evaluation entry point and the upgrade."""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import os
from pathlib import Path

from .cases import REPO

FENCE = REPO / "evaluation" / ".run-fence"
_live_fence = ContextVar("live_evaluation_fence", default=False)


@contextmanager
def host_fence(path: Path | None = None, *, upgrade=False):
    fd = os.open(path or FENCE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("evaluation host fence is held") from None
        if not upgrade and os.read(fd, 1):
            raise RuntimeError("evaluation upgrade has not been verified")
        token = _live_fence.set(not upgrade and path is None)
        try:
            yield fd
        finally:
            _live_fence.reset(token)
    finally:
        os.close(fd)


def require_host_fence() -> None:
    if not _live_fence.get():
        raise RuntimeError("live fault injection requires the evaluation host fence")


def refuse_legacy_injection() -> None:
    raise SystemExit("legacy fault injection is disabled; use the reserved evaluation harness")
