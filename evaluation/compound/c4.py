"""C4 Part A: does the RAG-on arm recover a recurring, similar-level problem faster and cheaper (2026-12-15)?

Design: docs/plans/c4-autorag-recurrence-2026-12-14.md, "Detailed design, version 2" (sections 3-8). The owner's claim:
"AutoRag를 켜고 비슷한 수준의 문제를 발생했을때 유의미한 시간 단축과 비용감축이 있는 것이다".

C4Series runs in a fresh series directory after the planner's `--phase 0 --preflight-only` and the ops proof carry.
Its steps (state.columns.C4.completed) are:
- proofs: the ops Phase 0 smoke proofs bound to the preflight freeze (the check a fresh first column makes);
- epoch: `corpus-epoch start --id EPOCH_ID --since SINCE` (product build 26.38);
- freeze: the C4 leak rule (section 6, items 1 and 3) on the store's memory, the product corpus check and freeze, the
  frozen memory checked again, the manifest and documents published. `series.check_leakage` is not used: it refuses
  same-family identifiers by design, and C4 is a same-family test;
- probe: a SELECT-only dry probe; for each case the product's own `best_memory` over the frozen memory documents must
  return a verified resolution with similarity of at least MATCH;
- pilot: one RAG-on C2c run, flagged `rehearsal` afterwards; one attempt unless the planner records a rerun;
- runs: the ten slots of RUN_PLAN through Series._run_slot (gaps, guards, caps, safety stop, audits, receipts).

Closing-80: a series whose spec has `c4_continuation` continues an earlier, stopped C4 series on a later build. It
carries that series' valid runs, runs only the remaining slots under its own corpus epoch and runs no second pilot
(see CONTINUATION below).

Every C4 run is clock-audited, has no F7 checkpoint and no on-cap pairing (every run has B2_RUN_CAP_SECONDS), and an
audited run that reaches the cap unrecovered is the arm's measured result. Each attempt runs under the owner-aware
activity audit, the read-effects rule, the transport ride-out and the grader metrics ride-out; never under strategy
hints or the closing-72 wrapper. The 17 frozen control modules are not touched.

`summarize(out)` writes c4-summary.json from the receipts and the series rows (a pure function of those files).
"""

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import getpass
import json
import math
from pathlib import Path
import time

from . import c3_retry, series
from .artifacts import clean_text, publish_json, write_json
from .b2_epoch import EPOCH_KEY, current_rows
from .columns import b2_audit_hashes, file_hash, read
from .preflight import digest
from .read_effects import read_effects, rule_record as read_effect_rule_record
from .scenario_registry import case_revision
from .series import (ACTIVITY_RULE, CASES, CORPUS_DOCUMENTS, REMOTE_ERRORS, SAFETY_STOP, UNRECOVERED_WITHIN_CAP,
                     Series, owner_aware_rollbacks, read_remote, validate_smoke_proofs)
from .transport_ride_out import OUTAGE_DIR, RIDE_OUT_RULE, RideOut, ride_out_transport

COLUMN = "C4"
STEPS = ("proofs", "epoch", "freeze", "probe", "pilot", "runs")
EPOCH_ID = "fair-rerun-2026-12-03-C4"
SINCE = "2026-12-09T00:00:00+00:00"
# Section 2.3: the evaluation incidents whose valid runs wrote memory. Each has a past analysis; all but 2056 have a
# verified resolution: 17 eval_memory documents.
INCIDENTS = (2015, 2017, 2038, 2039, 2041, 2042, 2056, 2069, 2070)
NO_RESOLUTION = (2056,)
ANALYSIS = "past-analysis"
RESOLUTION = "verified-resolution"
MEMORY_SOURCES = (ANALYSIS, RESOLUTION)
# Section 5: each case's own valid incident, whose stored signature the dry probe matches against the frozen memory.
PROBE_INCIDENTS = {"C2c": 2041, "C1": 2017, "C2d": 2069}
MATCH = 0.5
PILOT = {"slot_id": "C4-pilot-C2c-on", "scenario": "C2c", "rag": "on", "repetition": None, "pilot": True}
RUN_PLAN = (("C2c", "off"), ("C2c", "on"), ("C2c", "on"), ("C2c", "off"),
            ("C1", "off"), ("C1", "on"), ("C1", "on"), ("C1", "off"),
            ("C2d", "off"), ("C2d", "on"))
JUDGED = ("C2c", "C1")  # Section 4.5; C2d is the bound case and is reported only.
REDUCTION_PCT = 20.0
PILOT_ATTEMPTS = 1
PILOT_RULE = "c4-pilot-rerun"
ACCEPT_RULE = "c4-accept-pilot"
PILOT_LIMIT = f"C4 pilot attempt budget used for {PILOT['slot_id']}; the planner decides a rerun (--c4-pilot-rerun)"
# Design section 7: the pilot must show a normal settlement, valid retrieval accounting and a verified precedent
# retrieved and cited. Otherwise the series blocks until the planner reruns (--c4-pilot-rerun) or accepts the pilot
# (--c4-accept-pilot).
PILOT_GATE = "C4 pilot gate unmet for "
GATE_CONDITIONS = {"settled": "no recovered or normal settled end", "rag_validation": "rag_validation not valid",
                   "verified_precedent": "no verified precedent retrieved and cited"}
SUMMARY = "c4-summary.json"
MEMORY_CHECK = "c4-memory-check.json"
DRY_PROBE_FILE = "c4-dry-probe.json"

# Closing-80 (owner, 2026-12-15 about 20:37 KST: "하네스 수정하고 6번부터 다시 하는걸로. 이미 나온 케이스는 독립적이라고
# 판단된다"). A C4 series whose spec names an earlier, stopped C4 series directory (CONTINUATION) continues that
# campaign on a later build:
# - the earlier series' valid, clock-audited runs are carried as they are (never rerun, never edited); this series runs
#   only the remaining slots of RUN_PLAN, and the earlier pilot stands;
# - it has its own corpus epoch (CONTINUATION_EPOCH_ID). Under the product's unchanged rules that epoch admits the 17
#   documents of INCIDENTS plus the memory the product itself wrote in the carried runs (one past analysis and one
#   verified resolution each). A case that already ran in this campaign then has a same-case precedent for the
#   signature a live run produces now. The first series' dry probe passed C1 with the 12-09 signature of incident 2017
#   (cpu_limit_binding), which live C1 runs no longer produce, so its C1 on run retrieved no precedent;
# - the dry probe covers the cases that still have a RAG-on slot. It uses the latest carried incident of the case (or
#   PROBE_INCIDENTS) and also requires the best precedent to belong to the case's own incidents (CASE_MEMORY and the
#   carried incidents of the case).
CONTINUATION = "c4_continuation"
CONTINUATION_EPOCH_ID = "fair-rerun-2026-12-03-C4b"
# Closing-82: the first series can be continued again on a later build (the earlier continuation stays as it is). A
# frozen epoch cannot be started again, so that continuation's spec names its own epoch with CONTINUATION_EPOCH. Only
# the ids below are accepted; without the key a continuation uses CONTINUATION_EPOCH_ID as before.
CONTINUATION_EPOCH = "c4_continuation_epoch"
# Closing-84: one id per later directory that continues the first series (C4c: 26.43, C4d and C4e: 26.44).
# Closing-87: C4f and C4g in reserve.
CONTINUATION_EPOCH_IDS = (CONTINUATION_EPOCH_ID, "fair-rerun-2026-12-03-C4c", "fair-rerun-2026-12-03-C4d",
                          "fair-rerun-2026-12-03-C4e", "fair-rerun-2026-12-03-C4f", "fair-rerun-2026-12-03-C4g")
