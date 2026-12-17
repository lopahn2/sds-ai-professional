// 단계 카드 브리핑 스택의 화면 조각. 계산은 stageBrief.ts가 하고 여기서는 그리기만 한다.
import { useEffect, useId, useState, type ReactNode } from 'react';
import type { BriefStep, CallRow, Lineage, StageBrief, StageEvidenceVerdict } from './stageBrief';
import type { ClaimTable, EvidenceDigest, EvidenceFinding } from './api';
import type { EvidenceSummary } from './evidenceGroups';
import type { Goal } from './stageGoals';
import { LEGACY_KO, type ReadingView } from './readingText';

const GOAL_MARK: Record<Goal['state'], string> = { ok: '충족', fail: '미충족', working: '진행 중', open: '확인 전' };

export function ModelTags({ models }: { models: string[] }) {
  if (!models.length) return null;
  return <ul className="stage-models" aria-label="호출한 모델">{models.map(m => <li key={m} className="model-tag">{m}</li>)}</ul>;
}

export function Reading({ view, className }: { view: ReadingView; className?: string }) {
  if (!view) return null;
  if ('text' in view) return <p className={className}>{view.text}</p>;
  return <p className={`reading-note${view.note === LEGACY_KO ? ' is-legacy' : ''}${className ? ' ' + className : ''}`}>{view.note}</p>;
}

export function LineageLine({ rows, more, onSelect }: { rows: Lineage[]; more: number; onSelect?: (id: string) => void }) {
  if (!rows.length) return null;
  return <div className="stage-lineage" aria-label="이어받은 판단">{rows.map(r =>
    <button type="button" key={r.source + r.text} className="stage-lineage-row" disabled={!onSelect || r.label === '운영자'} onClick={() => onSelect?.(r.source)}>
      <span className="stage-lineage-kicker">이어받음</span><b>{r.label}</b><span>{r.text}</span>
    </button>)}{more > 0 && <span className="stage-lineage-more">외 {more}</span>}</div>;
}

export function GoalList({ goals }: { goals: Goal[] }) {
  if (!goals.length) return null;
  return <ul className="stage-goals" aria-label="목표 점검">{goals.map(g =>
    <li key={g.key} className={`is-${g.state}`}><span className="goal-mark" aria-hidden="true" /><span><span className="goal-label">{g.label}</span>
      <span className="sr-only"> · {GOAL_MARK[g.state]}</span>{g.detail && <small>{g.detail}</small>}</span></li>)}</ul>;
}

const VERDICT_TONE: Record<StageEvidenceVerdict['state'], string> = { fault_observed: 'danger', currently_healthy: 'ok', insufficient: 'warn', not_determined: 'warn' };

function RefChips({ refs }: { refs: string[] }) {
  return refs.length ? <span className="ref-chips">{refs.map(r => <span key={r} className="ref-chip">{r}</span>)}</span> : null;
}

/** 근거 수집: the verdict, the rule findings as a checklist and the cited situation summary. */
export function EvidenceSituation({ verdict, checklist, summary }: { verdict: StageEvidenceVerdict | null; checklist: EvidenceFinding[]; summary: EvidenceDigest | null }) {
  if (!verdict && !checklist.length && !summary) return null;
  return <div className="evidence-situation">
    {verdict && <p className={`evidence-verdict is-${VERDICT_TONE[verdict.state]}`}><span className="evidence-verdict-label">현재 상황 · {verdict.label_ko}</span>{verdict.detail_ko}</p>}
    {checklist.length > 0 && <ul className="stage-checklist" aria-label="규칙 분석 결과">{checklist.map(f =>
      <li key={`${f.kind}:${f.refs.join(',')}:${f.detail_ko}`} className={`is-${f.severity}`}><span className="check-mark" aria-hidden="true" />
        <span><b>{f.label_ko}</b><small>{f.detail_ko}</small><RefChips refs={f.refs.map((ref, index) => f.refs_ko?.[index] ? `${ref} · ${f.refs_ko[index]}` : ref)} /></span></li>)}</ul>}
    {summary?.state === 'ready' && <section className="stage-summary" aria-label="AI 상황 요약"><h3>AI 상황 요약</h3>
      <ol>{summary.lines.map((l, i) => <li key={i}><span>{l.text_ko}</span><RefChips refs={l.refs_ko.length ? l.refs_ko : l.refs} /></li>)}</ol></section>}
    {summary?.state === 'pending' && <p className="reading-note">AI 상황 요약 정리 중</p>}
  </div>;
}

/** 대응 경로 결정: every step as one short line; a step not yet decided reads as pending. */
export function DecisionSteps({ steps }: { steps: BriefStep[] }) {
  if (!steps.length) return null;
  return <ol className="stage-steps" aria-label="판단 단계">{steps.map(st =>
    <li key={st.key} className={st.done ? 'is-done' : st.failed ? 'is-failed' : st.running ? 'is-running' : 'is-pending'}>
      <span className="step-mark" aria-hidden="true" /><span><b>{st.title}</b><span className="step-detail">{st.done || st.failed || st.notRun ? st.detail : st.running ? `진행 중 · ${st.detail}` : '대기'}</span>
        {st.items.length > 0 && <ul className="step-items">{st.items.map(it => <li key={it}>{it}</li>)}</ul>}
        {st.image && <StepScreenshot path={st.image} title={st.title} />}</span></li>)}</ol>;
}


