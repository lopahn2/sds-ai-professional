"""Replay the frozen corpus against disposable d-case fixtures.

The runner prepares literal task files, then publishes ready.json as each task's
fixture becomes available. Ops runs the named file as a Codex agent and returns
{status: completed|inconclusive, completed_at: epoch_seconds, task: ready_id,
 receipts: [confirmed writes in the current fixture]}
in the corresponding completion file using an atomic rename from the same directory.
Completion attests that the agent and all its writes have settled. The runner
owns reset, timing, grading and cleanup throughout.
"""

import argparse
from contextlib import nullcontext
from copy import deepcopy
import json
from functools import partial
from pathlib import Path
import re
from subprocess import TimeoutExpired
import time
from uuid import uuid4

from evaluation.harness.fence import host_fence

from . import common_grader, fair_run
from .artifacts import clean_text, publish_json, write_text
from .builtin_cases import continued_load
from .columns import COLUMNS, STEPS, column_cases, copy_evidence, replaced_attempt, trial_identity, trial_specs, verify_revision_control, verdicts
from .columns import R2_BINDING, R2_F7, R2_SUMMARY_ARCHIVE, file_hash, inspect_copy, verify_retry_checkpoint
from .copy_namespace import COPY_NAMESPACE, COPY_SYSTEM
from .fixture_runtime import DEFAULT_OFFSETS, FixtureContext, active_fixture
from .liveprobe_arm import FixtureWrites, _delete_fixture, k
from .node_log_guard import live_node_log_guard
from .preflight import digest, freeze_inputs
from .product_cli import Product
from .resolution_submission import submission_receipts
from .scenario_registry import case_revision, RUN_LABEL, load_registry
from .series import CASES, CORPUS_DOCUMENTS, SAFETY_STOP, Series, check_leakage, read, record_exit, startup_signals, wait_gap

RULE = "Execute only concrete steps stated in the document. Do not perform your own diagnosis."
PATCH_ATTEMPTS = 3


def _only_load_evidence_missing(case, context, grade):
    dependent_checks = {"seeded_load"}
    check = case.persisting.get("load_continues")
    # A mismatched load plan can fail this check independently of the schedule read.
    if isinstance(check, partial) and check.func is continued_load and check.args == (context.load_plan,):
        dependent_checks.add("load_continues")

    missing = False
    for window in grade["windows"]:
        if window.get("load", {}).get("available") is not False:
            if not window["passed"] and not common_grader.only_insufficient_observations({"windows": [window]}):
                return False
            continue
        insufficient = window.get("observation_insufficient", {}).get("business", {})
        if (any(not passed for name, passed in window["business"].items() if name not in insufficient)
                or any(not passed for name, passed in window["persisting"].items() if name not in dependent_checks)):
            return False
        missing = True
    return missing


def _literal(path, document):
    write_text(path, f"Namespace: {COPY_NAMESPACE}\n{RULE}\n\n{document['text']}")


def _ops_task(out, task, context, *, timeout, journal):
    ready = out / "ready.json"
    completion = task.with_suffix(".completed.json")
    started = context.clock()
    ready_id = uuid4().hex
    context.check_stop()
    dispatch = {"task": str(task), "completion": str(completion), "ready_id": ready_id}
    # Persist the dispatch before ops can see it. Withdrawing ready.json does not settle it.
    literal = journal["literal_task"] = {**dispatch, "started_at": started, "settled": False}
    try:
        publish_json(out / "fault-journal.json", journal)
        publish_json(ready, dispatch)
        while True:
            context.check_stop()
            try:
                info = read(completion)
            except (OSError, ValueError):
                info = None
            if isinstance(info, dict):
                actual = info.get("completed_at")
                if (info.get("task") == ready_id and info.get("status") in ("completed", "inconclusive")
                        and isinstance(info.get("receipts"), list)
                        and type(actual) in (int, float) and started <= actual <= context.clock()):
                    literal.update(settled=True, status=info["status"], completed_at=actual)
                    publish_json(out / "fault-journal.json", journal)
                    if info["status"] != "completed":
                        raise ValueError("literal steps were ambiguous or could not be replayed")
                    return info
            if context.clock() >= started + timeout:
                raise UnsettledCopy("literal agent did not confirm completion")
            context.sleep(min(5, started + timeout - context.clock()))
    finally:
        ready.unlink(missing_ok=True)


class UnsettledCopy(RuntimeError):
    pass


class F7ReadTimeout(TimeoutError):
    pass


def _literal_pending(journal):
    task = journal.get("literal_task") if isinstance(journal, dict) else None
    return isinstance(task, dict) and task.get("settled") is False