CASE_MEMORY = {"C2c": (2041, 2042), "C1": (2015, 2017), "C2d": (2069, 2070)}  # Design 2.3: each case's incidents.

# SELECT only: the epoch's in-scope eval_memory documents with an active chunk, and the product's eligibility test.
STORE_MEMORY = r"""
import json, sys
from types import SimpleNamespace
from sqlalchemy import select
from app import db
from app.config import get_settings
from app.eval_corpus import document_ids, eligible_document, epoch_state, lock_corpus
from app.models import RagChunk, RagDocument
db.init_db(get_settings().sqlalchemy_url())
with db.session() as s:
    lock_corpus(s)
    epoch = epoch_state(s)
    if epoch.get("id") != sys.argv[1] or epoch.get("started_at") != sys.argv[2]:
        raise RuntimeError("C4 corpus epoch differs")
    active = select(RagChunk.id).where(RagChunk.document_id == RagDocument.id, RagChunk.retired_at.is_(None)).exists()
    query = (select(RagDocument).where(RagDocument.id.in_(document_ids(s, epoch)), RagDocument.kind == "eval_memory",
                                       active).order_by(RagDocument.doc_key))
    rows = []
    for doc in s.scalars(query):
        view = SimpleNamespace(key=doc.doc_key, kind=doc.kind, source=doc.source, incident_id=doc.incident_id,
                               meta=doc.meta or {})
        rows.append({"doc_key": doc.doc_key, "source": doc.source, "incident_id": doc.incident_id,
                     "eligible": eligible_document(s, view, epoch)})
    print(json.dumps(rows))
"""

# SELECT only: each case incident's stored signature against the frozen memory, with the product's own ranking.
DRY_PROBE = r"""
import json, sys
from datetime import datetime, timezone
from sqlalchemy import select
from app import db
from app.config import get_settings
from app.eval_corpus import corpus_pin, document_ids, epoch_state, lock_corpus, manifest_matches
from app.models import Incident, RoutingDecision
from app.resolution_memory import (PAST_ANALYSIS, PRECEDENT_SOURCES, analysis_signature, best_memory,
                                   memory_candidates, signature_from_evidence, similarity)
db.init_db(get_settings().sqlalchemy_url())
cases = json.loads(sys.argv[1])
with db.session() as s:
    lock_corpus(s)
    epoch = epoch_state(s)
    if not manifest_matches(s, epoch):
        raise RuntimeError("frozen manifest does not match")
    ids = document_ids(s, epoch, memory_only=True, validated=True)
    docs = memory_candidates(s, ("eval_memory",), PRECEDENT_SOURCES, document_ids=ids)
    now = datetime.now(timezone.utc)
    results = {}
    for scenario, iid in cases.items():
        inc = s.get(Incident, iid)
        if inc is None:
            results[scenario] = {"incident_id": iid, "found": False}
            continue
        handoff = inc.handoff or {}
        current = handoff.get("signature")
        if not isinstance(current, list):
            current = signature_from_evidence(s, inc)
        current_v2 = handoff.get("signature_v2")
        if not isinstance(current_v2, list):
            decision = s.scalars(select(RoutingDecision).where(RoutingDecision.incident_id == iid)
                                 .order_by(RoutingDecision.id.desc())).first()
            current_v2 = analysis_signature(current, decision.features if decision else None)

        def view(d):
            if d is None:
                return None
            score = (similarity(current_v2 or current, d.get("analysis_signature") or [])
                     if d["source"] == PAST_ANALYSIS else similarity(current, d.get("signature") or []))
            return {"doc": d["doc"], "source": d["source"], "incident_id": d["incident_id"],
                    "similarity": round(score, 2)}

        results[scenario] = {
            "incident_id": iid, "found": True, "signature": current, "signature_v2": current_v2,
            "best": view(best_memory(docs, current, current_v2=current_v2, created_at=now)),
            "best_verified": view(best_memory(docs, current, current_v2=current_v2, created_at=now,
                                              sources=("verified-resolution",)))}
    print(json.dumps({"pin": corpus_pin(epoch), "candidates": len(docs), "results": results}))
"""


def case_seed(seed, scenario):
    """The seed the series gives this case (seed + the case's index in its phase), so both arms share it."""
    for cases in CASES.values():
        if scenario in cases:
            return seed + cases.index(scenario)
    raise ValueError(f"unknown C4 scenario {scenario}")


def _slot(seed, base):
    return {"slot_id": base["slot_id"], "phase": "B2", "scenario": base["scenario"], "order": None, "pair": None,
            "seed": case_seed(seed, base["scenario"]), "rag": base["rag"], "repetition": base["repetition"],
            "pilot": base["pilot"]}


def pilot_slot(seed):
    return _slot(seed, PILOT)


def run_slots(seed):
    """The ten C4 slots in run order. `order` is None: C4 slots are not B2 off/on pairs (no between-slot wait)."""
    seen = Counter()
    plan = []
    for scenario, rag in RUN_PLAN:
        seen[scenario, rag] += 1
        repetition = seen[scenario, rag]
        plan.append(_slot(seed, {"slot_id": f"C4-{scenario}-{rag}-{repetition}", "scenario": scenario, "rag": rag,
                                 "repetition": repetition, "pilot": False}))
    return plan


def expected_memory(incidents=INCIDENTS):
    """{(incident_id, source)} of the expected documents: 17 for INCIDENTS (a continuation adds its carried runs)."""
    return {(iid, source) for iid in incidents for source in MEMORY_SOURCES
            if source == ANALYSIS or iid not in NO_RESOLUTION}


def memory_problem(rows, *, eligible=False, incidents=INCIDENTS):
    """The first difference between memory rows ({doc_key, source, incident_id[, eligible]}) and the C4 set, or None.

    Every document is a past analysis (analysis-<incident>.md) or a verified resolution (evaluation-resolution-*.md)
    of one of INCIDENTS; each incident has exactly one analysis, and exactly one verified resolution except 2056."""
    found = Counter()
    for row in rows:
        key, source, iid = row.get("doc_key"), row.get("source"), row.get("incident_id")
        if source not in MEMORY_SOURCES:
            return f"{key}: unexpected source {source}"
        if type(iid) is not int or iid not in incidents:
            return f"{key}: unexpected incident {iid}"
        if source == ANALYSIS and key != f"analysis-{iid}.md":
            return f"{key}: unexpected past-analysis key"
        if source == RESOLUTION and not (isinstance(key, str) and key.startswith("evaluation-resolution-")
                                         and key.endswith(".md")):
            return f"{key}: unexpected verified-resolution key"
        if eligible and row.get("eligible") is not True:
            return f"{key}: not eligible for the epoch"
        found[iid, source] += 1
    expected = expected_memory(incidents)
    for item in sorted(expected | set(found)):
        if found[item] != (1 if item in expected else 0):
            iid, source = item
            return f"incident {iid}: {found[item]} {source} documents"
    return None


