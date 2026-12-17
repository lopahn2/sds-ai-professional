"""Durable evaluation retrieval accounting and the harness validator."""

from __future__ import annotations

from sqlalchemy import select

from . import db
from .models import AuditLog, Incident, Setting

PATHS = ("general_documents", "signature_search", "precedent_reuse", "inherited_precedent")
EVENT = "evaluation_retrieval"
PAST_ANALYSIS_CHANGED = "rag_past_analysis_disabled_or_changed"


class PastAnalysisUnavailable(RuntimeError):
    """The run's frozen retrieval policy can no longer be used."""


def past_analysis_blocked(s, iid):
    from .eval_corpus import mark_run, run_key
    from .resolution_memory import SETTING_PAST_ANALYSIS

    inc = s.get(Incident, iid)
    if inc is None or not inc.evaluation_run_id:
        return False
    row = s.get(Setting, run_key(inc.evaluation_run_id), populate_existing=True)
    if row is not None and row.value.get("invalid_reason") == PAST_ANALYSIS_CHANGED:
        return True
    switch = s.get(Setting, SETTING_PAST_ANALYSIS, populate_existing=True)
    if switch is None:
        return False
    disabled = isinstance(switch.value, dict) and switch.value.get("enabled") is False
    if not disabled and switch.updated_at < inc.created_at:
        return False
    mark_run(s, inc.evaluation_run_id, "invalid", reason=PAST_ANALYSIS_CHANGED)
    return True


def _record(iid, point, state, **detail):
    with db.session() as s:
        db.audit(s, "evaluation", EVENT, iid, point=point, state=state, **detail)


def retrieve(iid, mode, point, operation, default):
    if mode is None:
        return operation()
    _record(iid, point, "reached")
    if mode == "off":
        return default
    _record(iid, point, "attempt")
    try:
        result = operation()
    except PastAnalysisUnavailable:
        _record(iid, point, "failure", error=PAST_ANALYSIS_CHANGED)
        raise
    except Exception as exc:
        _record(iid, point, "failure", error=type(exc).__name__)
        return default
    matches = result if isinstance(result, list) else [result] if result else []
    docs = sorted({hit["doc"] for hit in matches if hit.get("doc")})
    _record(iid, point, "success", doc_ids=docs)
    return result


def citation_docs(hits, cited):
    point_docs = {}
    for hit in hits:
        if hit["ref"] in cited:
            for point in hit.get("evaluation_retrieval_points", ()):
                point_docs.setdefault(point, set()).add(hit["doc"])
    return {point: sorted(docs) for point, docs in point_docs.items()}


def accounting(s, iid: int) -> dict:
    points = {point: {"reached": False, "reached_count": 0, "attempts": 0, "successes": 0,
                      "failures": 0, "retrieved_doc_ids": [], "cited_doc_ids": []} for point in PATHS}
    rows = s.scalars(select(AuditLog).where(AuditLog.incident_id == iid,
                                           AuditLog.event.in_((EVENT, "agent_run"))))
    for row in rows:
        detail = row.detail or {}
        if row.event == "agent_run":
            for point, docs in detail.get("evaluation_rag_citations", {}).items():
                points[point]["cited_doc_ids"].extend(docs)
            continue
        entry = points[detail["point"]]
        state = detail["state"]
        if state == "reached":
            entry["reached"] = True
            entry["reached_count"] += 1
        elif state == "attempt":
            entry["attempts"] += 1
        elif state == "success":
            entry["successes"] += 1
            entry["retrieved_doc_ids"].extend(detail["doc_ids"])
        else:
            entry["failures"] += 1
    for entry in points.values():
        for key in ("retrieved_doc_ids", "cited_doc_ids"):
            entry[key] = sorted(set(entry[key]))
    return points


def validate_retrieval(mode: str, paths: dict, *, corpus_matches_frozen_manifest: bool = False) -> dict:
    """Validate a completed run. A reached lookup with no candidates can succeed."""
    errors = []
    if mode == "on" and not corpus_matches_frozen_manifest:
        errors.append("corpus_manifest_mismatch")
    if mode not in ("off", "on"):
        errors.append("invalid_rag_mode")
    for point in PATHS:
        entry = paths.get(point)
        if not entry:
            errors.append(f"{point}:missing_accounting")
            continue
        attempts, successes, failures = (entry[key] for key in ("attempts", "successes", "failures"))
        if mode == "off" and any((attempts, successes, failures, entry["cited_doc_ids"])):
            errors.append(f"{point}:retrieval_with_rag_off")
        if mode == "on":
            reached_count = entry.get("reached_count", int(entry["reached"]))
            if entry["reached"] != bool(reached_count) or attempts != reached_count:
                errors.append(f"{point}:attempt_count_mismatch")
            if failures or successes != attempts:
                errors.append(f"{point}:retrieval_failed")
    return {"valid": not errors, "errors": errors}
