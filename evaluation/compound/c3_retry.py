"""Closing-68: C3 retry under rule-based strategy hints, with a grader metrics ride-out (owner, 2026-12-14).

Owner decisions, about 16:57 KST, while C3 A attempt 3 (build 26.36, closing-67 floor) was running:
- "힌트 추가 + 재시도 허가": add rule-based, answer-free strategy hints to C3 as was done for C2, make a transient
  grader metrics gap re-read instead of invalidating the attempt, stop attempt 3 gracefully and allow three further
  C3 A attempts.
- "B2 양쪽에도 넣기": the same hints in both C3 B2 arms, so RAG stays the only difference between them.

Why. In attempts 2 and 3 LiveProbe raised the stock CPU limit (1000m, then 1500m) and scaled out, but never examined the
calling workload's retry behaviour, so the retry storm and the 5xx errors persisted. Attempt 2 then ended invalid when
one +5 minute grader window could not read its metrics: every kubectl exec of that window timed out at
remote_exec_start (the VM was CPU-saturated), so the common grader raised "common grader metrics unavailable" while
LiveProbe was still working.

What this module adds (the frozen control modules stay byte-identical; series.py installs everything at run time):
- STRATEGY_HINTS: the C3 hints, installed through strategy_hints.strategy_hints with the C3 set. They describe the
  general diagnosis and remedy of an overloaded JVM service whose callers retry. Until closing-77 they named no
  workload, key, value or object. Since closing-77 (owner, 2026-12-15) they name the calling workload, which
  LiveProbe's own relation evidence lists, and still no key, value or threshold. Nothing in them is derived from
  sealed answer material. See the comment at CALLER_RULE.
- record_retry: the owner's decision as one recorded rule (columns.C3.hint_rule with phases A, B1 and B2; an absolute
  C3 A attempt cap of A_CAP under c3_attempt_caps; an audit event). Fail closed outside a safety-stopped C3 A.
- grader_ride_out: during a C3 attempt, a grade that raises exactly "common grader metrics unavailable" is graded again
  with fresh windows starting now, at most MAX_RIDE_OUTS times per grade; each re-grade is appended to a sidecar under
  grader-ride-outs/. The re-grade is never more lenient: it checks the same conditions later, on the same settlement,
  and it cannot pass the attempt's cap deadline (fair_run's capped sleep). A further unavailable read raises as before,
  and so does one with less than RIDE_OUT_MIN_SECONDS left before the cap (context.marks["deadline"]).
- grader deferral (closing-75, 2026-12-15, C3 A and B1 only): after the ride-outs a grade whose metrics are still
  unreadable returns an unverified result with no window instead of raising, so the operator round continues and the
  next round grades again. Never within DEFER_MIN_SECONDS of the cap and at most MAX_CONSECUTIVE_DEFERRALS in a row;
  outside those bounds the ride-out path above applies unchanged. See the comment at DEFER_RULE.
"""

from contextlib import contextmanager
import getpass
import re
import time

from liveprobe.app.eval_contract import WINDOW_LENGTH_SECONDS, WINDOWS

from . import common_grader
from .artifacts import publish_json