def _projection(rows):
    return sorted((row["doc_key"], row["source"], row["incident_id"]) for row in rows)


is_c4_directory = series.c4_directory


def continuation_record(directory, seed, epoch_id=CONTINUATION_EPOCH_ID):
    """Closing-80: what a C4 series carries from the earlier, stopped C4 series in `directory`. Fail closed.

    A malformed or unreadable earlier series is refused like an unfit one (ValueError). `epoch_id` is the
    continuation's own corpus epoch: one of CONTINUATION_EPOCH_IDS (closing-82)."""
    if not isinstance(epoch_id, str) or epoch_id not in CONTINUATION_EPOCH_IDS:
        raise ValueError("the continuation epoch is not one of the accepted ids")
    try:
        return _continuation_record(directory, seed, epoch_id)
    except (KeyError, TypeError, AttributeError, OSError) as exc:
        raise ValueError(f"the earlier C4 series cannot be read ({type(exc).__name__})") from exc


def _continuation_record(directory, seed, epoch_id):
    """What `continuation_record` returns.

    The earlier series is a C4 series stopped by a safety stop after its pilot, with a verified baseline, every
    attempt indexed and no pending invalidation. Its carried runs are its valid, current, non-pilot rows: each has its
    recorded clock audit, a settled receipt with a product incident, and recovered (a run that ended at the cap is not
    carried, because it left no verified resolution). They must be the first slots of the run order, one row each,
    with this series' seed."""
    source = Path(directory).resolve()
    checkpoint = source / "series.json"
    if not checkpoint.is_file():
        raise ValueError("no earlier C4 series.json")
    state = read(checkpoint)
    entry = (state.get("columns") or {}).get(COLUMN) or {}
    attempts = state.get("attempts") or []
    restoration = state.get("settings_restore") or {}
    if (state.get("active_column") != COLUMN or set(state.get("columns") or {}) != {COLUMN}
            or any(row.get("column") != COLUMN for row in attempts) or "continuation" in entry):
        raise ValueError("the earlier directory is not a first C4 series")
    if (state.get("status") != "safety_stop" or state.get("blocked") != SAFETY_STOP
            or entry.get("completed") != list(STEPS[:-1])):
        raise ValueError("the earlier C4 series is not stopped by a safety stop after its pilot")
    if (restoration.get("status") != "verified"
            or (restoration.get("verification") or {}).get("profile") != "baseline"):
        raise ValueError("the earlier C4 series has no verified baseline")
    if (state.get("awaiting_receipt_sha256") or state.get("cap_invalidation")
            or any(row.get("status") == "invalidation_pending" for row in attempts)
            or {path.name for path in source.glob("C4-*-attempt-*")} != {row["directory"] for row in attempts}):
        raise ValueError("the earlier C4 series has an unindexed or pending attempt")
    stopped = attempts[-1] if attempts else {}
    if stopped.get("invalid_reason") == SAFETY_STOP and (
            stopped.get("valid") is not False
            or file_hash(source / stopped["directory"] / "liveprobe.json") != stopped.get("stopped_receipt_sha256")):
        raise ValueError("the earlier stopped attempt receipt differs")
    pilot = entry.get("pilot") or {}
    accepted = (entry.get("pilot_acceptance") or {}).get("directory") == pilot.get("directory")
    if (not pilot.get("directory") or (pilot.get("gate") or {}).get("unmet") and not accepted
            or file_hash(source / pilot["directory"] / "liveprobe.json") != pilot.get("receipt_sha256")):
        raise ValueError("the earlier C4 pilot is not passed or accepted")
    if not isinstance(entry.get("epoch"), str) or not isinstance(entry.get("manifest_hash"), str):
        raise ValueError("the earlier C4 series has no frozen corpus")
    rows = [row for row in current_rows(attempts) if row.get("valid") is True and not row.get("pilot")]
    plan = run_slots(seed)
    if not 0 < len(rows) < len(plan):
        raise ValueError("the earlier C4 series has no run to carry or no slot left")
    carried = []
    for row, slot in zip(rows, plan):
        if any(row.get(key) != slot[key] for key in ("slot_id", "scenario", "rag", "seed", "repetition")):
            raise ValueError(f"carried run {row.get('directory')} is not slot {slot['slot_id']} of the run order")
        if row.get("measured_failure") or row.get("invalid_reason"):
            raise ValueError(f"carried run {row['directory']} did not recover")
        target = source / row["directory"] / "liveprobe.json"
        try:
            b2_audit_hashes(source, row)
        except (KeyError, ValueError) as exc:
            raise ValueError(f"carried run {row['directory']} has no matching clock audit") from exc
        receipt = read(target)
        incident = receipt.get("incident_id", (receipt.get("engine") or {}).get("incident_id"))
        if (receipt.get("settled") is not True or type(incident) is not int or incident in INCIDENTS
                or not isinstance(receipt.get("run_id"), str) or not receipt["run_id"]):
            raise ValueError(f"carried run {row['directory']} has no settled product incident")
        carried.append({"slot_id": row["slot_id"], "directory": row["directory"], "scenario": row["scenario"],
                        "rag": row["rag"], "repetition": row["repetition"], "incident_id": incident,
                        "run_id": receipt["run_id"], "receipt_sha256": file_hash(target),
                        "clock_audit_sha256": row["clock_audit_sha256"]})
    if len({item["incident_id"] for item in carried}) != len(carried):
        raise ValueError("carried runs share an incident")
    remaining = plan[len(carried):]
    probe, families = {}, {}
    for scenario in dict.fromkeys(slot["scenario"] for slot in remaining if slot["rag"] == "on"):
        own = [item["incident_id"] for item in carried if item["scenario"] == scenario]
        probe[scenario] = max(own) if own else PROBE_INCIDENTS[scenario]
        families[scenario] = sorted({*CASE_MEMORY[scenario], *own})
    return {"from": str(source), "series_sha256": file_hash(checkpoint), "build": entry.get("build"),
            "epoch_id": epoch_id, "carried": carried,
            # The corpus the carried runs saw (the first series' own epoch and frozen manifest).
            "carried_epoch": {"epoch_id": entry["epoch"], "manifest_hash": entry["manifest_hash"]},
            "incidents": sorted({*INCIDENTS, *(item["incident_id"] for item in carried)}),
            "probe_incidents": probe, "families": families,
            "pilot": {"directory": pilot["directory"], "receipt_sha256": pilot["receipt_sha256"],
                      "unmet": list((pilot.get("gate") or {}).get("unmet") or ()), "accepted": accepted},
            "plan": [slot["slot_id"] for slot in remaining]}


