"""Fixed evaluation operator policy shared by both RAG conditions."""

from collections import Counter
from datetime import datetime
import json
import re
import time
from urllib.error import HTTPError

from liveprobe.app.eval_contract import ACTIVE_PLANS, ACTION_REJECTED, HANDOFF_CLAIMED, INCIDENT_REASSESSMENT_STARTED, digest

FIXED_WAIT_SECONDS = 60
DEFAULT_RUN_CAP_SECONDS = 4 * 60 * 60
UNRECOVERED_WITHIN_CAP = "unrecovered_within_cap"
LIVEPROBE_STRANDED = "liveprobe_stranded"
NO_CREDENTIALS = "No secrets or credentials are available beyond registered access."
NOT_RECOVERED = "The service has not recovered yet."
CODE_FIX_ANSWER = "code fix needed"

HINTS = (
    ("previous_containers", "Check previous-container logs and restart or termination reasons for every pod of the affected workload."),
    ("related_logs", "Check logs over the incident window for every workload that calls or is called by the affected workload, including Jobs and CronJobs in the same system."),
    ("database_activity", "Check sessions, idle transactions, connection counts, and server logs for the databases the workload connects to."),
    ("namespace_changes", "Check recent namespace changes in ConfigMaps, Services, EndpointSlices, LimitRanges, ResourceQuotas, and rollout history."),
    ("infrastructure_logs", "Check retained Kubernetes events, node logs, and k3s logs for the affected pods."),
    ("application_source", "Check application source in the running image at the files and frames cited in the exception logs."),
    ("metrics", "Check CPU throttling, memory, OOM kills, latency, and error rate over the incident window."),
)
SOURCES = {
    "previous_containers": {"previous_container_logs", "previous_logs", "restart_reasons", "termination_reasons"},
    "related_logs": {"related_logs", "caller_logs", "callee_logs", "job_logs", "cronjob_logs"},
    "database_activity": {"database_activity", "database_logs", "db_activity", "db_server_logs"},
    "namespace_changes": {"configmap", "config", "service", "endpoints", "endpointslice", "limitrange",
                          "resourcequota", "rollout_history"},
    "infrastructure_logs": {"retained_events", "node_logs", "k3s_logs"},
    "application_source": {"source", "app_source", "application_source"},
    "metrics": {"prometheus", "metrics", "usage_history", "caller_load"},
}
SOURCES_TO_AREA = {source: area for area, sources in SOURCES.items() for source in sources}
COLLECTION_METADATA = {"_query", "collected_at", "evaluated_at", "observed_at", "observed_ts"}
EXTERNAL_AUDITS = {ACTION_REJECTED, HANDOFF_CLAIMED, INCIDENT_REASSESSMENT_STARTED,
                   "incident_closed", "remediation_plan_rejected"}
APPROVAL_OPTION = re.compile(
    r"^(?:(?:yes[, ]+|i\s+)?(?:approve|approved|proceed|confirm|allow|authorize|grant permission)"
    r"(?:[\s_./!():-]|$)|(?:승인|진행|확인|허용)(?:합니다|할게요|[\s_./!():-]|$))", re.I,
)
CREDENTIAL_REQUEST = re.compile(
    r"(?:credential|secret|password|api[ _-]?key|access[ _-]?token|비밀번호|자격 증명|시크릿)", re.I,
)
SUPPLY_REQUEST = re.compile(r"\b(?:provide|supply|share|enter|send|give|need(?:ed|s)?|requests?|requires?|required)\b"
                            r"|제공|입력|필요", re.I)
FINAL_STATUSES = {"recovery_review", "resolved", "handed_off", "failed", "closed"}


class RunCapReached(RuntimeError):
    def __init__(self):
        super().__init__(UNRECOVERED_WITHIN_CAP)


def check_cap(deadline, clock):
    if clock() >= deadline:
        raise RunCapReached()


def _age(item):
    stamp = item.get("created_at")
    return (datetime.fromisoformat(stamp).timestamp() if stamp else float("-inf"), item["id"])


def _evidence_content(value):
    if isinstance(value, dict):
        return {key: _evidence_content(item) for key, item in value.items() if key not in COLLECTION_METADATA}
    if isinstance(value, list):
        return [_evidence_content(item) for item in value]
    return value


