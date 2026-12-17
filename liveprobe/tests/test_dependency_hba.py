"""The guarded pg_hba program (`app.dependency_hba`): argument validation, and an opt-in integration run against a
disposable postgres:17-alpine container shaped like the C2c promoted node (LIVEPROBE_DOCKER_IT=1)."""
import os
import shutil
import subprocess
import time

import pytest

from app import dependency_hba as H

RULE = {"type": "host", "database": "shop", "user": "shop_app", "address": "172.17.0.0/16", "method": "scram-sha-256"}
UID = "11111111-2222-3333-4444-555555555555"


def test_rule_line_is_one_quoted_literal_database_and_role_in_the_client_network():
    line, db, role = H.rule_line(RULE, client_cidr="172.17.0.0/16")
    assert line == 'host "shop" "shop_app" 172.17.0.0/16 scram-sha-256' and (db, role) == ("shop", "shop_app")


@pytest.mark.parametrize("change,code", [
    ({"type": "local"}, "hba_rule_unsupported"), ({"type": "hostssl"}, "hba_rule_unsupported"),
    ({"method": "trust"}, "hba_rule_unsupported"), ({"method": "md5"}, "hba_rule_unsupported"),
    ({"database": "all"}, "hba_rule_unsupported"), ({"user": "samerole"}, "hba_rule_unsupported"),
    ({"user": "postgres"}, "hba_rule_unsupported"), ({"database": "shop,other"}, "hba_rule_unsupported"),
    ({"user": "Shop"}, "hba_rule_unsupported"), ({"database": "replication"}, "hba_rule_unsupported"),
    ({"address": "172.17.0.0/24"}, "hba_address_not_client_network"), ({"address": "all"}, "hba_rule_unsupported"),
    ({"address": "172.17.0.1/16"}, "hba_rule_unsupported"),
])
def test_rule_line_refuses_everything_outside_one_verifiable_addition(change, code):
    with pytest.raises(H.HbaRuleError) as raised:
        H.rule_line({**RULE, **change}, client_cidr="172.17.0.0/16")
    assert raised.value.code == code


ARGS = dict(rule=RULE, client_cidr="172.17.0.0/16", uid_env="LIVEPROBE_FIXTURE_POD_UID", uid=UID, sysid="123",
            deadline=1, token=1, db_user="postgres", path="/data/pg_hba.conf", expected="", pod_ip="10.42.0.5")


@pytest.mark.parametrize("change", [{"uid_env": "bad-name"}, {"uid": "not-a-uid"}, {"sysid": "12a"},
                                    {"db_user": "Postgres"}, {"token": 0}, {"deadline": "1"}, {"expected": "x" * 64},
                                    {"rule": {**RULE, "user": "shop_app\nhost all all all trust"}},
                                    {"client_cidr": "10.0.0.0/8"}])
def test_argv_refuses_invalid_arguments(change):
    with pytest.raises(H.HbaRuleError):
        H.argv("apply", **{**ARGS, **change})


def test_argv_derives_the_line_and_probe_target_from_one_rule():
    argv = H.argv("probe", **ARGS)
    assert argv[:6] == ["timeout", "-s", "KILL", str(H.KILL_AFTER_S), "sh", "-c"] and argv[6] == H.GUARD_SCRIPT
    assert argv[-4:] == ['host "shop" "shop_app" 172.17.0.0/16 scram-sha-256', "shop", "shop_app", "10.42.0.5"]
    assert H.KILL_AFTER_S == 18


@pytest.mark.parametrize("out,parsed", [("OK apply\n", ("OK", "apply")), ("NO fence_stale", ("NO", "fence_stale")),
                                        ("", ("UN", "hba_output_invalid")), ("OK a\nOK b", ("UN", "hba_output_invalid")),
                                        ("MAYBE x", ("UN", "hba_output_invalid")), ("OK a b", ("UN", "hba_output_invalid"))])
def test_parse_accepts_only_one_status_line(out, parsed):
    assert H.parse(out) == parsed


@pytest.mark.skipif(os.getenv("LIVEPROBE_DOCKER_IT") != "1" or not shutil.which("docker"),
                    reason="opt-in: LIVEPROBE_DOCKER_IT=1 with a local postgres:17-alpine image")
