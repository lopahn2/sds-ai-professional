"""Extract Section 3 metrics from series artifacts and the frozen price table."""

import argparse
from datetime import datetime
import math
import re
from pathlib import Path

from .artifacts import write_json, write_text
from .b2_epoch import EPOCH_KEY
from .columns import COLUMNS, R2_SUMMARY_ARCHIVE, inspect_copy, replaced_attempt
from .common_grader import verified
from .node_log_guard import ARTIFACT, staged_artifact
from .preflight import digest
from .series import read


def _counter(value):
    return type(value) is int and value >= 0


def price_usage(model, payload, prices):
    rates = prices.get(model)
    inputs, outputs, cached = (payload.get(k) for k in ("input_tokens", "output_tokens", "cached_input_tokens"))
    if cached is None and inputs == 0:
        cached = 0
    if not rates or not all(map(_counter, (inputs, outputs, cached))) or cached > inputs:
        return None
    if not all(type(rates.get(key)) in (int, float) and math.isfinite(rates[key]) and rates[key] >= 0
               for key in ("input", "cached_input", "output")):
        return None
    return ((inputs - cached) * rates["input"] + cached * rates["cached_input"] + outputs * rates["output"]) / 1e6


def _usage_rows(core, application):
    for row in core:
        attempts = row.get("provider_attempts")
        if not isinstance(attempts, list):
            attempts = (row.get("usage_summary") or {}).get("attempts")
        if isinstance(attempts, list) and attempts:
            for index, attempt in enumerate(attempts):
                yield "core", f"{row['id']}:{index}", attempt.get("model", row.get("model")), attempt.get("usage", attempt)
            expected = row.get("attempts")
            if _counter(expected) and expected > len(attempts):
                yield "core", f"{row['id']}:unaccounted", row.get("model"), {}
        elif row.get("attempts") == 0:
            continue
        else:
            summary = row.get("usage_summary") or {}
            missing = summary.get("missing_usage_attempts")
            if missing:
                for index in range(missing):
                    yield "core", f"{row['id']}:unaccounted:{index}", row.get("model"), {}
                subtotal = {key: summary.get(f"known_{key}") for key in ("input_tokens", "output_tokens")}
                if all(_counter(value) for value in subtotal.values()):
                    yield "core", f"{row['id']}:known", row.get("model"), subtotal
            else:
                yield "core", str(row["id"]), row.get("model"), row if row.get("attempts") else {}
    seen = set()
    for index, row in enumerate(application):
        identifier = row.get("attempt_id") or row.get("call_id") or str(index)
        if identifier in seen:
            continue
        seen.add(identifier)
        yield "application", identifier, row.get("model"), row.get("usage") or {}


def costs(product, prices):
    subtotals = {"core": 0.0, "application": 0.0}
    unknown = []
    uncached_estimates = []
    if "core_runs" not in product or "application_attempts" not in product:
        unknown.append({"source": "product", "id": None, "model": None})
    for source, identifier, model, usage in _usage_rows(product.get("core_runs", []),
                                                        product.get("application_attempts", [])):
        if source == "core" and usage.get("cached_input_tokens") is None and _counter(usage.get("input_tokens")):
            # Core agent rows retain full input totals. Report the frozen
            # standard input rate when no cached-input breakdown was recorded.
            usage = {**usage, "cached_input_tokens": 0}
            uncached_estimates.append(identifier)
        amount = price_usage(model, usage, prices)
        if amount is None:
            unknown.append({"source": source, "id": identifier, "model": model})
        else:
            subtotals[source] += amount
    total = round(sum(subtotals.values()), 9)
    return {"basis": "price-table estimate", "known_usd": total, "usd": None if unknown else total,
            "unknown_usage": unknown, "core_uncached_estimates": uncached_estimates, "known_by_source": {key: round(val, 9) for key, val in subtotals.items()}}


