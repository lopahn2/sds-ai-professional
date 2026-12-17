"""Series boundaries for evaluation indexing and retrieval."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import and_, cast, func, or_, select, String, text, update
from sqlalchemy.orm import defer

from .eval_contract import SHA256, digest
from .models import EvaluationResolution, Incident, RagChunk, RagDocument, Setting

KEY = "evaluation-corpus-epoch"
LOCK = 478112397
RUN_PREFIX = "evaluation-run:"
KINDS = ("runbook", "public_doc", "reference_guide", "eval_memory")
RETIRED = "evaluation_retired_at"


def lock_corpus(s, *, write=False):
    if s.get_bind().dialect.name == "postgresql":
        lock = "pg_advisory_xact_lock" if write else "pg_advisory_xact_lock_shared"
        s.execute(text(f"SELECT {lock}(:key)"), {"key": LOCK})


def epoch_state(s) -> dict:
    row = s.get(Setting, KEY, populate_existing=True)
    return row.value if row else {}


def run_key(run_id: str) -> str:
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", run_id):
        raise ValueError("invalid evaluation run ID")
    return RUN_PREFIX + run_id


def mark_run(s, run_id: str, flag: str, *, reason=None) -> dict:
    if flag not in ("invalid", "rehearsal"):
        raise ValueError("flag must be invalid or rehearsal")
    lock_corpus(s, write=True)
    key = run_key(run_id)
    row = s.get(Setting, key, populate_existing=True)
    value = {**(row.value if row else {}), flag: True}
    if reason is not None:
        value["invalid_reason"] = reason
    if row is None:
        s.add(Setting(key=key, value=value))
    else:
        row.value = value
    invalid_documents = (select(RagDocument.id).join(Incident, Incident.id == RagDocument.incident_id)
                         .where(RagDocument.kind == "eval_memory", Incident.evaluation_run_id == run_id))
    s.execute(update(RagChunk).where(RagChunk.document_id.in_(invalid_documents), RagChunk.retired_at.is_(None))
              .values(retired_at=datetime.now(timezone.utc)))
    return {"run_id": run_id, **value}


def evaluation_incident():
    return or_(Incident.evaluation_run_id.is_not(None), Incident.fingerprint.like("eval/%"))


def unflagged_incident():
    return ~select(Setting.key).where(
        Setting.key == RUN_PREFIX + cast(Incident.evaluation_run_id, String),
        or_(Setting.value["invalid"].as_boolean().is_(True), Setting.value["rehearsal"].as_boolean().is_(True)),
    ).correlate(Incident).exists()


def eligible_incident(epoch: dict):
    scope = [evaluation_incident(), unflagged_incident()]
    if epoch:
        scope.append(Incident.created_at >= datetime.fromisoformat(epoch["started_at"]))
    return and_(*scope)


def eligible_document(s, d, epoch: dict) -> bool:
    if d.source == "observed-resolution":
        if d.kind == "eval_memory":
            return False
        return not s.scalar(select(Incident.id).where(Incident.id == d.incident_id, evaluation_incident()))
    if d.kind != "eval_memory":
        return True
    if d.source == "verified-resolution" and (epoch or d.meta.get("resolution_record_id") is not None):
        record = s.get(EvaluationResolution, d.meta.get("resolution_record_id")) if d.meta.get("resolution_record_id") else None
        if (record is None or record.incident_id != d.incident_id or record.verified_at is None
                or record.verified_at.isoformat() != d.meta.get("available_at")
                or d.key != f"evaluation-resolution-{record.id}.md"):
            return False
    return s.scalar(select(Incident.id).where(Incident.id == d.incident_id, eligible_incident(epoch))) is not None


def _document_scope(epoch: dict):
    eligible = [RagDocument.incident_id == Incident.id, eligible_incident(epoch)]
    memory = [RagDocument.kind == "eval_memory", ~RagDocument.meta.has_key(RETIRED),  # noqa: W601
              RagDocument.source != "observed-resolution", select(Incident.id).where(*eligible).exists()]
    if epoch:
        valid_record = select(EvaluationResolution.id).where(
            EvaluationResolution.incident_id == RagDocument.incident_id,
            cast(EvaluationResolution.id, String) == RagDocument.meta["resolution_record_id"].as_string(),
            EvaluationResolution.verified_at.is_not(None),
        ).exists()
        memory.append(or_(RagDocument.source != "verified-resolution", valid_record))
    return or_(RagDocument.kind.in_(KINDS[:-1]), and_(*memory))


def _active_entries(s, epoch: dict, *, keys=None, include_general=False) -> list[dict]:
    query = (select(RagDocument, RagChunk.id, RagChunk.content_hash, RagChunk.content)
             .join(RagChunk, RagChunk.document_id == RagDocument.id)
             .where(_document_scope(epoch), RagChunk.retired_at.is_(None))
             .order_by(RagDocument.doc_key, RagChunk.chunk_ix, RagChunk.id))
    if keys is not None:
        keyed = RagDocument.doc_key.in_(keys)
        query = query.where(or_(keyed, RagDocument.kind.in_(KINDS[:-1])) if include_general else keyed)
    entries = {}
    for doc, chunk_id, chunk_hash, content in s.execute(query):
        entry = entries.setdefault(doc.doc_key, {
            "doc_key": doc.doc_key, "document_id": doc.id, "kind": doc.kind, "source": doc.source,
            "content_hash": doc.version_hash, "metadata_hash": digest(doc.meta), "chunks": [],
        })
        entry["chunks"].append({"id": chunk_id, "content_hash": chunk_hash,
                                "text_hash": hashlib.sha256(content.encode()).hexdigest()})
    return list(entries.values())


def start_epoch(s, epoch_id: str | None = None, *, since: str | None = None) -> dict:
    """Start (or return) the evaluation corpus epoch `epoch_id`.

    `since` (C4, 2026-12-15): an earlier, timezone-aware ISO instant used as the epoch's `started_at`, so that the
    memory of evaluation incidents created since then is in scope under the unchanged eligibility rules (valid,
    unflagged, not retired). Without it the epoch starts now, as before."""
    lock_corpus(s, write=True)
    row = s.get(Setting, KEY)
    epoch_id = epoch_id or uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", epoch_id):
        raise ValueError("invalid corpus epoch ID")
    now = datetime.now(timezone.utc)
    started = now
    if since is not None:
        try:
            started = datetime.fromisoformat(since)
        except (TypeError, ValueError):
            raise ValueError("invalid corpus epoch start time") from None
        if started.tzinfo is None or started.utcoffset() is None or started > now:
            raise ValueError("invalid corpus epoch start time")
        started = started.astimezone(timezone.utc)
    if row is not None and row.value["id"] == epoch_id:
        if since is not None and row.value.get("started_at") != started.isoformat():
            raise ValueError("corpus epoch exists with a different start time")
        return row.value
    value = {"id": epoch_id, "started_at": started.isoformat(), "manifest": None}
    if row is None:
        s.add(Setting(key=KEY, value=value))
    else:
        row.value = value
    return value


def _inheritance_snapshot(s, epoch: dict, frozen_at: datetime) -> list[dict]:
    precedent = Incident.handoff["precedent"]["doc"].as_string()
    rows = s.execute(select(Incident.id, Incident.namespace, Incident.workload, Incident.created_at, precedent).where(
        eligible_incident(epoch), Incident.created_at <= frozen_at,
    ).order_by(Incident.id.desc()))
    return [{"incident_id": iid, "namespace": ns, "workload": workload, "created_at": created.isoformat(), "doc_key": doc}
            for iid, ns, workload, created, doc in rows]


def freeze_corpus(s, expected=None, *, general=None) -> dict:
    lock_corpus(s, write=True)
    row = s.get(Setting, KEY)
    if row is None:
        raise ValueError("start a corpus epoch before freezing")
    epoch = row.value
    if not compare_corpus(s, epoch, expected, general=general)["matches"]:
        raise ValueError("the corpus does not match the expected counts and approved general documents")
    if epoch["manifest"] is not None:
        return epoch["manifest"]
    frozen_at = datetime.now(timezone.utc)
    manifest = {"epoch_id": epoch["id"], "started_at": epoch["started_at"], "frozen_at": frozen_at.isoformat(),
                "documents": _active_entries(s, epoch), "inheritance": _inheritance_snapshot(s, epoch, frozen_at)}
    row.value = {**epoch, "manifest": manifest}
    return manifest


def corpus_pin(epoch: dict) -> dict:
    manifest = epoch.get("manifest")
    return {"epoch_id": epoch.get("id"), "started_at": epoch.get("started_at"),
            "manifest_hash": digest(manifest) if manifest is not None else None}


def manifest_matches(s, epoch: dict) -> bool:
    manifest = epoch.get("manifest")
    if manifest is None:
        return False
    keys = [entry["doc_key"] for entry in manifest["documents"]]
    if _active_entries(s, epoch, keys=keys) != manifest["documents"]:
        return False
    # Flagging a frozen incident also invalidates inherited inputs, even if it had no indexed document.
    ids = {entry["incident_id"] for entry in manifest["inheritance"]}
    valid_ids = set(s.scalars(select(Incident.id).where(Incident.id.in_(ids), eligible_incident(epoch))))
    return ids == valid_ids


def retrieval_epoch(s, *, rag_on=False, pin=None) -> dict:
    lock_corpus(s)
    epoch = epoch_state(s)
    if rag_on and (pin != corpus_pin(epoch) or not manifest_matches(s, epoch)):
        raise ValueError("evaluation retrieval requires its matching frozen corpus")
    return epoch


def document_ids(s, epoch: dict, *, memory_only=False, validated=False):
    manifest = epoch.get("manifest")
    if manifest is not None:
        if validated:
            return [entry["document_id"] for entry in manifest["documents"]
                    if not memory_only or entry["kind"] == "eval_memory"]
        keys = [entry["doc_key"] for entry in manifest["documents"]]
        entries = _active_entries(s, epoch, keys=keys)
        matching = {entry["document_id"]: entry for entry in manifest["documents"]}
        return [entry["document_id"] for entry in entries if entry == matching.get(entry["document_id"])
                and (not memory_only or entry["kind"] == "eval_memory")]
    return select(RagDocument.id).where(_document_scope(epoch))


_GENERAL_FIELDS = ("doc_key", "source", "content_hash")


def _general_documents(entries) -> list[dict]:
    return [{field: entry[field] for field in _GENERAL_FIELDS} for entry in entries
            if entry["kind"] in KINDS[:-1]]


def _general_differences(approved, active) -> dict:
    def identities(entries):
        return {tuple(entry[field] for field in _GENERAL_FIELDS) for entry in entries}

    expected, actual = identities(approved), identities(active)
    return {"missing_general_documents": [dict(zip(_GENERAL_FIELDS, entry)) for entry in sorted(expected - actual)],
            "unexpected_general_documents": [dict(zip(_GENERAL_FIELDS, entry)) for entry in sorted(actual - expected)]}


def check_general_corpus(s, approved) -> dict:
    lock_corpus(s)
    active = _general_documents(_active_entries(s, {}, keys=[], include_general=True))
    differences = _general_differences(approved, active)
    return {"expected_general_documents": approved, "active_general_documents": active,
            **differences, "matches": not any(differences.values())}


def required_sources() -> set[str]:
    import yaml
    from .rag_ingest import CORPUS

    public_manifest = yaml.safe_load((CORPUS / "manifest.yaml").read_text(encoding="utf-8"))
    return {"past-analysis", "verified-resolution", "observed-resolution", "internal-runbook",
            "liveprobe-reference-guide", *(entry["source"] for entry in public_manifest["public"])}


def compare_corpus(s, epoch: dict, expected: dict, *, general=None) -> dict:
    if not epoch:
        raise ValueError("start a corpus epoch before checking counts")
    if not isinstance(expected, dict) or any(not isinstance(source, str) or not source or type(count) is not int
                                             or count < 0 for source, count in expected.items()):
        raise ValueError("expected counts must be a JSON object of source names to nonnegative integers")
    if not isinstance(general, list) or any(
            not isinstance(entry, dict) or any(not isinstance(entry.get(key), str) or not entry[key]
                                               for key in _GENERAL_FIELDS)
            or not re.fullmatch(SHA256, entry["content_hash"]) for entry in general):
        raise ValueError("approved general documents require doc_key, source and SHA-256 content_hash")
    if len({entry["doc_key"] for entry in general}) != len(general):
        raise ValueError("approved general document keys must be unique")
    from .resolution_memory import PAST_ANALYSIS, analysis_document
    from .rag_tuning import TERMINAL

    cutoff = epoch.get("manifest", {}).get("frozen_at") if epoch.get("manifest") else None
    criteria = [eligible_incident(epoch), Incident.status.in_(TERMINAL)]
    if cutoff:
        criteria.append(Incident.created_at <= datetime.fromisoformat(cutoff))
    incidents = list(s.scalars(select(Incident).where(*criteria)))
    eligible_ids = [inc.id for inc in incidents]
    verified = select(EvaluationResolution.id).where(
        EvaluationResolution.incident_id.in_(eligible_ids), EvaluationResolution.verified_at.is_not(None))
    if cutoff:
        before_freeze = datetime.fromisoformat(cutoff)
        verified = verified.where(EvaluationResolution.verified_at <= before_freeze,
                                  EvaluationResolution.recorded_at <= before_freeze)
    wanted_memory = {
        PAST_ANALYSIS: {doc.key for inc in incidents if (doc := analysis_document(s, inc, evaluation_epoch=True))},
        "verified-resolution": {f"evaluation-resolution-{record_id}.md" for record_id in s.scalars(verified)},
        "observed-resolution": set(),
    }
    derived = {source: len(keys) for source, keys in wanted_memory.items()}
    required = required_sources()
    manifest = epoch.get("manifest")
    entries = _active_entries(s, epoch, keys=[entry["doc_key"] for entry in manifest["documents"]]
                              if manifest is not None else None, include_general=True)

    differences = _general_differences(general, _general_documents(entries))
    actual = Counter(entry["source"] for entry in entries)
    missing = {source: sorted(keys - {entry["doc_key"] for entry in entries if entry["source"] == source})
               for source, keys in wanted_memory.items()}
    actual["observed-resolution"] = s.scalar(select(func.count()).select_from(RagDocument).where(
        RagDocument.source == "observed-resolution", RagDocument.incident_id.in_(eligible_ids), select(RagChunk.id).where(
            RagChunk.document_id == RagDocument.id, RagChunk.retired_at.is_(None)).exists()))
    counts = {source: actual[source] for source in sorted(required | expected.keys() | actual.keys())}
    missing_sources = sorted(required - expected.keys())
    unexpected_sources = sorted(actual.keys() - expected.keys())
    return {"epoch_id": epoch["id"], "expected": expected, "actual": counts,
            "missing_expected_sources": missing_sources, "unexpected_sources": unexpected_sources,
            **differences,
            "missing_memory_keys": {source: keys for source, keys in missing.items() if keys},
            "derived_memory_counts": derived,
            "matches": not (missing_sources or unexpected_sources or any(differences.values()) or any(missing.values()))
            and all(actual[source] == count for source, count in expected.items())
            and all(expected[source] == count for source, count in derived.items())
            and (manifest is None or manifest_matches(s, epoch))}


def retire_corpus(s, archive: Path, *, dry_run=False, kind="eval_memory") -> dict:
    if kind != "eval_memory":
        raise ValueError("only eval_memory may be retired")
    lock_corpus(s, write=not dry_run)
    epoch = epoch_state(s)
    if not epoch:
        raise ValueError("start a corpus epoch before retiring older memory")
    cutoff = datetime.fromisoformat(epoch["started_at"])
    docs = list(s.scalars(select(RagDocument).join(Incident, Incident.id == RagDocument.incident_id).where(
        RagDocument.kind == "eval_memory", Incident.created_at < cutoff, ~RagDocument.meta.has_key(RETIRED),  # noqa: W601
    ).order_by(RagDocument.doc_key)))
    receipt = {"epoch_id": epoch["id"], "dry_run": dry_run, "doc_keys": [doc.doc_key for doc in docs]}
    if dry_run or not docs:
        return receipt
    ids = [doc.id for doc in docs]
    chunks = list(s.scalars(select(RagChunk).options(defer(RagChunk.embedding), defer(RagChunk.tsv)).where(
        RagChunk.document_id.in_(ids)).order_by(RagChunk.document_id, RagChunk.chunk_ix, RagChunk.id)))
    now = datetime.now(timezone.utc)
    receipt["archive"] = str(archive / f"evaluation-corpus-{epoch['id']}-{uuid4().hex}.json")
    payload = {**receipt, "archived_at": now.isoformat(),
               "documents": [{key: getattr(doc, key) for key in (
                   "id", "doc_key", "kind", "source", "title", "source_uri", "license", "license_url",
                   "attribution", "version_hash", "retrieved_at", "incident_id", "meta", "ingested_at")} for doc in docs],
               "chunks": [{key: getattr(chunk, key) for key in (
                   "id", "document_id", "doc", "source", "chunk_ix", "content", "content_hash", "provenance",
                   "section", "locator", "char_start", "char_end", "line_start", "line_end", "retired_at")}
                   for chunk in chunks]}
    archive.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=archive, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(payload, stream, default=lambda value: value.isoformat(), ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
            os.link(temporary, receipt["archive"])
            fd = os.open(archive, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temporary.unlink()
    for doc in docs:
        doc.meta = {**doc.meta, RETIRED: now.isoformat()}
    s.execute(update(RagChunk).where(RagChunk.document_id.in_(ids), RagChunk.retired_at.is_(None))
              .values(retired_at=now))
    return receipt
