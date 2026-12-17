"""Guarded `pg_hba.conf` rule additions for a registered PostgreSQL service (design v3, 2026-11-30).

One fixed program runs inside the database Pod per change, under an in-Pod lock and a hard kill timer. It only
receives validated arguments (argv, no shell interpolation of values). In one run it:

1. checks the Pod UID from the Downward API, the cluster's `system_identifier` and the Pod IP;
2. refuses when any configuration file changed after the last reload (`pg_conf_load_time()`), so a reload cannot
   carry other pending changes;
3. refuses after the claim deadline, and when a newer fencing token already wrote;
4. probes the exact database, role and a source inside the registered client CIDR (its own Pod IP) without any
   credential, and requires `NOENTRY` before;
5. swaps the file by content hash, keeping owner, group and mode, with a hard-linked backup;
6. reloads over the local socket and polls the probe until it reports `AUTH`; otherwise restores and reloads again.

The rule is always prepended, so it is the first match for every source in the client CIDR: the self-probe takes the
same rule path as the application. Output is one line: `OK <what>`, `NO <code>` (nothing written), `RB <code>`
(written, restored and the old behaviour confirmed) or `UN <code>` (outcome unknown).
"""
from __future__ import annotations

import ipaddress
import re

KEYWORDS = frozenset({"all", "sameuser", "samerole", "samegroup", "replication", "postgres"})
LITERAL = re.compile(r"[a-z_][a-z0-9_]{0,62}")
ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
HASH = re.compile(r"[a-f0-9]{64}")
KILL_AFTER_S = 18  # In-Pod kill limit used to size the guarded exec transport deadline.

