"""Legacy global campaign lock and short-lived, fenced dev workload leases."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import JSON, and_, case, false, func, literal_column, or_, select, text, type_coerce
from sqlalchemy.dialects.postgresql import JSONB

from . import db
from .models import Action, CodeActionLink, INCIDENT_OPEN_STATES, Incident, Setting

KEY = "evaluation_lock"
WORKLOAD_LEASE_DEFAULT_TTL = 600
WORKLOAD_LEASE_MAX_TTL = 900
_CASE_QUARANTINE_PREFIX = "evaluation-quarantine:"
HBA_RESERVED_FIELD = "/dependency/hba_rule"
_WORKLOAD = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_cache: tuple[float, bool] = (0.0, False)


class WorkloadLeaseConflict(RuntimeError):
    """The target cannot be reserved without interrupting an existing owner."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _value(row: Setting | None) -> dict:
    return row.value if row and isinstance(row.value, dict) else {}


def _unexpired(value: dict, now: datetime) -> bool:
    try:
        return bool(value.get("owner")) and datetime.fromisoformat(value["until"]) > now
    except (KeyError, TypeError, ValueError):
        return False


def _lease_key(namespace: str, workload: str) -> str | None:
    if namespace != "dev" or not isinstance(workload, str) or not _WORKLOAD.fullmatch(workload):
        return None
    return hashlib.sha256(f"evaluation-workload:{namespace}/{workload}".encode()).hexdigest()


def validate_workload_lease(namespace: str, workload: str, owner: str, ttl_s: int | None = None) -> str:
    key = _lease_key(namespace, workload)
    if not key or not isinstance(owner, str) or not _OWNER.fullmatch(owner):
        raise ValueError("scoped lease requires namespace dev, a valid workload, and a valid owner")
    if ttl_s is not None and (type(ttl_s) is not int or not 1 <= ttl_s <= WORKLOAD_LEASE_MAX_TTL):
        raise ValueError(f"scoped lease TTL must be 1–{WORKLOAD_LEASE_MAX_TTL} seconds")
    return key


def lock_incident_fingerprint(session, fingerprint: str) -> None:
    """Serialize a lease with signal intake, including when its settings row has not been inserted yet."""
    if session.get_bind().dialect.name == "sqlite":
        connection = session.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "incident:" + fingerprint})


def _same_scope(value: dict, namespace: str, workload: str) -> bool:
    return value.get("namespace") == namespace and value.get("workload") == workload


def workload_lease_active(session, namespace: str, workload: str) -> bool:
    """Check inside the intake transaction after acquiring its fingerprint lock. Never cache this result."""
    if quarantine_active(session, namespace, workload):
        return True
    key = _lease_key(namespace, workload)
    if key is None:
        return False
    value = _value(session.get(Setting, key))
    return _same_scope(value, namespace, workload) and _unexpired(value, _now())


def quarantine_key(namespace: str, workload: str, *, dependency: str | None = None) -> str:
    scope = f"dependency:{dependency}" if dependency else f"workload:{namespace}/{workload}"
    return "evalq:" + hashlib.sha256(scope.encode()).hexdigest()[:56]


def quarantine_active(session, namespace: str, workload: str, *, dependency: str | None = None,
                      evaluation_run_id: str | None = None, incident_id: int | None = None) -> bool:
    value = _value(session.get(Setting, quarantine_key(namespace, workload, dependency=dependency)))
    if value and (not evaluation_run_id or value.get("evaluation_run_id") != evaluation_run_id):
        return True
    sqlite = session.get_bind().dialect.name == "sqlite"
    field, target = ("dependencies", dependency) if dependency else ("workloads", f"{namespace}/{workload}")
    query = select(Setting.key).where(Setting.key.startswith(_CASE_QUARANTINE_PREFIX),
                                      _case_contains(field, target, sqlite=sqlite))
    if evaluation_run_id and incident_id is not None:
        query = query.where(~_case_contains("incidents", incident_id, sqlite=sqlite))
    return session.scalars(select(query.exists())).first() is True


