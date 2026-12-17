import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError } from './api';
import { summaryKo } from './presentation';
import { EFFORT_KO } from './labels';
import { Disclosure } from './Disclosure';
import { ReleaseEvidence } from './ReleaseEvidence';
import { SupplementForm } from './SupplementForm';
import { ApplicationQuestion } from './ApplicationQuestion';
import { releaseApprovalProof, restoreEvidenceRequired, RestoreEvidenceFields } from './RestoreEvidenceFields';
import { ErrorBox } from './ui';
import { HumanAccessForm, aborted, authError, useHumanAccess } from './HumanAccess';
import { applicationStateKo, canAttest, fingerprint, followUpOnly, latestAnalysisSummary, mergeObserved, object, observed, observedTime, pendingSupplement, qaProtocol, releaseKey, systemPr, type CodeActionDetail, type CodeActionSummary, type Data } from './unified';

const count = (value: unknown) => typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value.toLocaleString('ko-KR') : '미관측';
function RoleSummary({ analysis }: { analysis: Data }) {
  const roles = Array.isArray(analysis.roles) ? analysis.roles.map(object) : [];
  const names: Record<string, string> = { classifier: '수준 분류', analyst: '원인 분석', specialist: '심층 분석', critic: '반대 근거 검토', verifier: '독립 검증', patch: '코드 수정' };
  return <section className="code-role-summary" aria-label="코드 조치 모델 실행 기록"><h4>코드 조치 모델 실행 기록</h4>
    {roles.length ? <ol>{roles.map((role, ix) => { const usage = object(role.usage), result = object(role.result); return <li key={ix}><h4>{names[String(role.role)] || '역할 미관측'}</h4><p>{summaryKo(result.summary_ko || result.reason_ko, '요약 미관측')}</p><dl className="kv"><dt>모델 · 추론 강도</dt><dd>{typeof role.model === 'string' && /^[a-zA-Z0-9_.:-]{1,100}$/.test(role.model) ? role.model : '미관측'} · {EFFORT_KO[String(role.effort)] || '미관측'}</dd><dt>입력 / 출력 토큰</dt><dd>{count(usage.input_tokens)} / {count(usage.output_tokens)}</dd><dt>비용 / 응답 시간</dt><dd>{typeof role.cost_usd === 'number' && Number.isFinite(role.cost_usd) && role.cost_usd >= 0 ? `$${role.cost_usd.toFixed(4)}` : '미관측'} / {typeof role.duration_ms === 'number' && Number.isFinite(role.duration_ms) && role.duration_ms >= 0 ? `${(role.duration_ms / 1000).toFixed(1)}초` : '미관측'}</dd><dt>저장 시각</dt><dd>{observedTime(typeof role.occurred_at === 'number' ? role.occurred_at : null)}</dd></dl></li>; })}</ol> : <p>역할 실행 기록 미관측</p>}
  </section>;
}
function Fingerprints({ release }: { release: Data }) {
  const f = fingerprint(release);
  return <dl className="kv code-fingerprints" aria-label="확인 대상 지문"><dt>릴리스</dt><dd>{f?.release_id ?? '미관측'}</dd><dt>산출물 지문</dt><dd>{f?.artifact_sha256 ?? '미관측'}</dd><dt>계획 지문</dt><dd>{f?.plan_sha256 ?? '미관측'}</dd><dt>이미지</dt><dd>{f?.image ?? '미관측'}</dd></dl>;
}

function prQuestion(data: Data) {
  const question = object(data.pr_question);
  return question.state === 'open' && question.round === (data.round ?? 1) && typeof question.text_ko === 'string'
    ? question.text_ko : null;
}

type AttestationAction = 'review-merge' | 'approve-prd';

function canOpenAttestation(detail: CodeActionDetail, action: AttestationAction, now = Date.now()) {
  const application = detail.application, release = object(detail.release.release);
  if (!releaseApprovalProof(release, now)) return false;
  if (!qaProtocol(release) || object(release.risk).destructive !== true) return canAttest(detail, action, now);
  if (application.state !== 'awaiting_prd_approval' || detail.release.state !== application.state
      || detail.release.incident_id !== application.id || pendingSupplement(application.data)) return false;
  if (systemPr(release)) return action === 'approve-prd';
  return action === 'review-merge' || mergeObserved(detail, now);
}

