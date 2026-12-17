import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {applicationFlow} from '../src/applicationFlow.ts';
import {semanticFlow} from '../src/semanticFlow.ts';
import {deriveStageBrief} from '../src/stageBrief.ts';

test('dev QA card shows the post-browser observation error and retained screenshots', () => {
  const hash = 'a'.repeat(64);
  const fixture = process.argv[2] ? JSON.parse(readFileSync(process.argv[2], 'utf8')) : {
    images: ['/api/application/v1/incidents/rr-e/qa-artifacts/' + hash],
    stepCount: 2,
    doc: {id: 'rr-e', state: 'qa_failed', service: 'catalog', environment: 'dev', created_at: 100,
      data: {release: {qa: {accepted: true, outcome: 'unverifiable', reason: 'dev_deployment_observation_failed',
        browser_reason: 'qa_browser_run_failed', receipt_id: 'partial', screenshot_capture_complete: false,
        screenshot_steps_kept: ['catalog/open'],
        steps: [{id: 'catalog/open', status: 'passed', screenshot_sha256: hash}, {id: 'catalog/input', status: 'passed'}],
      }}}},
  };
  const {doc, images, stepCount} = fixture;
  const {nodes, edges} = semanticFlow(applicationFlow(null, doc));
  const node = nodes.find(n => n.semantic.kind === 'dev_validation');
  assert.ok(node);
  const brief = deriveStageBrief({node, nodes, edges,
    app: {doc, saved: doc.data, events: [], roundEvents: [], observations: [], summary: {}}});
  assert.match(brief.lead, /자동 QA 검증 불가/);
  const qa = brief.facts.find(fact => fact.label === 'UI 관통 시험');
  assert.match(qa?.value ?? '', /dev_deployment_observation_failed/);
  if (images.length < stepCount) assert.match(qa?.value ?? '', /qa_browser_run_failed/);
  assert.equal(brief.steps.length, stepCount);
  assert.deepEqual(brief.steps.flatMap(step => step.image ? [step.image] : []), images);
});
