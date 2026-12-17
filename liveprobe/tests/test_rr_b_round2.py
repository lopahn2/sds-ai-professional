"""Round two regressions for package B's dependency executor."""
import hashlib
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import ProgrammingError

from app import dependency_exec
from app.config import DependencyService
from app.dependency_exec import DependencyError
from conftest import needs_db
from test_rr_b_diagnostics import QUERY, gateway
from test_rr_b_transport import EXEC, read_upgrade, websocket_peer
from test_rr_b_writes import HBA_LINE, HbaPod, Postgres, config_step, executor, hba, hba_step


@pytest.fixture
def enable_dormant_writes(monkeypatch):
    monkeypatch.setattr(dependency_exec, "WRITES_ENABLED", True)


def test_psql_connection_ignores_inherited_libpq_environment(gateway, tmp_path):
    executor, transport = gateway
    executor.execute(executor.prepare(QUERY))
    argv = transport.calls[-1][-1]
    inherited_file = tmp_path / "inherited-passfile"
    inherited_file.write_text("*:*:*:*:synthetic-fixture-password\n")
    inherited_file.chmod(0o600)
    inherited = {"PGHOSTADDR": "192.0.2.10", "PGPASSWORD": "synthetic-fixture-password",
                 "PGPASSFILE": str(inherited_file), "PGPORT": "15432", "PGSERVICE": "unexpected",
                 "PGSERVICEFILE": str(tmp_path / "inherited-service-file")}
    # Run the actual environment prefix with env as the child to observe what psql would inherit.
    observed = subprocess.check_output([*argv[:argv.index("psql")], "/usr/bin/env"], env=inherited, text=True)
    environment = dict(line.split("=", 1) for line in observed.splitlines())
    assert set(environment) == {"PATH", "PGOPTIONS", "PGCLIENTENCODING", "PGCONNECT_TIMEOUT", "PGSERVICEFILE"}
    assert environment["PGSERVICEFILE"] == "/dev/null"
    assert argv[argv.index("-h") + 1] == "/var/run/postgresql"
    assert argv[argv.index("-p") + 1] == "5432"
    assert dict(part.split("=") for part in argv[argv.index("-d") + 1].split()) == {
        "dbname": "postgres", "passfile": "/dev/null", "require_auth": "none",
    }


HBA_QUERY = {**QUERY, "sql": "SELECT line_number, auth_method FROM hba_rules ORDER BY line_number"}


def test_hba_diagnostics_require_the_same_configured_fixed_column_view_at_send(gateway):
    executor, transport = gateway
    with pytest.raises(DependencyError, match="diagnostic_hba_view_unavailable"):
        executor.prepare(HBA_QUERY)
    executor.service.hba_view = "liveprobe_diag.hba_rules"
    for sql in ("SELECT options FROM hba_rules", "SELECT count(options) FROM hba_rules",
                "SELECT line_number FROM hba_rules WHERE options IS NULL", "SELECT * FROM hba_rules",
                "SELECT line_number FROM pg_catalog.hba_rules", "SELECT line_number FROM pg_hba_file_rules"):
        with pytest.raises(DependencyError, match="statement_not_read_only"):
            executor.prepare({**QUERY, "sql": sql})
    assert transport.calls == []
    prepared = executor.prepare(HBA_QUERY)
    assert executor.execute(prepared)["diagnostic_read"] is True
    assert transport.calls[-1][-1][-1].startswith(
        'SELECT line_number, auth_method FROM "liveprobe_diag"."hba_rules" ORDER BY line_number ASC',
    )
    transport.calls.clear()
    executor.service.hba_view = "liveprobe_diag.replacement"
    assert executor.execute(prepared)["error"] == "diagnostic_hba_view_changed"
    executor.service.hba_view = None
    assert executor.execute(prepared)["error"] == "diagnostic_hba_view_unavailable"
    assert transport.calls == []


@pytest.mark.parametrize("view", ["public.hba", "pg_catalog.pg_hba_file_rules", "pg_temp.hba", "hba", "diag.hba;drop"])
def test_hba_view_config_rejects_unsafe_schema_and_identifier(view):
    with pytest.raises(ValueError):
        DependencyService(name="db", namespace="test", pod_name="db-0", read_user="reader", hba_view=view)