function Attestation({ detail, action, fresh, now, onDone }: { detail: CodeActionDetail; action: 'review-merge' | 'approve-prd'; fresh: boolean; now: number; onDone: () => Promise<void> }) {
  const auth = useHumanAccess(), release = object(detail.release.release);
  const requiresRestore = action === 'approve-prd' && restoreEvidenceRequired(release, detail.application.data);
  const key = releaseKey(detail);
  const [confirmed, setConfirmed] = useState<string | null>(null), [busy, setBusy] = useState(false), [error, setError] = useState(''), [notice, setNotice] = useState('');
  const [backupRef, setBackupRef] = useState(''), [restoreCheck, setRestoreCheck] = useState('');
  const pr = useRef<HTMLInputElement>(null);
  const currentKey = useRef(key); currentKey.current = key;
  useEffect(() => { setConfirmed(null); setBackupRef(''); setRestoreCheck(''); }, [key, requiresRestore, auth.revision]);
  const pullRequest = systemPr(release);
  const risk = object(release.risk);
  const title = action === 'review-merge' ? '사람 병합 확인' : pullRequest ? 'prd 배포 승인(PR 병합 포함)' : 'prd 배포 승인';
  const confirmation = action === 'review-merge' ? '위 시험 산출물의 PR 번호와 사람 병합을 확인하도록 요청합니다.'
    : requiresRestore ? `이 릴리스의 시험·영향과 백업·복원 근거를 확인했고, ${pullRequest ? 'PR 병합과 ' : ''}prd 배포를 승인합니다.`
    : pullRequest ? '위 PR의 시험·dev 화면 검증·prd 영향을 확인했고, PR 병합과 prd 배포를 승인합니다.'
    : '위 지문의 시험·병합 결과와 prd 배포 대상을 확인하고 승인합니다.';
  const scope='prd-approver';
  const available = fresh && canOpenAttestation(detail, action, now) && auth.permits(scope);
  const evidenceReady = !requiresRestore || Boolean(backupRef.trim() && restoreCheck.trim());
  const posting=useRef(false);
  useEffect(() => { if (!available) { setConfirmed(null); } }, [available]);
  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!available || !evidenceReady || posting.current || confirmed !== key || currentKey.current !== key || !canOpenAttestation(detail, action)) return;
    const f = fingerprint(release); if (!f || !auth.permits(scope)) return;
    let body: Data = { ...f };
    if (action === 'review-merge') {
      const number = Number(pr.current?.value); if (!Number.isSafeInteger(number) || number < 1) return;
      body = { ...body, pr_number: number };
    } else {
      const proof = releaseApprovalProof(release);
      if (!proof) return;
      body = { ...body, ...proof, ...(pullRequest ? { pr_number: pullRequest.number, pr_head: pullRequest.head } : {}) };
      if (requiresRestore) body.restore_evidence = { release_id: f.release_id, plan_sha256: f.plan_sha256,
        confirmed: true, backup_ref: backupRef.trim(), restore_check_ko: restoreCheck.trim() };
    }
    const generation=auth.generation.current;
    posting.current=true;
    setBusy(true); setError(''); setNotice('');
    try {
      const base=`/incidents/${detail.summary.incident_id}/code-action`;
      const latest=await auth.call<CodeActionDetail>(base+'/detail');
      if(auth.generation.current!==generation || !auth.permits(scope) || latest.summary.incident_id!==detail.summary.incident_id ||
          latest.application.id!==detail.application.id || releaseKey(latest)!==key || !canOpenAttestation(latest,action) ||
          (action === 'approve-prd' && restoreEvidenceRequired(object(latest.release.release), latest.application.data) !== requiresRestore)) {
        setError('릴리스 또는 승인 근거가 바뀌었습니다. 최신 내용을 확인하세요.');setConfirmed(null);await onDone();return;
      }
      await auth.call(base+'/'+action, { method: 'POST', body: JSON.stringify(body) });
      setNotice(action === 'approve-prd' ? '승인 요청을 기록했습니다. 배포와 업무 검증 결과를 이어서 확인합니다.' : action === 'review-merge' ? '병합 확인 요청을 처리했습니다. 최신 관측 결과를 확인하세요.' : '사용자 시험 결과를 기록했습니다.');
      setConfirmed(null); await onDone();
    } catch (e) { if (!aborted(e)) { setError(authError(e)); setConfirmed(null); await onDone(); } }
    finally { posting.current=false;setBusy(false); }
  }
  return <form className="code-gate" aria-label={title} onSubmit={e => void submit(e)} autoComplete="off">
    <h4>{title}</h4>
    {risk.classification_risk === 'high' && <p className="notice">고위험으로 분류한 변경입니다. 영향 범위와 복구 방법을 확인하세요.</p>}
    {requiresRestore && <RestoreEvidenceFields risk={risk} disabled={!available || busy} backupRef={backupRef}
      restoreCheck={restoreCheck} onBackup={value => {setBackupRef(value); setConfirmed(null);}}
      onRestore={value => {setRestoreCheck(value); setConfirmed(null);}}/>}
    {action === 'review-merge' && <p>등록 저장소에서 PR을 생성하고 사람이 병합한 뒤 확인하세요. 확인 요청은 병합을 실행하지 않습니다. 배포 승인과 실행 시 서버가 병합 상태를 다시 확인합니다.</p>}
    {action === 'approve-prd' && pullRequest && <p className="code-pr-line">AI가 dev 검증을 통과한 산출물로 <a href={pullRequest.url} target="_blank" rel="noopener noreferrer">PR #{pullRequest.number}</a>을 만들었습니다. 승인하면 이 PR을 병합하고, 서버가 병합 결과를 다시 확인한 뒤 같은 산출물을 prd에 배포합니다.</p>}
    <Disclosure label="승인 대상 지문 보기">{()=><Fingerprints release={release}/>}</Disclosure>
    {action === 'review-merge' && <label>등록 저장소 PR 번호<input ref={pr} type="number" min={1} step={1} required /></label>}
    <HumanAccessForm auth={auth} scope={scope} label="승인자 역할 확인" />
    <label className="code-confirm"><input type="checkbox" checked={confirmed === key} disabled={!available || !evidenceReady || busy} onChange={e => setConfirmed(e.target.checked ? key : null)} />{confirmation}</label>
    {!available && <p className="notice">{!fresh ? '최신 상세 정보를 다시 확인해야 합니다.' : pendingSupplement(detail.application.data) ? '보완 중인 회차입니다. 최신 검증 결과를 기다리고 있습니다.' : !auth.permits(scope) ? '로컬 운영자 관제 주소에서 연결을 확인하세요.' : pullRequest ? '같은 릴리스의 QA 통과와 승인 가능한 prd 영향 검토가 필요합니다.' : qaProtocol(release) ? '같은 릴리스의 QA 통과, 승인 가능한 prd 영향 검토 및 사람 병합 확인이 필요합니다.' : action === 'approve-prd' ? '유효한 사용자 시험과 사람 병합 관측이 모두 필요합니다.' : '현재 상태와 유효한 dev 검증·산출물을 먼저 확인해야 합니다.'}</p>}
    <button className="btn primary" type="submit" disabled={!available || !evidenceReady || busy || confirmed !== key}>{busy ? '확인 중' : title}</button>
    <ErrorBox>{error}</ErrorBox>{notice && <p role="status">{notice}</p>}
  </form>;
}
export function CodeActionCard({ id, summary, summaryError, problem, onChange, readOnly = false, nodeId, flash = false, decisionOnly=false }: { id: string; summary: CodeActionSummary | null; summaryError: boolean; problem: string; onChange: () => void; readOnly?: boolean; nodeId?: string; flash?: boolean; decisionOnly?:boolean }) {
  const auth = useHumanAccess();
  const [detail, setDetail] = useState<CodeActionDetail | null>(null), [fresh, setFresh] = useState(false), [error, setError] = useState('');
  const [connecting, setConnecting] = useState(false), [connectConfirm, setConnectConfirm] = useState(false), [now, setNow] = useState(Date.now());
  const detailEpoch = useRef(0);
  const [supplementReceipt,setSupplementReceipt] = useState('');
  const fetchDetail=useCallback(async()=>{
    const result=await auth.call<CodeActionDetail>(`/incidents/${id}/code-action/detail`);
    if(String(result.summary.incident_id)!==String(id)||result.application.id!==summary?.application_id ||
       result.release.incident_id!==result.application.id)throw new Error('code_action_identity_mismatch');
    return result;
  },[id,summary?.application_id,auth.call]);
  const loadDetail = useCallback(async () => {
    if (!auth.connected || !summary?.linked) return;
    const epoch = ++detailEpoch.current;
    try {
      const result = await fetchDetail();
      if (detailEpoch.current !== epoch) return;
      setDetail(result); setFresh(true); setError('');
    } catch (e) {
      if (detailEpoch.current !== epoch || aborted(e)) return;
      setFresh(false); setError(authError(e));
      if (e instanceof ApiError && [401, 403].includes(e.status)) setDetail(null);
    }
  }, [auth.connected, auth.revision, fetchDetail, summary?.linked]);
  useEffect(() => {
    if (!auth.connected) { detailEpoch.current++; setDetail(null); setFresh(false); return; }
    let timer: ReturnType<typeof setTimeout>; let stopped = false;
    const poll = async () => { await loadDetail(); if (!stopped) timer = setTimeout(poll, 5000); };
    void poll(); return () => { stopped = true; detailEpoch.current++; clearTimeout(timer); };
  }, [loadDetail, auth.connected]);
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(timer); }, []);
  const changed = async () => { onChange(); await loadDetail(); };
  async function connect() {
    if (!connectConfirm || !summary?.eligible || !auth.permits('incident:create') || connecting || readOnly) return;
    setConnecting(true); setError('');
    try { await auth.call(`/incidents/${id}/code-action`, { method: 'POST', body: '{}' }); setConnectConfirm(false); onChange(); }
    catch (e) { if (!aborted(e)) setError(authError(e)); }
    finally { setConnecting(false); }
  }
  const currentPrQuestion = detail && prQuestion(detail.application.data);
  if (decisionOnly) {
    if (summaryError || error) return <ErrorBox>{error || '승인 정보를 갱신하지 못했습니다.'}</ErrorBox>;
    if (currentPrQuestion) return <p className="notice">{currentPrQuestion}</p>;
    if (!detail || !fresh || readOnly || detail.application.state !== 'awaiting_prd_approval') return null;
    const action = canOpenAttestation(detail, 'approve-prd', now) ? 'approve-prd' : 'review-merge';
    return canOpenAttestation(detail, action, now) ? <Attestation detail={detail} action={action} fresh={fresh} now={now} onDone={changed}/> : null;
  }
  if (!summary && !summaryError) return <article id={nodeId ? `step-${nodeId}` : undefined} tabIndex={-1} className={`code-action-card${flash ? ' flash' : ''}`} aria-label="코드 조치"><p role="status">코드 조치 상태를 확인하고 있습니다.</p></article>;
  if (!summary?.enabled && !summary?.linked && !summaryError) return null;
  const release = object(detail?.release.release), tests = object(object(detail?.release.test_build).tests || release.tests), patch = object(detail?.application.data.patch), analysis = object(detail?.application.data.analysis);
  const state = summary?.state_ko || (detail ? applicationStateKo(detail.application.state) : '미관측');
  return <article id={nodeId ? `step-${nodeId}` : undefined} tabIndex={-1} className={`code-action-card${flash ? ' flash' : ''}`} aria-label="코드 조치">
    <header><h3>코드 조치</h3><span className="badge info" role="status">{state}</span></header>
    <dl className="kv"><dt>문제</dt><dd>{summaryKo(summary?.problem_ko, problem)}</dd><dt>원인</dt><dd>{summaryKo(summary?.cause_ko || analysis.root_cause_ko, '미관측')}</dd><dt>현재</dt><dd>{summaryKo(summary?.summary_ko, '미관측')}</dd><dt>다음 행동</dt><dd>{summaryKo(summary?.next_ko, '상태를 다시 확인하세요.')}</dd><dt>실행기 연결</dt><dd>{observed(summary?.runner_observed)} · 마지막 관측 {observedTime(summary?.observed_at)}</dd></dl>
    {summaryError && <ErrorBox>코드 조치 상태 갱신에 실패했습니다. 마지막 관측을 표시하며 변경 제어를 잠시 사용할 수 없습니다.</ErrorBox>}
    {summary?.linked && <p className="faint">출처 · Application #{summary.application_id ?? '미관측'} · 코드 조치 #{summary.action_id ?? '미관측'}</p>}
    {!readOnly && (summary?.linked || summary?.eligible) && <HumanAccessForm auth={auth} scope={summary.linked ? 'incident:read' : 'incident:create'} label={summary.linked ? '상세 조회 역할 확인' : '코드 조치 연결 역할 확인'} onClear={() => { setDetail(null); setFresh(false); setConnectConfirm(false); }} />}
    {!readOnly && !summary?.linked && summary?.eligible && <div className="code-gate"><p>이 사건의 검증된 코드 원인을 새 코드 조치로 연결합니다. 소스 확인·모델 분석·시험이 시작될 수 있습니다.</p><label className="code-confirm"><input type="checkbox" checked={connectConfirm} onChange={e => setConnectConfirm(e.target.checked)} />이 사건의 코드 조치를 요청합니다.</label><button className="btn primary" disabled={!auth.permits('incident:create') || !connectConfirm || connecting || summaryError} onClick={() => void connect()}>코드 조치 연결</button></div>}
    <ErrorBox>{error}</ErrorBox>{supplementReceipt && <p role="status">{supplementReceipt}</p>}
    {detail && <section className="code-detail" aria-label="코드 조치 확인 내용">
      <h4>수정·검증 요약</h4>
      <p className="code-analysis-conclusion"><b>분석 결론</b> {summaryKo(latestAnalysisSummary(analysis), '미관측')}</p>
      <dl className="kv"><dt>변경</dt><dd>{summaryKo(release.summary_ko || patch.summary_ko, '미관측')}</dd><dt>영향</dt><dd>{summaryKo(release.risk_ko || patch.risk_ko, '미관측')}</dd><dt>원복</dt><dd>{summaryKo(release.rollback_ko, '미관측')}</dd><dt>산출물 유효성</dt><dd>{observed(release.valid)}</dd><dt>회귀 시험</dt><dd>수정 전 실패 {observed(tests.before_failed)} · 수정 후 통과 {observed(tests.after_passed)} · 실행 {count(tests.total)}개</dd><dt>dev 검증</dt><dd>{observed(object(object(release.stage_results).dev).verified)}</dd><dt>prd 검증</dt><dd>{observed(object(object(release.stage_results).prd).verified)}</dd>{release.protocol==='dev-prd/v2' && <><dt>사용자 시험</dt><dd>{observed(object(release.user_test).passed)} · 만료 {observedTime(typeof object(release.user_test).expires_at === 'number' ? object(release.user_test).expires_at as number : null)}</dd><dt>사용자 확인 내용</dt><dd>{summaryKo(object(release.user_test).notes_ko, '미관측')}</dd></>}{systemPr(release) ? <><dt>PR</dt><dd><a href={systemPr(release)!.url} target="_blank" rel="noopener noreferrer">#{systemPr(release)!.number}</a> · {systemPr(release)!.state === 'merged' ? '승인 후 병합됨' : '승인 대기(승인하면 병합)'}</dd></> : <><dt>마지막 병합 관측</dt><dd>{mergeObserved(detail, now) ? '시험 산출물의 사람 병합 관측됨' : '병합 미확인'}</dd></>}</dl>
      <ReleaseEvidence release={release} application={detail.application}/>
      <RoleSummary analysis={analysis}/>
      {currentPrQuestion && <p className="notice">{currentPrQuestion}</p>}
      <ApplicationQuestion view={{application: detail.application, release}} path={`/incidents/${id}/code-action/supplements`}
        fresh={fresh && !summaryError} readOnly={readOnly} reload={async () => {
          const latest = await fetchDetail();
          return {application: latest.application, release: object(latest.release.release)};
        }} onDone={message=>{if(message) setSupplementReceipt(message);void changed();}}/>
      {release.release_id && !qaProtocol(release) && release.protocol !== 'dev-prd/v2' ? <p className="notice">이전 승격 절차의 이력입니다. stg는 퇴역했으며 새 시험·승인은 제공하지 않습니다.</p> : null}
      {!readOnly && <Disclosure label={followUpOnly(detail.application)?'후속 메모 열기':'사건 보완 열기'}>{()=> <SupplementForm application={detail.application} path={`/incidents/${id}/code-action/supplements`} fresh={fresh && !summaryError}
        reload={async()=>(await fetchDetail()).application} onDone={message=>{if(message) setSupplementReceipt(message);void changed();}}/>}</Disclosure>}
      <Disclosure label="코드 조치 원문·로그 보기">{() => <pre className="raw-text">{JSON.stringify({ application: detail.application, release: detail.release, events: detail.events }, null, 2)}</pre>}</Disclosure>
    </section>}
  </article>;
}