GUARD_SCRIPT = r"""
set -eu
mode=$1 uid_env=$2 want_uid=$3 want_sysid=$4 deadline=$5 token=$6 dbuser=$7 path=$8 expected=$9
shift 9
desired=$1 backup=$2 line=$3 db=$4 role=$5 podip=$6
PATH=/usr/local/bin:/usr/bin:/bin
umask 077
say() { printf '%s\n' "$*"; }
local_sql() {
    env -i PATH="$PATH" PGOPTIONS='-c statement_timeout=5000 -c default_transaction_read_only=on' \
        PGCONNECT_TIMEOUT=5 PGPASSFILE=/dev/null PGSERVICEFILE=/dev/null PGSYSCONFDIR=/nonexistent \
        psql -X -w -q -A -t -v ON_ERROR_STOP=1 -h /var/run/postgresql -p 5432 -U "$dbuser" \
        -d 'dbname=postgres passfile=/dev/null require_auth=none' -c "$1"
}
reload_sql() {
    env -i PATH="$PATH" PGCONNECT_TIMEOUT=5 PGPASSFILE=/dev/null PGSERVICEFILE=/dev/null PGSYSCONFDIR=/nonexistent \
        psql -X -w -q -A -t -v ON_ERROR_STOP=1 -h /var/run/postgresql -p 5432 -U "$dbuser" \
        -d 'dbname=postgres passfile=/dev/null require_auth=none' -c 'SELECT pg_catalog.pg_reload_conf()'
}
probe() {
    if out=$(env -i PATH="$PATH" PGPASSFILE=/dev/null PGSERVICEFILE=/dev/null PGSYSCONFDIR=/nonexistent \
            psql -X -w -q -d "host=$podip port=5432 dbname=$db user=$role sslmode=disable gssencmode=disable require_auth=none passfile=/dev/null sslcert=/dev/null sslkey=/dev/null connect_timeout=5" \
            -c 'SELECT 1' 2>&1 >/dev/null); then
        echo OTHER; return 0
    fi
    case "$out" in
        *'no pg_hba.conf entry'*) echo NOENTRY ;;
        *'authentication method requirement "none" failed'*) echo AUTH ;;
        *) echo OTHER ;;
    esac
}
await() {  # poll the probe until it reports $1 (a reload is handled asynchronously by the postmaster)
    i=0
    while [ "$i" -lt 8 ]; do
        [ "$(probe)" = "$1" ] && return 0
        i=$((i + 1)); sleep 1
    done
    return 1
}
digest() { sha256sum < "$1" | cut -d ' ' -f 1; }
identity() {
    [ "$(printenv "$uid_env" 2>/dev/null || true)" = "$want_uid" ] || { say "NO pod_uid_changed"; exit 0; }
    sysid=$(local_sql 'SELECT system_identifier FROM pg_catalog.pg_control_system()') || { say "NO identity_unavailable"; exit 0; }
    [ "$sysid" = "$want_sysid" ] || { say "NO cluster_changed"; exit 0; }
    hostname -i 2>/dev/null | tr ' ' '\n' | grep -Fqx "$podip" || { say "NO pod_ip_changed"; exit 0; }
}
in_time() { [ "$(date +%s)" -lt "$deadline" ]; }
config_files() {  # the four main inputs; a target that includes other files or lists is not supported
    local_sql "SELECT setting FROM pg_catalog.pg_settings WHERE name IN ('config_file', 'hba_file', 'ident_file')
               UNION SELECT pg_catalog.current_setting('data_directory') || '/postgresql.auto.conf'" > "$work/files" || return 1
    [ "$(wc -l < "$work/files")" -eq 4 ] || return 1
    while IFS= read -r f; do
        [ -f "$f" ] && [ ! -L "$f" ] || return 1
        # include / include_if_exists / include_dir in any of them
        sed 's/#.*//' "$f" | grep -Eqi '(^|[[:space:]])include(_if_exists|_dir)?([[:space:]=]|$)' && return 1
    done < "$work/files"
    # @file lists in HBA and ident rules (only there: '@' is ordinary text in postgresql.conf values)
    for setting in hba_file ident_file; do
        f=$(local_sql "SHOW $setting") || return 1
        sed 's/#.*//' "$f" | grep -Eq '(^|[[:space:],])@' && return 1
    done
    return 0
}
pending() {  # every input must be strictly older than the last reload second; $1: a file and hash we just wrote
    load=$(local_sql 'SELECT floor(extract(epoch FROM pg_catalog.pg_conf_load_time()))::bigint') || return 1
    config_files || return 1
    while IFS= read -r f; do
        if [ "$f" = "$path" ] && [ -n "${1:-}" ] && [ "$(digest "$path")" = "$1" ]; then continue; fi
        m=$(stat -c %Y "$f") || return 1
        [ "$m" -lt "$load" ] || return 1
    done < "$work/files"
    return 0
}
fence() {  # a write with an older token than one that already wrote is refused
    data=$(local_sql 'SHOW data_directory') || return 1
    f="$data/.liveprobe-fence"
    if [ -e "$f" ]; then
        [ -f "$f" ] && [ ! -L "$f" ] || return 1
        last=$(cat "$f")
        case "$last" in ''|*[!0-9]*) return 1 ;; esac
        [ "$token" -ge "$last" ] || return 1
    fi
    printf '%s\n' "$token" > "$work/fence"
    mv -f "$work/fence" "$f"
}
publish() {  # $1: staged file -> live path, keeping the live file's owner, group and mode
    chown "$(stat -c %u:%g "$path")" "$1"
    chmod "$(stat -c %a "$path")" "$1"
    mv -f "$1" "$path"
}

[ -f "$path" ] && [ ! -L "$path" ] || { say "NO hba_file_unexpected"; exit 0; }
case "$mode" in
    probe) say "OK $(probe)"; exit 0 ;;
    plan)
        [ "$(digest "$path")" = "$expected" ] || { say "NO hba_file_changed"; exit 0; }
        say "OK $( { printf '%s\n' "$line"; cat "$path"; } | sha256sum | cut -d ' ' -f 1)"
        exit 0 ;;
    apply|restore) ;;
    *) say "NO mode_invalid"; exit 0 ;;
esac

# A lock the kernel releases when the program dies (even by SIGKILL), so a killed run never blocks recovery.
lockf="$path.liveprobe-lock"
[ ! -L "$lockf" ] || { say "NO hba_lock_unexpected"; exit 0; }
exec 9>>"$lockf"
[ -f "$lockf" ] && [ ! -L "$lockf" ] || { say "NO hba_lock_unexpected"; exit 0; }
flock -n 9 || { say "NO hba_locked"; exit 0; }
work=$(mktemp -d "$path.liveprobe-work.XXXXXX")
trap 'rm -rf "$work"' EXIT
trap 'exit 1' HUP INT TERM

identity
in_time || { say "NO claim_expired"; exit 0; }
# A restore may start over our own unloaded bytes (a run killed between swap and reload).
if [ "$mode" = restore ]; then pending "$expected"; else pending; fi || { say "NO config_change_pending"; exit 0; }
fence || { say "NO fence_stale"; exit 0; }
[ "$(digest "$path")" = "$expected" ] || { say "NO hba_file_changed"; exit 0; }

stage="$work/stage"
if [ "$mode" = apply ]; then
    [ "$(probe)" = NOENTRY ] || { say "NO baseline_not_rejected"; exit 0; }
    { printf '%s\n' "$line"; cat "$path"; } > "$stage"
    [ "$(digest "$stage")" = "$desired" ] || { say "NO render_mismatch"; exit 0; }
    if [ ! -e "$backup" ]; then
        cat "$path" > "$work/copy"
        [ "$(digest "$work/copy")" = "$expected" ] || { say "NO backup_mismatch"; exit 0; }
        ln "$work/copy" "$backup"
    fi
    [ -f "$backup" ] && [ ! -L "$backup" ] && [ "$(digest "$backup")" = "$expected" ] || { say "NO backup_mismatch"; exit 0; }
    want=AUTH; undo=NOENTRY
else
    [ -f "$backup" ] && [ ! -L "$backup" ] && [ "$(digest "$backup")" = "$desired" ] || { say "NO backup_mismatch"; exit 0; }
    cat "$backup" > "$stage"
    want=NOENTRY; undo=AUTH
fi

identity
in_time || { say "NO claim_expired"; exit 0; }
[ "$(digest "$path")" = "$expected" ] || { say "NO hba_file_changed"; exit 0; }
cp -p "$path" "$work/previous"
publish "$stage"
if ! in_time; then  # the file changed but nothing loaded it yet: put the bytes back, no reload
    publish "$work/previous"
    say "RB claim_expired"; exit 0
fi
sleep 1  # the reload second must be later than the swap second (see pending())
in_time || { publish "$work/previous"; say "RB claim_expired"; exit 0; }
# Right before the reload: nothing else may have changed while we waited; only our just-published bytes are new.
if ! pending "$desired"; then publish "$work/previous"; say "RB config_change_pending"; exit 0; fi
if [ "$(reload_sql)" != t ]; then
    # A restore keeps the restored bytes (the safe direction); an apply puts the original bytes back.
    [ "$mode" = restore ] || publish "$work/previous"
    say "UN reload_unconfirmed"; exit 0
fi
if await "$want"; then
    [ "$(printenv "$uid_env" 2>/dev/null || true)" = "$want_uid" ] || { say "UN pod_uid_changed_after_write"; exit 0; }
    [ "$(local_sql 'SELECT system_identifier FROM pg_catalog.pg_control_system()' || true)" = "$want_sysid" ] || { say "UN cluster_changed_after_write"; exit 0; }
    say "OK $mode"; exit 0
fi
if [ "$mode" = restore ]; then say "UN restore_unverified"; exit 0; fi  # never re-publish the rule being removed
publish "$work/previous"
sleep 1
if [ "$(reload_sql)" = t ] && await "$undo"; then
    say "RB not_active_after_reload"; exit 0
fi
say "UN restore_unverified"
"""