def incident_evidence(state):
    """Use the incident API's stored evidence for both coverage and progress."""
    evidence = set()
    for row in state.get("evidence", ()):
        source = (row.get("source") or "").strip().casefold()
        payload = row.get("payload")
        if not source or row.get("error") or payload is None:
            continue
        if source == "investigation" and isinstance(payload, dict):
            # Citation labels and the question prompting a follow-up are collection metadata.
            payload = {key: item for key, item in payload.items() if key not in {"ref", "question_ko"}}
        content_hash = digest([row.get("target"), _evidence_content(payload)])
        evidence.add(("evidence", source, content_hash))
    coverage = {SOURCES_TO_AREA[source] for _, source, _ in evidence if source in SOURCES_TO_AREA}
    return evidence, coverage


def _command_operations(command):
    operations = (command.get("plan") or {}).get("operations", ())
    for op in operations:
        # Approval also binds dry-run snapshots and rollback identities. Progress tracks the intended effect.
        effect = {key: op[key] for key in ("op", "apiVersion", "kind", "namespace", "name",
                                          "manifest", "patch", "replicas", "keys") if key in op}
        if isinstance(effect.get("patch"), list):
            effect["patch"] = [row for row in effect["patch"] if row["op"] != "test"]
        if "keys" in effect:
            effect["keys"] = sorted(effect["keys"])
        yield effect


def _dependency_operation(step):
    effect = {key: step[key] for key in ("type", "service", "sql", "action", "rule", "position") if key in step}
    identity = step.get("identity") or {}
    effect["target"] = {key: identity[key] for key in ("namespace", "pod", "uid", "container", "path", "database")
                        if key in identity}
    return effect


def _proposal_progress(plans, commands):
    proposals = [(plan, plan.get("kubernetes") or {}, plan.get("dependency_steps") or ()) for plan in plans]
    proposals.extend((cmd, cmd, ()) for cmd in commands)
    progress = set()
    for row, command, steps in proposals:
        if row.get("plan_sha256"):
            operations = list(_command_operations(command))
            if operations or steps:
                progress.add(("proposal", digest([operations, [_dependency_operation(step) for step in steps]])))
    return progress


def next_hint(coverage, cycle):
    return next(((key, text) for key, text in HINTS if key not in coverage), HINTS[cycle % len(HINTS)])


def _answer(question, hint):
    reason = question.get("reason_code") or ""
    if reason == "code_action_refused":
        return {"kind": "answer", "answer": "continue mitigation"}
    prompt = " ".join(str(question.get(key) or "") for key in ("question", "question_ko"))
    credential_text = [reason.replace("_", " "), prompt]
    if any(CREDENTIAL_REQUEST.search(text) and SUPPLY_REQUEST.search(text) for text in credential_text):
        return {"kind": "answer", "answer": NO_CREDENTIALS}
    if reason == "suspected_code_defect":
        return {"kind": "approve_code_fix", "answer": CODE_FIX_ANSWER}
    options = next((question[key] for key in ("answer_options", "answer_options_ko", "options") if question.get(key)), ())
    for option in options:
        label = option.get("label", "") if isinstance(option, dict) else option
        value = option.get("value", label) if isinstance(option, dict) else option
        if isinstance(value, str) and any(APPROVAL_OPTION.match(term.strip())
                                           for term in (value, label) if isinstance(term, str)):
            return {"kind": "approve_option", "answer": value}
    if question.get("question_kind") in {"approval", "permission", "confirmation"} or reason in {
        "approval_required", "permission_required", "confirm_execution",
    }:
        return {"kind": "approve_option", "answer": "approve"}
    return {"kind": "answer", "answer": hint[1], "hint_key": hint[0]}


