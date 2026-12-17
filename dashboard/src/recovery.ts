import type { Accountability } from './accountability.ts';
import type { Incident } from './api.ts';

export type RecoveryIncident = Pick<Incident, 'status' | 'handoff' | 'recovery_kind' | 'status_reason' | 'status_reason_ko'>;

export function observedRecovery(i: RecoveryIncident, accountability?: Pick<Accountability, 'status'> | null) {
  const proof = i.handoff?.observed_recovery as {
    ai_remediation?: boolean | null; cause_confirmed?: boolean; applied_action_id?: number; plan_id?: number;
  } | undefined;
  if (i.status !== 'resolved' || proof?.applied_action_id != null || proof?.plan_id != null || proof?.ai_remediation === true) return null;
  if (i.recovery_kind !== 'observed' && proof?.ai_remediation !== false) return null;
  // "AI 조치 없음" is a claim: make it only when the server's recovery proof says so explicitly. `recovery_kind`
  // alone is also sent for plan-verified recoveries, so it only supports "정상 상태 확인".
  const noAiAction = proof?.ai_remediation === false;

  // Older payloads may only record the engine's confirmation in the status reason.
  const causeConfirmed = proof?.cause_confirmed === true || accountability?.status === 'explained'
    || (i.status_reason ?? i.status_reason_ko) === '정상 · 복구 원인 확인';
  return { causeConfirmed, noAiAction };
}
