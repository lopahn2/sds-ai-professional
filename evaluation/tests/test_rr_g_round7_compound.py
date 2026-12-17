import json
import subprocess
from types import SimpleNamespace

import pytest

from evaluation.compound import liveprobe_arm as arm
from evaluation.tests.test_rr_g_round6_compound import FixtureAPI
from evaluation.tests.test_rr_g_round8_compound import SERVICES, business, scrape_transport


class FaultAPI(FixtureAPI):
    def __init__(self, tmp_path, replace_on, *, wrong_controller=False):
        super().__init__()
        self.replace_on = replace_on
        self.wrong_controller = wrong_controller
        self.replaced = False
        self.pods = {}
        self.mutations = []
        self.environment = {"PATH": str(tmp_path), "WRITE_LOG": str(tmp_path / "sql")}
        self.sql_log = tmp_path / "sql"
        psql = tmp_path / "psql"
        psql.write_text('''#!/bin/sh
for arg do sql=$arg; done
case "$sql" in
  *reservation_log*) echo 100 ;;
  *pg_current_wal_lsn*) echo 0/10 ;;
  *pg_last_wal_replay_lsn*) echo t ;;
  *) printf '%s:%s\\n' "$LIVEPROBE_FIXTURE_POD_UID" "$sql" >> "$WRITE_LOG"; echo t ;;
esac
''')
        psql.chmod(0o700)

    def replace_if_matching(self, key, operation):
        if (key[2], operation) != self.replace_on or self.replaced:
            return
        self.replaced = True
        self.objects[key] = ("replacement", [])

    def kubectl(self, *args, input=None, **kwargs):
        _, namespace, verb, *rest = args
        assert namespace == "dev"
        if verb == "create":
            receipt = super().kubectl(*args, input=input)
            uid = receipt.split("\t", 1)[0]
            obj = json.loads(input)
            if obj["kind"] == "StatefulSet" and obj["metadata"]["name"] == arm.DB_SET:
                template = obj["spec"]["template"]
                reservation = template["metadata"]["annotations"][arm.FIXTURE_OWNER_ANNOTATION]
                env = next(row for row in template["spec"]["containers"][0]["env"] if row["name"] == arm.POD_UID_ENV)
                assert env["valueFrom"]["fieldRef"] == {"fieldPath": "metadata.uid"}
                for index in (0, 1):
                    name = f"{arm.DB_SET}-{index}"
                    self.objects["Pod", namespace, name] = (f"pod-{index}", [])
                    self.pods[name] = (reservation, "foreign-set" if self.wrong_controller else uid)
            return receipt
        if verb == "get" and rest[0] == "pods":
            return ""
        if verb == "get" and rest[0] == "pod":
            name, output, query = rest[1:]
            assert output == "-o"
            if query == "jsonpath={.status.phase}":
                return "Running"
            assert ".metadata.uid" in query and ".metadata.ownerReferences" in query
            return "\t".join([self.objects["Pod", namespace, name][0], *self.pods[name]])
        if verb == "rollout" and rest[0] == "status":
            return ""
        if verb == "patch":
            kind, name, mode, flag, data, output, query = rest
            assert (mode, flag, output, query) == ("--type=json", "-p", "-o", arm.UID_OUTPUT)
            key = (next(item for item in (*arm.FIXTURE_APIS, "Pod") if item.lower() == kind), namespace, name)
            operations = json.loads(data)
            path = operations[-1]["path"]
            self.replace_if_matching(key, path)
            uid = self.objects[key][0]
            if any(op["op"] == "test" and op["path"] == "/metadata/uid" and op["value"] != uid for op in operations):
                raise RuntimeError("UID precondition conflict")
            self.mutations.append((uid, path))
            return uid
        if verb == "exec":
            pod, container, container_name, delimiter, *command = rest
            assert (container, container_name, delimiter) == ("-c", "postgres", "--")
            if command[0] == "psql":  # Read-only traffic check in setup.
                assert command[-1] == "select count(*) from reservation_log"
                return "100"
            key = ("Pod", namespace, pod)
            self.replace_if_matching(key, command[-1])
            uid = self.objects[key][0]
            result = subprocess.run(["/bin/sh", *command[1:]], capture_output=True, text=True,
                                    env={**self.environment, arm.POD_UID_ENV: uid})
            if result.returncode:
                raise RuntimeError("database fixture exec refused")
            return result.stdout
        pytest.fail(f"unrecognized fixture request {verb}")


@pytest.fixture
def reservation(monkeypatch):
    monkeypatch.setattr(arm, "require_host_fence", lambda: None)
    monkeypatch.setattr(arm.time, "sleep", lambda _: None)
    return SimpleNamespace(reservation_id="run-owner", verify_reservation=lambda *_: None)