COLUMN = "C3"
RETRY_QUOTE = "힌트 추가 + 재시도 허가"
B2_QUOTE = "B2 양쪽에도 넣기"
RETRY_RULE = "closing-68-c3-retry"
RETRY_EVENT = "c3_retry_under_hints"
HINT_RULE = "closing-68-c3-strategy-hints"
HINT_PHASES = ("A", "B1", "B2")
A_SLOT = "A-C3c-1"
BASE_ATTEMPTS = 3  # series.MAX_ATTEMPTS
A_CAP = 6  # The base three plus the owner's three further C3 A attempts.
RIDE_OUT_RULE = "closing-68-grader-ride-out"
RIDE_OUT_DIR = "grader-ride-outs"
MAX_RIDE_OUTS = 2
METRICS_UNAVAILABLE = "common grader metrics unavailable"
# A re-grade needs its last window and a margin before the attempt's cap. With less time left the unavailable read
# raises as before (an invalid, rerun attempt) instead of turning a harness gap into a cap outcome (review note).
RIDE_OUT_MARGIN_SECONDS = 60
RIDE_OUT_MIN_SECONDS = max(WINDOWS) + WINDOW_LENGTH_SECONDS + RIDE_OUT_MARGIN_SECONDS
# Closing-75 (2026-12-15). C3 A attempt 1 on build 26.39 (incident 2093): LiveProbe raised the stock CPU limit and
# scaled the service out, the node became CPU-saturated, and the first grade could not read its metrics through both
# ride-outs. The grade runs before the simulated operator answers, so LiveProbe's open question stayed unanswered for
# ten minutes, nothing could change, and the third unreadable read ended the attempt as invalid.
# After the ride-outs of a grade are used up, the grade is now deferred to the next operator round: it reports "not
# verified" with no window, so the operator answers and LiveProbe goes on. Nothing is passed: a recovery still needs
# an ordinary full grade. Later grades defer at their first unreadable read until one grade reads its metrics again.
DEFER_RULE = "closing-75-grader-deferral"
DEFER_PHASES = ("A", "B1")
# With less time left before the cap an unreadable grade raises as before, so a metrics gap that lasts to the cap
# stays an invalid, rerun attempt and does not become a cap outcome.
DEFER_MIN_SECONDS = 1800
# A gap that outlasts this many deferrals in a row is a measurement fault, not a slow recovery: the next unreadable
# grade takes the closing-68 path and raises (an invalid, rerun attempt). The bound is below operator_policy's ten
# idle rounds, so deferred rounds alone cannot become a liveprobe_stranded outcome (review should-fix).
MAX_CONSECUTIVE_DEFERRALS = 8

# Closing-77 (owner, 2026-12-15 about 12:38 KST): "shop-order 를 바라볼 수 있게 힌트도 좀 조정하고 해봐라".
# C3 A attempt 1 on build 26.40 (incident 2098): with the caller's log and configuration in its evidence (closing-76)
# LiveProbe named the caller's retry settings, but it restored the service with capacity only (CPU limit, a second
# replica, CPU request and limit again) and handed the retry change to the operator. All five closing-68 hints were
# used once without a change of the caller. The set below names the calling workload, says that the change is
# LiveProbe's own to make, and says that capacity alone is not the recovery. It still names no value or threshold and
# nothing in it is derived from sealed answer material: the caller's name is in LiveProbe's own relation evidence.
CALLER_RULE = "closing-77-c3-caller-hints"
CALLER_QUOTE = "shop-order 를 바라볼 수 있게 힌트도 좀 조정하고 해봐라"
CALLER = "shop-order"
PREVIOUS_KEYS = ("caller_retries", "damp_retries", "runtime_cpu", "capacity_and_retries", "permitted_scope")