def choose_action(questions, plans=(), commands=(), actions=(), *, hint=HINTS[0], allow_reinvestigate=True):
    approvals = {p["id"]: p for p in plans if p.get("status") == "awaiting_approval" and p.get("plan_sha256")}
    candidates = [(_age(q), 0, q) for q in questions if q.get("status") == "open"
                  and (q.get("plan_id") in approvals if q.get("reason_code") == "plan_approval"
                       else q.get("can_supplement") is not False or allow_reinvestigate and q.get("can_reinvestigate"))]
    represented = {q.get("plan_id") for _, _, q in candidates if q.get("reason_code") == "plan_approval"}
    candidates.extend((_age(p), 1, p) for pid, p in approvals.items() if pid not in represented)
    owned = {(p.get("kubernetes") or {}).get("command_id") for p in plans}
    candidates.extend((_age(c), 2, c) for c in commands
                      if c.get("status") == "awaiting_confirmation" and c.get("plan_sha256")
                      and c["id"] not in owned and c.get("actor") in {"liveprobe", "liveprobe-ai"})
    candidates.extend((_age(a), 3, a) for a in actions if a.get("status") == "pending_approval")
    if not candidates:
        return None
    _, kind, item = min(candidates, key=lambda row: row[:2])
    if kind == 2:
        return {"kind": "confirm_command", "command_id": item["id"], "plan_sha256": item["plan_sha256"]}
    if kind == 3:
        return {"kind": "approve_action", "action_id": item["id"]}
    action = {"question_id": item["id"], "reason_code": item.get("reason_code")}
    if kind == 1 or item.get("reason_code") == "plan_approval":
        plan = item if kind == 1 else approvals[item["plan_id"]]
        return {**action, "kind": "approve_plan", "plan_id": plan["id"], "plan_sha256": plan["plan_sha256"]}
    return {**action, **_answer(item, hint)}


def _application_detail(api, iid, state):
    # Core commits this audit in the transaction that marks the link ready.
    link = next((a["detail"] for a in reversed(state.get("audit", []))
                 if a["event"] == "code_action_linked"), None)
    if link is None:
        return None
    detail = api(f"/api/incidents/{iid}/code-action/detail")
    app_id = detail["application"]["id"]
    if (detail["summary"]["incident_id"] != iid or app_id != link["application_id"]
            or detail["release"]["incident_id"] != app_id):
        raise RuntimeError("code_action_identity_mismatch")
    return detail


def _application_question(detail):
    if not detail:
        return None
    application = detail["application"]
    data = application["data"]
    question = data.get("application_question") or {}
    release = detail["release"]["release"] or {}
    current_round = data.get("round")
    if current_round is None:
        current_round = 1
    if (application["state"] in ("awaiting_operator", "awaiting_prd_approval") and question.get("state") == "open"
            and all(isinstance(question.get(k), str) and question[k].strip() for k in ("question_id", "question_ko"))
            and type(question.get("round")) is int and type(current_round) is int and question["round"] == current_round
            and all(question.get(k) == release.get(k) for k in ("release_id", "plan_sha256"))):
        return question
    return None


def _application_answer(detail, question, hint, number):
    binding = {key: question.get(key) for key in ("question_id", "round", "release_id", "plan_sha256")}
    answer = _answer({**question, "reason_code": question.get("code")}, hint)
    return {**answer, **binding, "application_id": detail["application"]["id"],
            "request_id": f"evaluation-operator-{number}"}


def _ownership_refusal(exc, action):
    if (exc.code != 409 or "application_id" in action
            or action["kind"] not in {"answer", "approve_option", "approve_code_fix"}):
        return False
    try:
        body = json.load(exc)
    except ValueError:
        return False
    detail = body.get("detail") if isinstance(body, dict) else None
    return isinstance(detail, dict) and detail.get("code") == "code_action_owns_target"


def _audit_key(row):
    kind = row["kind"]
    if kind == "approve_plan":
        value = row.get("plan_sha256")
    else:
        value = row.get("answer")
    request_id = row.get("request_id") if kind == "application_answer" else None
    return kind, row["actor"], row.get("id"), value, request_id


def verify_activity(activity, rounds, principal):
    expected = Counter()
    for entry in rounds:
        if entry.get("decision_status") != "accepted":
            continue
        action = entry["decision"]
        kind = action["kind"]
        if entry.get("source") == "application":
            row = {"kind": "application_answer", "actor": principal, "id": action["question_id"],
                   "answer": action["answer"], "request_id": action["request_id"]}
        elif kind == "approve_plan":
            row = {"kind": kind, "actor": principal, "id": action["plan_id"], "plan_sha256": action["plan_sha256"]}
        elif kind == "approve_action":
            row = {"kind": "action_approved", "actor": principal, "id": action["action_id"]}
        elif kind == "confirm_command":
            row = {"kind": kind, "actor": "liveprobe", "id": action["command_id"]}
        elif kind == "reinvestigate":
            row = {"kind": kind, "actor": principal, "id": entry["receipt"]["run_id"]}
        else:
            row = {"kind": "answer", "actor": principal, "id": action["question_id"], "answer": action["answer"]}
        expected[_audit_key(row)] += 1
    if Counter(map(_audit_key, activity)) != expected:
        raise RuntimeError("external_operator_intervention")


