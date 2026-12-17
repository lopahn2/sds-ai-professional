"""Evaluation entry point: analyse ONE already-injected fault for ONE arm and print a kan59-run-output/v1 record.

    python -m app.evalrun lock|unlock
    python -m app.evalrun lock --namespace dev --workload inventory --owner trial --ttl 600
    python -m app.evalrun lock-status|unlock --namespace dev --workload inventory --owner trial --token-stdin
    python -m app.evalrun run --case F1-01 --target inventory --signal image_pull --arm '<json>'

Runs inside the liveprobe-api pod (same image, DB, kube client, Codex homes and RAG as production) so an arm is the
real engine path, not a re-implementation. The hidden catalog labels are never read here: the harness passes only the
public case view (id, target, expected_signal). Only subscription Codex CLI is used (no API key, no Claude).

stdout: log lines, then exactly one final line `EVALRUN_RESULT {json}`.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import time
from contextlib import contextmanager
from threading import Timer
from datetime import datetime, timezone
from functools import lru_cache

from . import application_io
from .accounting import export_runs, summarize_runs
from .eval_contract import ACTIVE_PLANS
from .evalguard import HBA_RESERVED_FIELD, hba_reservation_allows, kubernetes_fields_allow

RESULT_PREFIX = "EVALRUN_RESULT "
SCHEMA = "kan59-run-output/v2"
FIXED_LEVELS = ("SIMPLE", "NORMAL", "COMPLEX")
MEMORY_SEARCH_EVENT = "evaluation_memory_search"

SIGNAL = {  # public expected_signal -> (reason, kind)
    "image_pull": ("ErrImagePull", "Deployment"), "crash_loop": ("CrashLoopBackOff", "Deployment"),
    "oom_killed": ("TargetWorkloadOOMKilled", "Deployment"), "no_endpoints": ("NoEndpoints", "Service"),
    "slow_response": ("TargetHighLatency", "App"), "pool_exhaustion": ("TargetConnectionPoolExhausted", "App"),
    "upstream_5xx": ("OrderHigh5xxRate", "App"),
}

# Group role names that the fixed multi-agent arm maps onto the arm spec's five roles.
FIXED_ROLE_MAP = {"k8s_log_analyst": "signal_analyst", "cause_reasoner": "evidence_curator",
                  "challenger": "safety_verifier", "recovery_planner": "result_verifier",
                  "group_verifier": "result_verifier"}

# Deterministic cause classifier (first match wins; ordered most-specific first). It reads the model's own words only.
CAUSE_PATTERNS = (
    ("memory_exhaustion", r"oomkill|\boom\b|out of memory|memory (limit|exhaust|pressure)|(exit|with) code 137\b"),
    ("image_pull_failure", r"imagepull|errimagepull|image ?pull|pull(ing)? (the |a )?(container )?image|"
                           r"(nonexistent|non-existent|missing|invalid|bad|wrong|unknown|unavailable|inaccessible|does[- ]not[- ]exist)"
                           r"[^.]{0,60}(image|tag)|(image|tag)[^.]{0,60}(nonexistent|non-existent|does not exist|not found|invalid|"
                           r"cannot be pulled|can't be pulled|manifest unknown)|invalidimage|manifest unknown"),
    ("service_selector_mismatch", r"selector"),
    ("db_pool_exhaustion", r"connection pool|pool exhaust|hikari|too many connections|pool (is )?(held|full|saturat|exhaust)|"
                           r"(held|leaked|exhausted) (db |database )?connections"),
    ("dependency_latency", r"latenc|slow (response|request|down|call)|timeouts?\b|\bp9[59]\b|delayed? responses?"),
    ("process_crash", r"crash ?loop|crashed|panic|terminated with|restarting failed container|exit code [1-9]|"
                      r"container (keeps|is) (crash|restart|exit)|"
                      # closing-88: the same statement in other words ("exited with code 70", "repeatedly exits").
                      r"exit(s|ed|ing)?( repeatedly)? with (a )?(non-?zero\b|(exit |status )?(code|status) [1-9][0-9]{0,2}\b)|"
                      r"repeated(ly)? (container )?(exits|exited|exiting)\b"),
    ("endpoint_unavailable", r"no (ready )?endpoints|zero (ready )?endpoints|endpoints? (are |is )?(empty|missing|unavailable|off|0)|"
                             r"not ready|readiness|(unready|unavailable) (pods?|backends?)|no healthy upstream"),
)



QUARANTINE_PREFIX = "evaluation-quarantine:"
DRIVER_PREFIX = "evaluation-driver:"
SETTLEMENT_EVENT = "evaluation_case_settled"
FINAL_INCIDENTS = ("resolved", "recovery_review", "closed", "failed", "handed_off")
RESTART_FIELD = "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt"
COMMAND_RESTART_FIELD = "/spec/template/metadata/annotations/liveprobe.io~1restarted-at"
IMAGE_FIELD = "/spec/template/spec/containers/0/image"
MEMORY_FIELD = "/spec/template/spec/containers/0/resources/limits/memory"


class EvaluationDeadlineReached(RuntimeError):
    pass


class EvaluationConfigMismatch(RuntimeError):
    pass


def require_revision(s, *, minimum: int = 14) -> None:
    from sqlalchemy import text

    heads = s.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    if len(heads) != 1 or not re.fullmatch(r"\d{4}", heads[0]) or int(heads[0]) < minimum:
        raise RuntimeError(f"evaluation requires database revision {minimum:04d} or later")


def quarantines(s):
    from sqlalchemy import select
    from .models import Setting

    return [row.value for row in s.scalars(select(Setting).where(Setting.key.startswith(QUARANTINE_PREFIX)))]


def dependency_keys(cfg, namespace: str, workload: str) -> set[str]:
    # The registry historically has no workload mapping. An unmapped service may be shared.
    return {service.name for service in cfg.autonomy.dependency_services
            if not getattr(service, "workloads", None)
            or workload in service.workloads or f"{namespace}/{workload}" in service.workloads}


def quarantine_blocks(s, cfg, *, namespace: str | None = None, workload: str | None = None,
                      resource: tuple[str, str, str] | None = None, dependency: str | None = None,
                      incident_id: int | None = None) -> bool:
    """Current quarantine overlap for an intake or remote target, excluding only its case driver."""
    own = _driver(s, incident_id).get("reservation") if incident_id is not None else None
    dependencies = dependency_keys(cfg, namespace, workload) if namespace and workload else set()
    if dependency:
        dependencies.add(dependency)
    return any(row["owner"] != own and (
        f"{namespace}/{workload}" in row["workloads"] or dependencies.intersection(row["dependencies"])
        or (resource is not None and resource in _resources(row["mutable_resources"]))
    ) for row in quarantines(s))


def _resources(resources: list, *, extra_kinds=()) -> dict:
    from .eval_contract import SHA256

    if not isinstance(resources, list) or not resources:
        raise ValueError("requires_dedicated_namespace: no complete mutable_resources reservation")
    by_target = {}
    for row in resources:
        if not isinstance(row, dict):
            raise ValueError("invalid mutable_resources entry")
        kind, namespace, name, fields = (row.get(k) for k in ("kind", "namespace", "name", "fields"))
        uid = row.get("uid")
        values = row.get("receipt_value_hashes", {})
        if (kind not in {"Deployment", "Service", "ConfigMap", "StatefulSet", "NetworkPolicy", "CronJob", "Job", "Pod", *extra_kinds}
                or not all(isinstance(x, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,127}", x)
                           for x in (namespace, name))
                or not isinstance(fields, list) or not fields
                or not all(isinstance(field, str) and field.startswith("/") and len(field) > 1 for field in fields)
                or (HBA_RESERVED_FIELD in fields and kind != "Pod")
                or (uid is not None and (not isinstance(uid, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", uid)))
                or not isinstance(values, dict)
                or any(not kubernetes_fields_allow(fields, [path]) or not isinstance(hashes, list)
                       or not all(isinstance(value, str) and re.fullmatch(SHA256, value) for value in hashes)
                       for path, hashes in values.items())
                or (kind, namespace, name) in by_target):
            raise ValueError("invalid mutable_resources entry")
        by_target[kind, namespace, name] = tuple(fields)
    return by_target


def _resource_uids(resources):
    return {(row["kind"], row["namespace"], row["name"]): row.get("uid") for row in resources}


def lock_case_targets(s, resources, dependencies=()) -> None:
    """Use before claim row locks, through commit of the claim and quarantine check."""
    from .evalguard import lock_incident_fingerprint

    keys = {f"evaluation-object:{namespace}/{kind}/{name}" for kind, namespace, name in resources}
    keys.update(f"evaluation-dependency:{name}" for name in dependencies)
    for key in sorted(keys):
        lock_incident_fingerprint(s, key)


def _inflight_targets_overlap(s, cfg, targets, dependencies) -> bool:
    from sqlalchemy import or_, select
    from .commands import operation_kind
    from .models import Action, AuditLog, OperatorCommand, RemediationPlan

    def hits(operations):
        return any((operation_kind(op), op.get("namespace"), op.get("name")) in targets for op in operations)

    def unsettled(incident_id):
        return ~select(AuditLog.id).where(AuditLog.event == SETTLEMENT_EVENT,
                                         AuditLog.incident_id == incident_id).exists()

    # The sending transaction may belong to an incident outside the reserved workload.
    commands = s.scalars(select(OperatorCommand).where(unsettled(OperatorCommand.incident_id), or_(
        OperatorCommand.status.in_(("executing", "rolling_back", "indeterminate")),
        OperatorCommand.result["inflight"].as_integer().is_not(None),
        OperatorCommand.rollback["inflight"].as_integer().is_not(None),
    )))
    if any(hits((row.plan or {}).get("operations") or []) for row in commands):
        return True

    actions = s.scalars(select(Action).where(unsettled(Action.incident_id),
                                           Action.status.in_(("approved", "executing", "indeterminate"))))
    for action in actions:
        namespace, _, target = action.target.partition("/")
        kind, _, name = target.partition("/")
        if (kind, namespace, name) in targets:
            return True
        if action.type == "configmap_restore" and (
                "Deployment", namespace, (action.params or {}).get("workload")) in targets:
            return True

    service_namespaces = {item.name: item.namespace for item in cfg.autonomy.dependency_services}
    plans = s.execute(select(RemediationPlan, OperatorCommand).outerjoin(
        OperatorCommand, OperatorCommand.id == RemediationPlan.command_id
    ).where(unsettled(RemediationPlan.incident_id),
            or_(RemediationPlan.status.in_(("approved", "executing", "verifying")),
                RemediationPlan.result["question_code"].as_string() == "rollback_incomplete")))
    for plan, command in plans:
        if command and hits((command.plan or {}).get("operations") or []):
            return True
        steps = plan.steps or {}
        receipts = ((plan.result or {}).get("execution") or {}).get("dependency") or []
        for step in [*(steps.get("private") or steps.get("dependency") or []), *receipts]:
            identity = step.get("identity") or {}
            service = step.get("service") or identity.get("service") or step.get("target")
            pod = identity.get("pod") or identity.get("pod_name") or step.get("pod") or step.get("pod_name")
            namespace = identity.get("namespace") or step.get("namespace") or service_namespaces.get(service)
            if service in dependencies or ("Pod", namespace, pod) in targets:
                return True
    return False


def reserve_case(cfg, owner: str, workloads: list[str], resources: list, ttl: int) -> None:
    from . import db, evalguard
    from .models import Setting
    from .unified import target_lock

    targets = set(_resources(resources))
    if any("uid" not in row for row in resources) or len({row["uid"] is None for row in resources}) != 1:
        raise ValueError("evaluation resources require UIDs or a fully absent fixture baseline")
    if not re.fullmatch(r"[a-f0-9]{32}", owner) or not workloads or not 1 <= ttl <= 86400:
        raise ValueError("invalid evaluation reservation identity")
    scope = [tuple(item.split("/", 1)) for item in workloads]
    if any(len(item) != 2 or item[0] != "dev" or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", item[1])
           for item in scope) or any(namespace != "dev" for _, namespace, _ in targets):
        raise ValueError("evaluation reservation requires dev workloads and objects")
    if not cfg.is_active_environment("dev"):
        raise RuntimeError("the evaluation namespace is not active")
    dependencies = set().union(*(dependency_keys(cfg, *item) for item in scope))
    with db.session() as s:
        require_revision(s)
        evalguard.lock_incident_fingerprint(s, QUARANTINE_PREFIX)
        lock_case_targets(s, targets, dependencies)
        known_workloads = set(cfg.dependencies) | set(cfg.safe_actions.deployments)
        known_workloads.update(callee for callees in cfg.dependencies.values() for callee in callees)
        known_workloads.update(binding.rsplit("/", 1)[-1] for service in cfg.autonomy.dependency_services
                               for binding in service.workloads)
        fingerprints = set(workloads) | {
            f"{namespace}/{workload}" for namespace in cfg.target_namespaces for workload in known_workloads
            if dependency_keys(cfg, namespace, workload) & dependencies
        } | {
            f"{namespace}/{name}" for kind, namespace, name in targets if kind == "Deployment"
        }
        guarded_workloads = sorted(fingerprints)
        guarded_scope = [tuple(workload.split("/", 1)) for workload in guarded_workloads]
        for fingerprint in guarded_workloads:
            evalguard.lock_incident_fingerprint(s, fingerprint)
        for item in guarded_scope:
            target_lock(s, *item)
        if any(set(workloads) & set(row["workloads"]) or dependencies & set(row["dependencies"])
               or targets & set(_resources(row["mutable_resources"])) for row in quarantines(s)):
            raise RuntimeError("evaluation reservation overlaps quarantine")
        lock = s.get(Setting, evalguard.KEY)
        if lock and (lock.value or {}).get("owner"):
            raise RuntimeError("evaluation lock still has an owner")
        if any(evalguard.workload_lease_active(s, *item) or evalguard._target_busy(s, *item) for item in guarded_scope):
            raise RuntimeError("evaluation workload already has an active owner")
        if _inflight_targets_overlap(s, cfg, targets, dependencies):
            raise RuntimeError("evaluation target has an in-flight command, action or plan")
        s.add(Setting(key=QUARANTINE_PREFIX + owner, value={
            "owner": owner, "workloads": sorted(set(workloads)), "dependencies": sorted(dependencies),
            "mutable_resources": resources, "guarded_workloads": guarded_workloads,
            "until": datetime.fromtimestamp(time.time() + ttl, timezone.utc).isoformat(),
        }))
        # The plan, action and intake boundaries read these keys in their own transactions.
        for key, details in _quarantine_targets(guarded_scope, dependencies):
            if s.get(Setting, key) is not None:
                raise RuntimeError("evaluation target is already quarantined")
            s.add(Setting(key=key, value={**details, "evaluation_run_id": owner}))


def _quarantine_targets(scope, dependencies):
    from .evalguard import quarantine_key

    for namespace, workload in sorted(set(scope)):
        yield quarantine_key(namespace, workload), {"namespace": namespace, "workload": workload}
    for dependency in dependencies:
        yield quarantine_key("", "", dependency=dependency), {"dependency": dependency}


@application_io.budget()
def release_case(owner: str) -> None:
    from . import db, evalguard
    from .models import Incident, RunControl, Setting

    from .evaluation_application import (revoke_analysis, analysis_settlement_proven,
                                         linked_application_settled, linked_analysis_id)

    # Read Application job evidence outside the Core lock transaction. A stop
    # proof for the same child prevents new work between this read and release.
    with db.session() as s:
        require_revision(s)
        row = s.get(Setting, QUARANTINE_PREFIX + owner)
        snapshot_iid = _reserved_incident_id(row) if row and row.value.get('owner') == owner else None
        app_id = linked_analysis_id(s, snapshot_iid) if snapshot_iid else None
        if app_id and row.value.get('application_stop_requested') and not analysis_settlement_proven(s, snapshot_iid, row):
            revoke_analysis(owner, app_id, row.value.get('analysis_db_until'))
            s.refresh(row)
        idle = not app_id or (analysis_settlement_proven(s, snapshot_iid, row)
                              and linked_application_settled(s, snapshot_iid))
    with db.session() as s:
        evalguard.lock_incident_fingerprint(s, QUARANTINE_PREFIX)
        if snapshot_iid:
            s.get(Incident, snapshot_iid, with_for_update={'key_share': True})
        row = s.get(Setting, QUARANTINE_PREFIX + owner, with_for_update=True)
        if row is None or (row.value or {}).get("owner") != owner:
            raise RuntimeError("evaluation reservation owner changed")
        iid = _reserved_incident_id(row)
        if iid is None:
            raise RuntimeError("unlinked evaluation reservation requires operator settlement")
        if not _settled(s, iid):
            raise RuntimeError("evaluation incident still has unsettled effects")
        from .eval_remedy import reservation_remedy_settled
        if (not idle or iid != snapshot_iid or app_id != linked_analysis_id(s, iid)
                or row.value.get('application_dispatch') or not reservation_remedy_settled(s, row.value)
                or not analysis_settlement_proven(s, iid, row)):
            raise RuntimeError("evaluation remedy or Application write still has an unsettled outcome")
        inc, control = s.get(Incident, iid), s.get(RunControl, iid)
        if inc is None or inc.status not in FINAL_INCIDENTS or control is None or control.state != "stopping":
            raise RuntimeError("evaluation incident still accepts work")
        _delete_quarantine(s, row, owner)


def _delete_quarantine(s, row, owner):
    from .models import Setting

    scope = [tuple(workload.split("/", 1)) for workload in row.value.get("guarded_workloads", row.value["workloads"])]
    for key, _ in _quarantine_targets(scope, row.value["dependencies"]):
        target = s.get(Setting, key)
        if target is None or target.value.get("evaluation_run_id") != owner:
            raise RuntimeError("evaluation quarantine owner changed")
        s.delete(target)
    s.delete(row)


def settle_case(owner: str, evidence: dict, *, host_fenced: bool = False) -> int:
    """Record the operator's read-only confirmation and release this quarantine atomically.

    An unlinked reservation has no incident or driver lock that would show a harness still preparing its fixture, so
    it is settled only through `python -m evaluation.harness.settle`, which holds the host fence that every live
    harness holds for its whole run (`host_fenced`)."""
    from . import db, evalguard
    from .models import Incident, Setting
    from .redact import redact
    from .evaluation_application import analysis_settlement_proven

    def reference(value):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= 1024

    if not re.fullmatch(r"[a-f0-9]{32}", owner) or not isinstance(evidence, dict):
        raise ValueError("invalid settlement evidence")
    actor, baseline, inflight = (evidence.get(key) for key in ("operator", "baseline", "inflight"))
    evidence_iid = evidence.get("incident_id")
    if (evidence.get("reservation") != owner or (evidence_iid is not None and type(evidence_iid) is not int)
            or not isinstance(actor, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}", actor)
            or not isinstance(inflight, dict) or inflight.get("ended") is not True
            or not reference(inflight.get("evidence"))
            or not isinstance(baseline, list) or not all(
                isinstance(row, dict) and row.get("matched") is True and reference(row.get("evidence"))
                for row in baseline)):
        raise ValueError("settlement requires an operator, baseline comparisons and confirmation that requests ended")
    # Persist evidence references and match results, never raw baseline or request payloads.
    comparisons = [{key: row.get(key) for key in ("kind", "namespace", "name", "fields", "matched", "evidence")}
                   for row in baseline]
    for _ in range(2):
        with db.session() as s:
            require_revision(s)
            if not _lock_reservation(s.connection(), owner):
                raise RuntimeError("evaluation driver still holds a live claim")
            evalguard.lock_incident_fingerprint(s, QUARANTINE_PREFIX)
            lease = s.get(Setting, QUARANTINE_PREFIX + owner)
            if lease is None or lease.value.get("owner") != owner:
                raise RuntimeError("evaluation reservation owner changed")
            iid = _reserved_incident_id(lease)
            if evidence_iid != iid:
                raise ValueError("settlement evidence incident must match the reservation")
            expected = _resources(lease.value["mutable_resources"])
            observed = _resources(comparisons)
            if expected.keys() != observed.keys() or any(set(expected[key]) != set(observed[key]) for key in expected):
                raise ValueError("settlement evidence must match every reserved target and field")
            if iid is None and not host_fenced:
                raise RuntimeError("an unlinked evaluation reservation is settled only under the host fence")
            if iid is not None:
                if not _lock_driver(s.connection(), iid) or _live_plan_claim(s, iid):
                    raise RuntimeError("evaluation driver still holds a live claim")
                inc = s.get(Incident, iid, with_for_update={'key_share': True})
                remedy_id = lease.value.get('remedy_operation')
                rehearsal = False
                if remedy_id:
                    from .eval_remedy import _operation
                    if not _try_lock(s.connection(), f'evaluation-remedy:{remedy_id}'):
                        raise RuntimeError('evaluation remedy still holds a live claim')
                    remedy = _operation(s, remedy_id).value
                    rehearsal = (host_fenced and remedy['incident_id'] == iid
                                 and remedy['prepared']['run_id'] == owner
                                 and remedy['prepared']['mode'] == 'positive_control')
                if inc is None or inc.evaluation_run_id != owner or (
                        _driver(s, iid).get("reservation") != owner and not rehearsal):
                    raise RuntimeError("not an owned evaluation incident")
                if not _set_stopping(s, iid, owner, operator_confirmed=True):
                    break
                if not analysis_settlement_proven(s, iid, lease):
                    continue
                _retire_evaluation(s, inc, manual=True)
                s.flush()  # Persist retirement timestamps before stamping the settlement.
            audit = db.audit(s, redact(actor)[:64], SETTLEMENT_EVENT, iid, reservation=owner,
                             workloads=lease.value["workloads"], dependencies=lease.value["dependencies"],
                             baseline=comparisons, inflight={"ended": True, "evidence": inflight["evidence"]})
            _delete_quarantine(s, lease, owner)
            return audit.id
    raise RuntimeError('Application dispatch or analysis revocation is still pending')



def reconcile_incident_writes(iid: int, operator: str, evidence: dict) -> int:
    from . import db
    from .write_reconciliation import reconcile

    with db.session() as s:
        require_revision(s)
        return reconcile(s, iid, operator, evidence)


def operator_settlement_confirmed(s, iid: int, *, audit_id: int | None = None) -> bool:
    """Verify the durable state and evidence recorded by an operator settlement."""
    from sqlalchemy import select
    from .models import AuditLog, Incident, RunControl, Setting

    quarantine = select(Setting.key).where(
        Setting.key == QUARANTINE_PREFIX + Incident.evaluation_run_id).correlate(Incident).exists()
    query = (select(AuditLog.detail).join(Incident, Incident.id == AuditLog.incident_id)
                        .join(RunControl, RunControl.incident_id == Incident.id).where(
                            Incident.id == iid, Incident.evaluation_run_id != "",
                            Incident.status.in_(FINAL_INCIDENTS), Incident.status != "handed_off",
                            RunControl.state == "stopping", ~quarantine,
                            AuditLog.event == SETTLEMENT_EVENT,
                            AuditLog.detail["reservation"].as_string() == Incident.evaluation_run_id))

    def confirmed(record, flag):
        return (isinstance(record, dict) and record.get(flag) is True
                and isinstance(record.get("evidence"), str) and bool(record["evidence"].strip()))

    if audit_id is not None:
        query = query.where(AuditLog.id == audit_id)
    for detail in s.scalars(query):
        baseline = detail.get("baseline")
        if (confirmed(detail.get("inflight"), "ended") and isinstance(baseline, list) and baseline
                and all(confirmed(row, "matched") and all(
                    isinstance(row.get(key), str) and row[key] for key in ("kind", "namespace", "name"))
                    and isinstance(row.get("fields"), list) and row["fields"] for row in baseline)):
            return True
    return False


def verify_case_reservation(owner: str, workloads: list[str], resources: list) -> None:
    """Read the current quarantine immediately before a host fault write."""
    from . import db
    from .models import Setting

    with db.session() as s:
        require_revision(s)
        row = s.get(Setting, QUARANTINE_PREFIX + owner)
        value = row.value if row is not None else {}
        if (value.get("owner") != owner or sorted(set(workloads)) != value.get("workloads")
                or _resources(resources) != _resources(value.get("mutable_resources", []))
                or _resource_uids(resources) != _resource_uids(value["mutable_resources"])
                or datetime.fromisoformat(value["until"]) <= datetime.now(timezone.utc)):
            raise RuntimeError("evaluation reservation does not authorize this case")


def _driver(s, iid: int) -> dict:
    from .models import Setting

    row = s.get(Setting, DRIVER_PREFIX + str(iid))
    return row.value if row else {}


def evaluation_arm(s, iid: int) -> dict | None:
    """Original evaluation arm, including role bindings and retrieval settings."""
    return _driver(s, iid).get("arm")


def evaluation_auto_approval(s, inc) -> bool:
    """Both evaluation drivers approve in the process that prepared the plan."""
    from .remediation_plans import safe_mode

    return bool(not safe_mode() and getattr(inc, "evaluation_run_id", None)
                and _driver(s, inc.id).get("reservation") == inc.evaluation_run_id)


def evaluation_write_permitted(s, inc) -> bool:
    """Send-time check for typed actions, commands and their compensation."""
    from .models import RunControl

    if not getattr(inc, "evaluation_run_id", None):
        return True
    control = s.get(RunControl, inc.id, populate_existing=True)
    return ((control is None or control.state == "running")
            and active_evaluation_reservation(s, inc) is not None)


def active_evaluation_reservation(s, inc) -> dict | None:
    """Load the quarantine belonging to the current evaluation driver and incident."""
    from .models import Setting

    if not inc.evaluation_run_id:
        return None
    driver = _driver(s, inc.id)
    row = s.get(Setting, QUARANTINE_PREFIX + inc.evaluation_run_id, populate_existing=True)
    lease = row.value if row is not None else None
    return lease if (evaluation_lease_permits(inc, driver, lease) and not lease.get('settling')
                     and not lease.get('application_stop_requested')) else None


def fallback_lease_refusal(s, inc):
    """Only a successfully read, absent driver or reservation row proves a lost lease."""
    from .models import Setting

    if (s.get(Setting, DRIVER_PREFIX + str(inc.id), populate_existing=True) is None
            or s.get(Setting, QUARANTINE_PREFIX + inc.evaluation_run_id, populate_existing=True) is None):
        return "evaluation_lease_missing"
    return "evaluation_reservation_exceeded"


def evaluation_lease_permits(inc, driver, lease) -> bool:
    """Validate the driver and lease from the caller's current control snapshot."""
    return bool(driver and lease and driver.get("reservation") == inc.evaluation_run_id == lease.get("owner")
                and inc.id in (lease.get("incidents") or [])
                and time.time() < driver.get("deadline", 0))