STRATEGY_HINTS = (
    ("caller_named", f"The workload `{CALLER}` in the same namespace calls this service; your relation evidence lists "
                     "it as the caller. Look at it as well as at the service itself: read its retry count and its "
                     "backoff between retries in its configuration (environment variables, a ConfigMap or application "
                     "properties) and its log of failed and repeated calls. If it repeats failed calls without a "
                     "backoff, it multiplies the load on the service, and that belongs in your plan."),
    ("damp_caller_retries", f"Change the retries of `{CALLER}` yourself; do not hand this change off to the operator. "
                            f"`Deployment/{CALLER}` is one of the objects reserved for this incident, so you are "
                            "permitted to change it. Lower its retry count and add or lengthen the backoff between "
                            "its retries with the configuration change you are permitted to make. If it reads that "
                            "configuration only at startup, roll it out in the same plan."),
    ("capacity_is_not_enough", "More capacity for the overloaded service (a higher CPU limit, more replicas) is not "
                               f"accepted as the recovery while `{CALLER}` still repeats failed calls at once: the "
                               "same overload returns at the next slow moment. The operator accepts the recovery only "
                               f"when the service works again and the retries of `{CALLER}` are damped. Plan both and "
                               "verify them together."),
    ("runtime_cpu", "For a JVM service, the container CPU limit decides how many processors the runtime sees, which "
                    "sizes its worker and connection pools. If CPU throttling and pool waits continue, set the CPU "
                    "request and limit on that workload's own container from the observed peak usage."),
    ("stronger_damping", f"If the service is still reported as not recovered after you changed the retries of "
                         f"`{CALLER}`, the damping is not enough yet: lower its retry count further or lengthen its "
                         "backoff clearly, roll it out again and verify."),
    ("permitted_scope", "When a step is rejected as outside the permitted scope, list the objects you are allowed to "
                        "change and solve the problem using only those."),
)
STRATEGY_KEYS = tuple(key for key, _ in STRATEGY_HINTS)
ORDER = ("The original seven hints first, unchanged, by uncovered evidence area as before; once all seven are covered, "
         "the next unused C3 strategy hint (" + ", ".join(STRATEGY_KEYS) + "), then those in a cycle. A free question "
         "whose reason_code is no_confident_plan, same_cause_repeated or observation_needed takes the next unused C3 "
         "strategy hint first, then the set in a cycle (the closing-60 mechanism with the C3 set).")


def rule_record():
    """The C3 hint rule as recorded in series.json (columns.C3.hint_rule); attempts are appended before dispatch."""
    from .strategy_hints import PREFERRED_REASONS

    return {"rule": HINT_RULE, "hints": list(STRATEGY_KEYS), "order": ORDER, "phases": list(HINT_PHASES),
            "preferred_reasons": list(PREFERRED_REASONS), "attempts": []}


def caller_hint_record():
    """Closing-77: the C3 hint set that names the caller, as recorded per attempt (columns.C3.caller_hint_rule)."""
    return {"rule": CALLER_RULE, "owner_decision": CALLER_QUOTE, "named_workload": CALLER,
            "hints": list(STRATEGY_KEYS), "replaces": list(PREVIOUS_KEYS), "phases": list(HINT_PHASES), "attempts": []}


def hinted(column, phase, entry):
    """Whether a C3 attempt of `phase` runs under the recorded C3 hint rule."""
    rule = entry.get("hint_rule") or {}
    return column == COLUMN and rule.get("rule") == HINT_RULE and phase in rule.get("phases", ())


# Closing-72 (owner, 2026-12-15 about 00:35 KST): "C3 A 와 B1 을 3회 더 허가하고 진행하고 C4로 넘어가되, 너가 동시에
# 진행할 수 있는것들은 잘 조절해봐라". See record_continue and NonTerminalCodeAction below.
CONTINUE_QUOTE = "C3 A 와 B1 을 3회 더 허가"
CONTINUE_RULE = "closing-72-non-terminal-code-action"
CONTINUE_EVENT = "c3_continue_after_failed_code_action"
TERMINAL_DIR = "non-terminal-code-actions"
B1_SLOT = "B1-C3-1"
CONTINUE_CAP = 6  # The base three plus the owner's three further attempts, for C3 A and for C3 B1.
CONTINUE_PHASES = ("A", "B1")  # The owner's decision covers C3 A and B1 only; C3 B2 never runs under this rule.
CAP_RULES = (RETRY_RULE, CONTINUE_RULE)


def raised_attempts(state, slot_id, base):
    """Extra attempts beyond `base` that a recorded C3 cap allows for this slot (0 without one). The cap is absolute."""
    extra = 0
    for row in state.get("c3_attempt_caps", ()):
        if row.get("slot_id") == slot_id and row.get("rule") in CAP_RULES:
            extra = max(extra, int(row["cap"]) - base)
    return extra


