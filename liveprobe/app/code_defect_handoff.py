"""Bind the plan-loop candidate to observed, digest-pinned code evidence."""
import json
import re
from dataclasses import fields
from sqlalchemy import select

from .application.safety import scrub, sha
from .application.source_proof import registered_manifest, same_manifest
from .models import AgentRun, Evidence, WorkflowRun
from .redact import redact, redact_obj


def frozen_application_evidence(session, incident):
    """Use Core's analysis checkpoint and evidence labels in the code-action reservation."""
    from .evidence import Bundle, EvidenceItem, compact_summary
    from .remediation_plans import PlanService

    frozen = PlanService._analysis_collection(session, incident)
    if not frozen:
        return {}
    bundle = Bundle(**{field.name: frozen[field.name] for field in fields(Bundle)
                       if field.name != 'items' and field.name in frozen})
    bundle.items = [EvidenceItem(item['source'], item.get('target'), item.get('payload'), item.get('error'))
                    for item in frozen.get('items', []) if item.get('source')]
    summary = compact_summary(bundle)
    priority = ('E8_code_refs', 'E7_error_logs', 'E1_deployment', 'E5_recent_events', 'E12_source')
    refs = [ref for ref in dict.fromkeys((*priority, *summary))
            if re.fullmatch(r'E\d+_\w+', ref) and summary.get(ref)
            and (ref != 'E8_code_refs' or bundle.code_refs)]
    return {f'core:{ref}': scrub(json.dumps(summary[ref], ensure_ascii=False))[:2000] for ref in refs[:12]}


def candidate_digest(candidate):
    full = redact_obj({key: value for key, value in candidate.items() if key != 'verifier'})
    refs = full.pop('evidence_refs', None) or []
    return sha({'candidate': full, 'evidence_refs': sorted({ref.strip() for ref in refs if isinstance(ref, str)})})


def reviewed_candidate(run_id, index, candidate):
    return {'agent_run_id': run_id, 'index': index, 'sha256': candidate_digest(candidate)}


def verifier_refusal(session, incident, candidate):
    handoff = incident.handoff or {}
    marker = handoff.get('code_cause_verification') or {}
    latest = session.scalar(select(AgentRun).where(
        AgentRun.incident_id == incident.id,
        AgentRun.role.in_(('group_verifier', 'result_verifier')),
    ).order_by(AgentRun.id.desc()).limit(1))
    workflow = session.get(WorkflowRun, marker['workflow_run_id']) if marker.get('workflow_run_id') else None
    if latest is None or (workflow is not None and latest.created_at < workflow.created_at):
        return 'independent_verifier_missing'
    output = latest.output or {}
    if latest.status != 'succeeded' or output.get('_acceptance_rejected'):
        return 'independent_verifier_failed'
    if output.get('verdict') != 'supported':
        return ('independent_verifier_contradicted' if output.get('verdict') == 'contradicted'
                else 'independent_verifier_insufficient')
    verification = handoff.get('verification') or {}
    matching = [row for row in verification.get('reviewed_candidates', [])
                if row.get('sha256') == candidate.get('candidate_sha256')]
    if len(matching) != 1:
        return 'code_candidate_identity_mismatch'
    binding = matching[0]
    if binding.get('agent_run_id') != latest.id:
        return 'code_candidate_verifier_run_mismatch'
    index = binding.get('index')
    if type(index) is not int or index < 0:
        return 'code_candidate_identity_mismatch'
    checks = [row for row in output.get('candidate_verdicts') or [] if row.get('index') == index]
    if verification.get('verdict') != 'supported' or len(checks) != 1 or checks[0].get('verdict') != 'supported':
        return 'code_candidate_not_verified'
    return None


def _frame_location(frame):
    return frame.get('file'), frame.get('line'), frame.get('symbol')


