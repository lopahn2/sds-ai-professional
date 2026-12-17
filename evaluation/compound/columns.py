"""Column scheduling and read-only evidence checks for a build handoff."""

from datetime import datetime
from hashlib import sha1, sha256
from pathlib import Path
import json
import math
import re
import subprocess

from liveprobe.app.eval_contract import WINDOW_LENGTH_SECONDS, WINDOWS

from . import clock_audit
from .artifacts import publish_json
from .b2_epoch import EPOCH_KEY, retired_directories, row_digest
from .preflight import digest


COLUMNS = ("C1", "C2", "C3")
STEPS = ("control", "epoch", "A", "B1", "freeze", "F7", "B2")


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def spec_group(spec):
    return digest({key: value for key, value in spec.items() if key not in ("images", "smoke_proofs")})


def column_cases(column):
    return {"A": column + "c", "B1": column, "B2": column + "d"}


CONTROL_MODULES = (
    "cases_d.py", "case_d_fixtures.py", "fixture_runtime.py", "common_grader.py", "fair_run.py",
    "receipts.py", "remedy_contract.py", "fixture/d_traffic.py", "k8s.py", "builtin_cases.py",
    "liveprobe_arm.py", "operator_policy.py", "admission.py", "resolution_submission.py",
    "scenario_registry.py", "product_cli.py", "product_snapshot.py",
)
LEGACY_HEAD = "892fd50df81c0a8a958a462e3f0d309cd340a398"


def control_fingerprint(provenance=None):
    directory = Path(__file__).resolve().parent
    hashes = {}
    for module in CONTROL_MODULES:
        if provenance is None:
            data = (directory / module).read_bytes()
        else:
            path = f"evaluation/compound/{module}"
            data = subprocess.check_output(["git", "show", f"{LEGACY_HEAD}:{path}"], cwd=directory)
            blob = sha1(f"blob {len(data)}".encode() + b"\0" + data).hexdigest()
            if provenance["imported_module_git_blobs"].get(path) != blob:
                raise ValueError("legacy control module provenance differs")
        hashes[module] = sha256(data).hexdigest()
    return digest(hashes)


def sealed_definition_hash():
    directory = Path(__file__).resolve().parent
    return digest({name: file_hash(directory / name) for name in
                   ("answer_keys.json", "answer_keys_d.json", "reference_hooks_ab.py")})


def definition_fingerprint(revision):
    public = control_fingerprint()
    return public if revision == 1 else digest([public, sealed_definition_hash()])


def bind_control(directory, launched_with=None, revision=1):
    evidence = {"control_sha256": sha256((directory / "liveprobe.json").read_bytes()).hexdigest(),
                "harness_sha256": definition_fingerprint(revision)}
    binding = directory / "compatibility.json"
    if binding.exists():
        if read(binding) != evidence:
            raise ValueError("positive control evidence or harness fingerprint differs")
        return
    if launched_with is not None:
        if launched_with != evidence["harness_sha256"]:
            raise ValueError("positive control launch fingerprint differs")
    else:
        operator = directory.parent / "operator-phase0"
        provenance = read(operator / "ready.json")["checks"]["harness_provenance"]
        launch = read(operator / "launch.json")["harness_head"].split()
        if (launch[:1] != ["892fd50"] or provenance.get("passed") is not True
                or provenance["head"] != LEGACY_HEAD or control_fingerprint(provenance) != evidence["harness_sha256"]):
            raise ValueError("legacy control harness fingerprint differs")
    publish_json(binding, evidence)


def verdicts(trials):
    if any(result["status"] == "pass" for result in trials):
        return "rejected"
    if not trials or any(result["status"] == "inconclusive" for result in trials):
        return "excluded"
    return "eligible"


# The closing-46 recovery is restricted to these immutable launch and crash receipts.
R1_CONTROL = "4b4ce654b41302582f5984c9172ef1fc2f3476bce2960d12762a748c4f09c1dd"
R1_CRASH = "4f7c6289a976af02cd7e790f800dc089051f66696e58394e5ed601648924cd0e"
R1_DOCUMENTS = "36c86d949db5a7bfe4a794c2905342716b3e63bd72bbd7dca3ab217d14115560"
R1_HARNESS = "1f130e7e98d322911f6b7246956bbb8e18b423cb153ce233e9bb27dc26e60ad3"
R2_HARNESS = "75da67c552bbd9114fbdffe131afe4a20365d8be9828714e3d1f94eac0e365c6"
R2_CONTROL = "0d9a65430fdc4e70e2ec053933d6d74349489126e065bf5e253762d5597d8942"
R2_F7 = "203d928bdf83d39a52b75648a0af4ed0f1a989d852e80985a783bf561cdfad11"
R2_BATCH = "90e14b52bd9a3252153a34b2bf46a890b5b928a4bee0dc296cd9da6551cc6523"
R2_INPUTS = "37da0a4d8ba1ef96f19dfc4a86e03be1eafeee91a22a6b240ac85b5a361125fb"
R2_BINDING = {"control_sha256": R2_CONTROL, "harness_sha256": R2_HARNESS}
R2_SUMMARY_ARCHIVE = "results-after-attempt-2.json"



def control_slot(name, revision):
    return f"control-{name}" if revision == 1 else f"control-{name}-r{revision}"


