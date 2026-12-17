import { useRef, useState, type ReactNode } from 'react';
import { request, type PlanCard, type QuestionCard } from './api';
import { newRequestId } from './requestId';
import { Disclosure } from './Disclosure';
import { ErrorBox } from './ui';

const show = (v: unknown) => v === undefined ? '없음' : typeof v === 'string' ? v : JSON.stringify(v);
const STEP_KO: Record<string, string> = { sql_read: '조회', sql_config: '설정 변경', session_terminate: '세션 종료', hba_rule: '접속 규칙(pg_hba)' };

type Receipt = {
  index?: number; op_index?: number; status?: string; state?: string; error?: string; code?: string;
  ok?: boolean; verified?: boolean; diagnostic_read?: boolean; output?: unknown; evidence?: unknown;
  phase?: string; approved_fields_restored?: boolean;
  observation?: { observed?: boolean; evidence?: unknown; code?: string };
};
type PlanProgress = {
  kubernetes?: { operations?: Receipt[]; failure?: Receipt; inflight?: number; status?: string };
  dependency?: Receipt[];
  ok?: boolean;
};

type PlanReconciliation = { kubernetes?: Receipt[]; dependency?: Receipt[] };

function StepProgress({ execution, rollback, executing, rollingBack, failed, reconciled, unresolved }: {
  execution?: Receipt; rollback?: Receipt; executing?: boolean; rollingBack?: boolean; failed?: Receipt;
  reconciled?: Receipt; unresolved?: boolean;
}) {
  const observation = reconciled?.observation ?? execution?.observation;
  const rollbackUnknown = reconciled?.phase === 'rollback' || reconciled?.status === 'applied_unsettled';
  const partialRollback = rollback?.approved_fields_restored === true && rollback.ok === false;
  const executionUnknown = unresolved || (reconciled ? !rollbackUnknown : execution?.status === 'unknown');
  return <div className="step-progress">
    {!executionUnknown && (executing || execution?.state === 'intent') && <span className="badge warn">실행 결과 확인 중</span>}
    {executionUnknown && <span className="badge danger">실제 변경 결과 확인 필요</span>}
    {execution?.status === 'not_sent' && <span className="badge muted">실행하지 않음</span>}
    {(execution?.ok === true || execution?.verified === true) && <span className="badge ok">실행 확인</span>}
    {execution?.verified === false && !failed && !executionUnknown && <span className="badge warn">실행 후 확인 필요</span>}
    {failed && <span className="badge danger">실행 실패{failed.code || failed.error ? ` (${failed.code || failed.error})` : ''}</span>}
    {(rollingBack || rollbackUnknown) && !partialRollback && <span className={`badge ${rollbackUnknown ? 'danger' : 'warn'}`}>되돌리기 결과 확인 필요</span>}
    {rollback && (!rollbackUnknown || partialRollback) && <span className={`badge ${rollback.ok ? 'ok' : 'danger'}`}>
      {partialRollback ? '승인한 필드만 되돌림 · 되돌리기 확인 필요' : rollback.ok ? '되돌리기 확인' : '되돌리기 확인 필요'}{rollback.code || rollback.error ? ` (${rollback.code || rollback.error})` : ''}</span>}
    {observation && <div>
      <span>{observation.observed ? '읽기 전용 관측 완료' : '읽기 전용 관측 불가'}{observation.code ? ` (${observation.code})` : ''}</span>
      {observation.observed && observation.evidence !== undefined && <pre className="raw-text">{show(observation.evidence)}</pre>}
    </div>}
    {execution?.diagnostic_read && (execution.output ?? execution.evidence) !== undefined &&
      <pre className="raw-text">{show(execution.output ?? execution.evidence)}</pre>}
  </div>;
}