def record_retry(state, *, reason, clock=time.time, user=None):
    """Validate and add the owner's C3 retry decision to `state` in place; the caller holds the host fence and publishes.

    Fail closed unless: the reason quotes both owner decisions; C3 is the active column and the series is
    safety-stopped with a verified baseline and no prepared B2 build; the rule is not yet recorded; no C3 B1 or B2
    attempt exists; C3 A has no valid attempt and at most BASE_ATTEMPTS attempts, each indexed invalid with a receipt
    directory recorded."""
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("retry reason must be 10-500 characters")
    for quote in (RETRY_QUOTE, B2_QUOTE):
        if quote not in reason:
            raise ValueError(f"the retry reason must quote the owner's decision: {quote}")
    if state.get("active_column") != COLUMN:
        raise ValueError("the C3 retry needs C3 as the active column")
    if state.get("status") != "safety_stop":
        raise ValueError("the C3 retry requires the series safety-stopped")
    if state.get("pending_b2_build"):
        raise ValueError("the C3 retry must not precede a prepared B2 build")
    restoration = state.get("settings_restore") or {}
    if restoration.get("status") != "verified" or restoration.get("verification", {}).get("profile") != "baseline":
        raise ValueError("the C3 retry requires a verified baseline")
    entry = state.get("columns", {}).get(COLUMN)
    if entry is None:
        raise ValueError("the C3 column has not started")
    if entry.get("hint_rule") or any(row.get("rule") == RETRY_RULE for row in state.get("c3_attempt_caps", ())):
        raise ValueError("the C3 retry under hints is already recorded")
    rows = [row for row in state.get("attempts", []) if row.get("column") == COLUMN]
    if any(row.get("phase") in ("B1", "B2") for row in rows):
        raise ValueError("the C3 retry must precede C3 B1 and B2")
    a_rows = [row for row in rows if row.get("slot_id") == A_SLOT]
    if not a_rows or len(a_rows) > BASE_ATTEMPTS:
        raise ValueError(f"the C3 retry requires one to {BASE_ATTEMPTS} indexed C3 A attempts")
    for number, row in enumerate(a_rows, 1):
        if (row.get("phase") != "A" or row.get("attempt") != number or row.get("valid") is not False
                or row.get("directory") != f"{A_SLOT}-attempt-{number}"):
            raise ValueError("the C3 retry requires every C3 A attempt indexed invalid")
    now = clock()
    by = user or getpass.getuser()
    hints = {**rule_record(), "at": now, "by": by, "reason": reason, "owner_decision": [RETRY_QUOTE, B2_QUOTE]}
    cap = {"column": COLUMN, "slot_id": A_SLOT, "cap": A_CAP, "base": BASE_ATTEMPTS, "at": now, "by": by,
           "reason": reason, "rule": RETRY_RULE}
    entry["hint_rule"] = hints
    state.setdefault("c3_attempt_caps", []).append(cap)
    # extract._column_report renders every audit event's stopped_attempt and reason.
    state.setdefault("audit", []).append({"kind": RETRY_EVENT, "at": now, "column": COLUMN, "slot_id": A_SLOT,
                                          "stopped_attempt": a_rows[-1]["directory"], "reason": reason,
                                          "cap": A_CAP, "hint_rule": HINT_RULE, "hint_phases": list(HINT_PHASES),
                                          "ride_out_rule": RIDE_OUT_RULE, "rule": RETRY_RULE,
                                          "owner_decision": [RETRY_QUOTE, B2_QUOTE]})
    return {"hint_rule": hints, "cap": cap}


FRESH_RULE = "closing-69-c3-rules-in-fresh-directory"
PRODUCT_QUOTE = "제품 결함 수정"