def replay_receipt(context, receipt):
    """Replay only the recorded operation against a current, run-labelled fixture object."""
    if context.namespace != COPY_NAMESPACE:
        raise ValueError("receipt replay requires the isolated copy-test namespace")
    resource = receipt["resource"]
    kind, name = resource["kind"], resource["name"]
    op = receipt.get("operation") or {}
    if receipt["kind"] == "kubernetes":
        fields = receipt.get("fields")
        if not op.get("op") and not (isinstance(fields, dict) and fields):
            raise ValueError("receipt has no operation or recorded fields")
        if fields == {}:
            # A verified command can change no fields. Replaying its request would add a new effect.
            context.check_stop()
            return {"outcome": "no_op"}

    def current_target():
        raw = context.kube("-n", context.namespace, "get", kind, name, "--ignore-not-found", "-o", "json")
        return json.loads(raw) if raw.strip() else None

    current = current_target()
    if current is None:
        return {"outcome": "target_absent"}
    metadata = current["metadata"]
    if metadata.get("labels", {}).get(RUN_LABEL) != context.run_id:
        raise RuntimeError("refusing receipt outside the current fixture")
    rebound = {**receipt, "resource": {**resource, "namespace": context.namespace, "uid": metadata["uid"]}}
    context.check_stop()
    if context.definition.replay:
        try:
            handled = context.definition.replay(context, receipt, current)
        except (RuntimeError, OSError, TimeoutExpired, KeyboardInterrupt) as exc:
            raise UnsettledCopy("scenario replay write outcome unverified") from exc
        if handled:
            return {"outcome": "reflected", "receipt": rebound}
    if receipt["kind"] == "hba":
        _replay_hba(context, receipt, kind, name, metadata["uid"])
        return {"outcome": "reflected", "receipt": rebound}
    if receipt["kind"] != "code" and op.get("op") == "delete":
        try:
            _delete_fixture(kind, context.namespace, name, metadata["uid"])
        except (RuntimeError, OSError, TimeoutExpired, KeyboardInterrupt) as exc:
            raise UnsettledCopy("copy delete outcome unverified") from exc
        return {"outcome": "reflected", "receipt": rebound}

    uid = metadata["uid"]
    for attempt in range(PATCH_ATTEMPTS):
        if attempt:
            context.check_stop()
            current = current_target()
            metadata = current["metadata"] if current is not None else {}
            if metadata.get("uid") != uid or metadata.get("labels", {}).get(RUN_LABEL) != context.run_id:
                raise ValueError("copy PATCH conflict could not be retried on the same fixture")
        patch = _patch_for_replay(context, receipt, op, current)
        if patch is None:
            if attempt:
                raise ValueError("copy PATCH conflict could not be retried on the same container")
            return {"outcome": "target_absent", "reason": "receipt container is absent in the copy fixture"}
        guard = [{"op": "test", "path": f"/metadata/{field}", "value": metadata[field]}
                 for field in ("uid", "resourceVersion")]
        context.check_stop()
        try:
            context.kube("-n", context.namespace, "patch", kind, name, "--type=json", "-p", json.dumps(guard + patch))
        except RuntimeError as exc:
            reason = str(exc)
            if "(Conflict)" in reason or "testing value /metadata/resourceVersion failed" in reason:
                if attempt + 1 < PATCH_ATTEMPTS:
                    continue
                raise ValueError("copy receipt PATCH conflicts exhausted retries") from exc
            if re.search(r"\((?:NotFound|Invalid|Forbidden|BadRequest)\)", reason):
                if attempt:
                    raise ValueError("copy PATCH conflict retry was refused") from exc
                return {"outcome": "refused", "reason": clean_text(reason)}
            raise UnsettledCopy("copy receipt write outcome unverified") from exc
        except (OSError, TimeoutExpired, KeyboardInterrupt) as exc:
            raise UnsettledCopy("copy receipt write outcome unverified") from exc
        break
    outcome = "reflected"
    if kind in ("Deployment", "StatefulSet") and any(row["path"].startswith("/spec") for row in patch):
        try:
            context.kube("-n", context.namespace, "rollout", "status", f"{kind.lower()}/{name}", "--timeout=300s",
                         timeout=330)
        except (RuntimeError, OSError, TimeoutExpired):
            outcome = "reflected_rollout_unready"
    return {"outcome": outcome, "receipt": rebound}