def continuation_problem(record):
    """Why the earlier series no longer matches the pinned continuation record, or None."""
    source = Path(record["from"])
    checkpoint = source / "series.json"
    if not checkpoint.is_file() or file_hash(checkpoint) != record["series_sha256"]:
        return "the earlier series.json changed"
    for item in record["carried"]:
        target = source / item["directory"] / "liveprobe.json"
        if not target.is_file() or file_hash(target) != item["receipt_sha256"]:
            return f"carried receipt {item['directory']} changed"
    pilot = source / record["pilot"]["directory"] / "liveprobe.json"
    if not pilot.is_file() or file_hash(pilot) != record["pilot"]["receipt_sha256"]:
        return "the earlier pilot receipt changed"
    # series.json is pinned above, so its rows still name the clock audits the record accepted.
    rows = {row["directory"]: row for row in read(checkpoint)["attempts"]}
    for item in record["carried"]:
        try:
            b2_audit_hashes(source, rows[item["directory"]])
        except (KeyError, ValueError, OSError):
            return f"the clock audit of carried run {item['directory']} changed"
    return None


def _attempts_used(rows):
    return sum(row.get("invalid_reason") != "clock_audit_invalid" for row in rows)


def _pilot_decision(out, spec, reason, *, gate_only):
    """Validate a planner pilot decision against the blocked C4 checkpoint; return (checkpoint, state, entry, rows)."""
    series.require_host_fence()
    reason = " ".join(str(reason or "").split())
    if not 10 <= len(reason) <= 500:
        raise ValueError("pilot decision reason must be 10-500 characters")
    checkpoint = Path(out) / "series.json"
    state = read(checkpoint)
    if digest(spec) != state["spec_hash"]:
        raise ValueError("phase specification changed")
    entry = state.get("columns", {}).get(COLUMN) or {}
    blocked = str(state.get("blocked") or "")
    gated = blocked.startswith(PILOT_GATE)
    if (state.get("active_column") != COLUMN or state.get("status") != "error" or entry.get("blocked") != blocked
            or not (gated or blocked == PILOT_LIMIT and not gate_only) or "pilot" in entry.get("completed", ())):
        raise ValueError("a pilot decision requires the C4 series blocked by the pilot "
                         + ("gate" if gate_only else "attempt budget or gate"))
    if (state.get("awaiting_clock_audit") or state.get("awaiting_receipt_sha256") or state.get("cap_invalidation")
            or any(row.get("status") == "invalidation_pending" for row in state["attempts"])):
        raise ValueError("a pilot decision requires every pilot attempt indexed")
    restoration = state.get("settings_restore") or {}
    if restoration.get("status") != "verified" or restoration.get("verification", {}).get("profile") != "baseline":
        raise ValueError("a pilot decision requires a verified baseline")
    rows = [row for row in current_rows(state["attempts"]) if row["slot_id"] == PILOT["slot_id"]]
    if not rows or not (Path(out) / rows[-1]["directory"] / "liveprobe.json").is_file():
        raise ValueError("a pilot decision requires an indexed pilot receipt")
    if gated and (entry.get("pilot") or {}).get("directory") != rows[-1]["directory"]:
        raise ValueError("the gated pilot differs from the latest pilot attempt")
    return checkpoint, state, entry, rows, reason


def _release(checkpoint, state, entry):
    """Clear the pilot block; retryable_error makes the next --c4 re-apply the evaluation profile first."""
    for key in ("blocked", "error"):
        state.pop(key, None)
    del entry["blocked"]
    state["status"] = "retryable_error"
    publish_json(checkpoint, state)


def pilot_rerun(out, spec, reason, *, clock=time.time, user=None):
    """Record the planner's decision to run the C4 pilot again (after its budget block or its gate block).

    The current pilot rows are retired (EPOCH_KEY, as a B2 epoch retires rows): they stay indexed and audited, attempt
    numbers stay monotonic, and the new pilot has the budget of one attempt again. Fail closed otherwise."""
    checkpoint, state, entry, rows, reason = _pilot_decision(out, spec, reason, gate_only=False)
    number = sum(row.get("rule") == PILOT_RULE for row in state.get("audit", ())) + 1
    epoch = f"{PILOT_RULE}-{number}"
    for row in rows:
        row[EPOCH_KEY] = epoch
    if "pilot" in entry:
        entry.setdefault("pilot_history", []).append(entry.pop("pilot"))
    record = {"kind": "c4_pilot_rerun", "at": clock(), "by": user or getpass.getuser(), "slot_id": PILOT["slot_id"],
              "stopped_attempt": rows[-1]["directory"], "retired": [row["directory"] for row in rows],
              "epoch": epoch, "reason": reason, "rule": PILOT_RULE, "blocked": state["blocked"]}
    state.setdefault("audit", []).append(record)
    _release(checkpoint, state, entry)
    return record


def accept_pilot(out, spec, reason, *, clock=time.time, user=None):
    """Record the planner's decision that the gated pilot is acceptable although a gate condition is unmet."""
    checkpoint, state, entry, rows, reason = _pilot_decision(out, spec, reason, gate_only=True)
    pilot = entry["pilot"]
    record = {"kind": "c4_pilot_accepted", "at": clock(), "by": user or getpass.getuser(),
              "slot_id": PILOT["slot_id"], "stopped_attempt": pilot["directory"],
              "unmet": pilot["gate"]["unmet"], "reason": reason, "rule": ACCEPT_RULE}
    entry["pilot_acceptance"] = {key: record[key] for key in ("at", "by", "unmet", "reason", "rule")}
    entry["pilot_acceptance"]["directory"] = pilot["directory"]
    state.setdefault("audit", []).append(record)
    _release(checkpoint, state, entry)
    return record


def pilot_gate(row, receipt, metrics):
    """The section 7 pilot conditions, by name, and the unmet ones in GATE_CONDITIONS order."""
    # A pilot that ended unrecovered at the cap is not a normal end (review nit): the planner decides by --c4-accept-pilot.
    conditions = {"settled": (receipt.get("settled") is True and row.get("valid") is True
                              and not row.get("measured_failure")),
                  "rag_validation": (receipt.get("rag_validation") or {}).get("valid") is True,
                  "verified_precedent": metrics["retrieval"]["verified_precedent"] is True}
    return {"conditions": conditions, "unmet": [name for name in GATE_CONDITIONS if not conditions[name]]}


