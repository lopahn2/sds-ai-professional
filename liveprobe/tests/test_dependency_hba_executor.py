"""The executor's guarded `hba_rule` path (2026-11-30): prepare, apply, restore and refusals against a fake Pod that
answers the fixed programs. The program itself runs against a real container in `test_dependency_hba.py`."""
import pytest

from app import dependency_exec
from app import dependency_hba
from app.config import DependencyService
from app.dependency_exec import PostgresExecutor

BEFORE, AFTER = "a" * 64, "b" * 64
RULE = {"type": "host", "database": "shop", "user": "shop_app", "address": "10.42.0.0/16", "method": "scram-sha-256"}
PATH = "/var/lib/postgresql/data/pgdata/pg_hba.conf"
UID = "11111111-2222-3333-4444-555555555555"


class Pod:
    def __init__(self):
        self.uid, self.calls = UID, []
        self.timeouts = []
        self.answers = {"probe": "OK NOENTRY", "plan": f"OK {AFTER}", "apply": "OK apply", "restore": "OK restore"}

    def pods(self, namespace, name):
        return {"name": name, "uid": self.uid, "labels": {}, "deleting": False, "phase": "Running", "pod_ip": "10.42.0.9"}

    def run(self, namespace, pod, container, argv, *, timeout=dependency_exec.EXEC_TIMEOUT):
        self.calls.append(argv)
        self.timeouts.append(timeout)
        if argv[0] == "timeout":
            return 0, self.answers[argv[8]] + "\n"
        if "psql" in argv:
            statement = argv[-1]
            return 0, PATH + "\n" if statement == "SHOW hba_file" else "7301234567890123456\n"
        return 0, BEFORE + "\n"  # the read-only hash program

    def guarded(self, mode):
        return [argv for argv in self.calls if argv[0] == "timeout" and argv[8] == mode]


def executor(pod, **registry):
    service = DependencyService(name="db", namespace="test-data", pod_name="db-0",
                                **{"pod_uid_env": "LIVEPROBE_FIXTURE_POD_UID", "client_cidr": "10.42.0.0/16", **registry})
    return PostgresExecutor(service, pod, pod.pods)


@pytest.fixture(autouse=True)
def hba_enabled(monkeypatch):
    monkeypatch.setattr(dependency_exec, "ENABLED_WRITE_TYPES", frozenset({"hba_rule"}))


def step(**change):
    return {"type": "hba_rule", "rule": RULE, "action": "add", **change}


def claimed(prepared, deadline=2_000_000_000, token=7):
    return {**prepared, "_claim": {"deadline": deadline, "token": token}}


def test_prepare_attests_the_baseline_and_plans_a_prepended_rule():
    pod = Pod()
    prepared = executor(pod).prepare(step())
    assert prepared["after_sha256"] == AFTER and prepared["position"] == 1
    assert prepared["identity"]["system_identifier"] == "7301234567890123456"
    assert prepared["identity"]["pod_ip"] == "10.42.0.9"
    assert prepared["planned_backup"] == f"{PATH}.liveprobe-{BEFORE[:12]}"
    assert prepared["dry_run"]["diff"] == [{"op": "add", "line": 'host "shop" "shop_app" 10.42.0.0/16 scram-sha-256',
                                            "line_number": 1}]
    assert not pod.guarded("apply") and not pod.guarded("restore")


def test_guarded_hba_program_gets_more_exec_time_than_its_preparation_reads():
    pod = Pod()
    ex = executor(pod)
    prepared = claimed(ex.prepare(step()))
    assert ex.execute(prepared)["outcome"] == "applied"
    assert ex.rollback(prepared)["outcome"] == "applied"

    calls = [(argv[8] if argv[0] == "timeout" else "read", timeout)
             for argv, timeout in zip(pod.calls, pod.timeouts, strict=True)]
    guarded_timeout = dependency_hba.KILL_AFTER_S + 15
    assert calls == [("read", 20), ("read", 20), ("read", 20), ("probe", guarded_timeout),
                     ("plan", guarded_timeout), ("apply", guarded_timeout), ("restore", guarded_timeout)]


@pytest.mark.parametrize("change,registry,code", [
    ({"action": "remove"}, {}, "hba_remove_unsupported"),
    ({}, {"pod_uid_env": None}, "hba_target_unregistered"),
    ({}, {"client_cidr": None}, "hba_target_unregistered"),
    ({"rule": {**RULE, "address": "10.0.0.0/8"}}, {}, "hba_address_not_client_network"),
    ({"rule": {**RULE, "method": "trust"}}, {}, "hba_rule_unsupported"),
])
def test_prepare_refuses_before_any_guarded_program(change, registry, code):
    pod = Pod()
    with pytest.raises(dependency_exec.DependencyError) as raised:
        executor(pod, **registry).prepare(step(**change))
    assert raised.value.code == code and not pod.guarded("probe")