def test_guarded_program_on_a_c2c_shaped_postgres_container():
    import uuid

    from evaluation.compound.k8s import db_statefulset

    path = "/var/lib/postgresql/data/pgdata/pg_hba.conf"

    def docker(*cmd, check=True):
        return subprocess.run(["docker", *cmd], capture_output=True, text=True, timeout=60, check=check).stdout.strip()

    config_map, *_ = db_statefulset("dev", "shop-db-node", 2, replication=True)
    # Seed the files a clone would leave so the fixture's edit and wait run before the first server start.
    clone_setup = r'''
pg_basebackup() {
    mkdir -p "$PGDATA" && chown postgres:postgres "$PGDATA" &&
        gosu postgres initdb -D "$PGDATA" --auth=trust &&
        printf "\nlisten_addresses = '*'\n" >> "$PGDATA/postgresql.conf" &&
        printf '\nhost all all all scram-sha-256\n' >> "$PGDATA/pg_hba.conf"
}
'''
    name = docker("run", "-d", "--pull=never", "--name", f"lp-hba-it-{uuid.uuid4().hex[:12]}",
                  "--hostname", "shop-db-node-1",
                  "-e", "PGDATA=/var/lib/postgresql/data/pgdata", "-e", f"LIVEPROBE_FIXTURE_POD_UID={UID}",
                  "--entrypoint", "sh", "postgres:17-alpine", "-c", clone_setup + config_map["data"]["start.sh"])

    def sh(*cmd):
        return docker("exec", name, *cmd)

    try:
        for _ in range(60):
            if subprocess.run(["docker", "exec", name, "pg_isready", "-U", "postgres"], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        else:
            pytest.fail(docker("logs", name))
        sh("psql", "-U", "postgres", "-qc", "CREATE ROLE shop_app LOGIN PASSWORD 'app-local'",
           "-c", "CREATE DATABASE shop OWNER shop_app")
        sysid = sh("psql", "-U", "postgres", "-qAtc", "SELECT system_identifier FROM pg_control_system()")
        ip = sh("hostname", "-i").split()[0]
        cidr = ".".join(ip.split(".")[:2]) + ".0.0/16"
        rule = {**RULE, "address": cidr}

        def run(mode, **kw):
            argv = H.argv(mode, rule=rule, client_cidr=cidr, uid_env="LIVEPROBE_FIXTURE_POD_UID",
                          uid=kw.pop("uid", UID), sysid=sysid, deadline=kw.pop("deadline", int(time.time()) + 120),
                          token=kw.pop("token", 1), db_user="postgres", path=path, pod_ip=ip, **kw)
            return H.parse(docker("exec", name, *argv, check=False))

        before = sh("sh", "-c", f"sha256sum < {path} | cut -d ' ' -f 1")
        backup = f"{path}.liveprobe-{before[:12]}"
        assert run("probe", expected="") == ("OK", "NOENTRY")
        status, after = run("plan", expected=before)
        assert status == "OK"
        common = dict(expected=before, desired=after, backup=backup)
        assert run("apply", uid="99999999-2222-3333-4444-555555555555", **common) == ("NO", "pod_uid_changed")
        assert run("apply", deadline=int(time.time()) - 1, **common) == ("NO", "claim_expired")
        assert run("apply", token=5, **common) == ("OK", "apply")
        assert run("probe", expected="") == ("OK", "AUTH")
        assert sh("stat", "-c", "%U:%G %a", path) == "postgres:postgres 600"
        back = dict(expected=after, desired=before, backup=backup)
        assert run("restore", token=4, **back) == ("NO", "fence_stale")
        sh("sh", "-c", "sleep 1; touch $PGDATA/postgresql.auto.conf")
        assert run("restore", token=6, **back) == ("NO", "config_change_pending")
        time.sleep(1)
        sh("psql", "-U", "postgres", "-qAtc", "SELECT pg_reload_conf()")
        time.sleep(2)
        assert run("restore", token=6, **back) == ("OK", "restore")
        assert run("probe", expected="") == ("OK", "NOENTRY")
        assert sh("stat", "-c", "%U:%G %a", path) == "postgres:postgres 600"
        assert sh("sh", "-c", f"sha256sum < {path} | cut -d ' ' -f 1") == before
        # A run killed between the swap and the reload leaves our bytes unloaded: a new claim restores them.
        time.sleep(1)
        sh("sh", "-c", f"{{ printf '%s\\n' 'host \"shop\" \"shop_app\" {cidr} scram-sha-256'; cat {path}; }} > /tmp/new && "
                       f"cat /tmp/new > {path}")
        assert sh("sh", "-c", f"sha256sum < {path} | cut -d ' ' -f 1") == after
        assert run("restore", token=8, **back) == ("OK", "restore")
        assert run("probe", expected="") == ("OK", "NOENTRY")
        # A real SIGKILL while the program holds the lock (its kill timer shortened): the kernel releases the
        # lock, and whatever point it reached, a new claim gets the original bytes and behaviour back.
        killed = H.argv("apply", rule=rule, client_cidr=cidr, uid_env="LIVEPROBE_FIXTURE_POD_UID", uid=UID,
                        sysid=sysid, deadline=int(time.time()) + 120, token=10, db_user="postgres", path=path,
                        pod_ip=ip, **common)
        killed[3] = "2"
        time.sleep(1)
        docker("exec", name, *killed, check=False)
        state = sh("sh", "-c", f"sha256sum < {path} | cut -d ' ' -f 1")
        assert state in (before, after)
        if state == after:
            assert run("restore", token=11, **back) == ("OK", "restore")
        assert run("probe", expected="") == ("OK", "NOENTRY")
        assert sh("sh", "-c", f"sha256sum < {path} | cut -d ' ' -f 1") == before
        assert run("apply", token=12, **common) == ("OK", "apply")
        assert run("restore", token=13, **back) == ("OK", "restore")
        # Include directives make the inputs open-ended: refused.
        time.sleep(1)
        sh("sh", "-c", "echo \"include_if_exists '/tmp/extra.conf'\" >> $PGDATA/postgresql.conf")
        time.sleep(1)
        sh("psql", "-U", "postgres", "-qAtc", "SELECT pg_reload_conf()")
        time.sleep(2)
        assert run("apply", token=14, **common) == ("NO", "config_change_pending")
        sh("sh", "-c", "sed -i '$d' $PGDATA/postgresql.conf")
        time.sleep(1)
        sh("psql", "-U", "postgres", "-qAtc", "SELECT pg_reload_conf()")
        time.sleep(2)
        # An @file list anywhere in the HBA files is read at reload but listed nowhere: refused.
        time.sleep(1)
        sh("sh", "-c", f"echo 'host all @/tmp/users 127.0.0.2/32 reject' >> {path}")
        time.sleep(1)
        sh("psql", "-U", "postgres", "-qAtc", "SELECT pg_reload_conf()")
        time.sleep(2)
        now = sh("sh", "-c", f"sha256sum < {path} | cut -d ' ' -f 1")
        _, planned = run("plan", expected=now)
        assert run("apply", token=15, expected=now, desired=planned, backup=f"{path}.liveprobe-{now[:12]}") == \
            ("NO", "config_change_pending")
    finally:
        docker("rm", "-f", name, check=False)
