"""Approved dependency steps for named Postgres Pods. Only catalog diagnostics are enabled this round."""
from __future__ import annotations

import csv
import io
import ipaddress
import json
import queue
import re
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from .dependency_hba import KILL_AFTER_S
from .redact import redact

STEP_TYPES = ("sql_read", "sql_config", "session_terminate", "hba_rule")
WRITE_TYPES = frozenset(STEP_TYPES[1:])
WRITES_ENABLED = False
# Owner delegation under D3 (2026-12-01) enables guarded HBA additions only.
# sql_config and session_terminate stay off.
ENABLED_WRITE_TYPES: frozenset = frozenset({"hba_rule"})

IDENT = re.compile(r"[a-z_][a-z0-9_]{0,62}")
ASCII_SQL = re.ASCII | re.IGNORECASE
WORD = r"[a-z_][a-z0-9_]*"
HBA_PATH = re.compile(r"/[a-zA-Z0-9_./-]{1,200}/pg_hba\.conf")
HASH = re.compile(r"[0-9a-f]{64}")
HBA_TYPES = ("host", "hostssl", "hostnossl", "local")
HBA_METHODS = ("scram-sha-256", "md5", "reject")
DIAGNOSTIC_OUTPUT_CHARS = 2000
DIAGNOSTIC_ROW_LIMIT = 50

# Values in these settings contain no connection strings, credentials or executable commands.
SESSION_READ_ONLY_SETTINGS = ("default_transaction_read_only", "transaction_read_only")
SETTING_READ_NAMES = (
    *SESSION_READ_ONLY_SETTINGS, "idle_in_transaction_session_timeout", "lock_timeout", "max_connections",
    "shared_buffers", "work_mem",
)
READ_COLUMNS = {
    "pg_settings": frozenset("name setting unit context source pending_restart".split()),
    "pg_stat_activity": frozenset(
        "pid datname usename backend_type backend_start xact_start query_start state_change "
        "wait_event_type wait_event state".split()
    ),
    "pg_stat_database": frozenset(
        "datname numbackends xact_commit xact_rollback deadlocks blks_read blks_hit temp_files temp_bytes".split()
    ),
}
HBA_READ_COLUMNS = frozenset("line_number rule_number type database user_name address netmask auth_method".split())
ACTIVITY_READ_COLUMNS = frozenset("backend_start xact_start state wait_event_type wait_event".split())
DIAGNOSTIC_VIEW = re.compile(r"([a-z_][a-z0-9_]{0,62})\.([a-z_][a-z0-9_]{0,62})")
READ_AGGREGATES = frozenset({"count", "min", "max", "sum", "avg"})
ARRAY_COLUMNS = frozenset({"database", "user_name"})
RECOVERY_READ = re.compile(r"select\s+(?:pg_catalog\.)?pg_is_in_recovery\s*\(\s*\)", ASCII_SQL)
READ_SELECT = re.compile(
    rf"select\s+(?P<columns>.+?)\s+from\s+(?P<catalog>pg_catalog\.)?(?P<view>{WORD})"
    rf"(?:\s+where\s+(?P<where>.+?))?(?:\s+order\s+by\s+(?P<order>{WORD})(?:\s+(?P<direction>asc|desc))?)?"
    r"(?:\s+limit\s+(?P<limit>[0-9]{1,2}))?", ASCII_SQL | re.DOTALL,
)
PROJECTION = re.compile(rf"(?:(?P<aggregate>{WORD})\s*\(\s*(?P<argument>{WORD}|\*)\s*\)|(?P<column>{WORD}))",
                        ASCII_SQL)
PREDICATE = re.compile(
    rf"\s*(?P<column>{WORD})\s*(?:(?P<null>is\s+(?:not\s+)?null)|"
    r"(?P<operator><=|>=|<>|=|<|>)\s*(?P<value>'[a-z0-9_ .:/+@-]{0,120}'|-?[0-9]{1,18}|true|false))"
    r"\s*(?P<more>\s+and\s+|\Z)", ASCII_SQL,
)
READ_TOKEN = re.compile(rf"'(?:[^']|'')*'|{WORD}|-?[0-9]+|<=|>=|<>|[^\s]", ASCII_SQL)
READ_KEYWORDS = frozenset("select from where and is not null order by asc desc limit".split())
ALTER = re.compile(rf"alter\s+system\s+(?:(set)\s+({WORD})\s*(?:=|\bto\b)\s*(.+)|(reset)\s+({WORD}))",
                   ASCII_SQL | re.DOTALL)

# Zero for a direct diagnostic login. Its only allowed membership can reserve
# a connection slot and must carry no inherited roles or grant authority.
READ_LOGIN_GUARD = (
    "SELECT 1 / pg_catalog.count(*) - 1 FROM pg_catalog.pg_roles AS login "
    "WHERE rolname = CURRENT_USER AND rolcanlogin "
    "AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls) "
    "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members AS membership "
    "LEFT JOIN pg_catalog.pg_roles AS reserved ON reserved.oid = membership.roleid "
    "AND reserved.rolname = 'pg_use_reserved_connections' "
    "WHERE membership.member = login.oid AND (reserved.oid IS NULL OR membership.admin_option "
    "OR EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members WHERE member = reserved.oid)))"
)

# name -> (native unit, maximum in native units). log_line_prefix has its own restricted format.
CONFIG_LIMITS = {
    "idle_in_transaction_session_timeout": ("ms", 3_600_000),
    "lock_timeout": ("ms", 300_000),
    "work_mem": ("kB", 65_536),
    "log_line_prefix": ("", None),
}
SIZE_UNITS = {"kB": 1, "MB": 1024}
TIME_UNITS = {"ms": 1, "s": 1000, "min": 60_000, "h": 3_600_000}
LOG_PREFIX = re.compile(r"(?:%[a-zA-Z%]|[ \t,.\[\]()|:/-]){0,120}")


class DependencyError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _ExecNotSent(DependencyError):
    pass


def _plain(sql: str) -> str:
    text = sql.strip() if isinstance(sql, str) else ""
    text = text.removesuffix(";").rstrip()
    if not text or len(text) > 2000 or any(mark in text for mark in (";", "--", "/*", "$", "\\", "\x00")):
        raise DependencyError("statement_not_single_plain")
    return text


def _bounded_read_limit(limit: str | None) -> int:
    return min(max(int(limit), 1), DIAGNOSTIC_ROW_LIMIT) if limit is not None else DIAGNOSTIC_ROW_LIMIT


def diagnostic_implicit_row_limit(sql: str | None) -> int | None:
    """Recover the LiveProbe row cap for a stored query that relied on the default."""
    if not isinstance(sql, str):
        return None
    text = sql.strip().removesuffix(";").rstrip()
    match = READ_SELECT.fullmatch(text)
    return DIAGNOSTIC_ROW_LIMIT if match and match["limit"] is None else None