@needs_db
def test_hba_owner_view_grants_fixed_columns_without_builtin_execution(disposable_db, gateway):
    executor, transport = gateway
    reader = "rr_b_reader_" + uuid4().hex
    executor.service.read_user = reader
    executor.service.hba_view = "rr_b_diag.hba_rules"
    executor.execute(executor.prepare(HBA_QUERY))
    argv = transport.calls[-1][-1]
    assert argv[argv.index("-U") + 1] == reader
    engine = create_engine(disposable_db)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"CREATE ROLE {reader} LOGIN")
            connection.exec_driver_sql("CREATE SCHEMA rr_b_diag")
            connection.exec_driver_sql("""
                CREATE FUNCTION rr_b_diag.hba_columns()
                RETURNS TABLE (line_number int, rule_number int, type text, database text[], user_name text[],
                               address text, netmask text, auth_method text)
                LANGUAGE SQL SECURITY DEFINER SET search_path = pg_catalog, pg_temp
                AS $$ SELECT r.line_number, r.rule_number, r.type, r.database, r.user_name, r.address,
                             r.netmask, r.auth_method
                      FROM pg_catalog.pg_hba_file_rules AS r $$
            """)
            connection.exec_driver_sql("REVOKE ALL ON FUNCTION rr_b_diag.hba_columns() FROM PUBLIC")
            connection.exec_driver_sql("CREATE VIEW rr_b_diag.hba_rules AS SELECT * FROM rr_b_diag.hba_columns()")
            connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA rr_b_diag TO {reader}")
            connection.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION rr_b_diag.hba_columns() TO {reader}")
            connection.exec_driver_sql(f"GRANT SELECT ON rr_b_diag.hba_rules TO {reader}")
            connection.exec_driver_sql(f"SET SESSION AUTHORIZATION {reader}")
            assert connection.exec_driver_sql("SELECT SESSION_USER").scalar_one() == reader
            result = connection.exec_driver_sql(argv[-1])
            assert list(result.keys()) == ["line_number", "auth_method"]
            assert result.fetchall()
            for forbidden, sqlstate in (
                ("SELECT 1 FROM pg_catalog.pg_hba_file_rules() LIMIT 1", "42501"),
                ("SELECT 1 FROM rr_b_diag.hba_rules WHERE options IS NOT NULL LIMIT 1", "42703"),
                ("SELECT 1 FROM rr_b_diag.hba_columns() WHERE options IS NOT NULL LIMIT 1", "42703"),
            ):
                with pytest.raises(ProgrammingError) as error, connection.begin_nested():
                    connection.exec_driver_sql(forbidden)
                assert error.value.orig.sqlstate == sqlstate
    finally:
        engine.dispose()


def test_exec_handshake_deadline_closes_silent_socket_and_leaves_client_unlocked(websocket_peer, monkeypatch):
    transport, workers, peer, calls = websocket_peer
    monkeypatch.setattr(dependency_exec, "EXEC_CONNECT_TIMEOUT", 0.3)
    original_request = transport.api.api_client.request

    def read_pod(name, namespace, *, _request_timeout):
        assert transport.api.api_client.request == original_request
        return SimpleNamespace(metadata=SimpleNamespace(name=name, uid="uid", labels={}, deletion_timestamp=None),
                               status=SimpleNamespace(phase="Running"))

    monkeypatch.setattr(transport.api, "read_namespaced_pod", read_pod)
    result = workers.submit(transport.run, *EXEC)
    read_upgrade(peer)
    assert transport._client_lock.acquire(blocking=False)
    transport._client_lock.release()
    assert transport.pods("liveprobe-data", "trade-db-0")["uid"] == "uid"
    with pytest.raises(DependencyError, match="exec_timed_out"):
        result.result(timeout=2)
    assert peer.recv(1) == b"" and len(calls) == 1


@pytest.mark.parametrize("restoring", [False, True], ids=["execute", "rollback"])
def test_reset_write_rejects_stale_effective_value_after_lower_source_changes(enable_dormant_writes, restoring):
    pg = Postgres()
    pg.lower, pg.effective, pg.source = "6MB", "6144", "configuration file"
    pg.effective_file = pg.lower_file
    ex = executor(pg)
    if restoring:
        plan = ex.prepare(config_step())
        assert ex.execute(plan)["outcome"] == "applied"
    else:
        pg.auto, pg.effective, pg.from_auto = "8MB", "8192", True
        pg.effective_file = "/db/postgresql.auto.conf"
        plan = ex.prepare(config_step("ALTER SYSTEM RESET work_mem"))
    pg.after_config_reload = lambda: setattr(pg, "lower", "16MB")
    result = (ex.rollback if restoring else ex.execute)(plan)
    assert (pg.auto, pg.effective, pg.lower) == (None, "6144", "16MB")
    assert result["outcome"] == "unknown" and result["error"] == "config_outcome_unconfirmed"


@pytest.mark.parametrize("restoring", [False, True], ids=["execute", "rollback"])
@pytest.mark.parametrize("reload_result", ["f", ""])
def test_config_failed_reload_stays_unknown_even_when_target_state_matches(enable_dormant_writes, restoring, reload_result):
    pg = Postgres()
    ex = executor(pg)
    plan = ex.prepare(config_step())
    if restoring:
        assert ex.execute(plan)["outcome"] == "applied"
    pg.reload = reload_result
    result = (ex.rollback if restoring else ex.execute)(plan)
    expected = plan["before" if restoring else "after"]
    assert (pg.auto, pg.effective, pg.source, pg.from_auto) == tuple(
        expected[key] for key in ("auto", "effective", "source", "from_auto")
    )
    assert result["outcome"] == "unknown" and result["error"] == "dependency_reload_unconfirmed"
    assert len(pg.writes()) == (4 if restoring else 2)




