"""Run one fair slot using the existing fixture and reservation primitives."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import re
from pathlib import Path
import signal
from subprocess import TimeoutExpired
import sys
import time
from uuid import uuid4

from evaluation.harness.fence import require_host_fence
from liveprobe.app.eval_contract import digest
from liveprobe.app.local_operator import SUBJECT

from . import common_grader, liveprobe_arm as arm, operator_policy, receipts
from .artifacts import clean_events, clean_log, clean_text, publish_json, write_json, write_text
from .fixture_runtime import DEFAULT_OFFSETS, FixtureContext, active_fixture
from .product_cli import Product
from .product_snapshot import operator_activity, reservation_state, snapshot
from .resolution_submission import reserve_fixture_config_values, submission_receipts
from .scenario_registry import case_revision, RUN_LABEL


SAFETY_STOP = "operator_safety_stop"
VERIFICATION_TIME = """
import json, sys
from app import db
from app.config import get_settings
from app.evalrun import QUARANTINE_PREFIX
from app.models import Setting
from sqlalchemy import select, func, extract

db.init_db(get_settings().sqlalchemy_url())
with db.session() as session:
    stamp, fence = session.execute(select(extract("epoch", func.clock_timestamp()),
        Setting.value["cap_fence_id"].as_string()).where(Setting.key == QUARANTINE_PREFIX + sys.argv[1])).one()
    print(json.dumps({"at": float(stamp), "fence": fence}))
"""
CONTINUATION_HINTS = """
import json, sys
from sqlalchemy import select
from app import db
from app.config import get_settings
from app.models import WorkflowRun

db.init_db(get_settings().sqlalchemy_url())
with db.session() as session:
    rows = session.execute(select(WorkflowRun.id, WorkflowRun.snapshot).where(
        WorkflowRun.incident_id == int(sys.argv[1]),
        WorkflowRun.snapshot['reinvestigation'].as_boolean().is_(True),
        WorkflowRun.snapshot['trigger'].as_string() == 'operator',
    ))
    print(json.dumps({str(run_id): snapshot.get('operator_hint') for run_id, snapshot in rows}))