def _stack_quotes(candidate, verification):
    from .agent_groups import _norm

    quotes = [quote for quote in candidate.get('verified_quotes') or [] if quote.get('ref') == 'E8_code_refs']
    if any('supports' in quote for quote in quotes):
        cause = _norm(candidate.get('cause') or '')
        return [quote for quote in quotes if _norm(quote.get('supports') or '') == cause]
    # Older group summaries attached all quotes for a shared ref. Their claim rows
    # retain which candidate each quote actually supports.
    claims = verification.get('claims') or []
    if claims:
        own = [claim for claim in claims if claim.get('candidate_source') == 'own'
               and claim.get('cause') == candidate.get('cause')
               and claim.get('evidence_refs') == candidate.get('evidence_refs')]
        if len(own) != 1:
            return []
        return [quote for quote in own[0].get('quotes') or []
                if quote.get('ref') == 'E8_code_refs' and quote.get('verified') is True]
    return quotes


def _cited_stack_frames(code, citations):
    from .agent_groups import _norm

    exceptions = code.get('exceptions') or []
    stacks = exceptions or [{'frames': [frame]} for frame in code.get('frames') or []]
    quotes = {_norm(quote.get('quote') or '') for quote in citations}
    if not quotes:
        # A legacy source-only citation can resolve to a single unambiguous frame.
        frames = (stacks[0].get('frames') or []) if len(stacks) == 1 else []
        return frames if len(frames) == 1 else []

    matches = []
    for quote in quotes:
        cited = {}
        for index, stack in enumerate(stacks):
            frames = stack.get('frames') or []
            locations = [{key: frame[key] for key in ('file', 'line', 'symbol', 'language') if key in frame}
                         for frame in frames]
            text = _norm(json.dumps({**stack, 'frames': locations}, ensure_ascii=False))
            if len(quote) >= 4 and quote in text:
                direct = []
                for frame, location in zip(frames, locations):
                    file, line, _ = _frame_location(frame)
                    if quote in _norm(json.dumps(location, ensure_ascii=False)) or (
                            isinstance(file, str) and type(line) is int and re.search(
                                rf'(?<![\w/.-]){re.escape(_norm(file))}(?:,line\s+|:){line}\b', quote)):
                        direct.append(frame)
                cited[index] = direct
        if not cited:
            return []
        matches.append(cited)

    # An exception-specific quote can disambiguate a location shared with another exception.
    common = set.intersection(*(set(match) for match in matches))
    if len(common) == 1:
        indexes = common
    elif all(len(match) == 1 for match in matches):
        indexes = set().union(*matches)
    else:
        return []
    selected = []
    for index in sorted(indexes):
        direct = [frame for match in matches for frame in match.get(index, [])]
        for frame in direct or stacks[index].get('frames') or []:
            if frame not in selected:
                selected.append(frame)
    return selected


SOURCE_REFS = frozenset({'E12', 'E12_source'})
PROPERTIES_FILE = re.compile(r'src/main/resources/[^/]+\.properties')


def located_retry_rows(section):
    """A receipt-verified, digest-pinned caller's retry rows that name their properties file, line and excerpt."""
    if not isinstance(section, dict) or section.get('source') != 'receipt_verified':
        return []
    image = section.get('image')
    if not isinstance(image, str) or '@sha256:' not in image:
        return []
    return [row for row in section.get('retry_settings') or []
            if isinstance(row, dict) and isinstance(row.get('file'), str) and PROPERTIES_FILE.fullmatch(row['file'])
            and type(row.get('line')) is int and row['line'] > 0 and isinstance(row.get('excerpt'), list)
            and row['excerpt'] and all(isinstance(line, str) and line.strip() for line in row['excerpt'])]


def _other_code_refs(refs):
    return 'E8_code_refs' in refs or any(re.fullmatch(r'E\d+_investigation', ref) for ref in refs)


def _cause_names(candidate, name):
    """The candidate's own cause (either language) names this workload as a whole word, not as part of another name."""
    cause = ' '.join(str(candidate.get(field) or '') for field in ('cause', 'cause_ko'))
    return bool(re.search(rf'(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])', cause, re.IGNORECASE))


