import { test } from 'node:test';
import assert from 'node:assert/strict';
import { handoffFallback } from '../src/narrative.ts';
import { historyResult } from '../src/history.ts';
import { incidentStatusKo } from '../src/labels.ts';
import { nextActionKo } from '../src/presentation.ts';

const proof = { cause_confirmed: false, ai_remediation: false, observations: [{}, {}] };
const incident = { status: 'resolved' as const, created_at: '2026-11-14T10:00:00Z', closed_at: '2026-11-14T10:01:00Z', handoff: { observed_recovery: proof } };

test('서버가 관측 회복 원인을 확인하면 결과와 배너에 확인된 사실을 표시한다', () => {
  const confirmed = { ...incident, handoff: { observed_recovery: { ...proof, cause_confirmed: true } } };
  const result = historyResult(confirmed)!;
  assert.equal(result.label, '정상 상태 확인');
  assert.equal(result.detail, '복구 원인 확인 · AI 조치 없음');
  assert.equal(result.bannerLabel, '정상 상태 확인 (AI 조치 없음)');
  assert.match(nextActionKo(confirmed), /정상 상태와 복구 원인을 확인/);

  // Narrative-only payloads (no recovery proof) never claim "AI 조치 없음": recovery_kind is also sent for plan recoveries.
  const narrativeOnly = { ...incident, handoff: null, recovery_kind: 'observed' as const };
  const plain = historyResult(narrativeOnly, [], false, { accountability: { status: 'explained' } })!;
  assert.equal(plain.detail, '복구 원인 확인');
  assert.equal(plain.bannerLabel, '정상 상태 확인');
  const status_reason = '정상 · 복구 원인 확인';
  assert.equal(historyResult({ ...narrativeOnly, status_reason })!.detail, '복구 원인 확인');
  assert.equal(historyResult({ ...narrativeOnly, status_reason_ko: status_reason })!.detail, '복구 원인 확인');
  assert.doesNotMatch(JSON.stringify(historyResult(narrativeOnly)), /AI 조치 없음/);
});

test('관측 회복은 자동 복구·원인 확정·AI 조치로 표시하지 않는다', () => {
  const fallback = handoffFallback(incident);
  assert.match(fallback.decisions[0].value_ko, /정상 상태 확인 · 원인 미확정 · AI 조치 없음/);
  const result = historyResult(incident)!;
  assert.equal(result.label, '정상 상태 확인');
  assert.equal(result.bannerLabel, '정상 상태 확인 (AI 조치 없음)');
  assert.equal(result.timeLabel, '정상 확인');
  assert.equal(result.detail, '원인 미확정 · AI 조치 없음');
  assert.equal(result.duration, '정상 확인까지 1분');
  assert.match(nextActionKo(incident), /원인은 미확정이며 AI 조치는 없었습니다/);
  assert.match(nextActionKo({ ...incident, handoff: null, recovery_kind: 'observed' }), /정상 상태를 확인/);
  assert.doesNotMatch(JSON.stringify({ fallback, result }), /자동 복구 완료/);
});

test('목록의 관측 회복 표식도 정상 확인으로 표시하고 기존 해결 이력은 바꾸지 않는다', () => {
  assert.equal(incidentStatusKo('resolved', 'observed'), '정상 상태 확인');
  assert.equal(incidentStatusKo('resolved'), '자동 복구 완료');
  assert.equal(historyResult({ ...incident, handoff: null, recovery_kind: 'observed' })!.label, '정상 상태 확인');
  assert.equal(historyResult({ ...incident, handoff: null })!.bannerLabel, '복구 완료');
  assert.equal(handoffFallback({ status: 'resolved', handoff: null }).decisions[0].value_ko, '자동 복구 완료');
});