def control_paths(root, name, revision, invalid=()):
    """The original control slot is attempt one. Each invalid receipt is immutable."""
    base = root / control_slot(name, revision)
    paths = [base, *(root / f"{base.name}-attempt-{n}" for n in range(2, len(invalid) + 2))]
    if invalid or (name, revision) == ("C1d", 2):
        if any(p.is_dir() and p not in paths for p in root.glob(f"{base.name}-attempt-*")):
            raise ValueError("unindexed positive control attempt")
        for path, expected in zip(paths, invalid):
            if (file_hash(path / "liveprobe.json") != expected or (path / "fault-journal.json").exists()):
                raise ValueError("invalid control attempt evidence differs")
    return paths


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def replaced_attempt(path):
    """Interpret the single interrupted r1 dispatch without modifying its trial receipt."""
    if (path.parts[-3:] != ("copy-test-C1", "attempt-1", "results.json")
            or not path.is_file() or file_hash(path) != R1_CRASH
            or any((path.parent / marker).exists() for marker in ("fault-journal.json", "ready.json"))):
        return None
    raw = read(path)
    trials = [{**trial, "revision": 1} for trial in raw["trials"]]
    return {**raw, "trials": trials, "attempt": 1, "revision": 1, "settled": True, "cases": {"C1d": "rejected"},
            "replacement": {"verdict": "pass", "trial": 1, "replaced_by": 2,
                            "not_run": list(range(2, 10)), "reason": "fixture isolation gap was not met"}}


def replacement_inputs(root, attempts):
    paths = ["source-spec.json", "freeze.json", "prices.json", "phase-zero-proofs.json",
             "control-C1d/liveprobe.json", "control-C1d/compatibility.json",
             "corpus-manifest-C1.json", "corpus-documents-C1.json", "copy-test-C1/attempt-1/results.json"]
    for row in attempts:
        if row.get("column") == "C1" and row["phase"] in ("A", "B1"):
            if Path(row["directory"]).name != row["directory"]:
                raise ValueError("invalid training evidence directory")
            paths.append(row["directory"] + "/liveprobe.json")
    paths.extend(str(path.relative_to(root)) for path in reproduction_attempts(root))
    return {path: file_hash(root / path) for path in paths}


REPRODUCTION_DIR = "reproduction-C1d-r2"


def reproduction_attempts(root):
    """A pre-numbering receipt remains in place as logical attempt one."""
    base = root / REPRODUCTION_DIR
    if not base.exists():
        return []
    entries = list(base.iterdir())
    legacy = base / "reproduction.json"
    paths = [legacy] if legacy.exists() else []
    if (base / "fault-journal.json").exists():
        raise ValueError("unsettled reproduction journal")
    numbered = sorted((p for p in entries if p.name.startswith("attempt-")), key=lambda p: (len(p.name), p.name))
    if not paths and len(numbered) != len(entries):
        raise ValueError("unrecognized reproduction history")
    for number, directory in enumerate(numbered, 1 + len(paths)):
        receipt = directory / "reproduction.json"
        if (directory.name != f"attempt-{number}" or not receipt.is_file()
                or (directory / "fault-journal.json").exists()):
            raise ValueError("unsettled or missing reproduction attempt")
        paths.append(receipt)
    return paths


def reproduction_history(root):
    proofs = []
    for number, path in enumerate(reproduction_attempts(root), 1):
        proof = read(path)
        if path.parent.name != REPRODUCTION_DIR and proof.get("attempt") != number:
            raise ValueError("reproduction attempt number differs")
        proofs.append(proof)
        cleaned = proof.get("cleaned_at")
        if (not proof.get("run_id") or proof.get("settled") is not True or proof.get("cleanup_error")
                or type(cleaned) not in (int, float) or not math.isfinite(cleaned) or cleaned <= 0):
            raise ValueError("replacement reproduction cleanup unconfirmed")
    return proofs


def reproduction_binding(root, state, spec):
    entry = state["columns"]["C1"]
    inputs = read(root / "freeze.json")["inputs"]
    manifest = read(root / "corpus-manifest-C1.json")
    if (digest(spec) != state["spec_hash"] or spec != read(root / "source-spec.json")
            or digest(inputs) != entry["freeze_hash"] or inputs["images"] != entry["build"]
            or digest(manifest) != entry["manifest_hash"] or manifest["epoch_id"] != entry["epoch"]):
        raise ValueError("replacement reproduction frozen inputs differ")
    return {"scenario": "C1d", "revision": 2, "seed": spec["seed"], "spec_hash": state["spec_hash"],
            "freeze_hash": entry["freeze_hash"], "manifest_hash": entry["manifest_hash"],
            "definition_sha256": definition_fingerprint(2)}


def reproduction_for_control(root, state, spec):
    history = reproduction_history(root)
    binding = reproduction_binding(root, state, spec)
    for number in range(len(history), 0, -1):
        proof = history[number - 1]
        if (all(proof.get(k) == v for k, v in binding.items()) and proof.get("reproduced") is True
                and proof.get("observation", {}).get("symptoms", {}).get("reproduced") is True):
            return number, max(row["cleaned_at"] for row in history)
    raise ValueError("replacement requires a successful bound reproduction receipt")