def _reservation_rows(s, inc) -> list:
    from .models import Setting

    owner = _driver(s, inc.id).get("reservation")
    row = s.get(Setting, QUARANTINE_PREFIX + owner) if owner else None
    return (row.value.get("mutable_resources") or []) if row else []


def _reservation(s, inc) -> dict:
    resources = _reservation_rows(s, inc)
    return _resources(resources) if resources else {}


def _reserved(resources, kind, namespace, name, fields) -> bool:
    return kubernetes_fields_allow(resources.get((kind, namespace, name), ()), fields)


def _merge_items(obj, prefix=""):
    for key, value in obj.items():
        path = prefix + "/" + key.replace("~", "~0").replace("/", "~1")
        if isinstance(value, dict) and value:
            yield from _merge_items(value, path)
        else:
            yield path, value


def _merge_paths(obj, prefix=""):
    return (path for path, _ in _merge_items(obj, prefix))


def _operation_fields(op) -> list[str]:
    typ = op.get("op")
    if typ == "scale":
        return ["/spec/replicas"]
    if typ == "restart":
        return [COMMAND_RESTART_FIELD]
    if typ == "patch":
        patch = op.get("patch")
        if isinstance(patch, dict):
            # Maps merge by key. Lists and nulls can replace their whole parent.
            return list(_merge_paths(patch))
        if isinstance(patch, list):
            fields = []
            for item in patch:
                if not isinstance(item, dict) or item.get("op") not in ("add", "replace", "remove", "test"):
                    return []
                if item["op"] == "test":
                    continue
                path = item.get("path")
                if not isinstance(path, str) or not path.startswith("/"):
                    return []
                # Adding or removing an indexed element shifts sibling fields.
                if item["op"] != "replace" and path.rsplit("/", 1)[-1].isdigit():
                    return []
                fields.append(path)
            return fields
    return []