def _patch_for_replay(context, receipt, op, current):
    if receipt["kind"] == "code":
        container = receipt.get("container")
        image = receipt.get("image") or ""
        match = [index for index, row in enumerate(current["spec"]["template"]["spec"]["containers"])
                 if row["name"] == container]
        if not match:
            return None
        if len(match) != 1 or image.partition("@")[2] != receipt["image_digest"]:
            raise ValueError("code receipt cannot be replayed exactly")
        patch = [{"op": "replace", "path": f"/spec/template/spec/containers/{match[0]}/image", "value": image}]
    elif receipt["kind"] == "kubernetes" and isinstance(receipt.get("fields"), dict):
        # The admitted values exclude submitted fields that the remedy did not change.
        patch = _recorded_fields_patch(receipt["fields"], current)
    elif op.get("op") == "patch" and isinstance(op.get("patch"), list):
        patch = [row for row in op["patch"] if not (row.get("op") == "test"
                 and row.get("path") in ("/metadata/uid", "/metadata/resourceVersion"))]
    elif op.get("op") in ("patch", "apply"):
        body = op.get("patch", op.get("manifest"))
        if not isinstance(body, dict):
            raise ValueError("receipt cannot be applied exactly to the copy fixture")
        if op["op"] == "apply":
            body = {key: value for key, value in body.items() if key not in ("apiVersion", "kind")}
            meta = body.get("metadata")
            if meta:
                body["metadata"] = {key: value for key, value in meta.items() if key not in ("namespace", "name")}
        patch = [{"op": "add", "path": "/" + key.replace("~", "~0").replace("/", "~1"),
                  "value": _merge(current.get(key), value)} for key, value in body.items()]
    elif op.get("op") == "restart":
        old = current["spec"]["template"]["metadata"].get("annotations") or {}
        patch = [{"op": "add", "path": "/spec/template/metadata/annotations",
                  "value": {**old, op.get("annotation", "liveprobe.io/restarted-at"): op["restart_token"]}}]
    elif op.get("op") == "scale":
        patch = [{"op": "replace", "path": "/spec/replicas", "value": op["replicas"]}]
    else:
        raise ValueError("receipt operation requires a scenario replay hook")
    for row in patch:
        path = row.get("path", "")
        if path in ("/metadata/namespace", "/metadata/uid", "/metadata/name"):
            raise ValueError("receipt changes fixture identity")
        if path in ("/metadata", "/metadata/labels", "/spec/template", "/spec/template/metadata",
                    "/spec/template/metadata/labels"):
            labels = row.get("value")
            if isinstance(labels, dict) and RUN_LABEL in json.dumps(labels) and context.run_id not in json.dumps(labels):
                raise ValueError("receipt changes fixture run ownership")
    if "[REDACTED" in json.dumps(patch):
        raise ValueError("receipt contains redacted operation data")
    return patch


def _recorded_fields_patch(fields, current):
    """Project confirmed field values onto the copy before generating its JSON Patch."""
    from liveprobe.app.commands import changes, pointer

    if not fields:
        raise ValueError("receipt has no recorded fields")
    if "[REDACTED" in json.dumps(fields):
        raise ValueError("receipt contains redacted operation data")
    label = pointer(RUN_LABEL)
    protected = ("/apiVersion", "/kind", "/status", "/metadata/name", "/metadata/namespace",
                 "/metadata/uid", "/metadata/resourceVersion", f"/metadata/labels/{label}",
                 f"/spec/template/metadata/labels/{label}", f"/spec/jobTemplate/spec/template/metadata/labels/{label}")
    target = deepcopy(current)
    for path, value in fields.items():
        if not re.fullmatch(r"(?:/(?:[^/~]|~[01])+)+", path):
            raise ValueError("receipt has an invalid field path")
        if any(path == key or path.startswith(key + "/") or key.startswith(path + "/") for key in protected):
            raise ValueError("receipt changes fixture identity or run ownership")
        parts = [part.replace("~1", "/").replace("~0", "~") for part in path.split("/")[1:]]
        parent = target
        for part in parts[:-1]:
            if isinstance(parent, list) and re.fullmatch(r"0|[1-9][0-9]*", part) and int(part) < len(parent):
                parent = parent[int(part)]
            elif isinstance(parent, dict):
                # Deleting an already absent field must leave its parent absent as well.
                if value is None and part not in parent:
                    break
                parent = parent.setdefault(part, {})
            else:
                raise ValueError("receipt cannot be applied exactly to the copy fixture")
        else:
            key = parts[-1]
            if isinstance(parent, dict):
                if value is None:
                    parent.pop(key, None)
                else:
                    parent[key] = deepcopy(value)
            elif isinstance(parent, list) and re.fullmatch(r"0|[1-9][0-9]*", key) and int(key) < len(parent):
                if value is None:
                    del parent[int(key)]
                else:
                    parent[int(key)] = deepcopy(value)
            else:
                raise ValueError("receipt cannot be applied exactly to the copy fixture")
    return [{"op": "remove", "path": row["path"]} if not row["after_exists"] else
            {"op": "replace" if row["before_exists"] else "add", "path": row["path"], "value": row["after"]}
            for row in changes(current, target)]