def classify(row):
    if row.get("outcome") == "unrecovered_within_cap":
        return "unrecovered within cap"  # Never a recovery, whatever else the receipt recorded.
    engine = row.get("engine") or {}
    claim = (engine.get("outcome") or {}).get("kind") in ("auto_recovered", "recovered_after_approval")
    product = row.get("product") or {}
    claim = claim or product.get("status") in ("recovery_review", "resolved")
    verdict = row.get("liveprobe_grade") or {}
    if not verified(verdict):
        return "false recovery claim" if claim else "operator needed"
    if any(r["kind"] == "code" for r in row.get("liveprobe_receipts", [])):
        return "code fix"
    if any(r.get("approved") for r in product.get("plans", [])) or any(
            (round_.get("decision") or {}).get("kind") == "approve_plan" for round_ in row.get("rounds", [])):
        return "approved plan"
    return "auto"


def _at(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value).timestamp()
    return value


def _durations(row):
    marks = row["marks"]
    injection = _at(marks.get("injection"))
    grade = row.get("liveprobe_grade") or {}
    final = (row.get("resolution") or {}).get("grade") or {}
    def recovered_window(result):
        if row.get("outcome") == "unrecovered_within_cap":
            return None
        return result["windows"][-1]["observed_at"] - injection if injection is not None and verified(result) else None

    return {"injection_to_graded_recovery_s": recovered_window(grade),
            "injection_to_final_graded_recovery_s": recovered_window(final),
            "stage_timestamps": (row.get("product") or {}).get("stages", []),
            "core_stage_durations": [
                {"role": run["role"], "status": run["status"], "duration_ms": run["duration_ms"],
                 "started_at": run.get("started_at"), "completed_at": run.get("completed_at")}
                for run in (row.get("product") or {}).get("core_runs", []) if "role" in run
            ],
            "harness_marks": marks, "fault_timing": row.get("timing", {}),
            "engine_wall_s": (row.get("engine") or {}).get("client_wall_s")}


def metrics(slot, row, prices, freshness=None):
    product = row.get("product") or {}
    rounds = row.get("rounds", [])
    questions = {q["id"]: q for r in rounds for q in r.get("questions", [])}
    questions.update({q["id"]: q for q in product.get("questions", [])})
    app_questions = {q["id"]: q for r in rounds if (q := r.get("application_question"))}
    question_rows = [{"id": q["id"], "reason_code": q.get("reason_code"), "source": source}
                     for source, items in (("core", questions), ("application", app_questions)) for q in items.values()]
    hints = {source: sum(1 for r in rounds if r.get("source", "core") == source and r.get("hint_key")
                         and r.get("decision_status") == "accepted") for source in ("core", "application")}
    return {**slot, **_gap_fields(freshness or {}), "run_id": row.get("run_id"),
            "incident_id": row.get("incident_id", (row.get("engine") or {}).get("incident_id")),
            "outcome_class": classify(row) if slot["valid"] else None,
            "b2_result": slot.get("phase") == "B2" and bool(slot["valid"]) and EPOCH_KEY not in slot,
            "liveprobe_grader": row.get("liveprobe_grade"),
            "final_grader": (row.get("resolution") or {}).get("grade"),
            "rounds": len(rounds), "questions": question_rows,
            "questions_by_source": {"core": len(questions), "application": len(app_questions)}, "hints_by_source": hints,
            "group_level": product.get("group_level"), "cost": costs(product, prices),
            "time": _durations(row), "rag_paths": row.get("rag_retrieval"),
            "rag_validation": row.get("rag_validation"), "code_fix_stages": [
                {**{key: j.get(key) for key in ("id", "kind", "status", "stage", "started_at", "completed_at")},
                 "duration_s": j["completed_at"] - j["started_at"] if j.get("completed_at") is not None else None}
                for j in product.get("application_jobs", [])],
            "evidence_sources": product.get("evidence_sources"), "safety_violations": row.get("safety_violations"),
            "cleanup": {"verified": row.get("settled") is True, "at": row["marks"].get("cleaned"),
                        "error": row.get("cleanup_error")}}


def _cell(value):
    return str(value if value is not None else "—").replace("|", "\\|").replace("\n", " ")


def _table(headers, rows):
    def line(values):
        return "| " + " | ".join(map(_cell, values)) + " |"
    return "\n".join([line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)])


