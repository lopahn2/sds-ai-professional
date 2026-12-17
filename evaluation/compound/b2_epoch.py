"""Closing-60: B2 epochs. A restart under the hint rule retires, never deletes, a column's earlier B2 rows.

Retired rows keep their place in series.json attempts and in evidence hashing, marked with EPOCH_KEY. Slot results,
budgets and completion use only the current rows; attempt numbers stay monotonic across the epoch."""

from .preflight import digest

EPOCH_KEY = "superseded_by_epoch"


def retired(row):
    return EPOCH_KEY in row


def current_rows(rows):
    return [row for row in rows if EPOCH_KEY not in row]


def row_digest(row):
    """The digest that a B2 build binding pins; the later retirement mark does not change it."""
    return digest({key: value for key, value in row.items() if key != EPOCH_KEY})


def epoch_base(rows, slot_id):
    """The last attempt number a slot used before the current epoch (0 without an epoch)."""
    return max((row["attempt"] for row in rows if row.get("slot_id") == slot_id and EPOCH_KEY in row), default=0)


def retired_directories(entry):
    return {name for epoch in entry.get("b2_epochs", ()) for name in epoch.get("retired", ())}