class HbaRuleError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def is_rule_identifier(value: object) -> bool:
    return isinstance(value, str) and bool(LITERAL.fullmatch(value)) and value not in KEYWORDS


def rule_line(rule: dict, *, client_cidr: str) -> tuple[str, str, str]:
    """`host "<db>" "<role>" <client CIDR> scram-sha-256` for one literal database and one literal role."""
    if not isinstance(rule, dict) or rule.get("type") != "host" or rule.get("method") != "scram-sha-256":
        raise HbaRuleError("hba_rule_unsupported")
    names = []
    for key in ("database", "user"):
        value = rule.get(key)
        if not is_rule_identifier(value):
            raise HbaRuleError("hba_rule_unsupported")
        names.append(value)
    try:
        address = ipaddress.IPv4Network(rule.get("address"), strict=True)
        registered = ipaddress.IPv4Network(client_cidr, strict=True)
    except (TypeError, ValueError):
        raise HbaRuleError("hba_rule_unsupported") from None
    if address != registered:  # the registered client network, so the self-probe shares the application's path
        raise HbaRuleError("hba_address_not_client_network")
    db, role = names
    return f'host "{db}" "{role}" {address} scram-sha-256', db, role


def argv(mode: str, *, rule: dict, client_cidr: str, uid_env: str, uid: str, sysid: str, deadline: int, token: int,
         db_user: str, path: str, expected: str, desired: str = "", backup: str = "", pod_ip: str = "") -> list[str]:
    """The fixed program's argv. The HBA line and the probe's database and role come from one validated rule, so
    the bytes written and the behaviour attested cannot diverge."""
    line, db, role = rule_line(rule, client_cidr=client_cidr)
    if (mode not in {"probe", "plan", "apply", "restore"} or not ENV_NAME.fullmatch(uid_env)
            or not re.fullmatch(r"[a-f0-9-]{36}", uid) or not re.fullmatch(r"[0-9]{1,20}", sysid)
            or not LITERAL.fullmatch(db_user) or type(deadline) is not int or type(token) is not int or token < 1):
        raise HbaRuleError("dependency_intent_invalid")
    if expected and not HASH.fullmatch(expected) or desired and not HASH.fullmatch(desired):
        raise HbaRuleError("dependency_intent_invalid")
    ipaddress.IPv4Address(pod_ip)
    return ["timeout", "-s", "KILL", str(KILL_AFTER_S), "sh", "-c", GUARD_SCRIPT, "liveprobe-hba", mode, uid_env, uid,
            sysid, str(deadline), str(token), db_user, path, expected, desired, backup, line, db, role, pod_ip]


def parse(output: str) -> tuple[str, str]:
    """('OK'|'NO'|'RB'|'UN', detail) from the program's single status line."""
    lines = [line for line in (output or "").splitlines() if line.strip()]
    if len(lines) != 1:
        return "UN", "hba_output_invalid"
    status, _, detail = lines[0].partition(" ")
    if status not in {"OK", "NO", "RB", "UN"} or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", detail):
        return "UN", "hba_output_invalid"
    return status, detail
