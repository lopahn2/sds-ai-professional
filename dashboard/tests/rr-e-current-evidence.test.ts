import test from 'node:test';
import assert from 'node:assert/strict';
import { applicationFlow } from '../src/applicationFlow.ts';
import { semanticFlow } from '../src/semanticFlow.ts';
import { deriveStageBrief, type AppSource } from '../src/stageBrief.ts';

test('the Application evidence brief keeps historical observations out of the situation', () => {
  const old = 'E1-order', latest = 'followup:latest';
  const oldReading = '최초 주문 요청이 실패했습니다.';
  const currentReading = '후속 주문 응답을 기록했습니다.';
  const previous = { kind: 'previous_observation', label_ko: '이전 관측', detail_ko: '이전 수집 자료 1건',
    refs: [old], severity: 'info' };
  const saved = {
    collection: { current_evidence_refs: [latest] },
    evidence_assessment: { verdict: { state: 'not_determined', label_ko: '판단 보류',
      detail_ko: '최신 수집에서 새 실패 신호가 확인되지 않았습니다.' }, findings: [previous] },
    evidence_digest: { state: 'ready', lines: [
      {text_ko: oldReading, refs: [old]},
      ...[currentReading, '서비스가 복구되어 정상입니다.', '후속 기록을 남겼습니다.']
        .map(text_ko => ({text_ko, refs: [latest]})),
    ] },
  };
  const doc = {id: 'round8', state: 'collecting', environment: 'dev', service: 'order', created_at: 100, data: saved};
  const {nodes, edges} = semanticFlow(applicationFlow(null, doc));
  const node = nodes.find(n => n.semantic.kind === 'evidence')!;
  const observations: AppSource['observations'] = [
    {id: old, source: 'pod_log', service: 'order', at: 100, ko: oldReading, state: 'ready'},
    {id: latest, source: 'pod_log', service: 'order', at: 120, ko: currentReading, state: 'ready'},
  ];
  const view = deriveStageBrief({node, nodes, edges,
    app: {doc, saved, events: [], roundEvents: [], observations, summary: {}}});
  assert.equal(view.lead, '판단 보류');
  assert.equal(view.verdict?.state, 'not_determined');
  assert.deepEqual(view.facts, [{label: '수집', value: '최신 수집 결과 1건'}]);
  assert.deepEqual(view.checklist, [previous]);
  assert.equal(view.summary, null);
  assert.doesNotMatch(JSON.stringify(view), /최초 주문 요청이 실패했습니다|서비스가 복구되어 정상입니다/);

  saved.evidence_assessment.verdict = {state: 'fault_observed', label_ko: '실패 신호 관측', detail_ko: '최신 실패 신호가 있습니다.'};
  saved.evidence_digest.lines[2] = {text_ko: '후속 관측에 실패 신호가 있습니다.', refs: [latest]};
  const fault = deriveStageBrief({node, nodes, edges,
    app: {doc, saved, events: [], roundEvents: [], observations, summary: {}}});
  assert.deepEqual(fault.summary?.lines.map(line => line.refs), [[latest], [latest], [latest]]);
  assert.doesNotMatch(JSON.stringify(fault), new RegExp(oldReading));

  saved.evidence_assessment.verdict = {state: 'currently_healthy', label_ko: '현재 정상', detail_ko: '서비스가 정상입니다.'};
  const legacy = deriveStageBrief({node, nodes, edges,
    app: {doc, saved, events: [], roundEvents: [], observations, summary: {}}});
  assert.equal(legacy.verdict, null);
  assert.doesNotMatch(JSON.stringify(legacy), /현재 정상|서비스가 정상/);
});
