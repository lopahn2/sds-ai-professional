import assert from 'node:assert/strict';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
import {chromium} from 'playwright';

test('standalone approval displays high risk before confirming a release that needs no restore evidence', async t => {
  const origin = 'https://liveprobe.invalid';
  const id = 'rr-f-high-risk';
  const state = 'awaiting_prd_approval';
  const endpoint = `${origin}/api/application/v1/incidents/${id}`;
  const image = `synthetic.invalid/orders@sha256:${'a'.repeat(64)}`;
  const fingerprint = {release_id: 'release-8', plan_sha256: 'b'.repeat(64), artifact_sha256: 'c'.repeat(64), image};
  const merge = {...fingerprint, human_merge_observed: true, expires_at: Date.now() / 1000 + 60};
  const release = {...fingerprint, protocol: 'dev-qa-prd/v3', valid: true, artifact: {image},
    stage_results: {dev: {verified: true}}, risk_sha256: 'e'.repeat(64),
    risk: {schema: 'prd-risk/v9', assessment: 'complete', missing: [], destructive: false,
      approval_blocked: false, classification_risk: 'high'},
    qa: {...fingerprint, receipt_id: 'd'.repeat(64), accepted: true, outcome: 'passed', observed_image: image},
  };
  const bundle = await build({
    stdin: {resolveDir: fileURLToPath(new URL('..', import.meta.url)), loader: 'tsx', contents: `
      import {createRoot} from 'react-dom/client';
      import {NativeReleaseReview} from './src/NativeReleaseReview';
      createRoot(document.getElementById('root')!).render(<NativeReleaseReview id="${id}" state="${state}" onChange={() => {}} decisionOnly/>);
    `},
    bundle: true, jsx: 'automatic', write: false,
  });
  const browser = await chromium.launch({args: process.platform === 'darwin' ? ['--single-process', '--disable-gpu'] : []});
  t.after(() => browser.close());
  const context = await browser.newContext({serviceWorkers: 'block'});
  await context.addCookies([{name: 'lp_operator_csrf', value: `${'a'.repeat(64)}.${'b'.repeat(64)}`, url: origin}]);
  const page = await context.newPage();
  page.setDefaultTimeout(5000);
  await page.route('**/*', route => {
    switch (route.request().url()) {
      case `${origin}/`: return route.fulfill({contentType: 'text/html', body: '<!doctype html><div id="root"></div>'});
      case `${endpoint}/release`: return route.fulfill({json: {incident_id: id, state, release, direct_prd_approval_available: false}});
      case `${endpoint}?view=stage`: return route.fulfill({json: {id, state, data: {round: 1, merge_review: merge}}});
      default: return route.abort();
    }
  });

  await page.goto(origin);
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  const form = page.getByRole('form', {name: 'prd 배포 승인', exact: true});
  await form.waitFor();
  assert.equal(await form.getByRole('button', {name: 'prd 배포 승인'}).isDisabled(), true);
  assert.equal(await form.getByLabel('백업 기록 위치').count(), 0);
  assert.equal(await form.getByText('고위험으로 분류한 변경입니다. 영향 범위와 복구 방법을 확인하세요.', {exact: true}).isVisible(), true);
});