class C4Series(Series):
    """The C4 driver. C1-C3 behaviour stays in Series; every override delegates to it for any other column.

    `column` names the driver's own column: C4 here; the workflow-selection driver (evaluation.compound.wfsel,
    2026-12-16) reuses these hooks for its column WF. Its attempt directories are `<column>-*-attempt-*`."""

    column = COLUMN

    # Hooks into Series for C4 attempts.

    def _column_mode(self, column):
        return column == self.column or super()._column_mode(column)

    def _audited_slot(self, slot):
        return slot.get("column") == self.column or super()._audited_slot(slot)

    def _verify_f7_checkpoint(self, column):
        if column == self.column:
            return {}  # Design H10: F7 does not apply to C4.
        return super()._verify_f7_checkpoint(column)

    def _check_on_cap(self, slot, cap):
        if slot.get("column") == self.column:
            return  # Design H7: every C4 run has the same B2_RUN_CAP_SECONDS (Series._run_slot sets it for phase B2).
        super()._check_on_cap(slot, cap)

    def _measured_failure_allowed(self, slot, row):
        """Series' plain-cap conditions for an audited C4 run, without the separate owner flag (design 4.2)."""
        if slot.get("column") != self.column:
            return super()._measured_failure_allowed(slot, row)
        pin = row.get("corpus_pin") or {}
        return bool(slot["phase"] == "B2" and row.get("settled") is True and not row.get("cleanup_error")
                    and row.get("outcome") == UNRECOVERED_WITHIN_CAP
                    and row.get("invalid_reason") in (None, UNRECOVERED_WITHIN_CAP)
                    and row.get("activity_verification") != "pending"
                    and not series.verified(row.get("liveprobe_grade") or {})
                    and (row.get("rag_validation") or {}).get("valid") is True
                    and pin.get("epoch_id") == self.state["epoch"]
                    and pin.get("manifest_hash") == self.state["manifest_hash"])

    def _record_activity_rule(self, slot, name):
        """Persist before dispatch that this C4 attempt runs under the four rules; enforce the pilot budget."""
        if slot.get("column") != self.column:
            return super()._record_activity_rule(slot, name)
        entry = self.state["columns"][self.column]
        if slot["slot_id"] == PILOT["slot_id"]:
            rows = [row for row in current_rows(self.state["attempts"]) if row["slot_id"] == slot["slot_id"]]
            if _attempts_used(rows) >= PILOT_ATTEMPTS:
                self._block(PILOT_LIMIT)
        for key, record in (("activity_rule", {"rule": ACTIVITY_RULE, "attempts": []}),
                            ("transport_rule", {"rule": RIDE_OUT_RULE, "attempts": []}),
                            ("read_effect_rule", read_effect_rule_record()),
                            ("grader_ride_out_rule", c3_retry.ride_out_record())):
            attempts = entry.setdefault(key, record)["attempts"]
            if name not in attempts:
                attempts.append(name)
        self.save()

    @contextmanager
    def _transport(self, slot, path):
        if slot.get("column") != self.column:
            with super()._transport(slot, path) as product:
                yield product
            return
        with ride_out_transport(self.out / OUTAGE_DIR / f"{path.name}.json", path.name,
                                clock=self.clock, sleep=self.sleep) as ride_out:
            yield ride_out.product(self.product)

    def _run_attempt(self, definition, slot, path):
        """Series' attempt (with its own C4 transport ride-out) inside the activity, read-effect and grader rules.

        Series._run_attempt installs no hints for C4 (no hint_rule) and no closing-72 wrapper (no terminal_rule)."""
        if slot.get("column") != self.column:
            return super()._run_attempt(definition, slot, path)
        sidecar = self.out / c3_retry.RIDE_OUT_DIR / f"{path.name}.json"
        with owner_aware_rollbacks(self.column, active=True), read_effects(self.column, active=True), \
                c3_retry.grader_ride_out(self.column, sidecar, active=True):
            return super()._run_attempt(definition, slot, path)

    def _write_command(self, command, *args):
        """mark-run (invalid or rehearsal) rides out a short transport or DB-connect loss, as for C2 and C3."""
        if command != "mark-run" or self.state.get("active_column") != self.column:
            return super()._write_command(command, *args)
        try:
            ride_out = RideOut(None, command, clock=self.clock, sleep=self.sleep, deadline=None)
            try:
                return ride_out.call(f"series cli {command}", self.product.cli, command, *args)
            finally:
                if ride_out.outages:
                    self.state["columns"][self.column].setdefault("transport_outages", []).extend(ride_out.outages)
                    self.save()
        except REMOTE_ERRORS as exc:
            self._block(f"{command} write outcome unverified: {clean_text(str(exc))}")

    def _stopped_location(self, column, entry, attempts):
        """Where a safety-stopped C4 series stands: an audit pause, a stopped attempt, or between attempts."""
        if column != self.column:
            return super()._stopped_location(column, entry, attempts)
        state = self.state
        if any(row.get("column") != self.column for row in attempts):
            raise ValueError(f"{self.column} series has a non-{self.column} attempt")
        indexed = {row["directory"] for row in attempts}
        present = {path.name for path in self.out.glob(f"{self.column}-*-attempt-*")}
        paused = state.get("awaiting_clock_audit")
        if paused and paused not in indexed:
            target = self.out / paused / "liveprobe.json"
            pinned = state.get("awaiting_receipt_sha256")
            row = read(target) if target.is_file() else {}
            if (present != indexed | {paused} or (pinned is not None and file_hash(target) != pinned)
                    or (target.parent / "ready.json").exists() or row.get("settled") is not True
                    or row.get("cleanup_error") or row.get("marks", {}).get("cleaned") != state["cleaned_at"]):
                raise ValueError(f"{self.column} audit pause receipt differs")
            return paused
        if present != indexed or state.get("awaiting_receipt_sha256"):
            raise ValueError(f"{self.column} stopped attempt history differs")
        for row in attempts:
            if "clock_audit_sha256" in row:
                b2_audit_hashes(self.out, row)
        stopped = attempts[-1] if attempts else {}
        if stopped.get("invalid_reason") == SAFETY_STOP:
            target = self.out / stopped["directory"] / "liveprobe.json"
            if stopped.get("valid") is not False or file_hash(target) != stopped.get("stopped_receipt_sha256"):
                raise ValueError("stopped attempt receipt differs")
            return stopped["directory"]
        return "after " + stopped["directory"] if stopped else f"before the first {self.column} attempt"

    def clear_safety_stop(self, *, prepare_b2_build=False):
        if prepare_b2_build and self.state.get("active_column") == self.column:
            raise ValueError(f"{self.column} has no B2 build change")
        super().clear_safety_stop(prepare_b2_build=prepare_b2_build)

    # The driver.

    def _plan_slot(self, base, entry):
        return {**base, "column": self.column, "build": entry["build"],
                "revision": case_revision(self.registry[base["scenario"]])}

    def execute_c4(self):
        self._resume_terminal()
        state = self.state
        if state["completed"] or state.get("active_column") not in (None, COLUMN) or set(
                state.get("columns", {})) - {COLUMN} or any(row.get("column") != COLUMN for row in state["attempts"]):
            raise ValueError("C4 runs only in a fresh series directory after --phase 0 --preflight-only")
        if not self.freeze_file.is_file():
            raise ValueError("C4 needs the preflight freeze")
        entry = state.get("columns", {}).get(COLUMN)
        if entry is not None and entry["completed"] == list(STEPS):
            return None
        with self._active_execution():
            self._archive_spec()
            if entry is None:
                frozen = self._c4_proofs()
                entry = {"completed": ["proofs"], "build": frozen["inputs"]["images"],
                         "freeze_hash": digest(frozen["inputs"]), "plan": [s["slot_id"] for s in run_slots(0)]}
                if self.spec.get(CONTINUATION):
                    try:
                        record = continuation_record(self.spec[CONTINUATION], self.spec.get("seed", 0),
                                                     self.spec.get(CONTINUATION_EPOCH, CONTINUATION_EPOCH_ID))
                    except ValueError as exc:
                        self._block(f"C4 continuation refused: {clean_text(str(exc))}")
                    entry["plan"] = record.pop("plan")
                    entry["continuation"] = record
                state.update(columns={COLUMN: entry}, active_column=COLUMN)
                self.save()
            continuation = entry.get("continuation")
            if (bool(self.spec.get(CONTINUATION)) != bool(continuation)
                    or CONTINUATION_EPOCH in self.spec and not continuation  # The epoch key belongs to a continuation.
                    or (continuation or {}).get("epoch_id", CONTINUATION_EPOCH_ID)
                    != self.spec.get(CONTINUATION_EPOCH, CONTINUATION_EPOCH_ID)):
                self._block("C4 continuation differs from the specification")
            if continuation and (problem := continuation_problem(continuation)):
                self._block(f"C4 continuation source changed: {problem}")
            done = entry["completed"]
            for step in STEPS[len(done):]:
                self._check_safety_stop()
                frozen = self._guard()
                if digest(frozen["inputs"]) != entry["freeze_hash"]:
                    self._block("C4 freeze changed")
                if step == "epoch":
                    self._c4_epoch(entry)
                elif step == "freeze":
                    self._c4_freeze(frozen, entry)
                elif step == "probe":
                    self._c4_probe(entry)
                elif step == "pilot":
                    # Closing-80: a continuation runs no second pilot; the earlier pilot is pinned in its record.
                    if continuation is None and self._c4_pilot(entry) == "pending_audit":
                        return "pending_audit"
                else:
                    seed = self.spec.get("seed", 0)
                    for slot in self._own_slots(seed, entry):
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

    @staticmethod
    def _own_slots(seed, entry):
        """The slots this series runs: all ten, or the ones a continuation did not carry."""
        carried = {item["slot_id"] for item in (entry.get("continuation") or {}).get("carried", ())}
        return [slot for slot in run_slots(seed) if slot["slot_id"] not in carried]

    def _c4_proofs(self):
        """The ops smoke proofs bound to the preflight freeze, as Series._smoke_proofs checks them.

        Unlike a first column, the Phase 0 preflight does not run again here: the planner's --preflight-only in this
        directory already ran it (including the d-case remedy preflight and fixture preparation that C2d needs)."""
        frozen = self._guard()
        proofs = read(self.spec["smoke_proofs"])
        try:
            cleaned_at = validate_smoke_proofs(proofs, frozen["inputs"], self.clock())
        except ValueError as exc:
            self._block(str(exc))
        self.state["cleaned_at"] = max(self.state["cleaned_at"] or 0, cleaned_at)
        write_json(self.out / "phase-zero-proofs.json", proofs)
        self.save()
        return frozen

    def _c4_epoch(self, entry):
        epoch_id = (entry.get("continuation") or {}).get("epoch_id", EPOCH_ID)
        epoch = self._write_command("corpus-epoch", "start", "--id", epoch_id, "--since", SINCE)
        if epoch.get("id") != epoch_id or epoch.get("started_at") != SINCE or epoch.get("manifest") is not None:
            self._block("unexpected C4 evaluation epoch")
        self.state["epoch"] = entry["epoch"] = epoch_id

    def _c4_freeze(self, frozen, entry):
        epoch_id = entry["epoch"]
        incidents = tuple((entry.get("continuation") or {}).get("incidents", INCIDENTS))
        status = read_remote(self.product.cli, "corpus-epoch", "status")
        if status.get("epoch_id") != epoch_id or status.get("started_at") != SINCE:
            self._block("C4 epoch changed before freeze")
        store = read_remote(self.product.probe, STORE_MEMORY, epoch_id, SINCE)
        if problem := memory_problem(store, eligible=True, incidents=incidents):
            self._block(f"C4 memory differs from the expected set: {problem}")
        valid = [{"product": {"has_analysis": True}, "resolution": {"verified": iid not in NO_RESOLUTION}}
                 for iid in incidents]
        args = self._check_corpus(frozen, valid, "C4 corpus content check failed")
        manifest = self._write_command("corpus-epoch", "freeze", *args)
        if manifest.get("epoch_id") != epoch_id or manifest.get("started_at") != SINCE:
            self._block("frozen corpus epoch differs")
        general = [row for row in manifest["documents"] if row["kind"] != "eval_memory"]
        if general != frozen["inputs"]["general_documents"]:
            self._block("general corpus differs from Phase 0")
        status = read_remote(self.product.cli, "corpus-epoch", "status")
        if status.get("matches") is not True or status.get("manifest_hash") != digest(manifest):
            self._block("product corpus pin does not match the archived manifest")
        documents = read_remote(self.product.probe, CORPUS_DOCUMENTS)
        keys = {row["doc_key"] for row in manifest["documents"] if row["kind"] == "eval_memory"}
        memory = [doc for doc in documents if doc["doc_key"] in keys]
        if (len(memory) != len(keys) or memory_problem(memory, incidents=incidents) is not None
                or _projection(memory) != _projection(store)):
            self._block("frozen C4 memory differs from the checked store")
        publish_json(self.out / MEMORY_CHECK, {"epoch_id": epoch_id, "since": SINCE, "incidents": list(incidents),
                                               "without_resolution": list(NO_RESOLUTION), "store": store})
        publish_json(self.out / f"corpus-manifest-{COLUMN}.json", manifest)
        publish_json(self.out / f"corpus-documents-{COLUMN}.json", documents)
        self.state["manifest_hash"] = entry["manifest_hash"] = status["manifest_hash"]

    def _c4_probe(self, entry):
        continuation = entry.get("continuation") or {}
        incidents = continuation.get("probe_incidents", PROBE_INCIDENTS)
        # Closing-80: the best precedent must be the case's own. A carried incident is itself in the corpus, so for it
        # this is a presence check: the case's verified resolution is in the frozen memory and ranks best for the
        # signature that run observed. It does not predict the next run's signature; the planner checks the retrieval
        # of every RAG-on run.
        families = continuation.get("families")
        result = read_remote(self.product.probe, DRY_PROBE, json.dumps(incidents))
        pin = result.get("pin") or {}
        manifest = read(self.out / f"corpus-manifest-{COLUMN}.json")
        keys = {row["doc_key"] for row in manifest["documents"] if row["kind"] == "eval_memory"}
        missing = []
        for scenario, iid in incidents.items():
            found = (result.get("results") or {}).get(scenario) or {}
            best = found.get("best") or {}
            similarity = best.get("similarity")
            if (found.get("incident_id") != iid or best.get("source") != RESOLUTION or best.get("doc") not in keys
                    or type(similarity) not in (int, float) or not similarity >= MATCH
                    or families is not None and best.get("incident_id") not in families[scenario]):
                missing.append(scenario)
        publish_json(self.out / DRY_PROBE_FILE, {**result, "required": {
            "source": RESOLUTION, "similarity": MATCH, "incidents": incidents,
            **({"precedent_incidents": families} if families is not None else {})},
                                                 "missing": missing, "checked_at": self.clock()})
        if pin.get("epoch_id") != entry["epoch"] or pin.get("manifest_hash") != self.state["manifest_hash"]:
            self._block("C4 dry probe ran against another corpus pin")
        if missing:
            self._block(f"C4 dry probe found no verified precedent for {', '.join(missing)}")
        entry["dry_probe_sha256"] = file_hash(self.out / DRY_PROBE_FILE)

    def _c4_pilot(self, entry):
        slot = self._plan_slot(pilot_slot(self.spec.get("seed", 0)), entry)
        if self._run_slot(slot) == "pending_audit":
            return "pending_audit"
        row = next(row for row in current_rows(self.state["attempts"])
                   if row["slot_id"] == slot["slot_id"] and row["valid"])
        target = self.out / row["directory"] / "liveprobe.json"
        pilot = entry.get("pilot") or {}
        if pilot.get("directory") != row["directory"]:
            receipt = read(target)
            run_id = receipt.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                self._block("C4 pilot has no product run to flag")
            reply = self._write_command("mark-run", "--run-id", run_id, "--flag", "rehearsal")
            if reply.get("run_id") != run_id or reply.get("rehearsal") is not True:
                self._block("C4 pilot rehearsal flag not confirmed")
            documents = read(self.out / f"corpus-documents-{COLUMN}.json")
            prices = self.out / "prices.json"
            metrics = attempt_metrics(row, receipt, {doc["doc_key"]: doc["source"] for doc in documents},
                                      read(prices) if prices.is_file() else None)
            pilot = entry["pilot"] = {"directory": row["directory"], "run_id": run_id, "rehearsal": True,
                                      "flagged_at": self.clock(), "receipt_sha256": file_hash(target),
                                      "result": metrics, "gate": pilot_gate(row, receipt, metrics)}
            self.save()
        elif file_hash(target) != pilot["receipt_sha256"]:
            self._block("C4 pilot receipt changed after its gate")
        unmet = pilot["gate"]["unmet"]
        accepted = (entry.get("pilot_acceptance") or {}).get("directory") == row["directory"]
        if unmet and not accepted:
            self._block(f"{PILOT_GATE}{row['directory']}: {'; '.join(GATE_CONDITIONS[name] for name in unmet)}. "
                        "The planner decides: --c4-pilot-rerun or --c4-accept-pilot")

    def _c4_complete(self, seed):
        attempts = self.state["attempts"]
        indexed = {row["directory"] for row in attempts}
        if {path.name for path in self.out.glob(f"{self.column}-*-attempt-*")} != indexed:
            self._block(f"unindexed or missing {self.column} attempt at completion")
        rows = current_rows(attempts)
        for slot in self._own_slots(seed, self.state["columns"][self.column]):
            if not any(row["slot_id"] == slot["slot_id"] and row["valid"] for row in rows):
                self._block(f"{self.column} slot {slot['slot_id']} has no result")


