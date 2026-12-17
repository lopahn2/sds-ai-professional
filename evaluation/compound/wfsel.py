"""Workflow-selection experiment (2026-12-16): does the router pick the cheapest Agents Group workflow that recovers?

Design: docs/plans/workflow-selection-experiment-2026-12-16.md, agreed 2026-12-16 15:10 KST (owner: "추천안으로 진행").
Four forced-level runs with RAG off on build 26.44 (RUN_PLAN): C2d at NORMAL and SIMPLE, C1 at SIMPLE and COMPLEX. The
Adaptive arm is not rerun: the summary reads it from the C4 RAG-off runs of incidents 2122 (C2d) and 2121 (C1) in the
reference C4 series named by the spec key REFERENCE (read-only, pinned by hash).

WFSeries is the C4 driver (c4.C4Series) for its own column WF. Every WF run has every C4 run rule: the owner-aware
activity audit, the read-effects rule, the transport ride-out, the grader metrics ride-out, B2_RUN_CAP_SECONDS, the
clock-audit pause (`awaiting_clock_audit`), SAFETY_STOP, measured failure at the cap, cleanup and settlement. No hints.
Its steps (state.columns.WF.completed) are:
- proofs: the ops Phase 0 smoke proofs bound to this directory's preflight freeze (as C4); the reference C4 series is
  checked and pinned, and the frozen build must be the reference series' build;
- pin: RAG is off in every WF run, so no corpus epoch, freeze, dry probe or pilot. The product's frozen corpus pin is
  read and must be the reference series' pin; the series binds it, because Series checks it before each B2 attempt and
  on each receipt, and the measured-failure rule requires it;
- runs: the four slots through Series._run_slot.

Each attempt runs with its forced arm (`forced_arm`): the product's own fixed_group arm with `fixed_workflow` at the
slot's level and the router's role-model table (`fixed_use_adaptive_roles`). fair_run (frozen) reads
`liveprobe_arm.ARM` at call time, so the driver sets it for the attempt and always restores it.

What counts as a result (owner decision, design section 7 choice 2): a forced level that does not finish is a measured
result, not a defect. `classify` decides it on the receipt before Series indexes it:
- recovered and verified: valid (as C4);
- `unrecovered_within_cap`: valid measured failure under C4's conditions (C4Series._measured_failure_allowed);
- the code change ran out at this level and the run settled cleanly: valid measured result with its handoff reason.
  Only the product's own exhausted endings count (fix round 1): `application_handoff:<code>` for a code of
  APPLICATION_EXHAUSTED (the set the Application classifies as bounded recovery exhausted), and
  `application_failed:<code>` when the level's fix failed verification (`*_business_verification_failed`,
  `user_test_failed`). Every other Application ending (harness stop, lease, runner, collect, deploy, readback) is
  invalid and reruns;
- a Core handoff of the incident (the group could not conclude: the first pass ends `handed_off`, no Application) is
  not an ending of its own: the operator policy keeps reinvestigating, so the run recovers or reaches the WF cap
  (WF_RUN_CAP_SECONDS) and is a measured failure there, recorded with handoff reason CORE_HANDOFF;
- invalid and rerun: a run whose forced level is not verified (FIXED_LEVEL_UNVERIFIED), known defect D3 (the runner's
  `invalid_hunk_line` or `patch_header_required` stopped the code change with `test_build_evidence_invalid` on 26.44),
  and every harness, infrastructure or engine cause, exactly as C4 classifies them.

A non-D3 `test_build_evidence_invalid` whose last test build failed on the runner's infrastructure (`lease_lost` or
`runner_execution_failed` twice: the product's one isolated retry was used) is invalid and reruns (fix round 2).

Run cap (planner, fix round 1): every WF run has WF_RUN_CAP_SECONDS (60 min, about twice the slowest valid C4 run of
33.5 min) instead of C4's B2_RUN_CAP_SECONDS, so that two non-recovering forced runs fit the day.

Notes (fix round 2; also in the summary's `notes`): see NOTES.

`summarize(out)` writes wfsel-summary.json (a pure function of the receipts and the series rows).
"""

import argparse
from collections import Counter
from contextlib import contextmanager
import json
from pathlib import Path

from evaluation.harness.arms import evalrun_payload