def record_fresh(state, *, reason, clock=time.time, user=None):
    """Closing-69: carry the owner's C3 hint and ride-out decision into a fresh C3 directory, before any C3 attempt.

    The owner chose the product fix ("제품 결함 수정", 2026-12-14 about 18:35 KST), which needs a new build and therefore
    a fresh C3 directory (closing-56). The closing-68 decisions ("힌트 추가 + 재시도 허가", "B2 양쪽에도 넣기") still
    apply there. The fresh directory starts with the normal attempt budget: no A cap is recorded.

    Fail closed unless: the reason quotes all three decisions; C3 is the active column with its entry created by the
    carry; the C3 hint rule is not yet recorded; and no C3 A, B1 or B2 row exists. Returns the hint rule record."""
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("retry reason must be 10-500 characters")
    for quote in (RETRY_QUOTE, B2_QUOTE, PRODUCT_QUOTE):
        if quote not in reason:
            raise ValueError(f"the retry reason must quote the owner's decision: {quote}")
    if state.get("active_column") != COLUMN:
        raise ValueError("the C3 rules need C3 as the active column")
    entry = state.get("columns", {}).get(COLUMN)
    if entry is None:
        raise ValueError("the C3 column has not started")
    if entry.get("hint_rule"):
        raise ValueError("the C3 hint rule is already recorded")
    if any(row.get("column") == COLUMN and row.get("phase") in ("A", "B1", "B2") for row in state.get("attempts", [])):
        raise ValueError("the C3 rules must precede every C3 A, B1 and B2 attempt")
    # A dispatched attempt is listed under activity_rule before its row is indexed (review note).
    if any(str(name).startswith(("A-", "B1-", "B2-")) for name in (entry.get("activity_rule") or {}).get("attempts", ())):
        raise ValueError("the C3 rules must precede every C3 A, B1 and B2 attempt")
    now = clock()
    by = user or getpass.getuser()
    hints = {**rule_record(), "at": now, "by": by, "reason": reason, "fresh": True,
             "owner_decision": [RETRY_QUOTE, B2_QUOTE, PRODUCT_QUOTE]}
    entry["hint_rule"] = hints
    state.setdefault("audit", []).append({"kind": RETRY_EVENT, "at": now, "column": COLUMN, "stopped_attempt": None,
                                          "reason": reason, "hint_rule": HINT_RULE, "hint_phases": list(HINT_PHASES),
                                          "ride_out_rule": RIDE_OUT_RULE, "rule": FRESH_RULE, "fresh": True,
                                          "owner_decision": [RETRY_QUOTE, B2_QUOTE, PRODUCT_QUOTE]})
    return hints


def ride_out_record():
    return {"rule": RIDE_OUT_RULE, "max_ride_outs": MAX_RIDE_OUTS, "trigger": METRICS_UNAVAILABLE,
            "sidecar_dir": RIDE_OUT_DIR, "attempts": []}


def deferral_record():
    return {"rule": DEFER_RULE, "phases": list(DEFER_PHASES), "trigger": METRICS_UNAVAILABLE,
            "after": "the closing-68 ride-outs of a grade are used up; while no grade has read its metrics since, "
                     "the first unreadable read of a later grade",
            "result": "the grade reports not verified with no window and is taken again in the next operator round",
            "min_seconds_before_cap": DEFER_MIN_SECONDS, "max_consecutive": MAX_CONSECUTIVE_DEFERRALS,
            "sidecar_dir": RIDE_OUT_DIR,
            "owner_decision": "막히는것이 있으면 최대한 빠르게 조치하고 정비하자", "attempts": []}


def deferred(column, phase, entry):
    """Closing-75: whether a C3 attempt of this phase defers an unreadable grade (only with the ride-out rule)."""
    return (column == COLUMN and phase in DEFER_PHASES and isinstance(entry, dict)
            and (entry.get("grader_ride_out_rule") or {}).get("rule") == RIDE_OUT_RULE)


