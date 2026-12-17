import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import type {AppActivity, WorkEvent} from '../src/ApplicationWorkTrace.tsx';
import {applicationFlow, isAppStep} from '../src/applicationFlow.ts';
import {semanticFlow} from '../src/semanticFlow.ts';
import {deriveStageBrief, type AppSource} from '../src/stageBrief.ts';
import {effortKo} from '../src/labels.ts';
import {object} from '../src/unified.ts';

const classifier: WorkEvent = {id: 1, at: 1, event: 'role_completed', data: {role: 'classifier', level: 1}};
const current = {analysis_routing: {effective_level: 2, team: {why_ko: '현재 팀', roles: [{role: 'specialist', model: 'model-current', effort: 'high'}]}}};

function routingBrief(saved: AppSource['saved'], roundEvents: WorkEvent[] = [classifier]) {
  const flow = applicationFlow({id: 'a', state: 'analyzing', stages: [{state: 'analysis_queued', occurred_at: 1}],
    events: [classifier], cursor: 1, has_more: false}, null);
  const {nodes, edges} = semanticFlow(flow);
  const node = nodes.find(row => row.semantic.kind === 'routing')!;
  const app: AppSource = {doc: {id: 'a', state: 'analyzing', environment: 'dev', service: 'inventory', created_at: 1, data: current},
    saved, events: roundEvents, roundEvents, observations: [], summary: {}};
  return deriveStageBrief({node, nodes, edges, app});
}

test('routing distinguishes a new round, a missing archive, and old role calls with model and effort', () => {
  assert.equal(routingBrief({}, []).facts.find(fact => fact.label === '배정한 팀')?.value, '팀 결정 전');
  assert.equal(routingBrief({closed_at: 2}).facts.find(fact => fact.label === '배정한 팀')?.value, '팀 기록 없음');
  const events: WorkEvent[] = ['analyst', 'verifier', 'patch'].map((role, index) => ({event: 'role_started',
    data: {role, model: 'old-model', effort: 'high'}, at: index + 2, id: index + 2}));
  assert.deepEqual(routingBrief({closed_at: 2}, events).steps.map(row => [row.title, row.detail]),
    [['원인 분석', 'old-model · 높음'], ['독립 검증', 'old-model · 높음']]);
});

type Snapshot = {doc: AppSource['doc']; activity: AppActivity};
function selectedBrief({doc, activity}: Snapshot, kind: 'routing' | 'investigation', round: number) {
  const flow = applicationFlow(activity, doc);
  const {nodes, edges} = semanticFlow(flow);
  const node = nodes.find(row => row.semantic.kind === kind &&
    row.semantic.members.some(step => isAppStep(step) && step.app.round === round));
  assert.ok(node, `${kind} card for round ${round}`);
  const archived = Array.isArray(doc.data.rounds) ? doc.data.rounds.find(row => object(row).round === round) : null;
  const saved = round === doc.data.round ? doc.data : object(archived);
  const roundIds = new Set(flow.nodes.filter(step => step.app.round === round).flatMap(step => step.app.eventIds));
  const stageIds = new Set(node.semantic.members.filter(isAppStep).flatMap(step => step.app.eventIds));
  const roundEvents = activity.events.filter(event => roundIds.has(event.id));
  const events = roundEvents.filter(event => stageIds.has(event.id));
  return deriveStageBrief({node, nodes, edges, app: {doc, saved, events, roundEvents, observations: [], summary: doc}});
}

const fixture = process.env.LIVEPROBE_RR_F_STAGE_FIXTURE;
if (fixture) {
  test('public stage and activity responses drive both rounds of routing and investigation', () => {
    const {finished, pending, teams} = JSON.parse(readFileSync(fixture, 'utf8'));
    for (const [index, expected] of teams.entries()) {
      const round = index + 1;
      const brief = selectedBrief(finished, 'routing', round);
      assert.equal(brief.facts.find(fact => fact.label === '팀 구성 이유')?.value, expected.why);
      assert.deepEqual(brief.steps.filter(step => step.key !== 'team-rules').map(step => step.title), expected.labels);
      for (const [i, {model, effort}] of expected.calls.entries()) {
        assert.ok(brief.steps[i].detail.includes(`${model} · ${effortKo(effort)}`), brief.steps[i].detail);
      }
      assert.equal(selectedBrief(finished, 'investigation', round).goals.find(goal => goal.key === 'review')?.state, 'ok');
    }
    assert.equal(selectedBrief(pending, 'investigation', 2).goals.find(goal => goal.key === 'review')?.state, 'open');
  });
}
