"""Run fair evaluation phases with a JSON specification.

The specification provides epoch_id, images (named pod selectors and containers),
runner_releases (paths), and scenario_modules (case-author modules). The d fixtures
also require fixture_images (the Shopfront manifest pins). Optional seed,
observe_seconds, timeout_seconds, run_cap_seconds (at most four hours from
injection), fence_margin_seconds (default 120), and slot_timing (slot ID to
milestone offsets) fix timing before the series starts. All phases share one
output directory.
"""

import argparse
from contextlib import contextmanager, nullcontext
from functools import partial
import getpass
import json
import math
from pathlib import Path
import re
import signal
import subprocess
from subprocess import TimeoutExpired
from tempfile import NamedTemporaryFile
import time

from evaluation.harness.fence import host_fence, require_host_fence

from .common_grader import only_insufficient_observations, verified
from . import clock_audit
from .artifacts import clean_text, publish_json, write_json
from .b2_epoch import EPOCH_KEY, current_rows, epoch_base, row_digest
from .b2_off_cap import raised_attempts, record_off_cap
from .columns import (COLUMNS, STEPS, bind_control, column_cases, completed_prefix, confirmed_cleanup, control_fingerprint, copy_evidence,
                      evidence_hashes, passing_control, read, spec_group, verify_attempts)
from .columns import (R1_CONTROL, R1_DOCUMENTS, R1_HARNESS, R2_BINDING, R2_HARNESS, R2_SUMMARY_ARCHIVE,
                      b2_audit_hashes, inspect_copy, control_paths, control_slot, file_hash,
                      definition_fingerprint, replaced_attempt, replacement_inputs, reproduction_for_control,
                      reproduction_history, verify_retry_checkpoint, verify_revision_control)
from .columns import (B2_BUILD_PATTERN, b2_attempt_build, b2_bindings, b2_build_files, b2_stage,
                      measured_cap, operator_cleanup, verified_operator_cleanup, verify_b2_build)
from . import operator_policy
from .copy_namespace import COPY_NAMESPACE
from .eval_settings_profile import transition, verify_state
from .fair_run import SafetyStop, absence, run_live
from .fixture_runtime import DEFAULT_OFFSETS
from .liveprobe_arm import DEFAULT_FENCE_MARGIN_SECONDS, KUBE, NS, k
from .node_log_guard import live_node_log_guard
from .operator_policy import DEFAULT_RUN_CAP_SECONDS, LIVEPROBE_STRANDED, UNRECOVERED_WITHIN_CAP
from .preflight import active_runner_releases, LogShipperError, ProductNotIdle, RetryableRead, RUNTIME_ROLES, digest, expected_counts, freeze_inputs, inspect_pods, phase_zero, runner_set
from .product_cli import PREFIX, Product
from .read_effects import READ_EFFECT_RULE, read_effects, rule_record as read_effect_rule_record
from . import c3_grading, c3_retry
from .scenario_registry import case_revision, load_registry
from .strategy_hints import HINT_RULE, rule_record as hint_rule_record, strategy_hints
from .transport_ride_out import OUTAGE_DIR, RIDE_OUT_RULE, RideOut, ride_out_transport

CONTROL_RETRY = "awaiting_control_retry"
B2_RUN_CAP_SECONDS = 10800
GAP = 360
MAX_ATTEMPTS = 3
CASES = {"A": ("C1c", "C2c", "C3c"), "B1": ("C1", "C2", "C3"), "B2": ("C1d", "C2d", "C3d")}
B2_ORDER = ("off", "on")
PHASES = ("0", "A", "B1", "freeze", "B2")
SAFETY_STOP = "operator_safety_stop"
SMOKES = {"runner_e2e", "log_stores", "redaction", "detection", "rag_off", "rag_on",
          "verified_resolution", "c3_admission", "previous_fixture_exclusion"}

IDLE_CHECK = Path(__file__).resolve().parents[2] / "scripts" / "rollback-idle-check.sh"
NO_WORKLOAD_GUARDS = """
import json
from sqlalchemy import select
from app import db
from app.config import get_settings
from app.models import Setting
db.init_db(get_settings().sqlalchemy_url())
with db.session() as session:
    print(json.dumps(session.scalar(select(Setting.key).where(Setting.key.startswith("evalq:")).limit(1)) is None))
"""


ACTIVITY_RULE = "closing-57-owner-aware-rollbacks"
OWNER_AWARE_COLUMNS = ("C2", "C3")  # Closing-57: never C1, whose control and results stay as recorded.
COMMAND_EVENTS = ("command_rolled_back", "command_cancelled")


def owner_aware_audit(original):
    """Wrap operator_policy.audit_activity so that a LiveProbe-owned command's rollback or cancel is not operator activity.

    Closing-57 (incident 2051): the product emits command_rolled_back with actor liveprobe for operator and plan
    rollbacks alike, and the frozen audit counts every one. Operators can only roll back or cancel the commands that
    GET /api/incidents/{iid}/commands lists (CommandService.list excludes liveprobe-ai and plan-owned ones), so a row is
    dropped only when its event's command is positively absent from that list. Any unreadable input keeps the row."""

    def audit(api, iid, activity):
        rows = original(api, iid, activity)
        try:
            items = api(f"/api/incidents/{iid}/commands")["items"]
            operator_owned = set()
            for item in items:
                if type(item.get("id")) is not int:
                    return rows
                operator_owned.add(item["id"])
            owners = {}
            since = 0
            while True:
                events = api(f"/api/incidents/{iid}/events?since={since}")["events"]
                for event in events:
                    if event["kind"] in COMMAND_EVENTS:
                        command_id = (event.get("detail") or {}).get("command_id")
                        owners[(event["kind"], event["actor"], event["seq"])] = command_id
                if len(events) < 500:
                    break
                since = events[-1]["seq"]
        except Exception:  # noqa: BLE001 - fail closed: the frozen audit's rows stand.
            return rows

        def liveprobe_owned(row):
            if row.get("kind") not in COMMAND_EVENTS:
                return False
            command_id = owners.get((row["kind"], row.get("actor"), row.get("id")))
            return type(command_id) is int and command_id not in operator_owned

        return [row for row in rows if not liveprobe_owned(row)]

    audit.activity_rule = ACTIVITY_RULE
    return audit


@contextmanager
def owner_aware_rollbacks(column, *, active=None):
    """Install the owner-aware audit for one C2 or C3 attempt; restore the frozen function afterwards.

    `active` (C4, 2026-12-15) overrides the column test; None keeps the C2/C3 rule unchanged."""
    if not (column in OWNER_AWARE_COLUMNS if active is None else active):
        yield False
        return
    original = operator_policy.audit_activity
    operator_policy.audit_activity = owner_aware_audit(original)
    try:
        yield True
    finally:
        operator_policy.audit_activity = original


def remaining_attempts(prior, audited, granted=0):
    retries = sum(row.get("invalid_reason") == "clock_audit_invalid" for row in prior) if audited else 0
    return MAX_ATTEMPTS - len(prior) + retries + granted


def granted_attempts(state, slot_id):
    """Owner-authorized extra chargeable attempts recorded by --grant-b2-attempt (alias --grant-c1-b2-attempt).

    Closing-60: a grant made after a row that a B2 epoch retired is not carried into the new epoch's budget.
    Closing-62: an owner cap raise of the slot's current epoch (b2_off_caps) sets an absolute cap; live grants
    and the raise are not added together."""
    retired = {row["directory"] for row in state["attempts"] if EPOCH_KEY in row}
    grants = sum(row.get("slot_id") == slot_id and row.get("after_attempt") not in retired
                 for row in state.get("b2_attempt_grants", []))
    # Closing-62: the raised cap is absolute. Closing-68: so is the owner's C3 A cap.
    return max(grants, raised_attempts(state, slot_id, MAX_ATTEMPTS),
               c3_retry.raised_attempts(state, slot_id, MAX_ATTEMPTS))


GRANT_SLOT = "B2-C1d-1"
RERUN_LIMIT = "rerun limit reached for "  # _run_slot's exhausted-budget block; closing-58 grants after it.
MAX_GRANTS = 1  # The owner approved exactly one extra C1 B2 off attempt (2026-12-11); closing-54: one per column.
# Closing-59: the owner's one further C2 B2 off attempt after the granted attempt 4 failed (2026-12-13).
FINAL_GRANT_QUOTE = "이번도 실패하면 딱 한번만 더 수정 해보자"
FINAL_GRANT_COLUMNS = ("C2",)
FINAL_GRANT_RULE = "closing-59-final-grant"


def b2_off_slot(column):
    return f"B2-{CASES['B2'][COLUMNS.index(column)]}-1"


def audited_column(state, column):
    """Whether a column's B2 runs pause for the clock audit.

    C1 keeps its revision-2 rule (the F7 retry archive). Closing-54 (2026-12-12): C2 and C3 audit every B2 run once their
    F7 verdict is eligible, as C1 did, so the same clock-step check covers all columns."""
    entry = state.get("columns", {}).get(column, {})
    if column == "C1":
        return f"copy-test-C1/{R2_SUMMARY_ARCHIVE}" in entry.get("f7_sha256", {})
    enabled = any(row.get("column") == column for row in state.get("b2_audit_columns", []))
    return column in COLUMNS and enabled and entry.get("copy_verdict") == "eligible"


def enable_b2_audit(out, spec, column, reason, *, clock=time.time, user=None):
    """Record that a later column's B2 runs pause for the clock audit, as C1's do (closing-54, 2026-12-12).

    Opt-in per column and only before that column's first B2 attempt, so existing checkpoints keep their behaviour."""
    require_host_fence()
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("audit reason must be 10-500 characters")
    if column not in COLUMNS[1:]:
        raise ValueError("B2 audits can be enabled for C2 or C3 only")
    checkpoint = out / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    if any(row.get("column") == column for row in state.get("b2_audit_columns", [])):
        raise ValueError(f"B2 audits are already enabled for {column}")
    if any(row.get("phase") == "B2" and row.get("column") == column for row in state["attempts"]):
        raise ValueError(f"{column} B2 has already started")
    record = {"column": column, "at": clock(), "by": user or getpass.getuser(), "reason": reason}
    state.setdefault("b2_audit_columns", []).append(record)
    publish_json(checkpoint, state)
    return record


def grant_c1_b2_attempt(out, spec, reason, *, clock=time.time, user=None):
    """Record the single owner-authorized extra B2 off attempt of the active column once its off budget is exhausted.

    The caller holds the host fence. Allowed only while the active column (C1, C2 or C3; closing-56) is stopped or
    blocked at B2 before any prepared clear, with no valid off attempt, every off attempt indexed, and the budget spent
    under the same rule `_run_slot` applies.

    Closing-58: for C2 and C3, the exhausted-budget block that `_run_slot` records on resume ("rerun limit reached
    for <off slot>", status error) is also a grant state. There the grant clears that block, audits the clear, and
    leaves the series resumable (status retryable_error with the verified baseline kept) so that the next --column run
    re-applies the evaluation profile from settings_restore before it dispatches the granted attempt.

    Closing-59: for C2 only, one second grant beyond MAX_GRANTS when the first grant's attempt ended invalid and the
    reason quotes the owner's decision (FINAL_GRANT_QUOTE). It records a final_attempt_granted audit event. A third
    grant is always refused."""
    require_host_fence()
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("grant reason must be 10-500 characters")
    checkpoint = out / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    column = state.get("active_column")
    slot_id = b2_off_slot(column) if column in COLUMNS else None
    limit = f"{RERUN_LIMIT}{slot_id}"
    exhausted = (column in COLUMNS[1:] and state.get("status") == "error" and state.get("blocked") == limit
                 and state["columns"].get(column, {}).get("blocked") == limit)
    if column not in COLUMNS or (state.get("status") not in ("safety_stop", "product_defect") and not exhausted):
        raise ValueError(f"an attempt grant requires {column or 'C1'} stopped or blocked at B2")
    if state.get("pending_b2_build"):
        raise ValueError("an attempt grant must precede the prepared clear")
    grants = [row for row in state.get("b2_attempt_grants", []) if row.get("slot_id") == slot_id]
    final = len(grants) == MAX_GRANTS and column in FINAL_GRANT_COLUMNS and FINAL_GRANT_QUOTE in reason
    if len(grants) >= MAX_GRANTS and not final:
        raise ValueError(f"the owner-approved {column} B2 attempt grant is already recorded")
    prior = [row for row in current_rows(state["attempts"]) if row["slot_id"] == slot_id]
    if not prior or any(row.get("valid") for row in prior):
        raise ValueError(f"an attempt grant requires an incomplete {column} B2 off slot")
    if any(row.get("phase") == "B2" and row.get("column") == column and row.get("valid")
           for row in current_rows(state["attempts"])):
        raise ValueError(f"a valid {column} B2 arm already exists")
    if remaining_attempts(prior, audited_column(state, column), granted_attempts(state, slot_id)) > 0:
        raise ValueError(f"{column} B2 off attempts remain; no grant needed")
    latest = prior[-1]["directory"]
    if not (out / latest / "liveprobe.json").is_file():
        raise ValueError(f"missing receipt for {latest}")
    grant = {"slot_id": slot_id, "after_attempt": latest, "at": clock(),
             "by": user or getpass.getuser(), "reason": reason}
    if final:
        _check_final_grant(out, prior, grants[0], column)
        grant["rule"] = FINAL_GRANT_RULE
    if exhausted:
        _check_exhausted_off_slot(out, state, column, slot_id, prior)
    if final:
        # Closing-59: a distinct event for the owner's last C2 B2 off attempt, in every grant state.
        state.setdefault("audit", []).append({"kind": "final_attempt_granted", "at": grant["at"], "slot_id": slot_id,
                                              "after_attempt": latest, "stopped_attempt": latest,
                                              "reason": state.get("blocked") or state.get("status"),
                                              "owner_decision": FINAL_GRANT_QUOTE})
    elif exhausted:
        # Closing-58: one atomic publish records the grant, audits the clear and leaves the series resumable.
        state.setdefault("audit", []).append({"kind": "rerun_limit_granted", "at": grant["at"], "slot_id": slot_id,
                                              "after_attempt": latest, "stopped_attempt": latest, "reason": limit})
    if exhausted:
        state.pop("blocked")
        state.pop("error", None)
        del state["columns"][column]["blocked"]
        state["status"] = "retryable_error"  # _resume_evaluation re-applies the evaluation profile, then clears it.
    state.setdefault("b2_attempt_grants", []).append(grant)
    publish_json(checkpoint, state)
    return grant


def _check_final_grant(out, prior, first, column):
    """Closing-59: the second grant needs the first grant's attempt indexed, settled and invalid."""
    number = int(first["after_attempt"].rsplit("-", 1)[1]) + 1
    granted = next((row for row in prior if row.get("attempt") == number), None)
    if (granted is None or granted.get("directory") != f"{first['slot_id']}-attempt-{number}"
            or granted.get("valid") is not False or granted.get("status") not in (None, "invalidation_confirmed")
            or prior[-1] is not granted):
        raise ValueError(f"a final {column} B2 grant requires the first granted attempt to have ended invalid")
    if "operator_cleanup" in granted:
        verified_operator_cleanup(out, granted)
    elif read(out / granted["directory"] / "liveprobe.json").get("settled") is not True:
        raise ValueError(f"a final {column} B2 grant requires the first granted attempt settled")


def _check_exhausted_off_slot(out, state, column, slot_id, prior):
    """Closing-58: the rerun-limit grant needs every off attempt indexed, settled and audited, and a verified baseline."""
    if (state.get("awaiting_clock_audit") or state.get("awaiting_receipt_sha256") or state.get("cap_invalidation")
            or any(row.get("status") == "invalidation_pending" for row in state["attempts"])):
        raise ValueError(f"an attempt grant requires every {column} B2 off attempt indexed")
    audited = audited_column(state, column)
    for number, row in enumerate(prior, 1):
        directory = f"{slot_id}-attempt-{number}"
        if (row.get("column") != column or row.get("phase") != "B2" or row.get("rag") != "off"
                or row.get("attempt") != number or row.get("directory") != directory
                or row.get("valid") is not False or (audited and not row.get("clock_audit_sha256"))):
            raise ValueError(f"an attempt grant requires every {column} B2 off attempt indexed")
        if not (out / directory / "liveprobe.json").is_file():
            raise ValueError(f"missing receipt for {directory}")
        if "operator_cleanup" in row:
            verified_operator_cleanup(out, row)  # Closing-59: a non-cap row settled by the operator.
    if (out / f"{slot_id}-attempt-{len(prior) + 1}").exists():
        raise ValueError(f"an attempt grant requires every {column} B2 off attempt indexed")
    restoration = state.get("settings_restore") or {}
    if restoration.get("status") != "verified" or restoration.get("verification", {}).get("profile") != "baseline":
        raise ValueError("an attempt grant after the rerun limit requires a verified baseline")


def raise_b2_off_cap(out, spec, reason, *, clock=time.time, user=None):
    """Closing-62: record the owner's raised B2 off-attempt cap for the active C2 or C3 column (see b2_off_cap)."""
    require_host_fence()
    checkpoint = out / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    column = state.get("active_column")
    slot_id = b2_off_slot(column) if column in COLUMNS else None
    record = record_off_cap(state, column=column, slot_id=slot_id, base=MAX_ATTEMPTS, reason=reason, clock=clock,
                            user=user)
    publish_json(checkpoint, state)
    return record


# Closing-63 (owner, 2026-12-14 about 00:50 KST): "... 하네스에서 막고있어서 라이브프로브가 진행하지 못한게 있는지 계속
# 점검하고 수정해서 재시도하라 ...". A product fix after an operator-settled C2/C3 B2 off attempt needs a B2 build change,
# but that series is blocked in `error`, its resume restores the baseline through the old build's profile (which no
# longer matches the serving images) and the clear accepts only a safety-stopped boundary.
BOUNDARY_QUOTE = "수정해서 재시도하라"
BOUNDARY_RULE = "closing-63-operator-settled-boundary"
BOUNDARY_EVENT = "b2_boundary_stopped"


def _own_cleanup_blocks(directory):
    return (f"cleanup unverified for {directory}", f"cleanup or write outcome unverified for {directory}")


