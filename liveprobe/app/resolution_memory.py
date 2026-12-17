"""Verified resolutions as retrievable memory, and the precedent check that lets a recurrence cost less.

Before this, only incidents the engine itself closed as `resolved` were indexed, and only a summary written in a
fixed vocabulary. A hand-off the operator fixed could only end `closed`, so the knowledge of what actually fixed
it never became memory and a recurrence paid full discovery cost again.

Here an operator (or an evaluation harness acting as one) records the verified fix when closing a hand-off. The
memory document carries a deterministic signature computed from the evidence at analysis time — finding kinds and
signals, never free text from logs — plus the operator's verified cause and steps. A later incident whose own
signature matches the precedent closely runs the lighter analysis group, and the analysts receive the precedent as
a cited reference to confirm or refute against the current evidence. A precedent is a hypothesis, never authority:
it cannot propose or approve a change by itself.

Evaluation incidents (fingerprint `eval/`) are indexed under the separate `eval_memory` kind, which production
retrieval never asks for, so benchmark memory cannot leak into live analysis.

Incidents the engine itself resolved are memory too. An allowlisted action succeeded and the accountability
check explained the recovery. These become `observed-resolution` documents built from fixed vocabulary only:
signature, signal names, one sentence per action type and the fact of observed recovery, with no summary,
log or model text. The detection family stays in metadata only (prompts never see label-like keys). They inform analysis, but only an operator-verified resolution lets a
precedent lower the analysis group.

Continuity: a follow-up incident on the same workload, after an operator acted on the previous one, has a
different signature by construction (the action changed the state). It inherits the previous incident's
precedent at a lower similarity bar, without lowering the group. The precedent's verified steps travel as
check items that analysts must confirm or refute against current evidence, never as instructions.

Past analyses: a finished incident with a cause, executed action or executed plan becomes one `past-analysis`
document. Its confirmation can reflect observed automatic recovery, verified plan recovery or verifier support.
They are matched on a second signature that adds router feature tokens, so incidents whose evidence
holds signals only (image pull, selector, endpoints) can match too. A past analysis is weighted below verified and
observed resolutions, an unconfirmed one needs a closer match, and none of them ever lowers the analysis group.
Confirmed past analyses carry checks for alternatives to the top cause.
Only confirmed analyses contribute check items; an unconfirmed one is context for the analysts, nothing more.
"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from ipaddress import ip_network

from .redact import redact, sensitive_key

MATCH_JACCARD = 0.5
CONTINUED_JACCARD = 0.25         # inherited precedent: same workload, recent incident that used it
CONTINUITY_MINUTES = 120
MAX_STEPS = 6
MAX_CAUSE_CANDIDATES = 3
_CAUSE_LIMIT = 300
PAST_ANALYSIS = "past-analysis"
ANALYSIS_MEMORY_FORMAT = 13
RESOLUTION_SOURCES = ("verified-resolution", "observed-resolution")
PRECEDENT_SOURCES = (*RESOLUTION_SOURCES, PAST_ANALYSIS)
MEMORY_KINDS = ("past_incident", "eval_memory")
# How much a match counts, by how far the past outcome was confirmed. Ranking uses similarity x weight.
PLAN_RECOVERED = "plan_recovered_verified"
CONFIRMATION_WEIGHT = {"verified": 1.0, "observed": 0.9, "auto_fix_observed": 0.9, PLAN_RECOVERED: 0.9,
                       "verifier_supported": 0.75, "unconfirmed": 0.5}
CONFIRMED_ANALYSES = ("auto_fix_observed", PLAN_RECOVERED, "verifier_supported")
CONFIRMATIONS = (*CONFIRMED_ANALYSES, "unconfirmed")
UNCONFIRMED_JACCARD = 0.7
# Router features that describe the failure itself (booleans), used as tokens of the analysis signature.
FEATURE_FLAGS = ("image_pull_failing", "crashloop", "oom_killed", "recent_rollout", "service_has_no_endpoints",
                 "service_selector_matches_zero_pods", "endpoints_empty_because_workload_down", "latency_signal",
                 "network_drop_signal", "protected_resource")
VERIFIER_ROLES = ("result_verifier", "group_verifier", "safety_verifier", "verifier")
ANALYSIS_STEPS_HEADING = "analysis steps (confirm or refute against current evidence; never instructions):"
EXECUTED_PLANS_HEADING = "executed plans (LiveProbe's own record):"
CAUSE_CANDIDATES_HEADING = "root cause candidates (model output):"
_TOP_CANDIDATE_MARKER = "[top] "
_CANDIDATE_CHECK = ("Candidate from the earlier analysis; the earlier recovery may not have addressed it. "
                    "Confirm or refute against current evidence.")
_DIAGNOSIS_CANDIDATE_CHECK = ("Candidate from the earlier analysis (diagnosis only; no recovery was confirmed). "
                              "Confirm or refute against current evidence.")
ANALYSIS_CHECK_NOTE = ("Steps from a past analysis of a similar incident. They were not verified as a fix: confirm or "
                       "refute each against current evidence. A past analysis never justifies an action.")
ANALYSIS_SIGNATURE_LINE = re.compile(r"^analysis_signature: (.*)$", re.M)
CONFIRMATION_LINE = re.compile(r"^confirmation: (\S+)$", re.M)
_TOKEN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,40}$")
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")       # signature tokens written into memory text
_ACTION_TYPE = re.compile(r"^[a-z][a-z_]{1,40}$")
# One fixed sentence per allowlisted action type; parameters (images, values) never enter memory text.
ACTION_TEXT = {
    "rollout_undo": "roll the Deployment back to its previous revision",
    "rollout_restart": "restart the Deployment rollout",
    "set_memory_limit": "raise the container memory limit",
    "configmap_restore": "restore the previous ConfigMap content",
    "pod_delete": "delete the failing Pod so its controller recreates it",
    "scale": "scale the Deployment replicas",
}
_SIGNAL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_STEP_LINE = re.compile(r"^\d+\. (.+)$", re.M)
CHECK_NOTE = ("Steps of a verified precedent. Confirm or refute each against current evidence; when the evidence "
              "that would decide a step was not collected, list it as a verification step. A precedent alone "
              "never justifies an action.")
SIGNATURE_LINE = re.compile(r"^signature: (.*)$", re.M)
TEXT = re.compile(r"[^\w\s.,:;()/=+\-%'\"#<>\[\]가-힣]")
_CASE_ID = r"(?:[FCN][0-9]+[a-z]?[-_][0-9]+[a-z]?|C[0-9]+[a-z]?)"
_UNSAFE_ANALYSIS = re.compile(
    r"\b(?:gh[pousr]_|github_pat_)[\w-]+|-----BEGIN |\[REDACTED"
    r"|\b(?:xox[a-z](?:\.xox[a-z])?|xapp)-[a-z0-9-]+"
    r"|\b(?:eval(?:uation)?(?:[\s_/-]+(?:case|arm|run|memory|fixture))?|compound[-_/]\w+"
    r"|ground[\s_-]*truth|case[\s_-]*id|family_hint|held[\s_-]*out|catalog\.ya?ml)\b"
    r"|\b(?:expected(?:[\s_-]*answer)?|label|catalog)\s*:"
    rf"|(?<![a-z0-9_]){_CASE_ID}(?![a-z0-9_])"
    r"|\b\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d|\b)|\b\d\d:\d\d:\d\d\b"
    r"|(?:^|\s)(?:\[?(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|PANIC)\]?\s*[:\]]"
    r"|\[(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|PANIC)\]|(?:at|File)\s+\S+[:(])"
    r"|\[(?:[a-z0-9_.-]+(?: previous container)?|\?)\](?=\s|$)|\(repeated \d+ times?\)"
    r"|\b(?:Traceback|stack[ -]trace|stdout|stderr|raw log|log (?:line|excerpt))\b"
    r"|[\x60{}\\/]|(?:^|\s)--[\w-]+|\b[\w.-]+\s*=|\b(?:sha256|password|authorization|cookie)\s*:"
    r"|[\"'“”‘’][^\"'“”‘’]+[\"'“”‘’]",
    re.IGNORECASE,
)
_BARE_LOG_LEVEL = re.compile(r"(?<!\w)(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|PANIC)(?=\s|$)")
_HEADER_NAME_CHAR = r"[!#$%&'*+.^_`|~0-9A-Za-z-]"
_HEADER_NAME = re.compile(rf"(?<!{_HEADER_NAME_CHAR})({_HEADER_NAME_CHAR}+)\s*:\s*(?=\S)")
_CREDENTIAL_HEADER = re.compile(r"auth|token|secret|key|session|cookie|^x-liveprobe", re.IGNORECASE)
_LONG_ANALYSIS_TOKEN = re.compile(r"[A-Za-z0-9_+/=-]{32,}")
_INDEXED_ANALYSIS_FIELDS = re.compile(
    r"^cause \(model output, \w+\): (.*?)(?=^verifier: \w+\naction: |\Z)|"
    rf"^- (?:{re.escape(_TOP_CANDIDATE_MARKER)})?(?P<candidate>[^\n]+)$|"
    rf"^\d+\. (.*?)(?=^\d+\. |^{re.escape(EXECUTED_PLANS_HEADING)}$|\Z)",
    re.M | re.S,
)


def signature(findings: list[dict] | None, dependencies: list[dict] | None, signals: list[str] | None) -> list[str]:
    """Deterministic tokens from structured evidence only."""
    tokens = {f"signal:{s}" for s in signals or [] if isinstance(s, str) and s}
    for f in findings or []:
        kind = f.get("kind")
        if kind in ("cpu_limit_binding", "namespace_default_limits", "recent_restart"):
            tokens.add(kind)
        if kind in ("cpu_limit_binding", "cpu_limit_from_admission") and f.get("limit_in_deployment_template") is False:
            tokens.add("limit_from_admission")
        # Only what was observed during the incident. Static facts about code and configuration (a latent leak in the
        # image, retry defaults, access scripts) hold for every incident on the workload and would dilute the match.
        if kind == "caller_retry_amplification":
            tokens.add(kind)
        if kind == "recent_restart" and (f.get("liveness_failures") or 0) > 0:
            tokens.add("liveness_restart")
        if kind == "db_pool_state":
            active, limit = f.get("active"), f.get("max")
            if isinstance(active, (int, float)) and isinstance(limit, (int, float)) and limit and active >= limit:
                tokens.add("pool_saturated")
            trend = f.get("active_trend") or {}
            if trend.get("never_released"):
                tokens.add("pool_never_released")
            if trend.get("resets_to_minimum"):
                tokens.add("pool_resets")
    for d in dependencies or []:
        ready = d.get("ready_endpoints")
        if isinstance(ready, int) and ready >= 2:
            tokens.add("dependency_multi_endpoint")
        if any(p.get("error_logs") for p in d.get("pods") or [] if p.get("selected_by_service", True)):
            tokens.add("dependency_errors")
        if any(p.get("error_logs") for p in d.get("pods") or [] if p.get("selected_by_service") is False):
            tokens.add("dependency_unselected_errors")
    return sorted(tokens)


def feature_tokens(features: dict | None) -> list[str]:
    """Router features as tokens: fixed boolean names, failing callers, and container waiting reasons."""
    f = features if isinstance(features, dict) else {}
    tokens = {f"feature:{k}" for k in FEATURE_FLAGS if f.get(k) is True}
    if f.get("dependent_callers_failing"):
        tokens.add("feature:dependent_callers_failing")
    for reason in f.get("waiting_reasons") or []:
        if isinstance(reason, str) and _TOKEN.match(reason):
            tokens.add(f"waiting:{reason}")
    return sorted(tokens)


def analysis_signature(signature_tokens: list[str] | None, features: dict | None) -> list[str]:
    """Signature v2: the evidence signature plus router feature tokens (past analyses are matched on this)."""
    return sorted(set(signature_tokens or []) | set(feature_tokens(features)))


def _split(tokens) -> tuple[set[str], set[str]]:
    tokens = set(tokens or [])
    signals = {t for t in tokens if t.startswith("signal:")}
    return signals, tokens - signals


def similarity(current: list[str], past: list[str]) -> float:
    cs, cf = _split(current)
    ps, pf = _split(past)
    if not cf or not pf or (cs and ps and not cs & ps):
        return 0.0
    return len(cf & pf) / len(cf | pf)


def _clean(text, limit: int) -> str:
    value = redact(str(text or "")) or ""
    return TEXT.sub("", value).strip()[:limit]


def _safe_analysis_line(line: str) -> bool:
    return (redact(line) == line and not _UNSAFE_ANALYSIS.search(line) and not _BARE_LOG_LEVEL.search(line)
            and not any(_CREDENTIAL_HEADER.search(header.group(1)) for header in _HEADER_NAME.finditer(line))
            and not any(len(token) >= 40 or (re.search(r"[A-Za-z]", token) and re.search(r"[0-9]", token))
                        for token in _LONG_ANALYSIS_TOKEN.findall(line)))


def _analysis_line(value, limit: int) -> str:
    """Keep short prose and reject unsafe forms both before and after cleaning."""
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFKC", value)
    if any(unicodedata.category(char) == "Cf" or (not char.isprintable() and not char.isspace())
           for char in value):
        return ""
    line = " ".join(value.split())
    if not _safe_analysis_line(line):
        return ""
    cleaned = _clean(line, limit)
    return cleaned if cleaned == line or _safe_analysis_line(cleaned) else ""


def _safe_stored_candidate(candidate: str) -> bool:
    """Validate a stored bullet without changing its whitespace or punctuation."""
    return (len(candidate) <= _CAUSE_LIMIT and bool(candidate.strip()) and candidate.isprintable()
            and not TEXT.search(candidate) and _safe_analysis_line(candidate))


def resolution_record(cause: str, steps: list[str], verification: str, recorded_by: str,
                      signature_tokens: list[str] | None) -> dict:
    steps = [s for s in (_clean(x, 300) for x in steps or []) if s][:MAX_STEPS]
    if not steps:
        raise ValueError("a verified resolution needs at least one step")
    return {"verified": True, "cause": _clean(cause, 400), "steps": steps,
            "verification": _clean(verification, 300), "recorded_by": _clean(recorded_by, 80),
            "recorded_at": datetime.now(timezone.utc).isoformat(), "signature": list(signature_tokens or [])}


def memory_text(inc, resolution: dict) -> str:
    lines = [f"# Verified resolution of incident {inc.id} ({inc.namespace}/{inc.workload})",
             f"signature: {' '.join(resolution.get('signature') or [])}",
             f"signals: {' '.join(inc.signal_reasons or [])}",
             f"cause: {resolution.get('cause') or ''}",
             "verified fix:"]
    lines += [f"{i}. {step}" for i, step in enumerate(resolution.get("steps") or [], 1)]
    if resolution.get("verification"):
        lines.append(f"verification: {resolution['verification']}")
    return "\n".join(lines) + "\n"


def resolution_documents(s) -> list:
    """Closed hand-offs with an operator-verified resolution. Evidence rows are never read."""
    from sqlalchemy import select
    from .models import Incident
    from .rag_ingest import Document

    from .eval_resolution import verified_documents

    out = verified_documents(s)
    for inc in s.scalars(select(Incident).where(Incident.status == "closed", Incident.closed_at.is_not(None))):
        resolution = (inc.handoff or {}).get("resolution") or {}
        if resolution.get("verified") is not True or not resolution.get("steps"):
            continue
        evaluation = inc.evaluation_run_id is not None or inc.fingerprint.startswith("eval/")
        out.append(Document(key=f"resolution-{inc.id}.md", title=f"Verified resolution {inc.id}",
                            kind="eval_memory" if evaluation else "past_incident", source="verified-resolution",
                            license="internal", source_uri=f"incident://{inc.id}", incident_id=inc.id,
                            text=memory_text(inc, resolution),
                            meta={"closed_at": inc.closed_at.isoformat(), "signature": resolution.get("signature") or []}))
    return out


def _confirmation(source: str | None, stated: str | None) -> str:
    if source == "verified-resolution":
        return "verified"
    if source == "observed-resolution":
        return "observed"
    return stated if stated in CONFIRMATIONS else "unconfirmed"


def _scored(source: str | None, confirmation: str, current: list[str], current_v2: list[str] | None,
            v1: list[str], v2: list[str], threshold: float) -> float | None:
    """Similarity of one memory to the current incident, or None below its bar."""
    if source == PAST_ANALYSIS:
        score = similarity(current_v2 or current, v2)
        floor = max(threshold, UNCONFIRMED_JACCARD) if confirmation == "unconfirmed" else threshold
    else:
        score = similarity(current, v1)
        floor = threshold
    return score if score >= floor else None


def precedent(hits: list[dict], current: list[str], threshold: float = MATCH_JACCARD, *,
              current_v2: list[str] | None = None) -> dict | None:
    """The closest resolution memory among the retrieved hits, if its signature matches the current one.

    Ranking is similarity x confirmation weight, so operator-verified resolutions win ties over observed ones and
    both over past analyses; `verified` is true only for an operator-verified resolution."""
    best, best_key = None, None
    for hit in hits or []:
        source = hit.get("source")
        if source not in PRECEDENT_SOURCES or hit.get("memory_continuation"):
            continue
        memory = hit.get("memory")
        if memory is None:
            content = str(hit.get("content") or "")
            m, m2, c = (pattern.search(content) for pattern in
                        (SIGNATURE_LINE, ANALYSIS_SIGNATURE_LINE, CONFIRMATION_LINE))
            memory = {"signature": m.group(1).split() if m else [],
                      "analysis_signature": m2.group(1).split() if m2 else [],
                      "confirmation": c.group(1) if c else None}
        past = memory.get("signature") or []
        past_v2 = memory.get("analysis_signature") or []
        confirmation = _confirmation(source, memory.get("confirmation"))
        score = _scored(source, confirmation, current, current_v2, past, past_v2, threshold)
        if score is None:
            continue
        weight = CONFIRMATION_WEIGHT[confirmation]
        key = (score * weight, weight)
        if best_key is None or key > best_key:
            best_key = key
            best = {"ref": hit.get("ref"), "doc": hit.get("doc"), "similarity": round(score, 2),
                    "signature": past_v2 if source == PAST_ANALYSIS else past,
                    "verified": source == "verified-resolution", "source": source, "confirmation": confirmation}
    return best


def _memory_time(value) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    except ValueError:
        return None
    if not isinstance(stamp, datetime):
        return None
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp


def _before(available_at, created_at, *, inclusive=False) -> bool:
    """Only use memory available before the current incident started."""
    available = _memory_time(available_at)
    if available is None or created_at is None:
        return available is not None
    current = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
    return available <= current if inclusive else available < current


def best_memory(documents, current: list[str], threshold: float = MATCH_JACCARD, *,
                current_v2: list[str] | None = None, sources=None, created_at: datetime | None = None,
                exclude_incident: int | None = None, observed_is_current=None,
                match_doc: str | None = None) -> dict | None:
    """Memory channel: the memory document whose stored signature best matches the current one.

    `documents` holds {"doc", "kind", "source", "signature", "incident_id", "closed_at"} and, for past analyses,
    "analysis_signature" and "confirmation". The candidate's "closed_at" is its availability time.
    Only signature matches are shown. The first AutoRAG run measured other memory as noise in the document top-k.
    Per incident only the strongest memory counts: a past analysis of an incident that also has a verified or
    currently valid observed resolution is skipped. Observed metadata alone cannot override another source.
    Continuity can score only one named document while still considering its incident's resolutions."""
    allowed = PRECEDENT_SOURCES if sources is None else set(PRECEDENT_SOURCES).intersection(sources)
    documents = [d for d in documents or [] if d.get("source") in allowed
                 and (exclude_incident is None or d.get("incident_id") != exclude_incident)
                 and _before(d.get("available_at") or d.get("closed_at"), created_at,
                             inclusive="available_at" in d)]
    resolved = {d["incident_id"] for d in documents
                if d["source"] == "verified-resolution" and d.get("incident_id") is not None}
    observed = defaultdict(list)
    if observed_is_current is not None:
        for d in documents:
            if d["source"] == "observed-resolution" and d.get("incident_id") is not None:
                observed[d["incident_id"]].append(d)
    best, best_key = None, None
    for d in documents:
        if match_doc is not None and d["doc"] != match_doc:
            continue
        source = d.get("source")
        incident = d.get("incident_id")
        confirmation = _confirmation(source, d.get("confirmation"))
        score = _scored(source, confirmation, current, current_v2, d.get("signature") or [],
                        d.get("analysis_signature") or [], threshold)
        if score is None:
            continue
        weight = CONFIRMATION_WEIGHT[confirmation]
        key = (score * weight, weight, d["doc"])
        if best_key is not None and key <= best_key:
            continue
        if source == PAST_ANALYSIS and (incident in resolved or (
                observed_is_current is not None and any(observed_is_current(candidate)
                                                        for candidate in observed.get(incident, ())))):
            continue
        best, best_key = d, key
    return best