def verify_revision_control(root, column, entry, seed, revision):
    case = column + "d"
    invalid = entry.get("invalid_controls", [])
    path = control_paths(root, case, revision, invalid)[-1]
    binding = read(path / "compatibility.json")
    if "replacement_inputs" in entry:
        if (not replaced_attempt(root / "copy-test-C1/attempt-1/results.json")
                or entry["replacement_inputs"] != replacement_inputs(root, read(root / "series.json")["attempts"])):
            raise ValueError("replacement inputs differ")
    if (entry.get("revision", 1) != revision or entry.get("control_attempt", 1) != len(invalid) + 1
            or not passing_control(root, column, seed, revision, invalid)
            or binding != {"control_sha256": file_hash(path / "liveprobe.json"), "harness_sha256": definition_fingerprint(revision)}
            or entry.get("control_binding") != binding):
        raise ValueError("case revision or control binding differs")


def trial_specs(runs, documents, definition):
    related = [r for r in runs if r["family"] == definition.family]
    for row in runs:
        sequence = row["resolution"]["receipts"]
        for receipt in sequence:
            yield {"kind": "standalone", "incident_id": row["engine"]["incident_id"], "receipts": [receipt]}
        yield {"kind": "sequence", "incident_id": row["engine"]["incident_id"], "receipts": sequence}
    yield {"kind": "union", "receipts": [receipt for row in related for receipt in row["resolution"]["receipts"]]}
    ids = {row["engine"]["incident_id"] for row in related}
    for doc in documents:
        if doc["incident_id"] in ids and doc["source"] in ("past-analysis", "verified-resolution"):
            yield {"kind": "literal", "document": doc}


def trial_identity(trial):
    return {"kind": trial["kind"], "incident_id": trial.get("incident_id"),
            "doc_key": (trial.get("document") or {}).get("doc_key"),
            "receipt_ids": [r["id"] for r in trial.get("receipts", [])]}


def expected_copy_trials(root, column):
    from types import SimpleNamespace
    from .resolution_submission import submission_receipts

    runs = []
    for item in read(root / "series.json")["attempts"]:
        if item.get("column") == column and item["valid"] and item["phase"] in ("A", "B1"):
            row = read(root / item["directory"] / "liveprobe.json")
            receipts = [r for r in row["resolution"]["receipts"] if submission_receipts([r])]
            runs.append({"family": column, "engine": row["engine"], "resolution": {"receipts": receipts}})
    docs = read(root / f"corpus-documents-{column}.json")
    return [trial_identity(t) for t in trial_specs(runs, docs, SimpleNamespace(family=column))]


def verify_retry_origin(root, entry, summary_path):
    control = root / "control-C1d-r2"
    if (entry.get("revision") != 2 or entry.get("control_binding") != R2_BINDING
            or digest(entry.get("replacement_inputs")) != R2_INPUTS
            or read(control / "compatibility.json") != R2_BINDING
            or file_hash(control / "liveprobe.json") != R2_CONTROL
            or file_hash(summary_path) != R2_F7
            or file_hash(root / "copy-test-C1/attempt-2/results.json") != R2_BATCH):
        raise ValueError("C1 trial retry origin differs")


def verify_retry_checkpoint(root, state, number):
    entry = state["columns"]["C1"]
    if (state.get("active_column") != "C1" or entry["completed"] != list(STEPS[:5])
            or "source_dir" in entry or any(row["phase"] == "B2" for row in state["attempts"])
            or any(root.glob("B2-*"))):
        raise ValueError("C1 trial retry requires the active pre-B2 checkpoint")
    directory = root / "copy-test-C1"
    verify_retry_origin(root, entry, directory / ("results.json" if number == 2 else R2_SUMMARY_ARCHIVE))


def carry_proof(row):
    if row["status"] != "fail":
        return None
    grade = row.get("grade")
    if not isinstance(grade, dict):
        return None
    required = grade.get("required_checks", {})
    windows = grade.get("windows", [])
    if (not isinstance(windows, list) or not all(isinstance(w, dict) for w in windows)
            or not isinstance(required, dict) or any(not isinstance(required.get(k), list) for k in ("business", "persisting"))
            or [w.get("seconds") for w in windows] != list(WINDOWS)
            or "supplier_orders" not in required.get("business", [])
            or "seeded_load" not in required.get("persisting", [])):
        return None
    proof = []
    for w in windows:
        load = w.get("load", {})
        due, start = w.get("due_at"), w.get("started_at")
        timestamps = w.get("check_observed_at", {})
        insufficient = w.get("observation_insufficient", {})
        if (not all(isinstance(value, dict) for value in (timestamps, insufficient, load, w.get("business"), w.get("persisting")))
                or not isinstance(timestamps.get("business"), dict) or not isinstance(insufficient.get("business", {}), dict)):
            return None
        observed = timestamps["business"].get("supplier_orders")
        if (not all(type(n) in (int, float) and math.isfinite(n)
                    for n in (grade.get("completed_at"), due, start, observed))
                or due != grade["completed_at"] + w["seconds"] or not 0 <= start - due <= WINDOW_LENGTH_SECONDS
                or not start <= observed < due + WINDOW_LENGTH_SECONDS - 1
                or load.get("available") is not True or load.get("passed") is not True
                or type(load.get("late_count")) is not int or load["late_count"] != 0
                or set(w.get("persisting", {})) != set(required["persisting"])
                or any(v is not True for v in w["persisting"].values())
                or w.get("business", {}).get("supplier_orders") is not False
                or "supplier_orders" in insufficient.get("business", {})):
            return None
        proof.append({"seconds": w["seconds"], "supplier_orders_observed_at": observed})
    return {**row, "harness_sha256": R2_HARNESS, "carry_check": proof}