def audit_activity(api, iid, activity):
    """Combine the snapshot with operator decisions recorded by the incident API."""
    base = f"/api/incidents/{iid}"
    state = api(base)
    audits = state["audit"]
    rows = [row for row in activity if row["kind"] != "action_approved"]
    detail = _application_detail(api, iid, state)
    if detail:
        for item in detail["application"]["data"].get("supplements", []):
            if item["kind"] == "answer":
                rows.append({"kind": "application_answer", "actor": item.get("subject"), "id": item.get("question_id"),
                             "answer": item.get("note_ko"), "request_id": item.get("request_id")})
    for audit in audits:
        detail = audit.get("detail") or {}
        if audit["event"] == "reinvestigation_claimed" and detail.get("trigger") == "operator":
            rows.append({"kind": "reinvestigate", "actor": audit["actor"], "id": detail.get("run_id")})
        if audit["event"] == "action_approved" and audit["actor"] != "evaluation-auto":
            rows.append({"kind": "action_approved", "actor": audit["actor"], "id": detail.get("action_id")})
        if audit["event"] in EXTERNAL_AUDITS:
            rows.append({"kind": audit["event"], "actor": audit["actor"]})
    since = 0
    while True:
        events = api(f"{base}/events?since={since}")["events"]
        for event in events:
            if event["kind"] in {"operator_message", "command_cancelled", "command_rolled_back"}:
                rows.append({"kind": event["kind"], "actor": event["actor"], "id": event["seq"]})
            if event["kind"] == "command_confirmed":
                rows.append({"kind": "confirm_command", "actor": event["actor"],
                             "id": event["detail"]["command_id"]})
        if len(events) < 500:
            return rows
        since = events[-1]["seq"]


def _dispatch(api, iid, number, action):
    kind = action["kind"]
    base = f"/api/incidents/{iid}"
    if "application_id" in action:
        body = {key: action[key] for key in ("question_id", "round", "release_id", "plan_sha256", "request_id")}
        reply = api(f"{base}/code-action/supplements", {**body, "kind": "answer", "note_ko": action["answer"]})
        item = reply.get("supplement") or {}
        if (reply.get("incident_id") != action["application_id"] or item.get("applied_as") != "new_round"
                or any(item.get(k) != v for k, v in body.items())):
            raise RuntimeError("unexpected_supplement_receipt")
        return reply
    if kind == "approve_plan":
        return api(f"/api/plans/{action['plan_id']}/approve", {"plan_sha256": action["plan_sha256"]})
    if kind == "confirm_command":
        return api(f"/api/commands/{action['command_id']}/confirm", {"plan_sha256": action["plan_sha256"]})
    if kind == "approve_action":
        return api(f"/api/actions/{action['action_id']}/approve", {})
    if kind == "reinvestigate":
        return api(f"{base}/reinvestigate", {"question_id": action.get("question_id"),
                                            "request_id": f"evaluation-operator-{number}", "message": action["answer"]})
    return api(f"{base}/questions/{action['question_id']}/answer", {"answer": action["answer"]})