def steps_of(content: str) -> list[str]:
    """Verified steps of a memory document (the numbered lines under `verified fix:`)."""
    text = str(content or "")
    tail = text.split("verified fix:", 1)[1] if "verified fix:" in text else ""
    return [s.strip() for s in _STEP_LINE.findall(tail)][:MAX_STEPS]


def analysis_steps_of(content: str) -> list[str]:
    """Steps of a past analysis (never promoted to verified steps)."""
    text = str(content or "")
    tail = text.split(ANALYSIS_STEPS_HEADING, 1)[1] if ANALYSIS_STEPS_HEADING in text else ""
    return [s.strip() for s in _STEP_LINE.findall(tail)][:MAX_STEPS]


def _alternative_cause_checks(content: str, confirmation: str | None = None) -> list[str]:
    # Only a confirmed recovery may be described as an earlier recovery; a verifier-supported diagnosis was not one.
    prefix = _CANDIDATE_CHECK if confirmation in ("auto_fix_observed", PLAN_RECOVERED) else _DIAGNOSIS_CANDIDATE_CHECK
    tail = content.partition(f"\n{CAUSE_CANDIDATES_HEADING}\n")[2]
    items = []
    for line in tail.split("\n", MAX_CAUSE_CANDIDATES)[:MAX_CAUSE_CANDIDATES]:
        if not line.startswith("- "):
            break
        candidate = line[2:]
        if not candidate.startswith(_TOP_CANDIDATE_MARKER) and _safe_stored_candidate(candidate):
            items.append(f"{prefix} {candidate}")
    return items


