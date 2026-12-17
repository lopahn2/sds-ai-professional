// 2026-11-28 승인 후 실행: AI가 쓴 계획을 한 번 승인하면 AI가 실행하고, 확실하지 않으면 질문 하나에 답한다.
import { test, expect } from '@playwright/test';
import { resetMock } from './p15-helpers.mjs';
const mock = !!process.env.LIVEPROBE_MOCK;
test.skip(!mock, '모의 API에서만 상태를 바꾼다.');
test.beforeEach(async ({ request }) => resetMock(request));
const H = { headers: { 'X-LiveProbe-Client': 'dashboard' } };

test('AI 계획 카드는 단계·사전 검증·되돌리기를 보이고, 확인한 뒤에만 이 계획 해시로 승인한다', async ({ page, request }) => {
  await request.post('/api/mock/pending-plan', { ...H, data: { incident_id: 971 } });
  await page.goto('/incidents/971');
  await page.getByRole('button', { name: '승인 카드로 이동' }).click();
  const card = page.getByRole('article', { name: '조치 계획 승인 41' }).first();
  await expect(card).toBeVisible();
  await expect(card).toContainText('/spec/replicas');
  await expect(card.getByRole('region', { name: 'Kubernetes 단계' })).toContainText('사전 검증 통과');
  await expect(card).toContainText('복제본 수를 이전 상태로 되돌립니다.');
  const approve = card.getByRole('button', { name: '계획 승인 · AI 실행' });
  await expect(approve).toBeDisabled();
  const posted = page.waitForRequest(r => r.method() === 'POST' && r.url().endsWith('/api/plans/41/approve'));
  await card.getByRole('checkbox').check();
  await approve.click();
  expect(JSON.parse((await posted).postData() ?? '{}')).toEqual({ plan_sha256: 'a'.repeat(64) });
});

test('확실한 계획이 없으면 질문 카드가 확인한 것·모르는 것과 함께 답을 받는다', async ({ page, request }) => {
  await request.post('/api/mock/pending-plan', { ...H, data: { incident_id: 971, question: true } });
  await page.goto('/incidents/971');
  await page.getByRole('button', { name: '질문으로 이동' }).click();
  const card = page.getByRole('article', { name: 'LiveProbe 질문 5' }).first();
  await expect(card).toContainText('현재 근거로는 확실한 조치 계획을 만들 수 없습니다.');
  await expect(card).toContainText('LiveProbe가 방금 관측한 내용');
  await expect(card).toContainText('최신 수집에서 stock의 오류를 관측했습니다.');
  await expect(card).toContainText('확인한 것');
  await expect(card).toContainText('5xx가 stock에서만 납니다.');
  await expect(card).toContainText('AI가 확인하지 못한 것');
  await expect(card).toContainText('DB 연결 오류 여부');
  await expect(card.getByRole('button', { name: '다시 조사', exact: true })).toBeVisible();
  await expect(card.getByRole('button', { name: '사건 종료', exact: true })).toBeVisible();
  await card.getByRole('button', { name: '추가 정보 입력', exact: true }).click();
  const posted = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/api/incidents/971/questions/5/answer'));
  await card.getByRole('textbox', { name: '추가 정보' }).fill('어제 DB 접속 설정을 변경했습니다.');
  await card.getByRole('button', { name: '보내기', exact: true }).click();
  const response = await posted;
  expect(response.request().postDataJSON()).toEqual({ answer: '어제 DB 접속 설정을 변경했습니다.' });
  expect(await response.json()).toMatchObject({ question_id: 5, status: 'answered' });
});
