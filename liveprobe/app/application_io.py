"""Core-side budgets for isolated Application database I/O."""
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from threading import Lock, Thread
import ipaddress
import json
import os
import subprocess
import sys
import time

import psycopg
from sqlalchemy import event
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

SECONDS = 4
_deadline = ContextVar('application_io_deadline', default=None)
_under_lock = ContextVar('application_io_under_core_lock', default=False)
_in_worker = ContextVar('application_io_worker', default=False)
_active = {}
_lock = Lock()


class Unavailable(RuntimeError):
    pass


def bounded_store_call():
    return _deadline.get() is not None or _under_lock.get()


@contextmanager
def under_core_lock():
    """Give each Application transaction its own budget under a long-lived driver lock."""
    token = _under_lock.set(True)
    try:
        yield
    finally:
        _under_lock.reset(token)


@contextmanager
def budget(deadline=None):
    end = time.monotonic() + SECONDS
    for limit in (_deadline.get(), deadline):
        if limit is not None:
            end = min(end, limit)
    token = _deadline.set(end)
    try:
        yield end
    finally:
        _deadline.reset(token)


def call(operation, *args, key=None, wait=True, **kwargs):
    """Run with a shared absolute deadline. Timed-out calls retain their slot until exit."""
    with budget() as end:
        if end <= time.monotonic():
            raise Unavailable('Application I/O deadline expired')
        if _in_worker.get():
            return operation(*args, **kwargs)
        key = object() if key is None else key
        with _lock:
            future = _active.get(key)
            if future is None:
                if len(_active) >= 4:
                    raise Unavailable('Application I/O busy')
                future = _active[key] = Future()

                def run():
                    _in_worker.set(True)
                    try:
                        future.set_result(operation(*args, **kwargs))
                    except BaseException as exc:
                        future.set_exception(exc)
                    finally:
                        with _lock:
                            _active.pop(key)

                try:
                    Thread(target=copy_context().run, args=(run,), daemon=True, name='core-application-io').start()
                except RuntimeError as exc:
                    _active.pop(key)
                    raise Unavailable('Application I/O unavailable') from exc
        if wait:
            try:
                return future.result(timeout=max(0, end - time.monotonic()))
            except FutureTimeout as exc:
                raise Unavailable('Application I/O deadline expired') from exc
            except (psycopg.OperationalError, OperationalError, PoolTimeout) as exc:
                raise Unavailable('Application I/O unavailable') from exc


def _bounded_wait(gen, close=None):
    # The owner checks its absolute deadline at each libpq readiness poll,
    # including connection establishment and multi-address retries.
    with budget() as end:
        try:
            ready = None
            while True:
                if time.monotonic() >= end:
                    if close is not None:
                        close()
                    raise psycopg.OperationalError('Application I/O deadline expired')
                state = gen.send(ready)
                ready = yield state
        except StopIteration as done:
            return done.value
        finally:
            gen.close()


class _Connection(psycopg.Connection):
    @classmethod
    def _connect_gen(cls, conninfo=""):
        return _bounded_wait(super()._connect_gen(conninfo))

    def wait(self, gen, interval=.1, **kwargs):
        return super().wait(_bounded_wait(gen, self.close), interval=min(.1, interval), **kwargs)


# getaddrinfo() has no cancellable timeout in a Python thread. The child receives
# endpoint fields only. subprocess.run kills and reaps it on deadline.
_RESOLVE = """
import json, socket, sys
rows = []
for host, addr, port in json.load(sys.stdin):
    if addr or not host or host.startswith('/'):
        rows.append((host, addr, port))
    else:
        try:
            ips = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except socket.gaierror:
            continue
        rows.extend((host, ip, port) for ip in dict.fromkeys(row[4][0] for row in ips))
print(json.dumps(rows))
"""

_SERVICE_ENDPOINT = """
import json, os, sys
from psycopg import pq
os.environ['PGSERVICE'] = json.load(sys.stdin)
print(json.dumps({o.keyword.decode(): o.val.decode() for o in pq.Conninfo.get_defaults()
                  if o.keyword in (b'host', b'hostaddr', b'port') and o.val}))
"""


def resolved_endpoint(params):
    fields = {}
    if service := params.get('service') or os.environ.get('PGSERVICE'):
        # libpq expands the service file without opening a connection.
        fields = _resolve_process(_SERVICE_ENDPOINT, service)
    fields.update(params)
    host = fields.get('host') or os.environ.get('PGHOST', '')
    addr = fields.get('hostaddr') or os.environ.get('PGHOSTADDR', '')
    if not host:
        return {'hostaddr': addr} if addr else {}
    if ',' not in host and (addr or host.startswith('/')):
        return {'host': host, 'hostaddr': addr}
    try:
        return {'host': host, 'hostaddr': str(ipaddress.ip_address(host))}
    except ValueError:
        pass
    hosts = host.split(',')
    ports = str(fields.get('port') or os.environ.get('PGPORT') or '5432').split(',')
    addresses = addr.split(',') if addr else [''] * len(hosts)
    if len(ports) == 1:
        ports *= len(hosts)
    if len(ports) != len(hosts) or len(addresses) != len(hosts):
        raise Unavailable('Application endpoint unavailable')
    rows = _resolve_process(_RESOLVE, list(zip(hosts, addresses, ports)))
    if not rows:
        raise Unavailable('Application endpoint unavailable')
    names, addresses, ports = zip(*rows)
    return {'host': ','.join(names), 'hostaddr': ','.join(addresses), 'port': ','.join(ports)}


def _resolve_process(program, payload):
    with budget() as end:
        try:
            result = subprocess.run([sys.executable, '-I', '-c', program], input=json.dumps(payload),
                                    capture_output=True, text=True, check=True,
                                    timeout=max(0, end - time.monotonic()))
            return json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise Unavailable('Application endpoint unavailable') from None


def configure(engine):
    """Apply to the dedicated engine for explicitly bounded Core calls."""
    @event.listens_for(engine, 'do_connect')
    def connect(dialect, record, args, params):
        conn = _Connection.connect(*args, **{**params, **resolved_endpoint(params), 'connect_timeout': 3,
            'tcp_user_timeout': 4000, 'keepalives': 1, 'keepalives_idle': 2, 'keepalives_interval': 1,
            'keepalives_count': 2})
        # libpq resolves the DSN, service and PGOPTIONS exactly as on the ordinary
        # connection. Override only the two timeouts after the session starts.
        try:
            with conn.cursor() as cursor:
                cursor.execute("SET lock_timeout = '2s'")
                cursor.execute("SET statement_timeout = '3s'")
            conn.commit()
        except BaseException:
            conn.close()
            raise
        return conn
