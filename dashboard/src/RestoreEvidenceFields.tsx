import { summaryKo } from './presentation';
import { matchingFingerprint, object, qaProtocol, releaseProof, type Data } from './unified';

export function restoreEvidenceRequired(release: Data, data: Data): boolean {
  if (qaProtocol(release) && object(release.risk).destructive === true) return true;
  const question = object(data.application_question);
  return question.state === 'open' && question.code === 'destructive_change_evidence_missing'
    && question.round === (data.round ?? 1) && typeof release.release_id === 'string'
    && typeof release.plan_sha256 === 'string' && question.release_id === release.release_id
    && question.plan_sha256 === release.plan_sha256;
}

export function releaseApprovalProof(release: Data, now = Date.now()): Data | null {
  if (!qaProtocol(release)) return releaseProof(release, now);
  const qa = object(release.qa), risk = object(release.risk), infra = object(release.infra);
  if (risk.schema !== 'prd-risk/v9' || !['complete', 'incomplete'].includes(String(risk.assessment))
      || !Array.isArray(risk.missing) || risk.missing.length) return null;
  if (risk.destructive !== true) return releaseProof(release, now);
  if (risk.block_code !== 'destructive_change_evidence_missing'
      || release.valid !== true || !matchingFingerprint(qa, release)
      || object(object(release.stage_results).dev).verified !== true
      || qa.accepted !== true || qa.outcome !== 'passed' || qa.observed_image !== qa.image
      || !/^[a-f0-9]{64}$/.test(String(qa.receipt_id)) || !/^[a-f0-9]{64}$/.test(String(release.risk_sha256))) return null;
  if (release.infra_gate != null && (infra.release_id !== release.release_id || !['verified', 'not_required'].includes(String(infra.state))
      || (release.infra_gate === 'verified' && infra.state !== 'verified'))) return null;
  return {qa_receipt_id: qa.receipt_id, risk_sha256: release.risk_sha256};
}

type Props = {
  risk: Data;
  disabled: boolean;
  backupRef: string;
  restoreCheck: string;
  onBackup: (value: string) => void;
  onRestore: (value: string) => void;
};

export function RestoreEvidenceFields({risk, disabled, backupRef, restoreCheck, onBackup, onRestore}: Props) {
  const files = Array.isArray(risk.changed_files) ? risk.changed_files.map(object) : [];
  const statements = [...new Set(files.flatMap(file => Array.isArray(file.statements) ? file.statements : [])
    .filter((label): label is string => typeof label === 'string' && /^[A-Z …]{1,24}$/.test(label)))];
  return <fieldset disabled={disabled}>
    <legend>이 릴리스의 백업·복원 근거</legend>
    <p>{summaryKo(risk.preservation_ko, '데이터 변경 전 백업과 복원 가능 여부를 확인하세요.')}</p>
    {statements.length > 0 && <p>변경 파일에서 관측한 구문 · {statements.join(' · ')}</p>}
    <label>백업 기록 위치<input maxLength={500} required value={backupRef} onChange={e => onBackup(e.target.value)}/></label>
    <label>복원 확인 근거<textarea maxLength={2000} required value={restoreCheck} onChange={e => onRestore(e.target.value)}/></label>
  </fieldset>;
}