@contextmanager
def grader_ride_out(column, sidecar, *, active=None, defer=False):
    """Install the metrics ride-out around common_grader.grade for one C3 attempt; always restore the original.

    `active` (C4, 2026-12-15) overrides the column test; None keeps the C3-only rule unchanged.
    `defer` (closing-75) defers a grade whose ride-outs are used up instead of raising; False keeps closing-68 as is."""
    if not (column == COLUMN if active is None else active):
        yield None
        return
    original = common_grader.grade
    if getattr(original, "ride_out_rule", None):
        raise RuntimeError("closing-68 grader ride-out is already installed")
    events = []
    grades = [0]
    unread = [0]  # consecutive deferred grades since the last grade that read its metrics

    def publish():
        sidecar.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        publish_json(sidecar, {"rule": RIDE_OUT_RULE, **({"deferral_rule": DEFER_RULE} if defer else {}),
                               "events": events})

    def grade(definition, context, *, completed_at, clock=time.time, **options):
        grades[0] += 1
        rides = 0
        while True:
            try:
                result = original(definition, context, completed_at=completed_at, clock=clock, **options)
            except RuntimeError as exc:
                if exc.args != (METRICS_UNAVAILABLE,):
                    raise
                now = clock()
                deadline = (getattr(context, "marks", None) or {}).get("deadline")
                # Fail closed: no deferral without a known cap, near the cap, or after too many in a row.
                can_defer = (defer and deadline is not None and deadline - now >= DEFER_MIN_SECONDS
                             and unread[0] < MAX_CONSECUTIVE_DEFERRALS)
                if can_defer and (rides >= MAX_RIDE_OUTS or unread[0]):
                    unread[0] += 1
                    events.append({"at": now, "grade": grades[0], "completed_at": completed_at,
                                   "deferred": unread[0], "cap_deadline": deadline, "reason": METRICS_UNAVAILABLE})
                    publish()
                    # No window: common_grader.verified() is False and only_insufficient_observations() is False.
                    return {"completed_at": completed_at, "required_checks": {}, "windows": [],
                            "deferred": {"rule": DEFER_RULE, "reason": METRICS_UNAVAILABLE, "at": now,
                                         "consecutive": unread[0]}}
                # Closing-68, unchanged: also the path of a grade that may not be deferred (too close to the cap).
                if rides >= MAX_RIDE_OUTS or (deadline is not None and deadline - now < RIDE_OUT_MIN_SECONDS):
                    raise
                rides += 1
                events.append({"at": now, "grade": grades[0], "completed_at": completed_at, "regrade_from": now,
                               "ride_out": rides, "cap_deadline": deadline, "reason": METRICS_UNAVAILABLE})
                publish()
                completed_at = now
            else:
                unread[0] = 0
                return result

    grade.ride_out_rule = RIDE_OUT_RULE
    grade.deferral_rule = DEFER_RULE if defer else None
    common_grader.grade = grade
    try:
        yield events
    finally:
        common_grader.grade = original


# ---------------------------------------------------------------- closing-72

FAILED_VERIFICATION = re.compile(r"[a-z]+_business_verification_failed")
# SELECT only: which workload the incident is about and which workload its linked code action builds and deploys.
LINK_PROBE = r"""
import json, sys
from sqlalchemy import select
from app import db
from app.config import get_settings
from app.models import CodeActionLink, Incident

db.init_db(get_settings().sqlalchemy_url())
with db.session() as s:
    link = s.scalar(select(CodeActionLink).where(CodeActionLink.application_id == sys.argv[1]))
    incident = s.get(Incident, link.incident_id) if link else None
    print(json.dumps({"found": bool(link and incident),
                      "service": (link.request or {}).get("service") if link else None,
                      "workload": incident.workload if incident else None,
                      "incident_id": incident.id if incident else None}))
"""


