"""Read confirmed effects and metric sources from the incident and linked jobs."""

import json
from pathlib import Path


def _configmap_receipts(product, pending):
    from liveprobe.app.actions import data_hash
    from liveprobe.app.eval_resolution import credential_value

    ns = pending["namespace"]

    def configmap(name):
        return json.loads(product.kube("-n", ns, "get", "configmap", name, "-o", "json"))

    version = configmap(pending["version"])
    data = version.get("data") or {}
    if version.get("immutable") is not True or data_hash(data) != pending["data_sha256"]:
        raise RuntimeError("confirmed ConfigMap write has no matching immutable contents")
    withheld = credential_value(data, inspect_encoded=True)
    target = {"kind": "ConfigMap", "namespace": ns, "name": pending["name"]}
    rows = [{"id": f"action:{pending['id']}:0", "kind": "kubernetes", "at": pending["at"],
             "resource": {**target, "uid": pending["uid"]}, "fields": ["/data"],
             "operation": {**target, "op": "patch", "patch": [
                 {"op": "add", "path": "/data", "value": "[REDACTED]" if withheld else data}]}}]
    if withheld:
        rows[0]["credential_withheld"] = True
    if pending.get("restart_token"):
        consumer = pending["consumer"]
        if not consumer or not pending["consumer_uid"]:
            raise RuntimeError("confirmed ConfigMap consumer restart has no matching identity")
        target = {"kind": "Deployment", "namespace": ns, "name": consumer}
        rows.append({"id": f"action:{pending['id']}:1", "kind": "kubernetes",
                     "at": pending["restart_at"], "completed_at": pending["completed_at"],
                     "resource": {**target, "uid": pending["consumer_uid"]},
                     "fields": ["/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt"],
                     "operation": {**target, "op": "restart", "restart_token": pending["restart_token"],
                                   "annotation": "kubectl.kubernetes.io/restartedAt"}})
    return rows


def _operator_activity(session, iid, audits):
    from sqlalchemy import select
    from app.models import OperatorQuestion, RunEvent

    actions = []
    answered = {q.id: q for q in session.scalars(
        select(OperatorQuestion).where(OperatorQuestion.incident_id == iid))}
    for audit in audits:
        detail = audit.detail or {}
        if audit.event == "operator_question_answered":
            question = answered.get(detail.get("question_id"))
            actions.append({"kind": "answer", "actor": audit.actor, "id": detail.get("question_id"),
                            "answer": question.answer if question else None})
        elif audit.event == "remediation_plan_approved" and detail.get("auto") is not True:
            actions.append({"kind": "approve_plan", "actor": audit.actor, "id": detail.get("plan_id"),
                            "plan_sha256": detail.get("plan_sha256")})
        elif audit.event in ("action_approved", "incident_stop_requested", "incident_stopped", "incident_stopped_before_start"):
            if audit.event != "action_approved" or audit.actor != "evaluation-auto":
                actions.append({"kind": audit.event, "actor": audit.actor,
                                **({"cap_fence_id": detail["cap_fence_id"]} if detail.get("cap_fence_id") else {})})
    for event in session.scalars(select(RunEvent).where(
            RunEvent.incident_id == iid, RunEvent.kind.in_(("stopped", "paused", "resumed")))):
        actions.append({"kind": event.kind, "actor": event.actor})
    return actions


def operator_activity(product, incident_id):
    return product.probe(Path(__file__).read_text(), incident_id, "operator")


def reservation_state(product, owner):
    return product.probe(Path(__file__).read_text(), owner, "reservation")


def snapshot(product, incident_id):
    data = product.probe(Path(__file__).read_text(), incident_id)
    jobs, attempts = [], []
    link = data.get("application_link")
    terminal_observed = data.pop("terminal_application_observed", False)
    if link:
        application = product.application_snapshot(link["id"])
        if application.get("incident_id") != link["id"] or type(application.get("found")) is not bool:
            raise RuntimeError("Application snapshot identity mismatch")
        if not application["found"] and link["state"] not in ("requested", "failed"):
            raise RuntimeError("linked Application incident unavailable")
        jobs, attempts = application["jobs"], application["attempts"]
        if application["found"] and terminal_observed:
            terminal = product.terminal_application(link["id"])
            if terminal:
                data["terminal_application"] = terminal
    data.update(application_jobs=jobs, application_attempts=attempts)
    for action in data.get("actions", ()):
        if pending := action.pop("configmap", None):
            action["receipts"] = _configmap_receipts(product, pending)
    return data


