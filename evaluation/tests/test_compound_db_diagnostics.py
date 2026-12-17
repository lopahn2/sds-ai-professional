import csv
import io
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from app.config import AppConfig
from app.database_detection import activity_sample
from app.dependency_exec import HBA_READ_COLUMNS, DependencyError, PostgresExecutor, classify
from evaluation.compound.case_d_fixtures import c1_objects, c2_objects
from evaluation.compound.k8s import FIXTURE, db_statefulset, scenario

ACTIVITY_COLUMNS = {"backend_start", "xact_start", "state", "wait_event_type", "wait_event"}


@pytest.mark.parametrize(("scenario_id", "replicas"), [("C2", 2), ("C2b", 2), ("C2c", 2), ("C2d", 3)])
def test_replicated_fixture_bootstraps_socket_diagnostics(scenario_id, replicas, compound_images):
    if scenario_id == "C2d":
        resources, _ = c2_objects("dev", compound_images)
    else:
        resources, *_ = scenario(scenario_id, "dev", compound_images)
    statefulset = next(resource for resource in resources if resource["kind"] == "StatefulSet"
                       and resource["metadata"]["name"] == "shop-db-node")
    assert statefulset["spec"]["replicas"] == replicas
    data = next(resource["data"] for resource in resources if resource["metadata"]["name"] == "shop-db-node-init")
    sql = data["10-shop.sql"]
    bootstrap = (FIXTURE / "bootstrap.sql").read_text()
    assert sql.startswith(bootstrap + "\\connect postgres\nRESET ROLE;\n")
    assert "CREATE ROLE liveprobe_diag WITH LOGIN PASSWORD NULL;" in sql
    assert "default_transaction_read_only" not in sql
    assert "CREATE SCHEMA liveprobe_diag;" in sql
    assert "SECURITY DEFINER SET search_path = pg_catalog, pg_temp" in sql
    assert "REVOKE ALL ON FUNCTION liveprobe_diag.hba_columns() FROM PUBLIC;" in sql
    assert re.findall(r"^GRANT (.+) TO liveprobe_diag;", sql, re.MULTILINE) == [
        "pg_use_reserved_connections", "USAGE ON SCHEMA liveprobe_diag", "EXECUTE ON FUNCTION liveprobe_diag.hba_columns()",
        "SELECT ON liveprobe_diag.hba_rules", "EXECUTE ON FUNCTION liveprobe_diag.related_sessions()",
        "SELECT ON liveprobe_diag.activity_sessions",
    ]
    for relation in (r"pg_catalog\.pg_hba_file_rules AS r", r"liveprobe_diag\.hba_columns\(\)"):
        projection = re.search(rf"SELECT ([\w., ]+)\n    FROM {relation}", sql)[1]
        columns = [column.strip().removeprefix("r.") for column in projection.split(",")]
        assert len(columns) == len(HBA_READ_COLUMNS) and set(columns) == HBA_READ_COLUMNS
    assert data["20-replication.sh"].startswith("sed -i '1i local postgres liveprobe_diag trust'")
    assert "pg_basebackup" in data["start.sh"]
    assert "-c reserved_connections=1" in data["start.sh"]
    body = sql.split("CREATE FUNCTION liveprobe_diag.related_sessions()")[1]
    assert "SECURITY DEFINER SET search_path = pg_catalog, pg_temp" in body
    assert "REVOKE ALL ON FUNCTION liveprobe_diag.related_sessions() FROM PUBLIC;" in body
    assert "a.datname = 'shop' AND a.usename = 'shop_app'" in body
    assert "a.pid <> pg_catalog.pg_backend_pid()" in body
    assert "CREATE VIEW liveprobe_diag.activity_sessions AS" in body
    for relation in (r"pg_catalog\.pg_stat_activity AS a", r"liveprobe_diag\.related_sessions\(\)"):
        columns = re.search(rf"SELECT ([\w., ]+)\n    FROM {relation}", body)[1].split(", ")
        assert set(column.removeprefix("a.") for column in columns) == ACTIVITY_COLUMNS


