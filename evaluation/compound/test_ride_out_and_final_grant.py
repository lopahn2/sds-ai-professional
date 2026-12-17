"""Closing-59: ride out short transport loss in C2/C3 attempts, index a non-cap operator settlement, and the owner's
final C2 B2 off grant ("이번도 실패하면 딱 한번만 더 수정 해보자").

The flow test rebuilds the live shape of 2026-12-13 in scratch: closing-58's rerun-limit block and first grant; off
attempt 4 on the rebound build ends invalid with "Remote end closed connection without response", its fixture
unsettled and its journal present; mark-run then cannot reach the Core DB and the series blocks."""

from datetime import datetime, timezone
import http.client
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import urllib.error

import pytest

from . import columns, liveprobe_arm, operator_policy, series, transport_ride_out as ride
from .artifacts import publish_json
from .fixture_runtime import KubectlError, active_fixture
from .test_b2_build_all_columns import _audit, c2_stopped  # noqa: F401 - c2_stopped is a fixture.
from .test_fair_harness import Clock
from .test_rerun_limit_grant import REASON, c2_rerun_limit  # noqa: F401 - c2_rerun_limit is a fixture.

REMOTE = "Remote end closed connection without response"
DB_DOWN = ("kubectl -n liveprobe-system exec -i: Traceback (most recent call last):\n  File \"/app/.venv/lib/python3.12/"
           "site-packages/sqlalchemy/engine/base.py\", line 149, in __init__\n    self._dbapi_connection = "
           "engine.raw_connection()")
FINAL = "Owner 2026-12-13: 이번도 실패하면 딱 한번만 더 수정 해보자 (final C2 B2 off attempt after the host stall)"
LIMIT = "rerun limit reached for B2-C2d-1"
CREATED = [{"kind": "Service", "namespace": "dev", "name": "shop-db-rw", "uid": "u1"},
           {"kind": "Deployment", "namespace": "dev", "name": "shop-traffic", "uid": "u2"}]
ORIGINAL_API = liveprobe_arm._api
ORIGINAL_AUDIT = operator_policy.audit_activity


# Transport classification and the retry window.

@pytest.mark.parametrize("exc,expected", [
    (http.client.RemoteDisconnected(REMOTE), True), (ConnectionResetError(), True), (TimeoutError(), True),
    (urllib.error.URLError(ConnectionRefusedError()), True), (urllib.error.HTTPError("u", 503, "x", {}, None), True),
    (urllib.error.HTTPError("u", 409, "x", {}, None), False), (subprocess.TimeoutExpired("kubectl", 120), True),
    (KubectlError(DB_DOWN), True), (KubectlError("kubectl -n dev get pod: Error from server (NotFound)"), False),
    (RuntimeError("evaluation product command mark-run failed"), False), (ValueError(REMOTE), False),
    (json.JSONDecodeError("x", "", 0), False)])
def test_transient_classification(exc, expected):
    assert ride.transient(exc) is expected


def flaky(failures, result="ok", exc=None):
    calls = []

    def call(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) <= failures:
            raise exc or http.client.RemoteDisconnected(REMOTE)
        return result
    call.calls = calls
    return call


def test_retry_recovers_within_the_window_and_records_the_outage(tmp_path):
    clock = Clock()
    path = tmp_path / ride.OUTAGE_DIR / "B2-C2d-1-attempt-5.json"
    keeper = ride.RideOut(path, "B2-C2d-1-attempt-5", clock=clock.time, sleep=clock.sleep, deadline=None)
    start = clock.now
    function = flaky(3)
    assert keeper.call("api GET /x", function) == "ok"
    assert len(function.calls) == 4 and clock.now - start == 5 + 10 + 20
    outage, = series.read(path)["outages"]
    assert (outage["call"], outage["retries"], outage["outcome"]) == ("api GET /x", 3, "recovered")
    assert (outage["start"], outage["end"]) == (start, start + 35) and outage["error"].startswith("RemoteDisconnected")