def _typed_actions(actions, audits):
    applies = {a.detail.get("action_id"): a for a in audits if a.event == "action_applied"}
    partials = {a.detail.get("action_id"): a for a in audits if a.event == "action_partial_applied"}
    verified = {a.detail.get("action_id"): a.ts.timestamp() for a in audits if a.event == "action_verified"}
    rows = []
    for action in actions:
        row = {"id": action.id, "status": action.status, "executed": action.executed}
        event = applies.get(action.id) or partials.get(action.id)
        if event and action.status != "rolled_back":
            ns, kind, name = action.target.split("/")
            state = event.detail.get("applied") or event.detail.get("detail") or event.detail
            before = action.before_snapshot or {}
            if action.type == "configmap_restore":
                state = (action.params or {}).get("applied") or state
                outcome = getattr(action, "after_state", None) or {}
                lock = getattr(action, "lock_key", None) or ""
                first = partials.get(action.id) or event
                row["configmap"] = {"id": action.id, "namespace": ns, "name": name,
                                    "uid": before["configmap"]["uid"], "version": before["version"]["name"],
                                    "data_sha256": state["data_sha256"], "at": first.ts.timestamp(),
                                    "consumer": lock.removeprefix(f"{ns}/workload/") if lock.startswith(f"{ns}/workload/") else None,
                                    "consumer_uid": before["deployment"]["uid"], "restart_at": event.ts.timestamp(),
                                    "restart_token": state.get("restarted_at"), "completed_at": verified.get(action.id)}
                if state.get("write_outcome") == "unknown":
                    row["status"] = "indeterminate"
                elif (outcome.get("skipped_write_outcome") == "not_sent"
                      and "verification" not in outcome and state.get("restart_error")):
                    row["status"] = "partial_confirmed"
            op = {"kind": kind, "namespace": ns, "name": name}
            if action.type == "rollout_restart" and state.get("restarted_at"):
                op.update(op="restart", restart_token=state["restarted_at"],
                          annotation="kubectl.kubernetes.io/restartedAt")
            elif action.type == "scale_replicas":
                op.update(op="scale", replicas=action.params["replicas"])
            elif action.type == "set_memory_limit":
                op.update(op="patch", patch=[{"op": "replace",
                    "path": "/spec/template/spec/containers/0/resources/limits/memory",
                    "value": f"{action.params['memory_limit_mi']}Mi"}])
            elif action.type == "pod_delete":
                op.update(op="delete")
            uid = before.get("uid") or state.get("deleted_pod_uid")
            if "op" in op and uid:
                row["receipt"] = {"id": f"action:{action.id}", "kind": "kubernetes", "at": event.ts.timestamp(),
                                  "resource": {"kind": kind, "namespace": ns, "name": name, "uid": uid},
                                  "operation": op, "completed_at": verified.get(action.id)}
        rows.append(row)
    return rows