def code_target(analysis, candidate):
    """The caller whose own source a candidate cites, or None for the incident's workload.

    Until closing-78 only a source-only candidate could name a caller. Since the caller's log is collected
    (closing-76) analysts cite the source together with that log, so other non-code references are allowed.

    Each verified E12 quote is matched order-independently (comma-separated fragments, since stored JSON may
    render its keys in another order) against the incident workload's source view and every caller view with
    located retry rows, each under its own key (`workload`, `callers.<name>`). Quotes that hit several sections
    are neutral. The target is caller X only when every quote that hits exactly one section hits X, and at least
    one of them lies inside one of X's located retry rows: a name, digest or env value alone never selects X.
    """
    from .agent_groups import _norm

    refs = {ref.strip() for ref in candidate.get('evidence_refs') or [] if isinstance(ref, str)}
    # Closing-78: evidence that is no code reference (the caller's log, metrics, findings) may stand next to the
    # source. Another code reference of the candidate's own (stack frames, an investigation) still gives no target.
    if not refs & SOURCE_REFS or _other_code_refs(refs):
        return None
    view = (analysis or {}).get('source_view') or {}
    texts, rows = {}, {}
    for name, section in (view.get('callers') or {}).items():
        if not isinstance(name, str) or not isinstance(section, dict):
            continue
        # Every caller counts for uniqueness; only a caller with located rows can be the target (review round 2).
        texts[('caller', name)] = _norm(json.dumps({'callers': {name: section}}, ensure_ascii=False))
        if located := located_retry_rows(section):
            rows[name] = [_norm(json.dumps(row, ensure_ascii=False)) for row in located]
    if not rows:
        return None
    if isinstance(view.get('workload'), dict):
        texts[('workload', None)] = _norm(json.dumps({'workload': view['workload']}, ensure_ascii=False))
    quotes = [quote for quote in candidate.get('verified_quotes') or []
              if isinstance(quote, dict) and quote.get('ref') in SOURCE_REFS]
    if any('supports' in quote for quote in quotes):
        cause = _norm(candidate.get('cause') or '')
        quotes = [quote for quote in quotes if _norm(quote.get('supports') or '') == cause]
    unique, row_hits = set(), set()
    for quote in quotes:
        text = _norm(str(quote.get('quote') or ''))
        fragments = [fragment.strip() for fragment in text.split(',') if fragment.strip()]
        if len(text) < 4 or not fragments:
            continue
        matched = [key for key, body in texts.items() if all(fragment in body for fragment in fragments)]
        if len(matched) != 1:
            continue
        unique.add(matched[0])
        kind, name = matched[0]
        if kind == 'caller' and any(all(fragment in row for fragment in fragments) for row in rows.get(name, ())):
            row_hits.add(name)
    if len(unique) != 1:
        return None
    (kind, name), = unique
    if kind != 'caller' or name not in row_hits:
        return None
    # Closing-78: a candidate that is not source-only must name the caller in its own cause. A capacity candidate
    # that quotes the caller's rows as context is not moved to the caller. Source-only candidates are as before.
    return name if refs <= SOURCE_REFS or _cause_names(candidate, name) else None


FINDING_REFS = frozenset({'E10', 'E10_findings'})
CALLER_RETRY_FINDING = 'caller_retry_without_backoff'


def cites_caller_retry_finding(candidate):
    """Closing-78: the candidate has a verified quote of LiveProbe's own caller-retry finding."""
    return any(isinstance(quote, dict) and quote.get('ref') in FINDING_REFS
               and CALLER_RETRY_FINDING in str(quote.get('quote') or '')
               for quote in candidate.get('verified_quotes') or [])