# ---------------------------------------------------------------- the result summary

def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _instant(value):
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return value if _number(value) else None


def _minutes(start, end):
    start, end = _instant(start), _instant(end)
    return round((end - start) / 60, 2) if start is not None and end is not None else None


def _docs(paths, point, key):
    entry = paths.get(point) if isinstance(paths, dict) else None
    values = entry.get(key) if isinstance(entry, dict) else None
    return [doc for doc in values if isinstance(doc, str)] if isinstance(values, list) else []


def retrieval(receipt, source_of):
    """Retrieval accounting of one receipt: the precedent docs retrieved and cited, with their frozen sources."""
    paths = receipt.get("rag_retrieval")
    engine = receipt.get("engine") or {}
    search = receipt.get("memory_search_count", engine.get("memory_search_count"))
    if not isinstance(paths, dict):
        return {"accounting": None, "precedent_reused": None, "precedent_docs": [], "cited_precedent_docs": [],
                "cited_docs": [], "verified_precedent": None, "memory_search_count": search,
                "engine_rag": engine.get("rag")}
    points = ("precedent_reuse", "inherited_precedent")
    precedent = sorted({doc for point in points for doc in _docs(paths, point, "retrieved_doc_ids")})
    cited_precedent = sorted({doc for point in points for doc in _docs(paths, point, "cited_doc_ids")})
    cited = sorted({doc for point in paths for doc in _docs(paths, point, "cited_doc_ids")})
    verified = (any(source_of.get(doc) == RESOLUTION for doc in precedent)
                and any(source_of.get(doc) == RESOLUTION for doc in cited_precedent))
    return {"accounting": paths, "precedent_reused": bool(precedent), "precedent_docs": precedent,
            "precedent_sources": {doc: source_of.get(doc) for doc in precedent},
            "cited_precedent_docs": cited_precedent, "cited_docs": cited, "verified_precedent": verified,
            "memory_search_count": search, "engine_rag": engine.get("rag")}