def test_activity_diagnostic_compiler_requires_registered_view_and_limits_columns():
    view = "liveprobe_diag.activity_sessions"
    sql = "SELECT backend_start, xact_start FROM activity_sessions"
    assert classify(sql, activity_view=view) == {"type": "sql_read", "activity_view": view, "sql": sql}
    with pytest.raises(DependencyError, match="diagnostic_activity_view_unavailable"):
        classify(sql)
    for invalid in ("SELECT query FROM activity_sessions", "SELECT * FROM activity_sessions",
                    "SELECT backend_start FROM pg_catalog.activity_sessions"):
        with pytest.raises(DependencyError, match="statement_not_read_only"):
            classify(invalid, activity_view=view)


def test_replicated_fixture_waits_only_after_the_clone_edit():
    config_map, *_ = db_statefulset("dev", "shop-db-node", 2, replication=True)
    start = config_map["data"]["start.sh"]
    before, _, clone_and_start = start.partition('if [ "$ord" != 0 ] && [ ! -s "$PGDATA/PG_VERSION" ]; then\n')
    clone, _, launch = clone_and_start.partition("\nfi\n")
    edit, wait = clone.splitlines()[-2:]
    assert edit.startswith("  sed ") and edit.endswith('"$PGDATA/pg_hba.conf"')
    assert wait.split("#", 1)[0].strip() == "sleep 1"
    assert "sleep" not in before
    assert launch.startswith("exec docker-entrypoint.sh postgres ") and len(launch.splitlines()) == 1


def test_nonreplicated_fixture_keeps_original_bootstrap_and_startup():
    config_map, *_ = db_statefulset("dev", "shop-db", 1, replication=False)
    bootstrap = (FIXTURE / "bootstrap.sql").read_text()
    diagnostics = """\\connect postgres
RESET ROLE;
CREATE ROLE liveprobe_diag WITH LOGIN PASSWORD NULL;
GRANT pg_use_reserved_connections TO liveprobe_diag;
CREATE SCHEMA liveprobe_diag;
GRANT USAGE ON SCHEMA liveprobe_diag TO liveprobe_diag;
CREATE FUNCTION liveprobe_diag.related_sessions()
RETURNS TABLE (backend_start timestamptz, xact_start timestamptz, state text,
               wait_event_type text, wait_event text)
LANGUAGE SQL SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
    SELECT a.backend_start, a.xact_start, a.state, a.wait_event_type, a.wait_event
    FROM pg_catalog.pg_stat_activity AS a
    WHERE a.datname = 'shop' AND a.usename = 'shop_app'
      AND a.backend_type = 'client backend' AND a.pid <> pg_catalog.pg_backend_pid()
$$;
REVOKE ALL ON FUNCTION liveprobe_diag.related_sessions() FROM PUBLIC;
CREATE VIEW liveprobe_diag.activity_sessions AS
    SELECT backend_start, xact_start, state, wait_event_type, wait_event
    FROM liveprobe_diag.related_sessions();
GRANT EXECUTE ON FUNCTION liveprobe_diag.related_sessions() TO liveprobe_diag;
GRANT SELECT ON liveprobe_diag.activity_sessions TO liveprobe_diag;
\\connect shop
SET ROLE shop_app;
"""
    assert config_map["data"] == {
        "10-shop.sql": bootstrap + diagnostics,
        "20-replication.sh": "sed -i '1i local postgres liveprobe_diag trust' \"$PGDATA/pg_hba.conf\"\n",
        "start.sh": "exec docker-entrypoint.sh postgres -c 'log_line_prefix=%m [%p] %q%u@%d ' -c reserved_connections=1\n",
    }


def test_appended_supplier_quota_ddl_runs_in_shop_as_shop_app(compound_images):
    objects, _ = c1_objects("dev", compound_images)
    config_map = next(obj for obj in objects if obj["metadata"]["name"] == "shop-db-init")
    sql = config_map["data"]["10-shop.sql"]
    prefix, ddl, _ = sql.partition("CREATE TABLE supplier_quota")

    assert ddl
    assert prefix.rstrip().endswith("\\connect shop\nSET ROLE shop_app;")