/** Every step the AI will run, with the server dry-run result and how it is undone. */
export function PlanSteps({ plan }: { plan: PlanCard }) {
  const ops = plan.kubernetes?.plan?.operations ?? [];
  const dry = plan.kubernetes?.dry_run ?? [];
  const side = plan.kubernetes?.side_effects;
  const execution = plan.result?.execution as PlanProgress | undefined;
  const rollback = plan.result?.rollback as PlanProgress | undefined;
  const result = plan.result as PlanCard['result'] & { reconciliation?: PlanReconciliation };
  const reconciliation = result?.reconciliation;
  return <div className="plan-steps">
    {ops.length > 0 && <section aria-label="Kubernetes 단계"><h5>Kubernetes 단계 · 서버 사전 검증</h5><ol>{ops.map((o, i) => {
      const d = dry.find(x => x.op_index === i);
      const applied = execution?.kubernetes?.operations?.find(row => row.op_index === i);
      const failed = execution?.kubernetes?.failure;
      const inflight = execution?.kubernetes?.inflight === i;
      const inverse = rollback?.kubernetes;
      return <li key={i}><span className="mono">{o.op} {o.kind} {o.namespace ?? '(cluster)'}/{o.name}</span>
        {d && <span className={`badge ${d.ok ? 'ok' : 'danger'}`}>{d.ok ? '사전 검증 통과' : '사전 검증 실패'}</span>}
        <StepProgress execution={applied}
          executing={inflight && plan.status === 'executing'} unresolved={inflight && plan.status !== 'executing'}
          rollingBack={inverse?.inflight === i && inverse.status !== 'unknown'}
          failed={failed?.op_index === i ? failed : undefined}
          rollback={inverse?.failure?.op_index === i ? inverse.failure : inverse?.operations?.find(row => row.op_index === i)}
          reconciled={reconciliation?.kubernetes?.find(row => row.op_index === i)} />
        {d?.diff?.length ? <ul className="plan-diff">{d.diff.map((x, j) => <li key={j}><span className="mono">{x.path}</span> {show(x.before)} → {show(x.after)}</li>)}</ul> : null}</li>;
    })}</ol></section>}
    {plan.dependency_steps.length > 0 && <section aria-label="의존 서비스 단계"><h5>의존 서비스 단계</h5><ol>{plan.dependency_steps.map((st, i) => <li key={i}>
      <b>{st.service}</b> · {STEP_KO[st.type] ?? st.type}{st.irreversible && <span className="badge warn">되돌릴 수 없음</span>}
      <StepProgress execution={execution?.dependency?.find(row => row.index === i)}
        rollback={rollback?.dependency?.find(row => row.index === i)}
        reconciled={reconciliation?.dependency?.find(row => row.index === i)} />
      {st.sql && <code className="mono">{st.sql}</code>}{st.line && <code className="mono">{st.action === 'remove' ? '- ' : '+ '}{st.line}</code>}
      {st.dry_run?.before !== undefined && <span> 현재 {st.dry_run.before} → {st.dry_run.after}</span>}
      {st.dry_run?.sessions != null && <span> 대상 세션 {st.dry_run.sessions}개</span>}
      {st.dry_run?.note_ko && <p className="faint">{st.dry_run.note_ko}</p>}{st.why_ko && <p>{st.why_ko}</p>}
    </li>)}</ol></section>}
    <dl className="kv">
      {rollback?.ok === false && <><dt>실제 되돌리기</dt><dd>실행 기록에서 확인이 필요한 단계를 검토해 주세요.</dd></>}
      {side?.items_ko?.length ? <><dt>영향</dt><dd>{side.items_ko.join(' ')}</dd></> : null}
      {side?.downtime && <><dt>중단 가능성</dt><dd>{side.downtime === 'expected' ? '중단 예상' : '중단 가능성 있음(별도 확인 필요)'}</dd></>}
      <dt>되돌리기</dt><dd>{plan.rollback_ko || side?.rollback_ko || '기록 없음'}{plan.envelope?.irreversible ? ' · 되돌릴 수 없는 단계가 있습니다.' : ''}</dd>
      <dt>복구 확인</dt><dd>{plan.verification_ko || '원래 증상을 두 번 다시 관측해 확인합니다.'}</dd>
      {plan.envelope && <><dt>승인 범위</dt><dd>{[...plan.envelope.targets, ...plan.envelope.dependencies].join(', ') || '없음'} · 후속 계획은 이 범위 안에서만 다시 묻지 않고 실행합니다.</dd></>}
    </dl>
  </div>;
}

/** One approval of this exact plan hash; the AI then executes it, rolls back a failed step and continues. */
export function PlanApprovalCard({ plan, onChange }: { plan: PlanCard; onChange: () => void }) {
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [confirm, setConfirm] = useState(false);
  const [reason, setReason] = useState('');
  async function decide(choice: 'approve' | 'reject') {
    if (busy || (choice === 'approve' && (!confirm || !plan.plan_sha256))) return;
    setBusy(true); setError('');
    try {
      await request(`/plans/${plan.id}/${choice}`, { method: 'POST', body: JSON.stringify(choice === 'approve' ? { plan_sha256: plan.plan_sha256 } : { reason: reason.trim() || null }) });
      onChange();
    } catch { setError(choice === 'approve' ? '승인하지 못했습니다. 계획이 바뀌었거나 이미 처리됐을 수 있습니다. 최신 상태를 확인하세요.' : '거절하지 못했습니다. 최신 상태를 확인하세요.'); onChange(); }
    finally { setBusy(false); }
  }
  return <article className="decision-card plan-card" aria-label={`조치 계획 승인 ${plan.id}`}>
    <header><b>{plan.origin === 'loop' ? `후속 조치 계획 ${plan.loop_index}` : '조치 계획'} 승인</b><span className="badge warn" role="status">승인 대기</span></header>
    <p className="step-lead">{plan.summary_ko ?? '계획 요약이 없습니다. 단계와 사전 검증 결과를 확인하세요.'}</p>
    {plan.origin === 'loop' && plan.failure?.code && <p className="notice">이전 계획의 실패({plan.failure.step} · {plan.failure.code})에서 시작했고, 승인 범위를 벗어나 다시 승인이 필요합니다.</p>}
    <PlanSteps plan={plan} />
    <label className="code-confirm"><input type="checkbox" checked={confirm} disabled={busy} onChange={e => setConfirm(e.target.checked)} />위 단계와 사전 검증·되돌리기를 확인했고, AI가 이 계획을 실행하도록 승인합니다.</label>
    <div className="confirm-gate"><div className="inline">
      <button className="btn primary" type="button" disabled={busy || !confirm || !plan.plan_sha256} onClick={() => void decide('approve')}>계획 승인 · AI 실행</button>
      <button className="btn" type="button" disabled={busy} onClick={() => void decide('reject')}>거절</button></div>
      <label>거절 사유(선택)<input value={reason} maxLength={500} onChange={e => setReason(e.target.value)} /></label></div>
    <ErrorBox>{error}</ErrorBox>
    <Disclosure label="계획 원문 보기">{() => <pre className="raw-text">{JSON.stringify(plan, null, 2)}</pre>}</Disclosure>
  </article>;
}

