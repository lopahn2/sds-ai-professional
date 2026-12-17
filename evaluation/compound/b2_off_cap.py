"""Closing-62: the owner's raised B2 off-attempt cap for C2 and C3 (2026-12-14).

Owner, about 00:50 KST: "끔시도 오늘 나 자야하니까 5번까지 상한 늘리고, ...". The cap of the active column's B2 off
slot rises from MAX_ATTEMPTS to OFF_CAP_MAX attempts within the current B2 epoch. The on slot keeps MAX_ATTEMPTS.

The raise is a recorded rule, not a grant: series.json keeps it under b2_off_caps with the owner's words, the epoch it
applies to and an audit event. A raise recorded in an earlier epoch does not apply after a later epoch restart.
"""

import getpass
import time

from .b2_epoch import current_rows

OFF_CAP_QUOTE = "5번까지 상한 늘리고"
OFF_CAP_RULE = "closing-62-off-cap"
OFF_CAP_EVENT = "b2_off_cap_raised"
OFF_CAP_MAX = 5
OFF_CAP_COLUMNS = ("C2", "C3")


def epoch_count(state, column):
    return len(state.get("columns", {}).get(column, {}).get("b2_epochs", ()))


def raised_attempts(state, slot_id, base):
    """Extra off attempts beyond `base` that a cap raise of the slot's current epoch allows (0 without one).

    The cap is absolute: series.granted_attempts takes the larger of this and the slot's live grants, not the sum."""
    extra = 0
    for row in state.get("b2_off_caps", ()):
        if (row.get("slot_id") == slot_id and row.get("rule") == OFF_CAP_RULE
                and row.get("epoch") == epoch_count(state, row.get("column"))):
            extra = max(extra, int(row["cap"]) - base)
    return extra


def record_off_cap(state, *, column, slot_id, base, reason, cap=OFF_CAP_MAX, clock=time.time, user=None):
    """Validate and add the cap raise to `state` in place; the caller holds the host fence and publishes.

    Fail closed unless: the reason quotes the owner; the column is C2 or C3 and active; base < cap <= OFF_CAP_MAX;
    the slot has no raise in this epoch yet; no valid off row exists in the current epoch; and the series is not
    blocked by the exhausted-budget rule (raise the cap before the budget is spent); and no prepared B2 build waits
    for its rebind (rebind_b2 reads the last audit event)."""
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("cap reason must be 10-500 characters")
    if OFF_CAP_QUOTE not in reason:
        raise ValueError(f"the cap reason must quote the owner's decision: {OFF_CAP_QUOTE}")
    if column not in OFF_CAP_COLUMNS or state.get("active_column") != column:
        raise ValueError("the B2 off cap can be raised for the active C2 or C3 column only")
    if isinstance(cap, bool) or not isinstance(cap, int) or not base < cap <= OFF_CAP_MAX:
        raise ValueError(f"the B2 off cap must be above {base} and at most {OFF_CAP_MAX}")
    epoch = epoch_count(state, column)
    if any(row.get("slot_id") == slot_id and row.get("epoch") == epoch for row in state.get("b2_off_caps", ())):
        raise ValueError(f"the {column} B2 off cap is already raised in this epoch")
    if any(row.get("slot_id") == slot_id and row.get("valid") for row in current_rows(state.get("attempts", []))):
        raise ValueError(f"{column} B2 off already has a valid attempt")
    if str(state.get("blocked") or "").startswith("rerun limit reached for "):
        raise ValueError("the B2 off cap must be raised before the attempt budget is exhausted")
    if state.get("pending_b2_build"):
        raise ValueError("the B2 off cap must be raised before a prepared B2 build or after its rebind")
    off = [row for row in current_rows(state.get("attempts", [])) if row.get("slot_id") == slot_id]
    now = clock()
    record = {"column": column, "slot_id": slot_id, "cap": cap, "base": base, "epoch": epoch, "at": now,
              "by": user or getpass.getuser(), "reason": reason, "rule": OFF_CAP_RULE}
    state.setdefault("b2_off_caps", []).append(record)
    # extract._column_report renders every audit event's stopped_attempt and reason.
    state.setdefault("audit", []).append({"kind": OFF_CAP_EVENT, "at": now, "column": column, "slot_id": slot_id,
                                          "stopped_attempt": off[-1]["directory"] if off else None,
                                          "reason": reason, "cap": cap, "epoch": epoch, "rule": OFF_CAP_RULE,
                                          "owner_decision": OFF_CAP_QUOTE})
    return record
