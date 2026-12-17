"""Threshold observations from the registered PostgreSQL diagnostic read path."""

from __future__ import annotations

import csv
import io
import time


class DatabaseReadUnavailable(RuntimeError):
    """The executor could not return a verified, UID-bound scalar."""


def _scalar(executor, service, uid, sql, column, deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError("database detection poll deadline")
    prepared = executor.prepare({"type": "sql_read", "service": service, "sql": sql + " LIMIT 1"}, deadline=deadline)
    if (prepared.get("identity") or {}).get("uid") != uid:
        raise DatabaseReadUnavailable("pod identity changed")
    if time.monotonic() >= deadline:
        raise TimeoutError("database detection poll deadline")
    receipt = executor.execute(prepared, deadline=deadline)
    if (receipt.get("outcome") != "applied" or receipt.get("diagnostic_read") is not True
            or receipt.get("truncated")):
        raise DatabaseReadUnavailable("diagnostic read unverified")
    rows = list(csv.reader(io.StringIO(receipt.get("output") or ""), strict=True))
    if len(rows) != 2 or rows[0] != [column] or len(rows[1]) != 1 or not rows[1][0].isascii() or not rows[1][0].isdigit():
        raise DatabaseReadUnavailable("diagnostic result is not a count")
    return int(rows[1][0])


def activity_sample(executor, service, uid, created, deadline, *, fixture=False):
    # The diagnostic login can use a reserved slot under ordinary saturation.
    # Use the public aggregate for pressure and the registered projection for state.
    connections_sql = "SELECT sum(numbackends) FROM pg_catalog.pg_stat_database WHERE datname IS NOT NULL"
    connection_column = "sum"
    scope = "database_backends"
    idle_sql = "SELECT count(*) FROM activity_sessions WHERE state = 'idle in transaction'"
    if fixture:
        if not service.activity_view:
            raise DatabaseReadUnavailable("fixture requires a scoped activity view")
        since = created.isoformat()
        connections_sql = f"SELECT count(*) FROM activity_sessions WHERE backend_start >= '{since}'"
        connection_column = "count"
        scope = "fixture_sessions"
        idle_sql += f" AND backend_start >= '{since}' AND xact_start >= '{since}'"
    count = _scalar(executor, service.name, uid, connections_sql, connection_column, deadline)
    idle = _scalar(executor, service.name, uid, idle_sql, "count", deadline) if service.activity_view else None
    capacity = _scalar(executor, service.name, uid,
                       "SELECT setting FROM pg_catalog.pg_settings WHERE name = 'max_connections'", "setting", deadline)
    if capacity <= 0:
        raise DatabaseReadUnavailable("invalid max_connections")
    return {"view": "connection_pressure", "service": service.name, "connections": max(0, count - (not fixture)),
            "connection_scope": scope, "max_connections": capacity, "idle_in_transaction": idle}