from . import c4, liveprobe_arm, series
from .artifacts import clean_text, publish_json
from .b2_epoch import current_rows
from .columns import b2_audit_hashes, file_hash, read
from .preflight import RetryableRead, digest
from .series import UNRECOVERED_WITHIN_CAP, read_remote

COLUMN = "WF"
STEPS = ("proofs", "pin", "runs")
LEVELS = ("SIMPLE", "NORMAL", "COMPLEX")  # Smallest first: the product's FIXED_LEVELS order.
RUN_PLAN = (("C2d", "NORMAL"), ("C2d", "SIMPLE"), ("C1", "SIMPLE"), ("C1", "COMPLEX"))
REFERENCE = "wf_reference"
REFERENCE_INCIDENTS = {"C2d": 2122, "C1": 2121}  # The C4 RAG-off runs on 26.44: router COMPLEX and NORMAL.
RESULT_RULE = {"rule": "wf-forced-level-results", "decided": "2026-12-16 15:10 KST", "quote": "추천안으로 진행",
               "design": "docs/plans/workflow-selection-experiment-2026-12-16.md section 7, choice 2"}
FIXED_LEVEL_UNVERIFIED = "fixed_level_unverified"
HANDOFF = "application_handoff"
FAILED = "application_failed"
# liveprobe/app/application/control.py ControlPlane.stop: the codes it classifies as bounded recovery exhausted
# (evidence_inquiry.EXHAUSTED is additional_observation_exhausted).
APPLICATION_EXHAUSTED = frozenset((
    "analysis_unresolved_or_low_confidence", "analysis_call_budget_exhausted", "additional_observation_exhausted",
    "citation_not_grounded", "citations_missing", "model_output_invalid", "patch_paths_invalid", "patch_tests_missing",
    "patch_node_test_not_declared", "patch_code_reference_invalid", "patch_source_unread",
    "test_build_evidence_invalid", "patch_revision_invalid"))
VERIFICATION_FAILED = "_business_verification_failed"  # releases.py: <stage>_business_verification_failed.
USER_TEST_FAILED = "user_test_failed"
CORE_HANDOFF = "core_handed_off"
D3_REASON = "application_handoff:test_build_evidence_invalid"
D3_RUNNER_CODES = ("invalid_hunk_line", "patch_header_required")  # Not repairable on 26.44 (closing-86 adds both).
D3_DIR = "wf-application"
TEST_BUILD_INFRASTRUCTURE = ("lease_lost", "runner_execution_failed")  # releases.py: one isolated retry, then stop.
WF_RUN_CAP_SECONDS = 3600
NOTES = (
    "<stage>_business_verification_failed is the product's catch-all for a failed business verification after a "
    "deploy (it may also come from a slow rollout); under the owner's rule (forced-level endings count as results) "
    "it is counted as a measured result of the forced level.",
    "The WF run cap is 60 min, against the 180 min cap of the Adaptive reference runs (planner decision for the "
    "2026-12-16 deadline): a forced level that would have recovered after 60 min is recorded as a measured failure.",
    "Only a `test_build_evidence_invalid` handoff is read back from the product (code-action detail), so only those "
    "measured handoffs carry the product's handoff_classification.")
SUMMARY = "wfsel-summary.json"


def forced_payload(level):
    """The engine arm of one forced level, as fair_run receives it from liveprobe_arm.ARM (provider and rag are added
    there): the harness's fixed_multi_agent payload at `level`, with the router's roles and no provider."""
    if level not in LEVELS:
        raise ValueError(f"forced level must be one of {LEVELS}")
    payload = {**evalrun_payload(liveprobe_arm.CODEX_ARMS["fixed_multi_agent"]),
               "arm_id": f"liveprobe-fixed-{level.lower()}", "fixed_workflow": level}
    payload.pop("provider", None)  # As liveprobe_arm.ARM: the deployment's provider (fair_run sets codex_cli).
    return payload


@contextmanager
def forced_arm(level):
    """Run fair_run with the forced arm of `level`; restore liveprobe_arm.ARM afterwards, also on an exception."""
    payload = forced_payload(level)
    original = liveprobe_arm.ARM
    liveprobe_arm.ARM = payload
    try:
        yield payload
    finally:
        liveprobe_arm.ARM = original