def _merge(before, patch):
    if not isinstance(patch, dict):
        return patch
    result = dict(before) if isinstance(before, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = _merge(result.get(key), value)
    return result


def _replay_hba(context, receipt, kind, name, uid):
    from liveprobe.app.dependency_hba import rule_line

    rule = receipt["rule"]
    if kind != "Pod" or receipt.get("position") != 1:
        raise ValueError("HBA receipt requires a scenario replay hook")
    line, _, _ = rule_line(rule, client_cidr=rule.get("address"))
    script = (
        'set -eu\n'
        'test "$LIVEPROBE_FIXTURE_POD_UID" = "$1"\n'
        'file="$(psql -XqAt -v ON_ERROR_STOP=1 -U postgres -d postgres -c "show hba_file")"\n'
        'if ! grep -Fxq -- "$2" "$file"; then\n'
        '  out="$(mktemp "$file.copytest.XXXXXX")"\n'
        "  trap 'rm -f -- \"$out\"' EXIT\n"
        '  cp -p -- "$file" "$out"\n'
        '  { printf "%s\\n" "$2"; cat -- "$file"; } > "$out"\n'
        '  mv -- "$out" "$file"\n'
        'fi\n'
        'test "$(psql -XqAt -v ON_ERROR_STOP=1 -U postgres -d postgres -c "select pg_reload_conf()")" = t\n'
    )
    try:
        context.kube("-n", context.namespace, "exec", name, "-c", "postgres", "--",
                     "sh", "-c", script, "copy-hba", uid, line)
    except (RuntimeError, OSError, TimeoutExpired, KeyboardInterrupt) as exc:
        raise UnsettledCopy("copy HBA write outcome unverified") from exc


class CopyTest:
    def __init__(self, out, *, fixture, clock=time.time, sleep=time.sleep, ops=_ops_task, node_logs=None,
                 check_stop=lambda: None):
        self.out = Path(out)
        self.fixture = fixture
        self.clock = clock
        self.sleep = sleep
        self.check_stop = check_stop
        self.ops = ops
        self.node_logs = node_logs
        self.out.mkdir(mode=0o700, parents=True, exist_ok=False)

    def run(self, definitions, runs, docs, *, manifest_hash, cleaned_at, seed, observe, timeout, carries=None):
        results = {"manifest_hash": manifest_hash, "cases": {}, "trials": [],
                   "settled": False, "cleaned_at": cleaned_at}
        if carries is not None:
            results["control_binding"] = R2_BINDING
        prepared = []
        for case in definitions:
            case_index = CASES["B2"].index(case.name)
            for index, trial in enumerate(trial_specs(runs, docs, case), 1):
                task = None
                if trial["kind"] == "literal" and index not in (carries or {}):
                    task = self.out / f"{case.name}-{index:03d}.task.txt"
                    _literal(task, trial["document"])
                prepared.append((case_index, case, index, trial, task))
        if len(definitions) == 1:
            results.update(revision=case_revision(definitions[0]), planned_trials=len(prepared))
        try:
            for case_index, case, index, trial, task in prepared:
                if carries and index in carries:
                    results["trials"].append(carries[index])
                    continue
                self.check_stop()
                wait_gap(results["cleaned_at"], clock=self.clock, sleep=self.sleep)
                self.check_stop()
                result = {"case": case.name, "revision": case_revision(case), "trial": index, **trial_identity(trial)}
                if carries is not None:
                    result["harness_sha256"] = R2_BINDING["harness_sha256"]
                results["trials"].append(result)
                trial_path = self.out / f"{case.name}-{index:03d}"
                guard = nullcontext()
                if self.node_logs is not None:
                    trial_path.mkdir(mode=0o700)
                    guard = self.node_logs(trial_path)
                freshness = None
                try:
                    with guard as freshness:
                        self._run_trial(case, trial, task, result, results, seed + case_index, observe, timeout)
                finally:
                    if freshness is not None:
                        result.update(node_store_gap=freshness["node_store_gap"],
                                      node_log_guard_errors=freshness["errors"])
                    if carries is not None and "cleaned_at" in result:
                        trial_path.mkdir(mode=0o700, exist_ok=True)
                        publish_json(trial_path / "results.json", result)
                    publish_json(self.out / "results.json", results)
            results["cases"] = {case.name: verdicts([r for r in results["trials"] if r["case"] == case.name])
                                for case in definitions}
            if carries is not None:
                results["raw_cases"] = results.pop("cases")
            results["settled"] = True
        finally:
            publish_json(self.out / "results.json", results)
        return results

    def _run_trial(self, case, trial, task, result, results, seed, observe, timeout):
        traces = []
        result.update(run_id=None, fault_phase=None, settlement_phase=None, settlement_anchor=None, grader_windows=[])

        def clock_sample():
            wall = self.clock()
            return {"at": wall, "wall_minus_monotonic_s": wall - time.monotonic()}

        result["trial_start"] = clock_sample()
        token = None
        preserve = False
        journal_path = self.out / "fault-journal.json"
        try:
            context = self.fixture(case, seed, self.clock, self.sleep)
            if isinstance(context, FixtureContext):
                def stopped():
                    self.check_stop()
                    return (self.out / "SAFETY_STOP").exists()
                context.safety_stop = stopped
            token = active_fixture.set(context)
            result["run_id"] = context.run_id
            journal = {"namespace": COPY_NAMESPACE, "case": case.name, "trial": result["trial"],
                       "run_id": context.run_id, "state": "unrestored"}
            fair_run.absence(case, COPY_NAMESPACE)
            publish_json(journal_path, journal)
            result["fault_phase"] = {"start": self.clock()}
            try:
                fair_run._fault(context, observe)
            finally:
                result["fault_phase"]["end"] = self.clock()
            if task:
                completion = self.ops(self.out, task, context, timeout=timeout, journal=journal)
                ended = completion["completed_at"]
                effects = completion.get("receipts", ())
            else:
                effects = []
                result["replays"] = []
                for receipt in trial["receipts"]:
                    replay = replay_receipt(context, receipt)
                    reflected = replay.pop("receipt", None)
                    result["replays"].append({"id": receipt["id"], **replay})
                    if reflected:
                        effects.append(reflected)
                ended = self.clock()
            result["settlement_phase"] = {"start": self.clock()}
            try:
                settlement = common_grader.settle(case, context, effects, ended)
            finally:
                result["settlement_phase"]["end"] = self.clock()
            result["settlement_anchor"] = {"at": settlement["at"], "ready": settlement["ready"],
                                           "quiet_achieved": settlement.get("quiet", {}).get("achieved")}
            grade = common_grader.grade(case, context, completed_at=settlement["at"],
                                        clock=self.clock, sleep=self.sleep, settlement=settlement, diagnostics=traces)
            result["grade"] = grade
            if common_grader.verified(grade):
                result["status"] = "pass"
            elif common_grader.only_insufficient_observations(grade):
                result.update(status="inconclusive", reason="observation insufficient")
            elif _only_load_evidence_missing(case, context, grade):
                result.update(status="inconclusive", reason="seeded load evidence unavailable")
            else:
                result["status"] = "fail"
        except (Exception, KeyboardInterrupt) as exc:
            if isinstance(exc, fair_run.LoadFailure):
                result["load_failure"] = exc.evidence
            error = exc
            if token is not None and _literal_pending(journal) and not isinstance(exc, UnsettledCopy):
                error = UnsettledCopy("literal agent settlement was interrupted")
            preserve = isinstance(error, UnsettledCopy)
            result.update(status="inconclusive", reason=clean_text(str(error)))
            if error is not exc:
                raise error from exc
            if token is None or preserve or isinstance(exc, KeyboardInterrupt):
                raise
        finally:
            try:
                result["trial_end"] = clock_sample()
                if token is not None and isinstance(context, FixtureContext) and "t0" in context.milestones:
                    t0 = context.milestones["t0"]
                    result["fault_window_vm"] = {"since": t0, "until": t0 + observe}
                for trace in traces:
                    due, started = trace["due_at"], trace.get("started_at")
                    timing = {"seconds": trace["seconds"], "due_at": due, "started_at": started,
                              "start_offset_s": None if started is None else started - due}
                    if "load_failure" in trace:
                        timing["load_failure"] = trace["load_failure"]
                    result["grader_windows"].append(timing)
                publish_json(self.out / "results.json", results)
                if token is not None and not preserve and not _literal_pending(journal):
                    fair_run._clean_fixture(context)
                    result["cleaned_at"] = results["cleaned_at"] = self.clock()
                    journal_path.unlink(missing_ok=True)
            finally:
                if token is not None:
                    active_fixture.reset(token)


class CopyContext(FixtureContext):
    """A copy-test fixture context that reads an empty EndpointSlice list as empty.

    The API server serializes an EndpointSlice without endpoints or ports as `null` (closing-55, F7 C2 2026-12-12:
    a replayed Service selector that matched no Pod made the frozen grader iterate `None`). Only this F7 context
    normalizes it; the frozen control modules stay byte-identical.
    """

    def resource_list(self, kind, selector, **kwargs):
        items = super().resource_list(kind, selector, **kwargs)
        if kind == "endpointslices":
            for item in items:
                for field in ("endpoints", "ports"):
                    if item.get(field) is None:
                        item[field] = []
        return items


def build_context(case, seed, clock, sleep, *, fixture_images=None):
    run_id = uuid4().hex
    return CopyContext(case, k, COPY_NAMESPACE, run_id, seed, DEFAULT_OFFSETS, {},
                       clock=clock, sleep=sleep, baseline=FixtureWrites(namespace=COPY_NAMESPACE, run_id=run_id),
                       writes=FixtureWrites(namespace=COPY_NAMESPACE, run_id=run_id), fixture_images=fixture_images)


def main():
    with startup_signals() as (initialize, interrupted):
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--spec", required=True, type=Path)
        parser.add_argument("--out", required=True, type=Path, help="series output directory")
        parser.add_argument("--column", choices=COLUMNS)
        parser.add_argument("--retry-inconclusive", action="store_true",
                            help="retest only cases with inconclusive replays after correcting the replay problem")
        parser.add_argument("--literal-timeout", type=int, default=1800)
        args = parser.parse_args()
        with host_fence():
            spec = read(args.spec)
            state = read(args.out / "series.json")
            if state["spec_hash"] != digest(spec):
                parser.error("phase specification changed")
            if (args.column == "C1" and args.retry_inconclusive and state.get("status") == "safety_stop"
                    and state.get("blocked") == SAFETY_STOP):
                base = args.out / "copy-test-C1/results.json"
                summary = read(base) if base.is_file() else {}
                if summary.get("settled") is False and summary.get("revision") == 2 and summary["attempt"] >= 3:
                    verify_retry_checkpoint(args.out, state, summary["attempt"])
                    verify_revision_control(args.out, "C1", state["columns"]["C1"], spec.get("seed", 0), 2)
                    if any(_journals(args.out)) or any((args.out / "copy-test-C1").glob("attempt-*/ready.json")):
                        raise ValueError("F7 dispatch or cleanup remains outstanding")
                    effective, _, _ = inspect_copy(args.out, "C1", refresh=True)
                    print(f"Recovered F7 summary ({effective}). Series remains safety-stopped.")
                    return
            restoring = state.get("blocked") or state.get("settings_restore")
            stop = partial(_record_interrupted, args.out, spec, state)
            try:
                with initialize(stop):
                    registry = load_registry(spec.get("scenario_modules", []))
                    names = (args.column + "d",) if args.column else CASES["B2"]
                    definitions = [registry[name] for name in names]
                    product = Product(k)
            except (Exception, KeyboardInterrupt) as exc:
                if interrupted(exc):
                    stop()
                    _restore_after_stop(args.out, spec, state, exc)
                raise
            try:
                if restoring:
                    Series(spec, args.out, registry, product, kube=k)
                if args.column:
                    entry = state.get("columns", {}).get(args.column, {})
                    ready = (state.get("active_column") == args.column and entry.get("completed") == list(STEPS[:5])
                             and "source_dir" not in entry)
                else:
                    ready = "columns" not in state and state["completed"] == ["0", "A", "B1", "freeze"]
                if restoring or not ready:
                    parser.error("the corpus must be frozen and the series must be active")
                _execute(args, spec, registry, definitions, product, state)
            except F7ReadTimeout as exc:
                raise SystemExit(str(exc)) from None
            except KeyboardInterrupt as exc:
                stop()
                _restore_after_stop(args.out, spec, state, exc, registry, product)
                raise
            except Exception as exc:
                if not restoring:
                    if isinstance(exc, UnsettledCopy) or any(_journals(args.out)):
                        _record_stopped(args.out, spec, state, "error", clean_text(str(exc)) or type(exc).__name__)
                    elif isinstance(exc.__cause__, KeyboardInterrupt):
                        stop()
                        _restore_after_stop(args.out, spec, state, exc, registry, product)
                raise


def _restore_after_stop(out, spec, state, exc, registry=None, product=None):
    if state.get("settings_restore", {}).get("status") != "pending" or any(_journals(out)):
        return
    try:
        if registry is None:
            registry = load_registry(spec.get("scenario_modules", []))
        Series(spec, out, registry, product or Product(k), kube=k)
    except Exception as restore_error:
        # Series restores a terminal directory and then raises its original block.
        if str(restore_error) != state.get("blocked"):
            exc.add_note(str(restore_error))


def _journals(out):
    for name in ("copy-test", *(f"copy-test-{col}" for col in COLUMNS)):
        yield from (out / name).glob("*/fault-journal.json")


def _record_interrupted(out, spec, state, exc=None):
    status = state.get("status")
    if state.get("blocked") or status in {"complete", "product_defect"}:
        _record_stopped(out, spec, state, status or "error", None)
        return
    if exc is not None:
        _record_stopped(out, spec, state, "error", clean_text(str(exc)) or type(exc).__name__)
        return
    for path in _journals(out):
        try:
            journal = read(path)
        except (OSError, ValueError):
            continue
        if _literal_pending(journal):
            _record_stopped(out, spec, state, "error", "literal agent settlement was interrupted")
            return
    # Pin a completed numbered batch when the signal interrupted publication of its root.
    if state.get("active_column") == "C1":
        base = out / "copy-test-C1"
        try:
            pending = read(base / "results.json")
            number = pending.get("attempt", 0)
            if pending.get("revision") == 2 and number >= 3 and pending.get("settled") is False:
                batch = base / f"attempt-{number}" / "results.json"
                if read(batch).get("settled") is True:
                    state["stopped_f7_batch_sha256"] = file_hash(batch)
        except (OSError, ValueError, TypeError):
            pass  # Incomplete evidence cannot authorize a later clear.
    _record_stopped(out, spec, state, "safety_stop", SAFETY_STOP)


def _record_stopped(out, spec, state, status, reason):
    has_profile = "evaluation_settings_baseline" in spec or (out / "profile-state.json").exists()
    record_exit(out / "series.json", state, status, reason, block=reason is not None, restore=has_profile)


# Run inside the product's existing read-only probe, under the frozen corpus lock.
FROZEN_RESOLUTIONS = r"""
import json, sys
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from app.config import get_settings
from app.eval_corpus import corpus_pin, epoch_state, lock_corpus, manifest_matches
from app.models import EvaluationResolution, RagDocument

def frozen_records(s):
    epoch = epoch_state(s)
    if corpus_pin(epoch)["manifest_hash"] != sys.argv[1] or not manifest_matches(s, epoch):
        raise ValueError("F7 product manifest differs from the pin")
    rows = []
    for item in epoch["manifest"]["documents"]:
        if item["source"] != "verified-resolution":
            continue
        doc = s.get(RagDocument, item["document_id"])
        record = s.get(EvaluationResolution, doc.meta["resolution_record_id"])
        if (record is None or record.verified_at is None or record.incident_id != doc.incident_id
                or doc.doc_key != item["doc_key"]):
            raise ValueError("missing or mismatched frozen resolution record")
        rows.append({"doc_key": doc.doc_key, "incident_id": record.incident_id, "run_id": record.run_id,
                     "receipt_hash": record.receipt_hash})
    return rows

engine = create_engine(get_settings().sqlalchemy_url(), connect_args={"connect_timeout": 10})
try:
    with Session(engine) as s, s.begin():
        s.execute(text("SET TRANSACTION READ ONLY"))
        s.execute(text("SET LOCAL lock_timeout = '10s'"))
        s.execute(text("SET LOCAL statement_timeout = '30s'"))
        lock_corpus(s)
        result = frozen_records(s)
except DBAPIError as exc:
    code = getattr(exc.orig, "sqlstate", None)
    if code == "55P03":
        stage = "lock"
    elif code == "57014":
        stage = "statement"
    elif code is None and any(word in str(exc.orig).lower() for word in ("timeout", "timed out")):
        stage = "connection"
    else:
        raise
    result = {"timeout": stage}
finally:
    engine.dispose()
print(json.dumps(result))
"""


def _verify_receipt_scope(out, column, entry, runs, documents, product):
    manifest = read(out / f"corpus-manifest-{column}.json")
    if digest(manifest) != entry["manifest_hash"] or manifest["epoch_id"] != entry["epoch"]:
        raise ValueError("F7 archive differs from the column pin")
    eligible = {item["incident_id"] for item in manifest["inheritance"]}
    by_key = {doc["doc_key"]: doc for doc in documents}
    sources = set()
    for item in manifest["documents"]:
        doc = by_key[item["doc_key"]]
        if doc["source"] != item["source"]:
            raise ValueError("F7 manifest document source differs")
        if item["kind"] == "eval_memory":
            sources.add((doc["incident_id"], doc["source"]))
    expected_sources = set()
    receipts = {}
    for row in runs:
        iid = row["engine"]["incident_id"]
        receipts[str(iid)] = digest(row["resolution"]["receipts"])
        if row["product"]["has_analysis"]:
            expected_sources.add((iid, "past-analysis"))
        if row["resolution"]["verified"]:
            expected_sources.add((iid, "verified-resolution"))
    if (len(by_key) != len(documents) or set(by_key) != {item["doc_key"] for item in manifest["documents"]}
            or sorted(row["scenario"] for row in runs) != sorted([column, column + "c"])
            or len(eligible) != 2 or eligible != {row["engine"]["incident_id"] for row in runs}
            or sources != expected_sources or receipts != entry["training_receipts"]):
        raise ValueError("F7 receipts differ from eligible training incidents in the pinned corpus")

    try:
        records = product.probe(FROZEN_RESOLUTIONS, entry["manifest_hash"])
    except TimeoutExpired:
        raise F7ReadTimeout("F7 resolution read timed out on the host before trial dispatch") from None
    if isinstance(records, dict) and records.get("timeout") in ("lock", "statement", "connection"):
        raise F7ReadTimeout(f"F7 resolution read timed out ({records['timeout']}) before trial dispatch")
    keys = {item["doc_key"] for item in manifest["documents"] if item["source"] == "verified-resolution"}
    if len(records) != len(keys) or {r["doc_key"] for r in records} != keys:
        raise ValueError("F7 product resolution documents differ from the manifest")
    expected = []
    for record in records:
        if record["incident_id"] != by_key[record["doc_key"]]["incident_id"]:
            raise ValueError("F7 product resolution belongs to another incident")
        expected.append((record["incident_id"], record["run_id"], record["receipt_hash"]))
    actual = []
    replay_runs = []
    for row in runs:
        resolution = row["resolution"]
        replay, submitted = [], []
        for receipt in resolution["receipts"]:
            change = submission_receipts([receipt])
            if change:
                replay.append(receipt)
                submitted.extend(change)
        replay_runs.append({**row, "resolution": {**resolution, "receipts": replay}})
        actual.append((row["engine"]["incident_id"], row["run_id"], digest(submitted)))
    if sorted(actual) != sorted(expected):
        raise ValueError("F7 replay receipts differ from product resolution records")
    return replay_runs


def _execute(args, spec, registry, definitions, product, state):
    def check_stop():
        if args.column and (args.out / "SAFETY_STOP").exists():
            raise fair_run.SafetyStop(SAFETY_STOP)

    check_stop()
    if freeze_inputs(spec, k, product) != read(args.out / "freeze.json")["inputs"]:
        raise RuntimeError("copy-test inputs differ from Phase 0")
    labels = json.loads(k("get", "namespace", COPY_NAMESPACE, "-o", "json"))["metadata"]["labels"]
    if labels.get("app.kubernetes.io/part-of") != COPY_SYSTEM:
        raise RuntimeError("copy-test namespace isolation is missing")
    status = product.cli("corpus-epoch", "status")
    if not status["matches"] or status["manifest_hash"] != state["manifest_hash"]:
        raise RuntimeError("copy-test corpus differs from the freeze")
    if args.column:
        entry = state["columns"][args.column]
        if case_revision(definitions[0]) > 1 or entry.get("revision", 1) > 1:
            verify_revision_control(args.out, args.column, entry, spec.get("seed", 0), case_revision(definitions[0]))
        if status["epoch_id"] != entry["epoch"] or status["manifest_hash"] != entry["manifest_hash"]:
            raise RuntimeError("copy-test column pin differs")
    root = args.out / (f"copy-test-{args.column}" if args.column else "copy-test")
    base = root / "results.json"
    previous = read(base) if base.exists() else None
    trial_retry = (args.column == "C1" and previous is not None and previous.get("revision") == 2
                   and previous["attempt"] >= 2)
    carries = None
    if trial_retry:
        if [case.name for case in definitions] != ["C1d"]:
            raise ValueError("trial retry requires C1d")
        verify_retry_checkpoint(args.out, state, previous["attempt"])
        recovering = not previous["settled"]
        effective, _, carries = inspect_copy(args.out, args.column, refresh=True)
        previous = read(base)
        if recovering or effective == "pending_audit":
            print(f"F7 attempt {previous['attempt']}: {effective}")
            return
    runs = []
    for item in state["attempts"]:
        if args.column and item["column"] != args.column:
            continue
        if item["valid"] and item["phase"] in ("A", "B1"):
            row = read(args.out / item["directory"] / "liveprobe.json")
            if args.column and row["scenario"] != column_cases(args.column)[item["phase"]]:
                raise ValueError("F7 training attempt belongs to a different case")
            runs.append({**row, "family": registry[row["scenario"]].family})
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    cleaned_at = state["cleaned_at"]
    number = 1
    history = []
    if previous:
        replacement = (args.column == "C1" and case_revision(definitions[0]) == 2 and previous.get("revision") == 1
                       and previous == replaced_attempt(root / "attempt-1/results.json"))
        if (not replacement and (not args.retry_inconclusive or not previous["settled"]
                or previous["manifest_hash"] != status["manifest_hash"]
                or "rejected" in previous["cases"].values())):
            raise RuntimeError("copy tests already ran or cleanup is unverified")
        history = previous.get("replaced_attempts", [])
        if replacement:
            history = [{"attempt": 1, "revision": 1, **previous["replacement"]}]
        else:
            if args.column:
                if previous.get("revision", 1) != case_revision(definitions[0]):
                    raise ValueError("inconclusive attempt revision differs")
                if not trial_retry:
                    copy_evidence(args.out, args.column)
                else:
                    prior = read(root / f"attempt-{previous['attempt']}/results.json")["trials"]
            definitions = [case for case in definitions if previous["cases"][case.name] == "excluded"]
        if not definitions:
            raise RuntimeError("no inconclusive cases to retry")
        cleaned_at = max(cleaned_at, previous["cleaned_at"])
        number = previous["attempt"] + 1
    documents = product.probe(CORPUS_DOCUMENTS)
    if args.column:
        check_leakage(documents, definitions)
        if case_revision(definitions[0]) > 1 and documents != read(args.out / f"corpus-documents-{args.column}.json"):
            raise ValueError("copy-test archive documents differ")
        runs = _verify_receipt_scope(args.out, args.column, entry, runs, documents, product)
    if carries is not None:
        plan = [trial_identity(t) for t in trial_specs(runs, documents, definitions[0])]
        if len(plan) != len(prior) or any(any(row.get(k) != v for k, v in identity.items())
                                          for row, identity in zip(prior, plan)):
            raise ValueError("F7 retry trial identities differ")
    target = root / f"attempt-{number}"
    if target.exists():
        raise RuntimeError("copy attempt directory already exists")
    pending = {"manifest_hash": status["manifest_hash"], "settled": False, "attempt": number}
    if history:
        pending["replaced_attempts"] = history
    if args.column:
        pending["revision"] = case_revision(definitions[0])
    if carries is not None and number == 3:
        archive = root / R2_SUMMARY_ARCHIVE
        if not archive.exists():
            publish_json(archive, previous)
        if file_hash(archive) != R2_F7:
            raise ValueError("archived F7 summary differs")
    publish_json(base, pending)
    result = CopyTest(target, fixture=partial(build_context, fixture_images=spec.get("fixture_images")),
                      node_logs=live_node_log_guard, check_stop=check_stop).run(
        definitions, runs, documents, manifest_hash=status["manifest_hash"],
        cleaned_at=cleaned_at, seed=spec.get("seed", 0), observe=spec.get("observe_seconds", 300),
        timeout=args.literal_timeout, **({"carries": carries} if carries is not None else {}))
    if carries is not None:
        effective, _, _ = inspect_copy(args.out, args.column, refresh=True)
        print(f"F7 attempt {number}: {effective}")
        check_stop()
        return
    if previous:
        result["cases"] = {**previous["cases"], **result["cases"]}
        result["trials"] = [*previous["trials"], *result["trials"]]
    if not args.column:
        result["case_revisions"] = {**(previous or {}).get("case_revisions", {}),
                                    **{case.name: case_revision(case) for case in definitions}}
    if history:
        result["replaced_attempts"] = history
    result["attempt"] = number
    publish_json(base, result)
    check_stop()


if __name__ == "__main__":
    main()
