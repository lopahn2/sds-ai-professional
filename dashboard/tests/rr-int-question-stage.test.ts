import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { FlowNode, Narrative, QuestionCard } from '../src/api.ts';
import { semanticFlow } from '../src/semanticFlow.ts';
import { deriveStageBrief } from '../src/stageBrief.ts';

const question: QuestionCard = {
  kind: 'question', id: 19, incident_id: 1803, plan_id: 7, reason_code: 'no_confident_plan',
  status: 'open', question_ko: '현재 근거로는 확실한 조치 계획을 만들 수 없습니다.',
  known_ko: [], missing_ko: [], answer: null, answered_at: null, answered_by: null, created_at: null,
};

function stage(status: string, answer: string | null = null) {
  const card = { ...question, status, answer };
  const source: FlowNode = {
    id: `question:${card.id}`, type: 'question', label: '운영자 질문', status: status === 'answered' ? 'done' : 'running',
    role: null, role_ko: null, model: null, effort: null, tokens: null, cost_usd: null, duration_ms: null,
    job_ko: null, at: null, inputs: [], conclusion_ko: question.question_ko, conclusion_raw: null, depth: 0, lane: 0,
    group: null, card,
  };
  const data = { flow: { nodes: [source], edges: [] } } as unknown as Narrative;
  const { nodes, edges } = semanticFlow(data.flow);
  const [node] = nodes;
  assert.equal(node.semantic.kind, 'question');
  return { id: node.id, status: node.status, lead: deriveStageBrief({ node, nodes, edges, core: { data, preparing: false } }).lead };
}

test('one question stage follows the open, re-investigating and completed states', () => {
  const open = stage('open');
  assert.equal(open.lead, question.question_ko);
  assert.deepEqual(stage('reinvestigating'), { id: open.id, status: 'running', lead: '재조사 중' });
  assert.deepEqual(stage('answered'), { id: open.id, status: 'done', lead: '재조사 완료' });
});

test('an operator answer still appears in the same question stage', () => {
  const open = stage('open');
  assert.deepEqual(stage('answered', '운영자가 배포 시각을 확인했습니다.'),
    { id: open.id, status: 'done', lead: '답변 받음 · 운영자가 배포 시각을 확인했습니다.' });
});
