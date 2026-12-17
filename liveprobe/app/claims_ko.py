"""독립 검증 card: what the verifier checked, one row per cause claim (2026-11-28).

Render the stored citation checks and independent verdicts. Legacy records have only the surviving candidates.
"""
from __future__ import annotations

VERDICT = {"supported": "supported", "contradicted": "refuted", "refuted": "refuted", "insufficient": "unconfirmed",
           "unconfirmed": "unconfirmed"}
VERDICT_KO = {"supported": "지지", "refuted": "반박", "unconfirmed": "미확인"}


def _clip(text, limit: int) -> str | None:
    t = " ".join(str(text or "").split())
    if not t:
        return None
    return t if len(t) <= limit else t[: limit - 1] + "…"



def call_claims(store, output, report, *, call=None, round_number=1, rejected=None, reviewed_candidates=None):
    """Project one citation check before a retry or candidate filter can discard it."""
    from .agent_groups import _norm
    from .redact import redact

    checked = []
    quotes_by_cause = {}
    for quote in output.get("evidence") or []:
        ref, text = quote.get("ref"), quote.get("quote") or ""
        key = store.key(ref or "")
        normalized = _norm(text)
        verdict = {"ref": key or ref, "quote": redact(text)[:160],
                   "verified": bool(key and len(normalized) >= 4 and normalized in _norm(store.text(key))),
                   "unknown_ref": key is None}
        cause = _norm(quote.get("supports") or "")
        checked.append((cause, verdict))
        quotes_by_cause.setdefault(cause, []).append(verdict)

    context = {"round": round_number, "call_id": getattr(call, "call_id", None),
               "agent_run_id": getattr(call, "agent_run_id", None)}
    own = output.get("root_cause_candidates") or []
    reviewed = reviewed_candidates or []
    linked = {_norm(candidate.get("cause") or "") for candidate in [*own, *reviewed]}
    unlinked = [{**context, "index": index, "candidate_source": "unlinked",
                 "cause_ko": "후보에 연결되지 않은 인용", "verdict": "unconfirmed", "accepted": False,
                 "reasons": [rejected] if rejected else [], "quotes": [quote]}
                for index, (cause, quote) in enumerate(checked) if cause not in linked]
    return [
        *_call_rows(store, output, report, reviewed, quotes_by_cause, context, rejected, reviewed=True),
        *_call_rows(store, output, report, own, quotes_by_cause, context, rejected, reviewed=False),
        *unlinked,
    ]


def _call_rows(store, output, report, candidates, quotes_by_cause, context, rejected, *, reviewed):
    from .agent_groups import _norm
    from .redact import redact
    rows = []
    verdicts = {}
    if reviewed:
        for verdict in output.get("candidate_verdicts") or []:
            verdicts.setdefault(verdict.get("index"), []).append(verdict)
    for index, candidate in enumerate(candidates):
        cause = candidate.get("cause")
        refs = candidate.get("evidence_refs") or []
        quotes = quotes_by_cause.get(_norm(cause or ""), [])
        reasons = [rejected] if rejected else []
        if not reviewed and index in report.ungrounded:
            reasons.append("주장에 연결된 원문 근거가 부족합니다.")
        reviews = verdicts.get(index, [])
        review = reviews[0] if len(reviews) == 1 else {}
        if review.get("reason"):
            reasons.append(redact(review["reason"]))
        unknown = [r for r in refs if store.key(r) is None]
        rows.append({**context, "index": index, "cause": cause,
                     "candidate_source": "reviewed" if reviewed else "own",
                     "cause_ko": candidate.get("cause_ko"), "confidence": candidate.get("confidence"),
                     "verdict": VERDICT.get(review.get("verdict"), "unconfirmed"),
                     "accepted": False, "reasons": reasons, "quotes": quotes,
                     "evidence_refs": refs, "unknown_refs": unknown})
    return rows


def reviewed_claims(store, primary, verifier, acceptance, *, initial=None, can_accept=True):
    """Combine independent verdicts by their original candidate indexes."""
    if initial is None:
        initial = call_claims(store, primary, acceptance["primary_report"])
    verdicts = {}
    duplicates = set()
    for verdict in verifier.get("candidate_verdicts") or []:
        index = verdict.get("index")
        if index in verdicts:
            duplicates.add(index)
        verdicts[index] = verdict
    reviewed = []
    for claim in initial:
        if claim.get("candidate_source") == "unlinked":
            reviewed.append(claim)
            continue
        index = claim["index"]
        verdict = verdicts.get(index, {}) if index not in duplicates else {}
        reasons = [*claim.get("reasons", []), *acceptance["reasons"]]
        if verdict.get("reason"):
            reasons.insert(0, verdict["reason"])
        accepted = bool(can_accept and acceptance["accepted"] and index in acceptance["candidate_indexes"])
        reviewed.append({**claim, "verdict": VERDICT.get(verdict.get("verdict"), "unconfirmed"),
                         "accepted": accepted, "reasons": list(dict.fromkeys(reasons))})
    return reviewed