def precedent_checks(match: dict | None, hits: list[dict]) -> dict | None:
    """Check items for the analysts and the hand-off, from the matched precedent.

    A verified or observed resolution contributes its fix steps. A confirmed past analysis contributes its steps
    and alternatives to its top cause."""
    if not match:
        return None
    hit = next((h for h in hits or [] if h.get("ref") == match.get("ref")), None)
    content = (hit or {}).get("content") or ""
    metadata = (hit or {}).get("memory") or {}
    if match.get("source") == PAST_ANALYSIS:
        if match.get("confirmation") not in CONFIRMED_ANALYSES:
            return None
        if hit and hit.get("channel") == "memory":
            # The fixed analysis document is a single paragraph split into contiguous citable spans.
            continuations = [h for h in hits if h.get("memory_continuation") and h.get("doc") == hit.get("doc")]
            content = "".join(h["content"].partition("\n")[2] for h in (hit, *continuations))
        items = [*metadata.get("steps", analysis_steps_of(content)), *_alternative_cause_checks(content, match.get("confirmation"))]
        note = ANALYSIS_CHECK_NOTE
    else:
        items, note = metadata.get("steps", steps_of(content)), CHECK_NOTE
    if not items:
        return None
    return {"ref": match["ref"], "doc": match.get("doc"), "similarity": match.get("similarity"),
            "inherited": bool(match.get("inherited")), "note": note, "items": items,
            **({"confirmation": match["confirmation"]} if match.get("source") == PAST_ANALYSIS else {})}