def finding_target(analysis, candidate):
    """Closing-78: the caller whose retry configuration a candidate cites through the caller-retry finding, or None.

    The deterministic finding `{"kind": "caller_retry_without_backoff", "caller": X, "setting": S, ...}` is derived
    from caller X's retry rows in the source view (source_analysis.source_findings). An analyst can cite that
    configuration through the finding (E10), next to other evidence such as the caller's log, instead of through E12
    alone; `code_target` then returns None because the candidate is not source-only, and the only way to change the
    caller's retries (a code action on the caller) stays closed. The finding counts as the citation of X's rows when
    all of these hold:
    - the candidate cites E10 and no code reference of its own (E12, E8_code_refs or an investigation);
    - a verified E10 quote carries the finding kind with a caller name, and all such quotes name the same caller;
    - that caller's section is receipt-verified and digest-pinned with located retry rows, and every setting such a
      quote carries is the setting of one of those rows;
    - the candidate's own cause names that caller.
    """
    from .agent_groups import _norm

    refs = {ref.strip() for ref in candidate.get('evidence_refs') or [] if isinstance(ref, str)}
    if not refs & FINDING_REFS or refs & SOURCE_REFS or _other_code_refs(refs):
        return None
    quotes = [quote for quote in candidate.get('verified_quotes') or []
              if isinstance(quote, dict) and quote.get('ref') in FINDING_REFS]
    if any('supports' in quote for quote in quotes):
        cause = _norm(candidate.get('cause') or '')
        quotes = [quote for quote in quotes if _norm(quote.get('supports') or '') == cause]
    named = set()
    for quote in quotes:
        text = _norm(str(quote.get('quote') or ''))
        caller = re.search(r'(?:^|[,:])caller:([^,:]+)', text)
        if f'kind:{CALLER_RETRY_FINDING}' not in text or not caller:
            continue
        setting = re.search(r'(?:^|[,:])setting:([^,:]+)', text)
        named.add((caller.group(1).strip(), setting.group(1).strip() if setting else None))
    if len({name for name, _ in named}) != 1:
        return None
    key = next(iter(named))[0]
    callers = ((analysis or {}).get('source_view') or {}).get('callers') or {}
    matches = [name for name in callers if isinstance(name, str) and _norm(name) == key]
    if len(matches) != 1:
        return None
    rows = located_retry_rows(callers[matches[0]])
    settings = {_norm(str(row.get('setting') or '')) for row in rows}
    if not rows or any(setting is not None and setting not in settings for _, setting in named):
        return None
    return matches[0] if _cause_names(candidate, matches[0]) else None


CONNECTION_LEAK_FINDING = 'source_connection_leak'
LEAK_EXITS = 'exits_without_close'  # A field that only the connection-leak finding (and its leak row) has.
QUOTE_LIMIT = 160  # agent_groups.check_citations keeps this much of a verified quote; a longer quote is cut.
# Types any method may throw: naming one of them in a cause does not name a particular leak row.
STANDARD_THROWN = frozenset({
    'Exception', 'RuntimeException', 'Error', 'Throwable', 'IllegalStateException', 'IllegalArgumentException',
    'NullPointerException', 'UnsupportedOperationException', 'IOException', 'UncheckedIOException', 'SQLException',
    'TimeoutException', 'InterruptedException'})


def _leak_marker(text):
    return CONNECTION_LEAK_FINDING in text or LEAK_EXITS in text


def cites_connection_leak_finding(candidate):
    """Closing-79: the candidate has a verified quote of LiveProbe's own connection-leak finding, whole or in part."""
    return any(isinstance(quote, dict) and quote.get('ref') in FINDING_REFS
               and _leak_marker(str(quote.get('quote') or ''))
               for quote in candidate.get('verified_quotes') or [])


def located_leak_rows(section):
    """A receipt-verified, digest-pinned workload's leak rows that name a code file, a line and an excerpt.

    The same rows `PlanService._code_defect_facts` accepts as `E12_source` grounds.
    """
    from pathlib import PurePosixPath
    from .remediation_plans import CODE_FILE_SUFFIXES

    if not isinstance(section, dict) or section.get('source') != 'receipt_verified':
        return []
    image = section.get('image')
    if not isinstance(image, str) or '@sha256:' not in image:
        return []
    return [row for row in section.get('connection_leaks') or []
            if isinstance(row, dict) and isinstance(row.get('file'), str)
            and PurePosixPath(row['file']).suffix.lower() in CODE_FILE_SUFFIXES
            and type(row.get('line')) is int and row['line'] > 0 and isinstance(row.get('excerpt'), list)
            and any(isinstance(line, str) and line.strip() for line in row['excerpt'])]


def _row_exits(row):
    from .agent_groups import _norm

    return [text for text in (_norm(str(item)) for item in row.get(LEAK_EXITS) or [] if isinstance(item, str)) if text]


