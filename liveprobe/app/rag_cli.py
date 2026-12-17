"""Offline RAG ingest/query CLI; run from the baked image (no external network).

Examples:
  python -m app.rag_cli ingest              # runbooks + licensed excerpts + sanitized closed incidents
  python -m app.rag_cli ingest --runbooks-only
  python -m app.rag_cli query "OOMKilled memory limit" --kind runbook
  python -m app.rag_cli check-general         # compare deployed general documents against the active index
  python -m app.rag_cli status-analyses        # read-only counts of past-analysis memory
  python -m app.rag_cli audit-analyses         # read-only IDs of active chunks failing the content screen
  python -m app.rag_cli backfill-analyses --batch 100
  python -m app.rag_cli export-analyses --n 20 # print sample past-analysis texts (for a secret scan)

The application startup also ingests runbooks and the curated corpus, then polls closed incidents.
This CLI is useful for explicit retries or for an isolated database smoke. DB migrations run on startup,
not automatically here: run `alembic upgrade head` / `app.db.run_migrations(url)` first.
"""
from __future__ import annotations

import argparse
import json

from . import db
from .config import get_settings
from .rag import FastEmbedder, search
from pathlib import Path

from .rag_ingest import (closed_incident_documents, index_documents, load_public_documents, load_reference_guides,
                         load_runbook_documents)

REFERENCE_DIR = Path(__file__).resolve().parent.parent / "reference"


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest")
    ingest.add_argument("--runbooks-only", action="store_true")
    guide = sub.add_parser("ingest-guide", help="index docs/reference judgement guides approved by the leak gate")
    guide.add_argument("--dir", default=str(REFERENCE_DIR))
    query = sub.add_parser("query")
    query.add_argument("query")
    query.add_argument("--kind", choices=("runbook", "public_doc", "past_incident", "reference_guide"), action="append")
    query.add_argument("--k", type=int, default=3)
    sub.add_parser("check-general", help="compare approved deployed general documents with the active index")
    sub.add_parser("status-analyses", help="read-only counts of past-analysis memory documents")
    sub.add_parser("audit-analyses", help="report active analysis chunks that fail screening (read-only)")
    backfill = sub.add_parser("backfill-analyses", help="index missing past-analysis documents now")
    backfill.add_argument("--batch", type=int, default=100)
    export = sub.add_parser("export-analyses", help="print sample past-analysis texts (read-only)")
    export.add_argument("--n", type=int, default=20)
    args = p.parse_args()
    settings = get_settings()
    db.init_db(settings.sqlalchemy_url())
    if args.command == "check-general":
        from .eval_corpus import check_general_corpus

        runbooks = load_runbook_documents(settings.runbooks_dir)
        if not runbooks:
            p.error("no deployed runbooks found")
        approved = json.loads((REFERENCE_DIR / "APPROVED.json").read_text())["guides"]
        guides = load_reference_guides(REFERENCE_DIR, approved)
        if {doc.key for doc in guides} != approved.keys():
            p.error("a guide in APPROVED.json is missing from the deployment")
        documents = sorted([*runbooks, *load_public_documents(), *guides], key=lambda doc: doc.key)
        if len({doc.key for doc in documents}) != len(documents):
            p.error("duplicate keys in deployed general documents")
        expected = [{"doc_key": doc.key, "source": doc.source, "content_hash": doc.version_hash} for doc in documents]
        with db.session() as s:
            result = check_general_corpus(s, expected)
        print(json.dumps(result, indent=2))
        if not result["matches"]:
            raise SystemExit(1)
        return
    if args.command in ("status-analyses", "audit-analyses", "export-analyses"):
        from .models import RagChunk, RagDocument
        from .resolution_memory import PAST_ANALYSIS, analysis_status, audit_analysis_chunks
        from sqlalchemy import select
        with db.session() as s:
            if args.command == "status-analyses":
                print(json.dumps(analysis_status(s), ensure_ascii=False, indent=2))
                return
            if args.command == "audit-analyses":
                print(json.dumps(audit_analysis_chunks(s), indent=2))
                return
            keys = list(s.scalars(select(RagDocument.doc_key).where(RagDocument.source == PAST_ANALYSIS)
                                  .order_by(RagDocument.incident_id).limit(max(1, args.n))))
            for key in keys:
                chunks = s.scalars(select(RagChunk.content).where(RagChunk.doc == key, RagChunk.retired_at.is_(None))
                                   .order_by(RagChunk.chunk_ix))
                print("\n".join(chunks))
        return
    emb = FastEmbedder(settings.embedding_model, settings.embedding_cache_dir)
    if args.command == "backfill-analyses":
        from .resolution_memory import analysis_documents
        added = skipped = 0
        with db.session() as s:
            for doc in analysis_documents(s, limit=max(1, args.batch)):
                try:
                    with s.begin_nested():
                        added += index_documents(s, emb, [doc]).documents
                except Exception as e:  # noqa: BLE001
                    skipped += 1
                    print(json.dumps({"skipped": doc.key, "error": type(e).__name__}))
        print(json.dumps({"indexed": added, "skipped": skipped}))
        return
    if args.command == "ingest":
        docs = load_runbook_documents(settings.runbooks_dir)
        if not args.runbooks_only:
            docs += load_public_documents()
        with db.session() as s:
            if not args.runbooks_only:
                from .eval_resolution import verified_documents

                docs += [*closed_incident_documents(s), *verified_documents(s)]
            result = index_documents(s, emb, docs)
        print(json.dumps(result.__dict__, sort_keys=True))
    elif args.command == "ingest-guide":
        approved = json.loads((Path(args.dir) / "APPROVED.json").read_text())["guides"]
        docs = load_reference_guides(args.dir, approved)
        with db.session() as s:
            result = index_documents(s, emb, docs)
        print(json.dumps({**result.__dict__, "guides": {d.key: d.version_hash for d in docs}}, sort_keys=True))
    else:
        with db.session() as s:
            hits = search(s, emb, args.query, k=args.k, kinds=args.kind)
        print(json.dumps([{"doc": h.doc, "source": h.source, "source_uri": h.source_uri,
                           "license": h.license, "locator": h.locator, "score": h.score,
                           "hybrid_score": h.hybrid_score} for h in hits], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