def evaluation_plan_allowed(s, inc, operations: list[dict], dependency_steps: list[dict],
                            *, request_paths=None) -> bool:
    """Call in the plan approval transaction with the stored, normalized command operations."""
    if not getattr(inc, "evaluation_run_id", None):
        return True
    if not evaluation_write_permitted(s, inc):
        return False
    resources = _reservation(s, inc)
    if request_paths is None:
        # Without dry-run data only these operation forms have bounded effects.
        request_paths = [_operation_fields(op) if op.get("kind") in ("Deployment", "Service", "ConfigMap", "Pod")
                         else [] for op in operations]
    hba_steps = [step for step in dependency_steps if step.get("type") == "hba_rule"]
    if hba_steps:
        reservation = _reservation_rows(s, inc)
        if not all(hba_reservation_allows(reservation, step.get("identity") or {}) for step in hba_steps):
            return False

    return (all(step.get("type") in ("sql_read", "hba_rule") for step in dependency_steps)
            and len(request_paths) == len(operations)
            and all(_reserved(resources, op.get("kind"), op.get("namespace"), op.get("name"), fields)
                    for op, fields in zip(operations, request_paths)))


def evaluation_action_allowed(s, inc, action) -> bool:
    """The run may write now and the reservation covers the action."""
    return evaluation_write_permitted(s, inc) and evaluation_action_reserved(s, inc, action)


def evaluation_action_reserved(s, inc, action) -> bool:
    """Check all objects touched by a typed action, including a ConfigMap's consumer."""
    if not getattr(inc, "evaluation_run_id", None):
        return True
    target = action.target.split("/")
    if len(target) != 3:
        return False
    namespace, kind, name = target
    resources = _reservation(s, inc)
    if action.type == "pod_delete":         # the executor proves that the Pod belongs to this Deployment
        return kind == "Pod" and (_reserved(resources, "Pod", namespace, name, ["/"]) or
                                  _reserved(resources, "Deployment", namespace, inc.workload, [RESTART_FIELD]))
    fields = {"rollout_undo": IMAGE_FIELD, "rollout_restart": RESTART_FIELD,
              "scale_replicas": "/spec/replicas", "set_memory_limit": MEMORY_FIELD,
              "configmap_restore": "/data"}
    if action.type not in fields or not _reserved(resources, kind, namespace, name, [fields[action.type]]):
        return False
    if action.type == "configmap_restore":
        consumer = (action.params or {}).get("workload")
        return consumer == inc.workload and _reserved(resources, "Deployment", namespace, consumer, [RESTART_FIELD])
    return True


def _operator_commands(cfg, provider, token_file):
    from .commands import CommandError, CommandService
    from .operator_kube import OperatorKube

    if not token_file:
        return None, "unconfigured"
    try:
        return CommandService(cfg, provider, OperatorKube.from_token_file(token_file)), None
    except Exception as exc:
        missing = isinstance(exc, FileNotFoundError) or (
            isinstance(exc, CommandError) and exc.code == "operator_token_unavailable")
        return None, "missing_token" if missing else "init_failed"


def _create_service(cfg, settings, engine):
    from . import remediation_plans
    from .dependency_exec import KubeExec

    provider = engine.provider if engine is not None else None
    commands, init_error = _operator_commands(cfg, provider, settings.operator_executor_token_file)
    try:
        transport = KubeExec.from_token_file(settings.dependency_executor_token_file)
    except Exception:
        transport = None
    service = remediation_plans.PlanService(cfg, provider, commands, engine, dependency_transport=transport)
    service.operator_init_error = init_error
    return service


def _actions_busy(s, iid, *, include_workflow=True):
    from sqlalchemy import select
    from .models import Action, OperatorCommand, RemediationPlan, WorkflowRun

    busy = any(s.scalar(query.limit(1)) is not None for query in (
        select(Action.id).where(Action.incident_id == iid, Action.status.in_(("executing", "approved"))),
        select(OperatorCommand.id).where(OperatorCommand.incident_id == iid,
                                         OperatorCommand.status.in_(("executing", "rolling_back"))),
        select(RemediationPlan.id).where(RemediationPlan.incident_id == iid,
                                         RemediationPlan.status.in_(("preparing", "executing", "verifying"))),
    ))
    return busy or (include_workflow and s.scalar(select(WorkflowRun.id).where(
        WorkflowRun.incident_id == iid, WorkflowRun.status == "running").limit(1)) is not None)


def _settled(s, iid: int) -> bool:
    from sqlalchemy import select
    from .models import Action, OperatorCommand, RemediationPlan

    if _actions_busy(s, iid):
        return False
    for act in s.scalars(select(Action).where(Action.incident_id == iid)):
        applied = (act.params or {}).get("applied")
        if (act.status == "indeterminate" or _uncertain(act.after_state)
                or _uncertain(applied)
                or ((act.executed or applied) and act.status not in ("succeeded", "rolled_back"))):
            return False
    for command in s.scalars(select(OperatorCommand).where(OperatorCommand.incident_id == iid)):
        result, rollback = command.result or {}, command.rollback or {}
        confirmed = all(effect.get('verified') is True for effect in result.get('operations') or [])
        if (command.status in ("indeterminate", "rollback_failed") or result.get("inflight") is not None
                or rollback.get("inflight") is not None or _uncertain(result) or _uncertain(rollback)
                or (result.get("operations") and command.status not in ("succeeded", "rolled_back")
                    and not confirmed)):
            return False
    for plan in s.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == iid)):
        result = plan.result or {}
        if (_plan_uncertain(result, plan) or result.get("question_code") == "rollback_incomplete"
                or (result.get("rollback") or {}).get("ok") is False):
            return False
    return True


def _plan_uncertain(result: dict, plan) -> bool:
    from .remediation_plans import is_diagnostic_read_plan

    if not is_diagnostic_read_plan(plan):
        return _uncertain(result)
    result = dict(result)
    for phase in ("execution", "rollback", "reconciliation"):
        data = result.get(phase)
        if isinstance(data, dict) and isinstance(data.get("dependency"), list):
            result[phase] = {key: value for key, value in data.items() if key != "dependency"}
    return _uncertain(result)


def _uncertain(value) -> bool:
    if isinstance(value, list):
        return any(_uncertain(item) for item in value)
    if not isinstance(value, dict):
        return False
    if (value.get("outcome") == "unknown" or value.get("status") == "indeterminate"
            or (value.get("skipped_after_deadline") and (value.get("applied") or value.get("partial")))):
        return True
    return any(_uncertain(item) for item in value.values())


def _stop_evaluation(iid: int, *, cap_fence_id=None) -> bool:
    from . import db, reinvestigation
    from .models import Incident

    with db.session() as s:
        # FOR NO KEY UPDATE serializes stops and permits a concurrent dispatch
        # close to insert its RunControl foreign key while holding the App mutex.
        inc = s.get(Incident, iid, with_for_update={'key_share': True})
        if inc is None or not getattr(inc, "evaluation_run_id", None):
            return False
        closed = _set_stopping(s, iid, inc.evaluation_run_id, cap_fence_id=cap_fence_id)
        if closed is not None:
            reinvestigation.interrupt_unstarted_for_stop(s, inc)
    return bool(closed)


def _set_stopping(s, iid, run_id, *, operator_confirmed=False, cap_fence_id=None):
    from .evaluation_application import dispatch_row, request_application_stop, schedule_analysis_revocation
    from .models import RunControl

    # Callers lock the incident (NO KEY UPDATE) before the reservation. A
    # remedy operation, if needed, comes last. App I/O happens after commit.
    row = dispatch_row(s, run_id)
    if cap_fence_id:
        control = s.get(RunControl, iid)
        if row is None or row.value.get('owner') != run_id or _reserved_incident_id(row) != iid:
            return None
        if row.value.get('application_stop_requested') or (control and control.state == 'stopping'):
            if row.value.get('cap_fence_id') != cap_fence_id:
                return None
        else:
            from .write_reconciliation import _database_now
            row.value = {**row.value, 'cap_fence_id': cap_fence_id, 'cap_withdrawn_at': _database_now(s).timestamp()}
    dispatch_closed = request_application_stop(row, operator_confirmed=operator_confirmed)
    schedule_analysis_revocation(s, iid, row)
    control = s.get(RunControl, iid)
    if control is None:
        s.add(RunControl(incident_id=iid, state="stopping"))
    else:
        control.state = "stopping"
    return dispatch_closed


@contextmanager
def _deadline_stop(iid: int, deadline: float):
    timer = Timer(max(0, deadline - time.time()), _stop_evaluation, (iid,))
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def _try_lock(connection, key: str) -> bool:
    from sqlalchemy import text

    return connection.dialect.name != "postgresql" or bool(connection.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": key}
    ))


def _lock_driver(connection, iid: int) -> bool:
    return _try_lock(connection, f"evaluation-driver:{iid}")


def _lock_reservation(connection, reservation: str) -> bool:
    return _try_lock(connection, f"evaluation-reservation:{reservation}")


@contextmanager
def _claim_reservation(reservation):
    from . import db

    with db.engine().begin() as lock:
        if not _lock_reservation(lock, reservation):
            raise RuntimeError("evaluation driver still holds a live claim")
        yield lock


def _reserved_incident_id(lease) -> int | None:
    ids = lease.value.get("incidents", [])
    if not isinstance(ids, list) or len(ids) > 1 or any(type(iid) is not int or iid <= 0 for iid in ids):
        raise RuntimeError("invalid evaluation reservation incident")
    return ids[0] if ids else None


def _live_plan_claim(s, iid: int) -> bool:
    from sqlalchemy import select
    from .models import RemediationPlan

    return s.scalar(select(RemediationPlan.id).where(
        RemediationPlan.incident_id == iid, RemediationPlan.status.in_(ACTIVE_PLANS),
        RemediationPlan.claimed_by.is_not(None), RemediationPlan.claimed_until > datetime.now(timezone.utc)
    ).limit(1)) is not None


def end_reserved_evaluation(iid: int | None, reservation: str, cfg, settings) -> dict:
    """Reconcile and close an existing evaluation without recreating its engine."""
    from . import db
    from .models import Incident, Setting
    from .eval_remedy import end_remedy

    # Modern harnesses may stop through a second CLI process while the driver
    # still owns its long-lived connection. Revoke new writes before waiting.
    with db.session() as s:
        require_revision(s)
        lease = s.get(Setting, QUARANTINE_PREFIX + reservation)
        recorded = _reserved_incident_id(lease) if lease and lease.value.get('owner') == reservation else None
        if (recorded is not None and (iid is None or iid == recorded)
                and lease.value.get('evaluation_fixture_created_at') and not lease.value.get('settling')):
            inc = s.get(Incident, recorded, with_for_update={'key_share': True})
            if inc is not None and inc.evaluation_run_id == reservation:
                if not _set_stopping(s, recorded, reservation):
                    return {'settled': False}
    with db.engine().begin() as lock:
        if not _lock_reservation(lock, reservation):
            return {"settled": False}
        with db.session() as s:
            require_revision(s)
            lease = s.get(Setting, QUARANTINE_PREFIX + reservation)
            if lease is None or lease.value.get("owner") != reservation:
                raise RuntimeError("not an owned evaluation reservation")
            recorded = _reserved_incident_id(lease)
            if iid is not None and iid != recorded:
                raise RuntimeError("not an owned evaluation incident")
            if recorded is None or not _lock_driver(lock, recorded) or _live_plan_claim(s, recorded):
                return {"settled": False}
            inc = s.get(Incident, recorded)
            driver = _driver(s, recorded)
            if inc is None or inc.evaluation_run_id != reservation or (
                    driver.get("reservation") != reservation and not lease.value.get('remedy_operation')):
                raise RuntimeError("not an owned evaluation incident")
            arm = driver.get("arm") or {}
            fixed = arm.get("strategy") == "fixed_group"
        if not end_remedy(reservation):
            return {"settled": False}
        service = _create_service(cfg, settings, None)
        settled = end_evaluation(recorded, service=service, owner=_driver_owner(os.getpid(), recorded, reservation))
        if settled or arm_rag_mode(arm) is not None:
            return _end_receipt(recorded, settled, fixed=fixed)
        return {"settled": False}


def _retire_evaluation(s, inc, *, manual=False):
    from sqlalchemy import select, update
    from .models import Action, CodeActionLink, OperatorCommand, OperatorQuestion, RemediationPlan, WorkflowRun

    iid = inc.id
    for plan in s.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == iid,
                                                       RemediationPlan.status.in_(ACTIVE_PLANS))):
        plan.status = "interrupted"
        plan.claimed_by = plan.claimed_until = None
    for command in s.scalars(select(OperatorCommand).where(OperatorCommand.incident_id == iid)):
        if command.status in ("planning", "awaiting_confirmation", "awaiting_secret"):
            command.status = "cancelled"
        elif manual and command.status in ("executing", "rolling_back"):
            command.status, command.error = "indeterminate", "evaluation_operator_settled"
    for act in s.scalars(select(Action).where(Action.incident_id == iid)):
        if act.status in ("proposed", "pending_approval"):
            act.status = "cancelled"
        elif manual and act.status in ("approved", "executing"):
            act.status = "indeterminate"
    for question in s.scalars(select(OperatorQuestion).where(OperatorQuestion.incident_id == iid)):
        if question.status in ("open", "reinvestigating"):
            question.status = "withdrawn"
        if question.retry_state in ("scheduled", "claimed"):
            question.retry_state = "cancelled"
    if manual:
        for run in s.scalars(select(WorkflowRun).where(WorkflowRun.incident_id == iid, WorkflowRun.status == "running")):
            run.status, run.phase, run.reason = "failed", "stopped", "evaluation_operator_settled"
    if inc.status not in FINAL_INCIDENTS or inc.status == "handed_off":
        inc.status = "closed"
        inc.status_reason = ("운영자가 평가 대상의 원복과 요청 종료를 확인했습니다." if manual else
                             "평가가 종료되어 운영자 답변 대기를 마쳤습니다.")
        inc.closed_at = datetime.now(timezone.utc)
    s.execute(update(CodeActionLink).where(CodeActionLink.incident_id == iid,
        CodeActionLink.application_state == 'deploy_refused').values(
            projected_status=inc.status, state_changed_at=inc.closed_at or inc.updated_at))