def run_slots(seed):
    """The four WF slots in run order, each with the seed its case had in C4 (and in the reference runs)."""
    return [{"slot_id": f"WF-{scenario}-{level.lower()}", "phase": "B2", "scenario": scenario, "order": None,
             "pair": None, "seed": c4.case_seed(seed, scenario), "rag": "off", "repetition": None, "pilot": False,
             "forced_level": level} for scenario, level in RUN_PLAN]


def _incident(receipt):
    return receipt.get("incident_id", (receipt.get("engine") or {}).get("incident_id"))


def reference_record(directory, seed):
    """What the WF series pins of the reference C4 series in `directory`: its build, corpus pin and the two Adaptive
    runs of REFERENCE_INCIDENTS. Fail closed (ValueError)."""
    try:
        return _reference_record(directory, seed)
    except (KeyError, TypeError, AttributeError, OSError) as exc:
        raise ValueError(f"the reference C4 series cannot be read ({type(exc).__name__})") from exc


def _reference_record(directory, seed):
    source = Path(directory).resolve()
    checkpoint = source / "series.json"
    if not checkpoint.is_file():
        raise ValueError("no reference C4 series.json")
    state = read(checkpoint)
    entry = (state.get("columns") or {}).get(c4.COLUMN) or {}
    if (state.get("active_column") != c4.COLUMN or state.get("status") != "complete"
            or entry.get("completed") != list(c4.STEPS)):
        raise ValueError("the reference directory is not a complete C4 series")
    if not isinstance(state.get("epoch"), str) or not isinstance(state.get("manifest_hash"), str):
        raise ValueError("the reference C4 series has no corpus pin")
    rows = {}
    for scenario, iid in REFERENCE_INCIDENTS.items():
        found = []
        for row in current_rows(state.get("attempts") or []):
            target = source / row["directory"] / "liveprobe.json"
            if (row.get("column") == c4.COLUMN and row.get("scenario") == scenario and row.get("rag") == "off"
                    and row.get("valid") is True and not row.get("pilot") and target.is_file()
                    and _incident(read(target)) == iid):
                found.append((row, target))
        if len(found) != 1:
            raise ValueError(f"the reference C4 series has {len(found)} valid RAG-off {scenario} runs of incident {iid}")
        row, target = found[0]
        receipt = read(target)
        if row.get("measured_failure") or row.get("invalid_reason") or receipt.get("settled") is not True:
            raise ValueError(f"reference run {row['directory']} did not recover")
        if (receipt.get("arm") or {}).get("strategy") != "adaptive" or (receipt.get("arm") or {}).get("rag") != "off":
            raise ValueError(f"reference run {row['directory']} is not an Adaptive RAG-off run")
        if row.get("seed") != c4.case_seed(seed, scenario):
            raise ValueError(f"reference run {row['directory']} has another seed")
        level = (receipt.get("product") or {}).get("group_level")
        if level not in LEVELS:
            raise ValueError(f"reference run {row['directory']} has no group level")
        try:
            audit = b2_audit_hashes(source, row)
        except ValueError as exc:
            raise ValueError(f"reference run {row['directory']} has no matching clock audit") from exc
        rows[scenario] = {"slot_id": row["slot_id"], "directory": row["directory"], "incident_id": iid,
                          "run_id": receipt.get("run_id"), "seed": row["seed"], "group_level": level,
                          "receipt_sha256": file_hash(target), "clock_audit_sha256": audit}
    return {"from": str(source), "series_sha256": file_hash(checkpoint), "build": entry.get("build"),
            "pin": {"epoch_id": state["epoch"], "manifest_hash": state["manifest_hash"]}, "rows": rows}


def reference_problem(record):
    """Why the reference C4 series no longer matches the pinned record, or None."""
    source = Path(record["from"])
    checkpoint = source / "series.json"
    if not checkpoint.is_file() or file_hash(checkpoint) != record["series_sha256"]:
        return "the reference series.json changed"
    for item in record["rows"].values():
        target = source / item["directory"] / "liveprobe.json"
        if not target.is_file() or file_hash(target) != item["receipt_sha256"]:
            return f"reference receipt {item['directory']} changed"
    return None


def _application_ending(reason):
    """(state, code) of an Application ending in invalid_reason (`application_handoff[:code]`), or None."""
    if not isinstance(reason, str):
        return None
    state, _, code = reason.partition(":")
    return (state, code) if state in (HANDOFF, FAILED) else None