def diagnostic_sql_key(sql: str | None) -> tuple[str, ...]:
    """Compare diagnostic SQL without changing identifier spelling or literal contents."""
    if not isinstance(sql, str):
        return ()
    return tuple(token.lower() if token.lower() in READ_KEYWORDS else token for token in READ_TOKEN.findall(sql))


def diagnostic_csv_rows(output: str, *, clipped: bool = False) -> int:
    if clipped:
        # The final physical line may end inside a row or a quoted multiline cell.
        output = output[:output.rfind("\n") + 1]
    rows = csv.reader(io.StringIO(output, newline=""), strict=True)
    count = 0
    try:
        next(rows, None)  # CSV header
        for _ in rows:
            count += 1
    except csv.Error:
        pass  # An incomplete final CSV record contributes no row.
    return count


def _read_sql(text: str, *, hba_view: str | None = None, activity_view: str | None = None
              ) -> tuple[str, dict[str, str], bool, int | None]:
    """Return compiled SQL, its bound diagnostic view, session defaults flag, and any implicit row cap."""
    if RECOVERY_READ.fullmatch(text):
        return f"SELECT pg_catalog.pg_is_in_recovery() LIMIT 1 OFFSET ({READ_LOGIN_GUARD})", {}, False, None
    match = READ_SELECT.fullmatch(text)
    if match is None:
        raise DependencyError("statement_not_read_only")

    view = match["view"].lower()
    diagnostic_view = {}
    if view in {"hba_rules", "activity_sessions"} and not match["catalog"]:
        kind = "hba" if view == "hba_rules" else "activity"
        registered = hba_view if kind == "hba" else activity_view
        relation = DIAGNOSTIC_VIEW.fullmatch(registered) if isinstance(registered, str) else None
        if not relation or relation[1].startswith("pg_") or relation[1] in {"information_schema", "public"}:
            raise DependencyError(f"diagnostic_{kind}_view_unavailable")
        diagnostic_view[f"{kind}_view"] = registered
        qualified_view = f'"{relation[1]}"."{relation[2]}"'
        allowed = HBA_READ_COLUMNS if kind == "hba" else ACTIVITY_READ_COLUMNS
    elif view in READ_COLUMNS:
        qualified_view = f"pg_catalog.{view}"
        allowed = READ_COLUMNS[view]
    else:
        raise DependencyError("statement_not_read_only")
    projections = []
    for item in match["columns"].lower().split(","):
        part = PROJECTION.fullmatch(item.strip())
        if part and part["column"] in allowed:
            projections.append(part["column"])
        elif part and part["aggregate"] in READ_AGGREGATES and (
                (part["argument"] in allowed and (part["argument"] not in ARRAY_COLUMNS or part["aggregate"] == "count"))
                or (part["aggregate"] == "count" and part["argument"] == "*")):
            projections.append(f"pg_catalog.{part['aggregate']}({part['argument']})")
        else:
            raise DependencyError("statement_not_read_only")
    # The grammar has no GROUP BY. PostgreSQL refuses a plain column (or an ORDER BY column) beside an aggregate
    # with a GroupingError, so refuse it here and let the planner re-plan instead of sending a failing read.
    aggregated = any(p.startswith("pg_catalog.") for p in projections)
    if aggregated and (not all(p.startswith("pg_catalog.") for p in projections) or match["order"]):
        raise DependencyError("read_aggregate_without_group_by")

    conditions = []
    observe_session_defaults = view == "pg_settings"
    if observe_session_defaults:
        names = ", ".join(f"'{name}'" for name in SETTING_READ_NAMES)
        conditions.append(f"name IN ({names})")
    remaining = match["where"]
    while remaining is not None:
        clause = PREDICATE.match(remaining)
        if clause is None or clause["column"].lower() not in allowed - ARRAY_COLUMNS:
            raise DependencyError("statement_not_read_only")
        column = clause["column"].lower()
        if clause["null"]:
            conditions.append(f"{column} {' '.join(clause['null'].upper().split())}")
        else:
            if view == "pg_settings" and column == "name":
                setting = clause["value"][1:-1]
                if setting not in SETTING_READ_NAMES:
                    raise DependencyError("statement_not_read_only")
                if clause["operator"] == "=" and setting not in SESSION_READ_ONLY_SETTINGS:
                    observe_session_defaults = False
            conditions.append(f"{column} {clause['operator']} {clause['value']}")
        remaining = remaining[clause.end():] if clause["more"] else None

    statement = f"SELECT {', '.join(projections)} FROM {qualified_view}"
    if conditions:
        statement += " WHERE " + " AND ".join(conditions)
    if match["order"]:
        order = match["order"].lower()
        if order not in allowed - ARRAY_COLUMNS:
            raise DependencyError("statement_not_read_only")
        statement += f" ORDER BY {order} {(match['direction'] or 'asc').upper()}"
    limit = _bounded_read_limit(match["limit"])
    implicit_limit = limit if match["limit"] is None else None
    return (f"{statement} LIMIT {limit} OFFSET ({READ_LOGIN_GUARD})", diagnostic_view,
            observe_session_defaults, implicit_limit)


def _config_value(name: str, value: str, *, requested: bool) -> str:
    native, maximum = CONFIG_LIMITS[name]
    if maximum is None:
        if LOG_PREFIX.fullmatch(value):
            return value
    else:
        match = re.fullmatch(r"([0-9]{1,12})\s*([a-zA-Z]*)", value)
        if match:
            number, unit = match.groups()
            factors = SIZE_UNITS if native == "kB" else TIME_UNITS
            if not unit or unit in factors:
                amount = int(number) * factors.get(unit, 1)
                minimum = 64 if native == "kB" else 0
                if not requested or minimum <= amount <= maximum:
                    return str(amount)
    raise DependencyError("config_value_invalid")


def classify(sql: str, *, hba_view: str | None = None, activity_view: str | None = None) -> dict:
    """Classify the supported SELECT and ALTER SYSTEM forms, rejecting all other SQL."""
    text = _plain(sql)
    alter = ALTER.fullmatch(text)
    if alter:
        _, set_name, literal, _, reset_name = alter.groups()
        name = (set_name or reset_name).lower()
        if name not in CONFIG_LIMITS:
            raise DependencyError("config_parameter_forbidden")
        value = None
        if literal is not None:
            value = literal[1:-1] if literal.startswith("'") and literal.endswith("'") else literal
            _config_value(name, value, requested=True)
        return {"type": "sql_config", "parameter": name, "value": value, "sql": _alter_sql(name, value)}
    if re.match(r"(?:grant|revoke|(?:alter|create|drop)\s+(?:role|user))\b", text, ASCII_SQL):
        raise DependencyError("permission_change_forbidden")
    if not re.match(r"select\b", text, ASCII_SQL):
        raise DependencyError("statement_class_forbidden")
    _, diagnostic_view, _, _ = _read_sql(text, hba_view=hba_view, activity_view=activity_view)
    return {"type": "sql_read", "sql": text, **diagnostic_view}