def _case_contains(field, target, *, sqlite):
    if sqlite:
        items = func.json_each(Setting.value, f"$.{field}").table_valued("value")
        return select(1).select_from(items).where(items.c.value == target).correlate(Setting).exists()
    return func.coalesce(Setting.value[field].contains([target]), False)


def _other_case_quarantines(session, incident_id):
    for row in session.scalars(select(Setting).where(Setting.key.startswith(_CASE_QUARANTINE_PREFIX))):
        value = _value(row)
        if incident_id is None or incident_id not in (value.get("incidents") or []):
            yield value


def _dependency_namespaces(cfg):
    autonomy = getattr(cfg, "autonomy", None)
    return {service.name: service.namespace for service in getattr(autonomy, "dependency_services", ()) or ()}


def quarantine_blocks_operations(session, incident, operations, *, cfg=None) -> bool:
    """Block direct and indirect Kubernetes changes to a quarantined target."""
    from .commands import operation_kind

    if quarantine_active(session, incident.namespace, incident.workload,
                         evaluation_run_id=incident.evaluation_run_id, incident_id=incident.id):
        return True
    if not operations:
        return False
    dependencies = _dependency_namespaces(cfg)
    for case in _other_case_quarantines(session, incident.id if incident.evaluation_run_id else None):
        reserved_dependencies = case.get("dependencies") or []
        if any(name not in dependencies for name in reserved_dependencies):
            return True  # The stored quarantine's dependency namespace cannot be resolved.
        protected_namespaces = {dependencies[name] for name in reserved_dependencies}
        resources = {(r.get("namespace"), r.get("kind"), r.get("name")) for r in case.get("mutable_resources") or []}
        if any(op.get("namespace") is None or op.get("namespace") in protected_namespaces
               or (op.get("namespace"), operation_kind(op), op.get("name")) in resources for op in operations):
            return True
        for entry in case.get("workloads") or []:
            namespace, _, workload = entry.partition("/")
            if any(_workload_impacts(op, namespace, workload) for op in operations):
                return True
    quarantines = session.scalars(select(Setting).where(Setting.key.startswith("evalq:")))
    for row in quarantines:
        value = _value(row)
        namespace = value.get("namespace")
        if incident.evaluation_run_id and value.get("evaluation_run_id") == incident.evaluation_run_id:
            continue
        if dependency := value.get("dependency"):
            # Command operations do not declare a complete set of indirect
            # effects (selectors, mounted configuration, storage, scheduling).
            # The workload namespace in the quarantine row is not the DB namespace.
            if dependency not in dependencies or any(
                    op.get("namespace") in (None, dependencies[dependency]) for op in operations):
                return True
            continue
        if not namespace:
            continue
        if any(_workload_impacts(op, namespace, value.get("workload")) for op in operations):
            return True
    return False


def _workload_impacts(op, namespace, workload):
    from .commands import operation_kind

    return op.get("namespace") in (None, namespace) and (
        operation_kind(op) != "Deployment" or op.get("name") == workload)