def test_retry_gives_up_after_the_window(tmp_path):
    clock = Clock()
    keeper = ride.RideOut(tmp_path / "o.json", "a", clock=clock.time, sleep=clock.sleep, deadline=None)
    start = clock.now
    function = flaky(100)
    with pytest.raises(http.client.RemoteDisconnected):
        keeper.call("product probe", function)
    assert clock.now - start <= ride.WINDOW_SECONDS and clock.now - start == 5 + 10 + 20 + 40 + 60 + 60 + 60
    assert keeper.outages[-1]["outcome"] == "gave_up"


def test_retry_never_sleeps_past_the_cap_deadline(tmp_path):
    clock = Clock()
    deadline = clock.now + 30
    keeper = ride.RideOut(None, "a", clock=clock.time, sleep=clock.sleep, deadline=lambda: deadline)
    with pytest.raises(http.client.RemoteDisconnected):
        keeper.call("api GET /x", flaky(100))
    assert clock.now < deadline and clock.now == 10_000 + 5 + 10
    # The default provider reads the running fixture's cap deadline.
    token = active_fixture.set(SimpleNamespace(marks={"deadline": 123.0}))
    try:
        assert ride.fixture_deadline() == 123.0
    finally:
        active_fixture.reset(token)
    assert ride.fixture_deadline() is None


def test_non_transient_errors_and_writes_are_not_repeated(tmp_path):
    clock = Clock()
    keeper = ride.RideOut(None, "a", clock=clock.time, sleep=clock.sleep, deadline=None)
    function = flaky(1, exc=ValueError("bad"))
    with pytest.raises(ValueError):
        keeper.call("x", function)
    assert len(function.calls) == 1 and not keeper.outages
    write = flaky(1)
    api = keeper.api(write)
    with pytest.raises(http.client.RemoteDisconnected):
        api("/api/incidents/1/answer", {"a": 1}, before_write=lambda: None)
    assert len(write.calls) == 1
    read = flaky(2)
    assert keeper.api(read)("/api/incidents/1") == "ok" and len(read.calls) == 3
    product = Mock()
    product.cli.side_effect = flaky(1, result={"ok": True})
    proxy = keeper.product(product)
    with pytest.raises(http.client.RemoteDisconnected):
        proxy.cli("end", "--reservation", "r")  # A write: passed through once.
    assert proxy.cli("corpus-epoch", "status") == {"ok": True}
    product.probe.side_effect = flaky(1, result=[1])
    assert proxy.probe("script", 7) == [1] and product.probe.call_count == 2
    assert proxy.evaluation_idle is product.evaluation_idle  # Everything else delegates unchanged.


# Install and restore.

def make_manager(tmp_path, column, run):
    from .test_fair_harness import always
    slot = next(s for s in series.slots("A", 1) if s["scenario"] == (column or "C1") + "c")
    slot = {**slot, "build": {"api": "image"}, "run_cap_seconds": 123}
    if column:
        slot["column"] = column
    manager = series.Series({"run_cap_seconds": 123}, tmp_path, {slot["scenario"]: always(slot["scenario"])},
                            Mock(), run=run, absent=Mock())
    manager._guard = Mock()
    return manager, slot


@pytest.mark.parametrize("column", ["C2", "C3", "C1", None])
@pytest.mark.parametrize("fails", [False, True])
def test_wrappers_are_installed_for_c2_c3_only_and_restored(tmp_path, column, fails):
    seen = []

    def run(_case, _rag, path, **options):
        seen.append((liveprobe_arm._api, operator_policy.audit_activity, options["product"]))
        if fails:
            raise RuntimeError("runner failed")
        return {"settled": True, "marks": {"cleaned": 1}}

    manager, slot = make_manager(tmp_path, column, run)
    manager._run_attempt(manager.registry[slot["scenario"]], slot, tmp_path / "attempt")
    (api, audit, product), = seen
    if column in ("C2", "C3"):
        assert api.ride_out == ride.RIDE_OUT_RULE and audit is not ORIGINAL_AUDIT
        assert isinstance(product, ride.RideOutProduct) and product._product is manager.product
    else:
        assert (api, audit, product) == (ORIGINAL_API, ORIGINAL_AUDIT, manager.product)
    assert liveprobe_arm._api is ORIGINAL_API and operator_policy.audit_activity is ORIGINAL_AUDIT