@pytest.mark.skipif(os.getenv("LIVEPROBE_DOCKER_IT") != "1" or not shutil.which("docker"),
                    reason="opt-in: LIVEPROBE_DOCKER_IT=1 with a local postgres:17-alpine image")
def test_fixture_diagnostics_through_executor_on_postgres_container(tmp_path):
    name = "shop-db-node-0"
    config_map, _, statefulset = db_statefulset("dev", "shop-db-node", 2, replication=True)
    fixture = statefulset["spec"]["template"]["spec"]
    postgres = fixture["containers"][0]
    for volume in fixture["volumes"]:
        if "configMap" in volume:
            directory = tmp_path / volume["name"]
            directory.mkdir()
            for item in volume["configMap"]["items"]:
                (directory / item["path"]).write_text(config_map["data"][item["key"]])

    start = tmp_path / "start" / "start.sh"
    start.write_text(start.read_text().rstrip() + " -c max_connections=20 -c superuser_reserved_connections=1\n")

    def docker(*args, check=True, timeout=60):
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=check)

    env = [arg for item in postgres["env"] for arg in ("-e", f"{item['name']}={item['value']}")]
    entrypoint, *args = postgres["command"]
    container = docker("create", "--pull=never", "--network=none", "--hostname", name, *env,
                       "--entrypoint", entrypoint, postgres["image"], *args).stdout.strip()

    def admin(sql):
        return docker("exec", container, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
                      "-d", "postgres", "-c", sql).stdout.strip()

    class ContainerTransport:
        def run(self, namespace, pod, container_name, argv, *, timeout=60):
            assert (namespace, pod, container_name) == ("dev", name, "postgres")
            self.argv = argv
            self.result = docker("exec", container, *argv, check=False, timeout=timeout)
            return self.result.returncode, self.result.stdout

    try:
        for mount in postgres["volumeMounts"]:
            directory = tmp_path / mount["name"]
            if directory.is_dir():
                docker("cp", f"{directory}/.", f"{container}:{mount['mountPath']}")
        docker("start", container)
        # The image's temporary initialization server only accepts Unix socket connections.
        for _ in range(60):
            if docker("exec", container, "pg_isready", "-h", "127.0.0.1", "-U", "postgres", check=False).returncode == 0:
                break
            time.sleep(1)
        else:
            pytest.fail(docker("logs", container).stderr)

        registry = Path(__file__).resolve().parents[2] / "deploy/environments/liveprobe-config.yaml"
        config = AppConfig.model_validate(yaml.safe_load(registry.read_text()))
        service = next(entry for entry in config.autonomy.dependency_services if entry.name == name)
        transport = ContainerTransport()
        executor = PostgresExecutor(service, transport, lambda namespace, pod, **kwargs: {
            "name": pod, "uid": container, "phase": "Running", "labels": {"app": "shop-db-node"},
        })

        def execute_read(sql):
            return executor.execute(executor.prepare({"type": "sql_read", "service": name, "sql": sql}))

        def read(sql):
            receipt = execute_read(sql)
            assert receipt["outcome"] == "applied", (receipt, getattr(transport, "result", None))
            return receipt["output"]

        assert read("SELECT pg_is_in_recovery()").splitlines() == ["pg_is_in_recovery", "f"]
        columns = sorted(HBA_READ_COLUMNS)
        hba = csv.reader(io.StringIO(read(f"SELECT {', '.join(columns)} FROM hba_rules")))
        assert next(hba) == columns
        assert next(hba, None) is not None

        # Use the same socket/login argv to check privileges at the server, outside the planner grammar.
        view = docker("exec", container, *transport.argv[:-1], "SELECT * FROM liveprobe_diag.hba_rules").stdout
        rows = csv.reader(io.StringIO(view))
        assert sorted(next(rows)) == columns
        assert next(rows, None) is not None
        denied = docker("exec", container, *transport.argv[:-1], "SHOW primary_conninfo", check=False)
        assert denied.returncode != 0 and "permission denied" in denied.stderr and "primary_conninfo" in denied.stderr

        # Keep transactions open under both the related app and an unrelated login.
        with (
            subprocess.Popen(["docker", "exec", "-i", container, "psql", "-XqAt", "-U", "shop_app",
                              "-d", "shop"], stdin=subprocess.PIPE, text=True) as app,
            subprocess.Popen(["docker", "exec", "-i", container, "psql", "-XqAt", "-U", "postgres",
                              "-d", "shop"], stdin=subprocess.PIPE, text=True) as unrelated,
        ):
            for connection in (app, unrelated):
                connection.stdin.write("BEGIN;\nSELECT 1;\n")
                connection.stdin.flush()
            try:
                for _ in range(40):
                    if admin("SELECT count(*) FROM pg_stat_activity WHERE datname = 'shop' AND "
                             "state = 'idle in transaction' AND usename IN ('shop_app', 'postgres')") == "2":
                        break
                    time.sleep(0.25)
                else:
                    pytest.fail("The fixture sessions did not enter a transaction")
                assert read("SELECT count(*) FROM activity_sessions").splitlines() == ["count", "1"]
                activity = list(csv.reader(io.StringIO(read(
                    "SELECT backend_start, xact_start, state, wait_event_type, wait_event FROM activity_sessions"))))
                assert set(activity[0]) == ACTIVITY_COLUMNS
                assert len(activity) == 2 and all(activity[1][:2]) and activity[1][2] == "idle in transaction"
                denied = docker("exec", container, *transport.argv[:-1],
                                "SELECT query FROM liveprobe_diag.activity_sessions", check=False)
                assert denied.returncode != 0 and 'column "query" does not exist' in denied.stderr
            finally:
                for connection in (app, unrelated):
                    connection.stdin.close()

        setting = "SELECT setting FROM pg_settings WHERE name = 'default_transaction_read_only'"
        assert admin("SHOW default_transaction_read_only") == "off"
        assert read(setting).splitlines() == ["setting", "off"]
        for expected in ("on", "off"):
            admin(f"ALTER SYSTEM SET default_transaction_read_only = {expected}")
            assert admin("SELECT pg_reload_conf()") == "t"
            for _ in range(20):
                if read(setting).splitlines() == ["setting", expected]:
                    break
                time.sleep(0.25)
            else:
                pytest.fail(f"Fresh diagnostic sessions did not observe default_transaction_read_only = {expected}")

        setting_argv = transport.argv
        admin("CREATE ROLE liveprobe_diag_test_member NOLOGIN")
        admin("GRANT liveprobe_diag_test_member TO liveprobe_diag")
        receipt = execute_read(setting)
        assert transport.argv == setting_argv
        assert receipt["outcome"] == "unknown" and receipt["error"] == "dependency_command_unconfirmed"
        assert "output" not in receipt
        assert transport.result.returncode != 0
        assert "division by zero" in transport.result.stderr
        assert transport.result.stdout == ""

        admin("REVOKE liveprobe_diag_test_member FROM liveprobe_diag")
        assert read(setting).splitlines() == ["setting", "off"]
        assert transport.argv == setting_argv

        def sample():
            return activity_sample(executor, service, container, datetime.now(timezone.utc), time.monotonic() + 20)

        assert sample()["connections"] < 17
        # Eighteen ordinary clients fill the non-reserved slots in this 20-slot server.
        with subprocess.Popen(["docker", "exec", container, "sh", "-c",
                               """for i in $(seq 18); do
                                      psql -Xqw -U shop_app -d shop -c 'SELECT pg_sleep(60)' &
                                  done
                                  wait"""], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as holders:
            try:
                for _ in range(40):
                    if admin("SELECT count(*) FROM pg_stat_activity WHERE usename = 'shop_app'") == "18":
                        break
                    time.sleep(0.25)
                else:
                    pytest.fail("Ordinary clients did not fill the connection slots")
                denied = docker("exec", container, "psql", "-Xw", "-U", "shop_app", "-d", "shop",
                                "-c", "SELECT 1", check=False)
                assert denied.returncode != 0 and "reserved" in denied.stderr
                pressure = sample()
                assert (pressure["connections"], pressure["max_connections"]) == (18, 20)
            finally:
                holders.terminate()
    finally:
        docker("rm", "-fv", container)
