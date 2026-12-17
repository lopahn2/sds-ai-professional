#!/bin/sh
# Read-only checks for the safe-mode rollback of liveprobe-api (docs/plans/remediation-round-2026-11-29-worklog.md §4).
#
#   scripts/rollback-idle-check.sh <kube-context>                    # idle check, before and after the patch
#   scripts/rollback-idle-check.sh <kube-context> --expect-safe-mode # after the patch: no write in flight + safe mode
#
# Idle = nothing that can write is in flight, counted in each store's own database inside read-only transactions:
#   Core DB (`liveprobe`): runner_jobs not done/failed (incl. `claimed`); remediation plans preparing/approved/
#     executing/verifying; operator commands awaiting_confirmation/executing/rolling_back (a confirmation already
#     accepted by the old API can still turn into a write); typed actions approved/executing/verifying;
#     workflow runs running/resume_pending.
#   Application DB (`liveprobe_application`): claimable queued jobs and leased/running jobs. Queued jobs blocked
#     by paused environments, paused release waits, and unresolved reconciliations are reported separately.
# With --expect-safe-mode only work that can still write counts (leased/running jobs whose lease has not expired, and
# the in-API activity above); queued
# read-only collection and reconciliation jobs may wait for the runners, which safe mode keeps away from prd/GitHub writes.
# Prints one JSON line; exits 0 only when idle (and, with --expect-safe-mode, the serving process is in safe mode).
# Never prints connection strings or secrets.
set -eu
CTX="${1:?usage: rollback-idle-check.sh <kube-context> [--expect-safe-mode]}"
EXPECT="${2:-}"
kubectl --context "$CTX" -n liveprobe-system exec -i deploy/liveprobe-api -c api -- env EXPECT_SAFE_MODE="$EXPECT" python - <<'EOF'
import json, os, sys, time
from sqlalchemy import select, text
from app import db
from app.config import get_app_config, get_settings
from app.environments import ACTIVE_ENVIRONMENTS
from app.application.pr_release import PR_JOB_STATES
from app.application.settings import ApplicationSettings
from app.application.storage import Incident, Job, Store

CORE = {
    "runner_jobs": "select count(*) from runner_jobs where status not in ('done', 'failed')",
    "plans": "select count(*) from remediation_plans where status in ('preparing', 'approved', 'executing', 'verifying')",
    "commands": "select count(*) from operator_commands where status in ('awaiting_confirmation', 'executing', 'rolling_back')",
    "actions": "select count(*) from actions where status in ('approved', 'executing', 'verifying')",
    "workflow_runs": "select count(*) from workflow_runs where status in ('running', 'resume_pending')",
}
db.init_db(get_settings().sqlalchemy_url())
with db.session() as s:
    s.execute(text("set transaction read only"))
    counts = {name: s.execute(text(sql)).scalar_one() for name, sql in CORE.items()}

after_patch = os.environ.get("EXPECT_SAFE_MODE") == "--expect-safe-mode"
store = Store(ApplicationSettings.from_env(), core_process=True)
paused_jobs = None
paused_releases = None
unresolved_reconciliations = None
if store.factory is None:
    counts["application_jobs"] = None
else:
    paused_envs = set(ACTIVE_ENVIRONMENTS) & set(get_app_config().historical_namespaces)
    with store.read() as s:
        s.execute(text("set transaction read only"))
        releases = {}

        def record_release(release_id, environments):
            if isinstance(release_id, str) and release_id and environments:
                releases.setdefault(release_id, set()).update(environments)

        wait = Incident.document["data"]["release_wait"]
        for release_id, environments in s.execute(select(wait["release_id"].as_string(), wait["environments"])
                                                     .where(wait["release_id"].as_string().is_not(None))):
            record_release(release_id, paused_envs.intersection(environments or []))

        paused_jobs = 0
        blocking_jobs = 0
        unresolved_reconciliations = 0
        now = time.time()
        jobs = select(Job, Incident.document["environment"].as_string(),
                      Incident.document["data"]["release"]["release_id"].as_string()).outerjoin(
            Incident, Job.incident_id == Incident.id).where(
                Job.status.in_(("queued", "claimed", "leased", "running", "reconciliation_required")))
        for job, environment, release_id in s.execute(jobs):
            if job.status == "reconciliation_required":
                unresolved_reconciliations += 1
                continue
            payload = job.payload or {}
            blocked_envs = set()
            if job.status == "queued" and job.kind != "reconcile" and job.kind not in PR_JOB_STATES:
                blocked_envs = paused_envs.intersection((environment, payload.get("environment"), payload.get("stage")))
            if blocked_envs:
                paused_jobs += 1
                record_release(payload.get("release_id") or release_id, blocked_envs)
            elif not after_patch or (job.status in ("claimed", "leased", "running") and job.lease_until is not None and job.lease_until > now):
                # Expired leases cannot write; after the patch they can be reconciled once a runner polls again.
                blocking_jobs += 1
        counts["application_jobs"] = blocking_jobs
        paused_releases = [{"release_id": release_id, "environments": sorted(environments)}
                           for release_id, environments in sorted(releases.items())]

report = {**counts, "paused_application_jobs": paused_jobs, "paused_application_releases": paused_releases,
          "unresolved_application_reconciliations": unresolved_reconciliations,
          "idle": all(value == 0 for value in counts.values())}
ok = report["idle"]
if after_patch:
    from app.remediation_plans import safe_mode
    report["safe_mode"] = bool(safe_mode())
    ok = ok and report["safe_mode"]
print(json.dumps(report))
sys.exit(0 if ok else 1)
EOF