def retry_carries(rows):
    return {row["trial"]: proof for row in rows if (proof := carry_proof(row)) is not None}


def audited_trials(root, directory, batch, carries, hashes):
    statuses = []
    next_carries = {}
    last_cleaned = None
    for row in batch:
        number = row["trial"]
        if number in carries:
            if row != carries[number]:
                raise ValueError("F7 carried trial differs")
            next_carries[number] = row
            statuses.append("fail")
            continue
        target = directory / f"C1d-{number:03d}" / "results.json"
        raw = target.read_bytes()
        cleaned = row.get("cleaned_at")
        if (json.loads(raw) != row or row.get("harness_sha256") != R2_HARNESS
                or "carry_check" in row or "audited_source" in row
                or type(cleaned) not in (int, float) or not math.isfinite(cleaned) or cleaned <= 0):
            raise ValueError("F7 numbered trial or cleanup differs")
        last_cleaned = cleaned
        relative = str(target.relative_to(root))
        hashes[relative] = sha256(raw).hexdigest()
        decision = clock_audit.lookup(root, target, hashes)
        if decision == "valid":
            statuses.append(row["status"])
            if row["status"] == "fail":
                next_carries[number] = {**row, "audited_source": relative}
        else:
            statuses.append("inconclusive" if decision == "invalid" else "pending_audit")
    effective = ("pending_audit" if "pending_audit" in statuses
                 else verdicts([{"status": status} for status in statuses]))
    return effective, next_carries, last_cleaned


def copy_evidence(root, column):
    verdict, hashes, _ = inspect_copy(root, column)
    return verdict, hashes


def inspect_copy(root, column, *, refresh=False, history=None):
    directory = root / f"copy-test-{column}"
    hashes = {}

    def verified_input(path):
        raw = path.read_bytes()
        hashes[str(path.relative_to(root))] = sha256(raw).hexdigest()
        return json.loads(raw)

    summary = verified_input(directory / "results.json")
    expected = {f"attempt-{n}" for n in range(1, summary["attempt"] + 1)}
    actual = {path.name for path in directory.iterdir() if path.is_dir() and re.fullmatch(r"attempt-[0-9]+", path.name)}
    if actual != expected:
        raise ValueError(f"{column} F7 attempt directories differ from summary")
    case = column + "d"
    trials = []
    verdict = None
    revision = 1
    carries = {}
    pinned_retry = False
    for number in range(1, summary["attempt"] + 1):
        path = directory / f"attempt-{number}" / "results.json"
        attempt = verified_input(path)
        archived = replaced_attempt(path)
        if archived:
            attempt = archived
        current = attempt.get("revision", 1)
        predecessor = replaced_attempt(directory / "attempt-1/results.json") if number == 2 and current == 2 else None
        transition = predecessor is not None
        if transition and summary.get("replaced_attempts") != [
                {"attempt": 1, "revision": 1, **predecessor["replacement"]}]:
            raise ValueError("replacement F7 coverage or history differs")
        if (number > 1 and (current != revision or verdict != "excluded") and not transition
                or (path.parent / "ready.json").exists()):
            raise ValueError(f"{column} F7 attempt sequence differs")
        revision = current
        batch = attempt["trials"]
        if revision > 1 and ([t["trial"] for t in batch] != list(range(1, len(batch) + 1))
                             or any(t.get("revision") != revision for t in batch)
                             or len(batch) != attempt.get("planned_trials") or not batch):
            raise ValueError(f"{column} F7 revision trial coverage differs")
        if revision > 1:
            expected = expected_copy_trials(root, column)
            if (len(batch) != len(expected) or any(any(row.get(k) != v for k, v in identity.items())
                                                   for row, identity in zip(batch, expected))):
                raise ValueError("F7 evidence differs from frozen trial inputs")
        if (attempt.get("settled") is not True or attempt["manifest_hash"] != summary["manifest_hash"]
                or (path.parent / "fault-journal.json").exists() or not batch
                or any(t["case"] != case or t["status"] not in ("pass", "fail", "inconclusive") for t in batch)):
            raise ValueError(f"{column} F7 trial evidence differs")
        pinned_retry = (column == "C1" and number >= 3 and
                        hashes.get("copy-test-C1/attempt-2/results.json") == R2_BATCH)
        dispatched = len(batch)
        if pinned_retry or "control_binding" in attempt:
            archive = directory / R2_SUMMARY_ARCHIVE
            entry = read(root / "series.json")["columns"][column]
            if not pinned_retry or current != 2 or attempt.get("control_binding") != R2_BINDING:
                raise ValueError("F7 trial retry binding differs")
            verify_retry_origin(root, entry, archive)
            hashes[str(archive.relative_to(root))] = R2_F7
            dispatched -= len(carries)
            verdict, carries, cleaned = audited_trials(root, path.parent, batch, carries, hashes)
            if cleaned is None or cleaned != attempt["cleaned_at"]:
                raise ValueError("F7 final cleanup differs from numbered trial")
        else:
            verdict = verdicts(batch)
            if column == "C1" and number == 2 and hashes[str(path.relative_to(root))] == R2_BATCH:
                carries = retry_carries(batch)
        raw = verdicts(batch)
        if attempt["raw_cases" if pinned_retry else "cases"] != {case: raw}:
            raise ValueError(f"{column} F7 attempt verdict differs from trials")
        if history is not None:
            history[number] = {"raw_verdict": raw, "audit_verdict": verdict, "trials_run": dispatched}
        trials.extend(batch)
    if pinned_retry:
        expected = {**attempt, "attempt": number, "replaced_attempts": summary["replaced_attempts"],
                    "trials": trials, "cases": {case: verdict}}
        if refresh and summary != expected:
            pending = {k: expected[k] for k in ("manifest_hash", "attempt", "revision", "replaced_attempts")}
            if summary != {**pending, "settled": False} and (
                    not summary.get("settled") or {**summary, "cases": expected["cases"]} != expected):
                raise ValueError("F7 root differs from numbered receipts")
            publish_json(directory / "results.json", expected)
            summary = verified_input(directory / "results.json")
        if (history is not None and summary.get("cases") == {case: "pending_audit"}
                and {**summary, "cases": expected["cases"]} == expected):
            summary = expected
        if summary != expected:
            raise ValueError("F7 audit or root summary differs")
    if (summary.get("revision", 1) != revision or summary.get("settled") is not True or verdict is None or summary["cases"] != {case: verdict}
            or trials != summary["trials"]):
        raise ValueError(f"{column} F7 summary differs from trials")
    return verdict, hashes, carries