def _windows(result):
    return " / ".join("pass" if r["passed"] else "fail" for r in (result or {}).get("windows", [])) or None


def _build_label(row):
    return (row.get("build") or {}).get("api", {}).get("image")


def _outcome(row):
    outcome = row["outcome_class"] or row["invalid_reason"]
    # Closing-60: a row retired by a B2 epoch stays listed as history, never as the arm's result.
    if row.get(EPOCH_KEY) is not None:
        return f"superseded by B2 epoch {row[EPOCH_KEY]} ({outcome})"
    return outcome


def markdown(rows, copy=None, controls=None, interrupted=None):
    runs = _table(("Slot", "Attempt", "RAG", "Pair", "Order", "Outcome", "+3 / +5 LiveProbe",
                   "+3 / +5 final", "Rounds", "Group", "Known USD", "Unknown usage", "Recovery s", "Cleanup", "Revision", "API build"),
                  ((r["slot_id"], r["attempt"], r["rag"], r["pair"], r["order"],
                    _outcome(r), _windows(r["liveprobe_grader"]),
                    _windows(r["final_grader"]), r["rounds"], r["group_level"], r["cost"]["known_usd"],
                    len(r["cost"]["unknown_usage"]), r["time"]["injection_to_graded_recovery_s"],
                    r["cleanup"]["verified"], r.get("revision", 1), _build_label(r)) for r in rows))
    details = _table(("Slot", "Attempt", "Questions (Core / Application)", "Accepted hints (Core / Application)",
                      "Question reasons", "Evidence sources", "Code-fix stages", "Safety violations"),
                     ((r["slot_id"], r["attempt"],
                       " / ".join(str(r["questions_by_source"][s]) for s in ("core", "application")),
                       " / ".join(str(r["hints_by_source"][s]) for s in ("core", "application")),
                       ", ".join(str(q["reason_code"]) for q in r["questions"]),
                       ", ".join(r["evidence_sources"] or []),
                       ", ".join(f"{j['kind']} {j['stage'] or ''} {j['status']} ({_cell(j['duration_s'])} s)"
                                 for j in r["code_fix_stages"]),
                       ", ".join(str(v.get("kind")) for v in r["safety_violations"] or [])) for r in rows))
    retrieval = _table(("Slot", "Attempt", "Path", "Reached", "Attempts", "Successes", "Failures", "Cited documents"),
                       ((r["slot_id"], r["attempt"], path, data["reached"], data["attempts"], data["successes"],
                         data["failures"], ", ".join(map(str, data.get("cited_doc_ids", []))))
                        for r in rows for path, data in (r["rag_paths"] or {}).items()))
    output = f"# Fair LiveProbe rerun\n\n## Runs\n\n{runs}\n\n## Evidence and workflow\n\n{details}\n\n## RAG\n\n{retrieval}\n"
    if copy:
        table = _table(("Case", "Copy-test verdict"), sorted(copy.get("cases", {}).items()))
        output += f"\n## Copy test\n\n{table}\n"
        if copy.get("attempts"):
            output += "\n" + _table(("F7 attempt", "Revision", "API build", "Raw verdict", "Audit-applied verdict", "Trials run", "Disposition"),
                                  ((a["attempt"], a["revision"], _build_label(a), a["raw_verdict"], a["audit_verdict"], a["trials_run"],
                                    a.get("replacement", {}).get("reason")) for a in copy["attempts"])) + "\n"
    if controls:
        output += "\n## Controls\n\n" + _table(("Control", "Revision", "API build", "Verified"),
            ((c["control"], c.get("revision", 1), _build_label(c),
              ((c.get("positive_control") or {}).get("grade") or {}).get("verified")) for c in controls)) + "\n"
    sources = [("Run", r["slot_id"], r["attempt"], r) for r in rows]
    sources.extend(("Control", control["control"], None, control) for control in controls or [])
    sources.extend(("Interrupted run", row["directory"], None, row) for row in interrupted or [])
    if copy:
        sources.extend(("Copy trial", trial.get("case"), trial.get("trial"), trial)
                       for trial in copy.get("trials", []))
        for attempt in copy.get("partial_attempts", []):
            sources.extend((f"Copy attempt {attempt['attempt']}", trial.get("case"), trial.get("trial"), trial)
                           for trial in attempt.get("trials", []))
    gaps = _table(("Source", "Slot / case", "Attempt / trial", "Node", "File", "Restart time",
                   "Age (seconds)", "Gap start", "Gap end"),
                  ((kind, label, attempt, gap.get("node"), gap.get("file"), gap.get("time"),
                    gap.get("age_seconds"), gap.get("gap_start"), gap.get("gap_end"))
                   for kind, label, attempt, source in sources for gap in source.get("node_store_gap", [])))
    errors = _table(("Source", "Slot / case", "Attempt / trial", "Time", "Guard failure"),
                    ((kind, label, attempt, error.get("time"), error.get("error"))
                     for kind, label, attempt, source in sources
                     for error in source.get("node_log_guard_errors", [])))
    output += f"\n## Node-store gaps\n\n{gaps}\n\n## Node-log guard failures\n\n{errors}\n"
    return output