@pytest.mark.parametrize("column,failures,blocked", [("C2", 2, False), ("C2", 100, True), ("C1", 1, True)])
def test_mark_run_write_rides_out_db_connect_loss_in_c2_c3_only(tmp_path, column, failures, blocked):
    manager, _ = make_manager(tmp_path, None, Mock())
    clock = Clock()
    manager.clock, manager.sleep = clock.time, clock.sleep
    manager.state.update(active_column=column, columns={column: {}})
    manager.product.cli.side_effect = flaky(failures, result={"run_id": "r", "invalid": True},
                                            exc=KubectlError(DB_DOWN))
    if blocked:
        with pytest.raises(RuntimeError, match="mark-run write outcome unverified"):
            manager._write_command("mark-run", "--run-id", "r", "--flag", "invalid")
    else:
        assert manager._write_command("mark-run", "--run-id", "r", "--flag", "invalid")["invalid"] is True
    outages = series.read(tmp_path / "series.json")["columns"][column].get("transport_outages", [])
    assert [row["outcome"] for row in outages] == ([] if column == "C1" else ["gave_up" if blocked else "recovered"])
    assert manager.product.cli.call_count == (1 if column == "C1" else failures + 1 if not blocked else 8)


# The live attempt-4 shape and the resume.

def _transient_mark_run(h, failing):
    cli = h.cli

    def flaky_cli(command, *args):
        if command == "mark-run" and failing():
            raise KubectlError(DB_DOWN)
        return cli(command, *args)
    h.cli = flaky_cli


def _evidence(h, n=4, **changes):
    target = h.out / f"B2-C2d-1-attempt-{n}" / "liveprobe.json"
    receipt = series.read(target)
    verified = datetime.fromtimestamp(h.clock.now + 60, timezone.utc).isoformat()
    evidence = {"run_id": receipt["run_id"], "incident": {"id": receipt["incident_id"], "status": "closed"},
                "original_receipt_sha256": columns.file_hash(target),
                "pre_cleanup": {"uids_and_run_labels_matched": {"present": 1, "already_absent": ["Deployment/shop-traffic"],
                                                                "all_matched": True}},
                "steps": [{"baseline_absence_verified": verified, "objects": 2, "removal": [
                              {**CREATED[1], "before": "absent", "after": "absent"},
                              {**CREATED[0], "before": "matched", "deleted": True, "after": "absent"}]},
                          {"at": verified, "operator_settlement": {"settled": True, "audit_id": 1}},
                          {"at": verified, "journal_retired": True}],
                "reservations": {"reservations": 0, "workload_guards": 0}, "idle": {"idle": True},
                "fixture": {"named_absent": ["Service/shop-db-rw", "Deployment/shop-traffic"],
                            "remaining_run_labelled": [], "matching_children": [], "journal_present": False},
                "verified_at": verified, "receipt_settled": False}
    for key, value in changes.items():
        evidence[key] = value
    path = h.out / "operator-c2" / f"after-cap-b2-off-{n}.json"
    path.parent.mkdir(exist_ok=True)
    publish_json(path, evidence)
    return path


