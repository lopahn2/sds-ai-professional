import assert from 'node:assert/strict';
import test, {type TestContext} from 'node:test';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
import {chromium} from 'playwright';
import type {CodeActionDetail, Data} from '../src/unified.ts';

const origin = 'https://liveprobe.invalid';
const endpoint = `${origin}/api/incidents/17/code-action`;
const appId = 'app-17';
const state = 'awaiting_prd_approval';
const image = `synthetic.invalid/orders@sha256:${'a'.repeat(64)}`;
const fingerprint = {release_id: 'release-17', plan_sha256: 'b'.repeat(64), artifact_sha256: 'c'.repeat(64), image};
const binding = {question_id: 'question-17', round: 3, release_id: fingerprint.release_id, plan_sha256: fingerprint.plan_sha256};
const approvalProof = {qa_receipt_id: 'd'.repeat(64), risk_sha256: 'e'.repeat(64)};
const questionText = '이 릴리스의 데이터 변경과 복원 근거를 확인해 주세요.';

function fixture(assessment: 'complete' | 'incomplete'): CodeActionDetail {
  const code = 'destructive_change_evidence_missing';
  const release = {
    ...fingerprint, protocol: 'dev-qa-prd/v3', valid: true, artifact: {image},
    stage_results: {dev: {verified: true}}, risk_sha256: approvalProof.risk_sha256,
    risk: {schema: 'prd-risk/v9', assessment, missing: assessment === 'incomplete' ? ['rollback_unspecified'] : [],
      destructive: true, approval_blocked: true, block_code: code},
    qa: {...fingerprint, receipt_id: approvalProof.qa_receipt_id, accepted: true, outcome: 'passed', observed_image: image},
  };
  return {
    summary: {enabled: true, linked: true, incident_id: 17, action_id: 'action-17', application_id: appId,
      state, phase: 'approval', state_ko: 'prd 승인 대기', summary_ko: '', next_ko: '',
      runner_observed: true, observed_at: null, eligible: false, blocked_code: null},
    application: {id: appId, state, created_at: 1, environment: 'dev', service: 'orders', system: 'fixture', reason: 'synthetic',
      data: {round: binding.round, application_question: {...binding, code, state: 'open', question_ko: questionText},
        merge_review: {...fingerprint, human_merge_observed: true, expires_at: Date.now() / 1000 + 600}}},
    release: {incident_id: appId, state, release},
    events: [],
  };
}

async function mountCard(t: TestContext, detail: CodeActionDetail) {
  // The card and its decision mount mirror the linked IncidentRoom placements.
  const bundle = await build({
    stdin: {resolveDir: fileURLToPath(new URL('..', import.meta.url)), loader: 'tsx', contents: `
      import {createRoot} from 'react-dom/client';
      import {CodeActionCard} from './src/CodeActionCard';
      const props = {id: '17', summary: ${JSON.stringify(detail.summary)}, summaryError: false, problem: '', onChange() {}};
      createRoot(document.getElementById('root')!).render(<><CodeActionCard {...props}/><CodeActionCard {...props} decisionOnly/></>);
    `},
    bundle: true, jsx: 'automatic', loader: {'.css': 'empty'}, write: false,
  });
  const browser = await chromium.launch({args: process.platform === 'darwin' ? ['--single-process', '--disable-gpu'] : []});
  t.after(() => browser.close());
  const context = await browser.newContext({serviceWorkers: 'block'});
  await context.addCookies([{name: 'lp_operator_csrf', value: `${'a'.repeat(64)}.${'b'.repeat(64)}`, url: origin}]);
  const page = await context.newPage();
  page.setDefaultTimeout(5000);
  const posts: {url: string; body: Data}[] = [];
  let current = detail;
  await page.route('**/*', async route => {
    const request = route.request(), url = request.url();
    if (url === `${origin}/`) return route.fulfill({contentType: 'text/html', body: '<!doctype html><div id="root"></div>'});
    if (url === `${endpoint}/detail`) return route.fulfill({json: current});
    if (request.method() === 'POST' && (url === `${endpoint}/supplements` || url === `${endpoint}/approve-prd`)) {
      const body = request.postDataJSON() as Data;
      posts.push({url, body});
      if (url.endsWith('/approve-prd')) return route.fulfill({json: {state: 'prd_deploy_queued'}});
      const supplement = {request_id: body.request_id, applied_as: 'new_round', applied_round: binding.round + 1};
      current = {...detail, application: {...detail.application, state: 'collecting',
        data: {round: binding.round + 1, supplements: [supplement]}},
        release: {incident_id: appId, state: 'collecting', release: null}};
      return route.fulfill({json: {incident_id: appId, supplement}});
    }
    return route.abort();
  });
  await page.goto(origin);
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  return {page, posts};
}

