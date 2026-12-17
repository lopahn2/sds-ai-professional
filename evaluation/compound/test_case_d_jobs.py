"""Offline checks for the C1d report and import Job commands."""

import os
import subprocess

import pytest

from . import case_d_fixtures as f


@pytest.fixture
def job():
    _, jobs = f.c1_objects("dev")
    report, = jobs
    return report


def test_job_preserves_scheduled_script_after_readiness(job):
    name = job["metadata"]["name"]
    template = job["spec"]["template"]
    container, = template["spec"]["containers"]
    shell, flags, command = container["command"]
    script = "psql -X -v ON_ERROR_STOP=1 -c 'select count(*) from stock_item'"
    prefix, suffix = command.split(script)
    assert "pg_isready" in prefix and not suffix
    assert (shell, flags) == ("sh", "-ec")
    assert (job["spec"]["backoffLimit"], job["spec"]["activeDeadlineSeconds"]) == (0, 90)
    assert template["metadata"]["labels"] == job["metadata"]["labels"]
    assert template["metadata"]["labels"]["app"] == name
    env = {row["name"]: row.get("value", row.get("valueFrom")) for row in container["env"]}
    db = f.k8s.db_env("shop-db")
    expected = {"PGHOST": "shop-db", "PGDATABASE": "shop", "PGUSER": db["SPRING_DATASOURCE_USERNAME"],
                "PGPASSWORD": db["SPRING_DATASOURCE_PASSWORD"]}
    assert env == expected


def executable(path, body):
    path.write_text("#!/bin/sh\nset -eu\n" + body)
    path.chmod(0o755)


@pytest.mark.parametrize("refusals, sql_status",
                         [(2, 0), ("always", 0), (2, 7), ("late", 0), ("hung", 0)])
def test_job_runs_sql_once_only_after_connection(job, tmp_path, refusals, sql_status):
    executable(tmp_path / "date", 'test "$1" = "+%s"\ncat clock\n')
    executable(tmp_path / "sleep", 'test "$1" = 1\nread -r now < clock\necho "$((now + 1))" > clock\n')
    executable(tmp_path / "timeout", """
test "$*" = "3 pg_isready -q -t 2"
if [ "$REFUSALS" = hung ]; then
    echo timeout >> calls
    read -r now < clock
    echo "$((now + 3))" > clock
    exit 143
fi
shift
export PROBE_WRAPPED=1
exec "$@"
""")
    executable(tmp_path / "pg_isready", """
test "$*" = "-q -t 2"
echo probe >> calls
test "${PROBE_WRAPPED:-}" = 1
if [ "$REFUSALS" = late ]; then
    echo 46 > clock
    exit 0
fi
read -r now < clock
echo "$((now + 2))" > clock
test "$REFUSALS" != always
test "$(wc -l < calls)" -gt "$REFUSALS"
""")
    executable(tmp_path / "psql", 'echo sql >> calls\nexit "$SQL_STATUS"\n')
    (tmp_path / "clock").write_text("0\n")
    container, = job["spec"]["template"]["spec"]["containers"]
    env = {row["name"]: row.get("value", "SKU-0001") for row in container["env"]}
    result = subprocess.run(container["command"], cwd=tmp_path, timeout=15, capture_output=True,
                            env={**os.environ, **env, "PATH": f"{tmp_path}:{os.environ['PATH']}",
                                 "REFUSALS": str(refusals), "SQL_STATUS": str(sql_status)})
    calls = (tmp_path / "calls").read_text().splitlines()
    elapsed = int((tmp_path / "clock").read_text())
    if refusals == "late":
        assert result.returncode != 0
        assert calls == ["probe"]
        assert elapsed == 46
    elif refusals in ("always", "hung"):
        assert result.returncode != 0 and "sql" not in calls
        assert 42 <= elapsed <= 45
        if refusals == "hung":
            assert elapsed == 44
            assert calls == ["timeout"] * 11
    else:
        assert result.returncode == sql_status
        assert calls == ["probe", "probe", "probe", "sql"]
        assert elapsed == 8