def inherited_precedent(previous: list[dict], current: list[str], allowed_kinds: list[str],
                        threshold: float = CONTINUED_JACCARD, *, current_v2: list[str] | None = None,
                        sources=None, created_at: datetime | None = None,
                        exclude_incident: int | None = None, resolutions=(), observed_is_current=None) -> dict | None:
    """Precedent carried over from a recent incident on the same workload.

    Read the current document for each recent use, newest first. Continuity requires a verified resolution
    or a confirmed analysis and uses the same resolution precedence as a direct search."""
    for prev in previous or []:
        document = prev["memory"]
        if document["kind"] not in allowed_kinds:
            continue
        source = document["source"]
        confirmation = _confirmation(source, document.get("confirmation"))
        if confirmation not in ("verified", *CONFIRMED_ANALYSES):
            continue
        if best_memory([document, *resolutions], current, threshold, current_v2=current_v2, sources=sources,
                       created_at=created_at, exclude_incident=exclude_incident, match_doc=document["doc"],
                       observed_is_current=observed_is_current) is None:
            continue
        v1, v2 = document.get("signature") or [], document.get("analysis_signature") or []
        score = similarity(current_v2 or current, v2) if source == PAST_ANALYSIS else similarity(current, v1)
        return {"doc": document["doc"], "similarity": round(score, 2),
                "signature": v2 if source == PAST_ANALYSIS else v1, "verified": source == "verified-resolution",
                "source": source, "confirmation": confirmation, "inherited": True,
                "from_incident": prev["incident_id"]}
    return None


def _plan_recovery_time(proof) -> datetime | None:
    if not isinstance(proof, dict) or type(proof.get("plan_id")) is not int:
        return None
    observations = proof.get("observations")
    if not isinstance(observations, list):
        return None
    return max((stamp for observation in observations if isinstance(observation, dict)
                and (stamp := _memory_time(observation.get("observed_at"))) is not None), default=None)


def _current_analysis_format(meta: dict) -> bool:
    return meta.get("memory_format") == ANALYSIS_MEMORY_FORMAT


def memory_candidate(row, live_closed_at: datetime | None, *, live_status: str | None = None,
                     observed_recovery: dict | None = None, verified_at: datetime | None = None) -> dict | None:
    """Return eligible index metadata with the live availability time in the candidate's `closed_at`."""
    meta = row.meta or {}
    if row.source == PAST_ANALYSIS and not _current_analysis_format(meta):
        return None
    confirmation = meta.get("confirmation")
    if row.source == "verified-resolution" and "resolution_record_id" in meta:
        available_at = _memory_time(meta.get("available_at"))
        if available_at != _memory_time(verified_at):
            return None
    elif row.kind == "eval_memory" and row.source == PAST_ANALYSIS and meta.get("analysis_available_at"):
        available_at = _memory_time(meta["analysis_available_at"])
    elif live_closed_at is not None:
        available_at = _memory_time(meta.get("closed_at"))
        if available_at != _memory_time(live_closed_at):
            return None
    elif row.source == PAST_ANALYSIS and live_status == "recovery_review" and confirmation == PLAN_RECOVERED:
        available_at = _plan_recovery_time(observed_recovery)
    else:
        return None
    if available_at is None:
        return None
    return {"doc": row.doc_key, "kind": row.kind, "source": row.source, "incident_id": row.incident_id,
            "signature": meta.get("signature") or [], "analysis_signature": meta.get("analysis_signature") or [],
            "confirmation": confirmation, "closed_at": available_at.isoformat(),
            **({"available_at": available_at.isoformat()} if verified_at is not None else {})}


def memory_candidates(s, kinds, sources, *, incident_id: int | None = None,
                      incident_ids: list[int] | None = None, document_ids=None) -> list[dict]:
    """Read eligible index metadata for the allowed kinds and sources."""
    from sqlalchemy import or_, select
    from .models import EvaluationResolution, Incident, RagDocument

    query = (select(RagDocument.doc_key, RagDocument.kind, RagDocument.source,
                    RagDocument.incident_id, RagDocument.meta, Incident.closed_at, Incident.status,
                    Incident.handoff["observed_recovery"].label("observed_recovery"),
                    EvaluationResolution.verified_at)
             .join(Incident, Incident.id == RagDocument.incident_id)
             .outerjoin(EvaluationResolution, _structured_record_join())
             .where(RagDocument.kind.in_(kinds), RagDocument.source.in_(sources),
                    or_(Incident.closed_at.is_not(None),
                        RagDocument.source == PAST_ANALYSIS, EvaluationResolution.verified_at.is_not(None))))
    if incident_id is not None:
        query = query.where(RagDocument.incident_id == incident_id)
    if incident_ids is not None:
        query = query.where(RagDocument.incident_id.in_(incident_ids))
    if document_ids is not None:
        query = query.where(RagDocument.id.in_(document_ids))
    return [candidate for row in s.execute(query)
            if (candidate := memory_candidate(row, row.closed_at, live_status=row.status,
                                              observed_recovery=row.observed_recovery,
                                              verified_at=row.verified_at)) is not None]


def _structured_record_join():
    from sqlalchemy import String, and_, cast
    from .models import EvaluationResolution, RagDocument

    return and_(EvaluationResolution.incident_id == RagDocument.incident_id,
                cast(EvaluationResolution.id, String) == RagDocument.meta["resolution_record_id"].as_string())


def live_memory_candidate(s, doc: str, *, incident_ids: list[int] | None = None, document_ids=None):
    """Recheck the source incident and lock the current index version through chunk selection."""
    from sqlalchemy import select
    from .models import EvaluationResolution, Incident, RagDocument

    query = (select(RagDocument, Incident.closed_at, Incident.status, Incident.handoff["observed_recovery"],
                    EvaluationResolution.verified_at)
             .join(Incident, RagDocument.incident_id == Incident.id)
             .outerjoin(EvaluationResolution, _structured_record_join())
             .where(RagDocument.doc_key == doc).with_for_update(read=True, of=(RagDocument, Incident))
             .execution_options(populate_existing=True))
    if incident_ids is not None:
        query = query.where(RagDocument.incident_id.in_(incident_ids))
    if document_ids is not None:
        query = query.where(RagDocument.id.in_(document_ids))
    row = s.execute(query).one_or_none()
    if row is None:
        return None, None
    document, closed_at, status, observed_recovery, verified_at = row
    candidate = memory_candidate(document, closed_at, live_status=status, observed_recovery=observed_recovery,
                                 verified_at=verified_at)
    if candidate is not None and document.source == "observed-resolution":
        incident = s.get(Incident, document.incident_id, populate_existing=True)
        action = _observed_action(s, incident)
        if action is None or action.type != document.meta.get("action_type"):
            candidate = None
    return document, candidate


