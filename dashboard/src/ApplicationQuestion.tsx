import {useRef, useState, type FormEvent} from 'react';
import {HumanAccessForm, aborted, authError, useHumanAccess} from './HumanAccess';
import {ErrorBox} from './ui';
import {object, word, type ApplicationIncident, type Data} from './unified';

type QuestionView = {application: ApplicationIncident; release: Data};
type Props = {
  view: QuestionView; path: string; fresh: boolean; readOnly?: boolean;
  reload: () => Promise<QuestionView>; onDone: (message?: string) => void;
};

function questionOf({application, release}: QuestionView) {
  const question = object(application.data.application_question);
  if (!['awaiting_operator', 'awaiting_prd_approval'].includes(application.state)
      || question.state !== 'open' || !word(question.question_id) || !word(question.question_ko)
      || question.round !== (application.data.round ?? 1)
      || (question.release_id ?? null) !== (release.release_id ?? null)
      || (question.plan_sha256 ?? null) !== (release.plan_sha256 ?? null)) return null;
  return question;
}

export function ApplicationQuestion(props: Props) {
  const question = questionOf(props.view);
  return question ? <QuestionAnswer key={String(question.question_id)} {...props} question={question}/> : null;
}

function QuestionAnswer({ view: {application, release}, question, path, fresh, readOnly, reload, onDone }: Props & {question: Data}) {
  const auth = useHumanAccess();
  const [note, setNote] = useState(''), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const posting = useRef(false), retry = useRef<{ key: string; id: string } | null>(null);
  const binding = { question_id: question.question_id, round: question.round,
    release_id: question.release_id ?? null, plan_sha256: question.plan_sha256 ?? null };
  const risk = object(release.risk);
  async function submit(event: FormEvent) {
    event.preventDefault();
    const answer = note.trim();
    if (!fresh || readOnly || !answer || posting.current || !auth.permits('incident:create')) return;
    const key = JSON.stringify([path, auth.session.subject, binding, answer]);
    if (retry.current?.key !== key) retry.current = { key, id: crypto.randomUUID() };
    const requestId = retry.current.id, generation = auth.generation.current;
    posting.current = true; setBusy(true); setError('');
    try {
      const latest = await reload();
      if (auth.generation.current !== generation || !auth.permits('incident:create')) return;
      if (latest.application.id !== application.id) throw Error('incident_identity_mismatch');
      const previous = Array.isArray(latest.application.data.supplements)
        && latest.application.data.supplements.some(row => object(row).request_id === requestId);
      const current = questionOf(latest);
      if (!previous && (!current || Object.entries(binding).some(([key, value]) => (current[key] ?? null) !== value))) {
        setError('질문 또는 릴리스가 바뀌었습니다. 최신 질문을 확인하세요.'); onDone(); return;
      }
      const result = await auth.call<{ incident_id: string; supplement?: Data }>(path, {
        method: 'POST', body: JSON.stringify({ ...binding, request_id: requestId, kind: 'answer', note_ko: answer }),
      });
      if (result.incident_id !== application.id || result.supplement?.request_id !== requestId
          || result.supplement.applied_as !== 'new_round') throw Error('unexpected_supplement_receipt');
      setNote(''); retry.current = null; onDone('답변을 기록하고 새 조사 회차를 시작했습니다.');
    } catch (e) { if (!aborted(e)) { setError(authError(e)); onDone(); } }
    finally { posting.current = false; setBusy(false); }
  }
  return <section className="code-gate" aria-label="운영자 질문">
    <h4>운영자 질문</h4><p>{String(question.question_ko)}</p>
    {!readOnly && <form onSubmit={e => void submit(e)}>
      {question.code === 'destructive_change_evidence_missing' && risk.assessment === 'complete' && <p>이 릴리스의 복원 근거는 prd 승인 카드에서 확인합니다. 변경을 다시 검토하려면 아래에 답변을 남기세요.</p>}
      <label>추가 정보<textarea rows={2} value={note} onChange={e => setNote(e.target.value)} required maxLength={4000} disabled={busy}/></label>
      <HumanAccessForm auth={auth} scope="incident:create" label="운영자 역할 확인"/>
      <button className="btn primary" type="submit" disabled={!fresh || busy || !note.trim() || !auth.permits('incident:create')}>답변하고 다시 조사</button>
    </form>}
    <ErrorBox>{error}</ErrorBox>
  </section>;
}
