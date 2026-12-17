import assert from 'node:assert/strict';
import test, {type TestContext} from 'node:test';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
import {chromium} from 'playwright';
import type {Data} from '../src/unified.ts';

const origin = 'https://liveprobe.invalid';
const id = 'native-17';
const endpoint = `${origin}/api/application/v1/incidents/${id}`;
const state = 'awaiting_prd_approval';
const image = `synthetic.invalid/orders@sha256:${'a'.repeat(64)}`;
const fingerprint = {release_id: 'release-17', plan_sha256: 'b'.repeat(64), artifact_sha256: 'c'.repeat(64), image};
const proof = {qa_receipt_id: 'd'.repeat(64), risk_sha256: 'e'.repeat(64)};
const pr = {pr_number: 17, pr_head: 'f'.repeat(40)};
const release = {
  ...fingerprint, protocol: 'dev-qa-prd/v3', valid: true, artifact: {image},
  pull_request: {state: 'published', pr_number: pr.pr_number, head_commit: pr.pr_head, url: 'https://github.com/owner/orders/pull/17'},
  stage_results: {dev: {verified: true}}, risk_sha256: proof.risk_sha256,
  risk: {schema: 'prd-risk/v9', assessment: 'complete', missing: [], destructive: true, approval_blocked: true,
    block_code: 'destructive_change_evidence_missing', changed_files: [{statements: ['DELETE … FROM']}]},
  qa: {...fingerprint, receipt_id: proof.qa_receipt_id, accepted: true, outcome: 'passed', observed_image: image},
};

async function mountReview(t: TestContext, humanMerge = false) {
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
  const posts: Data[] = [];
  let current: Data = humanMerge ? {...release, pull_request: null} : release;
  let merge: Data | undefined;
  await page.route('**/*', async route => {
    const request = route.request(), url = request.url();
    if (url === `${origin}/`) return route.fulfill({contentType: 'text/html', body: '<!doctype html><div id="root"></div>'});
    if (url === `${endpoint}/release`) return route.fulfill({json: {incident_id: id, state, release: current}});
    if (url === `${endpoint}?view=stage`) return route.fulfill({json: {id, state, data: {round: 3, merge_review: merge}}});
    if (request.method() === 'POST' && url === `${endpoint}/review-merge`) {
      posts.push(request.postDataJSON() as Data);
      merge = {...fingerprint, human_merge_observed: true, expires_at: Date.now() / 1000 + 60};
      return route.fulfill({json: {state, merge_review: merge}});
    }
    if (request.method() === 'POST' && url === `${endpoint}/approve-prd`) {
      posts.push(request.postDataJSON() as Data);
      return route.fulfill({json: {state: 'merge_queued'}});
    }
    return route.abort();
  });
  await page.goto(origin);
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  const form = page.getByRole('form', {name: humanMerge ? '사람 병합 확인' : 'prd 배포 승인(PR 병합 포함)'});
  await form.waitFor();
  return {page, posts, form, replaceRelease(next: typeof release) { current = next; }};
}

test('standalone NativeReleaseReview sends the restore confirmation for the exact release', async t => {
  const {page, posts, form} = await mountReview(t);
  await form.getByText('DELETE … FROM', {exact: false}).waitFor();
  const confirm = form.getByRole('checkbox');
  const submit = form.getByRole('button', {name: 'prd 배포 승인(PR 병합 포함)'});
  assert.equal(await confirm.isDisabled(), true);
  await form.getByLabel('백업 기록 위치').fill('  Backup record 17  ');
  assert.equal(await confirm.isDisabled(), true);
  await form.getByLabel('복원 확인 근거').fill('  복원 시험을 확인했습니다.  ');
  assert.equal(await submit.isDisabled(), true);
  await confirm.check();
  await submit.click();
  await page.getByText('prd 승인 결과를 기록했습니다.').waitFor();
  assert.deepEqual(posts, [{...fingerprint, ...proof, ...pr, restore_evidence: {
    release_id: fingerprint.release_id, plan_sha256: fingerprint.plan_sha256,
    confirmed: true, backup_ref: 'Backup record 17', restore_check_ko: '복원 시험을 확인했습니다.',
  }}]);
});

test('standalone v3 reviews a human merge before offering production approval', async t => {
  const {page, posts, form} = await mountReview(t, true);
  assert.equal(await page.getByRole('form', {name: 'prd 배포 승인', exact: true}).count(), 0);
  await form.getByLabel('병합된 PR 번호').fill('17');
  await form.getByRole('checkbox').check();
  await form.getByRole('button', {name: '사람 병합 확인'}).click();
  await page.getByText('사람 병합 확인 결과를 기록했습니다.').waitFor();
  assert.deepEqual(posts, [{...fingerprint, pr_number: 17}]);
  const approval = page.getByRole('form', {name: 'prd 배포 승인', exact: true});
  await approval.getByLabel('백업 기록 위치').waitFor();
  assert.equal(await approval.getByRole('button', {name: 'prd 배포 승인'}).isDisabled(), true);
});

test('standalone NativeReleaseReview discards entered restore evidence when its release changes', async t => {
  const {page, posts, replaceRelease, form} = await mountReview(t);
  const backup = form.getByLabel('백업 기록 위치');
  const restore = form.getByLabel('복원 확인 근거');
  await backup.fill('Previous backup');
  await restore.fill('이전 릴리스의 복원 시험을 확인했습니다.');
  await form.getByRole('checkbox').check();
  const next = {release_id: 'release-18', plan_sha256: '1'.repeat(64)};
  replaceRelease({...release, ...next, qa: {...release.qa, ...next}});
  await form.getByRole('button', {name: 'prd 배포 승인(PR 병합 포함)'}).click();
  await page.getByText('릴리스 또는 승인 근거가 바뀌었습니다. 최신 내용을 확인하세요.').waitFor();
  assert.deepEqual(posts, []);
  assert.equal(await backup.inputValue(), '');
  assert.equal(await restore.inputValue(), '');
  assert.equal(await form.getByRole('checkbox').isDisabled(), true);
});