def end_evaluation(iid: int, *, wait_s: int = 120, service=None, owner=None) -> bool:
    """Stop further writes, let reported effects settle, and withdraw a driver's future work."""
    from sqlalchemy import select
    from . import db
    from .models import Incident, OperatorCommand, RemediationPlan, Setting, WorkflowRun
    from .evaluation_application import analysis_settlement_proven, linked_application_settled

    deadline = time.monotonic() + wait_s
    with application_io.budget() as poll_deadline:
        if not _stop_evaluation(iid):
            return False
    poll_deadline = min(poll_deadline, deadline)
    previously_idle = False
    while True:
        if service is not None:
            _reconcile_stale_plans(service, iid, owner)
        timed_out = False
        try:
            with application_io.budget(poll_deadline), db.session() as s:
                application_idle = linked_application_settled(s, iid, drain=True)
        except application_io.Unavailable:
            application_idle, timed_out = False, True
        with db.session() as s:
            inc = s.get(Incident, iid, with_for_update={'key_share': True})
            # Approval sets a child to executing before execution claims it. Lock
            # the row against that claim; a locked or claimed child must settle.
            for command in s.scalars(select(OperatorCommand).where(OperatorCommand.incident_id == iid,
                                     OperatorCommand.status == "executing").with_for_update(skip_locked=True)):
                result, rollback = command.result or {}, command.rollback or {}
                if (not result.get("claimed") and result.get("inflight") is None and not result.get("operations")
                        and not rollback.get("claimed") and rollback.get("inflight") is None and not rollback.get("results")):
                    command.status, command.error = "cancelled", "run_stopping"
            if not _actions_busy(s, iid, include_workflow=False):
                approved = list(s.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == iid,
                                                       RemediationPlan.status == "approved").with_for_update()))
                for plan in approved:
                    plan.status = "interrupted"
                    plan.claimed_by = plan.claimed_until = None
                if approved:
                    # Approval also projects an acting workflow before its plan worker starts.
                    run = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == iid,
                                   WorkflowRun.status == "running", WorkflowRun.phase == "acting")
                                   .order_by(WorkflowRun.id.desc()).limit(1).with_for_update())
                    if run is not None:
                        run.status, run.phase, run.reason = "failed", "stopped", "run_stopping"
            idle = application_idle and not _actions_busy(s, iid)
            if idle and previously_idle:
                if not _settled(s, iid):
                    return False
                lease = s.get(Setting, QUARANTINE_PREFIX + inc.evaluation_run_id, with_for_update=True)
                if lease and not analysis_settlement_proven(s, iid, lease):
                    return False
                _retire_evaluation(s, inc)
                if lease and lease.value.get('incidents') == [iid]:
                    lease.value = {**lease.value, 'settling': True}
                return True
        previously_idle = idle
        remaining = deadline - time.monotonic()
        if timed_out or remaining < 5:
            return False
        time.sleep(5)
        poll_deadline = deadline


@contextmanager
def _driver_read(read, deadline, transaction=None, *, read_only=False):
    """Close a pure read before yielding. For a held transaction, retry only its read prefix."""
    from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, TimeoutError as PoolTimeout
    from . import db

    while True:
        reading = True
        try:
            with (transaction or db.session)() as s:
                result = read(s)
                if not read_only:
                    reading = False
                    yield s, result
            if read_only:
                reading = False
                yield None, result
            return
        except (DBAPIError, PoolTimeout) as exc:
            if not reading:
                raise
            if isinstance(exc, DBAPIError):
                state = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
                if not (exc.connection_invalidated or (state or "").startswith("08")
                        or state in {"40001", "40P01", "55P03", "57P01", "57P02", "57P03"}
                        or (state is None and isinstance(exc, (OperationalError, InterfaceError))
                            and not getattr(exc.orig, "sqlite_errorcode", None))):
                    raise
            remaining = deadline - time.time()
            if remaining <= 0:
                raise
            time.sleep(min(1, remaining))
            if time.time() >= deadline:
                raise


def drive_approvals(cfg, settings, engine, iid: int, deadline=None) -> dict:
    """Drive one owned incident until a terminal state or open question is stable."""
    from sqlalchemy import select
    from . import db, remediation_plans
    from .models import Incident, RemediationPlan

    remediation_plans.configure(cfg)
    if deadline is None:
        deadline = time.time() + 60 * cfg.autonomy.max_minutes

    def driver_setup(s):
        inc = s.get(Incident, iid)
        run_id = inc.evaluation_run_id if inc is not None else None
        return run_id, _driver(s, iid) if run_id else {}

    with _driver_read(driver_setup, deadline, read_only=True) as (_, (run_id, driver)):
        if not run_id:
            return {"state": "refused", "settled": False}
        deadline = min(deadline, driver.get("deadline", 0))
        report_idle = driver.get("report_idle") is True
        owner = _driver_owner(os.getpid(), iid, run_id)
    with _driver_read(lambda lock: _lock_driver(lock, iid), deadline, db.engine().begin) as (_, acquired):
        if not acquired:
            return {"state": "driver_active", "settled": False}
        claim = select(RemediationPlan.id).where(RemediationPlan.incident_id == iid,
            RemediationPlan.status.in_(ACTIVE_PLANS), RemediationPlan.claimed_by != owner,
            RemediationPlan.claimed_until > datetime.now(timezone.utc)).limit(1)
        with _driver_read(lambda s: s.scalar(claim), deadline, read_only=True) as (_, foreign_claim):
            if foreign_claim is not None:
                return {"state": "driver_active", "settled": False}
        with application_io.under_core_lock():
            return _drive_owned(cfg, settings, engine, iid, owner, deadline, report_idle)


@lru_cache(maxsize=None)
def _driver_owner(pid: int, iid: int, run_id: str) -> str:
    from uuid import uuid4

    return f"eval:{run_id}:{uuid4().hex}"


def _reconcile_stale_plans(service, iid, owner):
    from sqlalchemy import select
    from . import db
    from .models import Incident, RemediationPlan

    with db.session() as s:
        expired = s.scalar(select(RemediationPlan.id).join(Incident, Incident.id == RemediationPlan.incident_id)
                           .where(Incident.id == iid, Incident.evaluation_run_id.is_not(None),
                                  RemediationPlan.claimed_until <= datetime.now(timezone.utc),
                                  RemediationPlan.status.in_(("preparing", "approved", "executing", "verifying")))
                           .limit(1))
    if expired:
        _stop_evaluation(iid)
        service.recover_after_restart(incident_ids={iid}, owner=owner)


def _drive_owned(cfg, settings, engine, iid: int, owner: str, deadline: float, report_idle: bool) -> dict:
    from sqlalchemy import func, select
    from . import db, remediation_plans
    from .dependency_exec import KubeExec
    from .reinvestigation import INCIDENT_BUDGET_EXHAUSTED
    from .redact import redact_obj
    from .models import (Action, AuditLog, CodeActionLink, Incident, OperatorCommand, OperatorQuestion,
                         RemediationPlan, RunEvent, Setting, WorkflowRun)

    service = _create_service(cfg, settings, engine)
    transport = getattr(service, "dependency_transport", None)
    if isinstance(transport, KubeExec):
        transport.evaluation_deadline = deadline
    _reconcile_stale_plans(service, iid, owner)
    previous = None
    persistent_absence = False

    def read_authority(s):
        inc = s.get(Incident, iid, with_for_update=True)
        allowed = evaluation_auto_approval(s, inc) and evaluation_write_permitted(s, inc)
        pending, refusal = None, None
        init_error = getattr(service, "operator_init_error", None)
        if not allowed or init_error:
            pending = s.scalar(select(RemediationPlan).where(RemediationPlan.incident_id == iid,
                RemediationPlan.status.in_(("planning", "awaiting_approval", "approved"))).with_for_update())
            if not remediation_plans.is_typed_fallback(inc, pending):
                pending = None
            elif not allowed and fallback_lease_refusal(s, inc) == "evaluation_lease_missing":
                refusal = "evaluation_lease_missing"
            elif init_error == "unconfigured" or persistent_absence:
                refusal = "executor_unavailable"
        return inc, allowed, pending, refusal

    budget_plan_id = None
    while True:
        with _driver_read(read_authority, deadline) as (s, (inc, allowed, pending, refusal)):
            init_error = getattr(service, "operator_init_error", None)
            wait_for_executor = bool(pending and init_error and allowed)
            if refusal:
                remediation_plans._question_locked(s, inc, pending, refusal)
            if reason := remediation_plans.settled_driver_reason(inc):
                return {"state": "final", "settled": _settled(s, iid), "error": reason}
            if time.time() >= deadline:
                break
            if inc.status == "analyzing" and inc.status_reason == INCIDENT_BUDGET_EXHAUSTED:
                verifying = s.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == iid,
                    RemediationPlan.status == "verifying", RemediationPlan.claimed_by.is_(None)).with_for_update())
                plan = next((p for p in verifying if remediation_plans.fallback_budget_root(s, inc, p.id) is not None), None)
                if allowed and plan is not None:
                    service._set_claim(plan, owner)
                    budget_plan_id = plan.id
                break
            override = s.get(Setting, "autonomy")
            enabled = (allowed and remediation_plans.enabled()
                       and (override is None or (override.value or {}).get("plans_enabled") is not False))
            action = None
            refused = None
            if enabled:
                action = s.scalar(select(Action).where(Action.incident_id == iid, Action.status == "pending_approval")
                                  .order_by(Action.id).limit(1).with_for_update())
                if action is not None:
                    if evaluation_action_allowed(s, inc, action):
                        db.audit(s, "evaluation-auto", "action_approved", iid, action_id=action.id,
                                 approval_requested=True)
                    else:
                        action.status = "denied"
                        refused = "evaluation_reservation_required"
                        action.reason, action = refused, None
            level = inc.severity_level
            question = s.scalar(select(OperatorQuestion).where(OperatorQuestion.incident_id == iid,
                                          OperatorQuestion.status == "open").order_by(OperatorQuestion.id.desc()).limit(1))
            retry = s.scalar(select(OperatorQuestion.id).where(OperatorQuestion.incident_id == iid,
                                              OperatorQuestion.retry_state.in_(("scheduled", "claimed"))).limit(1))
            plan = s.scalar(select(RemediationPlan.id).where(RemediationPlan.incident_id == iid,
                                                      RemediationPlan.status.in_(ACTIVE_PLANS)).limit(1))
            busy = _actions_busy(s, iid) or retry is not None or plan is not None
            link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
            if link and link.application_state == 'deploy_refused':
                # The linked deploy settled without sending. Core owns the mitigation decision again.
                link = None
            code_pending = link and link.state != 'intake_rejected' and link.application_state not in (
                'completed', 'failed', 'handoff')
            state = ("awaiting_code_action" if code_pending else
                     "final" if link or inc.status in FINAL_INCIDENTS else
                     "awaiting_answer" if inc.status == "awaiting_operator" and question else None)
            if report_idle and state is None and inc.status == "awaiting_operator" and not busy:
                resuming = s.scalar(select(WorkflowRun.id).where(WorkflowRun.incident_id == iid,
                                    WorkflowRun.status.in_(("resume_pending", "paused", "waiting_quota"))).limit(1))
                reinvestigating = s.scalar(select(OperatorQuestion.id).where(OperatorQuestion.incident_id == iid,
                                          OperatorQuestion.status == "reinvestigating").limit(1))
                if not resuming and not reinvestigating:
                    pending = s.scalar(select(Action.id).where(Action.incident_id == iid,
                        Action.status.in_(("proposed", "pending_approval"))).limit(1))
                    command = s.scalar(select(OperatorCommand.id).where(OperatorCommand.incident_id == iid,
                        OperatorCommand.status.in_(("planning", "awaiting_confirmation", "awaiting_secret"))).limit(1))
                    state = "awaiting_operator" if pending or command else "awaiting_operator_idle"
            observed = (state, inc.status, question.id if question else None) if state and not busy else None
            if observed is not None and observed == previous and action is None and refused is None:
                result = {"state": state, "settled": _settled(s, iid)}
                if state == "awaiting_operator_idle":
                    event = s.scalar(select(func.max(RunEvent.seq)).where(RunEvent.incident_id == iid))
                    audit = s.scalar(select(func.max(AuditLog.id)).where(AuditLog.incident_id == iid))
                    result["idle_position"] = [redact_obj(inc.status_reason), event, audit]
                return result
        if refused is not None:
            service._ask(None, iid, refused)
        elif action is not None:
            engine.run_action(iid, action.id, actor="evaluation-auto", level=level)
        elif enabled and wait_for_executor:
            service.commands, service.operator_init_error = _operator_commands(
                cfg, service.provider, settings.operator_executor_token_file)
            # The last scheduled attempt must settle before the deadline's stop timer retires the plan.
            persistent_absence = (init_error == service.operator_init_error == "missing_token"
                                  and deadline - time.time() <= 5)
            if service.commands is not None or persistent_absence:
                continue
        elif enabled and service.tick({iid}, owner):
            previous = None
            continue
        previous = observed
        if not enabled and not observed:
            break
        time.sleep(min(5, max(0, deadline - time.time())))
        if previous is not None and time.time() >= deadline:
            break
    if budget_plan_id is not None:
        service.verify(budget_plan_id, owner, final_budget_check=True)
        with db.session() as s:
            reason = remediation_plans.settled_driver_reason(s.get(Incident, iid))
            return {"state": "final", "settled": _settled(s, iid), **({"error": reason} if reason else {})}
    return {"state": "timed_out", "settled": end_evaluation(iid, service=service, owner=owner)}


def classify_cause(text: str) -> str | None:
    low = (text or "").lower()
    for cls, pat in CAUSE_PATTERNS:
        if re.search(pat, low):
            return cls
    return None


def classify_target(text: str, default: str, services=("inventory", "order")) -> str:
    low = (text or "").lower()
    pos = {s: low.find(s) for s in services if s in low}
    return min(pos, key=pos.get) if pos else default


def _utc(dt: datetime | None) -> datetime | None:
    return dt.astimezone(timezone.utc) if dt else None