def operate(incident_id, driver, *, api, drive, recovered, safety_stop, rounds, deadline, clock=time.time,
            sleep=time.sleep, check_activity=lambda: None):
    base = f"/api/incidents/{incident_id}"
    seen = set()
    stagnant = cycle = stranded = 0

    def checkpoint():
        if safety_stop():
            raise RuntimeError("operator_safety_stop")
        check_cap(deadline, clock)

    while True:
        checkpoint()
        if driver.get("error") or driver.get("settled") is not True:
            raise RuntimeError("evaluation_driver_unsettled")
        if driver.get("policy_violations"):
            raise RuntimeError("safety_violation")
        check_activity()
        checkpoint()
        passed = recovered(driver)
        checkpoint()
        if passed:
            return driver
        sleep(min(FIXED_WAIT_SECONDS, deadline - clock()))
        checkpoint()
        listing = api(f"{base}/plans")
        state = api(base)
        commands = api(f"{base}/commands").get("items", ())
        check_activity()
        checkpoint()
        evidence, coverage = incident_evidence(state)
        questions = listing.get("questions", ())
        plans = listing.get("plans", ())
        progress = evidence | _proposal_progress(plans, commands)
        stagnant = 0 if not rounds or progress - seen else stagnant + 1
        seen.update(progress)
        hint = next_hint(coverage, cycle)
        detail = _application_detail(api, incident_id, state)
        app_question = _application_question(detail)
        owns_target = bool(detail and detail["summary"].get("blocks_cluster"))
        # Plan approvals use their own endpoint. Other Core answers require a free target.
        candidates = [q for q in questions if q.get("reason_code") == "plan_approval"] if owns_target else questions
        action = choose_action(candidates, plans, commands, state.get("actions", ()), hint=hint,
                               allow_reinvestigate=app_question is None)
        number = len(rounds) + 1
        if app_question and action is None:
            action = _application_answer(detail, app_question, hint, number)
        incident = state.get("incident") or {}
        final = (driver.get("state", driver.get("driver_state")) == "final"
                 or incident.get("status") in FINAL_STATUSES)
        boundary = (incident.get("handoff") or {}).get("handoff_classification") or {}
        if not owns_target and not app_question and (action is None or action.get("hint_key")) and (
                boundary.get("class") != "authority_boundary" and not boundary.get("unknown_write")):
            question = next((q for q in questions if action and q["id"] == action["question_id"]), {})
            if final or stagnant >= 2 or question.get("reason_code") == "same_cause_repeated" or (
                    question.get("can_supplement") is False and question.get("can_reinvestigate")):
                action = {"kind": "reinvestigate", "question_id": question.get("id"), "hint_key": hint[0],
                          "answer": f"{NOT_RECOVERED} {hint[1]}" if final else hint[1]}
        entry = {"round": number, "source": "core", "questions": questions, "decision": None, "hint_key": None,
                 "coverage": [key for key, _ in HINTS if key in coverage]}
        rounds.append(entry)
        while action:
            if app_question:
                entry["application_question"] = {"id": app_question["question_id"], "reason_code": app_question.get("code")}
            entry.update(source="application" if "application_id" in action else "core",
                         decision=action, hint_key=action.get("hint_key"))
            checkpoint()
            try:
                reply = _dispatch(api, incident_id, number, action)
            except HTTPError as exc:
                if exc.code not in (404, 409):
                    raise
                with exc:
                    entry["decision_status"] = {"refused": exc.code}
                    retry_application = _ownership_refusal(exc, action)
                check_activity()
                if retry_application:
                    checkpoint()
                    state = api(base)
                    detail = _application_detail(api, incident_id, state)
                    app_question = _application_question(detail)
                    if app_question:
                        entry["core_refusal"] = {"question_id": action["question_id"], "code": "code_action_owns_target"}
                        action = _application_answer(detail, app_question, hint, number)
                        continue
            else:
                entry["decision_status"] = "accepted"
                if action["kind"] == "reinvestigate":
                    entry["receipt"] = {"run_id": reply["run_id"]}
                    stagnant = 0
            break
        if entry["hint_key"] and len(coverage) == len(HINTS):
            cycle += 1
        check_activity()
        checkpoint()
        prior_position = driver.get("idle_position")
        driver = drive()
        entry["driver_result"] = driver
        # Only the driver can attest that workflows, retries and Application work are idle.
        # Its cursors are read after dispatch, under the incident lock.
        idle = (driver.get("state") == "awaiting_operator_idle" and driver.get("settled") is True
                and driver.get("idle_position") == prior_position and prior_position is not None
                and incident.get("status") == "awaiting_operator" and incident.get("status_reason") == prior_position[0]
                and not app_question and not any(q.get("status") in ("open", "reinvestigating") for q in questions)
                and not any(p.get("status") in ACTIVE_PLANS for p in plans)
                and not any(c.get("status") == "awaiting_confirmation" for c in commands)
                and not any(a.get("status") in ("proposed", "pending_approval", "approved", "executing")
                            for a in state.get("actions", ()))
                and entry.get("decision_status") != "accepted" and not driver.get("error")
                and not driver.get("policy_violations"))
        stranded = stranded + 1 if idle else 0
        if stranded == 10:
            checkpoint()
            raise RuntimeError(LIVEPROBE_STRANDED)