def _quoted_leak_rows(quote, rows):
    """The located leak rows one verified quote of the leak finding identifies.

    Analysts quote the finding whole or in part, so a quote names any of file, method, line and the exits (seen
    2026-12-15: `"method": "<name>", "line": <n>, "exits_without_close": ["throw new ..."]`, without kind or file).
    Returns the rows that agree with every field the quote names; [] when the quote names none (a marker alone);
    None when it names a file, method, line or exit that no located row has, or fields that no single row has.
    A quoted exit must equal an exit of the row: `throw new BusyTimeout` is not the row's `throw new Busy`.
    """
    from .agent_groups import _norm

    text = _norm(quote)
    if len(quote) >= QUOTE_LIMIT and ',' in text:
        text = text.rsplit(',', 1)[0]  # The stored quote was cut: its last field may be a partial value.
    # A field follows the start, a comma, or the colon of a wrapper key (`{"findings": [{"file": ...`).
    files = {value.strip() for value in re.findall(r'(?:^|[,:])file:([^,:]+)', text)}
    methods = {value.strip() for value in re.findall(r'(?:^|[,:])method:([^,:]+)', text)}
    lines = {int(value) for value in re.findall(r'(?:^|[,:])line:(\d+)(?!\d)', text)}
    exits = {piece.strip() for segment in re.findall(rf'{LEAK_EXITS}:(.*?)(?=,[a-z_]+:|$)', text)
             for piece in segment.split(',') if piece.strip()}
    if not (files or methods or lines or exits):
        return []
    if (not files <= {_norm(row['file']) for row in rows} or not lines <= {row['line'] for row in rows}
            or not methods <= {_norm(str(row.get('method') or '')) for row in rows}):
        return None
    matched = [row for row in rows
               if (not files or _norm(row['file']) in files) and (not lines or row['line'] in lines)
               and (not methods or _norm(str(row.get('method') or '')) in methods)
               and exits <= {piece.strip() for own in _row_exits(row) for piece in own.split(',')}]
    return matched or None


def _one_word(name):
    """A name that is also an ordinary word: no inner capital, digit or underscore (`Store`, `store`, `HTTP`)."""
    return re.fullmatch(r'[A-Za-z][a-z]*|[A-Z]+', name) is not None


def _cause_names_leak(candidate, row):
    """The candidate's own cause names the leak row: its class (the file's stem) or a type the row's exits throw.

    Names are matched as whole identifiers and with their case. Two kinds of name do not tie a cause to a row:
    - a one-word class name is also an ordinary word ("Store capacity is too small"), so it counts only when the
      cause writes it as code (`Store.load`, `Store#load`, `Store::load`, `Store.java`);
    - a one-word thrown type, and a type any method may throw (`RuntimeException`), name no particular row.
    """
    from pathlib import PurePosixPath

    cause = ' '.join(str(candidate.get(field) or '') for field in ('cause', 'cause_ko'))

    def named(name, as_code=False):
        tail = r'(?:\.|#|::)[A-Za-z_]' if as_code else r'(?![A-Za-z0-9_])'
        return len(name) >= 4 and re.search(rf'(?<![A-Za-z0-9_]){re.escape(name)}{tail}', cause) is not None

    stem = PurePosixPath(row['file']).stem
    if named(stem, as_code=_one_word(stem)):
        return True
    for item in row.get(LEAK_EXITS) or []:
        if isinstance(item, str) and (thrown := re.fullmatch(r'throw new ([A-Za-z_][A-Za-z0-9_.]*)', item.strip())):
            name = thrown.group(1).rsplit('.', 1)[-1]
            if name not in STANDARD_THROWN and not _one_word(name) and named(name):
                return True
    return False