def attempt_metrics(row, receipt, source_of, prices=None):
    """One indexed C4 attempt: its slot, validity and the section 4.4 measures. Missing fields are None.

    Times and cost follow the fair-rerun extractor (extract._durations and extract.costs), so C4 numbers compare with
    the fair-rerun report: T_verified is the last LiveProbe grader window's observed_at minus injection for a verified,
    not capped grade (marks.verified_at only as a fallback for a recovered run whose grade lacks windows); T_fix is
    the verified grade's completed_at; the cost is the price-table `known_usd` with the unpriced calls counted."""
    from .extract import costs

    marks = receipt.get("marks") or {}
    injection = marks.get("injection")
    grade = receipt.get("liveprobe_grade") or {}
    engine = receipt.get("engine") or {}
    product = receipt.get("product") or {}
    calls = engine.get("model_calls")
    rounds = receipt.get("rounds")
    measured_failure = row.get("measured_failure") is True
    recovered = row.get("valid") is True and not measured_failure
    graded = series.verified(grade) and UNRECOVERED_WITHIN_CAP not in (row.get("outcome"), receipt.get("outcome"))
    t_verified, source = None, None
    windows = grade.get("windows") or []
    if graded and windows and isinstance(windows[-1], dict) and _minutes(injection, windows[-1].get("observed_at")) is not None:
        t_verified, source = _minutes(injection, windows[-1]["observed_at"]), "grader_window"
    elif recovered and _minutes(injection, marks.get("verified_at")) is not None:
        t_verified, source = _minutes(injection, marks["verified_at"]), "marks.verified_at"
    price = costs(product, prices or {})
    cost = engine.get("cost_usd")
    cap = row.get("run_cap_seconds")
    return {"slot_id": row.get("slot_id"), "directory": row.get("directory"), "attempt": row.get("attempt"),
            "scenario": row.get("scenario"), "rag": row.get("rag"), "repetition": row.get("repetition"),
            "pilot": row.get("pilot") is True, "current": EPOCH_KEY not in row,
            "valid": row.get("valid"), "invalid_reason": row.get("invalid_reason"),
            "measured_failure": measured_failure, "recovered": recovered,
            "cap_min": round(cap / 60, 2) if _number(cap) else None,
            "run_id": receipt.get("run_id"),
            "incident_id": receipt.get("incident_id", engine.get("incident_id")),
            "t_verified_min": t_verified, "t_verified_source": source,
            "t_fix_min": _minutes(injection, grade.get("completed_at")) if graded else None,
            "first_analysis_min": _minutes(injection, marks.get("engine_end")),
            "cost_usd": cost if _number(cost) else None, "total_cost_usd": price["known_usd"],
            "unpriced_calls": len(price["unknown_usage"]), "cost_basis": price["basis"],
            "model_calls": len(calls) if isinstance(calls, list) else None,
            "model_calls_by_role": dict(Counter(call.get("role") for call in calls if isinstance(call, dict)))
            if isinstance(calls, list) else None,
            "operator_rounds": len(rounds) if isinstance(rounds, list) else None,
            "group_level": product.get("group_level"), "retrieval": retrieval(receipt, source_of)}


