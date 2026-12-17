#!/usr/bin/env python3
"""Exercise core safe-mode startup on a disposable PostgreSQL copy."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from secrets import token_hex
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import Mock, patch

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


ROOT = Path(__file__).resolve().parents[1] / "liveprobe"
PLAN_HASH = "a" * 64


def isolated_url(value):
    url = make_url(value)
    name = url.database or ""
    # libpq connection options can otherwise replace the database from the URL path.
    if (url.get_backend_name() != "postgresql" or not name.startswith("lp_rehearsal_")
            or "=" in name or {"dbname", "database", "service"} & url.query.keys()):
        raise ValueError("isolated PostgreSQL database name required")
    return url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def seed(cfg, target, owner):
    from app import db, evalrun
    from app.models import Incident, RemediationPlan, Setting

    reserved = [{"kind": "Service", "namespace": "dev", "name": target,
                 "uid": "safe-mode-rehearsal", "fields": ["/spec/selector"]}]
    evalrun.reserve_case(cfg, owner, [f"dev/{target}"], reserved, 600)
    now = datetime.now(timezone.utc)
    deadline = now + timedelta(minutes=5)
    with db.session() as session:
        incident = Incident(namespace="dev", workload=target, fingerprint=f"eval/rehearsal/{owner}",
                            status="awaiting_operator", severity_level="NORMAL",
                            evaluation_run_id=owner, evaluation_deadline=deadline,
                            handoff={"evaluation_reservation": reserved})
        session.add(incident)
        session.flush()
        lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + owner)
        lease.value = {**lease.value, "incidents": [incident.id]}
        session.add(Setting(key=evalrun.DRIVER_PREFIX + str(incident.id),
                            value={"reservation": owner, "deadline": deadline.timestamp(), "arm": {}}))
        plan = RemediationPlan(incident_id=incident.id, origin="engine", status="approved", plan_sha256=PLAN_HASH,
                               approved_by="liveprobe-eval", approved_at=now, auto_approved=True)
        session.add(plan)
        session.flush()
        return incident.id, plan.id


def ready(client):
    deadline = monotonic() + 30
    while True:
        response = client.get("/api/readyz")
        if response.status_code == 200 or monotonic() >= deadline:
            return response
        sleep(.1)


def rehearse(db_url, scratch):
    # Generate credentials for the in-process dashboard request and isolate settings from the host.
    read_key, write_key = token_hex(32).encode(), token_hex(32).encode()
    read_path, write_path = scratch / "gateway-read", scratch / "gateway-write"
    for path, key in ((read_path, read_key), (write_path, write_key)):
        path.touch(mode=0o600)
        path.write_bytes(key)
    env = {
        "LIVEPROBE_DATABASE_URL": db_url, "LIVEPROBE_SAFE_MODE": "1", "LIVEPROBE_BACKGROUND": "1",
        "LIVEPROBE_CONFIG_FILE": str(scratch / "config.yaml"), "LIVEPROBE_HUBBLE_RELAY": "",
        "LIVEPROBE_LOCAL_READ_KEY_FILE": str(read_path), "LIVEPROBE_LOCAL_OPERATOR_KEY_FILE": str(write_path),
        "PGPASSFILE": os.devnull, "LOG_LEVEL": "WARNING",
    }
    with patch.dict(os.environ, env, clear=True):
        from fastapi.testclient import TestClient

        from app import db, local_operator, main, remediation_plans
        from app.config import get_app_config
        from app.incidents import Signal, ingest
        from app.models import RemediationPlan
        from test_p15_commands import MemoryKube
        from test_rr_b_diagnostics import Transport
        from test_typed_actions import ExecKube

        db.run_migrations(db_url)
        db.init_db(db_url)
        owner = token_hex(16)
        target = f"lp-rehearsal-{owner}"
        iid, pid = seed(get_app_config(), target, owner)
        db.engine().dispose()

        kube, commands, dependency = ExecKube(), MemoryKube(), Transport()
        provider = Mock()
        provider.complete.side_effect = RuntimeError("offline rehearsal")
        with ExitStack() as mocks:
            # Keep the real bootstrap, DB recovery and workers. Replace external transports and observers.
            mocks.enter_context(patch("app.k8s.Kube", return_value=kube))
            mocks.enter_context(patch.object(kube, "executor", return_value=kube, create=True))
            mocks.enter_context(patch("app.operator_kube.OperatorKube.from_token_file", return_value=commands))
            mocks.enter_context(patch("app.dependency_exec.KubeExec.from_token_file", return_value=dependency))
            mocks.enter_context(patch("app.secret_writer.SecretWriter.from_token_file", side_effect=OSError))
            mocks.enter_context(patch("app.change_api.ReleaseKube", side_effect=OSError))
            mocks.enter_context(patch("app.llm.make_provider", return_value=provider))
            mocks.enter_context(patch("app.engine.collect", side_effect=RuntimeError("offline rehearsal")))
            mocks.enter_context(patch("app.rag_model.IsolatedEmbedder"))
            mocks.enter_context(patch("app.rag.index_runbooks", side_effect=RuntimeError("offline rehearsal")))
            mocks.enter_context(patch("app.watcher.Watchers"))
            mocks.enter_context(patch("app.app_errors.AppErrorWatcher"))
            runs = mocks.enter_context(patch.object(remediation_plans.PlanService, "run", autospec=True,
                                                    side_effect=remediation_plans.PlanService.run))

            host = "liveprobe.localhost"
            nonce = local_operator.new_token(write_key)
            path = f"/api/plans/{pid}/approve"
            headers = {local_operator.HEADER: local_operator.proof(write_key, "POST", path, host, nonce),
                       local_operator.CSRF: nonce, "Origin": f"http://{host}", "X-LiveProbe-Client": "dashboard",
                       "X-LiveProbe-Local-Read": read_key.decode()}
            with TestClient(main.app, base_url=f"http://{host}", cookies={local_operator.COOKIE: nonce}) as client:
                readiness = ready(client)
                approval = client.post(path, json={"plan_sha256": PLAN_HASH}, headers=headers)
                worker = main.STATE["plan_worker"]
                worker_started = worker is not None and worker._thread is not None
                if worker_started:
                    worker.stop()
                    worker._thread.join()
                # The API worker and a scoped evaluation driver must each remain inert.
                plans = main.STATE["plans"]
                api_tick = plans.tick() if plans is not None else None
                eval_tick = plans.tick({iid}, f"eval:{owner}:rehearsal") if plans is not None else None
                with db.session() as session:
                    incident, outcome = ingest(session, get_app_config(),
                                               Signal("dev", "Service", target, "NoEndpoints", "rehearsal", {}),
                                               kube=kube)
                    plan_status = session.get(RemediationPlan, pid).status
                    refused = outcome == "suppressed" and incident is None
                    session.rollback()

        db.engine().dispose()
        report = {
            "readyz": {"status_code": readiness.status_code, "status": readiness.json()["status"],
                       "background": readiness.json()["background"]},
            "approve": {"status_code": approval.status_code, "detail": approval.json().get("detail")},
            "quarantined_target_intake": {"outcome": outcome, "refused": refused},
            "plan_status": plan_status, "plan_worker_started": worker_started,
            "plan_executions": runs.call_count, "dependency_executor_calls": len(dependency.calls),
            "kubernetes_mutating_requests": len(kube.writes) + len(kube.patches) + len(commands.calls),
        }
        report["passed"] = (readiness.status_code == 200 and report["readyz"]["background"]
                            and approval.status_code == 503 and report["approve"]["detail"] == "safe_mode"
                            and refused and plan_status == "approved" and not worker_started
                            and api_tick == eval_tick == runs.call_count == len(dependency.calls) == 0
                            and report["kubernetes_mutating_requests"] == 0)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-url", required=True, help="PostgreSQL URL of an isolated lp_rehearsal_ database")
    args = parser.parse_args()
    try:
        url = isolated_url(args.db_url)
    except (ArgumentError, ValueError):
        parser.error("--db-url must name an lp_rehearsal_ PostgreSQL database without a database override")

    sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
    try:
        with TemporaryDirectory(prefix="lp-safe-mode-") as scratch:
            report = rehearse(url, Path(scratch))
    except Exception as exc:
        # Database driver errors can include connection settings. Emit only the exception type.
        report = {"passed": False, "error": type(exc).__name__}
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
