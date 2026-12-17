import json
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace

import pytest

from evaluation.harness import october_retest as retest, real
from evaluation.harness.arms import ARMS
from evaluation.harness.runners import RunResult

CASES_DIR = Path(real.REPO) / "chaos" / "cases"
ADAPTIVE = next(arm for arm in ARMS if arm.arm_id == "adaptive")


def case(cid):
    return json.loads((CASES_DIR / f"{cid}.yaml").read_text())


def test_the_thirty_cases_follow_one_rule():
    assert len(retest.CASES) == len(set(retest.CASES)) == 30
    rows = [case(cid) for cid in retest.CASES]
    assert all(row["ground_truth"]["evidence_sufficiency"] == "sufficient" for row in rows)
    # The October 22 are exactly the sufficient cases whose answer is automatic recovery without an image change.
    expected = {row["id"] for row in map(lambda p: json.loads(p.read_text()), CASES_DIR.glob("F*.yaml"))
                if row["ground_truth"]["evidence_sufficiency"] == "sufficient"
                and row["reference_workflow"] != "high_risk_handoff" and row["injection"]["mode"] != "bad_image"}
    assert set(retest.OCTOBER_22) == expected


@pytest.fixture
def worker(monkeypatch):
    monkeypatch.setattr(retest, "REARM_POLL_S", 0.005)
    w = retest.RetestFaultWorker()
    w.case_scope = ("F1-02", "a" * 32, [], [], SimpleNamespace(reservation_id="a" * 32,
                                                               verify_reservation=lambda *_: None))
    w._fault_write_unknown, w._hold_stop, w._timed_fault_expiry = False, None, None
    w._fault_pod, w._fault_operation_id = ("inventory-1", "pod-1"), None
    w.rearms, w.rearm_stopped_by_change = 0, False
    return w