def _mean(values):
    return sum(values) / len(values) if values and all(_number(v) for v in values) else None


def _reduction(off, on):
    """The unrounded percentage reduction from off to on (None when either is missing)."""
    return 100 * (off - on) / off if _number(off) and _number(on) and off > 0 else None


def _rounded(value, digits=4):
    return round(value, digits) if _number(value) else None


MEASURES = ("t_verified_min", "t_fix_min", "first_analysis_min", "cost_usd", "total_cost_usd")


def _criterion(values):
    """False as soon as one part is False; otherwise None if one is undecided; True when all hold."""
    return False if False in values else None if None in values or not values else True


def scenario_summary(scenario, results):
    """Means per arm, the percentage reductions, and for C2c and C1 the section 4.5 rule.

    A measured failure has no recovery time. In the on arm it fails the time criterion (its time is at least the
    cap). In the off arm it is censored: the time criterion uses the cap as that run's lower-bound off time, which can
    only understate the reduction; a lower-bound reduction below the threshold leaves the criterion undecided."""
    expected = Counter(rag for name, rag in RUN_PLAN if name == scenario)
    arms = {}
    for rag in ("off", "on"):
        rows = [r for r in results if r["rag"] == rag]
        arms[rag] = {"n": len(rows), "expected": expected[rag], "slots": [r["slot_id"] for r in rows],
                     "measured_failures": sum(r["measured_failure"] for r in rows),
                     "unpriced_calls": sum(r["unpriced_calls"] for r in rows),
                     **{m: {"values": [r[m] for r in rows], "mean": _rounded(_mean([r[m] for r in rows]))}
                        for m in MEASURES}}
    raw = {m: _reduction(_mean(arms["off"][m]["values"]), _mean(arms["on"][m]["values"])) for m in MEASURES}
    summary = {"scenario": scenario, "arms": arms, "reduction_pct": {m: _rounded(v, 1) for m, v in raw.items()}}
    if scenario not in JUDGED:
        summary["decision"] = {"judged": False, "reason": "bound case (design 4.5)"}
        return summary
    complete = all(arms[rag]["n"] == arms[rag]["expected"] for rag in ("off", "on"))
    off = [r for r in results if r["rag"] == "off"]
    on = [r for r in results if r["rag"] == "on"]
    off_censored = any(r["measured_failure"] for r in off)
    bound = [r["cap_min"] if r["measured_failure"] else r["t_verified_min"] for r in off]
    time_reduction = _reduction(_mean(bound), _mean([r["t_verified_min"] for r in on]))
    if any(r["measured_failure"] for r in on):
        time, note = False, "an on-arm run reached the cap unrecovered: its time is at least the cap"
    elif time_reduction is None:
        time, note = None, "a recovery time is missing"
    elif time_reduction >= REDUCTION_PCT:
        time, note = True, ("off arm censored at the cap: the reduction is a lower bound" if off_censored else None)
    elif off_censored:
        time, note = None, "off arm censored at the cap: the lower-bound reduction is below the threshold"
    else:
        time, note = False, None
    if raw["total_cost_usd"] is None:
        cost = None
    elif raw["total_cost_usd"] < REDUCTION_PCT:
        cost = False
    else:
        # Unpriced on-arm calls understate its cost, so a pass cannot be claimed with them (review nit).
        cost = None if arms["on"]["unpriced_calls"] else True
    cited = _criterion([r["retrieval"]["verified_precedent"] for r in on])
    criteria = {"time": time, "cost": cost, "verified_precedent": cited}
    met = False if False in criteria.values() else None if not complete or None in criteria.values() else True
    summary["decision"] = {
        "judged": True, "complete": complete, "threshold_pct": REDUCTION_PCT, "time_measure": "t_verified_min",
        "cost_measure": "total_cost_usd (price-table known_usd, as the fair-rerun report)",
        "off_censored": off_censored, "time_reduction_pct": _rounded(time_reduction, 1), "time_note": note,
        "cost_unpriced_calls": {rag: arms[rag]["unpriced_calls"] for rag in arms},
        "criteria": criteria, "met": met}
    return summary


def _series_attempts(out, state):
    """The section 4.4 measures of every C4 attempt of one series directory, with that directory's own corpus."""
    documents = out / f"corpus-documents-{COLUMN}.json"
    source_of = {doc["doc_key"]: doc["source"] for doc in read(documents)} if documents.is_file() else {}
    prices = read(out / "prices.json") if (out / "prices.json").is_file() else None
    attempts = []
    for row in state["attempts"]:
        if row.get("column") != COLUMN:
            continue
        target = out / row["directory"] / "liveprobe.json"
        attempts.append(attempt_metrics(row, read(target) if target.is_file() else {}, source_of, prices))
    return attempts


def build_summary(out):
    out = Path(out)
    state = read(out / "series.json")
    entry = state.get("columns", {}).get(COLUMN, {})
    attempts = _series_attempts(out, state)
    results = [a for a in attempts if a["valid"] and a["current"] and not a["pilot"]]
    continuation = entry.get("continuation")
    extra = {}
    if continuation:
        # Closing-80: the earlier series' attempts are listed first, each measured with that series' own corpus and
        # prices. Only the pinned carried runs count; its invalid attempts and its pilot are shown, not counted.
        if problem := continuation_problem(continuation):
            raise ValueError(f"C4 continuation source changed: {problem}")
        source = Path(continuation["from"])
        wanted = {item["directory"] for item in continuation["carried"]}
        earlier = [{**a, "carried_from": str(source), "carried": a["directory"] in wanted}
                   for a in _series_attempts(source, read(source / "series.json"))]
        counted = [a for a in earlier if a["carried"]]
        if (len(counted) != len(wanted)
                or any(not (a["valid"] and a["current"] and not a["pilot"]) for a in counted)):
            raise ValueError("C4 continuation source changed: carried runs differ")
        attempts, results = earlier + attempts, counted + results
        extra = {"continuation": {"from": str(source), "build": continuation.get("build"),
                                  "epoch_id": continuation["epoch_id"],
                                  "carried_epoch": continuation.get("carried_epoch"),
                                  "pilot": continuation["pilot"],
                                  "carried_slots": [item["slot_id"] for item in continuation["carried"]]}}
    return {"column": COLUMN, "epoch_id": state.get("epoch"), "manifest_hash": state.get("manifest_hash"),
            "status": state.get("status"), "completed": entry.get("completed", []), "pilot": entry.get("pilot"),
            **extra, "attempts": attempts,
            "scenarios": {name: scenario_summary(name, [r for r in results if r["scenario"] == name])
                          for name in dict.fromkeys(name for name, _ in RUN_PLAN)}}


def summarize(out):
    summary = build_summary(out)
    publish_json(Path(out) / SUMMARY, summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description="Write c4-summary.json for a C4 series directory.")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    summary = summarize(args.out)
    print(json.dumps({name: item["decision"] for name, item in summary["scenarios"].items()}))


if __name__ == "__main__":
    main()