@pytest.mark.parametrize(("scenario", "replacement", "failure"), [
    ("C1", None, None),
    ("C1", ("shop-order", "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt"), "UID precondition"),
    ("C1", ("partner-gateway-state", "/data/frozen"), "UID precondition"),
    ("C2", None, None),
    ("C2", ("shop-db-node-0", "/metadata/labels/role"), "UID precondition"),
    ("C2", ("shop-db-node-0", "alter system set default_transaction_read_only = on"), "exec refused"),
    ("C2", ("shop-db-node-0", "select pg_reload_conf()"), "exec refused"),
    ("C2", ("shop-db-node-1", "select pg_promote(true, 60)"), "exec refused"),
    ("C2", ("shop-db-node-1", "/metadata/labels/role"), "UID precondition"),
])
def test_compound_fault_writes_refuse_replaced_fixtures(tmp_path, monkeypatch, reservation, scenario, replacement, failure, compound_images):
    api = FaultAPI(tmp_path, replacement)
    monkeypatch.setattr(arm, "k", api.kubectl)
    baseline, writes = arm.FixtureWrites(), arm.FixtureWrites()
    marks = {}

    def run():
        objects, _, faults = arm.fixture_objects(scenario, "dev", compound_images)
        arm.setup(scenario, marks, runner=reservation, writes=baseline, objects=objects)
        arm.inject(scenario, marks, 0, runner=reservation, baseline=baseline, writes=writes, faults=faults)

    if failure:
        with pytest.raises(RuntimeError, match=failure):
            run()
        assert api.replaced and (not baseline.settled or not writes.settled)
    else:
        run()
        assert baseline.settled and writes.settled and "observe_end" in marks
        if scenario == "C1":
            assert {path.rsplit("/", 1)[-1] for _, path in api.mutations} == {"kubectl.kubernetes.io~1restartedAt", "frozen"}
        else:
            assert api.mutations == [(f"pod-{i}", "/metadata/labels/role") for i in (0, 1)]
    assert not any(uid == "replacement" for uid, _ in api.mutations)
    sql = api.sql_log.read_text().splitlines() if api.sql_log.exists() else []
    assert not any(row.startswith("replacement:") for row in sql)
    if scenario == "C2" and not failure:
        assert sql == ["pod-0:alter system set default_transaction_read_only = on",
                       "pod-0:select pg_reload_conf()", "pod-1:select pg_promote(true, 60)"]


def test_compound_setup_refuses_pod_owned_by_another_statefulset(tmp_path, monkeypatch, reservation, compound_images):
    api = FaultAPI(tmp_path, None, wrong_controller=True)
    monkeypatch.setattr(arm, "k", api.kubectl)
    with pytest.raises(RuntimeError, match="outside the run reservation"):
        objects, _, _ = arm.fixture_objects("C2", "dev", compound_images)
        arm.setup("C2", {}, runner=reservation, writes=arm.FixtureWrites(), objects=objects)
    assert not api.mutations and not api.sql_log.exists()


@pytest.mark.parametrize("after_cutoff", ["both", "neither", "order-only", "new-error"])
def test_compound_recovery_queries_disjoint_live_counter_windows(tmp_path, monkeypatch, capsys, after_cutoff):
    plans = [{"id": 7, "incident_id": 42, "status": "succeeded", "approved_by": "evaluation-auto",
              "auto_approved": True, "result": {"approval_requested": True}}]
    monkeypatch.setattr(arm, "_api", lambda path: {"plans": plans} if path.endswith("/plans") else {"incident": {}})
    clock = SimpleNamespace(now=1000)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(arm, "time", SimpleNamespace(time=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(arm, "stamp", lambda: str(clock.now))
    times = list(range(1060, 1301, 15))
    scrapes = {}
    for app, route in SERVICES.items():
        continues = after_cutoff == "both" or (app == "shop-order" and after_cutoff in ("order-only", "new-error"))
        scrapes[app] = [
            ("up", "", "", [(t, 1) for t in times]),
            business(route, 200, [(t, i if continues else min(i, 8)) for i, t in enumerate(times)]),
        ]
        if after_cutoff == "new-error" and app == "shop-stock":
            scrapes[app].append(business(route, 503, [(t, 1) for t in times if t >= 1210]))
    queries = scrape_transport(monkeypatch, capsys, scrapes)
    record = {"engine": {"incident_id": 42, "driver_state": "final", "settled": True}}
    arm.operator_rounds(tmp_path, record, {}, 1, None)
    coverage = [(app, since, end) for app, metric, since, end in queries if metric == "up"]
    assert coverage == [(app, since - 120, end) for since, end in ((1060, 1180), (1180, 1300)) for app in SERVICES]
    assert record["rounds"][0]["outcome"]["verified"] is (after_cutoff == "both")
    assert (record.get("resolved_in_round") == 1) is (after_cutoff == "both")