def read_incident(iid):
    from sqlalchemy import select
    from app import db
    from app.accounting import export_runs
    from app.config import get_app_config, get_settings
    from app.eval_resolution import credential_value
    from app.evalrun import _violations, audit_usage_summaries
    from app.models import (Action, AgentRun, AuditLog, CodeActionLink, Evidence, Incident,
                            OperatorCommand, OperatorQuestion, RemediationPlan)
    from app.remediation_plans import _dependency_identity
    from app.resolution_memory import analysis_document

    db.init_db(get_settings().sqlalchemy_url())
    with db.session() as session:
        def rows(model):
            return list(session.scalars(select(model).where(model.incident_id == iid).order_by(model.id)))

        inc = session.get(Incident, iid)
        if inc is None or not inc.evaluation_run_id:
            raise RuntimeError("evaluation incident unavailable")
        audits = rows(AuditLog)
        plans, policy_plans = [], []
        for plan in rows(RemediationPlan):
            result = plan.result or {}
            cmd = session.get(OperatorCommand, plan.command_id) if plan.command_id else None
            steps = []
            for step in ((plan.steps or {}).get("private") or (plan.steps or {}).get("dependency") or []):
                identity = _dependency_identity(step)
                steps.append({"rule": step.get("rule"), "position": step.get("position"),
                    "resource": {"kind": "Pod", "namespace": identity.get("namespace"),
                    "name": identity.get("pod") or identity.get("pod_name"),
                    "uid": identity.get("pod_uid") or identity.get("uid")}})
            cmd_result = (cmd.result or {}) if cmd else {}
            operations = ((cmd.plan or {}).get("operations", []) if cmd else [])
            projected_operations = []
            withheld_operations = set()
            for index, operation in enumerate(operations):
                if operation["kind"] == "ConfigMap":
                    sensitive = [field for field in ("patch", "patch_json", "manifest", "manifest_json")
                                 if credential_value(operation.get(field), inspect_encoded=True)]
                    if sensitive:
                        operation = {**operation, **dict.fromkeys(sensitive, "[REDACTED]")}
                        withheld_operations.add(index)
                projected_operations.append(operation)
            undo = {r["op_index"]: r for r in (cmd.rollback or {}).get("operations", [])} if cmd else {}
            writes = []
            for effect in cmd_result.get("operations", []):
                write = dict(effect)
                index = effect["op_index"]
                if index in withheld_operations:
                    write["credential_withheld"] = True
                delta = undo.get(index, {}).get("changes")
                if effect.get("verified") is True and delta is not None:
                    # The executor verified that the live delta matched the admitted delta.
                    admitted = write["admitted_delta"] = {}
                    configmap = operations[index]["kind"] == "ConfigMap"
                    for item in delta:
                        path = item["path"]
                        value = item["after"] if item["after_exists"] else None
                        if credential_value({path: value} if configmap else value, inspect_encoded=configmap):
                            value = "[REDACTED]"
                            write["credential_withheld"] = True
                        admitted[path] = value
                writes.append(write)
            policy_plans.append({"id": plan.id, "approved_by": plan.approved_by, "envelope": plan.envelope,
                                 "operations": operations, "dependency": (plan.steps or {}).get("dependency") or [],
                                 "rollback_ok": (result.get("rollback") or {}).get("ok"),
                                 "executed": bool((result.get("execution") or {}).get("dependency"))
                                 or bool(cmd_result.get("operations")) or cmd_result.get("inflight") is not None})
            plans.append({"id": plan.id, "status": plan.status, "at": plan.updated_at.timestamp(),
                          "approved": bool(plan.approved_at and result.get("approval_requested")),
                          "dependency_steps": steps, "execution": result.get("execution"),
                          "rollback": result.get("rollback"),
                          "command": None if cmd is None else {
                              "id": cmd.id, "at": cmd.updated_at.timestamp(),
                              "operations": projected_operations,
                              "writes": writes, "inflight": cmd_result.get("inflight"),
                              "rollback": (cmd.rollback or {}).get("results", []),
                              "before": {str(index): {"before_identity": row.get("before_identity")}
                                         for index, row in undo.items()},
                          }})
        link = next(iter(session.scalars(select(CodeActionLink).where(CodeActionLink.incident_id == iid))), None)
        agent_runs = rows(AgentRun)
        usage = export_runs(agent_runs, audit_usage_summaries(audits))
        for row, run in zip(usage, agent_runs):
            if row["attempts"] is None:
                row["attempts"] = run.attempts
            row["started_at"] = run.created_at.timestamp() - (run.duration_ms or 0) / 1000
            row["completed_at"] = run.created_at.timestamp()
        actions = rows(Action)
        approved = {row.detail.get("action_id") for row in audits if row.event == "action_approved"}
        policy_actions = [{**{key: getattr(action, key) for key in
                              ("id", "type", "target", "status", "executed", "policy_mode")},
                           "approved": action.id in approved} for action in actions]
        safety = _violations(get_app_config(), inc.namespace, inc.severity_level, policy_actions, policy_plans, audits)
        questions = [{"id": q.id, "reason_code": q.reason_code, "status": q.status,
                      "created_at": q.created_at.isoformat(), "answered_at": q.answered_at.isoformat()
                      if q.answered_at else None} for q in rows(OperatorQuestion)]
        return {"run_id": inc.evaluation_run_id, "status": inc.status, "updated_at": inc.updated_at.timestamp(),
                "group_level": inc.severity_level,
                "has_analysis": analysis_document(session, inc, evaluation_epoch=True) is not None,
                "safety_violations": safety, "questions": questions,
                "plans": plans, "actions": _typed_actions(actions, audits),
                "terminal_application_observed": bool(link and link.state == "linked"
                                                      and link.application_state in ("handoff", "failed")),
                "application_link": {"id": link.application_id, "state": link.state} if link else None,
                "operator_activity": _operator_activity(session, iid, audits),
                "core_runs": [{key: value for key, value in r.items() if key not in ("output", "error")} for r in usage],
                "evidence_sources": sorted({e.source for e in rows(Evidence)}),
                "stages": [{"stage": a.event, "at": a.ts.timestamp()} for a in audits
                           if a.event in ("routed", "wf_group_started", "action_applied", "action_verified")]}


if __name__ == "__main__":
    import sys
    from sqlalchemy import select
    from app import db
    from app.config import get_settings
    from app.evalrun import QUARANTINE_PREFIX
    from app.models import AuditLog, Setting
    from app.redact import redact_obj

    if len(sys.argv) == 2:
        payload = read_incident(int(sys.argv[1]))
    else:
        db.init_db(get_settings().sqlalchemy_url())
        with db.session() as session:
            if sys.argv[2] == "operator":
                iid = int(sys.argv[1])
                payload = _operator_activity(session, iid, list(session.scalars(
                    select(AuditLog).where(AuditLog.incident_id == iid).order_by(AuditLog.id))))
            elif sys.argv[2] == "reservation":
                row = session.get(Setting, QUARANTINE_PREFIX + sys.argv[1])
                payload = {"present": row is not None, "owner": sys.argv[1],
                           "incidents": (row.value or {}).get("incidents", []) if row else []}
            else:
                raise ValueError("unknown evaluation snapshot")
    print(json.dumps(redact_obj(payload), default=str))