function StepScreenshot({ path, title }: { path: string; title: string }) {
  const [image, setImage] = useState<{ path: string; url: string } | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    let url: string | null = null;
    async function load() {
      try {
        const response = await fetch(path, {credentials: 'same-origin', signal: controller.signal,
          headers: {'X-LiveProbe-Client': 'dashboard'}});
        if (!response.ok || response.headers.get('Content-Type')?.split(';')[0] !== 'image/png') throw new Error();
        const blob = await response.blob();
        if (controller.signal.aborted) return;
        url = URL.createObjectURL(blob);
        setImage({ path, url });
      } catch {
        if (!controller.signal.aborted) setFailed(path);
      }
    }
    void load();
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [path]);
  if (failed === path) return <small className="step-detail">화면을 불러오지 못했습니다.</small>;
  if (image?.path !== path) return null;
  return <a className="step-shot" href={image.url} target="_blank" rel="noopener noreferrer">
    <img src={image.url} alt={`${title} 화면`} loading="lazy" onError={() => setFailed(path)} />
  </a>;
}

const claimKey = (row: ClaimTable['rows'][number], position: number) => {
  const recorded = row as typeof row & { call_id?: string; agent_run_id?: number; candidate_source?: string };
  return `${recorded.call_id ?? recorded.agent_run_id ?? position}/${recorded.candidate_source ?? ''}/${row.index}`;
};

const CLAIM_TONE: Record<string, string> = { supported: 'ok', refuted: 'danger', unconfirmed: 'warn' };
/** 독립 검증: one row per cause claim with the verdict and the excerpts checked against the source. */
export function ClaimRows({ claims }: { claims: ClaimTable | null }) {
  if (!claims || !claims.rows.length) return null;
  return <div className="claim-table" role="table" aria-label="주장별 대조표">
    <div className="claim-head" role="row"><span role="columnheader">원인 주장</span><span role="columnheader">판정</span><span role="columnheader">원문 대조</span></div>
    {claims.rows.map((r, i) => <div key={claimKey(r, i)} className="claim-row" role="row">
      <span role="cell" className="claim-cause">{r.cause_ko ?? r.cause_raw}{typeof r.confidence === 'number' && <small> · 신뢰도 {Math.round(r.confidence * 100)}%</small>}</span>
      <span role="cell"><span className={`badge stage-badge is-${CLAIM_TONE[r.verdict] ?? 'muted'}`}>{r.verdict_ko}</span>{r.accepted && <small> 수락</small>}</span>
      <span role="cell">{r.quotes.length ? `원문과 일치 ${r.quotes.length}건` : '일치한 원문 없음'}</span>
    </div>)}
    {(claims.forged.length > 0 || claims.unknown_refs.length > 0) && <p className="claim-warning">
      {claims.forged.length > 0 && `원문에 없는 인용 ${claims.forged.length}건`}{claims.forged.length > 0 && claims.unknown_refs.length > 0 && ' · '}
      {claims.unknown_refs.length > 0 && `수집되지 않은 근거 참조 ${claims.unknown_refs.length}건`}</p>}
  </div>;
}

/** The reason and checked excerpts behind each claim. */
export function ClaimDetails({ claims }: { claims: ClaimTable }) {
  const failedQuotes = (row: ClaimTable['rows'][number]) =>
    (row as typeof row & { failed_quotes?: ClaimTable['forged'] }).failed_quotes ?? [];
  const rowQuotes = claims.rows.flatMap(failedQuotes);
  return <ol className="claim-details">{claims.rows.map((r, i) => <li key={claimKey(r, i)}>
    <b>{r.cause_ko ?? r.cause_raw}</b> <span className={`badge stage-badge is-${CLAIM_TONE[r.verdict] ?? 'muted'}`}>{r.verdict_ko}</span>
    {(r.reason_ko ?? r.reason_raw) && <p className="claim-reason">{r.reason_ko ?? r.reason_raw}</p>}
    {r.quotes.map((q, i) => <p key={i} className="claim-quote"><span className="ref-chip">{q.ref_ko ?? q.ref}</span> <code>{q.quote}</code></p>)}
    {failedQuotes(r).map((q, i) => <p key={i} className="claim-quote is-forged"><span className="ref-chip">{q.ref}</span> <code>{q.quote}</code> · {q.why}</p>)}
  </li>)}
    {claims.forged.filter(f => !rowQuotes.some(q => q.ref === f.ref && q.quote === f.quote))
      .map((f, i) => <li key={'f' + i} className="is-forged"><b>원문에 없는 인용</b> <span className="ref-chip">{f.ref}</span> <code>{f.quote}</code>{f.why && <small> · {f.why}</small>}</li>)}
  </ol>;
}