class NonTerminalCodeAction:
    """Closing-72: a product wrapper that does not report one specific Application ending as terminal.

    The frozen harness (`fair_run.py:597-609`) ends an attempt as soon as the incident's linked code action is
    `failed`. That rule predates code actions on another workload (closing-69). In C3 the caller's code fix is one of
    two needed steps: its end-to-end dev verification fails while the alerted service is still throttled, the
    Application does not roll the deploy back, and Core keeps mitigating. The harness ended the 26.37 attempts about 35
    minutes into a 4-hour budget while LiveProbe was still working.

    Not terminal here means exactly: state `failed`, a code matching `<stage>_business_verification_failed`, and a
    code action whose request service differs from the incident's workload (a SELECT-only probe, read once per
    application). Every other ending (hand-off, any other failure code, a same-workload failure) is passed through
    unchanged. The attempt then runs until the grader passes or the run cap is reached: the harness cannot tell
    whether LiveProbe still has something to try, so an attempt with nothing left runs to the cap. Each suppression is
    written once to a sidecar."""

    def __init__(self, product, sidecar, *, clock=time.time):
        self._product, self._sidecar, self._clock = product, sidecar, clock
        self._cross, self._events = {}, []

    def __getattr__(self, name):
        return getattr(self._product, name)

    def terminal_application(self, incident_id):
        terminal = self._product.terminal_application(incident_id)
        code = terminal.get("code") if isinstance(terminal, dict) else None
        if not (isinstance(terminal, dict) and terminal.get("state") == "failed" and isinstance(code, str)
                and FAILED_VERIFICATION.fullmatch(code)):
            return terminal
        if incident_id not in self._cross:
            link = self._product.probe(LINK_PROBE, incident_id)
            service, workload = link.get("service"), link.get("workload")
            cross = (link.get("found") is True and isinstance(service, str) and isinstance(workload, str)
                     and bool(service) and service != workload)
            if cross:
                events = [*self._events, {"at": self._clock(), "application_id": incident_id, "terminal": terminal,
                                          "incident_id": link.get("incident_id"), "incident_workload": workload,
                                          "code_action_service": service}]
                self._sidecar.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                publish_json(self._sidecar, {"rule": CONTINUE_RULE, "events": events})
                self._events = events
            # Cached only after the record is written (review note); only the immutable service/workload fact is
            # cached, so a later hand-off or another failure code is terminal again.
            self._cross[incident_id] = cross
        return None if self._cross[incident_id] else terminal


def terminal_record():
    return {"rule": CONTINUE_RULE, "phases": list(CONTINUE_PHASES), "owner_decision": CONTINUE_QUOTE,
            "not_terminal": "Application state failed with a *_business_verification_failed code on a code action "
                            "whose service differs from the incident workload",
            "sidecar_dir": TERMINAL_DIR, "attempts": []}


def non_terminal(column, phase, entry):
    """Whether a C3 attempt of `phase` runs under the recorded closing-72 rule."""
    rule = entry.get("terminal_rule") or {}
    return column == COLUMN and rule.get("rule") == CONTINUE_RULE and phase in rule.get("phases", ())