def quarantine_exists(incident, operations, dependency_names, cfg, *, sqlite, hba_identity=None):
    """Build the final send check against the same scopes as the preliminary admission check."""
    from .commands import operation_kind

    legacy_keys = [quarantine_key(incident.namespace, incident.workload)]
    legacy_keys.extend(quarantine_key("", "", dependency=name) for name in dependency_names)
    legacy_targets = []
    case_targets = [_case_contains("workloads", f"{incident.namespace}/{incident.workload}", sqlite=sqlite)]
    case_targets.extend(_case_contains("dependencies", name, sqlite=sqlite) for name in dependency_names)

    def case_members(field, *, strings=False):
        if sqlite:
            return func.json_each(Setting.value, f"$.{field}").table_valued("value")
        array = Setting.value[field]
        valid_array = case((func.jsonb_typeof(array) == "array", array))
        expand = func.jsonb_array_elements_text if strings else func.jsonb_array_elements
        return expand(valid_array).table_valued("value")

    def case_reserves(namespace, kind, name):
        resources = case_members("mutable_resources")
        resource = type_coerce(resources.c.value, JSON if sqlite else JSONB)
        return select(1).select_from(resources).where(
            resource["namespace"].as_string() == namespace, resource["kind"].as_string() == kind,
            resource["name"].as_string() == name).correlate(Setting).exists()

    if hba_identity and hba_identity.get("namespace") and hba_identity.get("pod"):
        case_targets.append(case_reserves(hba_identity["namespace"], "Pod", hba_identity["pod"]))

    dependency_scopes = _dependency_namespaces(cfg)
    legacy_dependency = Setting.value["dependency"].as_string()
    legacy_namespace = Setting.value["namespace"].as_string()
    legacy_workload = Setting.value["workload"].as_string()
    if operations:
        # An unresolved dependency scope cannot rule out an overlap with the write.
        legacy_targets.append(and_(func.coalesce(legacy_dependency, "") != "",
                                   legacy_dependency.not_in(dependency_scopes)))
        dependencies = case_members("dependencies", strings=True)
        case_targets.append(select(1).select_from(dependencies).where(
            dependencies.c.value.not_in(dependency_scopes)).correlate(Setting).exists())
    for op in operations:
        ns, kind, name = op.get("namespace"), operation_kind(op), op.get("name")
        protected = [dep for dep, dep_ns in dependency_scopes.items() if ns in (None, dep_ns)]
        legacy_targets.append(or_(
            legacy_dependency.in_(protected),
            and_(func.coalesce(legacy_dependency, "") == "", func.coalesce(legacy_namespace, "") != "",
                 legacy_namespace == ns if ns is not None else True,
                 legacy_workload == name if kind == "Deployment" else True)))
        if ns is None:
            case_targets.append(True)
            continue
        case_targets.extend(_case_contains("dependencies", dep, sqlite=sqlite) for dep in protected)
        if kind == "Deployment":
            legacy_keys.append(quarantine_key(ns, name))
            case_targets.append(_case_contains("workloads", f"{ns}/{name}", sqlite=sqlite))
        else:
            workloads = case_members("workloads", strings=True)
            prefix = f"{ns}/"
            case_targets.append(select(1).select_from(workloads).where(
                func.substr(workloads.c.value, 1, len(prefix)) == prefix).correlate(Setting).exists())
        case_targets.append(case_reserves(ns, kind, name))

    legacy_owner = case_owner = True
    if incident.evaluation_run_id:
        legacy_owner = func.coalesce(Setting.value["evaluation_run_id"].as_string() == incident.evaluation_run_id,
                                     false()).is_(False)
        case_owner = ~_case_contains("incidents", incident.id, sqlite=sqlite)
    direct = select(1).where(Setting.key.in_(legacy_keys), legacy_owner).correlate(None).exists()
    legacy = select(1).where(Setting.key.like(literal_column("'evalq:%'")), legacy_owner,
                             or_(false(), *legacy_targets)).correlate(None).exists()
    campaign = select(1).where(Setting.key.like(literal_column(f"'{_CASE_QUARANTINE_PREFIX}%'")), case_owner,
                               or_(*case_targets)).correlate(None).exists()
    return or_(direct, legacy, campaign)


def reservation_allows(incident, operation, paths) -> bool:
    """Check the exact resource and every modified field against the driver's baseline."""
    resources = (incident.handoff or {}).get("evaluation_reservation") or []
    return bool(incident.evaluation_run_id and reserved_fields_allow(resources, operation, paths))


def kubernetes_fields_allow(fields, paths) -> bool:
    """Match Kubernetes field paths, excluding the dependency reservation namespace."""
    return bool(paths) and all(
        path != "/dependency" and not path.startswith("/dependency/")
        and any(path == field or (field != "/" and path.startswith(field + "/")) for field in fields)
        for path in paths
    )