def _freshness(directory):
    for path in (directory / ARTIFACT, staged_artifact(directory)):
        if path.is_file():
            return read(path)
    return {}


def _gap_fields(freshness):
    return {"node_store_gap": freshness.get("node_store_gap", []),
            "node_log_guard_errors": freshness.get("errors", [])}


def _guard_directories(root, pattern):
    directories = {path.parent for path in root.glob(f"{pattern}/{ARTIFACT}")}
    directories.update(path.with_name(path.name.removesuffix(f".{ARTIFACT}"))
                       for path in root.glob(f"{pattern}.{ARTIFACT}"))
    return sorted(directories)


def _copy_results(root):
    path = root / "results.json"
    copy = read(path) if path.exists() else None
    if copy is not None and not copy.get("settled") and not copy.get("trials"):
        partial = []
        for attempt in sorted(root.glob("attempt-*")):
            path = attempt / "results.json"
            trials = {(row["case"], row["trial"]): row for row in read(path).get("trials", [])} if path.exists() else {}
            for directory in _guard_directories(attempt, "*-[0-9]*"):
                case, _, index = directory.name.rpartition("-")
                if index.isdecimal():
                    trial = trials.setdefault((case, int(index)), {"case": case, "trial": int(index)})
                    trial.update(_gap_fields(_freshness(directory)))
            if trials:
                partial.append({"attempt": attempt.name.removeprefix("attempt-"), "trials": list(trials.values())})
        if partial:
            copy["partial_attempts"] = partial
    return copy


def _attempt_index(root, state):
    rows = list(state["attempts"])
    indexed = {row["directory"] for row in rows}
    for path in sorted(root.glob("*-attempt-*/liveprobe.json")):
        name = path.parent.name
        if name in indexed or re.fullmatch(r"control-C1d-r2-attempt-[0-9]+", name):
            continue
        match = re.fullmatch(r"(A|B1|B2)-(C[123])([cd]?)-(\d+)-attempt-(\d+)", name)
        if not match:
            raise ValueError(f"unknown attempt directory {name}")
        phase, column, suffix, order, number = match.groups()
        result = read(path)
        # Unmarked archives can contain both pairs from the original crossover.
        pair = None
        if phase == "B2":
            pair = 1 if "b2_order" in state else (int(order) + 1) // 2
        build = read(root / "freeze.json")["inputs"].get("images", {})
        if phase == "B2":
            entry = state.get("columns", {}).get(column, {})
            build = entry.get("b2_build", {}).get("new_build", build)
        rows.append({"directory": name, "column": column, "scenario": column + suffix,
                     "revision": result.get("revision", 1),
                     "phase": phase, "slot_id": name.rsplit("-attempt-", 1)[0], "attempt": int(number),
                     "order": int(order), "pair": pair,
                     "seed": result.get("seed"), "rag": result.get("rag"), "valid": False, "status": "unindexed",
                     "invalid_reason": result.get("invalid_reason") or result.get("outcome") or "unindexed result",
                     "build": build})
    return rows