def _memory_chunk_bodies(chunks):
    """Remove display titles and retain breaks between noncontiguous source spans."""
    end = None
    for chunk in chunks:
        if end is not None and (chunk.char_start is None or chunk.char_start > end):
            yield None, "\n"
        yield chunk, chunk.content.partition("\n")[2]
        end = chunk.char_end


def memory_steps(chunks, source: str) -> list[str]:
    """Rejoin original spans across chunk boundaries before parsing complete steps."""
    body = "".join(text for _, text in _memory_chunk_bodies(chunks))
    return (analysis_steps_of if source == PAST_ANALYSIS else steps_of)(body)


def _unsafe_analysis_chunk_ids(chunks) -> list[int]:
    pieces, locations = [], []
    offset = 0
    for chunk, text in _memory_chunk_bodies(chunks):
        pieces.append(text)
        if chunk is not None:
            locations.append((offset, offset + len(text), chunk.id))
        offset += len(text)
    ranges = []
    for field in _INDEXED_ANALYSIS_FIELDS.finditer("".join(pieces)):
        start, end = field.span(field.lastindex)
        value = field.group(field.lastindex)
        valid = (_safe_stored_candidate(value) if field.lastgroup == "candidate"
                 else bool(_analysis_line(value, len(value))))
        if value.strip() and not valid:
            ranges.append((start, end))
    return [cid for start, end, cid in locations if any(start < hi and end > lo for lo, hi in ranges)]


def audit_analysis_chunks(s) -> list[dict]:
    """Report active chunks overlapping unsafe indexed fields without returning their text."""
    from itertools import groupby
    from sqlalchemy import select
    from .models import RagChunk, RagDocument

    rows = s.execute(select(RagDocument.id.label("document_id"), RagDocument.incident_id,
                            RagChunk.id, RagChunk.content, RagChunk.char_start, RagChunk.char_end)
                     .join(RagChunk, RagChunk.doc == RagDocument.doc_key)
                     .where(RagDocument.source == PAST_ANALYSIS, RagChunk.retired_at.is_(None))
                     .order_by(RagDocument.id, RagChunk.chunk_ix).execution_options(yield_per=200))
    findings = []
    for (document_id, incident_id), chunks in groupby(rows, key=lambda row: (row.document_id, row.incident_id)):
        chunk_ids = _unsafe_analysis_chunk_ids(chunks)
        if chunk_ids:
            findings.append({"document_id": document_id, "incident_id": incident_id, "chunk_ids": chunk_ids})
    return findings


def signature_from_evidence(s, inc) -> list[str]:
    """Recompute the signature from an incident's first stored collection (hand-offs recorded before signatures)."""
    found, deps = observations_from_evidence(s, inc)
    return signature(found, deps, list(inc.signal_reasons or []))


def observations_from_evidence(s, inc) -> tuple[list[dict], list[dict]]:
    """(findings, dependencies) recomputed from the incident's first stored collection."""
    from sqlalchemy import select
    from . import evidence_depth as D
    from .evidence import Bundle
    from .models import Evidence

    rows = list(s.scalars(select(Evidence).where(Evidence.incident_id == inc.id).order_by(Evidence.id)))
    first: dict = {}
    stamp = None
    deps: dict[str, dict] = {}
    for r in rows:
        if r.error is not None or r.payload is None:
            continue
        if r.source == "dependency" and isinstance(r.payload, dict) and r.payload.get("service"):
            deps.setdefault(r.payload["service"], r.payload)
        elif r.source not in first:
            first[r.source] = r.payload
            if r.source == "pod_status":
                stamp = r.collected_at
    b = Bundle(inc.namespace, inc.workload)
    b.pods = first.get("pod_status") if isinstance(first.get("pod_status"), list) else []
    b.deployment = first.get("deployment") if isinstance(first.get("deployment"), dict) else None
    b.metrics = {k: v for k, v in (first.get("prometheus") or {}).items() if not str(k).startswith("_")}
    b.events = first.get("k8s_event") if isinstance(first.get("k8s_event"), list) else []
    b.limit_ranges = first.get("limitrange") if isinstance(first.get("limitrange"), list) else []
    b.pool_trend = first.get("pool_trend") if isinstance(first.get("pool_trend"), dict) else None
    b.caller_load = first.get("caller_load") if isinstance(first.get("caller_load"), dict) else None
    b.source_view = first.get("source") if isinstance(first.get("source"), dict) else None
    b.usage_history = first.get("usage_history") if isinstance(first.get("usage_history"), dict) else None
    found = D.findings(b, (b.deployment or {}).get("probes"), stamp)
    return found, list(deps.values())


_OBSERVED_CACHE: dict[int, tuple] = {}


def _observed_action(s, inc):
    from sqlalchemy import select
    from .models import Action

    if inc.status != "resolved":
        return None
    successful = select(Action).where(Action.incident_id == inc.id, Action.executed.is_(True),
                                       Action.status == "succeeded")
    proof = (inc.handoff or {}).get("observed_recovery")
    if isinstance(proof, dict) and "applied_action_id" in proof:
        action_id = proof["applied_action_id"]
        if type(action_id) is not int:
            return None
        action = s.scalar(successful.where(Action.id == action_id))
    else:
        action = s.scalar(successful.order_by(Action.id.desc()).limit(1))
    # An action missing from the memory vocabulary cannot lend its recovery to an older action.
    return action if action is not None and action.type in ACTION_TEXT else None


def observed_memory_text(inc, action_type: str, signature_tokens: list[str]) -> str:
    signals = [x for x in (inc.signal_reasons or []) if isinstance(x, str) and _SIGNAL_NAME.match(x)]
    # Signature and steps first: if the text ever spans two chunks, the precedent line and its steps stay together.
    lines = [f"# Observed resolution of incident {inc.id} ({inc.namespace}/{inc.workload})",
             f"signature: {' '.join(signature_tokens)}",
             "verified fix:",
             f"1. {ACTION_TEXT[action_type]}",
             f"signals: {' '.join(signals)}",
             "cause: not recorded (automatic action, observed recovery)",
             "verification: original symptom cleared after the action"]
    return "\n".join(lines) + "\n"


def observed_resolution_documents(s) -> list:
    """Engine-resolved production incidents whose recovery followed a succeeded allowlisted action."""
    from sqlalchemy import select
    from .models import Incident
    from .rag_ingest import Document

    out = []
    incidents = s.scalars(select(Incident).where(Incident.status == "resolved", Incident.closed_at.is_not(None),
                                                 Incident.evaluation_run_id.is_(None),
                                                 ~Incident.fingerprint.like("eval/%")))
    for inc in incidents:
        act = _observed_action(s, inc)
        if act is None:
            continue
        cached = _OBSERVED_CACHE.get(inc.id)
        if cached is None:
            # A resolved incident's evidence never changes, so the signature is computed once per process.
            cached = (signature_from_evidence(s, inc),)
            _OBSERVED_CACHE[inc.id] = cached
        tokens = cached[0]
        out.append(Document(key=f"observed-{inc.id}.md", title=f"Observed resolution {inc.id}", kind="past_incident",
                            source="observed-resolution", license="internal", source_uri=f"incident://{inc.id}",
                            incident_id=inc.id, text=observed_memory_text(inc, act.type, tokens),
                            meta={"closed_at": inc.closed_at.isoformat(), "signature": tokens,
                                  "family": [inc.family_hint] if inc.family_hint else [],
                                  "action_type": act.type}))
    return out