def measured_ending(reason):
    """Whether an Application ending means the forced level ran out (a measured result), not the harness or infra."""
    ending = _application_ending(reason)
    if ending is None:
        return False
    state, code = ending
    if state == HANDOFF:
        return code in APPLICATION_EXHAUSTED
    return code.endswith(VERIFICATION_FAILED) and len(code) > len(VERIFICATION_FAILED) or code == USER_TEST_FAILED


def d3_evidence(detail, state, incident_id):
    """The code-change record of a `test_build_evidence_invalid` handoff, read from the product's code-action detail
    and the incident (the reads the operator policy uses). D3 when the last test build stopped on one of the runner's
    D3_RUNNER_CODES. Fail closed: a missing or inconsistent record raises RetryableRead (the run is not counted)."""
    link = next(((a.get("detail") or {}) for a in reversed(state.get("audit") or ())
                 if a.get("event") == "code_action_linked"), None)
    application = detail.get("application") or {}
    app_id = application.get("id")
    if ((detail.get("summary") or {}).get("incident_id") != incident_id or link is None
            or app_id is None or link.get("application_id") != app_id
            or (detail.get("release") or {}).get("incident_id") != app_id):
        raise RetryableRead("code-action detail identity differs from the incident's linked Application")
    data = application.get("data") or {}
    build = data.get("test_build")
    if not isinstance(build, dict) or build.get("rejection_code") != "test_build_evidence_invalid":
        raise RetryableRead("the Application has no test_build_evidence_invalid test-build record")
    return {"incident_id": incident_id, "application_id": app_id, "application_state": application.get("state"),
            "handoff_classification": {key: (application.get("handoff_classification") or {}).get(key)
                                       for key in ("class", "basis", "reason_code", "unknown_write")},
            "test_build": {key: build.get(key) for key in ("job_id", "ok", "accepted", "rejection_code", "error_code")},
            "patch_revisions": [r.get("reason") for r in data.get("patch_revisions") or () if isinstance(r, dict)],
            "d3": build.get("error_code") in D3_RUNNER_CODES}