def _recorded_table(checks, verification, sources):
    from .readings_ko import is_korean
    rows, forged, unknown = [], [], set()
    for claim in checks:
        verdict = VERDICT.get(claim.get("verdict"), "unconfirmed")
        reasons = [_clip(r, 240) for r in claim.get("reasons") or [] if r]
        quotes, failed_quotes = [], []
        for quote in claim.get("quotes") or []:
            ref = quote.get("ref") or ""
            text = _clip(quote.get("quote"), 240)
            if quote.get("verified") is True:
                quotes.append({"ref": ref, "ref_ko": sources.get(ref), "quote": text})
            else:
                failed = {"ref": ref, "quote": text, "why": "수집되지 않은 근거" if quote.get("unknown_ref")
                          else "인용한 원문을 찾지 못했습니다."}
                forged.append(failed)
                failed_quotes.append(failed)
        unknown.update(claim.get("unknown_refs") or [])
        unknown.update(q["ref"] for q in claim.get("quotes") or [] if q.get("ref") and q.get("unknown_ref"))
        rows.append({"index": claim.get("index"), "call_id": claim.get("call_id"), "agent_run_id": claim.get("agent_run_id"),
                     "round": claim.get("round"), "candidate_source": claim.get("candidate_source"),
                     "cause_ko": _clip(claim.get("cause_ko"), 400),
                     "cause_raw": _clip(claim.get("cause"), 400), "confidence": claim.get("confidence"),
                     "verdict": verdict, "verdict_ko": VERDICT_KO[verdict],
                     "reason_raw": _clip(" · ".join(reasons), 400),
                     "reason_ko": _clip(" · ".join(r for r in reasons if is_korean(r)), 400),
                     "evidence_refs": claim.get("evidence_refs") or [], "quotes": quotes,
                     **({"failed_quotes": failed_quotes} if failed_quotes else {}),
                     "accepted": claim.get("accepted") is True})
    citations = verification.get("citations") or {}
    for quote in citations.get("forged_quotes") or []:
        entry = {"ref": quote.get("ref") or "", "quote": _clip(quote.get("quote"), 240), "why": _clip(quote.get("why"), 160)}
        if not any(row["ref"] == entry["ref"] and row["quote"] == entry["quote"] for row in forged):
            forged.append(entry)
    unknown.update(citations.get("unknown_refs") or [])
    return {"verdict": VERDICT.get(verification.get("verdict")), "rows": rows, "forged": forged,
            "unknown_refs": sorted(unknown), "verified_quote_count": sum(len(r["quotes"]) for r in rows)}

def claim_table(handoff: dict | None, sources: dict[str, str] | None = None) -> dict | None:
    from .readings_ko import is_korean
    h = handoff if isinstance(handoff, dict) else {}
    v = h.get("verification") if isinstance(h.get("verification"), dict) else {}
    checks = h.get("claim_checks", v.get("claims"))
    if isinstance(checks, list):
        return _recorded_table([row for row in checks if isinstance(row, dict)], v, sources or {})
    cands = [c for c in h.get("root_cause_candidates") or [] if isinstance(c, dict)]
    if not cands and not v:
        return None
    sources = sources or {}
    citations = v.get("citations") if isinstance(v.get("citations"), dict) else {}
    verdicts = [x for x in v.get("candidate_verdicts") or [] if isinstance(x, dict)]
    by_index = {x["index"]: x for x in verdicts if type(x.get("index")) is int}
    rows = []
    for i, c in enumerate(cands):
        review = by_index.get(c.get("index"), {})
        verdict = VERDICT.get(str(c.get("verifier") or review.get("verdict") or ""), "unconfirmed")
        reason = review.get("reason")
        quotes = [{"ref": q.get("ref"), "ref_ko": sources.get(str(q.get("ref"))), "quote": _clip(q.get("quote"), 240)}
                  for q in c.get("verified_quotes") or [] if isinstance(q, dict) and q.get("quote")][:6]
        cause_ko = c.get("cause_ko") if is_korean(str(c.get("cause_ko") or "")) else None
        rows.append({"index": i, "cause_ko": _clip(cause_ko, 400), "cause_raw": _clip(c.get("cause"), 400),
                     "confidence": c.get("confidence"), "verdict": verdict, "verdict_ko": VERDICT_KO[verdict],
                     "reason_raw": _clip(reason, 400), "reason_ko": _clip(reason, 400) if is_korean(str(reason or "")) else None,
                     "evidence_refs": [r for r in c.get("evidence_refs") or [] if isinstance(r, str)][:8],
                     "quotes": quotes, "accepted": verdict == "supported" and bool(quotes)})
    forged = [{"ref": f.get("ref"), "quote": _clip(f.get("quote"), 200), "why": _clip(f.get("why"), 160)}
              for f in citations.get("forged_quotes") or [] if isinstance(f, dict)][:10]
    return {"verdict": VERDICT.get(str(v.get("verdict") or ""), None), "rows": rows, "forged": forged,
            "unknown_refs": [r for r in citations.get("unknown_refs") or [] if isinstance(r, str)][:10],
            "verified_quote_count": citations.get("verified_quotes") if isinstance(citations.get("verified_quotes"), int) else None}