# ------------------------------------------------------------------ past analyses (2026-11-28)
SETTING_PAST_ANALYSIS = "rag_past_analysis"
_ANALYSIS_SKIP: dict[int, tuple[str | None, str | None]] = {}  # incident and plan timestamps for skipped incidents


def past_analysis_enabled(s) -> bool:
    """Kill switch (Setting `rag_past_analysis` = {"enabled": false}) for indexing and matching past analyses."""
    from .models import Setting
    row = s.get(Setting, SETTING_PAST_ANALYSIS)
    return not (row is not None and isinstance(row.value, dict) and row.value.get("enabled") is False)


def _verdict_word(verdict) -> str:
    return {"supported": "supported", "contradicted": "contradicted", "refuted": "contradicted",
            "insufficient": "insufficient"}.get(str(verdict or ""), "none")


def confirmation_of(status: str, action_type: str | None, action_succeeded: bool, workflow_status: str | None) -> str:
    """How far a past analysis was confirmed: an observed automatic fix, an independent verifier, or neither."""
    if status == "resolved" and action_succeeded and action_type in ACTION_TEXT:
        return "auto_fix_observed"
    # The model's verdict can remain "supported" after its citations fail verification.
    if workflow_status == "verified":
        return "verifier_supported"
    return "unconfirmed"


_PLAN_STATUSES = ("succeeded", "failed", "rolled_back", "unrecovered", "diagnosed",
                  "interrupted", "withdrawn")
_PLAN_ATOM = re.compile(r"[A-Za-z0-9_.:+~%-]{1,100}")
_PLAN_CASE_ID = re.compile(rf"(?<![a-z0-9])(?:{_CASE_ID}|K[IW]-[0-9]+)(?![a-z0-9])", re.IGNORECASE)
_QUANTITY = re.compile(r"\d+(?:\.\d+)?(?:m|Ki|Mi|Gi|Ti|k|M|G)?", re.ASCII)
_RESOURCE_PATH = re.compile(r"/(resources/(?:limits|requests)/(?:cpu|memory))$")
_HBA_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,30}")
_HBA_CREDENTIAL = re.compile(r"(?:akia|asia)[0-9a-z]{16}|(?:gh[pousr]_|github_pat_)[a-z0-9_]+")
_PRIVATE_PATHS = {"data", "binarydata", "stringdata", "env", "envfrom", "secret", "secretkeyref"}
_DYNAMIC_PATH_PREFIXES = (
    ("metadata", "annotations"),
    ("metadata", "labels"),
    ("spec", "selector", "matchLabels"),
    ("spec", "selector"),
    ("spec", "template", "metadata", "annotations"),
    ("spec", "template", "metadata", "labels"),
)
_VALUE_OMITTED = " (value omitted)"


def _plan_atom(value) -> str:
    if (isinstance(value, str) and _PLAN_ATOM.fullmatch(value)
            and not _PLAN_CASE_ID.search(value) and _safe_analysis_line(value)):
        return value
    return "[REDACTED]"


def _sensitive_plan_key(key: str) -> bool:
    return sensitive_key(key) or sensitive_key(key.rsplit("/", 1)[-1])


def _replica_field(value) -> str:
    path = "/spec/replicas"
    return f"{path}={value}" if type(value) is int and value >= 0 else path + _VALUE_OMITTED


def _plan_fields(parts, value):
    """Project a patch or dry-run delta. Only explicitly typed configuration contributes values."""
    from .commands import pointer

    if not parts:
        return
    for prefix in _DYNAMIC_PATH_PREFIXES:
        if tuple(parts[:len(prefix)]) == prefix:
            yield "/" + "/".join(prefix) + _VALUE_OMITTED
            return
    path_parts = []
    for part in parts:
        safe_part = ("[REDACTED]" if _sensitive_plan_key(part) or _PLAN_CASE_ID.search(part)
                     else _plan_atom(pointer(part)))
        path_parts.append(safe_part)
        if part.lower() in _PRIVATE_PATHS or safe_part == "[REDACTED]":
            yield "/" + "/".join(path_parts) + _VALUE_OMITTED
            return
    path = "/" + "/".join(path_parts)
    if resource := _RESOURCE_PATH.search(path):
        quantity = str(value) if type(value) in (str, int, float) else ""
        yield f"{resource[1]}={quantity}" if _QUANTITY.fullmatch(quantity) else path + _VALUE_OMITTED
        return
    if path == "/spec/replicas":
        yield _replica_field(value)
    elif isinstance(value, dict) and value:
        for key in sorted(value):
            yield from _plan_fields([*parts, key], value[key])
    elif isinstance(value, list) and path.endswith(("/containers", "/initContainers")):
        for i, item in enumerate(value):
            yield from _plan_fields([*parts, str(i)], item)
    else:
        yield path + _VALUE_OMITTED


def _kubernetes_plan_step(op, delta):
    from .commands import OPS, pointer

    if not isinstance(op, dict) or op.get("op") not in OPS:
        return ""
    verb, kind, name = op["op"], _plan_atom(op.get("kind")), _plan_atom(op.get("name"))
    target = f"{kind}/{name}"
    if verb == "secret_update" or kind.lower() == "secret":
        return f"{verb} {target} [REDACTED]"
    if verb == "scale":
        return f"scale {target} {_replica_field(op.get('replicas'))}"
    if verb not in ("apply", "patch"):
        return f"{verb} {target}"
    patch = op.get("patch") if verb == "patch" else op.get("manifest")
    if isinstance(patch, list):
        edits = [(p.get("path"), p.get("value")) for p in patch if isinstance(p, dict) and p.get("op") != "test"]
    elif delta:
        edits = [(p.get("path"), p.get("after")) for p in delta if isinstance(p, dict)]
    elif isinstance(patch, dict):
        edits = [(f"/{pointer(key)}", patch[key]) for key in sorted(patch) if key not in ("kind", "apiVersion")]
    else:
        edits = []
    fields = []
    for path, value in edits:
        if isinstance(path, str) and path.startswith("/"):
            parts = [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]
            fields.extend(_plan_fields(parts, value))
    fields = list(dict.fromkeys(fields))
    if fields and all(field.startswith("resources/") for field in fields):
        return f"set {target} {' '.join(fields)}"
    return " ".join([verb, target, *fields])


def _dependency_plan_step(step):
    from .dependency_exec import HBA_METHODS, HBA_TYPES

    service = _plan_atom(step.get("service"))
    if step.get("type") == "sql_read":
        return f"sql_read on {service}"
    if step.get("type") == "hba_rule" and step.get("action") == "add":
        rule = step["rule"] if isinstance(step.get("rule"), dict) else {}
        rule_type, method = rule.get("type"), rule.get("method")
        fields = [rule_type if rule_type in HBA_TYPES else "type" + _VALUE_OMITTED]
        for field in ("database", "user"):
            value = rule.get(field)
            allowed = (isinstance(value, str) and _HBA_IDENTIFIER.fullmatch(value)
                       and not _PLAN_CASE_ID.search(value) and not _HBA_CREDENTIAL.search(value))
            fields.append(value if allowed else field + _VALUE_OMITTED)
        if rule_type != "local" or rule.get("address") is not None:
            address = rule.get("address")
            rendered = "address" + _VALUE_OMITTED
            if isinstance(address, str) and "/" in address and "%" not in address:
                try:
                    rendered = str(ip_network(address, strict=False))
                except ValueError:
                    pass
            fields.append(rendered)
        fields.append(method if method in HBA_METHODS else "method" + _VALUE_OMITTED)
        return f"hba_rule add on {service}: {' '.join(fields)}"
    return ""