def test_prepare_refuses_an_addition_whose_effect_cannot_be_observed():
    pod = Pod()
    pod.answers["probe"] = "OK AUTH"  # the role already reaches authentication: the new rule would prove nothing
    with pytest.raises(dependency_exec.DependencyError) as raised:
        executor(pod).prepare(step())
    assert raised.value.code == "hba_baseline_not_rejected" and not pod.guarded("plan")


def test_writes_stay_off_unless_the_type_is_enabled(monkeypatch):
    monkeypatch.setattr(dependency_exec, "ENABLED_WRITE_TYPES", frozenset())
    with pytest.raises(dependency_exec.DependencyError) as raised:
        executor(Pod()).prepare(step())
    assert raised.value.code == "dependency_writes_disabled"


def test_nothing_is_sent_without_a_claim_deadline_and_token():
    pod = Pod()
    ex = executor(pod)
    prepared = ex.prepare(step())
    for missing in ({}, {"deadline": 1}, {"token": 1}, {"deadline": 1, "token": 0}):
        assert ex.execute({**prepared, "_claim": missing})["outcome"] == "not_sent"
    result = ex.execute(prepared)
    assert (result["outcome"], result["error"]) == ("not_sent", "dependency_claim_missing")
    assert not pod.guarded("apply")


def test_apply_sends_the_claim_and_maps_every_program_status():
    pod = Pod()
    ex = executor(pod)
    prepared = claimed(ex.prepare(step()))
    out = ex.execute(prepared)
    assert out["outcome"] == "applied" and out["evidence"]["attested"] == "AUTH"
    argv = pod.guarded("apply")[0]
    assert argv[12:14] == ["2000000000", "7"] and argv[16:18] == [BEFORE, AFTER]
    for answer, outcome, error in (("NO fence_stale", "not_sent", "fence_stale"),
                                   ("RB not_active_after_reload", "not_sent", "not_active_after_reload"),
                                   ("UN restore_unverified", "unknown", "restore_unverified"),
                                   ("garbage", "unknown", "hba_output_invalid")):
        pod.answers["apply"] = answer
        result = ex.execute(prepared)
        assert (result["outcome"], result["error"]) == (outcome, error)


def test_a_replaced_pod_is_refused_before_the_program_is_sent():
    pod = Pod()
    ex = executor(pod)
    prepared = claimed(ex.prepare(step()))
    pod.uid = "99999999-2222-3333-4444-555555555555"
    result = ex.execute(prepared)
    assert (result["outcome"], result["error"]) == ("not_sent", "dependency_target_changed")
    assert not pod.guarded("apply")


def test_rollback_restores_the_written_bytes_back_to_the_original():
    pod = Pod()
    ex = executor(pod)
    prepared = claimed(ex.prepare(step()))
    out = ex.rollback(prepared)
    assert out["outcome"] == "applied" and out["evidence"]["attested"] == "NOENTRY"
    argv = pod.guarded("restore")[0]
    assert argv[16:18] == [AFTER, BEFORE]


@pytest.mark.parametrize("restoring", [False, True], ids=["apply", "restore"])
def test_guarded_hba_preserves_product_cutoff_in_remote_claim(restoring, monkeypatch):
    pod = Pod()
    ex = executor(pod)
    prepared = claimed(ex.prepare(step()))
    transport = dependency_exec.KubeExec(None)
    transport.evaluation_deadline = 1_950_000_000.25

    def send(*args, timeout, before_send):
        assert before_send is prepared["_before_send"]
        return pod.run(*args, timeout=timeout)

    monkeypatch.setattr(transport, "run", send)
    ex.transport = transport
    prepared["_before_send"] = lambda: None
    result = ex.rollback(prepared) if restoring else ex.execute(prepared)
    assert result["outcome"] == "applied"
    argv, = pod.guarded("restore" if restoring else "apply")
    assert argv[12] == "1950000000"


def test_an_exec_failure_after_sending_is_unknown():
    class Broken(Pod):
        def run(self, namespace, pod, container, argv, **kwargs):
            if argv[0] == "timeout" and argv[8] == "apply":
                self.calls.append(argv)
                raise TimeoutError
            return super().run(namespace, pod, container, argv, **kwargs)

    pod = Broken()
    ex = executor(pod)
    result = ex.execute(claimed(ex.prepare(step())))
    assert result["outcome"] == "unknown"


def test_a_nonzero_exit_of_the_write_program_stays_unknown():
    # Closing-61: a non-zero exit of a read is a failed read; a write's effect stays unconfirmed.
    class Failing(Pod):
        def run(self, namespace, pod, container, argv, **kwargs):
            if argv[0] == "timeout" and argv[8] == "apply":
                self.calls.append(argv)
                return 1, ""
            return super().run(namespace, pod, container, argv, **kwargs)

    pod = Failing()
    ex = executor(pod)
    result = ex.execute(claimed(ex.prepare(step())))
    assert result["outcome"] == "unknown" and result["ok"] is False
    assert pod.guarded("apply")
