"""Closing-61: a read-only dependency step that ended unknown is not an unknown write (C2 and C3 only).

C2 B2 off attempt 7 (incident 2058) was invalidated as "unknown dependency write outcome". Plan 632 ran six `sql_read`
steps. One psql query failed in PostgreSQL (GroupingError), psql exited 1, and the product recorded that read as
`outcome: unknown`. The frozen check `receipts.product_receipts` raises on every `execution.dependency` effect with
outcome `unknown` or state `intent`, without asking whether the step can write. The product itself never counts a read
as a write: `_executed_write` and `plan_applied_change` (liveprobe/app/remediation_plans.py) skip `sql_read` steps
and `diagnostic_read` receipts, and `dependency_exec.WRITE_TYPES` is `STEP_TYPES` without `sql_read`.

receipts.py is a frozen control module and stays byte-identical. During one C2 or C3 attempt this module replaces
`receipts.product_receipts`, which fair_run resolves through the module attribute at call time, and restores it
afterwards. The wrapper deep-copies the snapshot, removes from each plan's `execution.dependency` only the effects of a
read-only step that did not apply (outcome unknown, not_sent or failed, or state intent), and calls the frozen function
with the copy. Everything else, every write-capable step included, reaches the frozen check unchanged.

Fail closed. An effect is removed only when all of these hold; otherwise it is kept and the frozen rule decides:
- the effect is a dict whose `step` (the product writes the step's `type` there, in the intent and in the receipt) is
  one of READ_ONLY_STEP_KINDS;
- its `index` is an int (not a bool) within `plan["dependency_steps"]`, and that entry is a dict;
- that entry carries no access rule (`rule` and `position` are None: an `hba_rule` step always has a rule), and if it
  carries a `type`, the type is the effect's step.
The frozen snapshot (product_snapshot.py) projects each dependency step as {rule, position, resource} without its type,
so the step's kind itself comes from the effect; the plan's step entry is the cross-check. If anything in the filter is
unreadable, the frozen function is called with the original snapshot.
"""

from contextlib import contextmanager
import copy

from . import receipts

READ_EFFECT_RULE = "closing-61-read-effects"
READ_EFFECT_COLUMNS = ("C2", "C3")  # Never C1, whose control and results stay as recorded.
# The product's read-only dependency kinds: `sql_read` is the only STEP_TYPES entry outside WRITE_TYPES
# (liveprobe/app/dependency_exec.py), and receipts flagged `diagnostic_read` are diagnostic reads
# (remediation_plans._executed_write, plan_applied_change). Both are excluded there from applied changes.
READ_ONLY_STEP_KINDS = ("sql_read", "diagnostic_read")
UNAPPLIED_OUTCOMES = ("unknown", "not_sent", "failed")


def rule_record():
    """The rule as recorded in series.json (columns.<column>.read_effect_rule); attempts are appended before dispatch."""
    return {"rule": READ_EFFECT_RULE, "read_only_steps": list(READ_ONLY_STEP_KINDS),
            "outcomes": list(UNAPPLIED_OUTCOMES), "states": ["intent"], "attempts": []}


def _unapplied(effect):
    return effect.get("outcome") in UNAPPLIED_OUTCOMES or effect.get("state") == "intent"


def read_only_unapplied(plan, effect):
    """True only when the effect is positively a read-only step that did not apply; any doubt returns False."""
    if not isinstance(effect, dict) or effect.get("step") not in READ_ONLY_STEP_KINDS or not _unapplied(effect):
        return False
    steps = plan.get("dependency_steps")
    index = effect.get("index")
    if not isinstance(steps, list) or type(index) is not int or not 0 <= index < len(steps):
        return False
    step = steps[index]
    if not isinstance(step, dict) or step.get("rule") is not None or step.get("position") is not None:
        return False
    return "type" not in step or step["type"] == effect["step"]


def filtered(snapshot):
    """A deep copy of the snapshot without the unapplied read-only dependency effects."""
    data = copy.deepcopy(snapshot)
    for plan in data["plans"]:
        if not isinstance(plan, dict) or not isinstance(plan.get("execution"), dict):
            continue
        effects = plan["execution"].get("dependency")
        if isinstance(effects, list):
            plan["execution"]["dependency"] = [effect for effect in effects if not read_only_unapplied(plan, effect)]
    return data


def read_aware_receipts(original):
    def product_receipts(snapshot):
        try:
            data = filtered(snapshot)
        except Exception:  # noqa: BLE001 - fail closed: the frozen rule judges the snapshot as read.
            data = snapshot
        return original(data)

    product_receipts.read_effect_rule = READ_EFFECT_RULE
    return product_receipts


@contextmanager
def read_effects(column, *, active=None):
    """Install the read-aware receipts for one C2 or C3 attempt; always restore the frozen function afterwards.

    `active` (C4, 2026-12-15) overrides the column test; None keeps the C2/C3 rule unchanged."""
    if not (column in READ_EFFECT_COLUMNS if active is None else active):
        yield False
        return
    original = receipts.product_receipts
    if getattr(original, "read_effect_rule", None):
        raise RuntimeError("closing-61 read effects are already installed")
    receipts.product_receipts = read_aware_receipts(original)
    try:
        yield True
    finally:
        receipts.product_receipts = original