def record_continue(state, *, reason, clock=time.time, user=None):
    """Closing-72: record the non-terminal rule and absolute caps of CONTINUE_CAP for C3 A and C3 B1.

    Fail closed unless: the reason quotes the owner's decision; C3 is active and safety-stopped with a verified
    baseline and no prepared B2 build; the C3 hint rule is recorded; neither this rule nor any C3 cap is recorded yet;
    no C3 B1 or B2 row exists; and C3 A has one to BASE_ATTEMPTS rows, each indexed invalid in its own directory."""
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("continue reason must be 10-500 characters")
    if CONTINUE_QUOTE not in reason:
        raise ValueError(f"the reason must quote the owner's decision: {CONTINUE_QUOTE}")
    if state.get("active_column") != COLUMN or state.get("status") != "safety_stop":
        raise ValueError("the C3 continue rule requires C3 active and safety-stopped")
    if state.get("pending_b2_build"):
        raise ValueError("the C3 continue rule must not precede a prepared B2 build")
    restoration = state.get("settings_restore") or {}
    if restoration.get("status") != "verified" or restoration.get("verification", {}).get("profile") != "baseline":
        raise ValueError("the C3 continue rule requires a verified baseline")
    entry = state.get("columns", {}).get(COLUMN) or {}
    if (entry.get("hint_rule") or {}).get("rule") != HINT_RULE:
        raise ValueError("the C3 continue rule requires the C3 hint rule")
    if entry.get("terminal_rule") or state.get("c3_attempt_caps"):
        raise ValueError("the C3 continue rule or a C3 cap is already recorded")
    rows = [row for row in state.get("attempts", []) if row.get("column") == COLUMN]
    if any(row.get("phase") in ("B1", "B2") for row in rows):
        raise ValueError("the C3 continue rule must precede C3 B1 and B2")
    a_rows = [row for row in rows if row.get("slot_id") == A_SLOT]
    if not 1 <= len(a_rows) <= BASE_ATTEMPTS or any(
            row.get("phase") != "A" or row.get("attempt") != number or row.get("valid") is not False
            or row.get("directory") != f"{A_SLOT}-attempt-{number}" for number, row in enumerate(a_rows, 1)):
        raise ValueError(f"the C3 continue rule requires one to {BASE_ATTEMPTS} C3 A attempts indexed invalid")
    now = clock()
    by = user or getpass.getuser()
    rule = {**terminal_record(), "at": now, "by": by, "reason": reason}
    caps = [{"column": COLUMN, "slot_id": slot, "cap": CONTINUE_CAP, "base": BASE_ATTEMPTS, "at": now, "by": by,
             "reason": reason, "rule": CONTINUE_RULE} for slot in (A_SLOT, B1_SLOT)]
    entry["terminal_rule"] = rule
    state.setdefault("c3_attempt_caps", []).extend(caps)
    state.setdefault("audit", []).append({"kind": CONTINUE_EVENT, "at": now, "column": COLUMN, "slot_id": A_SLOT,
                                          "stopped_attempt": a_rows[-1]["directory"], "reason": reason,
                                          "cap": CONTINUE_CAP, "slots": [A_SLOT, B1_SLOT], "rule": CONTINUE_RULE,
                                          "owner_decision": CONTINUE_QUOTE})
    return {"terminal_rule": rule, "caps": caps}


def record_fresh_continue(state, *, reason, clock=time.time, user=None):
    """Closing-73: carry the closing-72 rule into a fresh C3 directory, before any C3 attempt.

    The product fix of closing-73 needs a new build and therefore a fresh C3 directory (closing-56). The owner's
    closing-72 decision ("C3 A 와 B1 을 3회 더 허가") still applies there. A fresh directory starts with the normal
    budget of three attempts per slot, which is what the owner granted, so no cap is recorded.

    Fail closed unless: the reason quotes the decision; C3 is the active column with its entry created by the carry;
    the rule is not yet recorded; and no C3 A, B1 or B2 row or dispatched attempt exists."""
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("continue reason must be 10-500 characters")
    if CONTINUE_QUOTE not in reason:
        raise ValueError(f"the reason must quote the owner's decision: {CONTINUE_QUOTE}")
    if state.get("active_column") != COLUMN:
        raise ValueError("the C3 continue rule needs C3 as the active column")
    entry = state.get("columns", {}).get(COLUMN)
    if entry is None:
        raise ValueError("the C3 column has not started")
    if entry.get("terminal_rule"):
        raise ValueError("the C3 continue rule is already recorded")
    if any(row.get("column") == COLUMN and row.get("phase") in ("A", "B1", "B2") for row in state.get("attempts", [])):
        raise ValueError("the C3 continue rule must precede every C3 A, B1 and B2 attempt")
    if any(str(name).startswith(("A-", "B1-", "B2-")) for name in (entry.get("activity_rule") or {}).get("attempts", ())):
        raise ValueError("the C3 continue rule must precede every C3 A, B1 and B2 attempt")
    now = clock()
    by = user or getpass.getuser()
    rule = {**terminal_record(), "at": now, "by": by, "reason": reason, "fresh": True}
    entry["terminal_rule"] = rule
    state.setdefault("audit", []).append({"kind": CONTINUE_EVENT, "at": now, "column": COLUMN, "stopped_attempt": None,
                                          "reason": reason, "rule": CONTINUE_RULE, "fresh": True,
                                          "owner_decision": CONTINUE_QUOTE})
    return rule