def hba_reservation_allows(resources, identity) -> bool:
    """Require the exact dependency marker on the reserved Pod UID."""
    return bool(identity.get("uid")) and any(
        entry.get("kind") == "Pod" and entry.get("namespace") == identity.get("namespace")
        and entry.get("name") == identity.get("pod") and entry.get("uid") == identity["uid"]
        and HBA_RESERVED_FIELD in (entry.get("fields") or [])
        for entry in resources
    )


def reserved_resource_matches(resource, operation) -> bool:
    return all(resource.get(key) == operation.get(key) for key in ("kind", "namespace", "name"))


def reserved_uid_replaced(resources, operation, observed_uid):
    pinned = {row["uid"] for row in resources if row.get("uid") and reserved_resource_matches(row, operation)}
    return bool(pinned and observed_uid and observed_uid not in pinned)


def reserved_fields_allow(resources, operation, paths, *, require_uid=False) -> bool:
    if not paths:
        return False
    for entry in resources:
        if not reserved_resource_matches(entry, operation):
            continue
        if require_uid and (not entry.get("uid") or entry["uid"] != operation.get("uid")):
            continue
        fields = tuple(field if field.startswith("/") else "/" + field.replace(".", "/")
                       for field in entry.get("fields") or [] if isinstance(field, str) and field.strip())
        if kubernetes_fields_allow(fields, paths):
            return True
    return False


def _target_busy(session, namespace: str, workload: str) -> bool:
    target = (Incident.namespace == namespace, Incident.workload == workload)
    return any(session.scalar(query.limit(1)) is not None for query in (
        select(Incident.id).where(*target, Incident.status.in_(INCIDENT_OPEN_STATES)),
        select(Action.id).join(Incident, Incident.id == Action.incident_id)
            .where(*target, Action.status.in_(("proposed", "pending_approval", "approved", "executing"))),
        # Any live code action, whatever its service: a release can deploy services other than the incident's own
        # (and a production one stages in dev), and the Application store's deploy queue is not under these locks.
        # While a link is live no reservation can start, so a deploy that passed its quarantine check cannot meet one.
        select(CodeActionLink.action_id).where(or_(CodeActionLink.state == "requested",
                                                   CodeActionLink.projected_status.in_(INCIDENT_OPEN_STATES))),
    )) or application_work_live()


APPLICATION_FINAL_STATES = ("handoff", "completed", "failed")
APPLICATION_LIVE_JOBS = ("queued", "leased", "running", "reconciliation_required")


def application_work_live() -> bool:
    """Read the Application store itself, since the Core link projection can lag it (a handed-off code action resumed by
    an operator supplement keeps its observed `handed_off` link). True while any Application incident is unfinished or
    any job is pending, and also when the store is configured but cannot be read."""
    from .application.settings import ApplicationSettings
    from .application.storage import Incident as ApplicationIncident, Job, Store

    settings = ApplicationSettings.from_env()
    if not (settings.database_url_file or settings.database_url):
        return False  # no Application store in this runtime
    try:
        if not settings.resolved_database_url():
            return True
        store = Store(settings, core_process=True)
    except Exception:  # noqa: BLE001 - unreadable configuration is not evidence of idleness
        return True
    if store.factory is None:
        return True
    try:
        with store.read(bounded=True) as session:
            return any(session.scalar(query.limit(1)) is not None for query in (
                select(ApplicationIncident.id).where(ApplicationIncident.state.not_in(APPLICATION_FINAL_STATES)),
                select(Job.id).where(Job.status.in_(APPLICATION_LIVE_JOBS)),
            ))
    except Exception:  # noqa: BLE001
        return True
    finally:
        store.engine.dispose()