def stop_at_operator_settled_boundary(out, spec, reason, *, kube, product, clock=time.time, user=None,
                                      idle=lambda product: require_product_idle(product)):
    """Record a planner stop at the B2 off boundary after an operator-settled C2/C3 off attempt (closing-63).

    Fail closed unless: the reason quotes the owner; the active column is C2 or C3, audited, F7-eligible, before B2
    completion and not carried; the series is `error`, blocked only by the latest row's own cleanup block; the latest
    row is the current epoch's off row, invalid and invalidation-confirmed, neither a cap outcome, stranded, a safety
    stop nor a clock retry; its operator settlement evidence passes columns.operator_cleanup; its clock decision is
    recorded; no audit pause, slot wait, prepared build, cap invalidation, dispatch or fault journal remains; and the
    serving baseline matches the staged B2 build's captured profile (the next stage, as the prepared clear uses it).

    Effect, in one publish: the row gets operator_cleanup, receipt_sha256 and clock_audit_sha256 as the closing-59
    resume and _run_slot would attach them; settings_restore is the staged baseline verification; the series is
    safety-stopped at the boundary (b2_boundary_stop), so the documented prepared clear, rebind and resume follow."""
    require_host_fence()
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("boundary reason must be 10-500 characters")
    if BOUNDARY_QUOTE not in reason:
        raise ValueError(f"the boundary reason must quote the owner's decision: {BOUNDARY_QUOTE}")
    checkpoint = out / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    column = state.get("active_column")
    entry = state.get("columns", {}).get(column, {}) if column in OWNER_AWARE_COLUMNS else {}
    if (not entry or not audited_column(state, column) or entry.get("completed") != list(STEPS[:-1])
            or entry.get("copy_verdict") != "eligible" or entry.get("source_dir")):
        raise ValueError("a boundary stop requires an active, audited C2 or C3 B2 column")
    attempts = state["attempts"]
    last = attempts[-1] if attempts else {}
    rows = current_rows([row for row in attempts if row.get("phase") == "B2" and row.get("column") == column])
    directory = last.get("directory")
    if (not rows or rows[-1] is not last or last.get("slot_id") != b2_off_slot(column) or last.get("rag") != "off"
            or last.get("valid") is not False or last.get("status") != "invalidation_confirmed"
            or last.get("outcome") == UNRECOVERED_WITHIN_CAP
            or last.get("invalid_reason") in (LIVEPROBE_STRANDED, SAFETY_STOP, "clock_audit_invalid")
            or "stopped_receipt_sha256" in last):
        raise ValueError("a boundary stop requires an operator-settled invalid B2 off attempt last")
    blocked = state.get("blocked")
    # The same blocks _resume_operator_cleanups clears: the row's cleanup block or the last row's mark-run write.
    own = blocked in _own_cleanup_blocks(directory) or str(blocked).startswith("mark-run write outcome unverified")
    if state.get("status") != "error" or not own or entry.get("blocked") != blocked:
        raise ValueError("a boundary stop requires the series blocked by that attempt's cleanup")
    if (state.get("awaiting_clock_audit") or state.get("awaiting_receipt_sha256") or state.get("b2_slot_wait")
            or state.get("pending_b2_build") or state.get("cap_invalidation")
            or any(row.get("status") == "invalidation_pending" for row in attempts)):
        raise ValueError("a boundary stop requires every B2 attempt indexed")
    target = out / directory / "liveprobe.json"
    following = f"{last['slot_id']}-attempt-{last['attempt'] + 1}"
    if ((target.parent / "ready.json").exists() or (out / following).exists() or any(out.glob("*/fault-journal.json"))):
        raise ValueError("a boundary stop requires no dispatch or fault journal")
    if not (out / f"operator-{column.lower()}" / f"after-cap-b2-off-{last['attempt']}.json").is_file():
        raise ValueError("a boundary stop requires the operator settlement evidence")
    if "operator_cleanup" in last:
        verified_operator_cleanup(out, last)
        cleanup = last["operator_cleanup"]
    else:
        cleanup = operator_cleanup(out, last)
    receipt = file_hash(target)
    if last.get("receipt_sha256", receipt) != receipt:
        raise ValueError("operator-settled receipt differs")
    hashes = {}
    if clock_audit.lookup(out, target, hashes) is None:
        raise ValueError("a boundary stop requires the attempt's clock decision")
    if last.get("clock_audit_sha256", hashes) != hashes:
        raise ValueError("indexed B2 audit hash differs")
    stage = out / b2_stage(len(b2_bindings(entry)), column)
    profile = read(stage / "profile-state.json")
    targets = read(stage / "source-spec.json")["images"]
    if (profile["evaluation_settings_baseline"] != spec.get("evaluation_settings_baseline")
            or any(profile["images"][role] != targets[role] for role in RUNTIME_ROLES)):
        raise ValueError("staged settings profile differs")
    idle(product)  # verify_state's baseline check does not cover idleness (review note, closing-63).
    verification = verify_state(kube, product, profile, "baseline")
    now = clock()
    last.update(operator_cleanup=cleanup, receipt_sha256=receipt, clock_audit_sha256=hashes)
    state["cleaned_at"] = max(state.get("cleaned_at") or 0, cleanup["cleaned_at"])
    state["settings_restore"] = {"status": "verified", "verification": verification, "verified_at": now,
                                 "staged_profile": str(stage.relative_to(out))}
    state["b2_boundary_stop"] = {"column": column, "stopped_attempt": directory, "next": following, "at": now,
                                 "by": user or getpass.getuser(), "reason": reason, "rule": BOUNDARY_RULE}
    state.setdefault("audit", []).append({"kind": BOUNDARY_EVENT, "at": now, "stopped_attempt": directory,
                                          "reason": reason, "blocked": blocked, "rule": BOUNDARY_RULE,
                                          "operator_cleanup": cleanup["path"]})
    state.update(status="safety_stop", blocked=SAFETY_STOP)
    state.pop("error", None)
    entry["blocked"] = SAFETY_STOP
    publish_json(checkpoint, state)
    return state["b2_boundary_stop"]


# Closing-60 (owner, 2026-12-13 about 22:50 KST): rerun both C2 B2 arms under the strategy hints.
RESTART_QUOTE = "지금 힌트 넣고 C2 B2 재실행"
RESTART_COLUMNS = ("C2",)
RESTART_EVENT = "b2_restarted_under_hints"


def hinted_attempt(column, phase, entry):
    """Closing-60: C2 B2 attempts once the hint epoch is recorded; never C1.

    The six closing-60 hints are database-failover specific and never reach C3. Closing-68 (owner, 2026-12-14): C3 A,
    B1 and B2 attempts run under the C3 hint set once columns.C3.hint_rule records it (c3_retry.record_retry)."""
    if column == c3_retry.COLUMN:
        return c3_retry.hinted(column, phase, entry)
    return column == "C2" and phase == "B2" and any(epoch.get("rule") == HINT_RULE
                                                     for epoch in entry.get("b2_epochs", ()))


def hint_set(column):
    """The strategy_hints arguments for a column: the C3 set for C3 (closing-68), the closing-60 set otherwise."""
    if column == c3_retry.COLUMN:
        return {"hints": c3_retry.STRATEGY_HINTS, "rule": c3_retry.HINT_RULE}
    return {}


def c3_continue(out, spec, reason, *, clock=time.time, user=None):
    """Closing-72: record the owner's C3 continue decision (see c3_retry.record_continue) in one atomic publish."""
    require_host_fence()
    checkpoint = out / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    record = c3_retry.record_continue(state, reason=reason, clock=clock, user=user)
    publish_json(checkpoint, state)
    return record


def retry_c3_under_hints(out, spec, reason, *, clock=time.time, user=None):
    """Closing-68: record the owner's C3 retry under hints (see c3_retry.record_retry) in one atomic publish."""
    require_host_fence()
    checkpoint = out / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    record = c3_retry.record_retry(state, reason=reason, clock=clock, user=user)
    publish_json(checkpoint, state)
    return record


def restart_b2_under_hints(out, spec, reason, *, clock=time.time, user=None):
    """Restart the active column's B2 (off, then on) under the closing-60 hint rule, in one atomic publish.

    Fail closed unless: the active column is C2 and not yet restarted; its B2 boundary is audited and F7-eligible; no
    on attempt is valid; every B2 row is indexed, settled, invalidated where it had a product run and clock-audited
    (a safety-stopped row's pending audit is indexed here, from the decision file bound to its stopped receipt); no
    dispatch, fixture journal, cap invalidation or prepared build remains; the series is safety-stopped with a verified
    baseline and the SAFETY_STOP request is gone.

    Effect: columns.C2.b2_epochs records epoch 1 after the last B2 row; every earlier B2 row is retired (EPOCH_KEY),
    never deleted, so it stays listed and hashed; both arms get a fresh budget of MAX_ATTEMPTS without carried grants;
    columns.C2.hint_rule is recorded; the safety-stop block is cleared with a b2_restarted_under_hints audit event; and
    the series is left retryable with the verified baseline, so the next --column C2 re-applies the evaluation profile
    and dispatches the next off attempt (numbering stays monotonic)."""
    require_host_fence()
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("restart reason must be 10-500 characters")
    if RESTART_QUOTE not in reason:
        raise ValueError(f"the restart reason must quote the owner's decision: {RESTART_QUOTE}")
    checkpoint = out / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    column = state.get("active_column")
    if column not in RESTART_COLUMNS:
        raise ValueError(f"a B2 restart under the hint rule is allowed for {', '.join(RESTART_COLUMNS)} only")
    entry = state["columns"][column]
    if entry.get("b2_epochs"):
        raise ValueError(f"{column} B2 was already restarted under the hint rule")
    if (entry.get("completed") != list(STEPS[:-1]) or entry.get("copy_verdict") != "eligible"
            or not audited_column(state, column) or entry.get("source_dir")
            or any(later in state["columns"] for later in COLUMNS[COLUMNS.index(column) + 1:])):
        raise ValueError(f"a restart requires an audited, eligible {column} B2 boundary")
    if (out / "SAFETY_STOP").exists():
        raise ValueError("remove the SAFETY_STOP request before the restart")
    if (state.get("status") != "safety_stop" or state.get("blocked") != SAFETY_STOP
            or entry.get("blocked") != SAFETY_STOP):
        raise ValueError(f"a restart requires a safety-stopped {column} B2")
    restoration = state.get("settings_restore") or {}
    if restoration.get("status") != "verified" or restoration.get("verification", {}).get("profile") != "baseline":
        raise ValueError("a restart requires a verified baseline")
    if (state.get("pending_b2_build") or state.get("cap_invalidation") or state.get("awaiting_receipt_sha256")
            or any(row.get("status") == "invalidation_pending" for row in state["attempts"])):
        raise ValueError(f"a restart requires every {column} B2 attempt indexed and settled")
    off, on = (b2_off_slot(column), b2_off_slot(column)[:-1] + "2")
    rows = [row for row in state["attempts"] if row.get("phase") == "B2" and row.get("column") == column]
    if not rows or rows[-1]["phase"] != "B2" or state["attempts"][-1] is not rows[-1]:
        raise ValueError(f"a restart requires a stopped {column} B2 attempt")
    if any(row["slot_id"] == on and row.get("valid") for row in rows):
        raise ValueError(f"a valid {column} B2 on attempt exists")
    if (any(out.glob("*/fault-journal.json")) or any(out.glob(f"B2-{column}d-*-attempt-*/ready.json"))
            or {p.name for p in out.glob(f"B2-{column}d-*-attempt-*")} != {row["directory"] for row in rows}):
        raise ValueError(f"a restart requires no pending {column} B2 dispatch, fixture or journal")
    paused = state.get("awaiting_clock_audit")
    if paused not in (None, rows[-1]["directory"]):
        raise ValueError(f"a restart requires every {column} B2 attempt indexed and settled")
    counts = {off: 0, on: 0}
    for row in rows:
        slot_id = row.get("slot_id")
        if slot_id not in counts:
            raise ValueError(f"unexpected {column} B2 slot {slot_id}")
        counts[slot_id] += 1
        target = out / row["directory"] / "liveprobe.json"
        if (row.get("attempt") != counts[slot_id] or row["directory"] != f"{slot_id}-attempt-{counts[slot_id]}"
                or row.get("status") not in (None, "invalidation_confirmed") or not target.is_file()):
            raise ValueError(f"a restart requires every {column} B2 attempt indexed and settled")
        if "operator_cleanup" in row:
            verified_operator_cleanup(out, row)
        elif read(target).get("settled") is not True:
            raise ValueError(f"fixture settlement remains unconfirmed for {row['directory']}")
        if "clock_audit_sha256" not in row:
            pinned = row.get("stopped_receipt_sha256")
            if pinned is None or row is not rows[-1]:
                raise ValueError(f"{row['directory']} has no clock audit")
            if file_hash(target) != pinned:
                raise ValueError("stopped B2 receipt differs")
            hashes = {}
            if clock_audit.lookup(out, target, hashes) is None:
                raise ValueError(f"clock audit pending for {row['directory']}")
            row["clock_audit_sha256"] = hashes
        b2_audit_hashes(out, row)
    if counts[off] + counts[on] != len(rows) or (counts[on] and not any(r["slot_id"] == off and r["valid"] for r in rows)):
        raise ValueError(f"{column} B2 attempt history differs")
    wait = state.get("b2_slot_wait")
    if wait and (wait.get("previous") != rows[-1]["directory"] or (out / wait.get("next", "")).exists()
                 or not wait.get("next")):
        raise ValueError(f"{column} B2 between-slot checkpoint differs")
    last = rows[-1]["directory"]
    now = clock()
    retired = [row["directory"] for row in rows]
    for row in rows:
        row[EPOCH_KEY] = 1
    entry["b2_epochs"] = [{"epoch": 1, "start_after": last, "rule": HINT_RULE, "at": now,
                           "by": user or getpass.getuser(), "reason": reason, "retired": retired,
                           "budget": {off: MAX_ATTEMPTS, on: MAX_ATTEMPTS}}]
    entry.setdefault("hint_rule", hint_rule_record())
    state.setdefault("audit", []).append({"kind": RESTART_EVENT, "at": now, "column": column, "stopped_attempt": last,
                                          "reason": reason, "blocked": state.get("blocked"), "rule": HINT_RULE,
                                          "retired": retired, "owner_decision": RESTART_QUOTE})
    for key in ("blocked", "error", "awaiting_clock_audit", "b2_slot_wait", "stopped_f7_batch_sha256"):
        state.pop(key, None)
    del entry["blocked"]
    state["status"] = "retryable_error"  # _resume_evaluation re-applies the evaluation profile, then clears it.
    publish_json(checkpoint, state)
    return entry["b2_epochs"][0]


def allow_c1_b2_measured_failure(out, spec, reason, *, clock=time.time, user=None):
    """Record the owner rule that an audited C1 B2 cap outcome is the arm's measured result (2026-12-11).

    Afterwards an off arm that reaches the cap is followed by the on arm instead of a product-defect block."""
    require_host_fence()
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("rule reason must be 10-500 characters")
    checkpoint = out / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    column = state.get("active_column")
    if column not in COLUMNS or state.get("b2_measured_failure_rule"):
        raise ValueError("the measured-failure rule needs an active column and is recorded once")
    if any(row.get("phase") == "B2" and row.get("column") == column and row.get("valid") for row in state["attempts"]):
        raise ValueError(f"a valid {column} B2 arm already exists")
    rule = {"at": clock(), "by": user or getpass.getuser(), "reason": reason}
    state["b2_measured_failure_rule"] = rule
    publish_json(checkpoint, state)
    return rule


def require_product_idle(product):
    result = subprocess.run([IDLE_CHECK, KUBE[KUBE.index("--context") + 1]], capture_output=True, timeout=120)
    if (result.returncode or json.loads(result.stdout).get("idle") is not True
            or product.probe(NO_WORKLOAD_GUARDS) is not True):
        raise RuntimeError("product work or evaluation workload guards remain")


CORPUS_DOCUMENTS = r"""
import hashlib, json
from app import db
from app.config import get_settings
from app.eval_corpus import epoch_state, manifest_matches
from app.models import RagChunk, RagDocument
db.init_db(get_settings().sqlalchemy_url())
with db.session() as s:
    epoch = epoch_state(s)
    if not manifest_matches(s, epoch):
        raise RuntimeError("frozen manifest does not match")
    rows = []
    for item in epoch["manifest"]["documents"]:
        doc = s.get(RagDocument, item["document_id"])
        parts = [s.get(RagChunk, c["id"]).content for c in item["chunks"]]
        if any(hashlib.sha256(text.encode()).hexdigest() != c["text_hash"]
               for text, c in zip(parts, item["chunks"])):
            raise RuntimeError("frozen document text mismatch")
        rows.append({"doc_key": doc.doc_key, "source": doc.source, "incident_id": doc.incident_id,
                     "text": "\n".join(parts)})
    print(json.dumps(rows))
"""


REMOTE_ERRORS = (RuntimeError, OSError, TimeoutExpired, json.JSONDecodeError, IndexError)


def _copy_attempt_settled(path):
    if not path.is_file():
        return False
    result = read(path)
    if replaced_attempt(path):
        return True
    if "settled" in result:
        return result["settled"] is True
    # Cleanup-only receipts record the completion time for each dispatched trial.
    trials = result.get("trials") or []
    times = [trial.get("cleaned_at") for trial in trials]
    if not times or result.get("cleaned_at") != times[-1]:
        return False
    return all(type(t) in (int, float) and math.isfinite(t) and t > 0 for t in times)