def _until(check, seconds=2.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not check():
        time.sleep(0.005)
    return check()


def test_a_crash_is_rearmed_only_after_its_expiry_and_never_after_a_product_change(worker, monkeypatch):
    state, posts = {"fp": ("d", 1, ("pod-1",))}, []
    monkeypatch.setattr(worker, "_workload_fingerprint", lambda _t: state["fp"])
    monkeypatch.setattr(worker, "_cx", lambda *_a, **_k: (200, {"mode": "off"}))

    def post(_target, _body):
        posts.append(time.monotonic())
        worker._timed_fault_expiry = time.monotonic() + 0.1
        return 202, {}

    monkeypatch.setattr(worker, "_post_fault", post)
    first_expiry = worker._timed_fault_expiry = time.monotonic() + 0.1
    worker._start_hold("inventory", {"mode": "crash", "duration_seconds": 7})
    assert _until(lambda: len(posts) >= 2)
    assert posts[0] >= first_expiry and posts[1] - posts[0] >= 0.1
    state["fp"] = ("d", 1, ("pod-2",))
    assert _until(lambda: worker.rearm_stopped_by_change)
    count = len(posts)
    time.sleep(0.15)
    worker._stop_hold()
    assert len(posts) == count == worker.rearms


def test_a_lost_answer_does_not_end_the_hold(worker, monkeypatch):
    """The parent ends the hold here, so the fault would expire and could look like a recovery."""
    answers = iter([(-1, {}), (503, {}), (202, {"operation_id": "op-2"})])
    monkeypatch.setattr(worker, "_workload_fingerprint", lambda _t: ("d", 1, ("pod-1",)))
    monkeypatch.setattr(worker, "_cx", lambda _t, method, *_a, **_k: (200, {"mode": "off"}) if method == "GET"
                        else next(answers, (409, {})))
    worker._start_hold("inventory", {"mode": "latency", "duration_seconds": 30, "delay_ms": 100})
    assert _until(lambda: worker.rearms == 1)
    worker._stop_hold()
    assert worker._fault_write_unknown is False and worker._fault_operation_id == "op-2"


def test_a_write_refused_after_a_product_change_stops_the_hold_cleanly(worker, monkeypatch):
    state = {"fp": ("d", 1, ("pod-1",))}

    def cx(_target, method, *_args, **_kwargs):
        if method == "GET":
            return 200, {"mode": "off"}
        state["fp"] = ("d", 2, ("pod-2",))                  # the product acts between the check and the write
        raise worker.c.Stop("reserved Deployment rolled out before fault injection")

    monkeypatch.setattr(worker, "_workload_fingerprint", lambda _t: state["fp"])
    monkeypatch.setattr(worker, "_cx", cx)
    worker._start_hold("inventory", {"mode": "oom", "duration_seconds": 0})
    worker._timed_fault_expiry = time.monotonic()
    assert _until(lambda: worker.rearm_stopped_by_change)
    worker._stop_hold()
    assert worker._fault_write_unknown is False and worker.rearms == 0


@pytest.mark.parametrize("gone", [False, True])
def test_restore_undoes_the_change_and_then_replaces_exactly_the_faulted_pod(worker, monkeypatch, gone):
    calls, conflicts = [], iter([True, False])

    def kubectl(*args, **_kwargs):
        calls.append(args)
        return "" if gone else "pod-1"

    def patch(entry, _obj, fields):
        if next(conflicts):
            raise worker.c.Stop("kubectl patch failed")      # a status change moved the resourceVersion
        calls.append(("patch", entry["name"], fields))

    monkeypatch.setattr(retest.time, "sleep", lambda _s: None)
    monkeypatch.setattr(worker.c, "kubectl", kubectl)
    monkeypatch.setattr(worker, "_current_target", lambda entry: entry)
    monkeypatch.setattr(worker, "_patch_fields", patch)
    monkeypatch.setattr(worker, "_wait_quiet", lambda: {"quiet": True})
    monkeypatch.setattr(real.K8sFaultWorker, "restore_baseline",
                        lambda self, c: (not self._fault_write_unknown, {"case": c["id"], "ok": True}))
    worker.reserved_baseline = [{"kind": "Deployment", "name": "inventory", "fields": {"/spec/replicas": 1}}]
    worker.mode, worker.target = "controlled_oom", "inventory"
    worker._fault_write_unknown = True
    ok, info = worker.restore_baseline({"id": "F2-01"})
    assert ok and info["alerts_quiet"] == {"quiet": True}
    assert calls[0] == ("patch", "inventory", {"/spec/replicas": 1})
    deleted = [args[2] for args in calls if args[0] == "delete"]
    assert deleted == ([] if gone else ["inventory-1"])
    assert calls[-1][:3] == ("rollout", "status", "deployment/inventory")


@pytest.mark.parametrize("failures, restored", [(0, True), (2, True), (5, False)])
def test_a_rollout_that_was_broken_for_long_gets_time_to_lose_its_expired_mark(worker, monkeypatch, failures, restored):
    left, calls = [failures], []

    def kubectl(*args, **_kwargs):
        calls.append(args)
        if left[0]:
            left[0] -= 1
            raise worker.c.Stop("kubectl rollout status failed (exit 1)")
        return ""

    monkeypatch.setattr(retest.time, "sleep", lambda _s: None)
    monkeypatch.setattr(worker.c, "kubectl", kubectl)
    monkeypatch.setattr(worker, "_current_target", lambda entry: entry)
    monkeypatch.setattr(worker, "_patch_fields", lambda entry, _obj, _fields: calls.append(("patch", entry["name"])))
    worker.reserved_baseline = [{"kind": "Service", "name": "inventory", "fields": {}},
                                {"kind": "Deployment", "name": "inventory", "fields": {}}]
    if restored:
        worker._restore_reserved_fields()
    else:
        with pytest.raises(worker.c.Stop):
            worker._restore_reserved_fields()
    assert calls[:2] == [("patch", "inventory")] * 2
    assert {args[:3] for args in calls[2:]} == {("rollout", "status", "deployment/inventory")}
    assert len(calls) - 2 == min(failures + 1, 5)


def _proof(status="healthy", **checks):
    return {"status": status, "checks": {"fault_cleared": True, "ready_endpoint": True, **checks}}


def test_an_unchanged_workload_is_never_a_recovery(worker, monkeypatch):
    fp = {"now": ("d", 1, ("pod-1",))}
    monkeypatch.setattr(worker, "_workload_fingerprint", lambda _t: fp["now"])
    monkeypatch.setattr(real.K8sFaultWorker, "verify_outcome", lambda *_: _proof())
    worker.mode, worker.target, worker.signal_seen = "controlled_pool_hold", "inventory", "pool_held"
    worker._hold_baseline = fp["now"]
    assert worker.verify_outcome({"id": "F3-02"})["status"] == "unhealthy"
    fp["now"] = ("d", 1, ("pod-2",))
    assert worker.verify_outcome({"id": "F3-02"}) == {**_proof(), "attempts": 1}


def test_the_outcome_check_waits_for_a_slow_first_answer_but_not_for_a_fault(worker, monkeypatch):
    monkeypatch.setattr(retest.time, "sleep", lambda _s: None)
    worker.mode, worker.target, worker.signal_seen = "bad_image", "inventory", "x"
    answers = iter([_proof("unhealthy", original_request_ok=False), _proof()])
    monkeypatch.setattr(real.K8sFaultWorker, "verify_outcome", lambda *_: next(answers))
    assert worker.verify_outcome({"id": "F1-01"}) == {**_proof(), "attempts": 2}
    answers = iter([_proof("unhealthy", fault_cleared=False)])
    assert worker.verify_outcome({"id": "F1-01"})["attempts"] == 1


@pytest.mark.parametrize("selector,status", [({"app": "inventory"}, "healthy"), ({"app": "inventory", "x": "1"}, "unhealthy"),
                                             ({"app": "other"}, "unhealthy"), ({}, "unhealthy")])
def test_a_working_part_of_the_baseline_selector_counts(worker, monkeypatch, selector, status):
    worker.mode, worker.target, worker.signal_seen = "selector_mismatch", "inventory", "no_endpoints"
    worker.before = {"inventory": {"selector": {"app": "inventory", "env": "dev"}}}
    monkeypatch.setattr(real.K8sFaultWorker, "verify_outcome", lambda *_: _proof("unhealthy", fault_cleared=False))
    monkeypatch.setattr(worker.c, "obj", lambda *_: {"spec": {"selector": selector}})
    assert worker.verify_outcome({"id": "F4-01"})["status"] == status


def test_a_real_crash_recovery_gets_enough_time_to_be_seen(worker, monkeypatch):
    """With the parent's 31 seconds for 30 stable seconds this check can fail for ordinary sample times."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(real.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(real.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))

    def sample(*_args):
        clock["now"] += 0.3
        return 1, (("pod-2", 0),)

    monkeypatch.setattr(worker, "_timed_fault_pods", sample)
    worker._timed_fault_expiry = 990.0
    assert not real.K8sFaultWorker._timed_fault_cleared(worker, "inventory")
    assert worker._timed_fault_cleared("inventory")


@pytest.mark.parametrize("stamped", [False, True])
def test_the_evidence_window_includes_the_faulty_pod(worker, monkeypatch, stamped):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(retest.time, "sleep", lambda _s: None)
    stamp = datetime(2026, 12, 16, tzinfo=timezone.utc)

    def inject(self, _case):
        if stamped:
            self.injected_at = stamp
        return {"signal_after_s": 40}

    monkeypatch.setattr(real.K8sFaultWorker, "inject", inject)
    worker.injected_at = None
    worker.inject({"id": "F1-01"})
    if stamped:
        assert worker.injected_at == stamp - timedelta(seconds=retest.CLOCK_MARGIN_S)
    else:
        assert 44 <= (datetime.now(timezone.utc) - worker.injected_at).total_seconds() < 50


def test_a_refused_reservation_is_asked_again(monkeypatch):
    answers = iter([RuntimeError("refused"), "owner"])

    def reserve(*_args):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(retest.time, "sleep", lambda _s: None)
    monkeypatch.setattr(real.CodexInClusterRunner, "reserve", reserve)
    assert retest.RetestRunner(retest.RetestFaultWorker()).reserve(["dev/order"], []) == "owner"


def test_callers_are_reserved_but_not_writable():
    w = retest.RetestFaultWorker()
    public = {key: case("F3-02")[key] for key in ("id", "target", "expected_signal")}
    workloads, resources = w._reservation_scope(public)
    assert workloads == ["dev/catalog", "dev/inventory", "dev/order"]
    assert {row["name"] for row in resources} == {"inventory"}
    public = {key: case("F3-04")[key] for key in ("id", "target", "expected_signal")}
    assert w._reservation_scope(public)[0] == ["dev/order"]


def test_only_alerts_of_the_faulted_service_and_its_callers_count(monkeypatch):
    w = retest.RetestFaultWorker()
    rows = [{"metric": {"alertname": "TargetServiceNoEndpoints", "endpoint": "lp-cpu"}},
            {"metric": {"alertname": "TargetServiceNoEndpoints", "endpoint": "lp-eval-inventory-pulse"}},
            {"metric": {"alertname": "TargetWorkloadOOMKilled", "pod": "inventory-6f595cbb76-v4vw8"}},
            {"metric": {"alertname": "OrderHigh5xxRate", "app": "order"}}]
    monkeypatch.setattr(w.c, "kubectl", lambda *_a: json.dumps({"data": {"result": rows}}))
    assert w._firing() == ["OrderHigh5xxRate", "TargetWorkloadOOMKilled"]


@pytest.mark.parametrize("base,ok,error", [
    (RunResult(False, 0.2, {"settled": True, "memory_search_count": 0}, "evaluation driver timed out"), True, None),
    (RunResult(False, 0.2, {"settled": False, "memory_search_count": 0}, "evaluation driver timed out"), False,
     "evaluation driver timed out"),
    (RunResult(False, 0.2, {"settled": True, "memory_search_count": 1}, "evaluation driver timed out"), False,
     "evaluation driver timed out"),
    (RunResult(True, 0.2, {"settled": True, "telemetry": {"failed_calls": [
        {"role": "router", "error": "codex usage limit reached"}]}}), False, "model usage limit reached"),
    (RunResult(True, 0.2, {"settled": True}), True, None),
])
def test_a_time_limit_is_a_result_and_a_usage_limit_is_not(monkeypatch, base, ok, error):
    monkeypatch.setattr(real.CodexInClusterRunner, "run", lambda *_: base)
    result = retest.RetestRunner(retest.RetestFaultWorker()).run(ADAPTIVE, {"id": "F1-02"})
    assert (result.ok, result.error) == (ok, error)
    assert result.cost_usd == 0.2


def test_the_evidence_window_starts_at_the_injection(monkeypatch):
    """Runs the exact wrapper against the real RunScope and checks the only thing it changes."""
    import sys
    from datetime import datetime, timedelta, timezone

    monkeypatch.syspath_prepend(str(Path(real.REPO) / "liveprobe"))
    from app import evalrun
    from app.evidence_relations import RunScope

    now = datetime(2026, 12, 16, 13, 0, tzinfo=timezone.utc)
    injected = now - timedelta(seconds=70)
    incident = SimpleNamespace(evaluation_run_id="r", namespace="dev", created_at=now,
                               handoff={"evaluation_reservation": [{"uid": "u"}]})
    before, original, seen = RunScope.from_incident(incident), RunScope.__dict__["from_incident"], []

    def main(argv):
        seen.append((argv, RunScope.from_incident(incident),
                     RunScope.from_incident(SimpleNamespace(evaluation_run_id=None))))
        return 0

    monkeypatch.setattr(evalrun, "main", main)
    monkeypatch.setattr(evalrun, "drive_approvals", None)
    monkeypatch.setattr(evalrun, "_run_one", None)
    monkeypatch.setattr(sys, "argv", ["-c", injected.isoformat(), "[]", "0", "run", "--case", "F3-06"])
    try:
        with pytest.raises(SystemExit) as stop:
            exec(retest.EVALRUN, {})
    finally:
        RunScope.from_incident = original
    assert stop.value.code == 0
    (argv, scope, general), = seen
    assert argv == ["run", "--case", "F3-06"] and general is None
    assert (before.created_at, scope.created_at, scope.uids) == (now, injected, before.uids)


def test_only_the_run_command_uses_the_wrapper(monkeypatch):
    from datetime import datetime, timezone

    calls = []
    monkeypatch.setattr(retest.subprocess, "run", lambda argv, **_k: calls.append(argv) or SimpleNamespace(returncode=0))
    worker = retest.RetestFaultWorker()
    worker.injected_at = datetime(2026, 12, 16, tzinfo=timezone.utc)
    runner = retest.RetestRunner(worker)
    runner._exec("release", "--owner", "x")
    runner._exec("run", "--case", "F1-02")
    assert calls[0][-5:] == ["-m", "app.evalrun", "release", "--owner", "x"]
    assert calls[1][-8:-5] == ["-c", retest.EVALRUN, "2026-12-16T00:00:00+00:00"]
    assert json.loads(calls[1][-5]) == list(retest.ANSWERS)
    assert calls[1][-4:] == [str(retest.MAX_QUESTIONS), "run", "--case", "F1-02"]


def _question(code, *, supplement=True, reinvestigate=True, options=()):
    return {"id": 7, "reason_code": code, "can_supplement": supplement, "can_reinvestigate": reinvestigate,
            **({"answer_options_ko": list(options)} if options else {})}


def _drive_with_answers(monkeypatch, questions, *, limit=6, seconds=600, refuse=()):
    """Run the exact wrapper around a scripted driver. Returns the result line, the driver calls and what was said."""
    import contextlib
    import sys

    monkeypatch.syspath_prepend(str(Path(real.REPO) / "liveprobe"))
    from app import db, evalrun, reinvestigation, remediation_plans as plans
    from app.evidence_relations import RunScope

    drives, said, results = [], [], []

    def drive(_cfg, _settings, _engine, iid, _deadline=None):
        drives.append(iid)
        return {"state": "awaiting_answer" if len(drives) <= len(questions) else "final", "settled": True}

    def say(way):
        def call(*args):
            if way in refuse:
                raise plans.PlanError("incident_control_not_running")
            said.append((way, args[-2]))
        return call

    monkeypatch.setattr(evalrun, "drive_approvals", drive)
    monkeypatch.setattr(evalrun, "_run_one", lambda: {"driver": evalrun.drive_approvals(
        None, None, None, 5, time.time() + seconds)})
    monkeypatch.setattr(evalrun, "main", lambda _argv: results.append(evalrun._run_one()) or 0)
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: SimpleNamespace(answer=say("answer")))
    monkeypatch.setattr(reinvestigation, "claim_evaluation_continuation", say("reinvestigate"))
    monkeypatch.setattr(plans, "question_view", lambda *_: questions[len(drives) - 1])
    monkeypatch.setattr(db, "session", lambda: contextlib.nullcontext(SimpleNamespace(
        scalar=lambda *_: None, get=lambda *_: None)))
    monkeypatch.setattr(sys, "argv", ["-c", "2026-12-17T00:00:00+00:00", json.dumps(retest.ANSWERS), str(limit), "run"])
    original = RunScope.__dict__["from_incident"]
    try:
        with pytest.raises(SystemExit):
            exec(retest.EVALRUN, {})
    finally:
        RunScope.from_incident = original
    return results[0], drives, said


def test_the_operator_answers_each_question_and_the_product_goes_on(monkeypatch):
    first, second, third = retest.ANSWERS
    result, drives, said = _drive_with_answers(monkeypatch, [
        _question("suspected_code_defect", options=("완화 조치 계속", "코드 수정 필요")),
        _question("observation_needed", supplement=False), _question("no_confident_plan"),
        _question("same_cause_repeated"), _question("analysis_incomplete")])
    # A choice gets the product's own option and uses up no text. The last text repeats.
    assert said == [("answer", "완화 조치 계속"), ("reinvestigate", first), ("answer", second), ("answer", third),
                    ("answer", third)]
    assert len(drives) == 6 and result["driver"]["state"] == "final"
    assert [(row["way"], row.get("text")) for row in result["operator_answers"]] == [
        ("option", None), ("reinvestigate", 1), ("answer", 2), ("answer", 3), ("answer", 3)]


@pytest.mark.parametrize("questions, kwargs, answered, drives", [
    ([], {}, [], 1),                                                                        # nothing was asked
    ([_question("evaluation_reservation_required", supplement=False, reinvestigate=False)], {}, ["not_answerable"], 1),
    ([_question("no_confident_plan")], {"refuse": ("answer",)}, ["not_answerable"], 1),      # the product refused it
    ([_question("no_confident_plan")] * 9, {"limit": 2}, ["answer", "answer"], 3),          # the limit on questions
    ([_question("no_confident_plan")], {"seconds": 30}, [], 1),                             # no time left to act on it
])
def test_an_open_question_stays_open_when_it_cannot_be_answered(monkeypatch, questions, kwargs, answered, drives):
    result, calls, _said = _drive_with_answers(monkeypatch, questions, **kwargs)
    assert [row["way"] for row in result["operator_answers"]] == answered and len(calls) == drives
    assert result["driver"]["state"] == ("awaiting_answer" if questions else "final")


def test_the_answers_name_no_fault_and_fit_the_product():
    import re

    from evaluation.harness.real import CHAOS_MODES
    assert not any(re.search(r"chaos|inject|주입|" + "|".join(CHAOS_MODES), text, re.I) for text in retest.ANSWERS)
    assert all(len(text) <= 600 for text in retest.ANSWERS)       # the planner keeps 600 characters of an earlier answer
    # The fault outlasts the time the product may work, and the product's own limit of 45 minutes is not cut short.
    assert retest.RUN_S - 300 < retest.HOLD_S and retest.RUN_S <= 45 * 60


def test_the_endpoint_fault_is_renewed_from_inside_the_pod_before_it_ends(worker, monkeypatch):
    """Rehearsal F4-10 on 26.45: between two re-arms the service was Ready for some seconds and looked recovered."""
    state, calls = {"fp": ("d", 1, ("pod-1",)), "generation": 1}, []
    monkeypatch.setattr(retest, "RENEW_LEAD_S", 0.2)
    monkeypatch.setattr(worker, "_workload_fingerprint", lambda _t: state["fp"])
    monkeypatch.setattr(worker, "_deployment_baseline", lambda _t: {"generation": 1})
    monkeypatch.setattr(worker, "_current_target", lambda _b: {"metadata": {"generation": state["generation"]}})

    def run(argv, **_options):
        calls.append((time.monotonic(), argv))
        return SimpleNamespace(returncode=0, stderr="", stdout='{"operation_id":"op-%d"}\n202\n' % len(calls))

    monkeypatch.setattr(retest.subprocess, "run", run)
    started = time.monotonic()
    worker._start_hold("inventory", {"mode": "endpoint_off", "duration_seconds": 0.3})
    assert _until(lambda: worker.rearms >= 3)
    assert 0.1 <= calls[0][0] - started < 0.3                   # before the fault ends, not after it
    argv = calls[0][1]
    assert argv[argv.index("exec") + 1] == "inventory-1" and argv[-4] == "pod-1" and retest.RENEW_SCRIPT in argv
    assert json.loads(argv[-2]) == {"mode": "endpoint_off", "duration_seconds": 0.3}
    state["generation"] = 2                                       # a rollout between the check and the write
    count = len(calls)
    time.sleep(0.2)
    assert len(calls) <= count + 1 and not worker.renewing
    state["fp"] = ("d", 2, ("pod-2",))
    assert _until(lambda: worker.rearm_stopped_by_change)
    worker._stop_hold()


def test_the_renewal_waits_in_the_pod_until_the_fault_is_off(tmp_path):
    """Run the real script with stand-ins. It sleeps until just before the expiry, so it reads the state only a few times."""
    log = tmp_path / "log"
    for name, text in {
        "awk": "exit 0",
        "date": 'case "$*" in "-d 2026-12-17T00:00:05.000Z +%s") echo 105;; "+%s") echo 100;; *) exit 1;; esac',
        "sleep": 'echo "sleep $1" >> "$LOG"',
        "curl": """grep -q "Bearer synthetic" || exit 9
case "$*" in *POST*) echo POST;; *) echo GET;; esac >> "$LOG"
case "$*" in
  *POST*) printf '{"operation_id":"op"}\\n202';;
  *) if [ "$(grep -c GET "$LOG")" -ge 3 ]; then echo '{"mode":"off","expires_at":null}'
     else echo '{"mode":"endpoint_off","operation_id":"a","expires_at":"2026-12-17T00:00:05.000Z","held":0}'; fi;;
esac"""}.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{text}\n")
        (tmp_path / name).chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "LOG": str(log), "CHAOS_OPERATOR_TOKEN": "synthetic"}

    def script(tries):
        log.write_text("")
        return subprocess.run(["sh", "-c", retest.RENEW_SCRIPT, "liveprobe-control", "uid", retest.FAULTS, '{"a":1}', tries],
                              env=env, text=True, capture_output=True)
    assert script("1").returncode != 0 and "POST" not in log.read_text()
    done = script("200")
    assert (done.returncode, done.stdout) == (0, '{"operation_id":"op"}\n202')
    assert log.read_text().splitlines() == ["GET", "sleep 4", "GET", "sleep 0.05", "GET", "POST"]


def test_only_the_endpoint_fault_is_held_longer():
    worker = retest.RetestFaultWorker()
    assert worker._chaos_body(case("F4-02")) == {"mode": "endpoint_off", "duration_seconds": 30}
    for cid in set(retest.CASES) - {"F4-02", "F4-04"}:
        if case(cid)["injection"]["mode"] in real.CHAOS_MODES:
            assert worker._chaos_body(case(cid)) == real.K8sFaultWorker._chaos_body(worker, case(cid))