def leak_finding_rows(analysis, candidate):
    """Closing-79: the workload's located leak rows a candidate cites through the connection-leak finding, or [].

    The deterministic finding `{"kind": "source_connection_leak", "file", "method", "line", "exits_without_close"}`
    is derived from the workload's own `connection_leaks` rows in the source view (source_analysis.source_findings).
    Analysts cite the same leak through E12 in one run and through the finding (E10) in another; citing the finding
    is citing those rows. The finding counts as the citation of the rows when all of these hold:
    - the candidate cites E10 and no code reference of its own (E12, E8_code_refs or an investigation);
    - the workload section is receipt-verified and digest-pinned and has located leak rows (code file, positive
      line, non-empty excerpt);
    - at least one verified E10 quote is a quote of the leak finding (it carries the finding kind or the
      `exits_without_close` field) and identifies a located row; every such quote names only values of located rows
      (a quote that names anything else closes the route);
    - the candidate's own cause names an identified row (its class or a type its exits throw). Verified E10 quotes
      carry no `supports` and are shared by every candidate that cites E10, so the cause is what ties a row to this
      candidate: a caller-retry candidate that cites E10 next to a leak candidate is not grounded on the leak rows.
    """
    from .agent_groups import _norm

    refs = {ref.strip() for ref in candidate.get('evidence_refs') or [] if isinstance(ref, str)}
    if not refs & FINDING_REFS or refs & SOURCE_REFS or _other_code_refs(refs):
        return []
    rows = located_leak_rows(((analysis or {}).get('source_view') or {}).get('workload'))
    if not rows:
        return []
    quotes = [quote for quote in candidate.get('verified_quotes') or []
              if isinstance(quote, dict) and quote.get('ref') in FINDING_REFS]
    if any('supports' in quote for quote in quotes):
        cause = _norm(candidate.get('cause') or '')
        quotes = [quote for quote in quotes if _norm(quote.get('supports') or '') == cause]
    cited = []
    for quote in quotes:
        raw = str(quote.get('quote') or '')
        if not _leak_marker(raw):
            continue
        matched = _quoted_leak_rows(raw, rows)
        if matched is None:
            return []
        cited.extend(row for row in matched if row not in cited)
    return [row for row in cited if _cause_names_leak(candidate, row)]