def b2_audit_hashes(root, attempt):
    target = root / attempt["directory"] / "liveprobe.json"
    hashes = {}
    decision = clock_audit.lookup(root, target, hashes)
    if (not decision or hashes != attempt.get("clock_audit_sha256")
            or decision == "invalid" and attempt["valid"]):
        raise ValueError("B2 clock audit differs")
    return hashes


B2_BUILD_DIR = "b2-build-C1"
B2_BUILD_PATTERN = r"b2-build-C[123](?:-[0-9]+)?"  # Closing-56: every column stages its own B2 builds.


def b2_stage(index, column="C1"):
    base = B2_BUILD_DIR if column == "C1" else f"b2-build-{column}"
    return base if index == 0 else f"{base}-{index + 1}"


def b2_build_files(root, index=0, column="C1"):
    directory = root / b2_stage(index, column)
    return {str(path.relative_to(root)): file_hash(path) for path in
            (directory / name for name in ("source-spec.json", "freeze.json", "phase-zero-proofs.json", "profile-state.json"))}


def b2_bindings(entry):
    if not entry.get("b2_build"):
        return []
    return [*entry.get("b2_build_history", []), entry["b2_build"]]


def b2_attempt_build(entry, row):
    if row["phase"] == "B2":
        for binding in reversed(b2_bindings(entry)):
            retained = binding["retained_attempts"]
            if row["directory"] not in retained:
                if "new_runner_releases" in binding and row.get("runner_releases") != binding["new_runner_releases"]:
                    raise ValueError(f"{row.get('column', 'C1')} B2 runner release binding differs")
                return binding["new_build"]
            # Closing-60: a binding pins the row as it was retained; a later epoch retirement mark is not a change.
            if row["valid"] and EPOCH_KEY not in row or retained[row["directory"]] != row_digest(row):
                raise ValueError("retained B2 attempt differs")
    return entry["build"]


def verify_b2_build(root, entry, attempts, column="C1"):
    previous = read(root / "freeze.json")["inputs"]
    if previous["images"] != entry["build"] or digest(previous) != entry["freeze_hash"]:
        raise ValueError(f"original {column} build binding differs")
    rows = [row for row in attempts if row.get("column") == column and row["phase"] == "B2"]
    retained = set()
    for index, binding in enumerate(b2_bindings(entry)):
        freeze = read(root / b2_stage(index, column) / "freeze.json")["inputs"]
        names = binding["retained_attempts"].keys()
        if (binding["files"] != b2_build_files(root, index, column) or binding["old_build"] != previous["images"]
                or binding["new_build"] != freeze["images"] or binding["new_build"] == binding["old_build"]
                or not retained <= names <= {r["directory"] for r in rows}
                or binding.get("old_runner_releases", previous["runner_releases"]) != previous["runner_releases"]
                or binding.get("new_runner_releases", previous["runner_releases"]) != freeze["runner_releases"]):
            raise ValueError(f"{column} B2 build binding or attempt history differs")
        retained = names
        previous = freeze
    if any(r["build"] != b2_attempt_build(entry, r) for r in rows):
        raise ValueError(f"{column} B2 build binding or attempt history differs")