@pytest.fixture(params=[True])
def attempt4_stalled(c2_rerun_limit, request):
    h, cli = c2_rerun_limit
    path = h.out / "series.json"
    cli("--grant-b2-attempt", "--grant-reason", REASON)
    run = h.run

    def stalled(case, rag, out, **kwargs):
        row = run(case, rag, out, **kwargs)
        publish_json(out / "fault-journal.json", {"state": "unrestored", "owner": row["run_id"]})
        return row
    h.run = Mock(side_effect=stalled)
    h.failure = {"invalid_reason": REMOTE, "settled": False, "incident_id": 2052, "created_fixtures": CREATED,
                 "cleanup_error": "compound fixture deletion was not confirmed",
                 "marks": {"start": h.clock.now, "injection": h.clock.now + 1, "deadline": h.clock.now + 10801}}
    db_down = [True]
    _transient_mark_run(h, lambda: db_down[0])
    with pytest.raises(RuntimeError, match="mark-run write outcome unverified"):
        cli("--column", "C2")
    state = series.read(path)
    fourth = state["attempts"][-1]
    assert (fourth["directory"], fourth["status"], fourth["invalid_reason"]) == (
        "B2-C2d-1-attempt-4", "invalidation_pending", REMOTE)
    assert fourth["activity_rule"] == series.ACTIVITY_RULE and fourth["transport_rule"] == ride.RIDE_OUT_RULE
    assert state["status"] == "error" and state["blocked"].startswith("mark-run write outcome unverified")
    assert state["columns"]["C2"]["blocked"] == state["blocked"]
    assert state["settings_restore"] == {"status": "pending", "error": "a fixture still has an unsettled fault journal"}
    assert [row["outcome"] for row in state["columns"]["C2"]["transport_outages"]] == ["gave_up"]
    db_down[0] = False
    (h.out / "B2-C2d-1-attempt-4" / "fault-journal.json").unlink()  # Ops retired the journal.
    if request.param:
        # Without the operator settlement, a resume still refuses exactly as on the host (and confirms mark-run).
        with pytest.raises(RuntimeError, match="fixture settlement remains unconfirmed for B2-C2d-1-attempt-4"):
            cli("--column", "C2")
        assert series.read(path)["attempts"][-1]["status"] == "invalidation_confirmed"
    h.run = Mock(wraps=run)
    return h, cli