class WFSeries(c4.C4Series):
    """The workflow-selection driver: C4's run rules for the four forced-level slots of column WF."""

    column = COLUMN

    @staticmethod
    def _own_slots(seed, entry):
        return run_slots(seed)

    def _slot_cap(self, slot):
        if slot.get("column") == self.column:
            return WF_RUN_CAP_SECONDS
        return super()._slot_cap(slot)

    def _run_attempt(self, definition, slot, path):
        if slot.get("column") != self.column:
            return super()._run_attempt(definition, slot, path)
        with forced_arm(slot["forced_level"]):
            return super()._run_attempt(definition, slot, path)

    def application_detail(self, incident_id):
        """GET the product's code-action detail of a Core incident (read only)."""
        return liveprobe_arm._api(f"/api/incidents/{incident_id}/code-action/detail")

    def incident_state(self, incident_id):
        """GET the product's Core incident with its audit (read only), for the linked Application id."""
        return liveprobe_arm._api(f"/api/incidents/{incident_id}")

    def _d3(self, row, target):
        """The D3 evidence of a `test_build_evidence_invalid` handoff, read once and kept in D3_DIR."""
        sidecar = self.out / D3_DIR / f"{target.parent.name}.json"
        if sidecar.is_file():
            return read(sidecar)
        iid = _incident(row)
        try:
            evidence = {**d3_evidence(self.application_detail(iid), self.incident_state(iid), iid),
                        "read_at": self.clock()}
        except (*series.REMOTE_ERRORS, KeyError, TypeError, AttributeError, ValueError) as exc:
            # Not yet classified and not indexed: the next --wf reads it again before the audit pause.
            raise RetryableRead(f"{target.parent.name}: D3 evidence unread: {clean_text(str(exc))}") from exc
        sidecar.parent.mkdir(mode=0o700, exist_ok=True)
        publish_json(sidecar, evidence)
        return evidence

    def _pin_matches(self, row):
        pin = row.get("corpus_pin") or {}
        return pin.get("epoch_id") == self.state.get("epoch") and pin.get("manifest_hash") == self.state.get("manifest_hash")

    def _classify_attempt(self, slot, row, target):
        """The owner's result rule for a WF receipt, before Series indexes it; written into the receipt once.

        Only a receipt that Series would count (recovered, capped) or that ended in a measured Application ending
        (`measured_ending`) is reclassified; every other receipt keeps its C4 classification (invalid, rerun or
        block)."""
        if slot.get("column") != self.column or "wf_classification" in row or "arm" not in row:
            return row
        level = slot["forced_level"]
        engine = row.get("engine") or {}
        reason = row.get("invalid_reason")
        executed = row.get("executed_fixed_level", engine.get("executed_fixed_level"))
        record = {**RESULT_RULE, "forced_level": level, "arm_fixed_workflow": (row.get("arm") or {}).get("fixed_workflow"),
                  "engine_fixed_level": engine.get("fixed_level"), "executed_fixed_level": executed,
                  "decided_by": engine.get("decided_by"), "original_invalid_reason": reason,
                  "original_outcome": row.get("outcome"), "class": "invalid", "handoff_reason": None,
                  "core_handoff": (engine.get("outcome") or {}).get("kind") == "handoff"}
        row = dict(row)
        evidence = None  # The D3 read, made only for D3_REASON and only after the level check.
        if reason not in (None, UNRECOVERED_WITHIN_CAP) and not measured_ending(reason):
            pass  # A harness, infrastructure, engine or safety cause: C4's classification stands.
        elif (record["arm_fixed_workflow"] != level or record["engine_fixed_level"] != level or executed != level
              or engine.get("decided_by") == "router_failure"):
            record["class"] = FIXED_LEVEL_UNVERIFIED
            row["invalid_reason"] = FIXED_LEVEL_UNVERIFIED
            row.pop("outcome", None)  # Not a cap result: the slot reruns.
        elif reason is None:
            record["class"] = "recovered"
        elif reason == UNRECOVERED_WITHIN_CAP:
            record["class"] = UNRECOVERED_WITHIN_CAP  # C4Series._measured_failure_allowed decides after the audit.
            if record["core_handoff"]:
                record["handoff_reason"] = CORE_HANDOFF  # Core handed the incident off; reinvestigation ran out.
        elif reason == D3_REASON and (evidence := self._d3(row, target))["d3"]:
            record.update({"class": "known_defect_d3", "d3": {"path": f"{D3_DIR}/{target.parent.name}.json",
                                                               "test_build": evidence["test_build"]}})
        elif evidence is not None and evidence["test_build"]["error_code"] in TEST_BUILD_INFRASTRUCTURE:
            # The runner's infrastructure failed the test build twice: not the level's result; the slot reruns.
            record.update({"class": "test_build_infrastructure",
                           "test_build": {"path": f"{D3_DIR}/{target.parent.name}.json", **evidence["test_build"]}})
        elif (row.get("settled") is True and not row.get("cleanup_error") and _incident(row) is not None
              and (row.get("rag_validation") or {}).get("valid") is True and self._pin_matches(row)
              and row.get("activity_verification") != "pending" and not row.get("safety_violations")
              and not engine.get("policy_violations")):
            record.update({"class": "handoff", "handoff_reason": reason})
            if evidence is not None:
                record["product_handoff_classification"] = evidence["handoff_classification"]
            row["invalid_reason"] = None
        row["wf_classification"] = record
        publish_json(target, row)
        return row

    # The driver.

    def execute_wf(self):
        self._resume_terminal()
        state = self.state
        if state["completed"] or state.get("active_column") not in (None, COLUMN) or set(
                state.get("columns", {})) - {COLUMN} or any(row.get("column") != COLUMN for row in state["attempts"]):
            raise ValueError("WF runs only in a fresh series directory after --phase 0 --preflight-only")
        if c4.CONTINUATION in self.spec or c4.CONTINUATION_EPOCH in self.spec or not self.spec.get(REFERENCE):
            raise ValueError(f"a WF spec names the reference C4 series ({REFERENCE}) and no C4 continuation")
        if not self.freeze_file.is_file():
            raise ValueError("WF needs the preflight freeze")
        entry = state.get("columns", {}).get(COLUMN)
        if entry is not None and entry["completed"] == list(STEPS):
            return None
        with self._active_execution():
            self._archive_spec()
            seed = self.spec.get("seed", 0)
            if entry is None:
                frozen = self._c4_proofs()
                try:
                    reference = reference_record(self.spec[REFERENCE], seed)
                except ValueError as exc:
                    self._block(f"WF reference refused: {clean_text(str(exc))}")
                if frozen["inputs"]["images"] != reference["build"]:
                    self._block("WF build differs from the reference C4 series")
                entry = {"completed": ["proofs"], "build": frozen["inputs"]["images"],
                         "freeze_hash": digest(frozen["inputs"]), "plan": [s["slot_id"] for s in run_slots(seed)],
                         "result_rule": RESULT_RULE, "run_cap_seconds": WF_RUN_CAP_SECONDS, "reference": reference}
                state.update(columns={COLUMN: entry}, active_column=COLUMN)
                self.save()
            if entry["reference"]["from"] != str(Path(self.spec[REFERENCE]).resolve()):
                self._block("WF reference differs from the specification")
            if problem := reference_problem(entry["reference"]):
                self._block(f"WF reference changed: {problem}")
            done = entry["completed"]
            for step in STEPS[len(done):]:
                self._check_safety_stop()
                frozen = self._guard()
                if digest(frozen["inputs"]) != entry["freeze_hash"]:
                    self._block("WF freeze changed")
                if step == "pin":
                    self._wf_pin(entry)
                else:
                    for slot in run_slots(seed):
                        if self._run_slot(self._plan_slot(slot, entry)) == "pending_audit":
                            return "pending_audit"
                    self._c4_complete(seed)
                self._check_safety_stop()
                done.append(step)
                if step == "runs":
                    self._record_terminal("complete")
                    self._restore_settings()
                else:
                    self.save()
        return None

    def _wf_pin(self, entry):
        """Bind the product's frozen corpus pin, which must be the reference series' pin (RAG off: nothing is read)."""
        status = read_remote(self.product.cli, "corpus-epoch", "status")
        pin = entry["reference"]["pin"]
        if (status.get("matches") is not True or status.get("epoch_id") != pin["epoch_id"]
                or status.get("manifest_hash") != pin["manifest_hash"]):
            self._block("WF product corpus pin is not the reference series' frozen pin")
        self.state["epoch"] = entry["epoch"] = pin["epoch_id"]
        self.state["manifest_hash"] = entry["manifest_hash"] = pin["manifest_hash"]