/** The server supplies the question, observation summary and available choices. */
export function QuestionCardView({ question, onChange, closeChoice }: {
  question: QuestionCard; onChange: () => void; closeChoice?: ReactNode;
}) {
  const [answer, setAnswer] = useState('');
  const [choice, setChoice] = useState<'supplement' | 'close' | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const requestId = useRef<string | null>(null);

  async function reinvestigate() {
    if (busy) return;
    requestId.current ??= newRequestId();
    setBusy(true);
    setError('');
    try {
      await request(`/incidents/${question.incident_id}/reinvestigate`, {
        method: 'POST', body: JSON.stringify({ question_id: question.id, request_id: requestId.current }),
      });
      requestId.current = null;
    } catch {
      setError('재조사 요청을 확인하지 못했습니다. 최신 상태를 확인하세요.');
    } finally {
      setBusy(false);
      onChange();
    }
  }

  async function submit(text: string) {
    if (busy || !text.trim()) return;
    setBusy(true);
    setError('');
    try {
      await request(`/incidents/${question.incident_id}/questions/${question.id}/answer`, {
        method: 'POST', body: JSON.stringify({ answer: text.trim() }),
      });
      setAnswer('');
    } catch {
      setError('답변을 보내지 못했습니다. 최신 질문 상태를 확인하세요.');
    } finally {
      setBusy(false);
      onChange();
    }
  }

  const open = question.status === 'open';
  const status = open ? '운영자 선택 대기' : question.status === 'reinvestigating' ? '재조사 중' :
    question.status === 'answered' ? (question.answer?.trim() ? '처리됨' : '재조사 완료') : '대체됨';
  return <article className="decision-card question-card" aria-label={`LiveProbe 질문 ${question.id}`}>
    <header><b>LiveProbe 질문</b><span className={`badge ${open ? 'warn' : 'muted'}`} role="status">{status}</span></header>
    <p className="step-lead">{question.question_ko}</p>
    {!!question.observations_ko?.length && <><h5>LiveProbe가 방금 관측한 내용</h5>
      <ul>{question.observations_ko.map(item => <li key={item}>{item}</li>)}</ul></>}
    {!!question.known_ko.length && <><h5>확인한 것</h5>
      <ul>{question.known_ko.map(item => <li key={item}>{item}</li>)}</ul></>}
    {!!question.missing_ko.length && <><h5>AI가 확인하지 못한 것</h5>
      <ul>{question.missing_ko.map(item => <li key={item}>{item}</li>)}</ul></>}
    {open && question.retry_at && <p>자동 재조사 예정 <time dateTime={question.retry_at}>{new Date(question.retry_at).toLocaleString('ko-KR')}</time></p>}
    {open ? <>
      <div className="inline">
        {question.can_reinvestigate && <button className="btn primary" type="button" disabled={busy} onClick={() => void reinvestigate()}>다시 조사</button>}
        {question.can_supplement && question.answer_options_ko?.map(option =>
          <button key={option} className="btn" type="button" disabled={busy} onClick={() => void submit(option)}>{option}</button>)}
        {question.can_supplement && <button className="btn" type="button" disabled={busy} aria-expanded={choice === 'supplement'}
          onClick={() => setChoice(choice === 'supplement' ? null : 'supplement')}>추가 정보 입력</button>}
        {closeChoice && <button className="btn" type="button" disabled={busy} aria-expanded={choice === 'close'}
          onClick={() => setChoice(choice === 'close' ? null : 'close')}>사건 종료</button>}
      </div>
      {choice === 'supplement' && question.can_supplement && <form onSubmit={e => { e.preventDefault(); void submit(answer); }}>
        <label>추가 정보<textarea rows={3} maxLength={2000} value={answer} onChange={e => setAnswer(e.target.value)} required /></label>
        <button className="btn primary" type="submit" disabled={busy || !answer.trim()}>보내기</button>
      </form>}
      {choice === 'close' && closeChoice}
    </> : question.answer && <p><b>답변</b> {question.answer}</p>}
    <ErrorBox>{error}</ErrorBox>
  </article>;
}