@pytest.mark.parametrize("attempt4_stalled", [True, False], indirect=True, ids=["after-refusal", "first-resume"])
def test_operator_cleanup_resume_final_grant_and_attempt_5(attempt4_stalled, monkeypatch):
    h, cli = attempt4_stalled
    path = h.out / "series.json"
    evidence = _evidence(h)
    _audit(h, "B2-C2d-1-attempt-4", "valid")
    with pytest.raises(RuntimeError, match=LIMIT):
        cli("--column", "C2")
    state = series.read(path)
    fourth = state["attempts"][-1]
    assert fourth["status"] == "invalidation_confirmed" and fourth["clock_audit_sha256"]
    assert fourth["operator_cleanup"]["path"] == "operator-c2/after-cap-b2-off-4.json"
    assert fourth["receipt_sha256"] == columns.file_hash(h.out / "B2-C2d-1-attempt-4" / "liveprobe.json")
    assert state["cleaned_at"] >= fourth["operator_cleanup"]["cleaned_at"]
    assert any(e["kind"] == "operator_cleanup_indexed" for e in state["audit"])
    assert (state["status"], state["blocked"]) == ("error", LIMIT)
    assert state["settings_restore"]["status"] == "verified" and not h.run.called
    # A second grant needs the owner's words; a third is always refused.
    with pytest.raises(ValueError, match="already recorded"):
        cli("--grant-b2-attempt", "--grant-reason", "owner wants one more attempt, without the decision text")
    cli("--grant-b2-attempt", "--grant-reason", FINAL)
    granted = series.read(path)
    first, second = granted["b2_attempt_grants"]
    assert second["rule"] == series.FINAL_GRANT_RULE and second["after_attempt"] == "B2-C2d-1-attempt-4"
    event = granted["audit"][-1]
    assert (event["kind"], event["reason"], event["owner_decision"]) == (
        "final_attempt_granted", LIMIT, series.FINAL_GRANT_QUOTE)
    assert granted["status"] == "retryable_error" and "blocked" not in granted
    raw = path.read_bytes()
    with pytest.raises(ValueError, match="requires C2 stopped or blocked|already recorded"):
        cli("--grant-b2-attempt", "--grant-reason", FINAL)
    assert path.read_bytes() == raw
    # The resume re-applies the evaluation profile and dispatches attempt 5 under both wrappers.
    order = []
    monkeypatch.setattr(series, "transition", Mock(side_effect=lambda *a: order.append(("transition", a[-1]))))
    run = h.run
    flaky_status = [True]
    cli_before = h.cli

    def status_once(command, *args):
        if command == "corpus-epoch" and args[:1] == ("status",) and flaky_status[0]:
            flaky_status[0] = False
            raise http.client.RemoteDisconnected(REMOTE)
        return cli_before(command, *args)

    def dispatch(case, rag, out, **kwargs):
        order.append(("run", out.name, kwargs["run_cap"], liveprobe_arm._api is not ORIGINAL_API,
                      operator_policy.audit_activity is not ORIGINAL_AUDIT, type(kwargs["product"]).__name__))
        h.cli = status_once
        try:
            kwargs["product"].cli("corpus-epoch", "status")  # Rides out one dropped connection.
        finally:
            h.cli = cli_before
        return run(case, rag, out, **kwargs)
    h.run = Mock(side_effect=dispatch)
    assert cli("--column", "C2") is None
    assert order == [("transition", "evaluation"),
                     ("run", "B2-C2d-1-attempt-5", series.B2_RUN_CAP_SECONDS, True, True, "RideOutProduct")]
    assert liveprobe_arm._api is ORIGINAL_API and operator_policy.audit_activity is ORIGINAL_AUDIT
    outages = series.read(h.out / ride.OUTAGE_DIR / "B2-C2d-1-attempt-5.json")
    assert [(row["call"], row["outcome"]) for row in outages["outages"]] == [
        ("product cli corpus-epoch", "recovered")]
    _audit(h, "B2-C2d-1-attempt-5")
    order.clear()
    assert cli("--column", "C2") is None  # Indexes attempt 5, then dispatches the on arm.
    state = series.read(path)
    fifth = next(row for row in state["attempts"] if row["directory"] == "B2-C2d-1-attempt-5")
    binding = state["columns"]["C2"]["b2_build"]
    assert fifth["valid"] is True and fifth["build"] == binding["new_build"]
    assert fifth["run_cap_seconds"] == series.B2_RUN_CAP_SECONDS
    assert (fifth["activity_rule"], fifth["transport_rule"]) == (series.ACTIVITY_RULE, ride.RIDE_OUT_RULE)
    sidecar = h.out / ride.OUTAGE_DIR / "B2-C2d-1-attempt-5.json"
    assert fifth["transport_outages"] == {"path": "transport-outages/B2-C2d-1-attempt-5.json",
                                          "sha256": columns.file_hash(sidecar)}
    assert order[0][1] == "B2-C2d-2-attempt-1"
    indexed = next(row for row in state["attempts"] if row["directory"] == "B2-C2d-1-attempt-4")
    assert columns.verified_operator_cleanup(h.out, indexed) == fourth["operator_cleanup"]["cleaned_at"]
    assert evidence.is_file()


@pytest.mark.parametrize("defect", ["missing_object", "wrong_incident", "no_uid_proof", "uid_count", "removal_missing",
                                    "removal_present", "removal_other_uid", "journal_present",
                                    "not_settled_by_operator", "journal_not_retired", "receipt_changed", "early"])
