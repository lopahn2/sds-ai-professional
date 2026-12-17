import assert from 'node:assert/strict';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
import {chromium} from 'playwright';

test('standalone QA approval after human merge submits bound restore evidence', async t => {
  const origin = 'https://liveprobe.invalid';
  const id = 'rr-f-standalone';
  const state = 'awaiting_prd_approval';
  const endpoint = `${origin}/api/application/v1/incidents/${id}`;
  const image = `synthetic.invalid/orders@sha256:${'a'.repeat(64)}`;
  const fingerprint = {release_id: 'release-7', plan_sha256: 'b'.repeat(64), artifact_sha256: 'c'.repeat(64), image};
  const proof = {qa_receipt_id: 'd'.repeat(64), risk_sha256: 'e'.repeat(64)};
  const merge = {...fingerprint, human_merge_observed: true, expires_at: Date.now() / 1000 + 60};
  const release = {...fingerprint, protocol: 'dev-qa-prd/v3', valid: true, artifact: {image},
    stage_results: {dev: {verified: true}}, risk_sha256: proof.risk_sha256,
    risk: {schema: 'prd-risk/v9', assessment: 'complete', missing: [], destructive: true, approval_blocked: true,
      block_code: 'destructive_change_evidence_missing'},
    qa: {...fingerprint, receipt_id: proof.qa_receipt_id, accepted: true, outcome: 'passed', observed_image: image},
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
  let mergeObserved = true;
  const posts: unknown[] = [];
  await page.route('**/*', async route => {
    const request = route.request();
    switch (request.url()) {
      case `${origin}/`: return route.fulfill({contentType: 'text/html', body: '<!doctype html><div id="root"></div>'});
      case `${endpoint}/release`: return route.fulfill({json: {incident_id: id, state, release, direct_prd_approval_available: false}});
      case `${endpoint}?view=stage`: return route.fulfill({json: {id, state, data: {round: 2, merge_review: mergeObserved ? merge : undefined}}});
      case `${endpoint}/approve-prd`:
        assert.equal(request.method(), 'POST');
        posts.push(request.postDataJSON());
        return route.fulfill({json: {state: 'prd_deploy_queued'}});
      default: return route.abort();
    }
  });
  await page.goto(origin);
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  const form = page.getByRole('form', {name: 'prd 배포 승인', exact: true});
  const submit = form.getByRole('button', {name: 'prd 배포 승인'});
  await form.waitFor();
  assert.equal(await submit.isDisabled(), true);
  const approve = async () => {
    await form.getByLabel('백업 기록 위치').fill('  Backup record 7  ');
    await form.getByLabel('복원 확인 근거').fill('  복원 시험을 확인했습니다.  ');
    await form.getByRole('checkbox').check();
    await submit.click();
  };
  await approve();
  await page.getByText('prd 승인 결과를 기록했습니다.').waitFor();
  assert.deepEqual(posts, [{...fingerprint, ...proof, restore_evidence: {
    release_id: fingerprint.release_id, plan_sha256: fingerprint.plan_sha256,
    confirmed: true, backup_ref: 'Backup record 7', restore_check_ko: '복원 시험을 확인했습니다.',
  }}]);

  await page.reload();
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  await form.waitFor();
  mergeObserved = false;
  await approve();
  await page.getByText('릴리스 또는 승인 근거가 바뀌었습니다. 최신 내용을 확인하세요.').waitFor();
  assert.equal(posts.length, 1);
  assert.equal(await form.count(), 0);
});
