"""HTTP transport for Kubernetes mutation clients, single-attempt by default."""
import json
from contextlib import contextmanager
from contextvars import ContextVar

from .json_patch import encode_json_patch


class MutationTransport:
    @classmethod
    def install(cls, api_client, *, single_attempt=True):
        pool = getattr(getattr(api_client, "rest_client", None), "pool_manager", None)
        if isinstance(pool, cls) or pool is None:
            return pool
        return cls(api_client, single_attempt=single_attempt)

    def __init__(self, api_client, *, single_attempt=True):
        self._pool = api_client.rest_client.pool_manager
        self._single_attempt = single_attempt
        self._guard = ContextVar("kubernetes_mutation_guard", default=None)
        api_client.rest_client.pool_manager = self

    def __getattr__(self, name):
        return getattr(self._pool, name)

    @contextmanager
    def guarded(self, guard):
        token = self._guard.set(guard)
        try:
            yield
        finally:
            self._guard.reset(token)

    def request(self, method, url, **kwargs):
        send = self._pool.request
        if method == "PATCH" and (kwargs.get("headers") or {}).get("Content-Type") == "application/json-patch+json":
            # The SDK selects JSON Patch for list bodies and serializes them itself.
            # Encode after that step so Kubernetes gets the expected UTF-8 value bytes.
            kwargs["body"] = encode_json_patch(json.loads(kwargs["body"])).encode("utf-8")
        if self._single_attempt and method in {"POST", "PATCH", "PUT", "DELETE"}:
            kwargs.update(retries=False, redirect=False)
            # The SDK has prepared auth, URL, headers and body at this point.
            guard = self._guard.get()
            if guard is not None:
                guard()
        return send(method, url, **kwargs)