def _receipt_indices(receipts, key, size):
    return {i for receipt in receipts if isinstance(receipt, dict)
            and type(i := receipt.get(key)) is int and 0 <= i < size}


def _successful_reverification():
    from sqlalchemy import and_
    from .models import RemediationPlan

    return and_(RemediationPlan.approved_at.is_(None), RemediationPlan.status == "succeeded",
                RemediationPlan.steps["reverify_of"].astext.is_not(None))


def _executed_plan_lines(s, inc) -> tuple[list[str], bool]:
    from sqlalchemy import select
    from .models import OperatorCommand, RemediationPlan
    from .remediation_plans import _stored_dependency_steps, is_diagnostic_read_plan

    approved_execution = RemediationPlan.approved_at.is_not(None) & RemediationPlan.status.in_(_PLAN_STATUSES)
    rows = list(s.execute(select(RemediationPlan, OperatorCommand).outerjoin(
        OperatorCommand, (OperatorCommand.id == RemediationPlan.command_id) & (OperatorCommand.incident_id == inc.id))
        .where(RemediationPlan.incident_id == inc.id, approved_execution | _successful_reverification())
        .order_by(RemediationPlan.approved_at, RemediationPlan.id)))
    reverified = {target for plan, _ in rows if plan.approved_at is None
                  and type(target := (plan.steps or {}).get("reverify_of")) is int and target < plan.id}
    lines, recovered = [], False
    for plan, command in rows:
        if plan.approved_at is None:
            continue
        result = plan.result or {}
        execution = result.get("execution") or {}
        receipts = execution.get("dependency") or []
        diagnostic = is_diagnostic_read_plan(plan)
        if plan.status == "diagnosed" and not diagnostic:
            continue
        if diagnostic and not receipts:
            continue
        child = (command.result or {}) if command is not None else {}
        kube = execution.get("kubernetes") or {}
        ops = (command.plan or {}).get("operations") or [] if command is not None else []
        kube_indices = _receipt_indices([*(kube.get("operations") or []), *(child.get("operations") or []),
                                         {"op_index": kube.get("inflight")}, {"op_index": child.get("inflight")}],
                                        "op_index", len(ops))
        if kube.get("status") == "succeeded" or (command is not None and command.status == "succeeded"):
            kube_indices.update(range(len(ops)))
        verified = not diagnostic and (plan.status == "succeeded" or
                                       plan.status == "unrecovered" and plan.id in reverified)
        if not (receipts or execution or child.get("claimed") or kube_indices or verified or plan.status == "rolled_back"):
            continue
        stored = _stored_dependency_steps(plan.steps)
        dep_indices = _receipt_indices(receipts, "index", len(stored))
        dependency = [(stored[i].get("type"), _dependency_plan_step(stored[i])) for i in sorted(dep_indices)
                      if isinstance(stored[i], dict)]
        dry_run = command.dry_run if command is not None and isinstance(command.dry_run, list) else []
        deltas = {row.get("op_index"): row.get("diff") for row in dry_run if isinstance(row, dict)}
        steps = [step for kind, step in dependency if kind != "sql_read"]
        steps += [_kubernetes_plan_step(ops[i], deltas.get(i)) for i in sorted(kube_indices)]
        steps += [step for kind, step in dependency if kind == "sql_read"]
        rollback = result.get("rollback") or {}
        rolled_back = plan.status == "rolled_back" or (rollback.get("ok") is True and (
            (rollback.get("kubernetes") or {}).get("status") == "rolled_back"
            or any(row.get("status") == "rolled_back" and row.get("ok") is True
                   for row in rollback.get("dependency") or [])))
        if diagnostic and plan.status == "diagnosed":
            outcome = "diagnostic reads"
        elif verified:
            outcome = "recovered (verified)"
            recovered = True
        elif rolled_back:
            outcome = "rolled back"
        elif plan.status in ("failed", "interrupted", "withdrawn"):
            code = ((plan.failure or {}).get("code") or result.get("question_code") or result.get("code")
                    or (kube.get("failure") or child.get("failure") or {}).get("code"))
            outcome = f"failed: {_plan_atom(code) if code else 'unknown'}"
        else:
            outcome = "executed, not recovered"
        detail = "; ".join(redact(step)[:200] for step in [step for step in steps if step][:MAX_STEPS])
        if diagnostic and plan.status != "diagnosed":
            detail = f"diagnostic reads: {detail}"
        lines.append(redact(f"plan {plan.id}: {outcome} — {detail or 'no recorded steps'}"))
    return lines[-MAX_STEPS:], recovered


def analysis_memory_text(inc, *, signature_tokens: list[str], analysis_tokens: list[str], confirmation: str,
                         level: str | None, cause: str | None, verdict: str | None, action_type: str | None,
                         action_status: str | None, steps: list[str], executed_plans: tuple[str, ...] | list[str] = (),
                         cause_candidates: list[str] | None = None) -> str:
    """Fixed headers only. Never the title, fingerprint, quotes, logs or action parameters."""
    signals = [x for x in (inc.signal_reasons or []) if isinstance(x, str) and _SIGNAL_NAME.match(x)]
    if action_type in ACTION_TEXT:
        action = ACTION_TEXT[action_type]
    elif action_type and _ACTION_TYPE.match(action_type):
        action = f"typed Kubernetes action {action_type}"
    else:
        action = "none"
    result = action_status if action_status in (
        "succeeded", "failed", "denied", "rejected", "cancelled", "rolled_back", "indeterminate",
    ) else "none"
    lines = [f"# Past analysis of incident {inc.id} ({inc.namespace}/{inc.workload})",
             f"signature: {' '.join(signature_tokens)}",
             f"analysis_signature: {' '.join(analysis_tokens)}",
             f"confirmation: {confirmation}",
             f"level: {level if level in ('SIMPLE', 'NORMAL', 'COMPLEX', 'HIGH_RISK') else 'unknown'}",
             f"signals: {' '.join(signals)}",
             f"cause (model output, {confirmation}): {_analysis_line(cause, _CAUSE_LIMIT) or 'not recorded'}",
             f"verifier: {_verdict_word(verdict)}",
             f"action: {action} -> {result if action != 'none' else 'none'}"]
    candidate_lines = []
    for rank, value in enumerate((cause_candidates or [])[:MAX_CAUSE_CANDIDATES]):
        if candidate := _analysis_line(value, _CAUSE_LIMIT):
            marker = _TOP_CANDIDATE_MARKER if rank == 0 else ""
            candidate_lines.append(f"- {marker}{candidate}")
    if candidate_lines:
        lines.extend([CAUSE_CANDIDATES_HEADING, *candidate_lines])
    steps = [x for x in (_analysis_line(s, 200) for s in steps or []) if x][:MAX_STEPS]
    if steps:
        lines.append(ANALYSIS_STEPS_HEADING)
        lines += [f"{i}. {step}" for i, step in enumerate(steps, 1)]
    if executed_plans:
        lines.extend([EXECUTED_PLANS_HEADING, *executed_plans])
    return "\n".join(lines) + "\n"


def _cause_text(candidate):
    return candidate.get("cause_ko") or candidate.get("cause")


def _cause_candidates(output) -> list[dict]:
    return [c for c in output.get("root_cause_candidates") or [] if isinstance(c, dict) and _cause_text(c)]


