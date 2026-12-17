"""Read-only evaluation receipts and usage from the Application database."""

import json

from ..eval_contract import withhold_code_receipt


def _attempts(events, roles):
    saved = {row.get("call_id"): row for row in roles}
    calls, progress, recorded = {}, {}, {}
    for event in events:
        row = event.document
        call_id = row.get("call_id")
        attempt_id = row.get("attempt_id")
        if event.kind == "role_started":
            calls[call_id] = row.get("model")
        elif event.kind == "role_progress" and attempt_id:
            progress.setdefault(call_id, {})[attempt_id] = row.get("phase")
        elif event.kind in ("role_attempt", "model_attempt", "role_usage", "model_attempt_usage"):
            key = (call_id, attempt_id)
            previous = recorded.get(key, {})
            recorded[key] = {**previous, **{k: row[k] for k in
                             ("call_id", "attempt_id", "model", "usage", "core_incident_id") if k in row}}
    for call_id, model in calls.items():
        role = saved.get(call_id, {})
        attempts = progress.get(call_id, {})
        if attempts:
            succeeded = [identifier for identifier, phase in attempts.items() if phase == "succeeded"]
            for identifier in attempts:
                recorded.setdefault((call_id, identifier), {
                    "call_id": call_id, "attempt_id": identifier, "model": model,
                    "usage": role.get("usage") if succeeded and identifier == succeeded[-1] else None})
        elif not any(key[0] == call_id for key in recorded):
            recorded[call_id, None] = {"call_id": call_id, "model": model, "usage": role.get("usage")}
    return list(recorded.values())


def read_incident(incident_id, *, store=None):
    from sqlalchemy import select
    from app.application.settings import ApplicationSettings
    from app.application.storage import Event, Incident, Job, Store

    include_stages = store is not None
    store = store or Store(ApplicationSettings.from_env())
    if store.factory is None:
        raise RuntimeError("linked Application store unavailable")
    with store.read() as session:
        inc = session.get(Incident, incident_id)
        if inc is None:
            return {"incident_id": incident_id, "found": False, "jobs": [], "attempts": []}
        data = inc.document.get("data", {})
        jobs = list(session.scalars(select(Job).where(Job.incident_id == inc.id).order_by(Job.created_at, Job.id)))
        events = list(session.scalars(select(Event).where(Event.incident_id == inc.id).order_by(Event.id)))
        rows = []
        stages = (data.get("release") or {}).get("stage_results", {})
        stages = [*stages.values(), *((data.get("release") or {}).get("deploy_history") or [])]
        reconciled = {job.payload.get("original_job_id"): (job.receipt or {}).get("accepted_at")
                      for job in jobs if job.kind == "reconcile" and job.status == "completed"}
        for job in jobs:
            receipt = job.receipt or {}
            row = {"id": job.id, "kind": job.kind, "status": job.status, "started_at": job.created_at,
                   "completed_at": receipt.get("accepted_at"), "stage": job.payload.get("stage"), "writes": []}
            if job.kind == "verify" and job.status == "reconciliation_required":
                row["write_outcome"] = "unknown"
            if job.kind == "deploy":
                if job.status == "reconciled":
                    row["completed_at"] = row["completed_at"] or reconciled.get(job.id)
                stage = next((r for r in reversed(stages) if r.get("deploy_job_id") == job.id), {})
                effect = receipt.get("write_outcome") or stage.get("write_outcome")
                if job.status == "reconciliation_required" or job.status == "completed" and not effect:
                    effect = "unknown"
                row["write_outcome"] = effect
                if effect == "written":
                    targets = receipt.get("targets") or stage.get("targets") or []
                    artifact = job.payload.get("artifact") or {}
                    diff_hash = artifact.get("diff_sha256")
                    patch = next((j.payload.get("patch") or {} for j in jobs if j.kind == "test_build"
                                  and (j.payload.get("patch") or {}).get("diff_sha256") == diff_hash), {})
                    pinned = {t["service"]: t for t in job.payload.get("targets", [])}
                    for index, target in enumerate(targets):
                        if target.get("write_outcome") == "not_written":
                            continue
                        if target.get("write_outcome") == "unknown":
                            row["write_outcome"] = "unknown"
                            continue
                        original = pinned.get(target.get("service"), {})
                        image = target.get("image") or ""
                        row["writes"].append(withhold_code_receipt({
                            "id": f"application:{job.id}:{index}", "kind": "code", "at": row["completed_at"],
                            "resource": {"kind": "Deployment", "namespace": target.get("environment"),
                                         "name": target.get("service"), "uid": target.get("uid")},
                            "container": target.get("container") or original.get("container"), "diff": patch.get("diff"),
                            "image": image, "image_digest": image.partition("@")[2], "patch_sha256": diff_hash,
                            "source_digest": artifact.get("source_tree_sha256"), "job_id": job.id,
                        }))
            rows.append(row)
        attempts = _attempts(events, (data.get("analysis") or {}).get("roles", []))
        result = {"incident_id": incident_id, "found": True, "jobs": rows, "attempts": attempts}
        if include_stages:
            result.update(state=inc.state, data={key: data[key] for key in
                          ('source_snapshot', 'test_build', 'release') if key in data})
        return result


if __name__ == "__main__":
    import sys

    from ..redact import redact_obj

    print(json.dumps(redact_obj(read_incident(sys.argv[1])), default=str))