def test_invalid_operator_cleanup_is_refused(attempt4_stalled, defect):
    h, cli = attempt4_stalled
    path = h.out / "series.json"
    _audit(h, "B2-C2d-1-attempt-4", "valid")
    changes = {}
    if defect == "missing_object":
        changes["fixture"] = {"named_absent": ["Service/shop-db-rw"], "remaining_run_labelled": [],
                              "matching_children": [], "journal_present": False}
    elif defect == "wrong_incident":
        changes["incident"] = {"id": 2053}
    elif defect == "no_uid_proof":
        changes["pre_cleanup"] = {"uids_and_run_labels_matched": {"present": 1, "already_absent": ["x"],
                                                                  "all_matched": False}}
    elif defect == "uid_count":
        changes["pre_cleanup"] = {"uids_and_run_labels_matched": {"present": 1, "all_matched": True}}
    elif defect.startswith("removal_"):
        row = {**CREATED[0], "before": "matched", "after": "absent"}
        if defect == "removal_present":
            row["after"] = "present"
        elif defect == "removal_other_uid":
            row["uid"] = "other"
        rows = [{**CREATED[1], "before": "absent", "after": "absent"}] + ([] if defect == "removal_missing" else [row])
        changes["steps"] = [{"baseline_absence_verified": "x", "removal": rows},
                            {"operator_settlement": {"settled": True}}, {"journal_retired": True}]
    elif defect == "not_settled_by_operator":
        changes["steps"] = [{"journal_retired": True}]
    elif defect == "journal_not_retired":
        changes["steps"] = [{"operator_settlement": {"settled": True}}]
    elif defect == "receipt_changed":
        changes["original_receipt_sha256"] = "0" * 64
    elif defect == "early":
        changes["verified_at"] = datetime.fromtimestamp(1, timezone.utc).isoformat()
    _evidence(h, **changes)
    if defect == "journal_present":
        publish_json(h.out / "B2-C2d-1-attempt-4" / "fault-journal.json", {"state": "unrestored"})
    with pytest.raises(ValueError, match="B2 operator settlement evidence differs|B2 settlement time differs"):
        cli("--column", "C2")
    state = series.read(path)
    assert "operator_cleanup" not in state["attempts"][-1] and state["blocked"].startswith("mark-run write")
    assert not h.run.called


def test_c1_style_uid_flag_is_accepted_with_removal_rows(attempt4_stalled):
    h, cli = attempt4_stalled
    _audit(h, "B2-C2d-1-attempt-4", "invalid")
    _evidence(h, pre_cleanup={"all_2_uids_and_run_labels_matched": True})
    with pytest.raises(RuntimeError, match=LIMIT):
        cli("--column", "C2")
    assert series.read(h.out / "series.json")["attempts"][-1]["operator_cleanup"]


def test_final_grant_refused_when_the_granted_attempt_was_valid_or_for_c3(attempt4_stalled):
    h, cli = attempt4_stalled
    path = h.out / "series.json"
    _evidence(h)
    _audit(h, "B2-C2d-1-attempt-4", "valid")
    with pytest.raises(RuntimeError, match=LIMIT):
        cli("--column", "C2")
    state = series.read(path)
    state["attempts"][-1]["valid"] = True
    publish_json(path, state)
    raw = path.read_bytes()
    with pytest.raises(ValueError, match="incomplete C2 B2 off slot"):
        cli("--grant-b2-attempt", "--grant-reason", FINAL)
    assert path.read_bytes() == raw
    state["attempts"][-1]["valid"] = False
    state["attempts"][-1]["status"] = "invalidation_pending"
    publish_json(path, state)
    with pytest.raises(ValueError, match="first granted attempt to have ended invalid"):
        cli("--grant-b2-attempt", "--grant-reason", FINAL)
    assert series.FINAL_GRANT_COLUMNS == ("C2",)


# Computed at main 944844d, before closing-59; the 17 frozen control modules must stay byte-identical.
CONTROL_FINGERPRINT = "af4220676a689f5b6e8056f8a5fcc31383edeea1df5386e6d1f5a9dca0054702"


def test_control_modules_are_unchanged():
    assert columns.control_fingerprint() == CONTROL_FINGERPRINT
    directory = Path(columns.__file__).resolve().parent
    for module in columns.CONTROL_MODULES:
        head = subprocess.run(["git", "show", f"HEAD:evaluation/compound/{module}"], cwd=directory,
                              capture_output=True, check=False)
        if head.returncode == 0:
            assert head.stdout == (directory / module).read_bytes(), module