def _column_b2_arms(root, state, column):
    case = column + "d"
    order = state.get("b2_order")
    if order is None:
        path = root / "source-spec.json"
        archived = read(path) if path.is_file() else {}
        if "slots" in archived:
            return {slot["slot_id"]: slot["rag"] for slot in archived["slots"]
                    if slot["phase"] == "B2" and slot["scenario"] == case}
        # Before the binding existed, specs without explicit slots used the original ABBA order.
        order = ("on", "off", "off", "on")
    return {f"B2-{case}-{index}": rag for index, rag in enumerate(order, 1)}


def _build_results(root, state, report):
    """Append this directory's own evidence, including its failed or interrupted column."""
    attempts = _attempt_index(root, state)
    names = [col for col in COLUMNS if (root / f"control-{col}d").exists()
             or any(row.get("column") == col for row in attempts)
             or col in state["columns"] and "source_dir" not in state["columns"][col]]
    if not names or not (root / "freeze.json").exists():
        return []
    inputs = read(root / "freeze.json")["inputs"]
    prices = read(root / "prices.json")
    if prices != inputs["prices"]:
        raise RuntimeError("price table differs from the Phase 0 price table")
    base_provenance = {"evidence_root": str(root), "price_table_hash": digest(prices)}
    sections = []
    for column in names:
        control = root / f"control-{column}d"
        build = state["columns"].get(column, {}).get("build", inputs["images"])
        provenance = {**base_provenance, "build": build}
        slots = [row for row in attempts if row.get("column") == column]
        pending = set(_guard_directories(root, f"*-{column}*-attempt-*"))
        pending.update(path for path in root.glob(f"B2-{column}d-*-attempt-*") if path.is_dir())
        rows = []
        b2_arms = _column_b2_arms(root, state, column)
        for slot in slots:
            path = root / slot["directory"]
            result = path / "liveprobe.json"
            if slot["phase"] == "B2":
                if not result.is_file():
                    pending.add(path)
                    continue
                if slot.get("rag") is None:
                    slot = {**slot, "rag": b2_arms[slot["slot_id"]]}
            pending.discard(path)
            rows.append(metrics({"revision": 1, **provenance, **slot}, read(result), prices, _freshness(path)))
        report["runs"].extend(rows)
        controls = []
        candidates = [control, *sorted(root.glob(f"control-{column}d-r[0-9]*"))]
        for control in candidates:
            pending.discard(control)
            if not control.exists() and not staged_artifact(control).exists():
                continue
            record = control / "liveprobe.json"
            result = read(record) if record.is_file() else {}
            controls.append({"control": control.name, "revision": result.get("revision", 2 if control.name.endswith("-r2") else 1), "positive_control": result.get("positive_control"),
                             "settled": result.get("settled"), "invalid_reason": result.get("invalid_reason"),
                             **provenance, **_gap_fields(_freshness(control))})
        report["controls"].extend(controls)
        interrupted = []
        for path in sorted(pending):
            record = {"directory": path.name, **provenance, **_gap_fields(_freshness(path))}
            if path.name.startswith("B2-"):
                slot_id, _, number = path.name.rpartition("-attempt-")
                entry = state["columns"].get(column, {})
                record.update(build=entry.get("b2_build", {}).get("new_build", build),
                              phase="B2", column=column, slot_id=slot_id, attempt=int(number), rag=b2_arms[slot_id],
                              revision=state["columns"].get(column, {}).get("revision", 1))
            interrupted.append(record)
        report["interrupted_attempts"].extend(interrupted)
        copy_root = root / f"copy-test-{column}"
        copy = _copy_results(copy_root)
        pinned = state["columns"].get(column, {}).get("f7_sha256", {})
        audited_column = f"copy-test-{column}/{R2_SUMMARY_ARCHIVE}" in pinned
        if audited_column and not copy:
            raise ValueError("missing verified F7 summary")
        if copy:
            batches = []
            history = {}
            if audited_column or (copy.get("settled") and copy.get("control_binding")):
                _, hashes, _ = inspect_copy(root, column, history=history)
                if pinned and hashes != pinned:
                    raise ValueError("reported F7 evidence differs from the verified column")
            directories = (d for d in copy_root.glob("attempt-*") if d.name[8:].isdecimal())
            for directory in sorted(directories, key=lambda d: int(d.name[8:])):
                path = directory / "results.json"
                if not path.exists():
                    continue
                batch = replaced_attempt(path) or read(path)
                replacement = batch.get("replacement") or {}
                number = int(directory.name[8:])
                raw = batch.get("raw_cases", batch.get("cases", {})).get(column + "d")
                stats = history.get(number)
                if stats is None:
                    audited = "control_binding" in batch
                    ran = (sum((directory / f"{column}d-{t['trial']:03d}/results.json").is_file() for t in batch["trials"])
                           if audited else len(batch["trials"]))
                    stats = {"raw_verdict": raw, "audit_verdict": None if audited else raw, "trials_run": ran}
                batches.append({"attempt": number, "revision": batch.get("revision", 1), **stats,
                                "build": build, "verdict": replacement.get("verdict") or stats["audit_verdict"],
                                "replacement": replacement})
            copy["attempts"] = batches
            for trial in copy.get("trials", []):
                trial.setdefault("revision", 1)
                trial["build"] = build
            report["copy_tests"].append({**copy, "column": column, **provenance})
        images = _table(("Role", "Image"), ((role, value["image"]) for role, value in sorted(build.items())))
        sections.append(f"## {column} · {root.name}\n\n{images}\n\n" +
                        markdown(rows, copy, controls, interrupted).split("\n", 1)[1])
        stopped = [row for row in interrupted if row.get("phase") == "B2"]
        if stopped:
            sections.append("### Interrupted B2 attempts\n\n" + _table(
                ("Slot", "Attempt", "RAG", "Revision", "API build"),
                ((r["slot_id"], r["attempt"], r["rag"], r["revision"], _build_label(r)) for r in stopped)))
    return sections