def acquire_workload_lease(namespace: str, workload: str, owner: str,
                           ttl_s: int = WORKLOAD_LEASE_DEFAULT_TTL) -> dict:
    key = validate_workload_lease(namespace, workload, owner, ttl_s)
    token = secrets.token_urlsafe(32)
    with db.session() as session:
        lock_incident_fingerprint(session, f"{namespace}/{workload}")
        now = _now()
        if _unexpired(_value(session.get(Setting, KEY)), now):
            raise WorkloadLeaseConflict("a legacy evaluation campaign is active")
        row = session.get(Setting, key)
        current = _value(row)
        if current and not _same_scope(current, namespace, workload):
            raise WorkloadLeaseConflict("scoped lease identity does not match")
        if _unexpired(current, now) or quarantine_active(session, namespace, workload) or _target_busy(session, namespace, workload):
            raise WorkloadLeaseConflict("the dev workload already has an active owner")
        # The admission checks read the Application store too; the lease runs from when they finished.
        expiration = (_now() + timedelta(seconds=ttl_s)).isoformat()
        scope = {"namespace": namespace, "workload": workload, "owner": owner}
        value = {**scope, "until": expiration, "token_sha256": hashlib.sha256(token.encode()).hexdigest()}
        if row is None:
            session.add(Setting(key=key, value=value))
        else:
            row.value = value
    return {**scope, "token": token, "expires_at": expiration}


def _lease_owned(row: Setting | None, namespace: str, workload: str, owner: str, token: str) -> bool:
    value = _value(row)
    digest = value.get("token_sha256")
    return (_same_scope(value, namespace, workload) and value.get("owner") == owner
            and _unexpired(value, _now()) and isinstance(digest, str) and bool(_SHA256.fullmatch(digest))
            and hmac.compare_digest(digest, hashlib.sha256(token.encode()).hexdigest()))


def workload_lease_owned(namespace: str, workload: str, owner: str, token: str) -> bool:
    key = validate_workload_lease(namespace, workload, owner)
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return False
    with db.session() as session:
        return (not _unexpired(_value(session.get(Setting, KEY)), _now())
                and _lease_owned(session.get(Setting, key), namespace, workload, owner, token))


def renew_workload_lease(namespace: str, workload: str, owner: str, token: str, ttl_s: int) -> str | None:
    key = validate_workload_lease(namespace, workload, owner, ttl_s)
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return None
    with db.session() as session:
        lock_incident_fingerprint(session, f"{namespace}/{workload}")
        row = session.get(Setting, key)
        if _unexpired(_value(session.get(Setting, KEY)), _now()) or not _lease_owned(row, namespace, workload, owner, token):
            return None
        current = _value(row)
        expiration = max(datetime.fromisoformat(current["until"]), _now() + timedelta(seconds=ttl_s)).isoformat()
        row.value = {**current, "until": expiration}
        return expiration


def release_workload_lease(namespace: str, workload: str, owner: str, token: str) -> bool:
    key = validate_workload_lease(namespace, workload, owner)
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return False
    with db.session() as session:
        lock_incident_fingerprint(session, f"{namespace}/{workload}")
        row = session.get(Setting, key)
        if not _lease_owned(row, namespace, workload, owner, token):
            return False
        session.delete(row)
    return True


def set_lock(owner: str, ttl_s: int = 900) -> None:
    until = (datetime.now(timezone.utc) + timedelta(seconds=ttl_s)).isoformat()
    with db.session() as s:
        row = s.get(Setting, KEY)
        if row is None:
            s.add(Setting(key=KEY, value={"owner": owner, "until": until}))
        else:
            row.value = {"owner": owner, "until": until}


def clear_lock() -> None:
    with db.session() as s:
        row = s.get(Setting, KEY)
        if row is not None:
            row.value = {"owner": None, "until": datetime.now(timezone.utc).isoformat()}


def evaluation_lock_active() -> bool:
    """Cheap (5 s cache) check used on every incoming signal."""
    global _cache
    now = time.monotonic()
    if now - _cache[0] < 5.0:
        return _cache[1]
    active = False
    try:
        with db.session() as s:
            row = s.get(Setting, KEY)
            until = (row.value or {}).get("until") if row else None
            if until and (row.value or {}).get("owner"):
                active = datetime.fromisoformat(until) > datetime.now(timezone.utc)
    except Exception:  # noqa: BLE001 - a DB blip must not silence live alerts
        active = False
    _cache = (now, active)
    return active