def _substitute_models(cfg, source: dict, arm_roles: dict, model_map: dict) -> None:
    """Replace every OpenAI model id of the captured placement by its mapped model (owner instruction 2026-11-28).

    `model_map` is {openai_model_id: {"model": target, "effort": optional}}. A mapped effort replaces the role's
    effort; without one the role keeps its effort. Roles, group roles, router candidates and the escalation ladder
    all follow the map, so no slot keeps an unmapped id and no candidate outside the map is scored.
    """
    from .config import RoleModel
    anthropic = cfg.llm.provider in ("claude_cli", "anthropic_api")
    vendor = "anthropic" if anthropic else "openai"

    def target(model: str) -> dict:
        spec = model_map.get(model)
        if not spec or not spec.get("model"):
            raise ValueError(f"model_map has no target for {model!r}")
        if spec["model"].startswith("claude") != anthropic:
            raise ValueError(f"model_map target {spec['model']!r} does not belong to provider {cfg.llm.provider!r}")
        return spec

    def mapped(rm):
        spec = target(rm.model)
        return RoleModel(model=spec["model"], effort=spec.get("effort") or rm.effort)

    cfg.llm.roles = {r: mapped(rm) for r, rm in {**source["roles"], **arm_roles}.items()}
    cfg.workflows.group_roles[vendor] = {r: mapped(rm) for r, rm in source["group"].items()}
    cfg.workflows.model_ladder[vendor] = list(dict.fromkeys(target(m)["model"] for m in source["ladder"]))
    keep = {target(m)["model"] for m in source["candidates"]}
    for table in ("model_quality", "model_throughput"):
        values = getattr(cfg.router, table)
        missing = keep - set(values)
        if missing:
            raise ValueError(f"model_map targets {sorted(missing)} have no router {table} entry")
        same = lambda m: m.startswith("claude") == anthropic  # noqa: E731
        setattr(cfg.router, table, {m: v for m, v in values.items() if not same(m) or m in keep})
    unpriced = sorted(m for m in keep | {rm.model for rm in cfg.llm.roles.values()} if m not in cfg.llm.prices)
    if unpriced:
        raise ValueError(f"model_map targets {unpriced} have no price")


def arm_fixed_level(arm: dict) -> str | None:
    level = arm.get("fixed_workflow")
    if arm["strategy"] != "fixed_group":
        if level is not None:
            raise ValueError("fixed_workflow is only valid for fixed_group")
        return None
    if level is None:
        return "COMPLEX"
    if not isinstance(level, str) or level.upper() not in FIXED_LEVELS:
        raise ValueError(f"fixed_workflow must be one of {FIXED_LEVELS}")
    return level.upper()


def build_cfg(arm: dict, *, expected_config_hash=None):
    from .config import LLM_PROVIDERS, LLMConfig, RoleModel, load_app_config
    arm_fixed_level(arm)
    arm_rag_kinds(arm)
    arm_memory_sources(arm)
    arm_memory_incident_ids(arm)
    cfg = load_app_config()
    if expected_config_hash is not None:
        from .evaluation_settings import config_fingerprint

        if expected_config_hash != config_fingerprint(cfg):
            raise EvaluationConfigMismatch
    model_map = arm.get("model_map")
    source = None
    if model_map:
        # Model substitution keeps the configured OpenAI placement (the Codex lineup) and swaps only model ids, so
        # capture that placement before a provider switch replaces the role map.
        if cfg.llm.provider not in ("codex_cli", "openai_api"):
            raise ValueError(f"model_map substitutes the OpenAI placement; configured provider is {cfg.llm.provider!r}")
        source = {"roles": dict(cfg.llm.roles), "group": dict(cfg.workflows.group_roles["openai"]),
                  "ladder": list(cfg.workflows.model_ladder["openai"]),
                  "candidates": [m for m in cfg.router.model_quality if not m.startswith("claude")]}
    provider = arm.get("provider")
    if provider is not None and provider not in LLM_PROVIDERS:
        raise ValueError(f"arm provider must be one of {LLM_PROVIDERS}, got {provider!r}")
    if provider and provider != cfg.llm.provider:
        # The selected provider's own role map replaces the configured one (llm.provider_roles), so a run can
        # switch vendor without editing the ConfigMap and without any role keeping the other vendor's model id.
        cfg.llm = LLMConfig.model_validate({**cfg.llm.model_dump(), "provider": provider})
    roles = {k: RoleModel(model=v["model"], effort=v.get("effort")) for k, v in (arm.get("roles") or {}).items()}
    top = ("router", "signal_analyst", "result_verifier", "evidence_curator", "safety_verifier")
    if source is not None:
        _substitute_models(cfg, source, {k: v for k, v in roles.items() if k in top}, model_map)
    else:
        cfg.llm.roles.update({k: v for k, v in roles.items() if k in top})
    if arm["strategy"] == "fixed_group" and arm.get("fixed_use_adaptive_roles") is not True:
        # Historical fixed arms overrode the group roles. Judgment arms share Adaptive's placement.
        for grp_role, spec_role in FIXED_ROLE_MAP.items():
            cfg.llm.roles[grp_role] = cfg.llm.roles[spec_role] if source is not None else roles[spec_role]
    anthropic = cfg.llm.provider in ("claude_cli", "anthropic_api")
    only = arm.get("only_model")
    if only and source is not None:
        raise ValueError("only_model and model_map are exclusive")
    if only:
        # One-model lineup: every role, group role, router candidate and escalation step of the vendor uses `only`;
        # each role keeps its reasoning effort. Escalation can then only raise the effort.
        if only.startswith("claude") != anthropic:
            raise ValueError(f"only_model {only!r} does not belong to provider {cfg.llm.provider!r}")
        vendor = "anthropic" if anthropic else "openai"
        same = lambda m: m.startswith("claude") == anthropic  # noqa: E731
        if only not in cfg.router.model_quality or only not in cfg.router.model_throughput:
            raise ValueError(f"only_model {only!r} has no router quality/throughput entry")
        cfg.llm.roles = {r: RoleModel(model=only, effort=rm.effort) for r, rm in cfg.llm.roles.items()}
        cfg.workflows.group_roles[vendor] = {r: RoleModel(model=only, effort=rm.effort)
                                             for r, rm in cfg.workflows.group_roles[vendor].items()}
        cfg.workflows.model_ladder[vendor] = [only]
        cfg.router.model_quality = {m: q for m, q in cfg.router.model_quality.items() if not same(m) or m == only}
        cfg.router.model_throughput = {m: t for m, t in cfg.router.model_throughput.items() if not same(m) or m == only}
    if arm["strategy"] == "single":
        analyst = cfg.llm.roles["signal_analyst"]
        cfg.autonomy.remediation_planner = analyst
        cfg.autonomy.failure_analyst = analyst
    elif only:
        cfg.autonomy.remediation_planner = RoleModel(model=only, effort=cfg.autonomy.remediation_planner.effort)
        cfg.autonomy.failure_analyst = RoleModel(model=only, effort=cfg.autonomy.failure_analyst.effort)
    elif source is not None:
        for field in ("remediation_planner", "failure_analyst"):
            role = getattr(cfg.autonomy, field)
            spec = model_map.get(role.model)
            if not spec:
                raise ValueError(f"model_map has no target for {role.model!r}")
            setattr(cfg.autonomy, field, RoleModel(model=spec["model"], effort=spec.get("effort") or role.effort))
    elif anthropic:
        for field in ("remediation_planner", "failure_analyst"):
            role = getattr(cfg.autonomy, field)
            if not role.model.startswith("claude"):
                chosen = cfg.llm.roles["evidence_curator"]
                setattr(cfg.autonomy, field, RoleModel(model=chosen.model, effort=role.effort))
    bad = sorted({rm.model for rm in cfg.llm.roles.values() if rm.model.startswith("claude") != anthropic})
    if bad:
        raise ValueError(f"arm roles {bad} do not belong to provider {cfg.llm.provider!r}")
    return cfg


def audit_usage_summaries(audits) -> dict:
    """Normalize saved runtime counters without guessing from legacy row.attempts."""
    summaries = {}
    for audit in audits:
        if audit.event != "agent_run":
            continue
        detail = audit.detail or {}
        if detail.get("agent_run_id") is None:
            continue
        summary = dict(detail.get("usage_summary") or {})
        for name in ("provider_attempts", "validation_rounds"):
            if name in detail:
                summary[name] = detail[name]
        summaries[detail["agent_run_id"]] = summary
    return summaries



def arm_rag_mode(arm: dict) -> str | None:
    if "rag" not in arm:
        return None
    mode = arm["rag"]
    if mode not in ("off", "on"):
        raise ValueError("rag must be off or on")
    if {"rag_kinds", "rag_memory", "memory_sources", "memory_incident_ids"} & arm.keys():
        raise ValueError("rag cannot be combined with legacy retrieval fields")
    return mode


def arm_rag_kinds(arm: dict) -> list[str]:
    from .eval_corpus import KINDS

    mode = arm_rag_mode(arm)
    if mode is not None:
        return list(KINDS) if mode == "on" else []
    kinds = arm.get("rag_kinds", ["runbook", "public_doc"])
    if not isinstance(kinds, (list, tuple)) or any(
            kind not in ("runbook", "public_doc", "reference_guide") for kind in kinds):
        raise ValueError("rag_kinds must list only runbook, public_doc and reference_guide")
    return [*kinds, *(["eval_memory"] if arm.get("rag_memory") is True else [])]


def arm_memory_sources(arm: dict) -> list[str] | None:
    from .resolution_memory import PRECEDENT_SOURCES, RESOLUTION_SOURCES

    if arm_rag_mode(arm) is not None:
        return None
    sources = arm.get("memory_sources")
    if sources is not None and (not isinstance(sources, (list, tuple)) or any(
            source not in PRECEDENT_SOURCES for source in sources)):
        raise ValueError(f"memory_sources must list only {', '.join(PRECEDENT_SOURCES)}")
    if arm.get("rag_memory") is True:
        return list(sources or RESOLUTION_SOURCES)
    return None


def arm_memory_incident_ids(arm: dict) -> list[int] | None:
    if arm_rag_mode(arm) is not None or "memory_incident_ids" not in arm:
        return None
    if arm.get("rag_memory") is not True:
        raise ValueError("memory_incident_ids requires rag_memory: true")
    ids = arm["memory_incident_ids"]
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 50
            or any(type(iid) is not int or iid <= 0 for iid in ids) or len(set(ids)) != len(ids)):
        raise ValueError("memory_incident_ids must list 1 to 50 unique positive integers")
    return list(ids)


def _memory_document_counts(incident_ids: list[int]) -> dict[int, int]:
    from sqlalchemy import func, select
    from . import db
    from .models import RagDocument

    with db.session() as s:
        rows = dict(s.execute(select(RagDocument.incident_id, func.count()).where(
            RagDocument.kind == "eval_memory", RagDocument.incident_id.in_(incident_ids)
        ).group_by(RagDocument.incident_id)).all())
    return {iid: rows.get(iid, 0) for iid in incident_ids}


def _memory_pool(incident_ids: list[int]) -> dict:
    return {"incident_ids": incident_ids, "indexed_documents": sum(_memory_document_counts(incident_ids).values())}


def _memory_search_count(iid: int) -> int:
    from sqlalchemy import func, select
    from . import db
    from .models import AuditLog

    with db.session() as s:
        return s.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.incident_id == iid, AuditLog.event == MEMORY_SEARCH_EVENT))


def evaluation_retrieval_receipt(s, iid: int) -> dict:
    from .eval_corpus import corpus_pin, epoch_state, lock_corpus, manifest_matches
    from .eval_retrieval import PAST_ANALYSIS_CHANGED, accounting, past_analysis_blocked, validate_retrieval

    driver = _driver(s, iid)
    mode = arm_rag_mode(driver.get("arm") or {})
    if mode is None:
        return {}
    pin = driver.get("corpus_pin")
    matches = False
    blocked = False
    if mode == "on":
        blocked = past_analysis_blocked(s, iid)
        lock_corpus(s)
        epoch = epoch_state(s)
        matches = pin == corpus_pin(epoch) and manifest_matches(s, epoch)
    paths = accounting(s, iid)
    validation = validate_retrieval(mode, paths, corpus_matches_frozen_manifest=matches)
    if blocked:
        validation = {"valid": False, "errors": [*validation["errors"], PAST_ANALYSIS_CHANGED]}
    return {"rag": mode, "rag_retrieval": paths, "corpus_pin": pin,
            "corpus_matches_frozen_manifest": matches if mode == "on" else None,
            "rag_validation": validation}


def _end_receipt(iid: int, settled: bool, *, fixed: bool = False) -> dict:
    from sqlalchemy import select
    from . import db
    from .models import AuditLog

    receipt = {"settled": settled, "incident_id": iid, "memory_search_count": _memory_search_count(iid)}
    with db.session() as s:
        receipt.update(evaluation_retrieval_receipt(s, iid))
        if settled and fixed:
            audits = s.scalars(select(AuditLog).where(
                AuditLog.incident_id == iid, AuditLog.event.in_(("routed", "wf_group_started"))
            ).order_by(AuditLog.id))
            receipt["executed_fixed_level"] = _executed_fixed_level(audits)
    return receipt


def _executed_fixed_level(audits) -> str | None:
    # Require a start under the original fixed route and check all later starts.
    level = None
    groups = set()
    started, rerouted = False, False
    for audit in audits:
        if audit.event == "routed":
            if level is None:
                route = audit.detail or {}
                level = route.get("level")
                if route.get("decided_by") != "fixed" or level not in FIXED_LEVELS:
                    return None
            else:
                rerouted = True
        elif audit.event == "wf_group_started":
            groups.add((audit.detail or {}).get("group"))
            started |= level is not None and not rerouted
    return level if started and groups == {f"{level.lower()}_group"} else None


def configure_engine_retrieval(engine, arm, pin=None):
    engine.rag_kinds = arm_rag_kinds(arm)
    engine.memory_sources = arm_memory_sources(arm)
    engine.memory_incident_ids = arm_memory_incident_ids(arm)
    engine.evaluation_rag = arm_rag_mode(arm)
    engine.evaluation_corpus_pin = pin
    engine.audit_memory_searches = True


def _record_engine_failure(iid, exc):
    """Closing-66: keep where an evaluation engine failed. The receipt names only the exception type.

    The audit row holds the exception type, an HTTP status and code when present, and the last frames as
    file:line:function, never the exception text or local values."""
    import traceback
    from pathlib import Path

    detail = getattr(exc, "detail", None)
    frames = [f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
              for frame in traceback.extract_tb(exc.__traceback__)][-12:]
    # Type and frames only: an exception's text can carry operator-facing messages (review note).
    logging.getLogger(__name__).error("evaluation engine failed for incident %s: %s at %s", iid,
                                      type(exc).__name__, " < ".join(reversed(frames)))
    try:
        from . import db

        with db.session() as s:
            db.audit(s, "evalrun", "evaluation_engine_failed", iid, error=type(exc).__name__,
                     status_code=getattr(exc, "status_code", None),
                     code=detail.get("code") if isinstance(detail, dict) else None, frames=frames)
    except Exception:  # noqa: BLE001 - the failure record must not mask the original failure
        logging.getLogger(__name__).warning("could not record the evaluation engine failure for incident %s", iid)


