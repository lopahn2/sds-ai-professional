"""Contract 1 tests against local fakes with the dormant write code enabled explicitly."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import pytest

from app import dependency_exec
from app.config import DependencyService
from app.dependency_exec import DependencyError, PostgresExecutor, public


class SimulatedProcessStop(BaseException):
    pass


class Postgres:
    def __init__(self):
        self.calls = []
        self.uid = "original-pod"
        self.auto = None
        self.lower = None
        self.lower_file = "/db/postgresql.conf"
        self.effective_file = None
        self.boot = "4096"
        self.effective = self.boot
        self.unit = "kB"
        self.source = "default"
        self.from_auto = False
        self.pending = False
        self.write_failure = None
        self.reload = "t"
        self.reload_changes_effective = True
        self.after_config_reload = None

    def pods(self, namespace, name):
        return {"name": name, "uid": self.uid, "phase": "Running"}

    def run(self, namespace, pod, container, argv):
        sql = argv[-1]
        self.calls.append(sql)
        if sql.startswith("ALTER SYSTEM"):
            match = re.fullmatch(r"ALTER SYSTEM SET \w+ = '(.*)'", sql)
            self.auto = match[1] if match else None
            if self.write_failure == "disconnect":
                raise ConnectionError
            if self.write_failure == "stop":
                raise SimulatedProcessStop
            return 0, ""
        if "pg_catalog.pg_reload_conf()" in sql:
            if self.reload_changes_effective:
                stored = self.auto if self.auto is not None else self.lower
                self.effective = self.boot if stored is None else stored
                if self.unit == "kB" and self.effective.endswith("MB"):
                    self.effective = str(int(self.effective[:-2]) * 1024)
                self.source = "default" if stored is None else "configuration file"
                self.from_auto = self.auto is not None
                self.effective_file = ("/db/postgresql.auto.conf" if self.from_auto else
                                       self.lower_file if self.lower is not None else None)
            if self.after_config_reload:
                self.after_config_reload()
            return 0, self.reload
        if "pg_catalog.pg_file_settings" in sql:
            return 0, json.dumps({
                "auto": self.auto, "lower": self.lower, "effective": self.effective, "unit": self.unit,
                "boot": self.boot, "source": self.source, "from_auto": self.from_auto,
                "lower_file": self.lower_file if self.lower is not None else None,
                "effective_file": self.effective_file,
                "pending_restart": self.pending, "invalid": False,
            })
        pytest.fail("Unexpected command")

    def writes(self):
        return [call for call in self.calls if call.startswith("ALTER SYSTEM") or "pg_catalog.pg_reload_conf()" in call]


def executor(transport):
    service = DependencyService(name="db", namespace="test-data", pod_name="db-0")
    return PostgresExecutor(service, transport, transport.pods)


@pytest.fixture(autouse=True)
def allow_dormant_paths_in_test_only(monkeypatch):
    monkeypatch.setattr(dependency_exec, "WRITES_ENABLED", True)


def config_step(sql="ALTER SYSTEM SET work_mem = '8MB'"):
    return {"type": "sql_config", "sql": sql}


@pytest.mark.parametrize("sql,code", [
    ("ALTER SYSTEM SET archive_command = 'synthetic'", "config_parameter_forbidden"),
    ("ALTER SYSTEM RESET archive_command", "config_parameter_forbidden"),
    ("ALTER SYSTEM RESET shared_preload_libraries", "config_parameter_forbidden"),
    ("ALTER SYSTEM RESET shared_buffers", "config_parameter_forbidden"),
    ("ALTER SYSTEM SET work_mem = '2GB'", "config_value_invalid"),
    ("ALTER SYSTEM SET work_mem = '2kB'", "config_value_invalid"),
])
def test_dangerous_or_out_of_range_gucs_are_refused_before_any_query(sql, code):
    pg = Postgres()
    with pytest.raises(DependencyError, match=code):
        executor(pg).prepare(config_step(sql))
    assert pg.calls == []


def test_work_mem_set_keeps_literal_and_verifies_native_value_before_reset_rollback():
    pg = Postgres()
    pg.lower, pg.effective, pg.source = "4MB", "4096", "configuration file"
    pg.effective_file = pg.lower_file
    ex = executor(pg)
    plan = ex.prepare(config_step())
    assert pg.writes() == [] and plan["planned_backup"] == {"auto": None}
    assert plan["identity"]["parameter"] == "work_mem"
    assert ex.execute(plan)["outcome"] == "applied"
    assert pg.writes()[0] == "ALTER SYSTEM SET work_mem = '8MB'"
    assert (pg.auto, pg.effective, pg.from_auto) == ("8MB", "8192", True)
    assert ex.rollback(plan)["outcome"] == "applied"
    assert (pg.auto, pg.effective, pg.source, pg.from_auto) == (None, "4096", "configuration file", False)
    assert pg.writes()[-2] == "ALTER SYSTEM RESET work_mem"


@pytest.mark.parametrize("prior", ["", "%t,  [%p] "])
def test_config_rollback_preserves_explicit_empty_and_whitespace_values(prior):
    pg = Postgres()
    pg.unit, pg.boot = "", "%m "
    pg.auto, pg.effective, pg.source, pg.from_auto = prior, prior, "configuration file", True
    pg.effective_file = "/db/postgresql.auto.conf"
    ex = executor(pg)
    plan = ex.prepare(config_step("Alter System Set log_line_prefix To '%m  [%p], '"))
    assert ex.execute(plan)["outcome"] == "applied"
    assert pg.writes()[0] == "ALTER SYSTEM SET log_line_prefix = '%m  [%p], '"
    assert ex.rollback(plan)["outcome"] == "applied"
    assert (pg.auto, pg.effective) == (prior, prior)
    assert pg.writes()[-2] == f"ALTER SYSTEM SET log_line_prefix = '{prior}'"


def test_reset_observation_checks_absent_entry_and_remaining_effective_source():
    pg = Postgres()
    pg.auto, pg.effective, pg.source, pg.from_auto, pg.lower = "8MB", "8192", "configuration file", True, "6MB"
    pg.effective_file = "/db/postgresql.auto.conf"
    ex = executor(pg)
    plan = ex.prepare(config_step("ALTER SYSTEM RESET work_mem"))
    assert ex.execute(plan)["outcome"] == "applied"
    assert ex.observe(plan)["outcome"] == "applied"
    pg.lower = "16MB"    # Files changed since the effective value was loaded.
    assert (pg.auto, pg.effective) == (None, "6144")
    assert ex.observe(plan)["outcome"] == "unknown"
    pg.lower = "6MB"
    original_file = pg.lower_file
    pg.lower_file = "/db/override.conf"
    assert ex.observe(plan)["outcome"] == "unknown"
    pg.effective_file = pg.lower_file
    assert ex.observe(plan)["outcome"] == "unknown"
    pg.lower_file = pg.effective_file = original_file
    assert ex.observe(plan)["outcome"] == "applied"
    pg.effective = "8192"
    assert ex.observe(plan)["outcome"] == "unknown"


def test_config_stored_without_verified_reload_stays_unknown_and_is_never_retried():
    pg = Postgres()
    pg.reload_changes_effective = False
    ex = executor(pg)
    plan = ex.prepare(config_step())
    assert ex.execute(plan)["outcome"] == "unknown"
    result = ex.observe(plan)
    assert result["outcome"] == "unknown"
    assert (result["evidence"]["state"]["auto"], result["evidence"]["state"]["effective"]) == ("8MB", "4096")
    assert pg.writes() == ["ALTER SYSTEM SET work_mem = '8MB'", "SELECT pg_catalog.pg_reload_conf()"]


@pytest.mark.parametrize("fault", ["disconnect", "stop"])
def test_config_response_loss_or_process_stop_after_first_write_has_no_resend(fault):
    pg = Postgres()
    pg.write_failure = fault
    ex = executor(pg)
    plan = ex.prepare(config_step())
    if fault == "stop":
        with pytest.raises(SimulatedProcessStop):
            ex.execute(plan)
    else:
        assert ex.execute(plan)["outcome"] == "unknown"
    assert ex.observe(plan)["outcome"] == "unknown"
    assert pg.writes() == ["ALTER SYSTEM SET work_mem = '8MB'"]


def test_config_rollback_refuses_when_another_actor_changed_the_setting():
    pg = Postgres()
    ex = executor(pg)
    plan = ex.prepare(config_step())
    assert ex.execute(plan)["outcome"] == "applied"
    pg.auto = "6MB"
    assert ex.rollback(plan)["outcome"] == "not_sent"
    assert pg.writes() == ["ALTER SYSTEM SET work_mem = '8MB'", "SELECT pg_catalog.pg_reload_conf()"]


def test_config_execute_refuses_changed_pod_uid_before_any_write():
    pg = Postgres()
    ex = executor(pg)
    plan = ex.prepare(config_step())
    pg.uid = "replacement"
    assert ex.execute(plan)["error"] == "dependency_target_changed"
    assert pg.writes() == []


SESSIONS = [[11, "2026-11-29 13:01:00+00"], [12, "2026-11-29 13:02:00.123456+00"]]


@pytest.mark.parametrize("signals,remaining,malformed,outcome", [
    ([True, True], [], False, "applied"),
    ([True, False], [], False, "unknown"),
    ([True, True], SESSIONS[:1], False, "unknown"),
    ([True, True], [], True, "unknown"),
])
def test_sessions_report_signals_separately_and_require_targets_to_disappear(signals, remaining, malformed, outcome):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS pg_catalog")
        connection.execute("CREATE TABLE pg_catalog.pg_stat_activity (pid, backend_start, backend_type, usename)")
        connection.executemany("INSERT INTO pg_catalog.pg_stat_activity VALUES (?, ?, 'client backend', 'shop_app')", SESSIONS)
        connection.execute("INSERT INTO pg_catalog.pg_stat_activity VALUES (13, 'other', 'client backend', 'other')")
        signal_by_pid = {pid: signal for (pid, _), signal in zip(SESSIONS, signals)}
        signalled_pids = []

        def terminate(pid):
            signalled_pids.append(pid)
            return signal_by_pid[pid]

        connection.create_function("terminate", 1, terminate)

        class SessionPod(Postgres):
            sessions = SESSIONS

            def run(self, namespace, pod, container, argv):
                sql = argv[-1]
                self.calls.append(sql)
                if "pg_catalog.pg_terminate_backend" not in sql:
                    return 0, json.dumps(self.sessions)
                # Replace only PostgreSQL-specific functions. Execute the actual predicates and aggregate counts.
                sql = sql.replace("pg_catalog.pg_terminate_backend", "terminate")
                sql = sql.replace("pg_catalog.json_build_object", "json_object")
                output, = connection.execute(sql).fetchone()
                self.sessions = remaining
                return 0, "malformed" if malformed else output

        pg = SessionPod()
        ex = executor(pg)
        plan = ex.prepare({"type": "session_terminate", "match": {"usename": "shop_app"}})
        assert plan["irreversible"] and plan["dry_run"]["sessions"] == 2
        calls = len(pg.calls)
        assert ex.rollback(plan)["error"] == "step_irreversible"
        assert len(pg.calls) == calls
        result = ex.execute(plan)
        assert result["outcome"] == outcome and result["evidence"]["irreversible"]
        if malformed:
            assert result["error"] == "dependency_response_invalid"
        else:
            assert result["evidence"]["matched"] == 2
            assert result["evidence"]["signalled"] == sum(signals)
            assert result["evidence"]["remaining"] == len(remaining)
        assert sorted(signalled_pids) == [11, 12]
        assert sum("pg_terminate_backend" in call for call in pg.calls) == 1


class HbaPod(Postgres):
    def __init__(self, path):
        super().__init__()
        self.path = path
        self.hba_calls = []
        self.rule_matches = []
        self.parse_errors = 0
        self.interrupt = None
        self.before_apply = None
        self.after_reload = None
        self.loaded_at = 500_000
        self.active_bytes = path.read_bytes()
        self.included_path = None
        self.env = os.environ.copy()
        if sys.platform == "darwin":
            tools = path.parent / "test-tools"
            tools.mkdir()
            stat = tools / "stat"
            stat.write_text('#!/bin/sh\nexec /usr/bin/stat -f %Lp "$3"\n')
            stat.chmod(0o700)
            self.env["PATH"] = f"{tools}:{self.env['PATH']}"

    def run(self, namespace, pod, container, argv):
        if argv[0] == "sh":
            self.hba_calls.append(argv[4])
            if argv[4] == "apply" and self.interrupt == "before":
                raise ConnectionError
            if argv[4] == "apply" and self.before_apply is not None:
                self.path.write_bytes(self.before_apply)
            result = subprocess.run(["bash", *argv[1:]], capture_output=True, env=self.env, text=True, check=False)
            if argv[4] == "apply" and self.interrupt == "after":
                raise ConnectionError
            return result.returncode, result.stdout
        sql = argv[-1]
        if sql == "SHOW hba_file":
            return 0, str(self.path)
        if "count(rule_number)" in sql:
            self.calls.append(sql)
            contents = self.path.read_bytes()
            errors = self.parse_errors
            if self.included_path is not None:
                included = self.included_path.read_bytes()
                if included == b"invalid include contents\n":
                    errors += 1
                contents += b"\n" + included
            rules = len(re.findall(rb"(?m)^[ \t]*(?:host|local)[ \t]+", contents))
            return 0, json.dumps([rules, errors])
        if "SELECT COALESCE(pg_catalog.json_agg(line_number" in sql:
            self.calls.append(sql)
            return 0, json.dumps(self.rule_matches)
        if "pg_conf_load_time()" in sql:
            return 0, str(self.loaded_at)
        if "pg_reload_conf()" in sql:
            if self.after_reload is not None:
                self.after_reload()
            self.loaded_at += 1
            if self.included_path is None or self.included_path.read_bytes() != b"invalid include contents\n":
                self.active_bytes = self.path.read_bytes()
        return super().run(namespace, pod, container, argv)


HBA_RULE = {"type": "host", "database": "shop", "user": "shop_app", "address": "10.0.0.0/8", "method": "reject"}
HBA_LINE = b"host shop shop_app 10.0.0.0/8 reject\n"
HBA_TEST_OPTIONS = b"ldapbindpasswd=synthetic-only-test-marker"


def hba_step(action="add"):
    return {"type": "hba_rule", "rule": HBA_RULE, "action": action}


@pytest.fixture
def hba(tmp_path):
    path = tmp_path / "pg_hba.conf"
    original = b"host all all all ldap " + HBA_TEST_OPTIONS + b"\n" + b"#" * 215_000 + b"\n# Last byte: \xff"
    path.write_bytes(original)
    return HbaPod(path), original














