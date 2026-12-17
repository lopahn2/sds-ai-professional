import assert from 'node:assert/strict';
import test from 'node:test';
import {resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
import {chromium} from 'playwright';
import type {ApplicationIncident, Data} from '../src/unified.ts';

const origin = 'https://liveprobe.invalid';
const id = 'app-17';
const endpoint = `${origin}/api/application/v1/incidents/${id}`;
const questionText = '다시 조사할 때 확인할 변경 범위나 복원 근거가 있습니까?';

for (const withRelease of [true, false]) {
  test(`standalone Application answers the visible question ${withRelease ? 'with a release binding' : 'before a release exists'}`, async t => {
    const binding = {question_id: 'question-17', round: 3,
      release_id: withRelease ? 'release-17' : null, plan_sha256: withRelease ? 'b'.repeat(64) : null};
    const state = withRelease ? 'awaiting_prd_approval' : 'awaiting_operator';
    let incident: ApplicationIncident = {id, state, created_at: 1, environment: 'dev', service: 'orders', system: 'fixture',
      reason: '합성 주문 오류', data: {round: binding.round,
        application_question: {...binding, state: 'open', question_ko: questionText},
        release: withRelease ? {release_id: binding.release_id, plan_sha256: binding.plan_sha256} : undefined}};
    const bundle = await build({
      stdin: {resolveDir: fileURLToPath(new URL('..', import.meta.url)), loader: 'tsx', contents: `
        import {createRoot} from 'react-dom/client';
        import {MemoryRouter, Route, Routes} from 'react-router-dom';
        import {NativeIncidentRoom} from './src/ApplicationPage';
        createRoot(document.getElementById('root')!).render(<MemoryRouter initialEntries={['/incidents/application/${id}']}>
          <Routes><Route path="/incidents/application/:id" element={<NativeIncidentRoom/>}/></Routes>
        </MemoryRouter>);
      `},
      bundle: true, jsx: 'automatic', loader: {'.css': 'empty'}, write: false,
      plugins: [{name: 'resolve-step-panel-helper', setup(build) {
        // macOS esbuild otherwise resolves the lower-case helper import to StepPanel.tsx.
        build.onResolve({filter: /^\.\/stepPanel$/}, args => ({path: resolve(args.resolveDir, 'stepPanel.ts')}));
      }}],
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
      if (url === endpoint || url === `${endpoint}?view=stage`) return route.fulfill({json: incident});
      if (url === `${endpoint}/summary`) return route.fulfill({json: {...incident, round: incident.data.round}});
      if (url.startsWith(`${endpoint}/activity?`)) return route.fulfill({json: {
        id, state: incident.state, stages: [], events: [], cursor: 0, has_more: false,
      }});
      if (request.method() === 'POST' && url === `${endpoint}/supplements`) {
        const body = request.postDataJSON() as Data;
        posts.push(body);
        const supplement = {request_id: body.request_id, applied_as: 'new_round', applied_round: binding.round + 1};
        incident = {...incident, state: 'collecting', data: {round: supplement.applied_round, supplements: [supplement]}};
        return route.fulfill({json: {incident_id: id, state: incident.state, supplement}});
      }
      return route.abort();
    });
    await page.goto(origin);
    await page.addScriptTag({content: bundle.outputFiles[0].text});

    const question = page.getByRole('region', {name: '운영자 질문'});
    await question.getByText(questionText).waitFor();
    const submit = question.getByRole('button', {name: '답변하고 다시 조사'});
    assert.equal(await submit.isDisabled(), true);
    await question.getByLabel('추가 정보').fill('  삭제 범위를 다시 확인해 주세요.  ');
    await submit.click();
    await page.getByText('답변을 기록하고 새 조사 회차를 시작했습니다.').waitFor();
    await question.waitFor({state: 'hidden'});
    assert.equal(incident.data.round, 4);
    assert.equal(posts.length, 1);
    const {request_id: requestId, ...body} = posts[0];
    assert.match(String(requestId), /^[a-f0-9-]{36}$/);
    assert.deepEqual(body, {...binding, kind: 'answer', note_ko: '삭제 범위를 다시 확인해 주세요.'});
  });
}