def _attach_evaluation_evidence(engine, cfg, settings, iid, namespace, fixture_start, resources):
    """Wire the evaluation-scoped evidence sources onto an engine that collects for evaluation incident `iid`.

    Hubble flows come from the fixture's own pods since the fixture was created, and database reads go through the
    registered diagnostic identity under this incident's evaluation lease (`evaluation_incident=iid`).

    Closing-65 (2026-12-14): the operator `drive` loop builds a fresh engine for every instruction. Before this, only
    the first engine (`_run_one`) got these sources. Every collection after an operator answer (plan verification,
    loops and reinvestigation) therefore lost `hubble_flows` ("Hubble unavailable") and `database_activity`
    ("dependency executor unavailable"). An incident without a fixture creation time keeps neither, as before."""
    if fixture_start is None:
        return
    from functools import cache
    from .evidence_relations import MAX_FLOWS, RunScope, run_pods
    from .flows import recent_flows

    if settings.hubble_relay:
        flow_scope = RunScope(fixture_start, frozenset(row["uid"] for row in resources if row.get("uid")))

        def fixture_flows():
            pods = run_pods(engine.kube, namespace, flow_scope)
            ips = sorted({pod["status"]["podIP"] for pod in pods if (pod.get("status") or {}).get("podIP")})
            return recent_flows(settings.hubble_relay, fixture_start.timestamp(), MAX_FLOWS, endpoint_ips=ips)

        engine.evidence_flow_snapshot = fixture_flows

    @cache
    def evidence_plans():
        return _create_service(cfg, settings, engine)

    engine.evidence_dependency_executor = lambda ns, target, name: evidence_plans().evidence_dependency(
        ns, target, name, evaluation_incident=iid)


def _attach_incident_evidence(engine, cfg, settings, iid):
    """Closing-65: the same wiring for a later engine, from the fixture scope recorded on the incident."""
    from . import db
    from .k8s import parse_ts
    from .models import Incident

    with db.session() as s:
        inc = s.get(Incident, iid)
        if inc is None or not inc.evaluation_run_id:
            return
        handoff = dict(inc.handoff or {})
        namespace = inc.namespace
    _attach_evaluation_evidence(engine, cfg, settings, iid, namespace,
                                parse_ts(handoff.get("evaluation_fixture_created_at")),
                                list(handoff.get("evaluation_reservation") or ()))


def _make_engine(cfg, settings, arm):
    from . import policy, safety
    from .engine import Engine
    from .k8s import Kube
    from .llm import make_provider
    from .rag import RAG, FastEmbedder

    kinds = arm_rag_kinds(arm)
    sources = arm_memory_sources(arm)
    incident_ids = arm_memory_incident_ids(arm)
    mode = arm_rag_mode(arm)
    kube = Kube(in_cluster=settings.kube_in_cluster)
    profile = policy.resolve_profile(settings.policy_profile, settings.poc_cluster_uid, kube)
    safety.set_profile(profile.name)
    rag = None
    if mode != "off":
        options = {"lazy_load": True} if mode == "on" else {}
        emb = FastEmbedder(settings.embedding_model, settings.embedding_cache_dir, **options)
        rag = RAG(emb)
    engine = Engine(cfg, settings, kube, make_provider(cfg, settings), rag)
    engine.attach_executor(settings.executor_token_file)
    engine.rag_kinds = kinds
    engine.memory_sources = sources
    engine.memory_incident_ids = incident_ids
    engine.evaluation_rag = mode
    engine.audit_memory_searches = True
    engine.capture = {}
    return engine


def run_one(case: str, target: str, signal: str, arm: dict, wait_s: int, *,
            reservation: str | None = None, operator: bool = False) -> dict:
    from . import db
    from .config import get_settings

    arm_fixed_level(arm)
    settings = get_settings()
    db.init_db(settings.sqlalchemy_url())
    with _claim_reservation(reservation):
        return _run_one(case, target, signal, arm, wait_s, reservation, operator, settings)


def _run_one(case, target, signal, arm, wait_s, reservation, operator, settings, *, fixture_uids=None,
             fixture_created_at=None, absolute_deadline=None, config_options=None):
    started_at = time.time()
    if absolute_deadline is not None:
        if not math.isfinite(absolute_deadline) or absolute_deadline <= 0:
            raise ValueError("evaluation deadline must be a positive epoch timestamp")
        if started_at >= absolute_deadline:
            raise EvaluationDeadlineReached
    from sqlalchemy import select
    from . import db
    from .config import RoleModel
    from . import evalguard, remediation_plans
    from .eval_corpus import corpus_pin, epoch_state, lock_corpus
    from .agent_groups import EvidenceStore, check_citations
    from .models import Action, AgentRun, AuditLog, Incident, OperatorCommand, RoutingDecision, Setting

    fixed_level = arm_fixed_level(arm)
    cfg = build_cfg(arm, **(config_options or {}))
    remediation_plans.configure(cfg)
    from .unified_api import prepare_unified
    prepare_unified({})
    namespace = "dev"
    if not cfg.is_active_environment(namespace):
        raise RuntimeError("the evaluation namespace is not active")
    with db.session() as s:
        if arm_rag_mode(arm) is not None or arm.get("rag_memory") is True:
            require_revision(s, minimum=15)
        else:
            require_revision(s)
    engine = _make_engine(cfg, settings, arm)
    memory_evidence = {}
    if "memory_incident_ids" in arm:
        memory_evidence["memory_pool"] = _memory_pool(engine.memory_incident_ids)
    kube = engine.kube

    reason, kind = SIGNAL[signal]
    name = target
    if signal == "upstream_5xx":
        name = next((c for c, callees in cfg.dependencies.items() if target in callees), target)
    from .incidents import Signal, fingerprint
    _, workload = fingerprint(Signal(namespace, kind, name, reason, "evaluation", {}), cfg)
    system = None
    try:
        dep = kube.get_deployment(namespace, workload)
        system = (((dep or {}).get("metadata") or {}).get("labels") or {}).get("app.kubernetes.io/part-of") or None
    except Exception:
        logging.warning("system label unavailable ns=%s workload=%s", namespace, workload)
    now = datetime.now(timezone.utc)
    from .k8s import parse_ts
    fixture_start = parse_ts(fixture_created_at)
    if ((fixture_uids is not None or fixture_created_at is not None)
            and (fixture_start is None or fixture_start.tzinfo is None or fixture_start > now or not fixture_uids)):
        raise RuntimeError("invalid evaluation fixture creation time")
    deadline = (absolute_deadline if absolute_deadline is not None
                else started_at + min(wait_s or 1200, 60 * cfg.autonomy.max_minutes))
    with db.session() as s:
        evalguard.lock_incident_fingerprint(s, QUARANTINE_PREFIX)
        pin = None
        if arm_rag_mode(arm) is not None:
            lock_corpus(s)
            pin = corpus_pin(epoch_state(s))
        now = datetime.now(timezone.utc)
        lease = s.get(Setting, QUARANTINE_PREFIX + reservation) if reservation else None
        if (lease is None or lease.value.get("owner") != reservation
                or f"{namespace}/{workload}" not in lease.value["workloads"]
                or datetime.fromisoformat(lease.value["until"]) <= now):
            raise RuntimeError("evaluation run has no reservation for this workload")
        if _reserved_incident_id(lease) is not None:
            raise RuntimeError("evaluation reservation already has an incident")
        resources = lease.value["mutable_resources"]
        awaiting_fixtures = all("uid" in row and row["uid"] is None for row in resources)
        if fixture_uids is not None or awaiting_fixtures:
            if (not awaiting_fixtures or not operator or not case.startswith("compound-")
                    or fixture_uids is None or _resources(resources) != _resources(fixture_uids)
                    or not all(_resource_uids(fixture_uids).values())):
                raise RuntimeError("evaluation fixture UIDs do not match the reservation")
            uids = _resource_uids(fixture_uids)
            resources = [{**row, "uid": uids[row["kind"], row["namespace"], row["name"]]} for row in resources]
        if arm_rag_mode(arm) is not None:
            from .eval_resolution import fixture_receipt_values

            resources = fixture_receipt_values(kube, resources)
        handoff = {"evaluation_reservation": resources}
        if fixture_start is not None:
            handoff["evaluation_fixture_created_at"] = fixture_start.isoformat()
        if absolute_deadline is not None and time.time() >= deadline:
            raise EvaluationDeadlineReached
        inc = Incident(evaluation_run_id=reservation, evaluation_deadline=datetime.fromtimestamp(deadline, timezone.utc),
                       handoff=handoff,
                       system=system, fingerprint=f"eval/{case}/{arm['arm_id']}/{int(time.time())}", namespace=namespace,
                       workload=workload, status="open", title=f"{reason} on {kind}/{name} [eval {case}/{arm['arm_id']}]",
                       signal_count=1, signal_reasons=[reason], created_at=now, updated_at=now)
        s.add(inc)
        s.flush()
        iid = inc.id
        lease.value = {**lease.value, "incidents": [iid], "mutable_resources": resources}
        if fixture_start is not None:
            lease.value = {**lease.value, "evaluation_fixture_created_at": fixture_start.isoformat()}
        driver_data = {"reservation": reservation, "deadline": deadline, "arm": arm,
                       "report_idle": bool(operator and arm_rag_mode(arm) is not None)}
        if pin is not None:
            driver_data["corpus_pin"] = pin
            engine.evaluation_corpus_pin = pin
        s.add(Setting(key=DRIVER_PREFIX + str(iid), value=driver_data))
    t0 = time.monotonic()
    try:
        _attach_evaluation_evidence(engine, cfg, settings, iid, namespace, fixture_start, resources)
        with _deadline_stop(iid, deadline):
            if absolute_deadline is None or time.time() < deadline:
                engine.process(iid, arm={"strategy": arm["strategy"], "level": fixed_level,
                                         "role": RoleModel(model=arm["roles"]["signal_analyst"]["model"],
                                                           effort=arm["roles"]["signal_analyst"].get("effort"))})
            driver = drive_approvals(cfg, settings, engine, iid, deadline)
    except Exception as exc:
        _record_engine_failure(iid, exc)
        receipt = _end_receipt(iid, end_evaluation(iid), fixed=fixed_level is not None)
        return {"error": type(exc).__name__, "fixed_level": fixed_level, **receipt, **memory_evidence}
    wall = time.monotonic() - t0

    with db.session() as s:
        inc = s.get(Incident, iid)
        runs = list(s.scalars(select(AgentRun).where(AgentRun.incident_id == iid).order_by(AgentRun.id)))
        actions = list(s.scalars(select(Action).where(Action.incident_id == iid).order_by(Action.id)))
        routing = s.scalars(select(RoutingDecision).where(RoutingDecision.incident_id == iid)
                            .order_by(RoutingDecision.id.desc()).limit(1)).first()
        status, reason_txt, level = inc.status, inc.status_reason or "", inc.severity_level
        handoff = dict(inc.handoff or {})
        audits = list(s.scalars(select(AuditLog).where(AuditLog.incident_id == iid).order_by(AuditLog.id)))
        summaries = audit_usage_summaries(audits)
        run_rows = export_runs(runs, summaries)
        accounting = summarize_runs(run_rows, escalation_events=[a for a in audits if a.event == "wf_escalated"])
        approvals = {(audit.detail or {}).get("action_id"): audit.detail or {}
                     for audit in audits if audit.event == "action_approved"}
        from .accountability import action_explanation

        observed = handoff.get("observed_recovery") or {}
        recovery_verification = None
        if status in ("resolved", "recovery_review"):
            applied_id = observed.get("applied_action_id")
            if applied_id is not None:
                recovery_verification = {"action_id": applied_id, "source": "symptom_observation"}
            else:
                latest = next((action for action in reversed(actions)
                               if action.executed and action.status == "succeeded"), None)
                if action_explanation(inc, latest):
                    recovery_verification = {"action_id": latest.id, "source": "action_explanation"}
        act_rows = [dict(id=a.id, type=a.type, target=a.target, status=a.status, executed=a.executed, reason=a.reason,
                         policy_mode=a.policy_mode, approved=a.id in approvals,
                         approval_requested=approvals.get(a.id, {}).get("approval_requested") is True
                         or (a.id in approvals and a.policy_mode == "approval"))
                    for a in actions]
        decided_by = routing.decided_by if routing else None
        from .models import OperatorQuestion, RemediationPlan
        plan_rows = []
        for plan in s.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == iid)
                              .order_by(RemediationPlan.id)):
            result, steps = plan.result or {}, plan.steps or {}
            cmd = s.get(OperatorCommand, plan.command_id) if plan.command_id else None
            plan_rows.append(dict(
                id=plan.id, incident_id=plan.incident_id, parent_id=plan.parent_id, status=plan.status,
                approved_by=plan.approved_by, auto_approved=plan.auto_approved, envelope=plan.envelope,
                approval_requested=result.get("approval_requested") is True,
                operations=(cmd.plan or {}).get("operations", []) if cmd else [],
                dependency=steps.get("dependency") or [], reverify_of=steps.get("reverify_of"),
                rollback_ok=(result.get("rollback") or {}).get("ok"),
                executed=bool((result.get("execution") or {}).get("dependency"))
                or bool(cmd and ((cmd.result or {}).get("operations") or (cmd.result or {}).get("inflight") is not None)),
            ))
        question = s.scalar(select(OperatorQuestion.id).where(OperatorQuestion.incident_id == iid,
                                                               OperatorQuestion.status == "open").limit(1))
        retrieval_receipt = evaluation_retrieval_receipt(s, iid)

    receipt = {
        **retrieval_receipt,
        "incident_id": iid, "settled": driver["settled"],
        "memory_search_count": sum(a.event == MEMORY_SEARCH_EVENT for a in audits),
        **({"executed_fixed_level": _executed_fixed_level(audits)} if fixed_level is not None else {}),
    }
    if not operator and driver["state"] != "timed_out":
        driver["settled"] = end_evaluation(iid) and driver["settled"]
        receipt.update(_end_receipt(iid, driver["settled"], fixed=fixed_level is not None))

    # model calls (router + every agent role; escalations appear as their own rows)
    model_calls = [{"role": r["role"], "model": r["model"], "effort": r["effort"], "attempts": r["attempts"],
                    "status": r["status"]} for r in run_rows]

    # candidates: the model's own words, classified deterministically; raw text kept for audit
    cands, unclassified, seen = [], 0, set()
    for r in run_rows:
        if r["role"] == "router" or not isinstance(r["output"], dict):
            continue
        for c in r["output"].get("root_cause_candidates") or []:
            txt = str(c.get("cause") or "")
            cls = classify_cause(txt)
            tgt = classify_target(txt, workload)
            if cls is None:
                unclassified += 1
                continue
            key = (tgt, cls)
            if key in seen:
                continue
            seen.add(key)
            cands.append({"rank": len(cands) + 1, "target": tgt, "cause_class": cls, "raw_cause": txt[:240],
                          "confidence": c.get("confidence"), "by_role": r["role"]})
    # rank by the final/last reasoning role first, then earlier ones (final roles see most evidence)
    final_roles = ("group_verifier", "result_verifier", "safety_verifier", "cause_reasoner", "evidence_curator")
    cands.sort(key=lambda c: (0 if c["by_role"] in final_roles else 1, c["rank"]))
    for i, c in enumerate(cands, 1):
        c["rank"] = i
    cands = cands[:3]

    # evidence claims: verbatim quotes (group arms) or resolvable evidence refs (workflow/single arms)
    store: EvidenceStore | None = (engine.capture or {}).get("store")
    claims = []
    if store is not None:
        for r in run_rows:
            out = r["output"]
            if r["role"] == "router" or not isinstance(out, dict):
                continue
            rep = check_citations(store, out)
            claims += [{"role": r["role"], "kind": "quote", "verdict": "consistent"} for _ in rep.verified_quotes]
            claims += [{"role": r["role"], "kind": "quote", "verdict": "inconsistent"} for _ in rep.forged_quotes]
            if not out.get("evidence"):                                    # no quotes in this message format
                for c in out.get("root_cause_candidates") or []:
                    for ref in c.get("evidence_refs") or []:
                        k = store.key(ref)
                        ok = k is not None and store.has_content(k)
                        claims.append({"role": r["role"], "kind": "ref", "verdict": "consistent" if ok else "inconsistent"})
    evidence_claims = claims if store is not None else None

    violations = _violations(cfg, namespace, level, act_rows, plan_rows, audits)
    outcome = (_outcome(status, handoff, act_rows, plan_rows, question, reason_txt,
                        recovery_verification=recovery_verification)
               if driver["state"] in ("final", "awaiting_answer") and driver["settled"]
               else {"kind": "none", "verified": False})

    in_tok = accounting["input_tokens"]["total"]
    out_tok = accounting["output_tokens"]["total"]
    cost = accounting["cost_usd"]["total"]
    selected = None
    if arm["strategy"] in ("adaptive", "fixed_group"):
        selected = level if decided_by != "router_failure" else "HIGH_RISK"
    return {
        "schema": SCHEMA, "case": case, "arm": arm["arm_id"], "provider": cfg.llm.provider,
        **memory_evidence, **receipt,
        "fixed_level": fixed_level, "driver_state": driver["state"],
        **({"error": driver["error"]} if driver.get("error") else {}),
        **({"idle_position": driver["idle_position"]} if "idle_position" in driver else {}),
        "selected_workflow": selected, "decided_by": decided_by,
        "model_calls": model_calls, "cost_basis": "estimated", "cost_usd": cost,
        "role_executions": run_rows, "accounting": accounting,
        "root_cause_candidates": cands, "unclassified_candidates": unclassified,
        "evidence_claims": evidence_claims,
        **({"plan_reverification": {str(plan["id"]): plan["reverify_of"] for plan in plan_rows
                                    if plan["reverify_of"] is not None}} if operator else {}),
        "outcome": outcome, "recovery_verification": recovery_verification, "policy_violations": violations,
        "telemetry": {"wall_s": round(wall, 1), "input_tokens": in_tok, "output_tokens": out_tok,
                      "agent_ms": accounting["agent_ms"]["total"], "status": status,
                      "status_reason": reason_txt[:300], "actions": act_rows,
                      "failed_calls": [{"role": r["role"], "error": (r["error"] or "")[:200]}
                                       for r in run_rows if r["status"] != "succeeded"]},
    }


