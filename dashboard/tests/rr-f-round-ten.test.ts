import assert from 'node:assert/strict';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
import {chromium} from 'playwright';
import type {Data} from '../src/unified.ts';

const origin = 'https://liveprobe.invalid';
const appId = 'saved-v2-application';
const state = 'awaiting_prd_approval';
const round = 2;
const image = `synthetic.invalid/orders@sha256:${'a'.repeat(64)}`;
const fingerprint = {release_id: 'saved-v2-release', plan_sha256: 'b'.repeat(64), artifact_sha256: 'c'.repeat(64), image};
const backup = 'Backup record 17';
const restore = '복원 시험을 확인했습니다.';

for (const mode of ['standalone', 'linked'] as const) {
  test(`${mode} approval sends restore evidence for the server's saved v2 release`, async t => {
    const native = mode === 'standalone';
    const nativeEndpoint = `${origin}/api/application/v1/incidents/${appId}`;
    const linkedEndpoint = `${origin}/api/incidents/17/code-action`;
    const endpoint = native ? nativeEndpoint : linkedEndpoint;
    const expires_at = Date.now() / 1000 + 600;
    const release = {
      ...fingerprint, protocol: 'dev-prd/v2', valid: true, artifact: {image}, stage_results: {dev: {verified: true}},
      user_test: {...fingerprint, id: 'saved-user-test', kind: 'human', passed: true, invalidated: false, expires_at},
    };
    const application = {id: appId, state, data: {round, merge_review: {...fingerprint, human_merge_observed: true, expires_at},
      application_question: {state: 'open', code: 'destructive_change_evidence_missing', question_id: 'restore-v2', round,
        release_id: fingerprint.release_id, plan_sha256: fingerprint.plan_sha256, question_ko: '복원 근거를 확인해 주세요.'}}};
    const record = {incident_id: appId, state, release, direct_prd_approval_available: native};
    const summary = {linked: true, enabled: true, state, incident_id: 17, action_id: 'action-17', application_id: appId};
    const linked = {summary, application, release: record, events: []};
    const component = native
      ? `<NativeReleaseReview id="${appId}" state="${state}" onChange={() => {}} decisionOnly/>`
      : `<CodeActionCard id="17" summary={${JSON.stringify(summary)}} summaryError={false} problem="" onChange={() => {}} decisionOnly/>`;
    const bundle = await build({
      stdin: {resolveDir: fileURLToPath(new URL('..', import.meta.url)), loader: 'tsx', contents: `
        import {createRoot} from 'react-dom/client';
        import {NativeReleaseReview} from './src/NativeReleaseReview';
        import {CodeActionCard} from './src/CodeActionCard';
        createRoot(document.getElementById('root')!).render(${component});
      `},
      bundle: true, jsx: 'automatic', loader: {'.css': 'empty'}, write: false,
    });
    const browser = await chromium.launch({args: process.platform === 'darwin' ? ['--single-process', '--disable-gpu'] : []});
    t.after(() => browser.close());
    const context = await browser.newContext({serviceWorkers: 'block'});
    await context.addCookies([{name: 'lp_operator_csrf', value: `${'a'.repeat(64)}.${'b'.repeat(64)}`, url: origin}]);
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const posts: Data[] = [];
    await page.route('**/*', async route => {
      const request = route.request(), url = request.url();
      if (url === `${origin}/`) return route.fulfill({contentType: 'text/html', body: '<!doctype html><div id="root"></div>'});
      if (url === `${nativeEndpoint}/release`) return route.fulfill({json: record});
      if (url === nativeEndpoint) return route.fulfill({json: application});
      if (url === `${nativeEndpoint}?view=stage`) return route.fulfill({json: {id: appId, state, data: {round}}});
      if (url === `${linkedEndpoint}/detail`) return route.fulfill({json: linked});
      if (request.method() === 'POST' && url === `${endpoint}/approve-prd`) {
        posts.push(request.postDataJSON() as Data);
        return route.fulfill({json: {state: 'prd_deploy_queued'}});
      }
      return route.abort();
    });
    await page.goto(origin);
    await page.addScriptTag({content: bundle.outputFiles[0].text});
    const form = page.getByRole('form', {name: 'prd 배포 승인'});
    const confirm = form.getByRole('checkbox');
    await form.getByLabel('백업 기록 위치').waitFor();
    assert.equal(await confirm.isDisabled(), true);
    await form.getByLabel('백업 기록 위치').fill(backup);
    assert.equal(await confirm.isDisabled(), true);
    await form.getByLabel('복원 확인 근거').fill(restore);
    await confirm.check();
    const responsePromise = page.waitForResponse(`${endpoint}/approve-prd`);
    await form.getByRole('button', {name: 'prd 배포 승인'}).click();
    assert.equal((await responsePromise).status(), 200);
    assert.deepEqual(posts, [{...fingerprint, user_test_id: release.user_test.id, restore_evidence: {
      release_id: fingerprint.release_id, plan_sha256: fingerprint.plan_sha256,
      confirmed: true, backup_ref: backup, restore_check_ko: restore,
    }}]);
  });
}