test('linked CodeActionCard submits the displayed destructive question with its round and release binding', async t => {
  const {page, posts} = await mountCard(t, fixture('incomplete'));
  const question = page.getByRole('region', {name: '운영자 질문'});
  await question.getByText(questionText).waitFor();
  const form = question.locator('form');
  const submit = form.getByRole('button', {name: '답변하고 다시 조사'});
  assert.equal(await submit.isDisabled(), true);
  assert.equal(await page.getByRole('form', {name: 'prd 배포 승인'}).count(), 0);
  assert.equal(await form.getByText('이 릴리스의 복원 근거는 prd 승인 카드에서 확인합니다.', {exact: false}).count(), 0);
  await form.getByLabel('추가 정보').fill('  삭제 범위를 다시 확인해 주세요.  ');
  await submit.click();
  await page.getByText('답변을 기록하고 새 조사 회차를 시작했습니다.').waitFor();
  await question.waitFor({state: 'hidden'});
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, `${endpoint}/supplements`);
  const {request_id: requestId, ...body} = posts[0].body;
  assert.match(String(requestId), /^[a-f0-9-]{36}$/);
  assert.deepEqual(body, {...binding, kind: 'answer', note_ko: '삭제 범위를 다시 확인해 주세요.'});
});

test('linked CodeActionCard shows the unresolved PR decision without an answer or approval control', async t => {
  const detail = fixture('complete');
  detail.application.state = detail.release.state = detail.summary.state = 'handoff';
  delete detail.application.data.application_question;
  const message = 'PR의 대상 브랜치가 변경되었습니다. GitHub에서 실제 병합 대상을 확인해 주세요.';
  detail.application.data.pr_question = {id: 'pr-question-17', round: binding.round, state: 'open', text_ko: message};
  const {page, posts} = await mountCard(t, detail);
  await page.getByRole('region', {name: '코드 조치 확인 내용'}).getByText(message).waitFor();
  assert.equal(await page.getByRole('button', {name: '답변하고 다시 조사'}).count(), 0);
  assert.equal(await page.getByRole('form', {name: 'prd 배포 승인'}).count(), 0);
  assert.deepEqual(posts, []);
});

test('linked CodeActionCard sends restore evidence only after confirming the same destructive release', async t => {
  const {page, posts} = await mountCard(t, fixture('complete'));
  await page.getByRole('region', {name: '운영자 질문'}).locator('form').waitFor();
  const approval = page.getByRole('form', {name: 'prd 배포 승인'});
  const submit = approval.getByRole('button', {name: 'prd 배포 승인'});
  const confirm = approval.getByRole('checkbox');
  assert.equal(await submit.isDisabled(), true);
  assert.equal(await confirm.isDisabled(), true);
  await approval.getByLabel('백업 기록 위치').fill('  backup record 17  ');
  await approval.getByLabel('복원 확인 근거').fill('  복원 시험을 확인했습니다.  ');
  assert.equal(await confirm.isEnabled(), true);
  assert.equal(await submit.isDisabled(), true);
  await approval.dispatchEvent('submit');
  assert.deepEqual(posts, []);
  await confirm.check();
  await submit.click();
  await page.getByText('승인 요청을 기록했습니다. 배포와 업무 검증 결과를 이어서 확인합니다.').waitFor();
  assert.deepEqual(posts, [{url: `${endpoint}/approve-prd`, body: {...fingerprint, ...approvalProof,
    restore_evidence: {release_id: fingerprint.release_id, plan_sha256: fingerprint.plan_sha256,
      confirmed: true, backup_ref: 'backup record 17', restore_check_ko: '복원 시험을 확인했습니다.'},
  }}]);
});