def read_remote(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except RetryableRead:
        raise
    except REMOTE_ERRORS as exc:
        raise RetryableRead(clean_text(str(exc)) or type(exc).__name__) from exc


def _corpus_check_kube(*args, input=None):
    # The read-only corpus-check emits a receipt even when the validation fails.
    result = subprocess.run([*KUBE, *args], input=input, text=True, capture_output=True, timeout=120)
    if result.returncode == 0:
        return result.stdout
    line = result.stdout.rstrip().rsplit("\n", 1)[-1]
    if result.returncode == 1 and line.startswith(PREFIX):
        reply = json.loads(line.removeprefix(PREFIX))
        if isinstance(reply, dict) and reply.get("matches") is False and "error" not in reply:
            return result.stdout
    raise RuntimeError(f"kubectl corpus-check: {clean_text(result.stderr.strip())[:300]}")


@contextmanager
def startup_signals():
    """Latch a termination request until the caller has verified its series identity."""
    loading = True
    requested = False

    def terminate(_signum, _frame):
        nonlocal requested
        if requested:
            return
        requested = True
        if not loading:
            raise SafetyStop(SAFETY_STOP)

    def arm():
        nonlocal loading
        loading = False
        if requested:
            raise SafetyStop(SAFETY_STOP)

    def interrupted(exc):
        # A registry import may raise a different exception while unwinding a signal.
        return requested or isinstance(exc, KeyboardInterrupt) or isinstance(exc.__cause__, KeyboardInterrupt)

    @contextmanager
    def initialize(record_error):
        arm()
        try:
            yield
            arm()
        except Exception as exc:
            if not interrupted(exc):
                record_error(exc)
            raise

    previous = {}
    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.signal(signum, terminate)
        yield initialize, interrupted
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def c4_directory(out):
    """Whether `out` is a C4 driver directory (evaluation.compound.c4)."""
    checkpoint = Path(out) / "series.json"
    return checkpoint.is_file() and read(checkpoint).get("active_column") == "C4"


def wf_directory(out):
    """Whether `out` is a workflow-selection driver directory (evaluation.compound.wfsel, 2026-12-16)."""
    checkpoint = Path(out) / "series.json"
    return checkpoint.is_file() and read(checkpoint).get("active_column") == "WF"


def record_exit(path, state, status, reason=None, *, block=False, restore=False):
    state["status"] = status
    if reason:
        state["error"] = reason
    if block:
        state["blocked"] = reason
        if column := state.get("active_column"):
            state["columns"][column]["blocked"] = reason
    if restore:
        state.setdefault("settings_restore", {"status": "pending"})
    publish_json(path, state)


def _ordered_slots(phase, seed, order_by_arm):
    for case_index, case in enumerate(CASES[phase]):
        for order, rag in enumerate(order_by_arm, 1):
            yield {"slot_id": f"{phase}-{case}-{order}", "phase": phase, "scenario": case,
                   "order": order, "pair": (order + 1) // 2 if phase == "B2" else None,
                   "seed": seed + case_index, "rag": rag}


def slots(phase, seed):
    return _ordered_slots(phase, seed, B2_ORDER if phase == "B2" else ("off",))


def slot_timing(spec, slot_id):
    return {**DEFAULT_OFFSETS, **spec.get("slot_timing", {}).get(slot_id, {})}


def effective_spec(spec):
    """Resolve the frozen slot declaration without changing the archived input or its hash."""
    for case in CASES["B2"]:
        if slot_timing(spec, f"B2-{case}-1") != slot_timing(spec, f"B2-{case}-2"):
            raise ValueError(f"{case} B2 arms have different timing")
    if "slots" not in spec:
        return spec
    seed = spec.get("seed", 0)
    training = [slot for phase in ("A", "B1") for slot in slots(phase, seed)]
    current = training + list(slots("B2", seed))
    declared_hash = digest(spec["slots"])
    if declared_hash == digest(current):
        return spec
    legacy = training + list(_ordered_slots("B2", seed, ("on", "off", "off", "on")))
    if declared_hash != digest(legacy):
        raise ValueError("unrecognized frozen slot declaration")
    return {**spec, "slots": current}


def validate_smoke_proofs(proofs, inputs, now):
    if proofs["freeze_hash"] != digest(inputs) or any(proofs["checks"].get(key) is not True for key in SMOKES):
        raise ValueError("Phase 0 product smoke proofs missing, failed or for a different freeze")
    cleaned = proofs.get("cleaned_at")
    if type(cleaned) not in (int, float) or not math.isfinite(cleaned) or not 0 < cleaned <= now:
        raise ValueError("Phase 0 smoke proofs lack a verified cleanup time")
    return cleaned


def checked_spec(spec, root, state):
    """Validate the persisted schedule before resuming or carrying its evidence."""
    if "b2_order" in state:
        if state["b2_order"] != list(B2_ORDER):
            raise ValueError("incompatible B2 order")
    elif any(row.get("phase") == "B2" for row in state["attempts"]) or any(root.glob("B2-*-attempt-*")):
        raise ValueError("cannot amend B2 order after a B2 attempt")
    return effective_spec(spec)


def wait_gap(cleaned, *, clock=time.time, sleep=time.sleep):
    if cleaned is None:
        return
    due = cleaned + GAP
    remaining = due - clock()
    if remaining <= 0:
        remaining = due - clock()  # Confirm the initial reading across a wall-clock adjustment.
    for _ in range(11):
        if remaining <= 0:
            return
        sleep(remaining)
        remaining = due - clock()
    if remaining > 0:
        raise RuntimeError("fixture isolation gap was not met")


def check_leakage(documents, definitions):
    for document in documents:
        text = document["text"].casefold()
        for definition in definitions:
            if any(identifier.casefold() in text for identifier in definition.unique_identifiers):
                raise RuntimeError(f"corpus leakage in {document['doc_key']} for {definition.name}")


def general_identities(documents):
    return [{field: row[field] for field in ("doc_key", "source", "content_hash")} for row in documents]


def pending_b2_profile(out, state, spec):
    column = state.get("active_column", "C1")
    stage = out / b2_stage(len(b2_bindings(state["columns"][column])), column)
    files = state["pending_b2_build"]["files"]
    for name in ("source-spec.json", "profile-state.json"):
        path = stage / name
        if file_hash(path) != files[str(path.relative_to(out))]:
            raise ValueError("prepared image targets differ or staged settings profile changed")
    profile = read(stage / "profile-state.json")
    targets = read(stage / "source-spec.json")["images"]
    if (profile["evaluation_settings_baseline"] != spec["evaluation_settings_baseline"]
            or any(profile["images"][role] != targets[role] for role in RUNTIME_ROLES)):
        raise ValueError("prepared profile differs")
    return profile


def restore_pending_b2(out, spec):
    """Ops fallback. The caller holds the rebind fence through the serving readback."""
    require_host_fence()
    checkpoint = out / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    if not state.get("pending_b2_build"):
        return "No pending B2 rebind."
    profile = pending_b2_profile(out, state, spec)
    product = Product(k)
    state["settings_restore"] = {"status": "pending", "rebind": True}
    publish_json(checkpoint, state)
    transition(k, product, profile, "baseline")
    verification = verify_state(k, product, profile, "baseline")
    state["settings_restore"] = {"status": "verified", "verification": verification, "verified_at": time.time()}
    publish_json(checkpoint, state)
    return "Verified the prepared B2 baseline."


class Series:
    index_only = False  # Planner mode (2026-12-11): index an audited C1 B2 attempt, then stop before any new dispatch.
    c3_rules_reason = None  # Closing-69: --c3-rules-reason records the owner's C3 rules before the first C3 attempt.
    c3_continue_reason = None  # Closing-73: --c3-continue-reason records the closing-72 rule in a fresh directory.

    def __init__(self, spec, out, registry=None, product=None, *, kube=k, run=run_live, check=freeze_inputs,
                 preflight=phase_zero, absent=absence, clock=time.time, sleep=time.sleep,
                 startup=None, corpus_cli=None, node_logs=nullcontext, clear_safety_stop=False,
                 prepare_b2_build=False, rebind_c1_b2=False, rebind_b2=False):
        rebind_c1_b2 = rebind_c1_b2 or rebind_b2  # Closing-56: the generic name of the active column's rebind.
        self.spec = spec
        self.source_spec = None
        self.out = Path(out)
        self.registry = registry
        self.product = product
        self._corpus_cli = corpus_cli
        self.kube = kube
        self.run = run
        self.check = check
        self.preflight = preflight
        self.absent = absent
        self.clock = clock
        self.sleep = sleep
        self.node_logs = node_logs
        if not (clear_safety_stop or rebind_c1_b2):
            self.out.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.file = self.out / "series.json"
        self.freeze_file = self.out / "freeze.json"
        self.profile_file = self.out / "profile-state.json"
        spec_hash = digest(spec)
        self.state = read(self.file) if self.file.exists() else {
            "spec_hash": spec_hash, "completed": [], "attempts": [], "cleaned_at": None,
        }
        if self.state["spec_hash"] != spec_hash:
            raise RuntimeError("phase specification changed")
        self.runtime_spec = spec
        active = self.state.get("active_column")
        entry = self.state.get("columns", {}).get(active, {}) if active in COLUMNS else {}
        if not entry.get("source_dir") and entry.get("b2_build"):
            verify_b2_build(self.out, entry, self.state["attempts"], active)
            self._select_b2_files(len(b2_bindings(entry)) - 1, active)
        with startup(self._record_startup_failure) if startup is not None else nullcontext():
            cap = self.run_cap
            if type(cap) is not int or not 0 < cap <= DEFAULT_RUN_CAP_SECONDS:
                raise ValueError("run_cap_seconds must be a positive integer of at most four hours")
            if type(self.fence_margin) is not int or not 0 < self.fence_margin <= DEFAULT_RUN_CAP_SECONDS:
                raise ValueError("fence_margin_seconds must be a positive integer of at most four hours")
            if startup is not None:
                # Closing-67: C3 and C3c grade the stock CPU limit against 1 core (owner, 2026-12-14).
                self.registry = c3_grading.load(lambda: load_registry(spec.get("scenario_modules", [])))
                self.product = Product(kube)
                self._corpus_cli = Product(_corpus_check_kube).cli
        if clear_safety_stop:
            self.clear_safety_stop(prepare_b2_build=prepare_b2_build)
        elif rebind_c1_b2:
            self.rebind_b2()
        else:
            self._resume_terminal()

    @property
    def run_cap(self):
        return self.spec.get("run_cap_seconds", DEFAULT_RUN_CAP_SECONDS)

    @property
    def fence_margin(self):
        return self.spec.get("fence_margin_seconds", DEFAULT_FENCE_MARGIN_SECONDS)

    @property
    def config_hash(self):
        return self.spec.get("evaluation_settings_baseline", {}).get("evaluation_config_hash")

    def save(self):
        publish_json(self.file, self.state)

    def _has_settings_profile(self):
        return "evaluation_settings_baseline" in self.spec or self.profile_file.exists()

    def _record_terminal(self, status, reason=None, *, block=False):
        record_exit(self.file, self.state, status, reason, block=block, restore=self._has_settings_profile())

    def _record_startup_failure(self, exc=None):
        status = self.state.get("status")
        if self.state.get("blocked") or status in ("complete", "product_defect"):
            if self._has_settings_profile() and "settings_restore" not in self.state:
                self._record_terminal(status or "error")
        elif exc is None:
            self._record_terminal("safety_stop", SAFETY_STOP, block=True)
        else:
            self._record_terminal("error", clean_text(str(exc)) or type(exc).__name__, block=True)

    def _resume_terminal(self):
        self._resume_invalidations()
        self._resume_operator_cleanups()
        if self._has_settings_profile() and "settings_restore" not in self.state:
            # Old terminal series can be reopened for restoration.
            if self.state.get("blocked") or self.state.get("status") == "product_defect":
                self._record_terminal(self.state.get("status") or "error")
            elif "B2" in self.state["completed"]:
                self._record_terminal("complete")
        self._resume_cap_invalidation()
        self._restore_settings()
        if self.state.get("blocked"):
            raise RuntimeError(self.state["blocked"])

    def _verify_settlement(self):
        reproduction_history(self.out)
        copies = [self.out / "copy-test", *(self.out / f"copy-test-{col}" for col in COLUMNS)]
        if (any(self.out.glob("*/fault-journal.json"))
                or any(any(copy.glob("*/fault-journal.json")) for copy in copies)):
            raise RuntimeError("a fixture still has an unsettled fault journal")
        indexed = {self.out / row["directory"]: row for row in self.state["attempts"]}
        attempts = set(indexed)
        for path in self.out.iterdir():
            if path.is_dir() and (path.name.startswith("control-") or
                    re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*-attempt-[0-9]+", path.name)):
                attempts.add(path)
        for attempt in sorted(attempts):
            if "operator_cleanup" in indexed.get(attempt, {}):
                verified_operator_cleanup(self.out, indexed[attempt])
                continue
            record = attempt / "liveprobe.json"
            if not record.is_file() or read(record).get("settled") is not True:
                raise RuntimeError(f"fixture settlement remains unconfirmed for {attempt.name}")
        for copy in copies:
            for attempt in copy.glob("attempt-*"):
                if not attempt.is_dir() or not re.fullmatch(r"attempt-[0-9]+", attempt.name):
                    continue
                if (attempt / "ready.json").exists():
                    raise RuntimeError("a copy fixture still has an unresolved literal dispatch")
                summary = attempt / "results.json"
                if not _copy_attempt_settled(summary):
                    raise RuntimeError(f"copy fixture settlement remains unconfirmed for {copy.name}/{attempt.name}")
        if self.product.evaluation_idle() is not True:
            raise RuntimeError("evaluation still has an active incident or retained quarantine")
        for name in self.registry:
            case = self.registry[name]
            self.absent(case, NS)
            if name in CASES["B2"] and any(copy.is_dir() for copy in copies):
                self.absent(case, COPY_NAMESPACE)

    def _restore_settings(self):
        restoration = self.state.get("settings_restore")
        if not restoration or restoration["status"] == "verified":
            return
        try:
            self._verify_settlement()
            if restoration.get("rebind"):
                profile = pending_b2_profile(self.out, self.state, self.spec)
                transition(self.kube, self.product, profile, "baseline")
                verification = verify_state(self.kube, self.product, profile, "baseline")
                verified = {"status": "verified", "verification": verification, "verified_at": self.clock()}
            else:
                verified = self._restore_baseline()
        except (Exception, KeyboardInterrupt) as exc:
            restoration["error"] = clean_text(str(exc)) or type(exc).__name__
            self.save()
            raise RuntimeError(f"baseline restoration pending: {restoration['error']}") from exc
        self.state["settings_restore"] = verified
        self.save()

    def _restore_baseline(self):
        profile = self._settings_profile()
        transition(self.kube, self.product, profile, "baseline")
        verification = verify_state(self.kube, self.product, profile, "baseline")
        return {"status": "verified", "verification": verification, "verified_at": self.clock()}

    def clear_safety_stop(self, *, prepare_b2_build=False):
        state = self.state
        column = state.get("active_column")
        entry = state.get("columns", {}).get(column, {})
        attempts = state["attempts"]
        defect = (prepare_b2_build and column in COLUMNS and attempts and
                  (state.get("status") == "product_defect" or
                   state.get("status") == "error" and attempts[-1].get("invalid_reason") == LIVEPROBE_STRANDED))
        self._check_safety_stop()
        if defect:
            row = attempts[-1]
            location = row["directory"]
            reason = f"{location}: {row['invalid_reason']}"
            if (row.get("phase") != "B2" or row.get("column") != column or row.get("valid") is not False
                    or state.get("blocked") != reason or entry.get("blocked") != reason or state.get("b2_slot_wait")
                    or row.get("rag") != "off" or row.get("activity_verification") == "pending"
                    or state.get("awaiting_clock_audit") or state.get("awaiting_receipt_sha256")):
                raise ValueError(f"expected the terminal {column} B2 product failure")
            capped = row.get("outcome") == UNRECOVERED_WITHIN_CAP
            cap_record = state.get("cap_invalidation")
            if capped:
                if cap_record != {"confirmed": True, "run_id": row.get("run_id"), "reason": reason}:
                    raise ValueError("B2 product invalidation unconfirmed")
            elif row.get("invalid_reason") != LIVEPROBE_STRANDED or cap_record:
                raise ValueError("unexpected B2 product failure")
            self._require_off_attempt()
            # All mutations are published together only after the candidate passes.
            state.pop("cap_invalidation", None)
        else:
            if (state.get("blocked") != SAFETY_STOP or state.get("status") != "safety_stop"
                    or not self._column_mode(column) or entry.get("blocked") != SAFETY_STOP):
                raise ValueError("expected a safety-stopped column")
            if state.get("cap_invalidation") or any(r.get("status") == "invalidation_pending" for r in attempts):
                raise ValueError("expected a settled invalid safety-stop attempt")
            location = self._stopped_location(column, entry, attempts)
            reason = SAFETY_STOP
            restoration = state.get("settings_restore") or {}
            if restoration.get("status") != "verified" or restoration.get("verification", {}).get("profile") != "baseline":
                raise ValueError("baseline restoration must already be verified before clearing the safety stop")
        if prepare_b2_build:
            clock_retry = self._clock_retry_rebind(clearing=True, defect=bool(defect))
            state["pending_b2_build"] = self._b2_candidate(clearing=True, defect=bool(defect))
            if clock_retry:
                # The binding retains the audited attempt; its successor is dispatched on the new build.
                state.pop("b2_slot_wait")
        else:
            try:
                verify_state(self.kube, self.product, self._settings_profile(), "evaluation")
            except RuntimeError as exc:
                raise RuntimeError(f"evaluation profile is not serving: {exc}") from exc
            self._verify_settlement()
            frozen = self._checked_freeze()
            binding = entry.get("b2_build")
            expected = binding["new_build"] if binding else entry["build"]
            if frozen["inputs"]["images"] != expected or (not binding and digest(frozen["inputs"]) != entry["freeze_hash"]):
                raise ValueError("stopped column freeze changed")
        self._check_safety_stop()
        event = {"kind": "product_defect_cleared" if defect else "safety_stop_cleared", "at": self.clock(),
                 "stopped_attempt": location, "reason": reason}
        if defect and cap_record:
            event["cap_invalidation"] = cap_record
        state.setdefault("audit", []).append(event)
        for key in ("blocked", "status", "error"):
            state.pop(key, None)
        del entry["blocked"]
        state.pop("stopped_f7_batch_sha256", None)
        self.save()

    def _select_b2_files(self, index, column="C1"):
        directory = self.out / b2_stage(index, column)
        self.runtime_spec = read(directory / "source-spec.json")
        def targets(spec):
            return {role: {k: v for k, v in target.items() if k not in ("expected_digest", "expected_tag", "tag")}
                    for role, target in spec["images"].items()}
        if targets(self.runtime_spec) != targets(self.spec):
            raise ValueError(f"{column} B2 image targets differ from the original specification")
        self.freeze_file = directory / "freeze.json"
        self.profile_file = directory / "profile-state.json"

    def _retained_b2_attempts(self, entry, *, clearing, defect, column="C1"):
        state = self.state
        history = [r for r in state["attempts"] if r["phase"] == "B2" and (column == "C1" or r.get("column") == column)]
        prior = current_rows(history)  # Closing-60: rows retired by a B2 epoch stay bound but are not re-checked.
        self._verify_completion_directories()
        off = next(s for s in slots("B2", self.spec.get("seed", 0)) if s["scenario"] == column + "d")
        for number, row in enumerate(prior, epoch_base(history, off["slot_id"]) + 1):
            if column == "C1":
                status = row["status"] != "invalidation_confirmed" or row.get("revision") != 2
            else:
                # Closing-56: a pre-incident refusal has no product run to invalidate, so it carries no status.
                status = (row.get("status", "none") not in ("invalidation_confirmed", "none")
                          or row.get("revision") != entry.get("revision", 1))
            if (row.get("column") != column or row["valid"] is not False or row["build"] != b2_attempt_build(entry, row)
                    or status
                    or any(row.get(k) != v for k, v in off.items()) or row["attempt"] != number
                    or row["directory"] != f"{off['slot_id']}-attempt-{number}"):
                raise ValueError("B2 build change requires only invalid prior off attempts")
            target = self.out / row["directory"] / "liveprobe.json"
            audit = {}
            if target.with_name("ready.json").exists():
                raise ValueError("B2 attempt still has an outstanding dispatch")
            terminal = row.get("outcome") == UNRECOVERED_WITHIN_CAP or row.get("invalid_reason") == LIVEPROBE_STRANDED
            if column != "C1" and "status" not in row:
                receipt = read(target)
                if (receipt.get("incident_id", (receipt.get("engine") or {}).get("incident_id")) is not None
                        or terminal or row.get("run_id")):
                    raise ValueError("B2 build change requires a confirmed product invalidation")
            if defect and row is prior[-1] and not terminal:
                raise ValueError("prior attempt is not a product failure")
            if terminal:
                receipt = read(target)
                outcome = row.get("outcome") or row["invalid_reason"]
                if (not row.get("run_id") or row["run_id"] != receipt.get("run_id")
                        or outcome not in (receipt.get("outcome"), receipt.get("invalid_reason"))
                        or any(receipt.get(k) != row[k] for k in ("seed", "scenario", "rag", "revision"))
                        or row["run_cap_seconds"] != receipt["marks"]["deadline"] - receipt["marks"]["injection"]
                        or row.get("corpus_manifest_mismatch")):
                    raise ValueError("terminal B2 receipt differs")
                if defect and row is prior[-1]:
                    if receipt.get("settled") is not True or receipt.get("cleanup_error"):
                        row.setdefault("operator_cleanup", operator_cleanup(self.out, row))
                    row.setdefault("receipt_sha256", file_hash(target))
                if row.get("receipt_sha256") != file_hash(target):
                    raise ValueError("terminal B2 receipt hash differs")
            decision = clock_audit.lookup(self.out, target, audit)
            if column == "C1":
                expected = {"valid" if terminal else "invalid"}
            else:
                # Closing-56: a clock-invalid retry needs its invalid decision and a terminal its valid one. Any other
                # invalid attempt (refusal, safety stop) stays invalid whatever its audit says, but needs a decision.
                expected = ({"valid"} if terminal else {"invalid"} if row.get("invalid_reason") == "clock_audit_invalid"
                            else {"valid", "invalid"})
            if (decision not in expected
                    or "stopped_receipt_sha256" in row and row["stopped_receipt_sha256"] != file_hash(target)):
                raise ValueError("prior B2 receipt or clock decision differs")
            if clearing and state.get("awaiting_clock_audit") == row["directory"]:
                row.setdefault("clock_audit_sha256", audit)
                del state["awaiting_clock_audit"]
            if defect and row is prior[-1]:
                row.setdefault("clock_audit_sha256", audit)
            if row.get("clock_audit_sha256") != audit:
                raise ValueError("indexed B2 audit hash differs")
        if state.get("awaiting_clock_audit") or state.get("awaiting_receipt_sha256"):
            raise ValueError("B2 clock decision outstanding")
        return {r["directory"]: row_digest(r) for r in history}

    def _measured_failure_allowed(self, slot, row):
        """The owner rule recorded by --allow-c1-b2-measured-failure, for settled and pinned C1 B2 receipts only.

        A receipt whose operator activity is unverified, whose RAG accounting is invalid, or whose service was graded as
        recovered is not a plain cap outcome and keeps the product-defect block."""
        pin = row.get("corpus_pin") or {}
        return bool(self.state.get("b2_measured_failure_rule") and slot.get("column") in COLUMNS and slot["phase"] == "B2"
                    and row.get("settled") is True and not row.get("cleanup_error")
                    and row.get("outcome") == UNRECOVERED_WITHIN_CAP
                    and row.get("invalid_reason") in (None, UNRECOVERED_WITHIN_CAP)
                    and row.get("activity_verification") != "pending"
                    and not verified(row.get("liveprobe_grade") or {})
                    and (row.get("rag_validation") or {}).get("valid") is True
                    and pin.get("epoch_id") == self.state["epoch"] and pin.get("manifest_hash") == self.state["manifest_hash"])

    def _clock_retry_rebind(self, *, clearing, defect):
        """A planner-stopped boundary after a clock-invalid B2 off attempt may take a new build (2026-12-11).

        Closing-56: of the active column, not only C1."""
        state = self.state
        column = state.get("active_column")
        last = state["attempts"][-1] if state["attempts"] else {}
        wait = state.get("b2_slot_wait")
        if not (clearing and not defect and state.get("status") == "safety_stop" and wait and column in COLUMNS
                and last.get("phase") == "B2" and last.get("column") == column and last.get("slot_id") == b2_off_slot(column)
                and last.get("valid") is False and last.get("invalid_reason") == "clock_audit_invalid"
                and last.get("status") == "invalidation_confirmed" and last.get("clock_audit_sha256")
                and wait.get("previous") == last.get("directory")):
            return False
        return wait == self._b2_wait_after(last)

    def _b2_candidate(self, *, clearing=False, defect=False, verified_baseline=None):
        state = self.state
        column = state.get("active_column")
        columns = state.get("columns", {})
        entry = columns.get(column, {}) if column in COLUMNS else {}
        clock_retry = self._clock_retry_rebind(clearing=clearing, defect=defect)
        if column == "C1":
            boundary = entry.get("control_binding") == R2_BINDING
        else:
            # Closing-56: a later column needs every earlier column complete, no later column, and the clock audit.
            index = COLUMNS.index(column) if column in COLUMNS else 0
            boundary = (column in COLUMNS and audited_column(state, column)
                        and all(columns.get(prev, {}).get("completed") == list(STEPS) for prev in COLUMNS[:index])
                        and not any(later in columns for later in COLUMNS[index + 1:]))
        if (not boundary or entry.get("completed") != list(STEPS[:-1])
                or entry.get("source_dir")
                or entry.get("copy_verdict") != "eligible" or state.get("cap_invalidation")
                or (state.get("b2_slot_wait") and not clock_retry)
                or (not clearing and (state.get("status") or state.get("blocked") or entry.get("blocked")
                                      or state.get("awaiting_clock_audit")))):
            raise ValueError(f"rebind requires an active, audited {column or 'C1'} B2 boundary")
        self._check_safety_stop()
        self._require_off_attempt()
        seed = self.spec.get("seed", 0)
        self._verify_b2_control(column, entry)
        verdict, hashes = copy_evidence(self.out, column)
        if verdict != "eligible" or hashes != entry["f7_sha256"]:
            raise ValueError(f"{column} F7 evidence differs")
        attempts = state["attempts"]
        training = [r for r in attempts if r["phase"] != "B2" and (column == "C1" or r.get("column") == column)]
        verify_attempts(self.out, column, entry, training, slots, seed, "excluded")
        receipts = [read(self.out / r["directory"] / "liveprobe.json") for r in training if r["valid"]]
        if entry["training_receipts"] != {str(r["engine"]["incident_id"]): digest(r["resolution"]["receipts"]) for r in receipts}:
            raise ValueError(f"{column} training receipt binding differs")
        last = attempts[-1] if attempts else {}
        if last.get("outcome") == UNRECOVERED_WITHIN_CAP or last.get("invalid_reason") == LIVEPROBE_STRANDED:
            if not clearing:
                restoration = verified_baseline or {}
                if restoration.get("status") != "verified" or restoration.get("verification", {}).get("profile") != "baseline":
                    raise ValueError("prepared product-defect clear lacks baseline verification")
            require_product_idle(self.product)
        # A later build may also follow an operator-stopped B2 off attempt (2026-12-11, attempt 3 dead end). The
        # safety-stop clear path below verifies its stopped receipt, clock decision, cleanup and baseline.
        stopped_off = clock_retry or (clearing and not defect and state.get("status") == "safety_stop"
                                      and last.get("slot_id") == b2_off_slot(column) and last.get("invalid_reason") == SAFETY_STOP
                                      and last.get("valid") is False and bool(last.get("stopped_receipt_sha256")))
        # Closing-63: or the operator-settled boundary recorded by stop_at_operator_settled_boundary; the clear has
        # already re-checked it in _boundary_location (receipt, clock decision, settlement, F7 and build bindings).
        boundary = state.get("b2_boundary_stop") or {}
        stopped_off = stopped_off or (clearing and not defect and state.get("status") == "safety_stop"
                                      and boundary.get("rule") == BOUNDARY_RULE and boundary.get("column") == column
                                      and boundary.get("stopped_attempt") == last.get("directory")
                                      and last.get("slot_id") == b2_off_slot(column) and last.get("valid") is False
                                      and "operator_cleanup" in last and bool(last.get("receipt_sha256"))
                                      and bool(last.get("clock_audit_sha256")))
        if entry.get("b2_build") and not (defect or stopped_off or state.get("pending_b2_build")):
            raise ValueError("another B2 rebind requires an explicit product-defect clear")
        retained = self._retained_b2_attempts(entry, clearing=clearing, defect=defect, column=column)
        checked_spec(self.spec, self.out, state)
        self._verify_settlement()
        pin = read_remote(self.product.cli, "corpus-epoch", "status")
        if (pin.get("matches") is not True or pin["epoch_id"] != entry["epoch"] or state["epoch"] != entry["epoch"]
                or pin["manifest_hash"] != entry["manifest_hash"] or state["manifest_hash"] != entry["manifest_hash"]
                or read_remote(self.product.probe, CORPUS_DOCUMENTS) != read(self.out / f"corpus-documents-{column}.json")):
            raise ValueError(f"{column} frozen corpus differs")
        old = read(self.freeze_file)["inputs"]
        index = len(b2_bindings(entry))
        self._select_b2_files(index, column)
        spec = effective_spec(self.runtime_spec)
        if (set(spec["runner_releases"]) != set(self.spec["runner_releases"])
                or spec_group({**spec, "runner_releases": self.spec["runner_releases"]}) != spec_group(effective_spec(self.spec))):
            raise ValueError(f"{column} build specification changes the experiment")
        original = read(self.out / "freeze.json")["inputs"]
        inputs = read(self.freeze_file)["inputs"]
        if (digest(original) != entry["freeze_hash"] or original["images"] != entry["build"]
                or old != {**inputs, "images": old["images"], "runner_releases": old["runner_releases"]}
                or set(inputs["runner_releases"]) != set(old["runner_releases"])
                or set(inputs["images"]) != set(old["images"])
                or all(inputs["images"][role]["image"] == old["images"][role]["image"]
                       for role in ("api", "application_api", "application_worker"))
                or any({**image, "image": old["images"][role]["image"]} != old["images"][role]
                       for role, image in inputs["images"].items())
                or any(target.get("expected_digest", inputs["images"][role]["image"]) != inputs["images"][role]["image"]
                       for role, target in spec["images"].items())):
            raise ValueError("new product build or non-image freeze inputs differ")
        if defect:
            # Ops stages the new evaluation freeze, then serves the captured baseline for clear.
            verification = verify_state(self.kube, self.product, self._settings_profile(), "baseline")
            images, _ = inspect_pods(self.kube, spec["images"], self.product, verify_serving=True)
            if (images != inputs["images"] or runner_set(spec["runner_releases"]) != inputs["runner_releases"]
                    or verification["profile"] != "baseline"):
                raise ValueError("staged images, runner releases or serving baseline differ")
            state["settings_restore"] = {"status": "verified", "verification": verification, "verified_at": self.clock()}
        else:
            live_inputs, _ = self.preflight(spec, self.kube, self.product, verify_serving=True)
            if inputs != live_inputs:
                raise ValueError(f"{column} B2 preflight differs from the new freeze")
            verify_state(self.kube, self.product, self._settings_profile(), "evaluation")
        active_runner_releases(inputs["runner_releases"])
        # The pending marker belongs to the armed profile transition. Settlement
        # still requires the baseline evidence obtained before apply.
        cleanup_state = {**state, "settings_restore": verified_baseline} if verified_baseline else state
        last_cleanup = confirmed_cleanup(self.out, cleanup_state)
        if last_cleanup > self.clock():
            raise ValueError(f"{column} B2 cleanup time is in the future")
        proofs = read(self.freeze_file.with_name("phase-zero-proofs.json"))
        if proofs != read(self.runtime_spec["smoke_proofs"]):
            raise ValueError(f"{column} B2 archived smoke proof differs from the new specification")
        cleaned = validate_smoke_proofs(proofs, inputs, self.clock())
        return {"old_build": old["images"], "new_build": inputs["images"], "files": b2_build_files(self.out, index, column),
                "old_runner_releases": old["runner_releases"], "new_runner_releases": inputs["runner_releases"],
                "retained_attempts": retained, "cleaned_at": max(cleaned, last_cleanup)}

    def _audited_slot(self, slot):
        return slot["phase"] == "B2" and slot.get("column") in COLUMNS and audited_column(self.state, slot["column"])

    def _verify_b2_control(self, column, entry):
        """The positive control that a B2 build change keeps (closing-56: C1's revision 2, else the column's own)."""
        seed = self.spec.get("seed", 0)
        if column == "C1":
            verify_revision_control(self.out, "C1", entry, seed, 2)
            return
        name = column + "d"
        revision = entry.get("revision", 1)
        if self.registry is None or case_revision(self.registry[name]) != revision:
            raise ValueError(f"{column} case revision differs")
        if revision > 1:
            verify_revision_control(self.out, column, entry, seed, revision)
            return
        invalid = self.state.get("invalid_controls", {}).get(control_slot(name, 1), [])
        paths = control_paths(self.out, name, 1, invalid)
        path = paths[-1]
        launched = self.state.get("control_fingerprints", {}).get(path.name.removeprefix("control-"))
        if (launched is None or entry.get("control_attempt", 1) != len(paths) or "control_binding" in entry
                or not passing_control(self.out, column, seed, 1, invalid)
                or read(path / "compatibility.json") != {"control_sha256": file_hash(path / "liveprobe.json"),
                                                         "harness_sha256": launched}):
            raise ValueError(f"{column} positive control binding differs")

    def _require_off_attempt(self):
        column = self.state.get("active_column", "C1")
        slot_id = b2_off_slot(column if column in COLUMNS else "C1")
        off = [row for row in current_rows(self.state["attempts"]) if row["slot_id"] == slot_id]
        if off and remaining_attempts(off, self._audited_slot(off[-1]), granted_attempts(self.state, slot_id)) <= 0:
            raise ValueError(f"{column} B2 off attempt limit reached")

    def rebind_b2(self):
        """Commit the prepared B2 build of the active column (closing-56; formerly C1 only as rebind_c1_b2)."""
        self._require_off_attempt()
        pending = self.state.get("pending_b2_build")
        if not pending:
            raise ValueError("rebind requires an explicit prepared clear")
        self._check_safety_stop()
        self._verify_settlement()
        if self.state.get("settings_restore", {}).get("rebind"):
            self._restore_settings()
        profile = pending_b2_profile(self.out, self.state, self.spec)
        baseline = self.state.get("settings_restore", {})
        if baseline.get("status") != "verified" or baseline.get("verification", {}).get("profile") != "baseline":
            raise ValueError("rebind requires a verified baseline")
        if self.state["audit"][-1]["kind"] == "product_defect_cleared":
            require_product_idle(self.product)
        # A killed process leaves both the prepared stage and an actionable restore record.
        self.state["settings_restore"] = {"status": "pending", "rebind": True}
        try:
            self.save()
            transition(self.kube, self.product, profile, "evaluation")
            self._commit_b2_candidate(pending, baseline)
        except BaseException:
            self.state = read(self.file)
            if self.state.get("settings_restore", {}).get("rebind"):
                self._restore_settings()
            raise

    def _commit_b2_candidate(self, pending, baseline):
        candidate = self._b2_candidate(verified_baseline=baseline)
        if "new_runner_releases" not in pending and candidate["new_runner_releases"] == candidate["old_runner_releases"]:
            pending = {**pending, "new_runner_releases": candidate["new_runner_releases"],
                       "old_runner_releases": candidate["old_runner_releases"]}
        if candidate != pending:
            raise ValueError(f"{self.state['active_column']} B2 build differs from the explicit clear")
        self._check_safety_stop()
        entry = self.state["columns"][self.state["active_column"]]
        if entry.get("b2_build"):
            entry.setdefault("b2_build_history", []).append(entry["b2_build"])
        entry["b2_build"] = {**candidate, "at": self.clock(), "by": getpass.getuser()}
        self.state["cleaned_at"] = max(self.state["cleaned_at"], candidate["cleaned_at"])
        self.state.pop("pending_b2_build")
        self.state.pop("settings_restore")
        self.save()

    rebind_c1_b2 = rebind_b2

    def _stopped_location(self, column, entry, attempts):
        state = self.state
        paused = state.get("awaiting_clock_audit")
        r2 = column == "C1" and entry.get("control_binding") == R2_BINDING
        # Closing-56: an audited C2 or C3 B2 boundary is cleared the same way as C1's (residual R32).
        if r2 or (column in COLUMNS[1:] and audited_column(state, column)):
            seed = self.spec.get("seed", 0)
            case = column + "d"
            revision = 2 if r2 else entry.get("revision", 1)
            directory = self.out / "copy-test-C1"
            if r2 and entry["completed"] == list(STEPS[:5]) and (directory / "results.json").exists():
                summary = read(directory / "results.json")
                number = summary["attempt"]
                batch = directory / f"attempt-{number}" / "results.json"
                verify_retry_checkpoint(self.out, state, number)
                verify_revision_control(self.out, column, entry, seed, 2)
                if (number < 3 or summary.get("settled") is not True
                        or summary.get("control_binding") != R2_BINDING
                        or ("stopped_f7_batch_sha256" in state and file_hash(batch) != state["stopped_f7_batch_sha256"])
                        or summary["manifest_hash"] != entry["manifest_hash"]):
                    raise ValueError("recovered F7 summary differs from stopped batch")
                inspect_copy(self.out, column, history={})  # Read-only, including audits received since recovery.
                return str(batch.relative_to(self.out))
            indexed = {row["directory"] for row in attempts if row["phase"] == "B2"}
            wait = state.get("b2_slot_wait")
            history = [r for r in attempts if r["phase"] == "B2" and (r2 or r.get("column") == column)]
            prior = current_rows(history)  # Closing-60: only the current B2 epoch's rows form the slot history.
            finishing = wait is None and bool(prior) and prior[-1]["valid"] is True and prior[-1]["rag"] == "on"
            if paused is None and (wait or finishing):
                off, on = [s for s in slots("B2", seed) if s["scenario"] == case]
                previous = prior[-1]
                next_slot = off
                number = epoch_base(history, off["slot_id"])
                for row in prior:
                    number += 1
                    if (next_slot is None or row.get("column") != column or row.get("revision") != revision
                            or type(row["valid"]) is not bool or row["attempt"] != number
                            or any(row.get(k) != v for k, v in next_slot.items())
                            or row["directory"] != f"{next_slot['slot_id']}-attempt-{number}"
                            or row["build"] != b2_attempt_build(entry, row)):
                        raise ValueError("B2 between-slot attempt history differs")
                    if row["valid"]:
                        next_slot, number = (on if next_slot == off else None), epoch_base(history, on["slot_id"])
                if (entry["completed"] != list(STEPS[:-1]) or entry.get("copy_verdict") != "eligible"
                        or state.get("awaiting_receipt_sha256") is not None
                        or indexed != {p.name for p in self.out.glob("B2-*-attempt-*")}):
                    raise ValueError("B2 between-slot or completion checkpoint differs")
                if finishing:
                    if next_slot is not None:
                        raise ValueError("B2 completion requires both audited arms")
                    self._verify_completion_directories()
                    verify_attempts(self.out, column, entry, attempts, slots, seed, "eligible")
                    location = "after " + previous["directory"]
                else:
                    if next_slot is None:
                        raise ValueError("no remaining B2 slot")
                    next_name = f"{next_slot['slot_id']}-attempt-{number + 1}"
                    expected = self._b2_wait_after(previous)
                    if previous["valid"] and "clock_audit_sha256" not in wait and expected:
                        expected.pop("clock_audit_sha256")  # Older off-to-on checkpoints pin the audit in the index.
                    if (self.out / next_name).exists() or wait != expected or wait["next"] != next_name:
                        raise ValueError("B2 between-slot checkpoint differs")
                    location = "before " + next_name
                if entry.get("b2_build"):
                    verify_b2_build(self.out, entry, attempts, column)
                self._verify_b2_control(column, entry)
                verdict, hashes = copy_evidence(self.out, column)
                if verdict != "eligible" or hashes != entry.get("f7_sha256"):
                    raise ValueError("B2 between-slot F7 binding differs")
                for earlier in history:
                    b2_audit_hashes(self.out, earlier)
                return location
            if paused and paused not in indexed:
                if (entry["completed"] != list(STEPS[:-1]) or entry.get("copy_verdict") != "eligible"
                        or not re.fullmatch(rf"B2-{case}-[12]-attempt-[1-9][0-9]*", paused)
                        or {p.name for p in self.out.glob("B2-*") if re.fullmatch(r"B2-.*-attempt-[0-9]+", p.name)} != indexed | {paused}):
                    raise ValueError("B2 audit pause differs")
                self._verify_b2_control(column, entry)
                verdict, hashes = copy_evidence(self.out, column)
                if verdict != "eligible" or hashes != entry.get("f7_sha256"):
                    raise ValueError("B2 audit pause F7 binding differs")
                history = [a for a in attempts if a["phase"] == "B2" and (r2 or a.get("column") == column)]
                for earlier in history:
                    b2_audit_hashes(self.out, earlier)
                prior = current_rows(history)
                pending_slots = [s for s in slots("B2", seed) if s["scenario"] == case
                                 and not any(a["slot_id"] == s["slot_id"] and a["valid"] for a in prior)]
                if not pending_slots:
                    raise ValueError("no remaining B2 slot at audit pause")
                slot = pending_slots[0]
                number = 1 + epoch_base(history, slot["slot_id"]) + sum(a["slot_id"] == slot["slot_id"] for a in prior)
                if paused != f"{slot['slot_id']}-attempt-{number}":
                    raise ValueError("B2 audit pause slot differs")
                target = self.out / paused / "liveprobe.json"
                row = read(target)
                pinned = state.get("awaiting_receipt_sha256")
                if ((pinned is not None and file_hash(target) != pinned)
                        or any(row.get(k) != slot[k] for k in ("rag", "scenario")) or row.get("seed", slot["seed"]) != slot["seed"] or row.get("revision") != revision
                        or (target.parent / "ready.json").exists() or row.get("settled") is not True or row.get("cleanup_error") or row["marks"]["cleaned"] != state["cleaned_at"]):
                    raise ValueError("B2 audit pause receipt differs")
                return paused

        stopped = attempts[-1] if attempts else {}
        boundary = state.get("b2_boundary_stop")
        if boundary and boundary.get("column") == column and boundary.get("stopped_attempt") == stopped.get("directory"):
            return self._boundary_location(column, entry, stopped, boundary)
        if (stopped.get("column") != column or stopped.get("valid") is not False
                or stopped.get("invalid_reason") != SAFETY_STOP or stopped.get("build") != b2_attempt_build(entry, stopped)):
            raise ValueError("expected a settled invalid safety-stop attempt")
        target = self.out / stopped["directory"] / "liveprobe.json"
        if "stopped_receipt_sha256" in stopped:
            matches = stopped["phase"] == "B2" and file_hash(target) == stopped["stopped_receipt_sha256"]
        else:
            matches = read(target).get("invalid_reason") == SAFETY_STOP
        if not matches:
            raise ValueError("stopped attempt receipt differs")
        return stopped["directory"]

    def _boundary_location(self, column, entry, row, boundary):
        """Closing-63: re-check the operator-settled boundary recorded by stop_at_operator_settled_boundary."""
        state = self.state
        target = self.out / row["directory"] / "liveprobe.json"
        hashes = {}
        indexed = {r["directory"] for r in state["attempts"] if r["phase"] == "B2"}
        if (state.get("awaiting_clock_audit") or state.get("b2_slot_wait") or state.get("awaiting_receipt_sha256")
                or boundary.get("rule") != BOUNDARY_RULE or row.get("valid") is not False
                or row.get("slot_id") != b2_off_slot(column) or "operator_cleanup" not in row
                or file_hash(target) != row.get("receipt_sha256")
                or clock_audit.lookup(self.out, target, hashes) is None or hashes != row.get("clock_audit_sha256")
                or boundary.get("next") != f"{row['slot_id']}-attempt-{row['attempt'] + 1}"
                or (self.out / boundary["next"]).exists() or (target.parent / "ready.json").exists()
                or entry.get("completed") != list(STEPS[:-1]) or entry.get("copy_verdict") != "eligible"
                or indexed != {p.name for p in self.out.glob("B2-*-attempt-*")}):
            raise ValueError("B2 operator-settled boundary differs")
        verified_operator_cleanup(self.out, row)
        if entry.get("b2_build"):
            verify_b2_build(self.out, entry, state["attempts"], column)
        self._verify_b2_control(column, entry)
        verdict, f7 = copy_evidence(self.out, column)
        if verdict != "eligible" or f7 != entry.get("f7_sha256"):
            raise ValueError("B2 boundary F7 binding differs")
        for earlier in [r for r in state["attempts"] if r["phase"] == "B2" and r.get("column") == column]:
            b2_audit_hashes(self.out, earlier)
        return "before " + boundary["next"]

    def _settings_profile(self):
        profile = read(self.profile_file)
        if (profile["evaluation_settings_baseline"] != self.spec.get("evaluation_settings_baseline")
                or any(profile["images"][role] != self.runtime_spec["images"][role] for role in RUNTIME_ROLES)):
            raise RuntimeError("captured settings profile does not match the series specification")
        return profile

    def _resume_evaluation(self):
        if self.state.get("status") not in ("retryable_error", "error"):
            return
        if self.state.get("settings_restore"):
            profile = self._settings_profile()
            self._verify_settlement()
            self.state.pop("settings_restore")
            transition(self.kube, self.product, profile, "evaluation")
        self.state.pop("status")
        self.state.pop("error", None)
        self.save()

    def _safety_requested(self):
        return (self.out / "SAFETY_STOP").exists()

    def _column_mode(self, column):
        """Whether `column` is a column of this series (C1-C3; the C4 driver adds C4 in its subclass)."""
        return column in COLUMNS

    def _check_safety_stop(self):
        if self._safety_requested():
            raise RuntimeError(SAFETY_STOP)

    def _serving_checks(self):
        return {"verify_serving": True} if re.fullmatch(B2_BUILD_PATTERN, self.freeze_file.parent.name) else {}

    def _checked_freeze(self):
        frozen = read(self.freeze_file)
        busy = None
        try:
            current = self.check(self.runtime_spec, partial(read_remote, self.kube), self.product, **self._serving_checks())
        except ProductNotIdle as exc:
            # A busy product still has to match the bound images, settings and runners.
            current = exc.inputs
            busy = exc
        except RetryableRead:
            raise
        except RuntimeError as exc:
            # The runtime settings transport wraps failed pod reads in RuntimeError.
            if not isinstance(exc, LogShipperError) and isinstance(exc.__context__, REMOTE_ERRORS):
                raise RetryableRead(clean_text(str(exc))) from exc
            raise RuntimeError(f"freeze preflight failed: {clean_text(str(exc))}") from exc
        if current != frozen["inputs"]:
            raise RuntimeError("frozen product settings, images, runner releases, log shipper, prices or general corpus changed")
        if self._serving_checks():
            active_runner_releases(frozen["inputs"]["runner_releases"])
        if busy is not None:
            raise busy
        return frozen

    def _guard(self):
        try:
            return self._checked_freeze()
        except RetryableRead:
            raise
        except RuntimeError as exc:
            self._block(str(exc))

    def _block(self, reason):
        self.state["blocked"] = reason
        self.save()
        raise RuntimeError(reason)

    def _write_command(self, command, *args):
        try:
            if command == "mark-run" and self.state.get("active_column") in OWNER_AWARE_COLUMNS:
                # Closing-59: mark-run only sets a flag and returns the stored value, so a repeat after a transient
                # transport or DB-connect failure is safe; the caller verifies the returned value as before.
                ride_out = RideOut(None, command, clock=self.clock, sleep=self.sleep, deadline=None)
                try:
                    return ride_out.call(f"series cli {command}", self.product.cli, command, *args)
                finally:
                    if ride_out.outages:
                        entry = self.state["columns"][self.state["active_column"]]
                        entry.setdefault("transport_outages", []).extend(ride_out.outages)
                        self.save()
            return self.product.cli(command, *args)
        except REMOTE_ERRORS as exc:
            name = f"{command} {args[0]}" if command == "corpus-epoch" else command
            self._block(f"{name} write outcome unverified: {clean_text(str(exc))}")

    def _check_corpus(self, frozen, valid, reason):
        counts = json.dumps(expected_counts(frozen["inputs"], valid))
        approved = json.dumps(general_identities(frozen["inputs"]["general_documents"]))
        args = ("--expect", counts, "--general", approved)
        cli = self._corpus_cli if self._corpus_cli is not None else self.product.cli
        if read_remote(cli, "corpus-check", *args).get("matches") is not True:
            self._block(reason)
        return args

    def _resume_cap_invalidation(self):
        pending = self.state.get("cap_invalidation")
        if pending is None and self.state.get("status") == "product_defect" and self.state.get("blocked"):
            # Older series could record the block before attempting to invalidate the product run.
            attempt = next(a for a in reversed(self.state["attempts"]) if a.get("outcome") == UNRECOVERED_WITHIN_CAP)
            row = read(self.out / attempt["directory"] / "liveprobe.json")
            pending = {"run_id": row.get("run_id"), "reason": self.state["blocked"], "confirmed": False}
            self.state["cap_invalidation"] = pending
        if pending is None or pending["confirmed"]:
            return
        if run_id := pending["run_id"]:
            receipt = self.product.cli("mark-run", "--run-id", run_id, "--flag", "invalid")
            if receipt.get("run_id") != run_id or receipt.get("invalid") is not True:
                raise RuntimeError("capped run product invalidation was not confirmed")
        pending["confirmed"] = True
        attempt = self.state["attempts"][-1]
        if attempt.get("status") == "invalidation_pending":
            attempt["status"] = "invalidation_confirmed"
        self.state["blocked"] = pending["reason"]
        self.save()

    def _resume_invalidations(self):
        for attempt in self.state["attempts"]:
            if attempt.get("status") != "invalidation_pending" or attempt.get("outcome") == UNRECOVERED_WITHIN_CAP:
                continue
            require_host_fence()
            row = read(self.out / attempt["directory"] / "liveprobe.json")
            run_id = attempt.get("run_id", row.get("run_id"))  # Older checkpoints stored the ID only in the result.
            if not run_id or run_id != row.get("run_id"):
                raise RuntimeError("pending invalidation run ID differs from the attempt")
            audit_block = f"{attempt['directory']}: awaiting clock-audit invalidation confirmation"
            audit_retry = attempt.get("invalid_reason") == "clock_audit_invalid"
            if audit_retry:
                target = self.out / attempt["directory"] / "liveprobe.json"
                hashes = {}
                if (not self._column_mode(attempt.get("column")) or attempt["phase"] != "B2"
                        or clock_audit.lookup(self.out, target, hashes) != "invalid"
                        or hashes != attempt.get("clock_audit_sha256") or row.get("settled") is not True
                        or row.get("cleanup_error") or row["marks"]["cleaned"] != self.state["cleaned_at"]):
                    raise ValueError("pending clock-audit invalidation evidence differs")
                self._verify_settlement()
            receipt = self.product.cli("mark-run", "--run-id", run_id, "--flag", "invalid")
            if receipt.get("run_id") != run_id or receipt.get("invalid") is not True:
                raise RuntimeError("pending product invalidation was not confirmed")
            if audit_retry and self.state.get("blocked") == audit_block:
                entry = self.state["columns"][attempt["column"]]
                if entry.get("blocked") not in (None, audit_block):
                    raise ValueError("column has a separate block")
                del self.state["blocked"]
                entry.pop("blocked", None)
            attempt.update(run_id=run_id, status="invalidation_confirmed")
            if audit_retry:
                self.state["b2_slot_wait"] = self._b2_wait_after(attempt)
            # Reconciliation never launches a fixture. Retain terminal classifications
            # and the last verified cleanup even if the process died before indexing it.
            if row.get("settled") is True:
                self.state["cleaned_at"] = max(self.state["cleaned_at"] or 0, row["marks"]["cleaned"])
            reason = attempt["invalid_reason"] if audit_retry else row.get("invalid_reason")
            if row.get("settled") is not True:
                self.state.setdefault("blocked", f"cleanup unverified for {attempt['directory']}")
            elif "stopped_receipt_sha256" in attempt and attempt["invalid_reason"] == SAFETY_STOP:
                self._record_terminal("safety_stop", SAFETY_STOP, block=True)
            elif reason in (SAFETY_STOP, LIVEPROBE_STRANDED, "corpus_pin_mismatch") or (
                    "corpus_manifest_mismatch" in (row.get("rag_validation") or {}).get("errors", [])):
                self.state.setdefault("blocked", f"{attempt['directory']}: {reason}")
            self.save()

    def _resume_operator_cleanups(self):
        """Closing-59: index the operator settlement of a non-cap C2 or C3 B2 row whose fixture was left unsettled.

        The row must already be invalid with a confirmed product invalidation. columns.operator_cleanup checks the
        operator-<column>/after-cap-b2-off-<n>.json evidence fail-closed against the immutable receipt. Only the block
        that this row caused (its unverified cleanup, or the mark-run write that this resume has now confirmed) is
        cleared; the series status stays, so the resume re-applies the evaluation profile as for any error exit."""
        attempts = self.state["attempts"]
        for attempt in attempts:
            column = attempt.get("column")
            if (column not in OWNER_AWARE_COLUMNS or attempt.get("slot_id") != b2_off_slot(column)
                    or attempt.get("phase") != "B2" or attempt.get("valid") is not False
                    or attempt.get("status") != "invalidation_confirmed" or "operator_cleanup" in attempt
                    or attempt.get("outcome") == UNRECOVERED_WITHIN_CAP
                    or attempt.get("invalid_reason") in (LIVEPROBE_STRANDED, SAFETY_STOP)):
                continue
            target = self.out / attempt["directory"] / "liveprobe.json"
            evidence = self.out / f"operator-{column.lower()}" / f"after-cap-b2-off-{attempt['attempt']}.json"
            if not evidence.is_file() or read(target).get("settled") is True:
                continue
            require_host_fence()
            cleanup = operator_cleanup(self.out, attempt)
            attempt.update(operator_cleanup=cleanup, receipt_sha256=file_hash(target))
            self.state["cleaned_at"] = max(self.state["cleaned_at"] or 0, cleanup["cleaned_at"])
            entry = self.state["columns"][column]
            blocked = self.state.get("blocked")
            own = blocked in (f"cleanup unverified for {attempt['directory']}",
                              f"cleanup or write outcome unverified for {attempt['directory']}")
            own = own or (attempt is attempts[-1] and str(blocked).startswith("mark-run write outcome unverified"))
            if own and entry.get("blocked") in (None, blocked):
                del self.state["blocked"]
                entry.pop("blocked", None)
                self.state.setdefault("audit", []).append({
                    "kind": "operator_cleanup_indexed", "at": self.clock(), "stopped_attempt": attempt["directory"],
                    "reason": blocked, "operator_cleanup": cleanup["path"]})
            self.save()

    def _b2_wait_after(self, previous):
        if previous["valid"] and previous["order"] == 1:
            on = previous["slot_id"].rsplit("-", 1)[0] + "-2"
            following = f"{on}-attempt-{epoch_base(self.state['attempts'], on) + 1}"  # Closing-60: monotonic numbers.
        elif previous["invalid_reason"] == "clock_audit_invalid":
            following = f"{previous['slot_id']}-attempt-{previous['attempt'] + 1}"
        else:
            return None
        target = self.out / previous["directory"] / "liveprobe.json"
        hashes = {}
        decision = clock_audit.lookup(self.out, target, hashes)
        if decision != ("valid" if previous["valid"] else "invalid") or hashes != previous["clock_audit_sha256"]:
            raise ValueError("B2 wait receipt or audit differs")
        return {"next": following, "previous": previous["directory"], "receipt_sha256": file_hash(target),
                "clock_audit_sha256": hashes}

    def _gap(self):
        wait_gap(self.state["cleaned_at"], clock=self.clock, sleep=self.sleep)

    def prepare_phase_zero(self):
        for name in dict.fromkeys(case for cases in CASES.values() for case in cases):
            case = self.registry[name]
            if not callable(case.reference_remedy):
                raise ValueError(f"missing case-author reference remedy for {name}")
            self.absent(case, NS)
            if name.endswith("d"):
                self.absent(case, COPY_NAMESPACE)
                if case.remedy_preflight:
                    case.remedy_preflight(self.product)
                    case.fixture(NS, self.spec.get("fixture_images", {}))
        inputs, host = self.preflight(self.spec, self.kube, self.product, **self._serving_checks())
        if self._serving_checks():
            active_runner_releases(inputs["runner_releases"])
        if self.freeze_file.exists():
            frozen = self._guard()
        else:
            frozen = {"inputs": inputs, "phase_zero": host}
            write_json(self.freeze_file, frozen)
            write_json(self.out / "prices.json", inputs["prices"])
        self.save()
        return frozen

    def _smoke_proofs(self):
        frozen = self.prepare_phase_zero()
        # Product-path proof records are produced by the ops agent under its brief.
        # They are bound to these exact frozen inputs before the epoch can start.
        proofs = read(self.spec["smoke_proofs"])
        try:
            cleaned_at = validate_smoke_proofs(proofs, frozen["inputs"], self.clock())
        except ValueError as exc:
            self._block(str(exc))
        self.state["cleaned_at"] = max(self.state["cleaned_at"] or 0, cleaned_at)
        write_json(self.out / "phase-zero-proofs.json", proofs)
        self.save()
        return frozen

    def _phase_zero(self):
        frozen = self._smoke_proofs()
        if self._controls() == CONTROL_RETRY:
            return CONTROL_RETRY
        self._start_epoch(frozen, self.spec["epoch_id"])

    def _start_epoch(self, frozen, epoch_id, *, column=False):
        epoch = self._write_command("corpus-epoch", "start", "--id", epoch_id)
        if epoch.get("id") != epoch_id or (column and epoch.get("manifest") is not None):
            self._block("unexpected evaluation epoch")
        self._check_corpus(frozen, [], "the new epoch does not have the expected empty evaluation corpus")
        self.state["epoch"] = epoch["id"]

    def _control_paths(self, name, revision):
        slot = control_slot(name, revision)
        invalid = self.state.get("invalid_controls", {}).get(slot, [])
        return control_paths(self.out, name, revision, invalid)

    def _record_control_binding(self, column, entry, revision):
        name = column + "d"
        paths = self._control_paths(name, revision)
        entry.update(revision=revision, control_binding=read(paths[-1] / "compatibility.json"),
                     control_attempt=len(paths))
        if len(paths) > 1:
            entry["invalid_controls"] = list(self.state["invalid_controls"][control_slot(name, revision)])

    def _controls(self, names=None, *, expected_definition=None):
        for name in (CASES["B2"] if names is None else names):
            for _ in range(MAX_ATTEMPTS):
                if self._control_attempt(name, bind=names is not None, expected_definition=expected_definition) != CONTROL_RETRY:
                    break
            else:
                return CONTROL_RETRY

    def _control_attempt(self, name, *, bind, expected_definition):
        revision = case_revision(self.registry[name]) if self.registry is not None else 1
        paths = self._control_paths(name, revision)
        path = paths[-1]
        key = path.name.removeprefix("control-")
        if (path / "liveprobe.json").exists():
            row = read(path / "liveprobe.json")
        else:
            if len(paths) > 1:
                self._verify_settlement()
                self.state["cleaned_at"] = confirmed_cleanup(self.out, self.state)
            self._gap()
            self._check_safety_stop()
            self._guard()
            index = CASES["B2"].index(name)
            launched_with = definition_fingerprint(revision)
            fingerprints = self.state.get("control_fingerprints", {})
            if any(fingerprints.get(old.name.removeprefix("control-")) != launched_with for old in paths[:-1]):
                raise ValueError("control definition changed between attempts")
            if expected_definition is not None and launched_with != expected_definition:
                raise ValueError("replacement definition changed before control")
            self.state.setdefault("control_fingerprints", {})[key] = launched_with
            self.save()
            with self.node_logs(path):
                row = self.run(self.registry[name], "off", path, seed=self.spec.get("seed", 0) + index,
                               observe=self.spec.get("observe_seconds", 300), control=True,
                               timeout=self.spec.get("timeout_seconds", 3600), product=self.product,
                               safety_stop=self._safety_requested,
                               fixture_images=self.spec.get("fixture_images"), config_hash=self.config_hash)
            if not (path / "liveprobe.json").exists():
                publish_json(path / "liveprobe.json", row)
        if row.get("revision", 1) != revision:
            raise ValueError("control case revision differs")
        stopped = row.get("invalid_reason") == SAFETY_STOP or self._safety_requested()
        if stopped:
            self.state["status"] = "safety_stop"
        if row.get("run_id") and row.get("incident_id") is not None:
            self._write_command("mark-run", "--run-id", row["run_id"], "--flag", "rehearsal")
        if row.get("settled") is not True:
            self._block(SAFETY_STOP if stopped else f"positive-control cleanup unverified for {name}")
        cleaned = row["marks"]["cleaned"]
        if "columns" in self.state:
            cleaned = max(self.state["cleaned_at"] or 0, cleaned)
        self.state["cleaned_at"] = cleaned
        if stopped:
            self._block(SAFETY_STOP)
        grade = (row.get("positive_control") or {}).get("grade", {})
        if ((name, revision) == ("C1d", 2) and row.get("invalid_reason") == "observation_insufficient"
                and only_insufficient_observations(grade)):
            if (row.get("cleanup_error") or (path / "fault-journal.json").exists()
                    or row.get("scenario") != name or row.get("rag") != "off"
                    or row.get("seed") != self.spec.get("seed", 0)
                    or type(row["marks"]["cleaned"]) not in (float, int)
                    or not math.isfinite(row["marks"]["cleaned"]) or row["marks"]["cleaned"] <= 0
                    or self.state.get("control_fingerprints", {}).get(key) != definition_fingerprint(revision)):
                self._block("invalid control evidence or cleanup unconfirmed")
            self.absent(self.registry[name], NS)
            slot = control_slot(name, revision)
            self.state.setdefault("invalid_controls", {}).setdefault(slot, []).append(file_hash(path / "liveprobe.json"))
            self.save()
            return CONTROL_RETRY
        self.save()
        if row.get("invalid_reason") or not grade.get("verified"):
            self._block(f"positive control did not pass for {name}")
        if bind or revision > 1:
            bind_control(path, self.state.get("control_fingerprints", {}).get(key), revision)

    def _freeze_corpus(self, frozen, column=None):
        if column:
            status = read_remote(self.product.cli, "corpus-epoch", "status")
            if status["epoch_id"] != self.state["epoch"]:
                self._block("column epoch changed before freeze")
        valid = [read(self.out / row["directory"] / "liveprobe.json") for row in self.state["attempts"]
                 if row["valid"] and row["phase"] in ("A", "B1") and (not column or row["column"] == column)]
        args = self._check_corpus(frozen, valid, "expected corpus content check failed")
        manifest = self._write_command("corpus-epoch", "freeze", *args)
        if manifest["epoch_id"] != self.state["epoch"]:
            self._block("frozen corpus epoch differs")
        general = [r for r in manifest["documents"] if r["kind"] != "eval_memory"]
        if general != frozen["inputs"]["general_documents"]:
            self._block("general corpus differs from Phase 0")
        status = read_remote(self.product.cli, "corpus-epoch", "status")
        if not status["matches"] or status["manifest_hash"] != digest(manifest):
            self._block("product corpus pin does not match the archived manifest")
        documents = read_remote(self.product.probe, CORPUS_DOCUMENTS)
        if column:
            indexed = {(doc["incident_id"], doc["source"]) for doc in documents}
            for row in valid:
                iid = row["engine"]["incident_id"]
                for source, expected in (("past-analysis", row["product"]["has_analysis"]),
                                         ("verified-resolution", row["resolution"]["verified"])):
                    if expected and (iid, source) not in indexed:
                        self._block(f"{column} corpus lacks {source} for incident {iid}")
            self.state["columns"][column]["training_receipts"] = {
                str(row["engine"]["incident_id"]): digest(row["resolution"]["receipts"]) for row in valid}
        suffix = f"-{column}" if column else ""
        publish_json(self.out / f"corpus-manifest{suffix}.json", manifest)
        publish_json(self.out / f"corpus-documents{suffix}.json", documents)
        self.state["manifest_hash"] = status["manifest_hash"]

    def _row_revisions(self, copy):
        for name in CASES["B2"]:
            current = case_revision(self.registry[name])
            directory = self._control_paths(name, current)[-1]
            original = self.out / control_slot(name, 1) / "liveprobe.json"
            control = directory / "liveprobe.json"
            if (copy.get("case_revisions", {}).get(name, 1) != current
                    or (current > 1 and original.exists())
                    or not control.is_file() or read(control).get("revision", 1) != current):
                raise ValueError("row-mode B2 does not support case replacement: control or F7 revision differs")
            if current > 1:
                bind_control(directory, self.state.get("control_fingerprints", {}).get(directory.name[8:]), current)

    def _copy_verdicts(self, column=None):
        names = (column + "d",) if column else CASES["B2"]
        copy = read(self.out / (f"copy-test-{column}" if column else "copy-test") / "results.json")
        if not column:
            self._row_revisions(copy)
        if column and copy.get("revision", 1) != case_revision(self.registry[names[0]]):
            self._block("copy-test case revision differs")
        if copy.get("manifest_hash") != self.state["manifest_hash"]:
            self._block("copy-test corpus does not match the frozen manifest")
        if copy.get("settled") is not True or set(copy["cases"]) != set(names):
            self._block("copy tests incomplete or cleanup unverified")
        if any(result not in {"rejected", "excluded", "eligible"} for result in copy["cases"].values()):
            self._block("invalid copy-test verdict")
        if "rejected" in copy["cases"].values():
            self._block("a d-case was recovered by replay and must be replaced")
        self.state["cleaned_at"] = max(self.state["cleaned_at"], copy["cleaned_at"])
        return copy["cases"]

    def _b2_cases(self, column=None):
        verdicts = self._copy_verdicts(column)
        if column:
            pin = read_remote(self.product.cli, "corpus-epoch", "status")
            if (pin.get("matches") is not True or pin["manifest_hash"] != self.state["manifest_hash"]
                    or pin["epoch_id"] != self.state["epoch"]):
                self._block("B2 corpus pin changed")
        docs = read_remote(self.product.probe, CORPUS_DOCUMENTS)
        try:
            check_leakage(docs, [self.registry[name] for name in verdicts])
        except RuntimeError as exc:
            self._block(clean_text(str(exc)))
        return {name for name, result in verdicts.items() if result == "eligible"}

    def _attempt_build(self):
        return read(self.freeze_file)["inputs"].get("images", {}) if self.freeze_file.is_file() else {}

    def _check_on_cap(self, slot, cap):
        if slot["phase"] == "B2" and slot["rag"] == "on":
            off = [r for r in current_rows(self.state["attempts"]) if r["valid"] and r["phase"] == "B2"
                   and r["scenario"] == slot["scenario"] and r["rag"] == "off"]
            if len(off) != 1 or measured_cap(self.out, off[0]) != cap:
                self._block("B2 arms have different run caps or lack a verified off cap")

    def _settled_before_injection(self, row, slot, definition, path):
        marks = row["marks"]
        cleaned = marks.get("cleaned")
        if ({"injection", "deadline"} & marks.keys() or row.get("settled") is not True or row.get("cleanup_error")
                or row.get("scenario") != slot["scenario"] or row.get("rag") != slot["rag"]
                or row.get("revision") != case_revision(definition)
                or not isinstance(row.get("invalid_reason"), str) or not row["invalid_reason"].strip()
                or type(cleaned) not in (int, float) or not math.isfinite(cleaned) or cleaned <= 0):
            return False
        # _run_attempt verifies absence and writes this short receipt if the runner
        # failed before creating its directory or requesting a reservation.
        if row.keys() == {"scenario", "revision", "rag", "settled", "invalid_reason", "marks"}:
            return marks.keys() == {"cleaned"}

        start = marks.get("start")
        if (not isinstance(row.get("run_id"), str) or not row["run_id"].strip() or row.get("seed") != slot["seed"]
                or type(start) not in (int, float) or not math.isfinite(start) or start <= 0
                or {"arm", "engine", "fault_state", "incident_id"} & row.keys() or row.get("rounds")):
            return False
        if (path / "fault-journal.json").exists(follow_symlinks=False):
            raise RetryableRead(f"{path.name}: pre-injection fault journal remains")
        read_remote(self.absent, definition, NS)
        # This durable product read includes all evaluation reservations, including
        # a conflicting owner's reservation that may have caused the refusal.
        if read_remote(self.product.evaluation_idle) is not True:
            raise RetryableRead(f"{path.name}: evaluation work or reservation remains")
        return True

    def _slot_cap(self, slot):
        """The run cap of one slot: B2_RUN_CAP_SECONDS for B2, the spec's run cap otherwise (wfsel sets its own)."""
        return B2_RUN_CAP_SECONDS if slot["phase"] == "B2" else self.run_cap

    def _run_slot(self, slot):
        slot = {**slot, "run_cap_seconds": self._slot_cap(slot)}
        history = [row for row in self.state["attempts"] if row["slot_id"] == slot["slot_id"]]
        prior = current_rows(history)  # Closing-60: a B2 epoch's retired rows count neither as results nor budget.
        audited = self._audited_slot(slot)
        for earlier in history:
            if audited:
                # Closing-59: a non-cap row settled by the operator also takes its clock decision here.
                pinned = earlier.get("stopped_receipt_sha256", earlier.get("receipt_sha256")
                                     if "operator_cleanup" in earlier and earlier.get("column") in OWNER_AWARE_COLUMNS
                                     else None)
                if pinned is not None and "clock_audit_sha256" not in earlier:
                    target = self.out / earlier["directory"] / "liveprobe.json"
                    if file_hash(target) != pinned:
                        self._block("stopped B2 receipt differs")
                    hashes = {}
                    if clock_audit.lookup(self.out, target, hashes) is None:
                        return "pending_audit"
                    earlier["clock_audit_sha256"] = hashes
                    if self.state.get("awaiting_clock_audit") == earlier["directory"]:
                        del self.state["awaiting_clock_audit"]
                    self.save()
                b2_audit_hashes(self.out, earlier)
            if earlier.get("corpus_manifest_mismatch"):
                self._block(f"corpus manifest mismatch for {earlier['directory']}")
        for row in prior:
            if row["valid"]:
                if slot["phase"] == "B2" and slot["rag"] == "on":
                    self._check_on_cap(slot, measured_cap(self.out, row))
                return
        definition = self.registry[slot["scenario"]]
        attempt = epoch_base(history, slot["slot_id"]) + len(prior)
        remaining = remaining_attempts(prior, audited, granted_attempts(self.state, slot["slot_id"]))
        while remaining > 0:
            attempt += 1
            self._check_safety_stop()
            name = f"{slot['slot_id']}-attempt-{attempt}"
            path = self.out / name
            target = path / "liveprobe.json"
            if self.index_only and not path.exists():
                # The audited attempt is indexed; stop as a planner safety stop instead of dispatching the next one.
                raise RuntimeError(SAFETY_STOP)
            if audited and self.state.get("awaiting_clock_audit") == name and not target.is_file():
                self._block(f"missing B2 audit target for {name}")
            if not (audited and target.exists()):
                self._gap()
            self._check_safety_stop()
            self._guard()
            if slot["phase"] == "B2":
                if slot.get("column"):
                    self._verify_f7_checkpoint(slot["column"])
                elif case_revision(definition) > 1:
                    self._row_revisions(read(self.out / "copy-test/results.json"))
                status = read_remote(self.product.cli, "corpus-epoch", "status")
                if status.get("matches") is not True or status.get("manifest_hash") != self.state["manifest_hash"]:
                    self._block("B2 corpus pin changed")
            cap = slot["run_cap_seconds"]
            existing_receipt = target.exists()
            if existing_receipt:
                row = read(target)
                marks = row["marks"]
                if "deadline" in marks and "injection" in marks:
                    duration = marks["deadline"] - marks["injection"]
                    if duration != cap:
                        entry = self.state.get("columns", {}).get(slot.get("column"), {})
                        binding = entry.get("b2_build")
                        if slot["phase"] == "B2" and binding:
                            legacy_cap = "new_runner_releases" not in binding and duration == 5400
                            if not legacy_cap:
                                self._block(f"{slot['column']} B2 receipt has a different injection deadline")
                        cap = duration  # Index a pre-upgrade receipt with its actual cap.
            elif path.exists():
                self._block(f"interrupted fixture attempt {name}")
            else:
                self._check_on_cap(slot, cap)
                self._record_activity_rule(slot, name)
                with self.node_logs(path):
                    row = self._run_attempt(definition, slot, path)
            row = self._classify_attempt(slot, row, target)
            if row.get("revision", 1) != slot.get("revision", case_revision(definition)):
                self._block("slot evidence case revision differs")
            if slot["phase"] == "B2" and slot["rag"] == "on":
                unmeasured_failure = (row.get("settled") is True and row.get("invalid_reason")
                                      and not {"injection", "deadline"}.intersection(row["marks"]))
                if (existing_receipt or unmeasured_failure) and not self._settled_before_injection(row, slot, definition, path):
                    self._check_on_cap(slot, measured_cap(self.out, {}, row))
            audit_hashes = {}
            decision = None
            capped = UNRECOVERED_WITHIN_CAP in (row.get("outcome"), row.get("invalid_reason"))
            unconfirmed = row.get("invalid_reason") == "cap_unconfirmed"
            stopped = row.get("invalid_reason") == SAFETY_STOP or self._safety_requested()
            if self.state.get("b2_slot_wait", {}).get("next") == name:
                self.state.pop("b2_slot_wait")
            if audited and row.get("settled") is True and not stopped:
                if self.state.get("awaiting_clock_audit") != name:
                    cleaned = row["marks"]["cleaned"]
                    if type(cleaned) not in (int, float) or not math.isfinite(cleaned) or cleaned <= 0:
                        self._block(f"{name}: cleanup time unconfirmed")
                    self.absent(definition, NS)
                    self.state.update(awaiting_clock_audit=name, awaiting_receipt_sha256=file_hash(target), cleaned_at=cleaned)
                    self.save()
                else:
                    if "awaiting_receipt_sha256" in self.state and file_hash(target) != self.state["awaiting_receipt_sha256"]:
                        self._block("B2 audit pause receipt differs")
                    decision = clock_audit.lookup(self.out, target, audit_hashes)
                stopped = self._safety_requested()
                if decision is None and not stopped:
                    return "pending_audit"
                self.state.pop("awaiting_clock_audit", None)
                self.state.pop("awaiting_receipt_sha256", None)
            stopped = stopped and not (capped or unconfirmed)
            if stopped:
                self.state["status"] = "safety_stop"
                self.state.pop("awaiting_clock_audit", None)
                self.state.pop("awaiting_receipt_sha256", None)
                row = {**row, "invalid_reason": SAFETY_STOP}
                if not audited:
                    publish_json(target, row)
            if capped:
                row["outcome"] = UNRECOVERED_WITHIN_CAP
                if not audit_hashes:
                    publish_json(target, row)
            reason = row.get("invalid_reason")
            pin = row.get("corpus_pin")
            check_pin = not reason or (reason == "observation_insufficient" and pin is not None)
            mismatch = "corpus_manifest_mismatch" in (row.get("rag_validation") or {}).get("errors", [])
            if slot["phase"] == "B2" and not capped and check_pin:
                mismatch |= (not pin or pin.get("epoch_id") != self.state["epoch"]
                             or pin.get("manifest_hash") != self.state["manifest_hash"])
            if mismatch and not reason:
                row["invalid_reason"] = "corpus_pin_mismatch"
                if not audit_hashes:
                    publish_json(target, row)
            if (decision == "invalid" and not mismatch and not stopped and not unconfirmed
                    and not row.get("cleanup_error") and row.get("invalid_reason") not in (SAFETY_STOP, "corpus_pin_mismatch")):
                reason = "clock_audit_invalid"
                row = {**row, "invalid_reason": reason}
                capped = False
            measured_failure = (capped and decision == "valid" and not stopped and not unconfirmed and not mismatch
                                and self._measured_failure_allowed(slot, row))
            if measured_failure:
                # Owner rule (2026-12-11): an audited C1 B2 run that reached the cap is the arm's measured result.
                capped = False
                row = {**row, "invalid_reason": None}
            valid = row.get("settled") is True and not capped and not row.get("invalid_reason")
            incident_id = row.get("incident_id", (row.get("engine") or {}).get("incident_id"))
            attempt_record = {**slot, "run_cap_seconds": cap, "attempt": attempt, "directory": name,
                              "valid": valid, "invalid_reason": row.get("invalid_reason")}
            if measured_failure:
                attempt_record.update(outcome=UNRECOVERED_WITHIN_CAP, measured_failure=True)
            if "build" not in attempt_record:
                attempt_record["build"] = self._attempt_build()
            if name in self._activity_rule_attempts(slot):
                attempt_record["activity_rule"] = ACTIVITY_RULE
            if name in self._rule_attempts(slot, "hint_rule"):
                # Closing-68: the column's recorded rule (the C3 set for C3, closing-60 for C2).
                attempt_record["hint_rule"] = self.state["columns"][slot["column"]]["hint_rule"].get("rule", HINT_RULE)
            if name in self._rule_attempts(slot, "terminal_rule"):
                attempt_record["terminal_rule"] = c3_retry.CONTINUE_RULE
                suppressed = self.out / c3_retry.TERMINAL_DIR / f"{name}.json"
                if suppressed.is_file():
                    attempt_record["non_terminal_code_actions"] = {"path": str(suppressed.relative_to(self.out)),
                                                                   "sha256": file_hash(suppressed)}
            if name in self._rule_attempts(slot, "grader_ride_out_rule"):
                attempt_record["grader_ride_out_rule"] = c3_retry.RIDE_OUT_RULE
                ride_outs = self.out / c3_retry.RIDE_OUT_DIR / f"{name}.json"
                if ride_outs.is_file():
                    attempt_record["grader_ride_outs"] = {"path": str(ride_outs.relative_to(self.out)),
                                                          "sha256": file_hash(ride_outs)}
            if name in self._rule_attempts(slot, "grader_deferral_rule"):
                attempt_record["grader_deferral_rule"] = c3_retry.DEFER_RULE
            if name in self._rule_attempts(slot, "read_effect_rule"):
                attempt_record["read_effect_rule"] = READ_EFFECT_RULE
            if name in self._rule_attempts(slot, "grading_rule"):
                attempt_record["grading_rule"] = c3_grading.CPU_FLOOR_RULE
            if name in self._rule_attempts(slot, "retry_grading_rule"):
                attempt_record["retry_grading_rule"] = c3_grading.RETRY_RULE
            if name in self._rule_attempts(slot, "transport_rule"):
                attempt_record["transport_rule"] = RIDE_OUT_RULE
                outages = self.out / OUTAGE_DIR / f"{name}.json"
                if outages.is_file():
                    attempt_record["transport_outages"] = {"path": str(outages.relative_to(self.out)),
                                                           "sha256": file_hash(outages)}
            if stopped and audited:
                attempt_record["stopped_receipt_sha256"] = file_hash(target)
                if not audit_hashes:
                    self.state["awaiting_clock_audit"] = name
            if audit_hashes:
                attempt_record["clock_audit_sha256"] = audit_hashes
            if mismatch:
                attempt_record["corpus_manifest_mismatch"] = True
            if not valid:
                self.state["attempts"].append(attempt_record)
            if unconfirmed:
                self._block(f"{name}: cap_unconfirmed")
            if capped:
                attempt_record["outcome"] = UNRECOVERED_WITHIN_CAP
                restart = f"{UNRECOVERED_WITHIN_CAP}. The series must restart from Phase A after a product fix."
                if slot.get("column"):
                    restart = f"{UNRECOVERED_WITHIN_CAP}. Restart column {slot['column']} after a product fix."
                if row.get("activity_verification") == "pending":
                    restart += " Operator activity unverified."
                    attempt_record["activity_verification"] = "pending"
                attempt_record["invalid_reason"] = restart
                self.state.update(status="product_defect", cap_invalidation={
                    "run_id": row.get("run_id"), "reason": f"{name}: {restart}", "confirmed": False,
                })
                attempt_record.update(status="invalidation_pending", run_id=row.get("run_id"))
                self.save()
                self._resume_cap_invalidation()
                if row.get("settled") is True:
                    self.absent(definition, NS)
                    self.state["cleaned_at"] = row["marks"]["cleaned"]
                    self.save()
                raise RuntimeError(self.state["blocked"])
            if not valid and row.get("run_id") and incident_id is not None:
                attempt_record.update(status="invalidation_pending", run_id=row.get("run_id"))
                self.save()
                if reason == "clock_audit_invalid" and audit_hashes:
                    try:
                        receipt = self.product.cli("mark-run", "--run-id", row["run_id"], "--flag", "invalid")
                    except REMOTE_ERRORS:
                        self._block(f"{name}: awaiting clock-audit invalidation confirmation")
                else:
                    receipt = self._write_command("mark-run", "--run-id", row["run_id"], "--flag", "invalid")
                if receipt.get("run_id") != row["run_id"] or receipt.get("invalid") is not True:
                    self._block(f"{name}: product invalidation not confirmed")
            if row.get("settled") is not True:
                if attempt_record.get("status") == "invalidation_pending":
                    attempt_record["status"] = "invalidation_confirmed"
                self._block(SAFETY_STOP if stopped else f"cleanup or write outcome unverified for {name}")
            self.absent(definition, NS)
            self.state["cleaned_at"] = row["marks"]["cleaned"]
            if valid:
                self.state["attempts"].append(attempt_record)
            elif attempt_record.get("status") == "invalidation_pending":
                attempt_record["status"] = "invalidation_confirmed"
            if audited and (valid and slot["order"] == 1 or reason == "clock_audit_invalid"):
                self.state["b2_slot_wait"] = self._b2_wait_after(attempt_record)
            if stopped:
                self._block(SAFETY_STOP)
            if row.get("invalid_reason") == LIVEPROBE_STRANDED:
                self._block(f"{name}: {LIVEPROBE_STRANDED}")
            self.save()
            if mismatch or row.get("invalid_reason") == "corpus_pin_mismatch":
                self._block(f"corpus manifest mismatch for {name}")
            if valid:
                if slot["phase"] == "B2" and slot["rag"] == "on":
                    self._check_on_cap(slot, measured_cap(self.out, attempt_record, row))
                return
            if not audit_hashes or reason != "clock_audit_invalid":
                remaining -= 1
        self._block(f"{RERUN_LIMIT}{slot['slot_id']}")

    def _classify_attempt(self, slot, row, target):
        """The receipt of a new or resumed attempt before Series indexes it; unchanged here.

        The workflow-selection driver (evaluation.compound.wfsel) classifies its own attempts here; it must be
        idempotent, since a resumed attempt passes through it again."""
        return row

    def _activity_rule_attempts(self, slot):
        return self._rule_attempts(slot, "activity_rule")

    def _rule_attempts(self, slot, key):
        return self.state.get("columns", {}).get(slot.get("column"), {}).get(key, {}).get("attempts", [])

    def _record_activity_rule(self, slot, name):
        """Closing-57: persist, before dispatch, that this C2 or C3 attempt runs under the owner-aware audit.

        The attempt row is written later (after a B2 clock audit, possibly by another process), so the column entry
        keeps the dispatched directories and the row copies the rule from there. A receipt indexed without dispatch
        (such as one produced before this rule) is never marked."""
        column = slot.get("column")
        entry = self.state.get("columns", {}).get(column)
        reason = getattr(self, "c3_rules_reason", None)  # Test doubles call this unbound.
        if (column == c3_retry.COLUMN and entry is not None and reason and not entry.get("hint_rule")
                and slot.get("phase") in c3_retry.HINT_PHASES):
            # Closing-69: a fresh C3 directory records the owner's C3 rules before its first A, B1 or B2 dispatch.
            c3_retry.record_fresh(self.state, reason=reason, clock=self.clock)
        reason = getattr(self, "c3_continue_reason", None)
        if (column == c3_retry.COLUMN and entry is not None and reason and not entry.get("terminal_rule")
                and slot.get("phase") in c3_retry.CONTINUE_PHASES):
            # Closing-73: a fresh C3 directory records the closing-72 rule before its first A or B1 dispatch.
            c3_retry.record_fresh_continue(self.state, reason=reason, clock=self.clock)
        if column in OWNER_AWARE_COLUMNS and entry is not None:
            # Closing-59: the transport ride-out is recorded the same way.
            for key, rule in (("activity_rule", ACTIVITY_RULE), ("transport_rule", RIDE_OUT_RULE)):
                attempts = entry.setdefault(key, {"rule": rule, "attempts": []})["attempts"]
                if name not in attempts:
                    attempts.append(name)
            # Closing-61: unapplied read-only dependency effects are not unknown writes.
            attempts = entry.setdefault("read_effect_rule", read_effect_rule_record())["attempts"]
            if name not in attempts:
                attempts.append(name)
            if slot.get("scenario") in c3_grading.SCENARIOS:
                # Closing-67: C3 A and B1 attempts are graded with the 1-core stock CPU floor.
                rule = entry.setdefault("grading_rule", c3_grading.rule_record())
                # This process's registry, per dispatched attempt, for the planner's check (review note).
                rule.setdefault("applied_by_attempt", {})[name] = dict(c3_grading.LAST_APPLIED)
                if name not in rule["attempts"]:
                    rule["attempts"].append(name)
                if any(c3_grading.LAST_APPLIED_RETRY.values()):
                    # Closing-70: zero retries also count as damped, for attempts dispatched by a process that
                    # loaded the relaxed check (a series started after the rule was merged).
                    rule = entry.setdefault("retry_grading_rule", c3_grading.retry_rule_record())
                    rule.setdefault("applied_by_attempt", {})[name] = dict(c3_grading.LAST_APPLIED_RETRY)
                    if name not in rule["attempts"]:
                        rule["attempts"].append(name)
            if hinted_attempt(column, slot["phase"], entry):
                # Closing-60: C2 B2 attempts after the restart run with the strategy hints. Closing-68: C3 attempts
                # once the owner's C3 retry is recorded (the C3 entry already holds its rule record).
                attempts = entry.setdefault("hint_rule", hint_rule_record())["attempts"]
                if name not in attempts:
                    attempts.append(name)
            if c3_retry.hinted(column, slot["phase"], entry):
                # Closing-77: C3 attempts dispatched from now on run under the hint set that names the caller.
                attempts = entry.setdefault("caller_hint_rule", c3_retry.caller_hint_record())["attempts"]
                if name not in attempts:
                    attempts.append(name)
            if c3_retry.non_terminal(column, slot["phase"], entry):
                # Closing-72: a failed cross-workload code-action verification does not end this attempt.
                attempts = entry["terminal_rule"]["attempts"]
                if name not in attempts:
                    attempts.append(name)
            if column == c3_retry.COLUMN and entry.get("hint_rule", {}).get("rule") == c3_retry.HINT_RULE:
                # Closing-68: C3 attempts after the owner's retry decision ride out a grader metrics gap.
                attempts = entry.setdefault("grader_ride_out_rule", c3_retry.ride_out_record())["attempts"]
                if name not in attempts:
                    attempts.append(name)
            if c3_retry.deferred(column, slot["phase"], entry):
                # Closing-75: a C3 A or B1 grade whose metrics stay unreadable is deferred, not ended as invalid.
                attempts = entry.setdefault("grader_deferral_rule", c3_retry.deferral_record())["attempts"]
                if name not in attempts:
                    attempts.append(name)
            self.save()

    @contextmanager
    def _transport(self, slot, path):
        """Closing-59: ride out short transport loss in a C2 or C3 attempt; C1 runs exactly as before."""
        if slot.get("column") not in OWNER_AWARE_COLUMNS:
            yield self.product
            return
        with ride_out_transport(self.out / OUTAGE_DIR / f"{path.name}.json", path.name,
                                clock=self.clock, sleep=self.sleep) as ride_out:
            yield ride_out.product(self.product)

    def _run_attempt(self, definition, slot, path):
        try:
            hinted = path.name in self._rule_attempts(slot, "hint_rule")
            column = slot.get("column")
            ride_out = path.name in self._rule_attempts(slot, "grader_ride_out_rule")
            sidecar = self.out / c3_retry.RIDE_OUT_DIR / f"{path.name}.json"
            defer = path.name in self._rule_attempts(slot, "grader_deferral_rule")
            with owner_aware_rollbacks(column), read_effects(column), strategy_hints(hinted, **hint_set(column)), \
                    c3_retry.grader_ride_out(column if ride_out else None, sidecar, defer=defer), \
                    self._transport(slot, path) as product:
                if path.name in self._rule_attempts(slot, "terminal_rule"):
                    # Closing-72: outermost, so its reads still go through the transport ride-out.
                    product = c3_retry.NonTerminalCodeAction(
                        product, self.out / c3_retry.TERMINAL_DIR / f"{path.name}.json", clock=self.clock)
                return self.run(definition, slot["rag"], path, seed=slot["seed"],
                                observe=self.spec.get("observe_seconds", 300),
                                timing=slot_timing(self.spec, slot["slot_id"]),
                                timeout=self.spec.get("timeout_seconds", 3600), run_cap=slot["run_cap_seconds"],
                                fence_margin=self.fence_margin, config_hash=self.config_hash,
                                product=product, safety_stop=self._safety_requested,
                                fixture_images=self.spec.get("fixture_images"))
        except Exception as exc:
            # An attempted run owns the directory before any reservation
            # dispatch. Only its runner can attest settlement.
            if path.exists():
                self._block(f"attempt {path.name} did not produce a complete settlement record")
            self.absent(definition, NS)
            path.mkdir(mode=0o700, exist_ok=True)
            row = {"scenario": definition.name, "revision": case_revision(definition), "rag": slot["rag"], "settled": True,
                   "invalid_reason": clean_text(str(exc)), "marks": {"cleaned": self.clock()}}
            write_json(path / "liveprobe.json", row)
            return row

    def _bind_b2_order(self):
        checked_spec(self.spec, self.out, self.state)
        if "b2_order" not in self.state:
            self.state["b2_order"] = list(B2_ORDER)
            self.save()

    def execute(self, phase, *, preflight_only=False):
        self._resume_terminal()
        completed = self.state["completed"]
        if "columns" in self.state:
            raise ValueError("use --column to continue a column series")
        if preflight_only:
            if "B2" in completed:
                return read(self.freeze_file)
        else:
            if phase in completed:
                return
            if phase != PHASES[len(completed)]:
                raise ValueError("series phases must run in protocol order")
        self._bind_b2_order()
        with self._active_execution():
            if preflight_only:
                return self.prepare_phase_zero()
            if self._execute_phase(phase) == CONTROL_RETRY:
                return CONTROL_RETRY
            self._check_safety_stop()
            completed.append(phase)
            if phase == "B2":
                self._record_terminal("complete")
                self._restore_settings()
            else:
                self.save()

    @contextmanager
    def _active_execution(self):
        try:
            if (not self.state.get("status") and self.state.get("audit")
                    and self.state.get("settings_restore", {}).get("status") == "verified"):
                # A resumed execution owns a fresh baseline restoration at its next terminal exit.
                self.state.pop("settings_restore")
                self.save()
            self._check_safety_stop()
            self._resume_evaluation()
            yield
        except SafetyStop:
            self._record_terminal("safety_stop", SAFETY_STOP, block=True)
            raise
        except (Exception, KeyboardInterrupt) as exc:
            if self.state.get("status") == "complete":
                raise
            reason = self.state.get("blocked") or clean_text(str(exc)) or type(exc).__name__
            stopped = (reason == SAFETY_STOP or isinstance(exc, KeyboardInterrupt)
                       or self.state.get("status") == "safety_stop")
            defect = self.state.get("status") == "product_defect"
            retryable = isinstance(exc, (RetryableRead, OSError, TimeoutExpired))
            status = ("safety_stop" if stopped else "product_defect" if defect
                      else "retryable_error" if retryable else "error")
            block = (stopped or defect or bool(self.state.get("blocked"))
                     or isinstance(exc, (KeyError, TypeError, ValueError)))
            self._record_terminal(status, SAFETY_STOP if stopped else reason, block=block)
            try:
                self._resume_cap_invalidation()
                self._restore_settings()
            except (Exception, KeyboardInterrupt) as restore_error:
                exc.add_note(clean_text(str(restore_error)))
            raise

    def execute_column(self, column, carry_from=None):
        if self.state.get("active_column") == "C4":
            raise ValueError("use --c4 to continue a C4 series")
        if self.state.get("active_column") == "WF":
            raise ValueError("use --wf to continue a WF series")
        local = self.state.get("columns", {}).get("C1", {})
        if (column == "C1" and "control" in local.get("completed", ()) and not local.get("source_dir")
                and local.get("revision", 1) == 1 and case_revision(self.registry["C1d"]) == 2):
            reproduction_for_control(self.out, self.state, self.spec)
        if self.state.get("pending_b2_build"):
            active = self.state.get("active_column")
            raise ValueError("run --rebind-c1-b2 before continuing C1" if active == "C1"
                             else f"run --rebind-b2 before continuing {active}")
        # Closing-56: any earlier column whose B2 changed build in this directory hands off through a fresh one.
        if any(self.state.get("columns", {}).get(prev, {}).get("b2_build")
               and not self.state["columns"][prev].get("source_dir")
               for prev in COLUMNS[:COLUMNS.index(column)]):
            raise ValueError("continue the next column in a fresh directory with --carry-columns-from")
        if column in ("C2", "C3") and self.state["completed"] == ["0"]:
            name = column + "d"
            binding = self.out / control_slot(name, 1) / "compatibility.json"
            recorded = self.state.get("control_fingerprints", {}).get(name)
            if binding.is_file():
                recorded = read(binding)["harness_sha256"]
            if recorded is None and (self.out / "operator-phase0/ready.json").is_file():
                provenance = read(self.out / "operator-phase0/ready.json")["checks"]["harness_provenance"]
                recorded = control_fingerprint(provenance)
            if recorded is not None and recorded != control_fingerprint():
                raise ValueError(f"Phase 0 shared-module fingerprint changed. Start a new directory with "
                                 f"--out {self.out.parent / 'series-next'} --carry-columns-from {self.out}")
        self._resume_terminal()
        if self.state["completed"] not in ([], ["0"]) or any("column" not in row for row in self.state["attempts"]):
            raise ValueError("only row Phase 0 can precede column mode")
        columns = self.state.get("columns", {})
        if carry_from and str(Path(carry_from).resolve()) == self.state.get("carried_from"):
            carry_from = None  # The handoff was already durably published.
        if carry_from:
            if columns or Path(carry_from).resolve() == self.out.resolve():
                raise ValueError("carry requires a fresh destination")
            columns = completed_prefix(Path(carry_from), effective_spec(self.spec), slots, checked_spec)
            # Closing-56: the latest carried column with a B2 build change names the active runner releases.
            for name in reversed(COLUMNS):
                carried = columns.get(name, {})
                if bindings := b2_bindings(carried):
                    stage = Path(carried["source_dir"]) / b2_stage(len(bindings) - 1, name)
                    active_runner_releases(read(stage / "freeze.json")["inputs"]["runner_releases"])
                    break
            cleaned = confirmed_cleanup(Path(carry_from), read(Path(carry_from) / "series.json"))
        index = COLUMNS.index(column)
        if any(columns.get(prev, {}).get("completed") != list(STEPS) for prev in COLUMNS[:index]):
            raise ValueError("series columns must run in protocol order")
        if columns.get(column, {}).get("completed") == list(STEPS):
            if carry_from:
                raise ValueError("select the first unfinished column for carry")
            return
        self._bind_b2_order()
        with self._active_execution():
            if carry_from:
                self.state["carried_from"] = str(Path(carry_from).resolve())
                self.state["cleaned_at"] = max(self.state["cleaned_at"] or 0, cleaned)
            self._archive_spec()
            self.state.update(columns=columns, column_spec_hash=spec_group(self.spec), active_column=column)
            entry = columns.setdefault(column, {"completed": []})
            self.save()
            done = entry["completed"]
            row_zero = self.state["completed"] == ["0"]
            if "control" in done and self._resume_column_control(column, entry) == CONTROL_RETRY:
                return CONTROL_RETRY
            for step in STEPS[len(done):]:
                self._check_safety_stop()
                if step == "control":
                    if self._column_control(column, entry, row_zero) == CONTROL_RETRY:
                        return CONTROL_RETRY
                else:
                    frozen = self._guard()
                    if not (step == "B2" and entry.get("b2_build")) and digest(frozen["inputs"]) != entry["freeze_hash"]:
                        self._block("column freeze group changed")
                    if step == "epoch":
                        self._column_epoch(column, frozen, row_zero)
                        entry["epoch"] = self.state["epoch"]
                    elif step == "freeze":
                        self._freeze_corpus(frozen, column)
                        entry["manifest_hash"] = self.state["manifest_hash"]
                    elif step == "F7":
                        summary = self.out / f"copy-test-{column}" / "results.json"
                        if not summary.exists() or (entry.get("revision") == 2 and
                                read(summary).get("replacement") and read(summary).get("revision") == 1):
                            return "awaiting_f7"
                        number = read(summary)["attempt"]
                        trial_retry = column == "C1" and entry.get("control_binding") == R2_BINDING and number >= 2
                        if trial_retry:
                            verify_retry_checkpoint(self.out, self.state, number)
                            if number >= 3:
                                effective, _, _ = inspect_copy(self.out, column, refresh=True)
                                if effective == "pending_audit":
                                    return effective
                        verdict = self._copy_verdicts(column)[column + "d"]
                        verified, hashes = copy_evidence(self.out, column)
                        if verified != verdict:
                            self._block("column F7 verdict differs from trials")
                        if trial_retry and verdict == "excluded":
                            return "awaiting_f7"
                        entry.update(copy_verdict=verdict, f7_sha256=hashes)
                    else:
                        if self._column_slots(column, step, entry) == "pending_audit":
                            return "pending_audit"
                self._check_safety_stop()
                if step == "B2":
                    if (column == "C1" and entry.get("control_binding") == R2_BINDING and entry["copy_verdict"] == "eligible"
                            or column != "C1" and entry.get("b2_build")):
                        self._verify_completion_directories()
                    hashes = self._verify_f7_checkpoint(column)
                    verify_attempts(self.out, column, entry, self.state["attempts"], slots,
                                    self.spec.get("seed", 0), entry["copy_verdict"])
                    entry["evidence_sha256"] = evidence_hashes(self.out, column, self.state["attempts"], hashes)
                done.append(step)
                if column == COLUMNS[-1] and step == "B2":
                    self._record_terminal("complete")
                    self._restore_settings()
                else:
                    self.save()

    def _archive_spec(self):
        path = self.out / "source-spec.json"
        if not path.exists():
            if self.source_spec is None:
                publish_json(path, self.spec)
            else:
                data = self.source_spec.read_bytes()
                if json.loads(data) != self.spec:
                    raise ValueError("source spec changed since startup")
                with NamedTemporaryFile(dir=self.out, delete=False) as stream:
                    temporary = Path(stream.name)
                try:
                    temporary.write_bytes(data)
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
        if read(path) != self.spec:
            raise ValueError("archived source spec differs")

    def _column_control(self, column, entry, row_zero):
        index = COLUMNS.index(column)
        previous = self.state["columns"][COLUMNS[index - 1]] if index else {}
        local_preflight = row_zero or (previous and "source_dir" not in previous)
        frozen = self._guard() if local_preflight else self._smoke_proofs()
        if "source_dir" in previous:
            root = Path(previous["source_dir"])
            if bindings := b2_bindings(previous):
                root = root / b2_stage(len(bindings) - 1, COLUMNS[index - 1])
            origin = read(root / "freeze.json")["inputs"]
            if any(self.state["columns"].get(prev, {}).get("b2_build") for prev in COLUMNS[:index]):
                active_runner_releases(origin["runner_releases"])
            if origin["runner_releases"] != frozen["inputs"]["runner_releases"]:
                self._block("carried runner releases differ")
        entry.update(build=frozen["inputs"]["images"], freeze_hash=digest(frozen["inputs"]))
        self.save()
        if row_zero:
            name = column + "d"
            revision = case_revision(self.registry[name])
            paths = self._control_paths(name, revision)
            path = paths[-1]
            bind_control(path, self.state.get("control_fingerprints", {}).get(path.name.removeprefix("control-")), revision)
            if (read(self.out / "phase-zero-proofs.json")["freeze_hash"] != entry["freeze_hash"]
                    or not passing_control(self.out, column, self.spec.get("seed", 0), revision,
                                           self.state.get("invalid_controls", {}).get(control_slot(name, revision), []))):
                self._block(f"row Phase 0 control evidence differs for {column}")
        elif self._controls((column + "d",)) == CONTROL_RETRY:
            return CONTROL_RETRY

        revision = case_revision(self.registry[column + "d"])
        if revision > 1:
            self._record_control_binding(column, entry, revision)

    def _resume_column_control(self, column, entry):
        name = column + "d"
        revision = case_revision(self.registry[name])
        prior = entry.get("revision", 1)
        if prior == revision:
            if revision > 1:
                verify_revision_control(self.out, column, entry, self.spec.get("seed", 0), revision)
            return
        if ((name, prior, revision) != ("C1d", 1, 2) or entry["completed"] != list(STEPS[:5])
                or any(row["phase"] == "B2" for row in self.state["attempts"])
                or any(self.out.glob("B2-*-attempt-*")) or definition_fingerprint(revision) != R2_HARNESS):
            raise ValueError("unrecognized case definition replacement")
        old = self.out / "control-C1d"
        root = self.out / "copy-test-C1"
        base = root / "results.json"
        archive = replaced_attempt(root / "attempt-1/results.json")
        if (not archive or list(root.glob("attempt-*")) != [root / "attempt-1"]
                or archive["manifest_hash"] != entry["manifest_hash"]
                or self.state["manifest_hash"] != entry["manifest_hash"] or self.state["epoch"] != entry["epoch"]
                or file_hash(old / "liveprobe.json") != R1_CONTROL
                or read(old / "compatibility.json") != {"control_sha256": R1_CONTROL, "harness_sha256": R1_HARNESS}
                or file_hash(self.out / "corpus-documents-C1.json") != R1_DOCUMENTS
                or digest(read(self.out / "corpus-manifest-C1.json")) != entry["manifest_hash"]
                or read(base) not in (archive, {"attempt": 1, "settled": False, "manifest_hash": entry["manifest_hash"]})):
            raise ValueError("replacement archive differs")
        frozen = self._guard()
        if (digest(frozen["inputs"]) != entry["freeze_hash"] or frozen["inputs"]["images"] != entry["build"]
                or read(self.out / "phase-zero-proofs.json")["freeze_hash"] != entry["freeze_hash"]):
            raise ValueError("replacement column freeze changed")
        pin = read_remote(self.product.cli, "corpus-epoch", "status")
        docs = read_remote(self.product.probe, CORPUS_DOCUMENTS)
        if (pin.get("matches") is not True or pin.get("manifest_hash") != entry["manifest_hash"]
                or pin.get("epoch_id") != entry["epoch"] or docs != read(self.out / "corpus-documents-C1.json")):
            raise ValueError("replacement column pin or documents changed")
        check_leakage(docs, [self.registry[name]])
        verify_attempts(self.out, column, entry, self.state["attempts"], slots, self.spec.get("seed", 0), "excluded")
        inputs = replacement_inputs(self.out, self.state["attempts"])
        reproduction_attempt, cleaned = reproduction_for_control(self.out, self.state, self.spec)
        self._verify_settlement()
        publish_json(base, archive)
        self.state["cleaned_at"] = max(self.state["cleaned_at"], archive["cleaned_at"], cleaned)
        self.save()
        if self._controls((name,), expected_definition=R2_HARNESS) == CONTROL_RETRY:
            return CONTROL_RETRY
        self._record_control_binding(column, entry, revision)
        entry.update(replacement_inputs=inputs, reproduction_attempt=reproduction_attempt)
        self.save()

    def _column_epoch(self, column, frozen, row_zero):
        epoch = self.spec["epoch_id"]
        status = read_remote(self.product.cli, "corpus-epoch", "status")
        if column == COLUMNS[0]:
            if row_zero:
                if status["epoch_id"] != epoch or status["manifest_hash"] is not None or self.state["epoch"] != epoch:
                    self._block("row Phase 0 epoch differs")
                self._check_corpus(frozen, [], "row Phase 0 epoch is no longer empty")
                return
            if status["epoch_id"] == epoch:
                # A new directory can also restart a failed first column on a persistent database.
                self._start_epoch(frozen, digest(["restart", epoch]), column=True)
        else:
            epoch += "-" + column
            previous = self.state["columns"][COLUMNS[COLUMNS.index(column) - 1]]
            if "source_dir" in previous:
                # start(id) is idempotent. Displace an abandoned epoch of the same
                # name on the redeployed database before starting the new build's A.
                if status["epoch_id"] == epoch:
                    self._start_epoch(frozen, self.spec["epoch_id"], column=True)
            else:
                entry = self.state["columns"][column]
                resuming_start = (entry.get("starting_epoch") == epoch and status["epoch_id"] == epoch
                                  and status["manifest_hash"] is None)
                if not resuming_start and (status.get("matches") is not True or status["epoch_id"] != previous["epoch"]
                                           or status["manifest_hash"] != previous["manifest_hash"]):
                    self._block("previous column corpus is no longer frozen at its B2 pin")
                entry["starting_epoch"] = epoch
                self.save()
        self._start_epoch(frozen, epoch, column=True)
        self.state["columns"][column].pop("starting_epoch", None)

    def _verify_completion_directories(self):
        indexed = {r["directory"] for r in self.state["attempts"]}
        present = {p.name for phase in CASES for p in self.out.glob(f"{phase}-*-attempt-*")}
        if present != indexed:
            raise ValueError("unindexed or missing attempt at B2 completion checkpoint")

    def _verify_f7_checkpoint(self, column):
        entry = self.state["columns"][column]
        if entry.get("b2_build"):
            verify_b2_build(self.out, entry, self.state["attempts"], column)
        if entry.get("revision", 1) > 1:
            verify_revision_control(self.out, column, entry, self.spec.get("seed", 0), case_revision(self.registry[column + "d"]))
        verdict, hashes = copy_evidence(self.out, column)
        if verdict != entry["copy_verdict"] or hashes != entry.get("f7_sha256"):
            self._block("F7 evidence changed after verification")
        return hashes

    def _column_slots(self, column, phase, entry):
        case = column_cases(column)[phase]
        if phase == "B2":
            self._verify_f7_checkpoint(column)
            allowed = self._b2_cases(column)
            if bool(allowed) != (entry["copy_verdict"] == "eligible"):
                self._block("column F7 verdict changed")
            if case not in allowed:
                return
        else:
            status = read_remote(self.product.cli, "corpus-epoch", "status")
            if status["epoch_id"] != entry["epoch"] or status["manifest_hash"] is not None:
                self._block("column training epoch changed")
        for slot in slots(phase, self.spec.get("seed", 0)):
            if slot["scenario"] == case:
                build = entry.get("b2_build", {}).get("new_build", entry["build"]) if phase == "B2" else entry["build"]
                if phase == "B2" and "new_runner_releases" in entry.get("b2_build", {}):
                    slot = {**slot, "runner_releases": entry["b2_build"]["new_runner_releases"]}
                result = self._run_slot({**slot, "column": column, "build": build,
                                         "revision": case_revision(self.registry[case])})
                if result == "pending_audit":
                    return result

    def _execute_phase(self, phase):
        if phase == "0":
            return self._phase_zero()
        else:
            frozen = self._guard()
            if phase == "freeze":
                self._freeze_corpus(frozen)
            else:
                allowed = self._b2_cases() if phase == "B2" else set(CASES[phase])
                for slot in slots(phase, self.spec.get("seed", 0)):
                    if slot["scenario"] in allowed:
                        self._run_slot(slot)


def main():
    with startup_signals() as (initialize, interrupted):
        _main(initialize, interrupted)


def _main(initialize, interrupted):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--phase", choices=PHASES)
    mode.add_argument("--column", choices=COLUMNS)
    mode.add_argument("--clear-safety-stop", action="store_true")
    # Closing-56: the generic names act on the active column (C1, C2 or C3); the C1 names remain aliases.
    mode.add_argument("--rebind-c1-b2", "--rebind-b2", action="store_true", help="commit the prepared B2 build")
    mode.add_argument("--restore-pending-c1-b2", "--restore-pending-b2", action="store_true",
                      help="restore the staged baseline while rebind is pending")
    mode.add_argument("--grant-c1-b2-attempt", "--grant-b2-attempt", action="store_true",
                      help="record one owner-authorized extra B2 off attempt of the active column after the budget is exhausted")
    mode.add_argument("--stop-at-b2-boundary", action="store_true",
                      help="closing-63: safety-stop at the B2 off boundary after an operator-settled C2/C3 attempt")
    mode.add_argument("--raise-b2-off-cap", action="store_true",
                      help="closing-62: record the owner's raised B2 off-attempt cap (5) for the active C2 or C3 column")
    mode.add_argument("--enable-b2-audit", choices=COLUMNS[1:],
                      help="record that this column's B2 runs pause for the clock audit (C1 always does)")
    mode.add_argument("--restart-b2-under-hints", action="store_true",
                      help="closing-60: restart the active C2 B2 (off, then on) under the strategy hints")
    mode.add_argument("--c3-continue", action="store_true",
                      help="closing-72: record the non-terminal code-action rule and the C3 A and B1 caps of 6")
    mode.add_argument("--retry-c3-under-hints", action="store_true",
                      help="closing-68: record the owner's C3 retry (C3 hints in A, B1 and B2; C3 A cap 6)")
    mode.add_argument("--allow-c1-b2-measured-failure", "--allow-b2-measured-failure", action="store_true",
                      help="record the owner rule that an audited C1 B2 cap outcome is the arm's measured result")
    mode.add_argument("--c4", action="store_true",
                      help="C4 Part A: run or resume the C4 driver (evaluation.compound.c4)")
    mode.add_argument("--c4-pilot-rerun", action="store_true",
                      help="C4: record the planner's decision (--grant-reason) to run the pilot once more")
    mode.add_argument("--c4-accept-pilot", action="store_true",
                      help="C4: record the planner's decision (--grant-reason) that a gated pilot is acceptable")
    mode.add_argument("--wf", action="store_true",
                      help="workflow selection (2026-12-16): run or resume the forced-level driver "
                           "(evaluation.compound.wfsel)")
    parser.add_argument("--grant-reason", help="owner decision recorded with --grant-b2-attempt or the rule")
    parser.add_argument("--prepare-c1-b2-build", "--prepare-b2-build", action="store_true",
                        help="clear against the staged B2 build of the active column")
    parser.add_argument("--carry-columns-from", type=Path)
    parser.add_argument("--c3-continue-reason",
                        help="closing-73: with --column C3, record the closing-72 non-terminal rule before the first "
                             "C3 attempt of a fresh directory (quotes the owner's decision)")
    parser.add_argument("--c3-rules-reason",
                        help="closing-69: with --column C3, record the owner's C3 hint and ride-out rules before the "
                             "first C3 attempt of a fresh directory (quotes all three decisions)")
    parser.add_argument("--index-only", action="store_true",
                        help="with --column: index the audited B2 off attempt, then stop before the next dispatch")
    parser.add_argument("--preflight-only", action="store_true", help="write the Phase 0 freeze before ops smoke tests")
    args = parser.parse_args()
    if args.preflight_only and args.phase != "0":
        parser.error("--preflight-only requires --phase 0")
    if args.carry_columns_from and not args.column:
        parser.error("--carry-columns-from requires --column")
    if args.index_only and (not args.column or args.carry_columns_from):
        parser.error("--index-only requires --column")
    if args.prepare_c1_b2_build and not args.clear_safety_stop:
        parser.error("--prepare-b2-build requires --clear-safety-stop")
    record_stop = None

    def checkpoint(record):
        nonlocal record_stop
        record_stop = record
        return initialize(record)

    with host_fence():
        try:
            spec = read(args.spec)
            c4 = wf = None
            if (args.c4 or args.c4_pilot_rerun or args.c4_accept_pilot
                    or args.clear_safety_stop and c4_directory(args.out)):
                from . import c4  # The C4 driver subclasses Series; imported only for C4 to avoid an import cycle.
            if args.wf or args.clear_safety_stop and wf_directory(args.out):
                from . import wfsel as wf  # Subclasses the C4 driver; imported only for WF, as c4 above.
            if args.c4_pilot_rerun:
                with initialize(lambda *_: None):
                    print(json.dumps(c4.pilot_rerun(args.out, spec, args.grant_reason)))
                return
            if args.c4_accept_pilot:
                with initialize(lambda *_: None):
                    print(json.dumps(c4.accept_pilot(args.out, spec, args.grant_reason)))
                return
            if args.restore_pending_c1_b2:
                with initialize(lambda *_: None):
                    print(restore_pending_b2(args.out, spec))
                return
            if args.grant_c1_b2_attempt:
                with initialize(lambda *_: None):
                    print(json.dumps(grant_c1_b2_attempt(args.out, spec, args.grant_reason)))
                return
            if args.stop_at_b2_boundary:
                with initialize(lambda *_: None):
                    print(json.dumps(stop_at_operator_settled_boundary(args.out, spec, args.grant_reason, kube=k,
                                                                       product=Product(k))))
                return
            if args.raise_b2_off_cap:
                with initialize(lambda *_: None):
                    print(json.dumps(raise_b2_off_cap(args.out, spec, args.grant_reason)))
                return
            if args.restart_b2_under_hints:
                with initialize(lambda *_: None):
                    print(json.dumps(restart_b2_under_hints(args.out, spec, args.grant_reason)))
                return
            if args.c3_continue:
                with initialize(lambda *_: None):
                    print(json.dumps(c3_continue(args.out, spec, args.grant_reason)))
                return
            if args.retry_c3_under_hints:
                with initialize(lambda *_: None):
                    print(json.dumps(retry_c3_under_hints(args.out, spec, args.grant_reason)))
                return
            if args.enable_b2_audit:
                with initialize(lambda *_: None):
                    print(json.dumps(enable_b2_audit(args.out, spec, args.enable_b2_audit, args.grant_reason)))
                return
            if args.allow_c1_b2_measured_failure:
                with initialize(lambda *_: None):
                    print(json.dumps(allow_c1_b2_measured_failure(args.out, spec, args.grant_reason)))
                return
            if args.clear_safety_stop or args.rebind_c1_b2:
                # Refusals must not run the normal terminal/startup error handlers.
                constructor = wf.WFSeries if wf is not None else c4.C4Series if c4 is not None else Series
                constructor(spec, args.out, kube=k, startup=lambda _: initialize(lambda *_: None),
                            clear_safety_stop=args.clear_safety_stop, prepare_b2_build=args.prepare_c1_b2_build,
                            rebind_c1_b2=args.rebind_c1_b2)
                return
            constructor = c4.C4Series if args.c4 else wf.WFSeries if args.wf else Series
            manager = constructor(spec, args.out, kube=k, startup=checkpoint, node_logs=live_node_log_guard)
            manager.source_spec = args.spec
            if args.c3_rules_reason:
                if args.column != c3_retry.COLUMN:
                    raise ValueError("--c3-rules-reason requires --column C3")
                if not (manager.state.get("columns", {}).get(c3_retry.COLUMN) or {}).get("hint_rule"):
                    # Validate the reason now, not at the first dispatch (review note): a dry run on a carried copy.
                    trial = json.loads(json.dumps(manager.state))
                    trial["active_column"] = c3_retry.COLUMN
                    trial.setdefault("columns", {}).setdefault(c3_retry.COLUMN, {})
                    c3_retry.record_fresh(trial, reason=args.c3_rules_reason)
                manager.c3_rules_reason = args.c3_rules_reason
            if args.c3_continue_reason:
                if args.column != c3_retry.COLUMN:
                    raise ValueError("--c3-continue-reason requires --column C3")
                if not (manager.state.get("columns", {}).get(c3_retry.COLUMN) or {}).get("terminal_rule"):
                    trial = json.loads(json.dumps(manager.state))
                    trial["active_column"] = c3_retry.COLUMN
                    trial.setdefault("columns", {}).setdefault(c3_retry.COLUMN, {})
                    c3_retry.record_fresh_continue(trial, reason=args.c3_continue_reason)
                manager.c3_continue_reason = args.c3_continue_reason
            if args.index_only:
                if (manager.state.get("active_column") != args.column or not str(
                        manager.state.get("awaiting_clock_audit") or "").startswith(b2_off_slot(args.column) + "-attempt-")):
                    raise ValueError(f"--index-only requires an awaiting {args.column} B2 off audit")
                manager.index_only = True
            if args.preflight_only:
                print(digest(manager.execute(args.phase, preflight_only=True)["inputs"]))
            elif args.c4:
                if manager.execute_c4() == "pending_audit":
                    print("Awaiting clock audit. Record the numbered receipt decision and resume with --c4.")
            elif args.wf:
                if manager.execute_wf() == "pending_audit":
                    print("Awaiting clock audit. Record the numbered receipt decision and resume with --wf.")
            elif args.column:
                status = manager.execute_column(args.column, args.carry_columns_from)
                if status == CONTROL_RETRY:
                    print("Control observation insufficient. Resume the same column for the next control attempt.")
                elif status == "pending_audit":
                    print("Awaiting clock audit. Record the numbered receipt decisions and resume this column.")
                elif status == "awaiting_f7":
                    print(f"Run evaluation.compound.copytest --column {args.column} with the same --spec and --out,"
                          " then resume this column.")
            elif manager.execute(args.phase) == CONTROL_RETRY:
                print("Control observation insufficient. Resume the same phase for the next control attempt.")
        except (Exception, KeyboardInterrupt) as exc:
            if record_stop is not None and interrupted(exc):
                record_stop()
            raise


if __name__ == "__main__":
    main()