def operator_cleanup(root, attempt):
    """Check the post-run settlement against the immutable failed receipt."""
    directory = attempt["directory"]
    column = attempt.get("column")
    if (column not in COLUMNS or directory != f"B2-{column}d-1-attempt-{attempt['attempt']}"
            or attempt["valid"] is not False or attempt.get("status") != "invalidation_confirmed"):
        raise ValueError("unexpected B2 operator cleanup target")
    target = root / directory / "liveprobe.json"
    receipt = read(target)
    path = root / f"operator-{column.lower()}" / f"after-cap-b2-off-{attempt['attempt']}.json"
    raw = path.read_bytes()
    evidence = json.loads(raw)
    fixture = evidence["fixture"]
    if (not receipt.get("run_id") or receipt["run_id"] != attempt.get("run_id")
            or evidence["run_id"] != receipt["run_id"] or evidence["original_receipt_sha256"] != file_hash(target)
            or evidence["reservations"] != {"reservations": 0, "workload_guards": 0}
            or evidence["idle"]["idle"] is not True or fixture["journal_present"] is not False
            or fixture["remaining_run_labelled"] != [] or fixture["matching_children"] != []
            or not any(step.get("operator_settlement", {}).get("settled") is True for step in evidence["steps"])
            or not any(step.get("journal_retired") is True for step in evidence["steps"])):
        raise ValueError("B2 operator settlement evidence differs")
    if attempt.get("outcome") != "unrecovered_within_cap" and attempt.get("invalid_reason") != "liveprobe_stranded":
        _noncap_cleanup(root, attempt, receipt, evidence)
    verified = datetime.fromisoformat(evidence["verified_at"])
    if verified.tzinfo is None or verified.timestamp() < receipt["marks"]["injection"]:
        raise ValueError("B2 settlement time differs")
    return {"path": str(path.relative_to(root)), "sha256": sha256(raw).hexdigest(), "cleaned_at": verified.timestamp()}


NONCAP_EXCLUDED = ("operator_safety_stop", "cap_unconfirmed", "unrecovered_within_cap", "liveprobe_stranded")
UID_PROOF = re.compile(r"all_[1-9][0-9]*_uids_and_run_labels_matched")


def _noncap_cleanup(root, attempt, receipt, evidence):
    """Closing-59: a C2 or C3 B2 row that ended invalid before its cap (for example a transport failure during a host
    stall) with its fixture unsettled. Beyond the cap-path checks, the evidence must name the receipt's incident, prove
    every created fixture object absent by kind and name, and carry a UID-checked removal row ending absent for every
    created UID with the pre-cleanup UID match; the journal must be gone."""
    created = receipt.get("created_fixtures") or []
    named = set((evidence.get("fixture") or {}).get("named_absent") or [])
    pre = evidence.get("pre_cleanup") or {}
    if (attempt.get("column") not in COLUMNS[1:] or attempt.get("phase") != "B2" or attempt.get("rag") != "off"
            or "stopped_receipt_sha256" in attempt or attempt.get("invalid_reason") in NONCAP_EXCLUDED
            or receipt.get("settled") is True or receipt.get("outcome")
            or receipt.get("invalid_reason") in NONCAP_EXCLUDED or receipt.get("incident_id") is None
            or (evidence.get("incident") or {}).get("id") != receipt["incident_id"]
            or not created or any(f"{row['kind']}/{row['name']}" not in named for row in created)
            or not _uid_removal(evidence, created, pre)
            or (root / attempt["directory"] / "fault-journal.json").exists()):
        raise ValueError("B2 operator settlement evidence differs")


def _uid_removal(evidence, created, pre):
    """Every created object has a UID-checked removal row ending absent, and the pre-cleanup UID match covers them."""
    removal = {(row.get("kind"), row.get("namespace"), row.get("name"), row.get("uid")): row
               for step in evidence["steps"] for row in step.get("removal") or []}
    for row in created:
        entry = removal.get((row["kind"], row["namespace"], row["name"], row["uid"]))
        if not entry or entry.get("after") != "absent" or entry.get("before") not in ("matched", "absent"):
            return False
    matched = pre.get("uids_and_run_labels_matched")
    if isinstance(matched, dict):
        present = matched.get("present")
        return (matched.get("all_matched") is True and type(present) is int
                and present + len(matched.get("already_absent") or []) == len(created))
    return any(UID_PROOF.fullmatch(key) and value is True for key, value in pre.items())


def verified_operator_cleanup(root, row):
    cleanup = operator_cleanup(root, row)
    if cleanup != row["operator_cleanup"]:
        raise ValueError("indexed B2 operator settlement changed")
    return cleanup["cleaned_at"]


def evidence_hashes(root, column, attempts, copy_hashes):
    paths = [root / "source-spec.json", root / f"corpus-manifest-{column}.json",
             root / f"corpus-documents-{column}.json", root / f"control-{column}d" / "compatibility.json",
             root / f"control-{column}d" / "liveprobe.json"]
    revised = root / control_slot(column + "d", 2)
    if column == "C1":
        paths.extend(reproduction_attempts(root))
    if revised.is_dir():
        entry = read(root / "series.json")["columns"][column]
        controls = control_paths(root, column + "d", 2, entry.get("invalid_controls", []))
        paths.extend(directory / "liveprobe.json" for directory in controls)
        paths.append(controls[-1] / "compatibility.json")
    if revised.is_dir() and entry.get("b2_build"):
        verify_b2_build(root, entry, attempts, column)
        for binding in b2_bindings(entry):
            copy_hashes = copy_hashes | binding["files"]
    elif column != "C1" and not revised.is_dir() and (root / "series.json").is_file():
        # Closing-56: a revision-1 C2 or C3 B2 can also span two builds; bind every staged build's files.
        local = read(root / "series.json").get("columns", {}).get(column, {})
        if local.get("b2_build"):
            verify_b2_build(root, local, attempts, column)
            for binding in b2_bindings(local):
                copy_hashes = copy_hashes | binding["files"]
    # A fresh series may start with the revised control only.
    if not (root / f"control-{column}d").exists() and revised.is_dir():
        paths = [path for path in paths if path.parent != root / f"control-{column}d"]
    for row in attempts:
        if row.get("column") == column:
            name = row["directory"]
            if Path(name).name != name:
                raise ValueError("invalid slot evidence directory")
            paths.append(root / name / "liveprobe.json")
            if "operator_cleanup" in row:
                verified_operator_cleanup(root, row)
                paths.append(root / row["operator_cleanup"]["path"])
            # Closing-54: audited C2/C3 B2 rows bind their clock decisions too.
            if row["phase"] == "B2" and (f"copy-test-C1/{R2_SUMMARY_ARCHIVE}" in copy_hashes or "clock_audit_sha256" in row):
                copy_hashes = copy_hashes | b2_audit_hashes(root, row)
    return copy_hashes | {str(path.relative_to(root)): sha256(path.read_bytes()).hexdigest() for path in paths}


