"""Project and update Application incident visibility without changing incident records."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from sqlalchemy import func, or_, select, text

from .safety import fail
from .storage import HiddenIncident, Incident, Job, Mutex

TERMINAL_STATES = ("completed", "failed", "handoff")
ACTIVE_JOBS = ("queued", "leased", "reconciliation_required")


def store_identity(store, session=None) -> str | None:
    """Fingerprint the configured endpoint and the relations resolved by its connection."""
    if store is None:
        return None
    url = store.engine.url
    backend = url.get_backend_name()
    if backend == "postgresql":
        if session is None:
            with store.read() as current:
                return store_identity(store, current)
        # Read the effective target, including settings supplied via libpq options,
        # service files, environment defaults or ALTER ROLE. Avoid reading raw options.
        connection = session.connection().connection.driver_connection.info
        target = tuple(session.execute(text("""
            SELECT pg_catalog.host(pg_catalog.inet_server_addr()), pg_catalog.inet_server_port(),
                   pg_catalog.current_database(), session_user, current_user,
                   pg_catalog.current_setting('search_path'), pg_catalog.current_schemas(true)
        """)).one())
        relations = list(session.execute(text("""
            SELECT n.nspname FROM pg_catalog.unnest(CAST(:tables AS text[])) WITH ORDINALITY AS t(name, ordinal)
            LEFT JOIN pg_catalog.pg_class AS c ON c.oid = pg_catalog.to_regclass(t.name)
            LEFT JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            ORDER BY t.ordinal
        """), {"tables": [model.__tablename__ for model in (Incident, HiddenIncident, Job, Mutex)]}).scalars())
        if any(schema is None or schema.startswith("pg_temp_") for schema in relations):
            raise RuntimeError("application_store_identity_unavailable")
        options = {key: url.normalized_query[key] for key in
                   ("host", "hostaddr", "port", "dbname", "user", "service", "target_session_attrs",
                    "load_balance_hosts") if key in url.normalized_query}
        endpoint = (backend, url.host, url.port, url.database, url.username, options,
                    connection.host, connection.port, target, relations)
    else:
        database = url.database
        endpoint = (backend, str(Path(database).resolve()) if database not in (None, "", ":memory:")
                    else id(store.engine))
    return hashlib.sha256(json.dumps(endpoint, sort_keys=True).encode()).hexdigest()


def visible_clause():
    """Filter the UI lists and counts while preserving access to details by ID."""
    return Incident.id.not_in(select(HiddenIncident.incident_id))


def require_visible_for_supplement(session, incident_id: str) -> None:
    """Check the hide marker inside the supplement's existing store transaction."""
    if session.get(HiddenIncident, incident_id) is not None:
        fail(409, "incident_hidden", "숨김 처리된 사건에는 보완을 요청할 수 없습니다.")


def blockers(s, ids: list[str]) -> dict:
    return {
        "open_incidents": s.scalar(select(func.count()).select_from(Incident).where(
            Incident.id.in_(ids), Incident.state.not_in(TERMINAL_STATES))) if ids else 0,
        "active_jobs": s.scalar(select(func.count()).select_from(Job).where(
            Job.incident_id.in_(ids), Job.status.in_(ACTIVE_JOBS))) if ids else 0,
    }


def hide_targets(s, cutoff: float, linked_ids: list[str]) -> tuple[list[str], int]:
    rows = s.execute(select(Incident.id, HiddenIncident.batch).outerjoin(
        HiddenIncident, HiddenIncident.incident_id == Incident.id).where(
        or_(Incident.created_at <= cutoff, Incident.id.in_(linked_ids))).order_by(Incident.id)).all()
    ids = [incident_id for incident_id, batch in rows if batch is None]
    return ids, len(rows) - len(ids)


def hidden_in_batch(s, batch: str) -> list[str]:
    return list(s.scalars(select(HiddenIncident.incident_id).where(HiddenIncident.batch == batch)
                          .order_by(HiddenIncident.incident_id)))


def hidden_rows(s, ids: list[str]) -> dict:
    return {row.incident_id: row for row in s.scalars(select(HiddenIncident).where(HiddenIncident.incident_id.in_(ids)))}


def targets_exist(s, ids: list[str]) -> bool:
    return not ids or s.scalar(select(func.count()).select_from(Incident).where(
        Incident.id.in_(ids))) == len(set(ids))


def apply_locked(s, operation: str, batch: str, ids: list[str], reason: str, rows: dict) -> int:
    """Apply or recognize a replay on the frozen IDs while holding the store mutex."""
    if operation == "hide":
        now = time.time()
        for incident_id in ids:
            if incident_id not in rows:
                s.add(HiddenIncident(incident_id=incident_id, batch=batch, hidden_at=now, reason=reason))
    else:
        for row in rows.values():
            s.delete(row)
    return len(ids)