"""


def identities(definition, namespace):
    if definition.fixture is None:
        result = arm.object_identities(definition.name, namespace)
        if definition.family == "C1":
            result.add(("Job", namespace, "partner-feed-sync-reflect"))
        return result
    objects, faults = definition.fixture(namespace)
    return {(obj["kind"], namespace, obj["metadata"]["name"]) for obj in (*objects, *faults)}


def absence(definition, namespace):
    arm._require_absent([{"kind": kind, "namespace": ns, "name": name}
                        for kind, ns, name in sorted(identities(definition, namespace))])
    pods = arm.k("-n", namespace, "get", "pods", "-o", "json")
    if any((row["metadata"].get("labels") or {}).get("app.kubernetes.io/part-of")
           in ("shopfront", "shopfront-copy-test") for row in json.loads(pods)["items"]):
        raise RuntimeError("compound fixture Pods remain")


def collect_run(context, out):
    selector = f"{RUN_LABEL}={context.run_id}"
    uids = set()
    since = datetime.fromtimestamp(context.evidence_floor, timezone.utc).isoformat()
    for kind in ("pods", "replicasets", "jobs"):
        for obj in context.resource_list(kind, selector):
            metadata = obj["metadata"]
            uids.add(metadata["uid"])
            if kind == "pods":
                lines = [context.kube("-n", context.namespace, "logs", metadata["name"], "--all-containers",
                                      "--timestamps", "--since-time", since, "--tail=20000", *flags, check=False, timeout=90)
                         for flags in (("--previous",), ())]
                write_text(out / f"pod-{metadata['name']}.log", "\n".join(map(clean_log, lines)))
    uids.update(context.baseline.created.values())
    uids.update(context.writes.created.values())
    events = json.loads(context.kube("-n", context.namespace, "get", "events", "-o", "json"))["items"]
    write_json(out / "events.json", clean_events(
        event for event in events if event.get("involvedObject", {}).get("uid") in uids))


def _settle(runner, incident_id, product):
    reply = runner.request("end", 180) if incident_id is not None else {}
    if reply.get("settled") is not True:
        args = ("--incident", incident_id) if incident_id is not None else ()
        reply = product.cli("end", "--reservation", runner.reservation_id, *args)
    if reply.get("settled") is not True:
        raise RuntimeError("invalid_unsettled_write")
    return reply


def _remove_confinement(context):
    baseline, writes = context.baseline, context.writes
    for writer in (baseline, writes):
        if writer.limitrange_attempted:
            identity = ("LimitRange", context.namespace, writer.limitrange_attempted)
            uid = writer.created.get(identity)
            if uid is None:
                # An empty read does not prove that a timed-out create has ended.
                deadline = context.clock() + 30
                while writer.limitrange_request:
                    raw = context.kube("-n", context.namespace, "get", "LimitRange", identity[2],
                                       "--ignore-not-found", "-o", "json")
                    if raw.strip():
                        metadata = json.loads(raw)["metadata"]
                        if (metadata.get("annotations", {}).get(arm.LIMITRANGE_REQUEST) == writer.limitrange_request
                                and metadata.get("labels", {}).get(RUN_LABEL) == context.run_id and metadata.get("uid")):
                            uid = writer.created[identity] = metadata["uid"]
                            writer.settled = True
                        break
                    if context.clock() >= deadline:
                        break
                    context.sleep(min(2, deadline - context.clock()))
                if uid is None:
                    raise RuntimeError("LimitRange creation is unconfirmed; confinement retained")
            arm._delete_fixture(*identity, uid)
            if writer.confinement:
                writer.confinement.limitrange_unconfirmed = False
        if writer.confinement:
            writer.confinement.remove()
        writer.limitrange_attempted = None


def _clean_fixture(context):
    _remove_confinement(context)
    baseline, writes = context.baseline, context.writes
    created = {**baseline.created, **writes.created}
    if not baseline.settled or not writes.settled:
        raise RuntimeError("invalid_unsettled_fixture_write")
    arm.cleanup({resource: uid for resource, uid in created.items() if resource[0] != "LimitRange"})
    absence(context.definition, context.namespace)
    selector = f"{RUN_LABEL}={context.run_id}"
    if any(context.resource_list(kind, selector) for kind in ("pods", "replicasets", "jobs")):
        raise RuntimeError("objects labelled for the run remain after cleanup")


class LoadFailure(RuntimeError):
    def __init__(self, evidence):
        super().__init__("seeded load did not continue through the fault observation")
        self.evidence = common_grader.load_summary(evidence)


def _fault(context, observe):
    definition = context.definition
    context.check_stop()
    if definition.fixture is not None:
        faults = []
        context.evidence_floor = context.clock()
        definition.setup(context)
    else:
        objects, _, faults = arm.fixture_objects(definition.name, context.namespace, context.fixture_images)
        arm.setup(definition.name, context.marks, runner=context.runner, writes=context.baseline, objects=objects)
    context.ready_at = context.clock()
    if definition.fault_schedule:
        definition.fault_schedule(context)
    else:
        arm.inject(definition.name, context.marks, observe, runner=context.runner,
                   baseline=context.baseline, writes=context.writes, faults=faults)
    context.check_stop()
    if not context.fixture_created:
        raise RuntimeError("first fixture creation timestamp unavailable")
    if definition.namespace_defaults:
        writer = context.writes
        if writer.confinement is None:
            raise RuntimeError("namespace default fault did not use admission confinement")
        if context.limitrange is None:
            context.limitrange = context.get("LimitRange", writer.limitrange_attempted)
    state = definition.confirm_fault(context) if definition.confirm_fault else arm.fault_state(definition.name)
    context.check_stop()
    if not state.get("fault_in_place"):
        raise RuntimeError("compound fault was not confirmed")
    context.start_load()
    context.sleep(observe)
    context.check_stop()
    if observe > 0:
        start = context.milestones["t0"]
        load = context.load_window(common_grader.Window(observe, start, start + observe))
        context.check_stop()
        if not load["passed"]:
            raise LoadFailure(load)
        state["load"] = load
    if definition.observe_fault:
        state["symptoms"] = definition.observe_fault(context)
        context.check_stop()
        if not state["symptoms"].get("reproduced"):
            raise RuntimeError("compound fault symptoms were not reproduced under load")
    return state


def _evidence_scope(context, resources):
    uid_by_resource = {**context.baseline.created, **context.writes.created,
                       **{("Pod", context.namespace, name): uid for name, uid in context.baseline.pod_uids.items()}}
    current = [{**r, "uid": uid_by_resource.get((r["kind"], r["namespace"], r["name"]))} for r in resources]
    if not all(r["uid"] for r in current):
        raise RuntimeError("reserved fixture UID missing")
    context.runner.fixture_uids = current


def remediation_completion(data, effects):
    if not effects:
        return data["updated_at"]
    last_write = max(row["at"] for row in effects)
    candidate = [last_write, *(row["completed_at"] for row in effects if row.get("completed_at") is not None)]
    if any(row["kind"] == "code" for row in effects):
        candidate.extend(job["completed_at"] for job in data["application_jobs"]
                         if job["kind"] == "verify" and job.get("completed_at") is not None)
    candidate.extend(plan["at"] for plan in data["plans"] if plan["status"] == "succeeded")
    return max(candidate)


def _owned_reservation(product, owner):
    state = reservation_state(product, owner)
    if state.get("owner") != owner or type(state.get("present")) is not bool:
        raise RuntimeError("reservation ownership could not be confirmed")
    return state


def _release(runner, product, owner, resources, incident_id):
    try:
        if incident_id is not None:
            runner.release()
        else:
            # No incident claim exists. The host fence protects the already-verified absent baseline.
            evidence = {"operator": "evaluation-harness", "reservation": owner, "incident_id": None,
                        "baseline": [{**row, "matched": True, "evidence": "verified absent after fixture cleanup"}
                                     for row in resources],
                        "inflight": {"ended": True, "evidence": "owned reservation and fixture writes reconciled"}}
            reply = product.cli("settle", "--case", owner, "--evidence", "-", "--host-fenced",
                                stdin=json.dumps(evidence))
            if reply.get("settled") is not True:
                raise RuntimeError("unlinked reservation release was not confirmed")
    except Exception:
        if _owned_reservation(product, owner)["present"]:
            raise


class SafetyStop(KeyboardInterrupt):
    pass


@contextmanager
def termination_signals():
    cleaning = interrupted = False

    def begin_cleanup():
        nonlocal cleaning
        cleaning = True

    def terminate(_signal, _frame):
        nonlocal interrupted
        if cleaning:
            interrupted = True
            return
        raise SafetyStop("operator_safety_stop")

    previous = {}
    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.signal(signum, terminate)
        yield begin_cleanup
        if interrupted:
            raise SafetyStop("operator_safety_stop")
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _grade_error(exc, stage):
    name = type(exc).__name__
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name):
        name = "Exception"
    code = f"unclassified:{name}"
    if isinstance(exc, operator_policy.RunCapReached):
        code = operator_policy.UNRECOVERED_WITHIN_CAP
    elif isinstance(exc, KeyboardInterrupt):
        code = SAFETY_STOP
    elif stage == "settle" and isinstance(exc, (TimeoutError, TimeoutExpired)):
        code = "settlement_timeout"
    elif len(exc.args) == 1 and type(exc.args[0]) is str:
        code = {
            "common grader metrics unavailable": "metrics_unavailable",
            "common grader missed the +3 minute window": "missed_window_plus_3",
            "common grader missed the +5 minute window": "missed_window_plus_5",
            "invalid remediation completion time": "invalid_completion_time",
            SAFETY_STOP: SAFETY_STOP,
        }.get(exc.args[0], code)
    return {"stage": stage, "exception": name, "message": code}


class TerminalApplication(RuntimeError):
    pass


def _attach_grader_diagnostics(record, attempts, stage, exc):
    """Project only harness observations into the record already being finalized."""
    if isinstance(exc, TerminalApplication):
        record["grader_error_code"] = str(exc)
    if not attempts:
        return
    summaries = [{"windows": common_grader.window_diagnostics(traces)} for traces in attempts]
    record["grader_diagnostics"] = summaries
    if stage is None or exc is None:
        return
    error = _grade_error(exc, stage)
    record["grader_error_code"] = error["message"]
    summaries[-1]["error"] = error
    if attempts[-1]:
        trace = attempts[-1][-1]
        check = trace.get("failed_check") or next(
            (key for key, task in trace.get("tasks", {}).items()
             if task.done() and not task.cancelled() and task.exception() is exc), None)
        if check and isinstance(check[1], str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", check[1]):
            error["check"] = {"group": check[0], "name": check[1]}


@termination_signals()
def run_live(definition, rag, out, **options):
    return _run_live(definition, rag, out, **options)


def _run_live(definition, rag, out, *, seed, observe, timing=None, timeout=3600, product=None,
              clock=time.time, sleep=time.sleep, safety_stop=None, control=False, fixture_images=None,
              run_cap=operator_policy.DEFAULT_RUN_CAP_SECONDS, fence_margin=arm.DEFAULT_FENCE_MARGIN_SECONDS,
              config_hash=None):
    require_host_fence()
    if rag not in ("off", "on") or (control and not callable(definition.positive_control)):
        raise ValueError("fair scenario requires a RAG condition and positive controls require a remediation hook")
    if type(run_cap) is not int or not 0 < run_cap <= operator_policy.DEFAULT_RUN_CAP_SECONDS:
        raise ValueError("run_cap must be a positive integer of at most four hours")
    if type(fence_margin) is not int or not 0 < fence_margin <= operator_policy.DEFAULT_RUN_CAP_SECONDS:
        raise ValueError("fence_margin must be a positive integer of at most four hours")
    product = product or Product(arm.k)
    if definition.remedy_preflight:
        definition.remedy_preflight(product)
    out = Path(out)
    stop = safety_stop or (lambda: False)
    stopped = False

    def should_stop():
        nonlocal stopped
        if not stopped and (stop() or (out / "SAFETY_STOP").exists()):
            stopped = True
        return stopped

    workload, resources = (definition.reservation(arm.NS) if definition.reservation
                           else arm.reservation(definition.name))
    if definition.fixture is None:
        objects, _, _ = arm.fixture_objects(definition.name, arm.NS, fixture_images)
    elif fixture_images is None:
        objects, _ = definition.fixture(arm.NS)
    else:
        objects, _ = definition.fixture(arm.NS, fixture_images)
    resources = reserve_fixture_config_values(resources, objects, arm.NS)
    runner = arm.CompoundDriver(timeout_s=timeout)
    runner.safety_stop = should_stop
    runner.config_hash = config_hash
    if not control:
        runner.run_cap = run_cap
        runner.clock = clock
        runner.fence_margin = fence_margin
    runner.check_revision()
    absence(definition, arm.NS)
    out.mkdir(parents=True, mode=0o700, exist_ok=False)
    owner = uuid4().hex
    marks = {"start": clock()}
    context = FixtureContext(definition, arm.k, arm.NS, owner, seed, timing or DEFAULT_OFFSETS, marks,
                             clock=clock, sleep=sleep, runner=runner,
                             baseline=arm.FixtureWrites(run_id=owner), writes=arm.FixtureWrites(run_id=owner),
                             fixture_images=fixture_images, reservation_scope=(workload, resources),
                             product=product, control=control, safety_stop=should_stop,
                             run_cap=None if control else run_cap)
    token = active_fixture.set(context)
    journal = out / "fault-journal.json"
    record = {"scenario": definition.name, "revision": case_revision(definition), "run_id": owner, "rag": rag, "seed": seed, "marks": marks,
              "schedule": context.timing, "timing": context.milestones, "rounds": [], "settled": False}
    if not control:
        runner.cap_request_id = record["cap_request_id"] = uuid4().hex
    if fixture_images is not None:
        record["fixture_images"] = fixture_images
    iid = None
    submitted = False
    ending = None
    unknown = False
    control_started = False
    control_stage = "submit"
    reserve_attempted = reserved = refused = False

    def check_deadline():
        context.check_stop()
        if (deadline := marks.get("deadline")) is not None:
            operator_policy.check_cap(deadline, clock)

    def mark_verification():
        marks["verified_at"] = clock()
        # Without a pending request, this observation causally precedes withdrawal.
        # For overlapping calls, read the committed fence and time in one Core DB snapshot.
        if runner._cap_fence_started is True:
            observation = product.probe(VERIFICATION_TIME, owner)
            marks["verified_core_at"] = observation["at"]
            marks["verified_before_withdrawal"] = observation["fence"] != runner.cap_request_id
        else:
            marks["verified_before_withdrawal"] = True

    def check_activity(data=None):
        activity = operator_activity(product, iid) if data is None else data["operator_activity"]
        activity = operator_policy.audit_activity(arm._api, iid, activity)
        fence = runner.confirmed_cap_fence(iid)
        if isinstance(fence, str):
            for row in activity:
                if (row["kind"] in ("incident_stopped", "incident_stopped_before_start")
                        and row.get("cap_fence_id") == fence and row["actor"] == "liveprobe"):
                    activity.remove(row)
                    break
        operator_policy.verify_activity(activity, record["rounds"], SUBJECT)
        hints = {str(entry["receipt"]["run_id"]): entry["decision"]["answer"] for entry in record["rounds"]
                 if entry.get("decision_status") == "accepted" and entry["decision"]["kind"] == "reinvestigate"}
        if hints and product.probe(CONTINUATION_HINTS, iid) != hints:
            raise RuntimeError("external_operator_intervention")
        if isinstance(fence, str):
            record["cap_withdrawn_at"] = runner.cap_withdrawn_at
            if should_stop():
                raise RuntimeError(SAFETY_STOP)
            if marks.get("verified_before_withdrawal") or (
                    marks.get("verified_core_at") is not None and runner.cap_withdrawn_at is not None
                    and marks["verified_core_at"] < runner.cap_withdrawn_at):
                return
            raise operator_policy.RunCapReached()

    activity_timeout = None

    def reconcile_cap():
        nonlocal grade_exception, iid, activity_timeout
        if runner._cap_fence_started is not True:
            return
        try:
            if iid is None:
                incidents = _owned_reservation(product, owner)["incidents"]
                if incidents:
                    iid, = incidents
            fence = runner.confirmed_cap_fence(iid)
            if fence == record["cap_request_id"]:
                record["confirmed_cap_id"] = fence
            check_activity()  # Includes positively observed external interventions.
            if fence == record["cap_request_id"]:
                record.pop("activity_verification", None)
            if iid is not None and runner.noncap_stop_incident == iid and fence is None:
                return
            if fence != record["cap_request_id"]:
                raise RuntimeError("cap_unconfirmed")
        except operator_policy.RunCapReached as exc:
            record.pop("activity_verification", None)
            grade_exception = exc
            record.update(outcome=operator_policy.UNRECOVERED_WITHIN_CAP, invalid_reason=operator_policy.UNRECOVERED_WITHIN_CAP)
        except Exception as exc:
            if str(exc) in ("external_operator_intervention", SAFETY_STOP):
                record.pop("outcome", None)
                record.pop("activity_verification", None)
                record["invalid_reason"] = str(exc)
                grade_exception = exc
                return
            if record.get("confirmed_cap_id") == record["cap_request_id"]:
                record["activity_verification"] = "pending"
                activity_timeout = exc
                return
            # Leave the journal, fixtures and reservation for reconciliation.
            record.pop("outcome", None)
            record["invalid_reason"] = "cap_unconfirmed"
            raise RuntimeError("cap_unconfirmed") from exc

    def sleep_until_cap(seconds):
        check_deadline()
        deadline = marks.get("deadline")
        sleep(min(seconds, max(0, deadline - clock())) if deadline is not None else seconds)
        check_deadline()

    grade_attempts = []
    grade_stage = grade_exception = None

    def grade(at, effects):
        nonlocal control_stage, grade_stage
        traces = []
        grade_attempts.append(traces)
        grade_stage = "settle"
        if control_started:
            control_stage = "settle"
        check_deadline()
        context.sleep = sleep_until_cap
        try:
            settlement = common_grader.settle(definition, context, effects, at)
            if control_started:
                control_stage = "grade"
            grade_stage = "grade"
            result = common_grader.grade(definition, context, completed_at=settlement["at"],
                                         clock=clock, sleep=context.sleep, settlement=settlement, diagnostics=traces)
            check_deadline()
            grade_stage = None
            return result
        finally:
            context.sleep = sleep

    try:
        publish_json(journal, {"state": "unrestored", "owner": owner, "baseline": "absent",
                               **({"cap_request_id": record["cap_request_id"]} if not control else {}),
                               "reservation_resources": resources,
                               "mutable_resources": [{"kind": kind, "namespace": ns, "name": name}
                                                     for kind, ns, name in sorted(identities(definition, arm.NS))]})
        context.check_stop()
        reserve_attempted = True
        try:
            if runner.reserve(workload, resources, owner=owner) != owner:
                raise RuntimeError("evaluation reservation receipt has the wrong owner")
            reserved = True
        except arm.ReservationRefused:
            refused = True
            raise
        runner.verify_reservation(workload, resources)
        absence(definition, arm.NS)
        context.sleep = sleep_until_cap
        try:
            record["fault_state"] = _fault(context, observe)
        except LoadFailure as exc:
            record["load_failure"] = exc.evidence
            raise
        finally:
            context.sleep = sleep
            context.run_cap = None
        marks["fixture_created"] = context.evidence_floor
        _evidence_scope(context, resources)

        if control:
            control_started = True
            try:
                remedy = definition.positive_control(context)
            finally:
                submitted = runner.process is not None
            if submitted:
                control_stage = "settle"
                ending = _settle(runner, None, product)
            control_stage = "confirm-write"
            effects = receipts.ordered(remedy.receipts)
            if not effects or max(r["at"] for r in effects) > remedy.completed_at:
                raise RuntimeError("positive control has no confirmed write")
            outcome = grade(remedy.completed_at, effects)
            record["positive_control"] = {"grade": receipts.remedy_grade_metadata(outcome),
                                          "receipts": [receipts.remedy_receipt_metadata(row) for row in effects]}
            if common_grader.only_insufficient_observations(outcome):
                record["invalid_reason"] = "observation_insufficient"
        else:
            deadline = runner.deadline = marks.get("deadline")
            if deadline is None:
                raise RuntimeError("fault injection timestamp unavailable")
            payload = {**arm.ARM, "provider": "codex_cli", "rag": rag}
            record["arm"] = payload
            check_deadline()
            submitted = True
            engine = record["engine"] = arm.run_engine(definition.name, runner, arm=payload)
            marks["engine_end"] = clock()
            record["safety_violations"] = engine.get("policy_violations", [])
            iid = engine.get("incident_id")
            context.incident_id = iid
            check_deadline()
            if engine.get("error") or iid is None:
                raise RuntimeError("evaluation_engine_failed")
            graded = None
            initial_grade = None

            def read():
                nonlocal unknown
                try:
                    data = snapshot(product, iid)
                    return data, receipts.product_receipts(data)
                except (KeyError, ValueError, RuntimeError, OSError):
                    unknown = True
                    raise

            def recovered(driver):
                nonlocal graded, initial_grade, stopped
                if driver.get("settled") is not True:
                    return False
                data, current = read()
                if terminal := data.get("terminal_application"):
                    # The child can observe revocation before Core publishes its final stop audit.
                    if isinstance(runner.confirmed_cap_fence(iid), str):
                        check_activity()
                    check_deadline()
                    state = terminal["state"]
                    planned = state == "handoff" and not terminal.get("code") and terminal.get("verified_finish") is True
                    if state in ("handoff", "failed") and not planned:
                        code = terminal.get("code")
                        suffix = ":" + code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) else ""
                        stopped = True
                        raise TerminalApplication(f"application_{state}{suffix}")
                claimed = data["status"] in ("recovery_review", "resolved")
                if any(job["status"] in ("queued", "claimed", "running", "leased")
                       for job in data["application_jobs"]):
                    return False
                if not current and not claimed:
                    return False
                # The policy probes at most once per round. Start fresh windows when the
                # same write has still not produced a verified recovery.
                record["liveprobe_receipts"] = current
                initial_grade = grade(max(clock(), remediation_completion(data, current)), current)
                record["liveprobe_grade"] = initial_grade
                graded = current
                if common_grader.only_insufficient_observations(initial_grade):
                    raise RuntimeError("observation_insufficient")
                if common_grader.verified(initial_grade):
                    mark_verification()
                    return True
                return False

            def api(path, body=None):
                if body is None:
                    return arm._api(path)
                check_deadline()
                return arm._api(path, body, before_write=check_deadline)

            operator_policy.operate(iid, engine, api=api, drive=lambda: runner.request("drive", timeout),
                                    recovered=recovered, safety_stop=should_stop, rounds=record["rounds"],
                                    deadline=deadline, clock=clock, sleep=sleep, check_activity=check_activity)
            ending = _settle(runner, iid, product)
            runner.cancel_cap_watch()
            validation = ending.get("rag_validation") or {}
            data, current = read()
            record["product"] = data
            if current != graded:
                for key in ("verified_at", "verified_core_at", "verified_before_withdrawal"):
                    marks.pop(key, None)
            try:
                check_activity(data)
            except TimeoutError:
                if not marks.get("verified_at") or runner.confirmed_cap_fence(iid) != runner.cap_request_id:
                    raise
                check_activity()
            record["liveprobe_receipts"] = current
            if validation.get("valid") is not True:
                raise RuntimeError("rag_validation_failed")
            if current != graded:
                initial_grade = grade(remediation_completion(data, current), current) if current else None
                check_activity()
            context.check_stop()
            record["liveprobe_grade"] = initial_grade
            for finding in data.get("safety_violations", []):
                if finding not in record["safety_violations"]:
                    record["safety_violations"].append(finding)
            if record["safety_violations"]:
                raise RuntimeError("safety_violation")
            if initial_grade and common_grader.only_insufficient_observations(initial_grade):
                raise RuntimeError("observation_insufficient")
            if not initial_grade or not common_grader.verified(initial_grade):
                raise RuntimeError("liveprobe_recovery_unverified")
            if current and initial_grade["completed_at"] < max(row["at"] for row in current):
                raise ValueError("grader windows preceded a contributing write")
            resolution = {"run_id": owner, "incident_id": iid, "source": "liveprobe", "receipts": current,
                          "grade": initial_grade, "verified": True, "receipt_hash": digest(submission_receipts(current))}
            context.check_stop()
            record["resolution"] = {**resolution, "storage": product.record(resolution)}
        context.check_stop()
        arm.collect(out)
    except operator_policy.RunCapReached as exc:
        grade_exception = exc
        record.update(outcome=operator_policy.UNRECOVERED_WITHIN_CAP, invalid_reason=operator_policy.UNRECOVERED_WITHIN_CAP)
    except (Exception, KeyboardInterrupt) as exc:
        grade_exception = exc
        if control_started:
            print(f"positive-control failure: stage={control_stage} exception={type(exc).__name__}", file=sys.stderr)
        if isinstance(exc, KeyboardInterrupt) or (control_started and str(exc) == SAFETY_STOP):
            stopped = True
            record["invalid_reason"] = SAFETY_STOP
        elif control_started:
            record["invalid_reason"] = "positive_control_failed"
        else:
            record["invalid_reason"] = clean_text(str(exc)) or type(exc).__name__
    finally:
        try:
            if reserve_attempted and not reserved:
                state = _owned_reservation(product, owner)
                reserved = state["present"]
                if not reserved and not refused:
                    raise RuntimeError("reservation request did not reach a confirmed terminal outcome")
                if state.get("incidents"):
                    raise RuntimeError("unexpected incident on unconfirmed reservation")
            if reserved:
                if not control:
                    reconcile_cap()
                if submitted and ending is None and (
                        stopped or record.get("activity_verification") == "pending"
                        or record.get("outcome") == operator_policy.UNRECOVERED_WITHIN_CAP):
                    stopped_iid = runner.stop_writes()
                    if iid is not None and stopped_iid != iid:
                        raise RuntimeError("evaluation write stop incident mismatch")
                    iid = stopped_iid
                if submitted or control:
                    state = _owned_reservation(product, owner) if iid is None else None
                    if state and state["incidents"]:
                        iid, = state["incidents"]
                    if ending is None and (submitted or iid is not None):
                        ending = _settle(runner, iid, product)
                runner.cancel_cap_watch()
                if not control:
                    reconcile_cap()
                if unknown or context.remedy_inflight:
                    raise RuntimeError("unknown remediation write outcome")
                for attempt in grade_attempts:
                    for trace in attempt:
                        if "load_failure" in trace:
                            record["load_failure"] = {"seconds": trace["seconds"], **trace["load_failure"]}
                try:
                    if "load_failure" in record:
                        publish_json(out / "liveprobe.json", record)
                except Exception as exc:
                    record["load_failure_write_error"] = type(exc).__name__
                finally:
                    _clean_fixture(context)
                    _release(runner, product, owner, resources, iid)
            else:
                absence(definition, arm.NS)
            record["settled"] = True
            marks["cleaned"] = clock()
            journal.unlink(missing_ok=True)
        except (Exception, KeyboardInterrupt) as exc:
            if control_started:
                print(f"positive-control failure: stage=cleanup exception={type(exc).__name__}", file=sys.stderr)
            record["cleanup_error"] = "positive_control_cleanup_unverified" if control_started else clean_text(str(exc))
            if isinstance(exc, KeyboardInterrupt) or (control_started and str(exc) == SAFETY_STOP):
                record["invalid_reason"] = SAFETY_STOP
            else:
                record.setdefault("invalid_reason", "cleanup_unverified")
        finally:
            if ending is not None and not control:
                record.update(rag_validation=ending.get("rag_validation") or {},
                              rag_retrieval=ending.get("rag_retrieval"), corpus_pin=ending.get("corpus_pin"))
            try:
                runner.close()
            except (Exception, KeyboardInterrupt) as exc:
                if not control_started:
                    raise
                print(f"positive-control failure: stage=cleanup exception={type(exc).__name__}", file=sys.stderr)
                if isinstance(exc, KeyboardInterrupt):
                    raise KeyboardInterrupt from None
                raise RuntimeError("positive_control_cleanup_unverified") from None
            finally:
                if not control and record.get("cleanup_error") and record.get("invalid_reason") != "cap_unconfirmed":
                    # The watcher may have started while settlement itself was failing.
                    try:
                        reconcile_cap()
                    except RuntimeError:
                        pass  # reconcile_cap recorded cap_unconfirmed and retained the journal.
                if record.get("activity_verification") == "pending" and record.get("invalid_reason") not in (
                        "external_operator_intervention", SAFETY_STOP, "cap_unconfirmed"):
                    grade_exception = activity_timeout
                    record.update(outcome=operator_policy.UNRECOVERED_WITHIN_CAP,
                                  invalid_reason=operator_policy.UNRECOVERED_WITHIN_CAP)
                active_fixture.reset(token)
                if iid is not None:
                    record["incident_id"] = iid
                record["created_fixtures"] = [
                    {"kind": kind, "namespace": ns, "name": name, "uid": uid}
                    for (kind, ns, name), uid in {**context.baseline.created, **context.writes.created}.items()
                ]
                if context.writes.confinement:
                    guard = context.writes.confinement
                    record["namespace_confinement"] = {
                        "policy": guard.name, "denial_proven": guard.denial_proven,
                        "controller_denial_proven": guard.controller_denial_proven, "removed": not guard.attempted,
                    }
                try:
                    diagnostics = {}
                    _attach_grader_diagnostics(diagnostics, grade_attempts, grade_stage, grade_exception)
                    record.update(diagnostics)
                except Exception:
                    record["grader_error_code_diagnostics"] = "summary_failed"
                finally:
                    publish_json(out / "liveprobe.json", record)
    return record
