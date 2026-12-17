import {test} from 'node:test';
import assert from 'node:assert/strict';

import {applicationFlow} from '../src/applicationFlow.ts';
import {semanticFlow} from '../src/semanticFlow.ts';
import {appClaims, deriveStageBrief, qaOutcome, type AppSource} from '../src/stageBrief.ts';

function brief(state: string, kind: string, saved: Record<string, unknown>) {
  const doc = {id: 'rr-e', state, environment: 'dev', service: 'order', created_at: 100, data: saved};
  const {nodes, edges} = semanticFlow(applicationFlow(null, doc));
  const node = nodes.find(n => n.semantic.kind === kind);
  assert.ok(node);
  const app: AppSource = {doc, saved, events: [], roundEvents: [], observations: [], summary: {}};
  return deriveStageBrief({node, nodes, edges, app});
}

test('qa distinguishes a passed receipt, accepted failures, missing tests and rejection', () => {
  for (const [accepted, outcome, expected] of [
    [true, 'passed', '자동 QA 통과'], [true, 'failed', '자동 QA 실패'], [true, 'unverifiable', '자동 QA 검증 불가'],
    [true, 'tests_missing', '자동 QA 시험 누락'], [false, 'passed', '자동 QA 영수증 반려'],
  ]) assert.equal(qaOutcome({accepted, outcome}), expected);
});

test('qa retry shows both receipt outcomes and the matching screenshots', () => {
  const failed = {receipt_id: 'one', accepted: true, outcome: 'failed', reason: 'wrong_total',
    steps: [{id: 'flow/dom', status: 'failed', screenshot_sha256: 'a'.repeat(64)}], screenshot_steps_kept: ['flow/dom']};
  const passed = {receipt_id: 'two', accepted: true, outcome: 'passed',
    steps: [{id: 'flow/dom', status: 'passed', screenshot_sha256: 'b'.repeat(64)}], screenshot_steps_kept: ['flow/dom']};
  const view = brief('qa_passed', 'dev_validation', {release: {qa: passed}, qa_history: [failed, passed]});
  assert.match(view.lead, /자동 QA 통과/);
  assert.deepEqual(view.steps.map(step => [step.key, step.done, step.failed, step.image?.split('/').at(-1)]),
    [['one/flow/dom', false, true, 'a'.repeat(64)], ['two/flow/dom', true, false, 'b'.repeat(64)]]);
  assert.ok(view.facts.some(f => f.value.includes('자동 QA 실패') && f.value.includes('wrong_total')));
});

test('a missing upload is reported and its thumbnail is omitted', () => {
  const qa = {accepted: true, outcome: 'failed', receipt_id: 'missing', screenshot_capture_complete: false,
    screenshot_steps_kept: [], steps: [{id: 'flow/dom', status: 'failed', screenshot_sha256: 'a'.repeat(64)}]};
  const view = brief('qa_failed', 'dev_validation', {release: {qa}});
  assert.equal(view.steps[0].image, undefined);
  assert.ok(view.facts.some(f => f.value === '실행한 단계와 보관된 화면이 일치하지 않습니다.'));
});

test('a rejected retried claim preserves the server reason and false quote without acceptance', () => {
  const checks = [
    {call_id: 'first', index: 0, cause_ko: '입력 확인이 필요합니다.', verdict: 'supported', accepted: false,
      reasons: ['citation_not_grounded'], quotes: [{ref: 'E1-order', quote: 'made up', verified: false}]},
    {call_id: 'retry', index: 0, cause_ko: '입력 확인이 필요합니다.', verdict: 'unconfirmed', accepted: false,
      reasons: ['citation_not_grounded'], quotes: [{ref: 'E99', quote: 'missing', verified: false, unknown_ref: true}]},
  ];
  const table = appClaims(undefined, [], checks)!;
  assert.deepEqual(table.rows.map(row => [row.accepted, row.quotes.length, row.reason_raw]),
    [[false, 0, 'citation_not_grounded'], [false, 0, 'citation_not_grounded']]);
  assert.equal(table.verified_quote_count, 0);
  assert.deepEqual(table.forged.map(row => row.quote), ['made up', 'missing']);
  assert.deepEqual(table.unknown_refs, ['E99']);
});

test('skipped and unobserved tests do not count as failures before or after a fix', () => {
  const ids = ['absent-before', 'skipped-after', 'fixed-error'];
  const view = brief('test_build_passed', 'test_build', {patch: {tests_added: ids}, test_build: {tests: {
    total: 3, failed: 0, executed_tests: [
      {phase: 'after', id: ids[0], status: 'passed'},
      {phase: 'before', id: ids[1], status: 'skipped'},
      {phase: 'after', id: ids[1], status: 'skipped'},
      {phase: 'before', id: ids[2], status: 'error'},
      {phase: 'after', id: ids[2], status: 'passed'},
    ],
  }}});
  assert.equal(view.lead, '수정 전 실패한 시험 1개가 수정 후 통과');
  assert.ok(view.facts.some(f => f.value === '수정 전 미관측 → 수정 후 통과'));
  assert.ok(view.facts.some(f => f.value === '수정 전 건너뜀 → 수정 후 건너뜀'));
  assert.ok(!view.facts.some(f => f.label === '수정 후 실패한 시험'));
});

test('Application evidence shows the current verdict and sourced inquiry without exception frames', () => {
  const observation = {kind: 'evidence_inquiry', label_ko: '추가 조사 결과', detail_ko: '새 근거를 수집했습니다.',
    refs: ['followup:ready'], severity: 'info'};
  const view = brief('collecting', 'evidence', {evidence_assessment: {
    verdict: {state: 'not_determined', label_ko: '판단 보류', detail_ko: '새 실패 신호가 확인되지 않았습니다.'},
    findings: [observation],
  }});
  assert.equal(view.verdict?.state, 'not_determined');
  assert.equal(view.lead, '판단 보류');
  assert.deepEqual(view.checklist, [observation]);
});