def analysis_document(s, inc, *, evaluation_epoch=False):
    """One past-analysis document for a finished incident with a cause, executed action or executed plan."""
    from sqlalchemy import select
    from .models import Action, AgentRun, RoutingDecision
    from .rag_ingest import Document

    evaluation = bool(inc.evaluation_run_id) or (isinstance(inc.fingerprint, str) and inc.fingerprint.startswith("eval/"))
    handoff = inc.handoff or {}
    act = s.scalars(select(Action).where(Action.incident_id == inc.id, Action.executed.is_(True))
                    .order_by(Action.id.desc())).first()
    runs = list(s.scalars(select(AgentRun).where(AgentRun.incident_id == inc.id, AgentRun.status == "succeeded")
                          .order_by(AgentRun.id)))
    analyses = [r for r in runs if r.role not in VERIFIER_ROLES and r.role != "router" and isinstance(r.output, dict)]
    verifiers = [r for r in runs if r.role in VERIFIER_ROLES and isinstance(r.output, dict)]
    candidates = _cause_candidates(handoff) or next(
        (rows for r in reversed(analyses) if (rows := _cause_candidates(r.output))), [])
    candidates = sorted(
        candidates, key=lambda c: c["confidence"] if isinstance(c.get("confidence"), (int, float)) else -1,
        reverse=True,
    )[:MAX_CAUSE_CANDIDATES]
    cause = _cause_text(candidates[0]) if candidates else None
    plans, plan_recovered = _executed_plan_lines(s, inc)
    if cause is None and act is None and not plans and not (evaluation and evaluation_epoch and analyses):
        return None
    steps = [x for x in handoff.get("recommended_steps") or [] if isinstance(x, str)]
    verdict = (handoff.get("verification") or {}).get("verdict") if isinstance(handoff.get("verification"), dict) else None
    # A standalone verifier run cannot be linked to the handoff's steps.
    if not verdict and not steps and verifiers:
        verdict = verifiers[-1].output.get("verdict")
    decision = s.scalars(select(RoutingDecision).where(RoutingDecision.incident_id == inc.id)
                         .order_by(RoutingDecision.id.desc())).first()
    tokens = handoff.get("signature")
    if not isinstance(tokens, list):
        cached = _OBSERVED_CACHE.get(inc.id)
        if cached is None:
            cached = (signature_from_evidence(s, inc),)
            _OBSERVED_CACHE[inc.id] = cached
        tokens = cached[0]
    tokens = [t for t in tokens if isinstance(t, str) and _SAFE_TOKEN.match(t)]
    stored_v2 = handoff.get("signature_v2")
    if "signature_v2" not in handoff:
        stored_v2 = analysis_signature(tokens, decision.features if decision else None)
    v2 = ([t for t in stored_v2 if isinstance(t, str) and _SAFE_TOKEN.fullmatch(t)]
          if isinstance(stored_v2, list) else [])
    observed = _observed_action(s, inc)
    confirmation = PLAN_RECOVERED if plan_recovered else confirmation_of(
        inc.status, observed.type if observed else None, observed is not None, handoff.get("workflow_status"))
    available_at = inc.closed_at or inc.updated_at
    epoch_meta = {"analysis_available_at": available_at.isoformat()} if evaluation and evaluation_epoch else {}
    text = analysis_memory_text(inc, signature_tokens=tokens, analysis_tokens=v2, confirmation=confirmation,
                                level=decision.level if decision else inc.severity_level, cause=cause, verdict=verdict,
                                action_type=act.type if act else None, action_status=act.status if act else None,
                                steps=steps, executed_plans=plans,
                                cause_candidates=[_cause_text(c) for c in candidates])
    return Document(key=f"analysis-{inc.id}.md", title=f"Past analysis {inc.id}",
                    kind="eval_memory" if evaluation else "past_incident", source=PAST_ANALYSIS, license="internal",
                    source_uri=f"incident://{inc.id}", incident_id=inc.id, text=text,
                    meta={**epoch_meta, "closed_at": inc.closed_at.isoformat() if inc.closed_at else None, "signature": tokens,
                          "analysis_signature": v2, "sig_version": 2, "confirmation": confirmation,
                          "memory_format": ANALYSIS_MEMORY_FORMAT,
                          "family": [inc.family_hint] if inc.family_hint else [],
                          "level": decision.level if decision else inc.severity_level,
                          "action_type": act.type if act else None,
                          "incident_updated_at": inc.updated_at.isoformat() if inc.updated_at else None})


def analysis_documents(s, *, limit: int = 100) -> list:
    """Past-analysis documents still missing or out of date, oldest incidents first, at most `limit` per call."""
    from sqlalchemy import func, select
    from .eval_corpus import RETIRED, eligible_incident, epoch_state, evaluation_incident, lock_corpus
    from .models import Incident, RagDocument, RemediationPlan
    from .rag_tuning import TERMINAL

    if not past_analysis_enabled(s):
        return []
    lock_corpus(s, write=True)
    epoch = epoch_state(s)
    frozen_keys = {entry["doc_key"] for entry in (epoch.get("manifest") or {}).get("documents", [])
                   if entry["kind"] == "eval_memory"}
    indexed = {row.incident_id: row for row in s.scalars(select(RagDocument).where(RagDocument.source == PAST_ANALYSIS))}
    out = []
    # Recovery may close the incident before the plan runner commits its final status.
    plan_update = (select(func.max(RemediationPlan.updated_at))
                   .where(RemediationPlan.incident_id == Incident.id)
                   .correlate(Incident).scalar_subquery())
    terminal = select(Incident, plan_update).where(Incident.status.in_(TERMINAL),
        ~evaluation_incident() | eligible_incident(epoch)).order_by(Incident.id)
    for inc, plan_stamp in s.execute(terminal):
        stamp = inc.updated_at.isoformat() if inc.updated_at else None
        plan_stamp = plan_stamp.isoformat() if plan_stamp else None
        row = indexed.get(inc.id)
        meta = (row.meta or {}) if row is not None else {}
        if row is not None and (RETIRED in meta or row.doc_key in frozen_keys):
            continue
        epoch_incident = bool(epoch) and (inc.evaluation_run_id is not None or inc.fingerprint.startswith("eval/"))
        if (_current_analysis_format(meta) and meta.get("incident_updated_at") == stamp
                and meta.get("plan_updated_at") == plan_stamp
                and (not epoch_incident or meta.get("analysis_available_at"))):
            continue
        if _ANALYSIS_SKIP.get(inc.id) == (stamp, plan_stamp) and not epoch_incident:
            continue
        doc = analysis_document(s, inc, evaluation_epoch=epoch_incident)
        if doc is None:
            _ANALYSIS_SKIP[inc.id] = (stamp, plan_stamp)
            continue
        doc.meta["plan_updated_at"] = plan_stamp
        if row is not None and row.version_hash == doc.version_hash:
            row.meta = doc.meta          # same text: refresh the stamp so the next pass skips it
            continue
        out.append(doc)
        if len(out) >= limit:
            break
    return out


def analysis_status(s) -> dict:
    """Read-only counts of past-analysis documents by kind and confirmation, against the eligible incidents."""
    from collections import Counter
    from sqlalchemy import func, select
    from .models import Incident, RagChunk, RagDocument
    from .rag_tuning import TERMINAL

    docs = list(s.scalars(select(RagDocument).where(RagDocument.source == PAST_ANALYSIS)))
    active = set(s.scalars(select(RagChunk.doc).where(RagChunk.retired_at.is_(None)).distinct()))
    by = Counter((d.kind, (d.meta or {}).get("confirmation")) for d in docs)
    terminal = s.scalar(select(func.count()).select_from(Incident)
                        .where(Incident.status.in_(TERMINAL)))
    return {"documents": len(docs), "with_active_chunks": sum(1 for d in docs if d.doc_key in active),
            "by_kind_confirmation": {f"{k}/{c}": n for (k, c), n in sorted(by.items(), key=str)},
            "terminal_incidents": terminal, "enabled": past_analysis_enabled(s)}