def _alter_sql(name: str, value: str | None) -> str:
    if value is None:
        return f"ALTER SYSTEM RESET {name}"
    return f"ALTER SYSTEM SET {name} = '{value}'"


def _literal(value: str) -> str:
    # Only for values handled by the executor's fixed SQL, with standard_conforming_strings enabled.
    return "'" + value.replace("'", "''") + "'"


def hba_line(rule: dict) -> str:
    if not isinstance(rule, dict) or rule.get("type") not in HBA_TYPES or rule.get("method") not in HBA_METHODS:
        raise DependencyError("hba_rule_invalid")
    names = []
    for key in ("database", "user"):
        value = rule.get(key)
        if not isinstance(value, str) or len(value) > 200 or any(not IDENT.fullmatch(p) for p in value.split(",")):
            raise DependencyError("hba_rule_invalid")
        names.append(value)
    if rule["type"] == "local":
        return f"local {names[0]} {names[1]} {rule['method']}"
    address = rule.get("address")
    if address not in ("all", "samehost", "samenet"):
        try:
            if not isinstance(address, str) or "/" not in address:
                raise ValueError
            address = str(ipaddress.IPv4Network(address, strict=True))
        except ValueError:
            raise DependencyError("hba_rule_invalid") from None
    return f"{rule['type']} {names[0]} {names[1]} {address} {rule['method']}"


# The script receives only validated arguments. HBA bytes stay in the Pod throughout.
# The registered image uses Alpine sh; a shell without pipefail refuses before touching files.
_HBA_SCRIPT = r"""
set -eu
set -o pipefail
umask 077
mode=$1 path=$2 expected=$3 desired=$4 backup=$5 edit=$6 line=$7 position=$8
[ -f "$path" ]
[ ! -L "$path" ]
digest() {
    sha256sum < "$1" | cut -d ' ' -f 1
}
render() {
    case "$edit" in
        add) printf '%s\n' "$line" && cat "$path" ;;
        remove)
            awk -v at="$position" -v want="$line" 'NR == at {
                sub(/^[ \t]+/, ""); sub(/[ \t\r]+$/, ""); gsub(/[ \t]+/, " "); found = ($0 == want)
            } END { exit !found }' "$path" || return 1
            head -n "$((position - 1))" "$path" || return 1
            tail -n "+$((position + 1))" "$path"
            ;;
        *) return 1 ;;
    esac
}
current=$(digest "$path")
if [ "$mode" = hash ]; then
    printf '%s\n' "$current"
    exit
fi
[ "$current" = "$expected" ]
if [ "$mode" = plan ]; then
    next=$(render | sha256sum | cut -d ' ' -f 1)
    [ "$(digest "$path")" = "$expected" ]
    printf '%s\n' "$next"
    exit
fi

# Serializes LiveProbe replacements in this Pod. External actors are outside this lock.
lock="$path.liveprobe-lock"
mkdir "$lock"
stage= copy=
trap 'if [ -n "$stage" ]; then rm -f "$stage"; fi
      if [ -n "$copy" ]; then rm -f "$copy"; fi
      rmdir "$lock"' EXIT
trap 'exit 1' HUP INT TERM
[ "$(digest "$path")" = "$expected" ]
stage=$(mktemp "$path.liveprobe-stage.XXXXXX")
case "$mode" in
    apply)
        render > "$stage"
        [ "$(digest "$stage")" = "$desired" ]
        if [ ! -e "$backup" ] && [ ! -L "$backup" ]; then
            copy=$(mktemp "$path.liveprobe-copy.XXXXXX")
            cat "$path" > "$copy"
            [ "$(digest "$copy")" = "$expected" ]
            ln "$copy" "$backup"
        fi
        [ -f "$backup" ]
        [ ! -L "$backup" ]
        [ "$(stat -c %a "$backup")" = 600 ]
        [ "$(digest "$backup")" = "$expected" ]
        ;;
    restore)
        [ -f "$backup" ]
        [ ! -L "$backup" ]
        [ "$(stat -c %a "$backup")" = 600 ]
        cat "$backup" > "$stage"
        [ "$(digest "$stage")" = "$desired" ]
        ;;
    *) exit 1 ;;
esac
[ "$(digest "$path")" = "$expected" ]
mv -f "$stage" "$path"
[ "$(digest "$path")" = "$desired" ]
"""


def _result(outcome: str, *, error: str | None = None, evidence: dict | None = None, **items) -> dict:
    result = {"ok": outcome == "applied", "outcome": outcome, "evidence": evidence or {}, **items}
    if error:
        result["error"] = error
    return result