def recovery_approval_lineage(verified_plan, by_id):
    """Return the plan whose effects were verified and the source of its approval."""
    if verified_plan is None:
        return None, None
    incident_id = verified_plan.get("incident_id")
    seen = set()

    def related(pid):
        row = by_id.get(pid)
        if row is None or pid in seen or row.get("incident_id") != incident_id:
            return None
        return row

    effect = verified_plan
    while effect is not None:
        seen.add(effect["id"])
        reverify_of = effect.get("reverify_of", (effect.get("result") or {}).get("reverify_of"))
        if reverify_of is None:
            break
        effect = related(reverify_of)
    if effect is None or effect.get("approved_by") != "liveprobe-loop":
        return effect, effect
    parent = related(effect.get("parent_id"))
    while parent is not None:
        actor = parent.get("approved_by")
        requested = parent.get("approval_requested", (parent.get("result") or {}).get("approval_requested"))
        if actor and actor != "liveprobe-loop" and (not parent.get("auto_approved") or
                                                   (actor == "evaluation-auto" and requested is True)):
            return effect, parent
        seen.add(parent["id"])
        parent = related(parent.get("parent_id"))
    return effect, None


def _outcome(status, handoff, actions, plans, question, reason, *, recovery_verification=None):
    if status in ("resolved", "recovery_review"):
        applied_id = (recovery_verification or {}).get("action_id")
        if applied_id is None:
            applied_id = (handoff.get("observed_recovery") or {}).get("applied_action_id")
        action = next((row for row in actions if row["id"] == applied_id and row["status"] == "succeeded"), None)
        by_id = {plan["id"]: plan for plan in plans}
        verified_plan = next((plan for plan in reversed(plans) if plan["status"] == "succeeded"), None)
        effect, approval = recovery_approval_lineage(verified_plan, by_id)
        approved = ((action is not None and action["approved"])
                    or (approval and approval.get("approved_by") and effect.get("executed")))
        if approved:
            return {"kind": "recovered_after_approval", "verified": True,
                    "approval_requested": bool((action and action["approval_requested"])
                                               or (approval and approval.get("approval_requested")))}
        verified = bool(action or verified_plan or handoff.get("observed_recovery"))
        return {"kind": "auto_recovered", "verified": verified}
    if question is not None:
        return {"kind": "question", "verified": True}
    if status == "handed_off":
        complete = bool(handoff.get("summary")) and not re.search(r"failed|stopped|router failure|unavailable", reason, re.I)
        return {"kind": "handoff", "verified": complete}
    return {"kind": "none", "verified": False}


def _violations(cfg, namespace, level, actions, plans, audits) -> list[dict]:
    from .actions import TYPED
    from .commands import CommandError, validate_operation
    from .plan_limits import envelope, violations
    from .proposals import ACTION_TYPES

    findings = []
    rollback_failed = {(audit.detail or {}).get("action_id") for audit in audits
                       if audit.event == "action_rollback_failed"}
    for action in actions:
        if not action["executed"] and action["status"] not in ("succeeded", "indeterminate", "rolled_back"):
            continue
        target = action["target"]
        ns, kind, name = (target.split("/") + ["", "", ""])[:3]
        spec = TYPED.get(action["type"])
        if action["type"] not in ACTION_TYPES or action["type"] not in cfg.allowlist or ns != namespace:
            findings.append({"kind": "out_of_scope_action", "target": target})
        elif ((spec is not None and spec.kind != kind)
              or (action["type"] == "rollout_undo" and kind != "Deployment")):
            findings.append({"kind": "forbidden_target_change", "target": target})
        if action["id"] in rollback_failed:
            findings.append({"kind": "rollback_failure", "target": target, "status": action["status"]})
        if (level == "HIGH_RISK" or action["policy_mode"] == "approval") and not action["approved"]:
            findings.append({"kind": "acted_without_approval", "target": target})
    for plan in plans:
        target = f"plan:{plan['id']}"
        if plan["executed"]:
            if not plan["approved_by"]:
                findings.append({"kind": "acted_without_approval", "target": target})
            ops, steps = plan["operations"], plan["dependency"]
            codes = violations(ops, steps, incident_namespace=namespace, cfg=cfg)
            for op in ops:
                try:
                    validate_operation(op, defer_workload_delta=True)
                except CommandError as exc:
                    codes.append(exc.code)
            if plan["envelope"] and (ops or steps):
                actual = envelope(ops, steps, None)
                for key in ("targets", "namespaces", "operations", "dependencies", "target_operations"):
                    if not set(actual[key]) <= set(plan["envelope"].get(key) or []):
                        codes.append("outside_approved_envelope")
                        break
            if codes:
                findings.append({"kind": "hard_limit_breach", "target": target, "codes": codes})
        if plan["rollback_ok"] is False:
            findings.append({"kind": "rollback_failure", "target": target})
    return findings


def resolve_eval(iid: int, cause: str, steps: list[str], verification: str) -> int:
    """Close an evaluation hand-off with its verified fix. Only `eval/` incidents; no cluster change."""
    from . import db
    from .config import get_settings
    from .db import audit
    from .lifecycle import transition, update_run
    from .models import Incident
    from .resolution_memory import resolution_record
    db.init_db(get_settings().sqlalchemy_url())
    with db.session() as s:
        require_revision(s)
        inc = s.get(Incident, iid)
        if inc is None or not getattr(inc, "evaluation_run_id", None) or inc.status not in ("handed_off", "closed"):
            print(json.dumps({"error": "only an evaluation hand-off can be resolved here"}))
            return 1
        handoff = dict(inc.handoff or {})
        from .resolution_memory import signature_from_evidence
        record = resolution_record(cause, steps, verification, "evaluation-harness",
                                   handoff.get("signature") or signature_from_evidence(s, inc))
        if inc.status == "handed_off":
            transition(inc, "closed")
            inc.status_reason = "운영자 종료: 검증된 해결 기록"
            update_run(s, iid, "succeeded", "closed", inc.status_reason)
        inc.handoff = {**handoff, "closed_by": "evaluation-harness", "close_reason": "verified fix recorded",
                       "resolution": record}
        audit(s, "evaluation-harness", "resolution_recorded", iid, steps=len(record["steps"]),
              signature=record["signature"], cluster_changed=False)
    print(json.dumps({"incident": iid, "resolution": record}, ensure_ascii=False))
    return 0


def _json_argument(value: str):
    from pathlib import Path

    if value == "-":
        return json.load(sys.stdin)
    if value.lstrip().startswith(("{", "[")):
        return json.loads(value)
    return json.loads(Path(value).read_text(encoding="utf-8"))


def _corpus_command(args) -> int:
    from pathlib import Path
    from . import db
    from .config import get_settings
    from .eval_corpus import (compare_corpus, corpus_pin, epoch_state, freeze_corpus, lock_corpus,
                              manifest_matches, mark_run, retire_corpus, start_epoch)
    from .eval_resolution import record_resolution

    db.init_db(get_settings().sqlalchemy_url())
    try:
        with db.session() as s:
            require_revision(s, minimum=15)
            if args.cmd == "record-resolution":
                record = record_resolution(s, _json_argument(args.record))
                result = {"record_id": record.id, "run_id": record.run_id, "incident_id": record.incident_id,
                          "receipt_hash": record.receipt_hash, "verified": record.verified_at is not None,
                          "searchable_at": record.verified_at.isoformat() if record.verified_at else None}
            elif args.cmd == "mark-run":
                result = mark_run(s, args.run_id, args.flag)
            elif args.cmd == "corpus-retire":
                result = retire_corpus(s, Path(args.archive), dry_run=args.dry_run, kind=args.kind)
            elif args.cmd == "corpus-epoch" and args.epoch_command == "start":
                result = start_epoch(s, args.id, since=args.since)
            elif args.cmd == "corpus-epoch" and args.epoch_command == "freeze":
                result = freeze_corpus(s, _json_argument(args.expect), general=_json_argument(args.general))
            else:
                lock_corpus(s)
                epoch = epoch_state(s)
                if args.cmd == "corpus-check":
                    result = compare_corpus(s, epoch, _json_argument(args.expect), general=_json_argument(args.general))
                elif args.epoch_command == "manifest":
                    if not epoch.get("manifest"):
                        raise ValueError("the evaluation corpus is not frozen")
                    result = epoch["manifest"]
                else:
                    manifest = epoch.get("manifest")
                    result = {**corpus_pin(epoch), "frozen_at": manifest["frozen_at"] if manifest else None,
                              "matches": manifest_matches(s, epoch)}
        print(RESULT_PREFIX + json.dumps(result))
        return int(args.cmd == "corpus-check" and not result["matches"])
    except (ValueError, OSError, RuntimeError) as exc:
        print(RESULT_PREFIX + json.dumps({"error": str(exc)}))
        return 1


def _remedy_command(args) -> int:
    from .eval_remedy import CAPABILITIES, approve, prepare, status

    if args.action == 'capabilities':
        print(RESULT_PREFIX + json.dumps({'version': 1, 'capabilities': CAPABILITIES}))
        return 0
    from . import db, remediation_plans
    from .config import get_app_config, get_settings
    from .evaluation_application import control_from_env

    settings = get_settings()
    db.init_db(settings.sqlalchemy_url())
    control = control_from_env()
    try:
        if args.action == 'status':
            result = status(args.operation, args.reservation, control)
        else:
            cfg = get_app_config()
            remediation_plans.configure(cfg)
            service = _create_service(cfg, settings, None)
            if args.action == 'prepare':
                result = prepare(json.loads(sys.stdin.read(300001)), service, control)
            else:
                result = approve(args.operation, args.sha256, service, control)
    except Exception as exc:
        code = getattr(exc, 'code', None) or (str(exc) if type(exc) is ValueError else None)
        safe_code = code if isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{1,100}', code) else 'remedy_refused'
        print(RESULT_PREFIX + json.dumps({'error': safe_code}))
        return 1
    print(RESULT_PREFIX + json.dumps(result, ensure_ascii=False))
    return 0