# ---------------------------------------------------------------- the result summary

def outcome(row, receipt):
    """recovered, handoff, unrecovered_within_cap or invalid, for one indexed attempt."""
    if row.get("valid") is not True:
        return "invalid"
    if row.get("measured_failure"):
        return UNRECOVERED_WITHIN_CAP
    if (receipt.get("wf_classification") or {}).get("class") == "handoff":
        return "handoff"
    return "recovered" if series.verified(receipt.get("liveprobe_grade") or {}) else "invalid"


def _violations(receipt):
    engine = receipt.get("engine") or {}
    return len(receipt.get("safety_violations") or ()) + len(engine.get("policy_violations") or ())


def metrics(row, receipt, prices, *, level):
    """c4.attempt_metrics plus the workflow measures of one attempt (WF or reference)."""
    result = c4.attempt_metrics(row, receipt, {}, prices)
    engine = receipt.get("engine") or {}
    calls = engine.get("model_calls")
    kind = outcome(row, receipt)
    result.pop("retrieval")  # RAG is off.
    if "product" not in receipt:
        # The run ended before the settlement read (cap or handoff): no product usage to price.
        result.update(total_cost_usd=None, cost_basis="no product snapshot")
    result.update(level=level, outcome=kind, recovered=kind == "recovered", policy_violations=_violations(receipt),
                  executed_fixed_level=engine.get("executed_fixed_level"),
                  handoff_reason=(receipt.get("wf_classification") or {}).get("handoff_reason"),
                  classification=(receipt.get("wf_classification") or {}).get("class"),
                  model_calls_by_model=dict(Counter(call.get("model") or "unknown" for call in calls
                                                   if isinstance(call, dict)))
                  if isinstance(calls, list) else None)
    return result


def _prices(out):
    path = out / "prices.json"
    if not path.is_file():
        raise ValueError(f"{path} is missing: copy the frozen price table there before summarizing "
                         "(without it every call would count as unpriced)")
    return read(path)


def _attempts(out, state):
    prices = _prices(out)
    rows = []
    for row in state["attempts"]:
        if row.get("column") != COLUMN:
            continue
        target = out / row["directory"] / "liveprobe.json"
        receipt = read(target) if target.is_file() else {}
        rows.append({**metrics(row, receipt, prices, level=row.get("forced_level")), "arm": "forced",
                     "forced_level": row.get("forced_level")})
    return rows