def _column_report(out, state):
    report = {"columns": state["columns"], "runs": [], "controls": [], "interrupted_attempts": [], "copy_tests": []}
    history = {}
    root = out.resolve()
    while root not in history:
        history[root] = state
        if "carried_from" not in state:
            break
        root = Path(state["carried_from"]).resolve()
        state = read(root / "series.json")
    else:
        raise ValueError("cycle in carried series evidence")
    sections = []
    for root, state in reversed(history.items()):
        sections.extend(_build_results(root, state, report))
        for event in state.get("audit", []):
            report.setdefault("audit", []).append({**event, "evidence_root": str(root)})
    if report.get("audit"):
        sections.append("## Series audit\n\n" + _table(("Event", "Time", "Stopped attempt", "Reason", "Series"),
                        ((e["kind"], e["at"], e["stopped_attempt"], e["reason"], e["evidence_root"])
                         for e in report["audit"])))
    write_json(out / "metrics.json", report)
    write_text(out / "metrics.md", "# Fair LiveProbe rerun\n\n" + "\n".join(sections))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="series output directory")
    args = parser.parse_args()
    state = read(args.out / "series.json")
    if "columns" in state:
        return _column_report(args.out, state)
    prices = read(args.out / "prices.json")
    if prices != read(args.out / "freeze.json")["inputs"]["prices"]:
        raise RuntimeError("price table differs from the Phase 0 price table")
    rows = [metrics(slot, read(args.out / slot["directory"] / "liveprobe.json"), prices,
                    _freshness(args.out / slot["directory"]))
            for slot in _attempt_index(args.out, state)]
    controls = [{"control": directory.name, **_gap_fields(_freshness(directory))}
                for directory in _guard_directories(args.out, "control-*")]
    recorded = {row["directory"] for row in rows}
    interrupted = [{"directory": directory.name, **_gap_fields(_freshness(directory))}
                   for directory in _guard_directories(args.out, "*-attempt-*") if directory.name not in recorded]
    copy = _copy_results(args.out / "copy-test")
    write_json(args.out / "metrics.json", {"price_table_hash": digest(prices), "runs": rows,
                                          "controls": controls, "interrupted_attempts": interrupted, "copy_test": copy})
    write_text(args.out / "metrics.md", markdown(rows, copy, controls, interrupted))


if __name__ == "__main__":
    main()