class PostgresExecutor:
    """One registered service with a named-Pod lookup and a separate diagnostic login."""

    def __init__(self, service, transport, pods):
        self.service, self.transport, self.pods = service, transport, pods
        self.diagnostic_guard = None
        if service.credential != "local_socket":
            raise DependencyError("secret_credential_unsupported")

    def _gate(self, step: dict) -> str:
        kind = step.get("type")
        if not isinstance(kind, str):
            raise DependencyError("dependency_operation_forbidden")
        if kind in WRITE_TYPES and not (WRITES_ENABLED or kind in ENABLED_WRITE_TYPES):
            raise DependencyError("dependency_writes_disabled")
        if kind not in self.service.operations or step.get("service", self.service.name) != self.service.name:
            raise DependencyError("dependency_operation_forbidden")
        return kind

    def _read_user(self) -> str:
        user = self.service.read_user
        if not isinstance(user, str) or not IDENT.fullmatch(user) or user in {"postgres", self.service.db_user}:
            raise DependencyError("diagnostic_read_user_unavailable")
        return user

    def _target(self, expected: dict | None = None, *, deadline: float | None = None) -> dict:
        svc = self.service
        if not svc.pod_name:
            raise DependencyError("dependency_pod_unregistered")
        scope = {"namespace": svc.namespace, "pod": svc.pod_name, "container": svc.container}
        if expected is not None and (not expected.get("uid") or any(expected.get(k) != v for k, v in scope.items())):
            raise DependencyError("dependency_target_changed")
        try:
            options = {"deadline": deadline} if deadline is not None else {}
            pod = self.pods(svc.namespace, svc.pod_name, **options)
        except Exception:
            raise DependencyError("dependency_pod_unavailable") from None
        if not pod or not pod.get("uid") or pod.get("name") != svc.pod_name:
            raise DependencyError("dependency_pod_unavailable")
        if pod.get("phase") != "Running" or pod.get("deleting") or (svc.pod_selector and any(
                (pod.get("labels") or {}).get(k) != v for k, v in svc.pod_selector.items())):
            raise DependencyError("dependency_pod_unavailable")
        if expected is not None and expected["uid"] != pod["uid"]:
            raise DependencyError("dependency_target_changed")
        return {**scope, "uid": pod["uid"], **({"pod_ip": pod["pod_ip"]} if pod.get("pod_ip") else {})}

    def _exec(self, identity: dict, argv: list[str], *, timeout: float | None = None, before_send=None) -> str:
        options = {}
        if timeout is not None:
            options["timeout"] = timeout
        if before_send is not None:
            options["before_send"] = before_send
        try:
            rc, out = self.transport.run(identity["namespace"], identity["pod"], identity["container"], argv, **options)
        except DependencyError:
            raise
        except Exception:
            raise DependencyError("dependency_command_unconfirmed") from None
        if type(rc) is not int or rc != 0 or not isinstance(out, str):
            raise DependencyError("dependency_command_unconfirmed")
        return out

    def _sql(self, identity: dict, statement: str, *, write: bool = False, diagnostic_user: str | None = None,
             observe_session_defaults: bool = False, timeout: float | None = None) -> str:
        statement_ms = 5000 if timeout is None else min(5000, max(1, int(timeout * 1000)))
        options = (f"-c statement_timeout={statement_ms} -c search_path=pg_catalog,pg_temp -c standard_conforming_strings=on"
                   " -c datestyle=ISO,YMD -c timezone=UTC")
        # Compiled pg_settings reads need the fresh session's actual read-only settings.
        if not write and not observe_session_defaults:
            options += " -c default_transaction_read_only=on"
        # require_auth=none is supported by libpq in the registered PostgreSQL 17 images.
        argv = ["/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "PGOPTIONS=" + options,
                "PGCLIENTENCODING=UTF8", "PGCONNECT_TIMEOUT=5", "PGSERVICEFILE=/dev/null",
                "psql", "-X", "-w", "-q", "-v", "ON_ERROR_STOP=1",
                "-h", "/var/run/postgresql", "-p", "5432", "-U", diagnostic_user or self.service.db_user,
                "-d", "dbname=postgres passfile=/dev/null require_auth=none"]
        argv += ["--csv"] if diagnostic_user else ["-A", "-t"]
        return self._exec(identity, argv + ["-c", statement], timeout=timeout)

    def _json(self, identity: dict, statement: str, *, write: bool = False):
        try:
            return json.loads(self._sql(identity, statement, write=write))
        except (ValueError, TypeError):
            raise DependencyError("dependency_response_invalid") from None

    def prepare(self, step: dict, *, deadline: float | None = None) -> dict:
        kind = self._gate(step)
        if kind == "sql_read":
            parsed = classify(step.get("sql"), hba_view=self.service.hba_view, activity_view=self.service.activity_view)
            if parsed["type"] != kind:
                raise DependencyError("statement_class_forbidden")
            read_user = self._read_user()
            identity = {**self._target(deadline=deadline), "read_user": read_user}
            return {**parsed, "service": self.service.name, "identity": identity, "planned_backup": None,
                    "irreversible": False, "rollback": None,
                    "dry_run": {"ok": True, "note_ko": "읽기 전용 조회입니다."}}
        if kind == "sql_config":
            parsed = classify(step.get("sql"))
            if parsed["type"] != kind:
                raise DependencyError("statement_class_forbidden")
            return self._prepare_config(parsed)
        if kind == "session_terminate":
            return self._prepare_sessions(step)
        return self._prepare_hba(step)

    def _identity(self, prepared: dict) -> dict:
        identity = prepared.get("identity")
        if not isinstance(identity, dict):
            raise DependencyError("dependency_identity_missing")
        return identity

    def execute(self, prepared: dict, *, deadline: float | None = None) -> dict:
        """Revalidate the target and step before sending, and record a single attempt."""
        try:
            kind = self._gate(prepared)
            if kind == "sql_read":
                statement, diagnostic_view, observe_session_defaults, implicit_limit = _read_sql(
                    _plain(prepared.get("sql")), hba_view=self.service.hba_view, activity_view=self.service.activity_view)
                for key in ("hba_view", "activity_view"):
                    if diagnostic_view.get(key) != prepared.get(key):
                        raise DependencyError(f"diagnostic_{key}_changed")
                user = self._read_user()
                identity = self._identity(prepared)
                if identity.get("read_user") != user:
                    raise DependencyError("diagnostic_read_user_changed")
                identity = self._target(identity, deadline=deadline)
                if self.diagnostic_guard is not None and not self.diagnostic_guard():
                    raise DependencyError("diagnostic_read_disabled")
            else:
                return self._change(prepared)
        except DependencyError as exc:
            return _result("not_sent", error=exc.code)
        try:
            timeout = min(EXEC_TIMEOUT, _remaining(deadline)) if deadline is not None else None
        except TimeoutError:
            return _result("not_sent", error="exec_timed_out")
        try:
            output = self._sql(identity, statement, diagnostic_user=user,
                               observe_session_defaults=observe_session_defaults, timeout=timeout)
        except DependencyError as exc:
            # The compiled SELECT runs in a read-only session and writes nothing. A failed send or a non-zero exit is a
            # failed read; `unknown` is kept for writes, whose effect a non-zero exit leaves unconfirmed.
            code = "diagnostic_read_failed" if exc.code == "dependency_command_unconfirmed" else exc.code
            return _result("failed", error=code)
        row_limit_reached = implicit_limit is not None and diagnostic_csv_rows(output) == implicit_limit
        output = redact(output)
        return _result("applied", evidence={"identity": identity}, diagnostic_read=True,
                       output=output[:DIAGNOSTIC_OUTPUT_CHARS], truncated=len(output) > DIAGNOSTIC_OUTPUT_CHARS,
                       row_limit_reached=row_limit_reached)

    def observe(self, prepared: dict) -> dict:
        """Reconcile via remote reads only. File state alone cannot attest to an HBA reload."""
        try:
            identity = self._identity(prepared)
            kind = prepared.get("type")
            if prepared.get("service") != self.service.name or kind not in WRITE_TYPES:
                return _result("unknown", error="dependency_outcome_unconfirmed")
            self._target(identity)
            if kind == "sql_config":
                name = identity.get("parameter")
                if name not in CONFIG_LIMITS:
                    raise DependencyError("config_parameter_forbidden")
                state = self._config_state(identity, name)
                if self._config_matches(name, state, prepared["after"]):
                    return _result("applied", evidence={"state": state, "write_attributed": False})
                return _result("unknown", error="config_outcome_unconfirmed", evidence={"state": state})
            if kind == "hba_rule":
                path = self._hba_path(identity)
                if path != identity.get("path"):
                    raise DependencyError("hba_file_changed")
                observed = self._hba_hash(identity, path)
                status, behaviour = self._hba_program(identity, prepared, "probe")
                # Reconciliation reports what is observed; it never attributes a write it did not see complete.
                return _result("unknown", error="hba_outcome_unattributed",
                               evidence={"sha256": observed, "probe": behaviour if status == "OK" else None})
            targets = prepared.get("targets") or []
            remaining = len(self._sessions(identity, self._session_where(targets))) if targets else None
            return _result("unknown", error="session_outcome_unconfirmed",
                           evidence={"remaining": remaining, "irreversible": True})
        except DependencyError as exc:
            return _result("unknown", error=exc.code)
        except (KeyError, TypeError, ValueError):
            return _result("unknown", error="dependency_identity_missing")

    def rollback(self, prepared: dict) -> dict:
        """Explicitly authorized rollback only. The orchestration layer never calls it automatically."""
        try:
            kind = self._gate(prepared)
            if kind == "sql_read":
                return _result("applied", noop=True)
            if kind == "session_terminate":
                return _result("not_sent", error="step_irreversible")
            return self._change(prepared, restoring=True)
        except DependencyError as exc:
            return _result("not_sent", error=exc.code)

    def _change(self, prepared: dict, *, restoring: bool = False) -> dict:
        kind = prepared["type"]
        if kind == "hba_rule":
            return self._hba_run(prepared, restoring=restoring)
        identity = self._identity(prepared)
        self._target(identity)
        try:
            if kind == "sql_config":
                statement, verify = self._config_change(identity, prepared, restoring)
            elif kind == "hba_rule":
                argv, verify = self._hba_change(identity, prepared, restoring)
            else:
                return self._terminate(identity, prepared)
        except (KeyError, TypeError, ValueError):
            return _result("not_sent", error="dependency_intent_invalid")

        self._target(identity)
        evidence = {"send_attempted": True}
        try:
            if kind == "sql_config":
                self._sql(identity, statement, write=True)
            else:
                self._exec(identity, argv)
            evidence["sent"] = True
            evidence.update(verify())
        except DependencyError as exc:
            return _result("unknown", error=exc.code, evidence=evidence)
        except (KeyError, TypeError, ValueError):
            return _result("unknown", error="dependency_response_invalid", evidence=evidence)
        if kind == "hba_rule":
            # PostgreSQL can signal reload and parse the on-disk files without attesting to the active HBA rules.
            return _result("unknown", error="hba_reload_unconfirmed", evidence=evidence)
        return _result("applied", evidence=evidence)

    def _reload(self, identity: dict) -> None:
        if self._sql(identity, "SELECT pg_catalog.pg_reload_conf()", write=True).strip() != "t":
            raise DependencyError("dependency_reload_unconfirmed")

    def _config_state(self, identity: dict, name: str) -> dict:
        if name not in CONFIG_LIMITS:
            raise DependencyError("config_parameter_forbidden")
        state = self._json(identity, f"""
            WITH files AS (
                SELECT setting, seqno, sourcefile, error IS NOT NULL AS invalid,
                       sourcefile = pg_catalog.current_setting('data_directory') || '/postgresql.auto.conf' AS is_auto
                FROM pg_catalog.pg_file_settings WHERE name = {_literal(name)}
            )
            SELECT pg_catalog.json_build_object(
                'auto', (SELECT setting FROM files WHERE is_auto ORDER BY seqno DESC LIMIT 1),
                'lower', (SELECT setting FROM files WHERE NOT is_auto ORDER BY seqno DESC LIMIT 1),
                'lower_file', (SELECT sourcefile FROM files WHERE NOT is_auto ORDER BY seqno DESC LIMIT 1),
                'invalid', EXISTS (SELECT 1 FROM files WHERE invalid),
                'effective', setting, 'effective_file', sourcefile,
                'unit', COALESCE(unit, ''), 'boot', boot_val, 'source', source,
                'from_auto', COALESCE(sourcefile = pg_catalog.current_setting('data_directory') ||
                                      '/postgresql.auto.conf', false),
                'pending_restart', pending_restart
            ) FROM pg_catalog.pg_settings WHERE name = {_literal(name)}
        """)
        if (not isinstance(state, dict) or state.get("unit") != CONFIG_LIMITS[name][0]
                or state.get("invalid") is not False or type(state.get("pending_restart")) is not bool
                or type(state.get("from_auto")) is not bool or not isinstance(state.get("source"), str)):
            raise DependencyError("config_state_unavailable")
        for key in ("auto", "lower", "effective", "boot"):
            if key not in state:
                raise DependencyError("config_state_unavailable")
            value = state[key]
            if value is None and key in {"auto", "lower"}:
                continue
            if not isinstance(value, str):
                raise DependencyError("config_state_unavailable")
            _config_value(name, value, requested=False)
        if ("effective_file" not in state or "lower_file" not in state
                or (state["lower"] is None) != (state["lower_file"] is None)
                or any(state[key] is not None and not isinstance(state[key], str)
                       for key in ("lower_file", "effective_file"))):
            raise DependencyError("config_state_unavailable")
        return state

    def _prepare_config(self, parsed: dict) -> dict:
        name = parsed["parameter"]
        identity = {**self._target(), "parameter": name}
        before = self._config_state(identity, name)
        if not self._config_matches(name, before, self._desired_config(name, before["auto"], before)):
            raise DependencyError("config_state_unavailable")
        after = self._desired_config(name, parsed["value"], before)
        return {**parsed, "service": self.service.name, "identity": identity, "irreversible": False,
                "before": before, "after": after, "planned_backup": {"auto": before["auto"]},
                "rollback": {"sql": _alter_sql(name, before["auto"])},
                "dry_run": {"ok": True, "before": before["effective"], "after": after["effective"]}}

    @staticmethod
    def _desired_config(name: str, value: str | None, state: dict) -> dict:
        stored_value = value if value is not None else state["lower"]
        effective = state["boot"] if stored_value is None else _config_value(name, stored_value, requested=False)
        expected = {"auto": value, "effective": effective, "from_auto": value is not None,
                    "source": "default" if stored_value is None else "configuration file", "pending_restart": False}
        if value is None:
            expected["effective_file"] = state["lower_file"]
        return expected

    def _config_matches(self, name: str, state: dict, expected: dict) -> bool:
        keys = ("auto", "effective", "from_auto", "source", "pending_restart")
        if any(key not in expected or state[key] != expected[key] for key in keys):
            return False
        if expected["auto"] is not None:
            return True
        remaining = self._desired_config(name, None, state)
        return (all(state[key] == value for key, value in remaining.items())
                and state["effective_file"] == expected.get("effective_file", remaining["effective_file"]))

    def _config_change(self, identity: dict, prepared: dict, restoring: bool):
        parsed = classify(prepared["sql"])
        name = identity["parameter"]
        if parsed.get("parameter") != name:
            raise DependencyError("dependency_intent_invalid")
        before, after = prepared["before"], prepared["after"]
        current = self._config_state(identity, name)
        if restoring:
            if (not self._config_matches(name, current, after) or current["lower"] != before["lower"]
                    or current["lower_file"] != before.get("lower_file")):
                raise DependencyError("config_state_changed")
            if before["auto"] is not None:
                _config_value(name, before["auto"], requested=False)
            statement, expected = _alter_sql(name, before["auto"]), before
        else:
            if current != before or self._desired_config(name, parsed["value"], before) != after:
                raise DependencyError("config_state_changed")
            statement, expected = parsed["sql"], after

        def verify():
            self._target(identity)
            self._reload(identity)
            # Reload signals the postmaster asynchronously. Wait only by opening fresh read-only sessions.
            for _ in range(3):
                self._target(identity)
                state = self._config_state(identity, name)
                if self._config_matches(name, state, expected):
                    return {"state": state}
                time.sleep(0.05)
            raise DependencyError("config_outcome_unconfirmed")

        return statement, verify

    @staticmethod
    def _session_where(targets: list) -> str:
        if not isinstance(targets, list) or not 1 <= len(targets) <= 25:
            raise DependencyError("session_targets_invalid")
        pairs = []
        for target in targets:
            if not isinstance(target, list) or len(target) != 2:
                raise DependencyError("session_targets_invalid")
            pid, started = target
            if (type(pid) is not int or pid <= 0 or not isinstance(started, str)
                    or not re.fullmatch(r"[0-9-]{10} [0-9:.]{8,15}[+]00", started)):
                raise DependencyError("session_targets_invalid")
            pairs.append(f"({pid}, {_literal(started)})")
        return "backend_type = 'client backend' AND (pid, CAST(backend_start AS text)) IN (" + ", ".join(pairs) + ")"

    def _sessions(self, identity: dict, where: str) -> list:
        rows = self._json(identity, "SELECT COALESCE(pg_catalog.json_agg(pg_catalog.json_build_array(pid, started) "
                          "ORDER BY pid), '[]') FROM (SELECT pid, backend_start::text AS started "
                          f"FROM pg_catalog.pg_stat_activity WHERE {where} ORDER BY pid LIMIT 26) AS sessions")
        if not isinstance(rows, list):
            raise DependencyError("dependency_response_invalid")
        if rows:
            self._session_where(rows)
        return rows

    @staticmethod
    def _session_filters(match: dict) -> str:
        keys = {"usename", "datname", "application_name"}
        if not isinstance(match, dict) or not match or match.keys() - keys:
            raise DependencyError("session_filter_required")
        if any(not isinstance(value, str) or not IDENT.fullmatch(value) for value in match.values()):
            raise DependencyError("identifier_invalid")
        return " AND ".join(f"{key} = {_literal(value)}" for key, value in sorted(match.items()))

    def _prepare_sessions(self, step: dict) -> dict:
        match = step.get("match")
        where = "backend_type = 'client backend' AND pid <> pg_catalog.pg_backend_pid() AND "
        where += self._session_filters(match)
        identity = self._target()
        targets = self._sessions(identity, where)
        return {"type": "session_terminate", "service": self.service.name, "identity": identity, "match": match,
                "targets": targets, "irreversible": True, "planned_backup": None, "rollback": None,
                "dry_run": {"ok": True, "sessions": len(targets),
                            "note_ko": "세션 종료는 되돌릴 수 없습니다. 연결은 클라이언트가 다시 맺습니다."}}

    def _terminate(self, identity: dict, prepared: dict) -> dict:
        targets = prepared["targets"]
        if not targets:
            return _result("not_sent", error="session_targets_absent")
        where = self._session_where(targets)
        scoped = where + " AND " + self._session_filters(prepared["match"])
        if self._sessions(identity, scoped) != targets:
            return _result("not_sent", error="session_targets_changed")
        self._target(identity)
        evidence = {"send_attempted": True, "irreversible": True}
        try:
            # Termination is evaluated once per matched backend. Count successful signals separately.
            result = self._json(identity, f"""
                WITH signals AS MATERIALIZED (
                    SELECT pg_catalog.pg_terminate_backend(pid) AS signalled
                    FROM pg_catalog.pg_stat_activity WHERE {scoped}
                )
                SELECT pg_catalog.json_build_object('matched', count(*),
                    'signalled', count(*) FILTER (WHERE signalled)) FROM signals
            """, write=True)
            evidence["sent"] = True
            if (not isinstance(result, dict) or type(result.get("matched")) is not int
                    or type(result.get("signalled")) is not int
                    or not 0 <= result["signalled"] <= result["matched"] <= len(targets)):
                raise DependencyError("dependency_response_invalid")
            evidence.update(result)
            self._target(identity)
            evidence["remaining"] = len(self._sessions(identity, where))
            if result["signalled"] == result["matched"] == len(targets) and not evidence["remaining"]:
                return _result("applied", evidence=evidence)
            return _result("unknown", error="session_outcome_unconfirmed", evidence=evidence)
        except (DependencyError, KeyError, TypeError, ValueError) as exc:
            return _result("unknown", error=getattr(exc, "code", "dependency_response_invalid"), evidence=evidence)

    def _hba_path(self, identity: dict) -> str:
        path = self._sql(identity, "SHOW hba_file").strip()
        if not HBA_PATH.fullmatch(path) or any(part in {".", "..", ""} for part in path[1:].split("/")):
            raise DependencyError("hba_file_unexpected")
        return path

    def _hba_hash(self, identity: dict, path: str, *, mode="hash", **kwargs) -> str:
        result = self._exec(identity, self._hba_argv(mode, path, **kwargs)).strip()
        if not HASH.fullmatch(result):
            raise DependencyError("hba_hash_unavailable")
        return result

    @staticmethod
    def _hba_argv(mode: str, path: str, expected="", desired="", backup="", action="", line="", position=0):
        return ["sh", "-c", _HBA_SCRIPT, "liveprobe-hba", mode, path, expected, desired, backup, action, line,
                str(position)]

    def _hba_line(self, rule):
        from . import dependency_hba as H
        try:
            return H.rule_line(rule, client_cidr=self.service.client_cidr or "")
        except H.HbaRuleError as exc:
            raise DependencyError(exc.code) from None

    def _hba_program(self, identity: dict, prepared: dict, mode: str, *, expected: str = "", desired: str = "",
                     claim: dict | None = None, before_send=None) -> tuple[str, str]:
        """Run the guarded in-Pod program once; ('OK'|'NO'|'RB'|'UN', detail)."""
        from . import dependency_hba as H
        self._hba_line(prepared["rule"])
        claim = claim or {"deadline": 0, "token": 1}  # probe and plan write nothing and ignore both
        try:
            argv = H.argv(mode, rule=prepared["rule"], client_cidr=self.service.client_cidr or "",
                          uid_env=self.service.pod_uid_env or "", uid=identity["uid"],
                          sysid=identity["system_identifier"], deadline=claim["deadline"], token=claim["token"],
                          db_user=self.service.db_user, path=identity["path"], expected=expected, desired=desired,
                          backup=prepared.get("planned_backup") or "", pod_ip=identity["pod_ip"])
        except (H.HbaRuleError, ValueError):
            raise DependencyError("dependency_intent_invalid") from None
        return H.parse(self._exec(identity, argv, timeout=GUARDED_HBA_EXEC_TIMEOUT, before_send=before_send))

    def _prepare_hba(self, step: dict) -> dict:
        if step.get("action") != "add":
            raise DependencyError("hba_remove_unsupported")
        if not self.service.pod_uid_env or not self.service.client_cidr:
            raise DependencyError("hba_target_unregistered")
        line, _, _ = self._hba_line(step.get("rule"))
        pod_identity = self._target()
        if not pod_identity.get("pod_ip"):
            raise DependencyError("dependency_pod_unavailable")
        sysid = self._sql(pod_identity, "SELECT system_identifier FROM pg_catalog.pg_control_system()").strip()
        if not re.fullmatch(r"[0-9]{1,20}", sysid):
            raise DependencyError("dependency_response_invalid")
        path = self._hba_path(pod_identity)
        before = self._hba_hash(pod_identity, path)
        identity = {**pod_identity, "path": path, "sha256": before, "system_identifier": sysid}
        rule = {key: step["rule"][key] for key in ("type", "database", "user", "address", "method")}
        draft = {"rule": rule, "planned_backup": f"{path}.liveprobe-{before[:12]}"}
        if self._hba_program(identity, draft, "probe") != ("OK", "NOENTRY"):
            # Only an addition whose effect can be observed: the role must be refused before authentication now.
            raise DependencyError("hba_baseline_not_rejected")
        status, after = self._hba_program(identity, draft, "plan", expected=before)
        if status != "OK" or not HASH.fullmatch(after):
            raise DependencyError("hba_file_changed")
        return {"type": "hba_rule", "service": self.service.name, "identity": identity, "action": "add",
                "rule": rule, "position": 1, "after_sha256": after, "irreversible": False,
                "planned_backup": draft["planned_backup"], "rollback": {"content_sha256": before},
                "dry_run": {"ok": True, "diff": [{"op": "add", "line": line, "line_number": 1}],
                            "before_sha256": before, "after_sha256": after, "baseline": "NOENTRY"}}

    def _hba_run(self, prepared: dict, *, restoring: bool) -> dict:
        """Apply or restore through the guarded program. Without a live claim (deadline and fencing token) nothing
        is sent."""
        try:
            identity = self._identity(prepared)
            claim = prepared.get("_claim") or {}
            if type(claim.get("deadline")) is not int or type(claim.get("token")) is not int or claim["token"] < 1:
                return _result("not_sent", error="dependency_claim_missing")
            native_transport = isinstance(self.transport, KubeExec)
            deadline = self.transport.evaluation_deadline if native_transport else None
            if deadline is not None:
                # The in-Pod program accepts whole epoch seconds. Never round the cutoff up.
                claim = {**claim, "deadline": min(claim["deadline"], int(deadline))}
            before, after = identity["sha256"], prepared["after_sha256"]
            if prepared.get("action") != "add" or not HASH.fullmatch(before) or not HASH.fullmatch(after):
                return _result("not_sent", error="dependency_intent_invalid")
            if prepared.get("planned_backup") != f"{identity['path']}.liveprobe-{before[:12]}":
                return _result("not_sent", error="dependency_intent_invalid")
            self._target(identity)
            # The named Pod lookup can wait on the API. Refresh plan controls after it returns.
            if before_send := prepared.get("_before_send"):
                before_send()
        except DependencyError as exc:
            return _result("not_sent", error=exc.code)
        except (KeyError, TypeError, ValueError):
            return _result("not_sent", error="dependency_intent_invalid")
        expected, desired = (after, before) if restoring else (before, after)
        try:
            status, detail = self._hba_program(identity, prepared, "restore" if restoring else "apply",
                                               expected=expected, desired=desired, claim=claim,
                                               before_send=before_send if native_transport else None)
        except _ExecNotSent as exc:
            return _result("not_sent", error=exc.code)
        except DependencyError as exc:
            return _result("unknown", error=exc.code, evidence={"send_attempted": True})
        if status == "OK":
            return _result("applied", evidence={"attested": "NOENTRY" if restoring else "AUTH", "sha256": desired})
        if status in ("NO", "RB"):  # nothing written, or written then restored with the old behaviour confirmed
            return _result("not_sent", error=detail, evidence={"restored": status == "RB"})
        return _result("unknown", error=detail, evidence={"send_attempted": True})


