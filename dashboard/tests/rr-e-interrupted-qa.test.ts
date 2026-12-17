import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {applicationFlow} from '../src/applicationFlow.ts';
import {semanticFlow} from '../src/semanticFlow.ts';
import {deriveStageBrief} from '../src/stageBrief.ts';

test('interrupted browser QA shows both journaled steps, one retained image and a mismatch', () => {
  // The runner regression supplies the real stage API response when run through Python.
  const hash = 'a'.repeat(64);
  const fixture = process.argv[2] ? JSON.parse(readFileSync(process.argv[2], 'utf8')) : {
    image: '/api/application/v1/incidents/rr-e/qa-artifacts/' + hash,
    doc: {id: 'rr-e', state: 'qa_failed', service: 'catalog', environment: 'dev', created_at: 100,
      data: {release: {qa: {accepted: true, outcome: 'unverifiable', reason: 'qa_browser_run_failed', receipt_id: 'partial',
        screenshot_capture_complete: false, screenshot_steps_kept: ['catalog/open'],
        steps: [{id: 'catalog/open', status: 'passed', screenshot_sha256: hash}, {id: 'catalog/input', status: 'passed'}],
      }}}},
  };
  const {doc, image} = fixture;
  const {nodes, edges} = semanticFlow(applicationFlow(null, doc));
  const node = nodes.find(n => n.semantic.kind === 'dev_validation');
  assert.ok(node);
  const brief = deriveStageBrief({node, nodes, edges,
    app: {doc, saved: doc.data, events: [], roundEvents: [], observations: [], summary: {}}});
  assert.match(brief.lead, /자동 QA 검증 불가/);
  assert.ok(brief.facts.some(fact => fact.value.includes('2단계 중 2단계 통과')));
  assert.ok(brief.facts.some(fact => fact.value === '실행한 단계와 보관된 화면이 일치하지 않습니다.'));
  assert.deepEqual(brief.steps.map(step => [step.key.split('/').at(-1), step.done, step.image]),
    [['open', true, image], ['input', true, undefined]]);
});