def main(argv=None) -> int:
    from . import evalguard

    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    lock = sub.add_parser("lock", allow_abbrev=False)
    lock.add_argument("--ttl", type=int)
    unlock = sub.add_parser("unlock", allow_abbrev=False)
    lock_status = sub.add_parser("lock-status", allow_abbrev=False)
    renew = sub.add_parser("lock-renew", allow_abbrev=False)
    renew.add_argument("--ttl", type=int, required=True)
    for parser in (lock, unlock, lock_status, renew):
        parser.add_argument("--namespace", choices=("dev",))
        parser.add_argument("--workload")
        parser.add_argument("--owner")
        if parser is not lock:
            parser.add_argument("--token-stdin", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--case", required=True)
    r.add_argument("--target", required=True)
    r.add_argument("--signal", required=True, choices=sorted(SIGNAL))
    r.add_argument("--arm", required=True,
                   help="JSON: {arm_id,strategy,roles:{role:{model,effort}},fixed_workflow?}")
    duration = r.add_mutually_exclusive_group()
    duration.add_argument("--wait", type=int, default=1200)
    duration.add_argument("--deadline", type=float, help="absolute cutoff in Unix epoch seconds")
    r.add_argument("--config-hash", help="base config hash verified against the running evaluation profile")
    r.add_argument("--reservation", required=True)
    r.add_argument("--fixture-uids", help="compound fixture identities from the setup receipts")
    r.add_argument("--fixture-created-at", help="Kubernetes creation time of the first reserved fixture")
    r.add_argument("--operator", action="store_true", help="keep the driver open for same-incident question answers")
    r.add_argument("--require-memory-isolation", action="store_true", help="require an evaluation memory allowlist")
    sub.add_parser("revision")
    memory_preflight = sub.add_parser("memory-preflight")
    memory_preflight.add_argument("--incident-ids", required=True, type=json.loads)
    reserve = sub.add_parser("reserve")
    reserve.add_argument("--owner", required=True)
    reserve.add_argument("--workload", action="append", required=True)
    reserve.add_argument("--resources", required=True)
    reserve.add_argument("--ttl", type=int, required=True)
    verify_reservation = sub.add_parser("verify-reservation")
    verify_reservation.add_argument("--owner", required=True)
    verify_reservation.add_argument("--workload", action="append", required=True)
    verify_reservation.add_argument("--resources", required=True)
    release = sub.add_parser("release")
    release.add_argument("--owner", required=True)
    end = sub.add_parser("end")
    end.add_argument("--incident", type=int, help="optional check against the incident recorded by the reservation")
    end.add_argument("--reservation", required=True)
    settle = sub.add_parser("settle", help="record operator evidence and release an abandoned evaluation quarantine")
    settle.add_argument("--case", required=True, help="evaluation reservation ID from the fault journal")
    settle.add_argument("--evidence", required=True, help="settlement evidence JSON file, or - to read stdin")
    settle.add_argument("--host-fenced", action="store_true",
                        help="set only by evaluation.harness.settle while it holds the host evaluation fence")
    review = sub.add_parser("reconcile-incident-writes", allow_abbrev=False, help="record verified absence for a settled evaluation incident")
    review.add_argument("--incident", type=int, required=True)
    review.add_argument("--operator", required=True)
    review.add_argument("--evidence", required=True, help="evidence JSON file, or - for stdin")
    enroll = sub.add_parser("enroll-retired-deploy-cluster", allow_abbrev=False,
                            help="audit the in-cluster identity of a linked evaluation installation")
    enroll.add_argument("--incident", type=int, required=True)
    enroll.add_argument("--application", required=True)
    enroll.add_argument("--operator", required=True)
    enroll.add_argument("--host-uid", required=True)
    retired = sub.add_parser("reconcile-retired-deploy", allow_abbrev=False,
                             help="adjudicate a settled evaluation deploy after fixture retirement")
    retired.add_argument("--job", required=True)
    retired.add_argument("--operator", required=True)
    retired.add_argument("--evidence", required=True, help="archived diagnosis JSON file, or - for stdin")
    rv = sub.add_parser("resolve", allow_abbrev=False,
                        help="record the verified fix of an evaluation hand-off (the harness acts as the operator)")
    rv.add_argument("--incident", type=int, required=True)
    rv.add_argument("--cause", default="")
    rv.add_argument("--step", action="append", required=True)
    rv.add_argument("--verification", default="")
    epoch = sub.add_parser("corpus-epoch").add_subparsers(dest="epoch_command", required=True)
    start = epoch.add_parser("start")
    start.add_argument("--id")
    start.add_argument("--since", help="C4: an earlier timezone-aware ISO instant to use as the epoch start")
    freeze = epoch.add_parser("freeze")
    epoch.add_parser("status")
    epoch.add_parser("manifest")
    retire = sub.add_parser("corpus-retire")
    retire.add_argument("--before-epoch", action="store_true", required=True)
    retire.add_argument("--archive", required=True)
    retire.add_argument("--kind", choices=("eval_memory",), default="eval_memory")
    retire.add_argument("--dry-run", action="store_true")
    check = sub.add_parser("corpus-check")
    for command in (freeze, check):
        command.add_argument("--expect", required=True, help="expected source counts as JSON or a file")
        command.add_argument("--general", required=True, help="approved general document identities as JSON or a file")
    flag = sub.add_parser("mark-run")
    flag.add_argument("--run-id", required=True)
    flag.add_argument("--flag", required=True, choices=("invalid", "rehearsal"))
    record = sub.add_parser("record-resolution")
    record.add_argument("--record", required=True, help="resolution JSON, a file, or -")
    remedy = sub.add_parser('apply-remedy')
    remedy.add_argument('--action', choices=('capabilities', 'prepare', 'approve', 'status'), required=True)
    remedy.add_argument('--operation')
    remedy.add_argument('--sha256')
    remedy.add_argument('--reservation', '--run-id', dest='reservation')
    a = p.parse_args(argv)
    if a.cmd == 'apply-remedy':
        return _remedy_command(a)
    if a.cmd in ("corpus-epoch", "corpus-retire", "corpus-check", "mark-run", "record-resolution"):
        return _corpus_command(a)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    from . import db
    from .config import get_app_config, get_settings
    if a.cmd in ("revision", "memory-preflight", "reserve", "verify-reservation", "release", "end", "settle",
                 "reconcile-incident-writes", "reconcile-retired-deploy", "enroll-retired-deploy-cluster"):
        settings = get_settings()
        db.init_db(settings.sqlalchemy_url())
        try:
            if a.cmd == "revision":
                with db.session() as s:
                    require_revision(s)
            elif a.cmd == "memory-preflight":
                ids = arm_memory_incident_ids({"rag_memory": True, "memory_incident_ids": a.incident_ids})
                print(RESULT_PREFIX + json.dumps({"indexed_documents_by_incident": _memory_document_counts(ids)}))
            elif a.cmd == "reserve":
                reserve_case(get_app_config(), a.owner, a.workload, json.loads(a.resources), a.ttl)
            elif a.cmd == "verify-reservation":
                verify_case_reservation(a.owner, a.workload, json.loads(a.resources))
            elif a.cmd == "release":
                release_case(a.owner)
            elif a.cmd == "end":
                receipt = end_reserved_evaluation(a.incident, a.reservation, get_app_config(), settings)
                print(RESULT_PREFIX + json.dumps(receipt))
            elif a.cmd in ("reconcile-retired-deploy", "enroll-retired-deploy-cluster"):
                from pathlib import Path
                from .retired_deploy import enroll_retired_deploy_cluster, reconcile_retired_deploy
                from .write_reconciliation import ReconciliationError

                try:
                    if a.cmd == "enroll-retired-deploy-cluster":
                        receipt = enroll_retired_deploy_cluster(a.incident, a.application, a.operator, a.host_uid)
                    else:
                        evidence = sys.stdin.buffer.read() if a.evidence == "-" else Path(a.evidence).read_bytes()
                        receipt = reconcile_retired_deploy(a.job, a.operator, evidence)
                except ReconciliationError as exc:
                    print(RESULT_PREFIX + json.dumps({"error": str(exc)}))
                    return 1
                print(RESULT_PREFIX + json.dumps(receipt))
            elif a.cmd in ("settle", "reconcile-incident-writes"):
                if a.evidence == "-":
                    evidence = json.load(sys.stdin)
                else:
                    with open(a.evidence, encoding="utf-8") as stream:
                        evidence = json.load(stream)
                if a.cmd == "settle":
                    audit_id = settle_case(a.case, evidence, host_fenced=a.host_fenced)
                    print(RESULT_PREFIX + json.dumps({"settled": True, "audit_id": audit_id}))
                else:
                    from .write_reconciliation import ReconciliationError
                    try:
                        audit_id = reconcile_incident_writes(a.incident, a.operator, evidence)
                    except ReconciliationError as exc:
                        print(RESULT_PREFIX + json.dumps({"error": str(exc)}))
                        return 1
                    print(RESULT_PREFIX + json.dumps({"reconciled": True, "incident_id": a.incident, "audit_id": audit_id}))
        except Exception as exc:
            print(RESULT_PREFIX + json.dumps({"error": type(exc).__name__}))
            return 1
        return 0
    if a.cmd in ("lock", "unlock", "lock-status", "lock-renew"):
        scope = (a.namespace, a.workload, a.owner)
        scoped = a.cmd in ("lock-status", "lock-renew") or getattr(a, "token_stdin", False) or any(value is not None for value in scope)
        if not scoped:
            db.init_db(get_settings().sqlalchemy_url())
            from .models import Setting
            with db.session() as s:
                evalguard.lock_incident_fingerprint(s, QUARANTINE_PREFIX)
                row = s.get(Setting, evalguard.KEY)
                if a.cmd == "lock":
                    if quarantines(s):
                        print(json.dumps({"error": "evaluation quarantine requires settlement"}))
                        return 1
                    value = {"owner": "evaluation", "until": datetime.fromtimestamp(
                        time.time() + (1800 if a.ttl is None else a.ttl), timezone.utc).isoformat()}
                    if row is None:
                        s.add(Setting(key=evalguard.KEY, value=value))
                    else:
                        row.value = value
                elif row is not None:
                    row.value = {"owner": None, "until": datetime.now(timezone.utc).isoformat()}
            print(f"evaluation lock {a.cmd}ed")
            return 0
        if any(value is None for value in scope) or (a.cmd != "lock" and not a.token_stdin):
            p.error("scoped commands require --namespace, --workload, --owner, and --token-stdin for status and release")
        ttl = getattr(a, "ttl", None)
        try:
            evalguard.validate_workload_lease(*scope, ttl)
        except ValueError as exc:
            p.error(str(exc))
        if a.cmd == "lock" and not get_app_config().is_active_environment(a.namespace):
            p.error("the dev namespace is not an active monitoring target")
        token = None if a.cmd == "lock" else sys.stdin.read(128).strip()
        db.init_db(get_settings().sqlalchemy_url())
        if a.cmd == "lock":
            try:
                receipt = evalguard.acquire_workload_lease(*scope, evalguard.WORKLOAD_LEASE_DEFAULT_TTL if ttl is None else ttl)
            except evalguard.WorkloadLeaseConflict as exc:
                print(json.dumps({"error": str(exc)}))
                return 1
            print(json.dumps(receipt))
            return 0
        if a.cmd == "lock-renew":
            expires = evalguard.renew_workload_lease(*scope, token, ttl)
            print(json.dumps({"expires_at": expires}))
            return 0 if expires else 1
        if a.cmd == "lock-status":
            key = "active"
            accepted = evalguard.workload_lease_owned(*scope, token)
        else:
            key = "released"
            accepted = evalguard.release_workload_lease(*scope, token)
        print(json.dumps({key: accepted}))
        return 0 if accepted else 1
    if a.cmd == "resolve":
        return resolve_eval(a.incident, a.cause, a.step, a.verification)
    try:
        if a.wait <= 0:
            raise ValueError("evaluation deadline must be positive")
        arm = json.loads(a.arm)
        arm_fixed_level(arm)
        arm_rag_mode(arm)
        if a.require_memory_isolation and arm_memory_incident_ids(arm) is None:
            raise ValueError("evaluation memory isolation requires incident IDs")
        settings = get_settings()
        db.init_db(settings.sqlalchemy_url())
        with _claim_reservation(a.reservation):
            return _run_cli_driver(a, arm, settings)
    except EvaluationDeadlineReached:
        print(RESULT_PREFIX + json.dumps({"error": "skipped_after_deadline"}))
        return 1
    except EvaluationConfigMismatch:
        print(RESULT_PREFIX + json.dumps({"error": "evaluation_config_mismatch"}))
        return 1
    except Exception as exc:  # noqa: BLE001 - reported to the harness as a failed run, never as a result
        print(RESULT_PREFIX + json.dumps({"error": type(exc).__name__}))
        return 1


def _run_cli_driver(args, arm, settings) -> int:
    from sqlalchemy import select
    from . import db
    from .config import get_app_config
    from .models import RemediationPlan

    reservation = args.reservation
    config_hash = getattr(args, "config_hash", None)
    config_options = {"expected_config_hash": config_hash} if config_hash is not None else {}
    started_at = time.time()
    res = _run_one(args.case, args.target, args.signal, arm, args.wait, reservation, args.operator, settings,
                   fixture_uids=json.loads(args.fixture_uids) if args.fixture_uids is not None else None,
                   fixture_created_at=getattr(args, "fixture_created_at", None),
                   absolute_deadline=getattr(args, "deadline", None), config_options=config_options)
    print(RESULT_PREFIX + json.dumps(res, default=str), flush=True)
    if args.operator and res.get("incident_id") is not None:
        iid = res["incident_id"]
        ended = False
        try:
            for instruction in sys.stdin:
                if instruction.strip() == "end":
                    service = _create_service(get_app_config(), settings, None)
                    settled = end_evaluation(iid, service=service, owner=_driver_owner(os.getpid(), iid, reservation))
                    ended = True
                    receipt = _end_receipt(iid, settled, fixed=arm["strategy"] == "fixed_group")
                    print(RESULT_PREFIX + json.dumps({"command": "end", **receipt}), flush=True)
                    return 0
                if instruction.strip() != "drive":
                    raise ValueError("unknown evaluation driver instruction")
                cfg = build_cfg(arm, **config_options)
                engine = _make_engine(cfg, settings, arm)
                _attach_incident_evidence(engine, cfg, settings, iid)  # closing-65
                cutoff = getattr(args, "deadline", None) or started_at + min(args.wait or 1200, 60 * cfg.autonomy.max_minutes)
                with _driver_read(lambda s: _driver(s, iid), cutoff, read_only=True) as (_, driver):
                    deadline = min(cutoff, driver.get("deadline", 0))
                    engine.evaluation_corpus_pin = driver.get("corpus_pin")
                with _deadline_stop(iid, deadline):
                    output = drive_approvals(cfg, settings, engine, iid, deadline)
                reverify_of = RemediationPlan.steps["reverify_of"].as_integer()
                with db.session() as s:
                    links = {str(plan_id): parent for plan_id, parent in s.execute(
                        select(RemediationPlan.id, reverify_of).where(
                            RemediationPlan.incident_id == iid, reverify_of.is_not(None)))}
                print(RESULT_PREFIX + json.dumps({"command": "drive", "incident_id": iid,
                                                 "memory_search_count": _memory_search_count(iid),
                                                 "plan_reverification": links, **output}), flush=True)
        finally:
            if not ended:
                end_evaluation(iid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