def confirmed_cleanup(root, state):
    """Read settlement evidence before carrying any history into a fresh build."""
    times = []
    def add(value):
        if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
            raise ValueError("source cleanup time is unconfirmed")
        times.append(value)

    if (any(root.rglob("fault-journal.json"))
            or state.get("settings_restore", {}).get("status") == "pending"
            or state.get("cap_invalidation", {}).get("confirmed") is False
            or any(r.get("status") == "invalidation_pending" for r in state["attempts"])):
        raise ValueError("source has unresolved work or journal")
    for proof in reproduction_history(root):
        add(proof["cleaned_at"])
    indexed = {root / row["directory"]: row for row in state["attempts"]}
    dirs = set(indexed)
    dirs.update(p for pattern in ("*-attempt-*", "control-*") for p in root.glob(pattern) if p.is_dir())
    for path in dirs:
        if "operator_cleanup" in indexed.get(path, {}):
            add(verified_operator_cleanup(root, indexed[path]))
            continue
        result = read(path / "liveprobe.json")
        if result.get("settled") is not True or result.get("cleanup_error"):
            raise ValueError(f"unconfirmed source cleanup for {path.name}")
        add(result["marks"].get("cleaned"))
    for copy in root.glob("copy-test*"):
        if not copy.is_dir():
            continue
        summary = read(copy / "results.json")
        for number in range(1, summary["attempt"] + 1):
            directory = copy / f"attempt-{number}"
            attempt = read(directory / "results.json")
            if (directory / "ready.json").exists() or (not attempt.get("settled")
                    and any(t.get("cleaned_at") is None for t in attempt["trials"])):
                raise ValueError("unconfirmed source copy cleanup")
            add(attempt["cleaned_at"])
            for trial in attempt["trials"]:
                if "cleaned_at" in trial:
                    add(trial["cleaned_at"])
        if {p.name for p in copy.glob("attempt-*") if p.is_dir()} != {
                f"attempt-{n}" for n in range(1, summary["attempt"] + 1)}:
            raise ValueError("unindexed source copy attempt")
    if not times:
        add(read(root / "phase-zero-proofs.json")["cleaned_at"])
    return max(*times, state["cleaned_at"] or 0)


def passing_control(root, column, seed, revision=1, invalid=()):
    record = read(control_paths(root, column + "d", revision, invalid)[-1] / "liveprobe.json")
    return (record.get("revision", 1) == revision and record.get("scenario") == column + "d" and record.get("seed") == seed + COLUMNS.index(column)
            and record.get("rag") == "off" and record.get("settled") is True
            and not record.get("invalid_reason")
            and (record.get("positive_control") or {}).get("grade", {}).get("verified") is True)


def _verify_experiment_spec(root, state, group, checked_spec):
    archived = read(root / "source-spec.json")
    # Earlier directories included the build's proof location in the recorded group hash.
    legacy = digest({key: value for key, value in archived.items() if key != "images"})
    checked = checked_spec(archived, root, state)
    # Closing-56: the latest locally completed column with a B2 build change names the runner releases.
    for column in reversed(COLUMNS):
        entry = state.get("columns", {}).get(column, {})
        if entry.get("completed") == list(STEPS) and not entry.get("source_dir") and entry.get("b2_build"):
            verify_b2_build(root, entry, state["attempts"], column)
            stage = root / b2_stage(len(b2_bindings(entry)) - 1, column)
            checked = {**checked, "runner_releases": read(stage / "source-spec.json")["runner_releases"]}
            break
    if (digest(archived) != state["spec_hash"] or spec_group(checked) != group
            or state.get("column_spec_hash") not in (spec_group(archived), legacy)):
        raise ValueError("source experiment specification differs")


def completed_prefix(source, spec, slots, checked_spec):
    """Return the contiguous finished prefix, dereferencing earlier handoffs to original evidence."""
    state = read(source / "series.json")
    group = spec_group(spec)
    _verify_experiment_spec(source, state, group, checked_spec)
    prefix = {}
    for column in COLUMNS:
        entry = state.get("columns", {}).get(column, {})
        if entry.get("completed") != list(STEPS):
            break
        root = Path(entry.get("source_dir", source)).resolve(strict=True)
        original = read(root / "series.json")
        record = original["columns"][column]
        if (record.get("source_dir") or {k: v for k, v in entry.items() if k != "source_dir"} != record):
            raise ValueError(f"{column} source evidence differs")
        _verify_experiment_spec(root, original, group, checked_spec)
        verdict, hashes = copy_evidence(root, column)
        if evidence_hashes(root, column, original["attempts"], hashes) != entry["evidence_sha256"]:
            raise ValueError(f"{column} archived evidence hash differs")
        _verify_archives(root, column, entry, spec.get("seed", 0))
        verify_attempts(root, column, entry, original["attempts"], slots, spec.get("seed", 0), verdict)
        prefix[column] = {**record, "source_dir": str(root)}
    return prefix


