"""Closing-60: generic, answer-free operator strategy hints, installed at runtime (owner, 2026-12-13).

Owner decisions: "지금 힌트 넣고 C2 B2 재실행" (about 22:50 KST) and "힌트를 최대한 자세히 넣을 수 있을 만큼만 넣어라"
(about 22:55 KST). The six hints describe the general diagnosis and remedy strategy of a database-backed service whose
writes fail (standard practice, and what LiveProbe's own analyses already reported). They name no target pod, node,
value, access-rule line or field value, and nothing in them is derived from sealed answer material.

operator_policy is a frozen control module and stays byte-identical. During one attempt this module replaces four of its
attributes, which operate() resolves at call time, and restores them afterwards:

- HINTS: the original seven, unchanged and first, then the six strategy hints in the order below.
- next_hint(coverage, cycle): while any original hint area is uncovered, the first uncovered original, exactly as the
  frozen rule. Once all seven are covered, the next unused strategy hint (1 to 6), then the six in a cycle. When an
  open Core question with a PREFERRED_REASONS reason_code is listed in this round, the next strategy hint first.
- _answer(question, hint): a free-question answer that falls through to the hint uses the next strategy hint for a
  PREFERRED_REASONS question and the coverage rule otherwise. Approvals, options, credential refusals and code-fix
  consent are untouched.
- operate(...): binds this attempt's rounds (used to count accepted strategy hints) and observes the /plans listing
  (to see the open questions of the current round). Every call is passed through unchanged.

"Used" means an accepted round whose hint_key is a strategy key. The frozen cycle counter only advances when the
coverage equals len(HINTS), which can no longer happen with thirteen hints, so the cycle is kept here instead.
"""

from contextlib import contextmanager

from . import operator_policy

HINT_RULE = "closing-60-strategy-hints"
STRATEGY_HINTS = (
    ("current_roles", "Before changing anything, confirm with read-only checks which database pod is currently the "
                      "primary that accepts writes (for example by running `SELECT pg_is_in_recovery()` or "
                      "`SHOW transaction_read_only` on each database pod) and which pods each Service and its "
                      "EndpointSlices actually select, including any separate read-write Service."),
    ("writer_routing", "If writes fail with read-only or 'cannot execute in a read-only transaction' errors, the write "
                       "path may still route to a pod that is no longer the primary. Route the write Service only to "
                       "the pod that currently accepts writes, using the selector change you are permitted to make."),
    ("access_rule", "If the pod that accepts writes refuses the application's connections (authentication or "
                    "host-based access errors in its log), add the missing access rule on that pod only, for the "
                    "application's database, user and client network, using the access-rule change you are permitted "
                    "to make."),
    ("client_connections", "After routing and access are correct, existing pooled client connections can keep failing "
                           "until they reconnect. Check whether client errors continue after the change, and include "
                           "reconnecting or restarting the client workload in the plan if that is permitted."),
    ("combined_change", "If one permitted change did not restore service, plan the dependent changes together "
                        "(routing, access rule, client connections) as one change and verify them together, instead "
                        "of retrying a single change."),
    ("permitted_scope", "When a step is rejected as outside the permitted scope, list the objects you are allowed to "
                        "change and solve the problem using only those."),
)
STRATEGY_KEYS = tuple(key for key, _ in STRATEGY_HINTS)
PREFERRED_REASONS = ("no_confident_plan", "same_cause_repeated", "observation_needed")
ORDER = ("The original seven hints first, unchanged, by uncovered evidence area as before; once all seven are covered, "
         "the next unused strategy hint (current_roles, writer_routing, access_rule, client_connections, "
         "combined_change, permitted_scope), then those six in a cycle. A free question whose reason_code is "
         "no_confident_plan, same_cause_repeated or observation_needed takes the next unused strategy hint first, "
         "then the six in a cycle.")


def rule_record():
    """The hint rule as recorded in series.json (columns.<column>.hint_rule); attempts are appended before dispatch."""
    return {"rule": HINT_RULE, "hints": list(STRATEGY_KEYS), "order": ORDER,
            "preferred_reasons": list(PREFERRED_REASONS), "attempts": []}


class HintState:
    def __init__(self, original, hints=STRATEGY_HINTS):
        self.original = tuple(original)
        self.hints = tuple(hints)  # Closing-68: C3 installs its own hint set through the same rule.
        self.keys = tuple(key for key, _ in self.hints)
        self.rounds = None
        self.questions = ()
        self.base = None

    def used(self):
        return [entry.get("hint_key") for entry in self.rounds or ()
                if entry.get("decision_status") == "accepted" and entry.get("hint_key") in self.keys]

    def next_strategy(self):
        used = self.used()
        return next((hint for hint in self.hints if hint[0] not in used),
                    self.hints[len(used) % len(self.hints)])

    def preferred_pending(self):
        return any(isinstance(q, dict) and q.get("status") == "open" and q.get("reason_code") in PREFERRED_REASONS
                   for q in self.questions)

    def coverage_hint(self, coverage):
        return next(((key, text) for key, text in self.original if key not in coverage), None) or self.next_strategy()


@contextmanager
def strategy_hints(active, hints=STRATEGY_HINTS, rule=HINT_RULE):
    """Install the closing-60 hints for one attempt when active; always restore the frozen attributes.

    Closing-68: `hints` and `rule` select the hint set (the C2 set by default, the C3 set for C3 attempts)."""
    if not active:
        yield None
        return
    hints = tuple(hints)
    names = ("HINTS", "next_hint", "_answer", "operate")
    saved = {name: getattr(operator_policy, name) for name in names}
    if any(getattr(saved[name], "hint_rule", None) for name in names[1:]) or {k for k, _ in saved["HINTS"]} & {
            key for key, _ in hints}:
        raise RuntimeError("closing-60 strategy hints are already installed")
    state = HintState(saved["HINTS"], hints)
    original_answer, original_operate = saved["_answer"], saved["operate"]

    def next_hint(coverage, cycle):
        state.base = state.coverage_hint(coverage)
        return state.next_strategy() if state.preferred_pending() else state.base

    def answer(question, hint):
        result = original_answer(question, hint)
        if not result.get("hint_key"):
            return result
        chosen = (state.next_strategy() if (question.get("reason_code") or "") in PREFERRED_REASONS
                  else state.base or hint)
        return {**result, "answer": chosen[1], "hint_key": chosen[0]}

    def operate(incident_id, driver, *, api, rounds, **kwargs):
        listing = f"/api/incidents/{incident_id}/plans"

        def observed(path, *args, **options):
            reply = api(path, *args, **options)
            if path == listing and not args and not options and isinstance(reply, dict):
                state.questions = tuple(reply.get("questions") or ())
            return reply

        state.rounds = rounds
        return original_operate(incident_id, driver, api=observed, rounds=rounds, **kwargs)

    for function in (next_hint, answer, operate):
        function.hint_rule = rule
    try:
        operator_policy.HINTS = saved["HINTS"] + hints
        operator_policy.next_hint = next_hint
        operator_policy._answer = answer
        operator_policy.operate = operate
        yield state
    finally:
        for name, value in saved.items():
            setattr(operator_policy, name, value)