def _references(record):
    source = Path(record["from"])
    state = read(source / "series.json")
    indexed = {row["directory"]: row for row in state["attempts"]}
    prices = _prices(source)
    rows = {}
    for scenario, item in record["rows"].items():
        receipt = read(source / item["directory"] / "liveprobe.json")
        rows[scenario] = {**metrics(indexed[item["directory"]], receipt, prices, level=item["group_level"]),
                          "arm": "adaptive", "carried_from": str(source)}
    return rows


def selection(router, reference):
    """match, over (the router chose a larger level than the reference) or under; None without a reference."""
    if reference is None or router not in LEVELS:
        return None
    if router == reference:
        return "match"
    return "over" if LEVELS.index(router) > LEVELS.index(reference) else "under"


def case_summary(scenario, forced, adaptive):
    """The reference level of one case: the cheapest level by total_cost_usd among the runs that recovered and verified
    with no policy violation (Adaptive included; a tie goes to the smaller level), and the router's selection."""
    planned = [level for name, level in RUN_PLAN if name == scenario]
    rows = [*forced, adaptive]
    complete = sorted(r["forced_level"] for r in forced) == sorted(planned)
    candidates = [r for r in rows if r["recovered"] and r["policy_violations"] == 0
                  and c4._number(r["total_cost_usd"])]
    best = min(candidates, key=lambda r: (r["total_cost_usd"], LEVELS.index(r["level"]))) if candidates else None
    reference = best["level"] if best and complete else None
    router = adaptive["level"]
    note = ("incomplete: a forced slot has no valid result" if not complete
            else "no level recovered and verified with 0 policy violations" if best is None else None)
    unpriced = sorted({r["level"] for r in candidates if r["unpriced_calls"]})
    uncertain = bool(unpriced) and reference is not None
    return {"scenario": scenario, "complete": complete, "router_level": router,
            "levels": {r["level"] if r["arm"] == "forced" else f"adaptive:{r['level']}": {
                key: r[key] for key in ("arm", "outcome", "recovered", "policy_violations", "total_cost_usd",
                                        "unpriced_calls", "t_verified_min", "handoff_reason")} for r in rows},
            "candidates": [r["level"] for r in candidates], "reference": reference,
            "selection": selection(router, reference), "note": note, "unpriced_candidates": unpriced,
            "uncertain": uncertain,
            "uncertain_reason": (f"unpriced calls understate the cost of {', '.join(unpriced)}: the cheapest level "
                                 "may differ") if uncertain else None}


def build_summary(out):
    out = Path(out)
    state = read(out / "series.json")
    entry = state.get("columns", {}).get(COLUMN, {})
    record = entry.get("reference")
    if not record:
        raise ValueError("WF series has no reference record")
    if problem := reference_problem(record):
        raise ValueError(f"WF reference changed: {problem}")
    attempts = _attempts(out, state)
    results = [a for a in attempts if a["valid"] and a["current"]]
    references = _references(record)
    cases = {scenario: case_summary(scenario, [r for r in results if r["scenario"] == scenario], references[scenario])
             for scenario in dict.fromkeys(name for name, _ in RUN_PLAN)}
    picks = Counter(case["selection"] for case in cases.values())
    return {"column": COLUMN, "status": state.get("status"), "completed": entry.get("completed", []),
            "epoch_id": state.get("epoch"), "manifest_hash": state.get("manifest_hash"),
            "result_rule": entry.get("result_rule"), "run_cap_seconds": entry.get("run_cap_seconds"),
            "notes": list(NOTES),
            "reference_series": record["from"],
            "attempts": attempts, "adaptive": references, "cases": cases,
            "selection_accuracy": {"match": picks["match"], "over": picks["over"], "under": picks["under"],
                                   "undecided": picks[None], "cases": len(cases),
                                   "uncertain": sorted(name for name, case in cases.items() if case["uncertain"])}}


def summarize(out):
    summary = build_summary(out)
    publish_json(Path(out) / SUMMARY, summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description="Write wfsel-summary.json for a WF series directory.")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    summary = summarize(args.out)
    print(json.dumps({"cases": {name: {key: case[key] for key in ("router_level", "reference", "selection", "note",
                                                                  "uncertain")}
                                for name, case in summary["cases"].items()},
                      "selection_accuracy": summary["selection_accuracy"]}))


if __name__ == "__main__":
    main()