def _verify_archives(root, column, entry, seed):
    inputs = read(root / "freeze.json")["inputs"]
    if (entry.get("control_attempt", 1) != len(entry.get("invalid_controls", [])) + 1
            or inputs["images"] != entry["build"] or digest(inputs) != entry["freeze_hash"]
            or read(root / "prices.json") != inputs["prices"]
            or not passing_control(root, column, seed, entry.get("revision", 1), entry.get("invalid_controls", []))):
        raise ValueError(f"{column} source build or control differs")
    proofs = read(root / "phase-zero-proofs.json")
    manifest = read(root / f"corpus-manifest-{column}.json")
    copy = read(root / f"copy-test-{column}" / "results.json")
    case = column + "d"
    if (proofs["freeze_hash"] != entry["freeze_hash"] or digest(manifest) != entry["manifest_hash"]
            or manifest["epoch_id"] != entry["epoch"] or copy["manifest_hash"] != entry["manifest_hash"]
            or not (root / f"corpus-documents-{column}.json").is_file()
            or copy.get("settled") is not True or set(copy["cases"]) != {case}
            or copy["cases"][case] not in ("eligible", "excluded")
            or copy.get("revision", 1) != entry.get("revision", 1)
            or entry["copy_verdict"] != copy["cases"][case]):
        raise ValueError(f"{column} frozen or F7 evidence differs")


def measured_cap(root, row, receipt=None):
    if receipt is None:
        receipt = read(root / row["directory"] / "liveprobe.json")
    marks = receipt.get("marks", {})
    cap = row.get("run_cap_seconds")
    if "deadline" in marks and "injection" in marks:
        measured = marks["deadline"] - marks["injection"]
        if cap is not None and measured != cap:
            raise ValueError("B2 receipt and indexed run cap differ")
        cap = measured
    if type(cap) not in (int, float) or not 0 < cap <= 14400:
        raise ValueError("unverified B2 run cap")
    return cap


def verify_attempts(root, column, entry, attempts, slots, seed, verdict):
    required = {s["slot_id"]: s for phase, name in column_cases(column).items()
                for s in slots(phase, seed) if s["scenario"] == name
                and (phase != "B2" or verdict == "eligible")}
    valid = set()
    pair_caps = set()
    # Closing-60: rows retired by a B2 epoch stay listed and hashed as history but are not the column's B2 result.
    # A training-only check (a later B2 rebind) passes no B2 rows; with B2 rows every retired one must be present.
    retired = retired_directories(entry)
    marked = {row["directory"] for row in attempts if row.get("column") == column and EPOCH_KEY in row}
    b2_rows = any(row.get("column") == column and row.get("phase") == "B2" for row in attempts)
    if not marked <= retired or b2_rows and marked != retired:
        raise ValueError(f"{column} B2 epoch history differs")
    for row in attempts:
        if row.get("column") != column:
            continue
        slot = required.get(row["slot_id"])
        if (not slot or any(row[k] != v for k, v in slot.items()) or type(row["attempt"]) is not int
                or row["directory"] != f"{row['slot_id']}-attempt-{row['attempt']}"
                or slot["phase"] == "B2" and row.get("revision", 1) != entry.get("revision", 1)
                or row["build"] != b2_attempt_build(entry, row)):
            raise ValueError(f"{column} attempt metadata differs")
        if EPOCH_KEY in row:
            if slot["phase"] != "B2" or not (root / row["directory"] / "liveprobe.json").is_file():
                raise ValueError(f"{column} B2 epoch history differs")
            continue
        result = read(root / row["directory"] / "liveprobe.json")
        if row["valid"]:
            pin = result.get("corpus_pin") or {}
            # A C1 B2 cap outcome recorded under the owner's measured-failure rule (2026-12-11) is a valid result.
            measured = (row.get("measured_failure") is True and slot["phase"] == "B2"
                        and row.get("outcome") == result.get("outcome") == "unrecovered_within_cap"
                        and result.get("invalid_reason") in (None, "unrecovered_within_cap"))
            if (result.get("settled") is not True or result.get("invalid_reason") and not measured
                    or result.get("revision", 1) != row.get("revision", 1)
                    or any(result.get(k) != slot[k] for k in ("scenario", "rag", "seed"))
                    or slot["slot_id"] in valid
                    or slot["phase"] == "B2" and (pin.get("manifest_hash") != entry["manifest_hash"]
                                                  or pin.get("epoch_id") != entry["epoch"])):
                raise ValueError(f"{column} attempt evidence differs")
            if slot["phase"] == "B2":
                pair_caps.add(measured_cap(root, row))
            valid.add(slot["slot_id"])
    if len(pair_caps) > 1:
        raise ValueError("B2 arms have different run caps")
    if valid != required.keys():
        raise ValueError(f"{column} source attempts are incomplete")