/** The summary panel: what is being done now, the answer so far, the goal check and what remains. */
export function BriefPanel({ brief, extra }: { brief: StageBrief; extra?: ReactNode }) {
  return <section className="stage-brief" aria-label="단계 요약">
    {brief.working && <p className="stage-working" role="status"><span className="working-dot" aria-hidden="true" />진행 중 · {brief.working}</p>}
    <p className="step-lead">{brief.lead}</p>
    <EvidenceSituation verdict={brief.verdict} checklist={brief.checklist} summary={brief.summary} />
    <DecisionSteps steps={brief.steps} />
    <ClaimRows claims={brief.claims} />
    {brief.showClaimDetails && brief.claims && <ClaimDetails claims={brief.claims} />}
    {(brief.facts.length > 0 || brief.composition) && <dl className="stage-facts">{brief.facts.map((f, i) => <div key={f.label + i}><dt>{f.label}</dt><dd>{f.href && /^https:\/\/github\.com\//.test(f.href) ? <a href={f.href} target="_blank" rel="noopener noreferrer">{f.value}</a> : f.value}</dd></div>)}
      {brief.composition && <div><dt>근거 구성</dt><dd>근거 {brief.evidence?.refs ?? 0} ({brief.composition})</dd></div>}</dl>}
    {extra}
    <GoalList goals={brief.goals} />
    {brief.remaining.length > 0 && <div className="stage-remaining"><h3>남은 것</h3><ul>{brief.remaining.map(r => <li key={r}>{r}</li>)}</ul></div>}
  </section>;
}

/** A counted section of the data below the brief. The body renders only while open. */
export function DataSection({ label, count, defaultOpen = false, children }: { label: string; count?: number | null; defaultOpen?: boolean; children: () => ReactNode }) {
  const [open, setOpen] = useState(defaultOpen);
  const id = useId();
  return <section className="data-section">
    <button type="button" className="data-toggle" aria-expanded={open} aria-controls={id} onClick={() => setOpen(v => !v)}>
      <span>{label}{count != null && <span className="data-count"> {count}</span>}</span><span className="data-chevron" aria-hidden="true" /></button>
    {open && <div className="data-body" id={id}>{children()}</div>}
  </section>;
}

/** One model call per row: role, time, model tag and a one-line summary; the full reasoning opens in place.
 *  A running call starts open so its live answer stays on screen after it completes. */
export function CallRows({ calls, body }: { calls: CallRow[]; body: (call: CallRow) => ReactNode }) {
  return <ol className="call-rows">{calls.map(c => <CallItem key={c.id} call={c} body={body} />)}</ol>;
}
function CallItem({ call, body }: { call: CallRow; body: (call: CallRow) => ReactNode }) {
  const [open, setOpen] = useState(call.running);
  const id = useId();
  return <li className={`call-row${call.running ? ' is-running' : ''}`}>
    <button type="button" className="call-toggle" aria-expanded={open} aria-controls={id} onClick={() => setOpen(v => !v)}>
      <span className="call-head"><b>{call.label}</b>{call.at && <time>{call.at}</time>}{call.model && <span className="model-tag">{call.model}</span>}</span>
      {call.summary && <span className="call-summary">{'text' in call.summary ? call.summary.text : call.summary.note}</span>}
    </button>
    {open && <div className="call-body" id={id}>{body(call)}</div>}
  </li>;
}

/** Evidence grouped by source kind; a repeated source is one row with its citation count. */
export function EvidenceRows({ summary }: { summary: EvidenceSummary }) {
  return <div className="evidence-groups">{summary.groups.map(g => <section key={g.key} className="evidence-group">
    <h4>{g.label}<span className="data-count"> {g.refs}</span></h4>
    <ul>{g.rows.map(r => <EvidenceItemRow key={r.key} row={r} />)}</ul></section>)}</div>;
}
function EvidenceItemRow({ row }: { row: EvidenceSummary['groups'][number]['rows'][number] }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const meta = [row.count > 1 ? '인용 ' + row.count : null, row.roles.join(' · ') || null, row.at != null ? new Date(row.at).toLocaleString('ko-KR') : null].filter(Boolean).join(' · ');
  return <li className="evidence-row">
    <button type="button" className="evidence-toggle" aria-expanded={open} aria-controls={id} onClick={() => setOpen(v => !v)}>
      <span className="evidence-label"><b>{row.label}</b>{row.fingerprint && <span className="evidence-flag">지문 인용</span>}{!row.known && <span className="evidence-flag is-warn">수집 근거와 연결 안 됨</span>}</span>
      {meta && <small>{meta}</small>}
      {row.summary && <span className="evidence-summary">{'text' in row.summary ? row.summary.text : row.summary.note}</span>}
    </button>
    {open && <div className="evidence-body" id={id}>{row.detail && <p className="evidence-path">{row.detail}</p>}
      {row.quotes.length ? row.quotes.map(q => <pre key={q} className="raw-text">{q}</pre>) : <p>발췌 미기록</p>}</div>}
  </li>;
}