def public(prepared: dict) -> dict:
    """Remove legacy private fields. New preparations carry only structured data and file hashes."""
    return {key: value for key, value in prepared.items() if not key.startswith("_")}


EXEC_CONNECT_TIMEOUT = 5.0
EXEC_TIMEOUT = 20.0
# Allow time for exec setup, reload waits, probes, and exit status delivery.
GUARDED_HBA_EXEC_TIMEOUT = KILL_AFTER_S + 15.0
EXEC_OUTPUT_LIMIT = 200_000
_DNS_SLOTS = threading.BoundedSemaphore(2)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _exec_addresses(host, port, deadline):
    try:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except socket.gaierror:
        pass
    # In-cluster configuration normally supplies a numeric service IP. Bound the caller's wait for DNS too.
    if not _DNS_SLOTS.acquire(timeout=_remaining(deadline)):
        raise TimeoutError
    result = queue.Queue(maxsize=1)

    def resolve():
        try:
            result.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except OSError as exc:
            result.put(exc)
        finally:
            _DNS_SLOTS.release()

    worker = threading.Thread(target=resolve, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise
    try:
        addresses = result.get(timeout=_remaining(deadline))
    except queue.Empty:
        raise TimeoutError from None
    if isinstance(addresses, OSError):
        raise addresses
    return addresses


def _exec_tls_socket(host, port, configuration, deadline):
    context = ssl.create_default_context(cafile=configuration.ssl_ca_cert)
    for family, socktype, proto, _, address in _exec_addresses(host, port, deadline):
        with socket.socket(family, socktype, proto) as sock:
            try:
                sock.settimeout(_remaining(deadline))
                sock.connect(address)
            except TimeoutError:
                raise
            except OSError:
                continue
            sock.settimeout(_remaining(deadline))
            return context.wrap_socket(sock, server_hostname=configuration.tls_server_name or host)
    raise OSError("Kubernetes service address unavailable")


class _ExecSocket:
    """Refresh the socket timeout for every handshake or frame I/O against an absolute deadline."""

    def __init__(self, sock, deadline, before_send=None):
        self.sock = sock
        self.deadline = deadline
        self.before_send = before_send
        self.received = 0

    def __getattr__(self, name):
        return getattr(self.sock, name)

    def recv(self, size):
        self.sock.settimeout(_remaining(self.deadline))
        # Bound incomplete and fragmented frames before websocket-client buffers them.
        budget = 1_000_000 - self.received
        data = self.sock.recv(min(size, budget + 1))
        self.received += len(data)
        if len(data) > budget:
            raise DependencyError("exec_output_limit")
        return data

    def send(self, data):
        self.sock.settimeout(_remaining(self.deadline))
        if self.before_send is not None:
            self.before_send()
            self.before_send = None
        return self.sock.send(data)


def _exec_returncode(payload: bytes | None) -> int:
    if payload is None:
        raise DependencyError("exec_exit_status_missing")
    status = json.loads(payload)
    if status["status"] == "Success":
        return 0
    if status["status"] == "Failure" and status.get("reason") == "NonZeroExitCode":
        for cause in status["details"]["causes"]:
            code = cause.get("message")
            if cause.get("reason") == "ExitCode" and isinstance(code, str) and re.fullmatch(r"[1-9][0-9]{0,2}", code):
                return int(code)
    raise DependencyError("exec_exit_status_unconfirmed")


class KubeExec:
    """Named Pod GET and exec using a separate identity, with bounded output and explicit exit status."""

    def __init__(self, api):
        self.api = api
        self.evaluation_deadline = None
        self._client_lock = threading.Lock()

    @classmethod
    def from_token_file(cls, path: str, ca_file: str = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"):
        from kubernetes import client
        from .operator_kube import bound_api_client
        return cls(client.CoreV1Api(bound_api_client(path, ca_file)))

    def pods(self, namespace, name, *, deadline=None):
        if deadline is None:
            self._client_lock.acquire()
        elif not self._client_lock.acquire(timeout=_remaining(deadline)):
            raise TimeoutError
        try:
            timeout = (3, 5) if deadline is None else min(8, _remaining(deadline))
            pod = self.api.read_namespaced_pod(name, namespace, _request_timeout=timeout)
        finally:
            self._client_lock.release()
        return {"name": pod.metadata.name, "uid": pod.metadata.uid, "labels": pod.metadata.labels,
                "deleting": pod.metadata.deletion_timestamp is not None, "phase": pod.status.phase,
                "pod_ip": getattr(pod.status, "pod_ip", None),
                "ready": any(c.type == "Ready" and c.status == "True"
                             for c in (getattr(pod.status, "conditions", None) or []))}

    def _exec_request(self, namespace, pod, container, argv, deadline):
        from kubernetes.stream.ws_client import get_websocket_url

        def capture(_method, url, *, query_params, headers, **_kwargs):
            return get_websocket_url(url, query_params), headers["authorization"]

        # Keep generated URL and token refresh behavior. Release the client lock before socket I/O.
        client = self.api.api_client
        if not self._client_lock.acquire(timeout=_remaining(deadline)):
            raise TimeoutError
        try:
            request = client.request
            client.request = capture
            try:
                return self.api.connect_get_namespaced_pod_exec(
                    pod, namespace, container=container, command=argv, stderr=True,
                    stdin=False, stdout=True, tty=False, _preload_content=False,
                )
            finally:
                client.request = request
        finally:
            self._client_lock.release()

    def run(self, namespace, pod, container, argv, *, timeout: float | None = None, before_send=None):
        from kubernetes.stream.ws_client import (
            CLOSE_CHANNEL, ERROR_CHANNEL, STDERR_CHANNEL, STDOUT_CHANNEL, V4_CHANNEL_PROTOCOL, V5_CHANNEL_PROTOCOL,
        )
        from websocket import ABNF, WebSocket, WebSocketTimeoutException, enableTrace

        end = time.monotonic() + (EXEC_TIMEOUT if timeout is None else timeout)
        connect_end = min(end, time.monotonic() + EXEC_CONNECT_TIMEOUT)
        enableTrace(False)
        ws = WebSocket()
        sock = None
        phase_error = "exec_connect_unconfirmed"

        def guard():
            try:
                before_send()
            except DependencyError as exc:
                raise _ExecNotSent(exc.code) from None
            except Exception:
                raise _ExecNotSent("write_controls_unavailable") from None
            if self.evaluation_deadline is not None and time.time() >= self.evaluation_deadline:
                raise _ExecNotSent("skipped_after_deadline")

        try:
            url, authorization = self._exec_request(namespace, pod, container, argv, connect_end)
            target = urlsplit(url)
            configuration = self.api.api_client.configuration
            if target.scheme != "wss" or not target.hostname or not configuration.verify_ssl:
                raise DependencyError(phase_error)
            sock = _ExecSocket(_exec_tls_socket(target.hostname, target.port or 443, configuration, connect_end),
                               connect_end, guard if before_send is not None else None)
            ws.connect(url, socket=sock, header={"Authorization": authorization}, redirect_limit=0,
                       subprotocols=[V5_CHANNEL_PROTOCOL, V4_CHANNEL_PROTOCOL])
            sock.deadline = end
            phase_error = "exec_exit_status_unconfirmed"
            output = bytearray()
            status = None
            received = 0
            while True:
                opcode, frame = ws.recv_data_frame()
                if opcode == ABNF.OPCODE_CLOSE:
                    break
                if not frame.data:
                    raise DependencyError(phase_error)
                channel, payload = frame.data[0], frame.data[1:]
                received += len(payload)
                if received > EXEC_OUTPUT_LIMIT:
                    raise DependencyError("exec_output_limit")
                if channel == STDOUT_CHANNEL:
                    output.extend(payload)
                elif channel == ERROR_CHANNEL and status is None:
                    status = payload
                elif channel not in (STDERR_CHANNEL, CLOSE_CHANNEL):
                    raise DependencyError(phase_error)
            return _exec_returncode(status), output.decode("utf-8", errors="strict")
        except (TimeoutError, WebSocketTimeoutException):
            raise DependencyError("exec_timed_out") from None
        except DependencyError:
            raise
        except Exception:
            raise DependencyError(phase_error) from None
        finally:
            if sock is not None:
                sock.close()