def handoff_evidence(session, incident, candidate, profile, *, declared_frames=None):
    from .remediation_plans import PlanService

    analysis = PlanService._analysis_collection(session, incident)
    target = candidate.get('target_workload')
    if target:
        # The defect is in a caller's own configuration: pin to that caller's running image (profile is its own).
        workload = ((analysis.get('source_view') or {}).get('callers') or {}).get(target) or {}
    else:
        workload = (analysis.get('source_view') or {}).get('workload') or {}
    repository = profile.get('image_repository')
    if not repository:
        return None, None, 'running_source_digest_unobserved'
    try:
        image = registered_manifest(workload.get('image'), repository)
    except (ValueError, TypeError):
        return None, None, 'running_source_digest_unobserved'
    latest_source = session.scalar(select(Evidence).where(
        Evidence.incident_id == incident.id, Evidence.source == 'source',
        Evidence.target == f'{incident.namespace}/{incident.workload}', Evidence.error.is_(None),
    ).order_by(Evidence.id.desc()).limit(1))
    latest_payload = latest_source.payload if latest_source and isinstance(latest_source.payload, dict) else {}
    latest_section = (((latest_payload.get('callers') or {}).get(target) if target else latest_payload.get('workload'))
                      or {})
    latest_image = latest_section.get('image') if isinstance(latest_section, dict) else None
    if latest_image and not same_manifest(latest_image, image, repository):
        return None, None, 'running_source_digest_changed'
    if target and latest_source is not None and not latest_image:
        # A newer source reading that no longer shows this caller cannot confirm its running image.
        return None, None, 'running_source_digest_changed'
    refs = set(candidate['evidence_refs'])
    if declared_frames is not None and 'E8_code_refs' not in refs:
        return None, None, 'code_evidence_not_pinned_to_running_image'
    if target:
        rows = located_retry_rows(workload)
        if refs - SOURCE_REFS or not rows:
            return None, None, 'code_evidence_not_pinned_to_running_image'
    from .k8s import parse_ts

    ids_by_source = {}
    for item in analysis.get('items', []):
        if item.get('source') not in ('code_refs', 'source') or item.get('error'):
            continue
        if stamp := parse_ts(item.get('collected_at')):
            evidence_id = session.scalar(select(Evidence.id).where(
                Evidence.incident_id == incident.id, Evidence.source == item['source'],
                Evidence.target == item.get('target'), Evidence.collected_at == stamp,
            ).order_by(Evidence.id.desc()).limit(1))
            if evidence_id:
                ids_by_source[item['source']] = evidence_id
    locations = []
    if 'E8_code_refs' in refs:
        handoff = incident.handoff or {}
        roots = [root for root in handoff.get('root_cause_candidates') or []
                 if isinstance(root, dict) and candidate_digest(root) == candidate.get('candidate_sha256')]
        frames = (_cited_stack_frames(analysis.get('code_refs') or {},
                                      _stack_quotes(roots[0], handoff.get('verification') or {}))
                  if len(roots) == 1 else [])
        if declared_frames is not None:
            declared = {_frame_location(frame) for frame in declared_frames}
            if any(not same_manifest(frame.get('image'), image, repository) for frame in frames):
                return None, None, 'code_evidence_not_pinned_to_running_image'
            frames = [frame for frame in frames if _frame_location(frame) in declared]
            if {_frame_location(frame) for frame in frames} != declared:
                frames = []
        if not frames:
            return None, None, 'code_evidence_not_pinned_to_running_image'
        ref = 'E8_code_refs' + (f" (evidence {ids_by_source['code_refs']})" if 'code_refs' in ids_by_source else '')
        locations.extend((ref, frame, frame.get('image')) for frame in frames)
    if target:
        ref = 'E12_source' + (f" (evidence {ids_by_source['source']})" if 'source' in ids_by_source else '')
        locations.extend((ref, row, image) for row in rows)
    elif 'E12_source' in refs and workload.get('source') == 'receipt_verified':
        ref = 'E12_source' + (f" (evidence {ids_by_source['source']})" if 'source' in ids_by_source else '')
        locations.extend((ref, leak, image) for leak in workload.get('connection_leaks', []))
    ids = [x['evidence_id'] for x in (incident.handoff or {}).get('investigations', [])
           if x.get('evidence_id')] if not target else []
    for row in session.scalars(select(Evidence).where(
            Evidence.incident_id == incident.id, Evidence.id.in_(ids),
            Evidence.source == 'investigation', Evidence.error.is_(None))):
        payload = row.payload or {}
        if payload.get('ref') in refs:
            snapshot = (payload.get('findings') or {}).get('source_snapshot') or {}
            locations.extend((f"{payload['ref']} (evidence {row.id})", item, snapshot.get('image'))
                             for item in snapshot.get('findings', []))
    cited = []
    for ref, item, pin in locations:
        if not pin or not same_manifest(pin, image, repository):
            return None, None, 'code_evidence_not_pinned_to_running_image'
        path, line = item.get('file'), item.get('line')
        if not isinstance(path, str) or type(line) is not int or line <= 0:
            continue
        excerpt = item.get('excerpt') or item.get('symbol') or ''
        if isinstance(excerpt, list):
            excerpt = '\n'.join(str(value) for value in excerpt)
        cited.append(f'{ref}: {path[:240]}:{line}\n{str(excerpt)[:500]}')
    if not cited:
        return None, None, 'code_evidence_not_pinned_to_running_image'
    return scrub(redact('\n'.join([candidate['candidate'], *cited[:5]])))[:3900], image, None


def pin_observed_frames(code, source):
    from .k8s import parse_ts

    frames = []
    for exception in code.get('exceptions', []):
        origin = exception.pop('_origin', None) or {}
        labels = json.loads(origin.get('stream') or '{}')
        run = source.get('running_containers', {}).get(labels.get('pod')) or {}
        started, observed = parse_ts(run.get('started_at')), parse_ts(run.get('observed_at'))
        first, last = origin.get('started_at'), origin.get('ended_at')
        pinned = (source.get('source') == 'receipt_verified' and started and observed
                  and type(first) in (int, float) and type(last) in (int, float)
                  and started.timestamp() <= first <= last <= observed.timestamp()
                  and labels.get('container') == source.get('container')
                  and labels.get('namespace') == run.get('namespace')
                  and all(labels.get(key) in (None, run.get('uid')) for key in ('pod_uid', 'podUid')))
        exception['frames'] = [{**frame, **({'image': source['image']} if pinned else {})}
                               for frame in exception.get('frames', [])]
        for frame in exception['frames']:
            if frame not in frames:
                frames.append(frame)
    code['frames'] = frames
