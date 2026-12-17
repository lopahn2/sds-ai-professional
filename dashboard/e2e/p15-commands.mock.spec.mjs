import { test, expect } from '@playwright/test';
import { capture, layout, mock, resetMock, tab } from './p15-helpers.mjs';
test.skip(!mock,'로컬 모의 API에서만 변경 경로를 실행합니다.');
test.beforeEach(async({request})=>resetMock(request));
async function room(page, request, running=false){const {items}=await(await request.get('/api/incidents?limit=200')).json();const i=items.find(i=>running?i.status==='analyzing':i.status==='handed_off')??items[0];await page.goto(`/incidents/${i.id}`);await expect(page.getByRole('heading',{name:'장애 관제실',exact:true})).toBeVisible();await tab(page,'대화');return i;}
async function send(page,text){
 const form=page.locator('.composer form');
 const followUp=page.getByRole('button',{name:'후속 작업 요청',exact:true});
 if(await followUp.isVisible())await followUp.click();
 await form.getByRole('textbox').fill(text);await form.getByRole('button',{name:/^(보내기|계획 요청)$/}).click();const c=page.locator('.command-card').last();await expect(c).toBeVisible();await expect(c.getByText('정말 진행하시겠습니까?',{exact:true})).toBeVisible({timeout:10000});return c;}
test('메시지에서 지시 계획·사전 검사·부작용 확인 후 실행과 원복',async({page,request},info)=>{
 await room(page,request);const c=await send(page,'주문 서비스 파드를 2개로 늘려 주세요.');await expect(c).toContainText('사전 검사 결과');const rawDiff = c.locator('.dry-run pre');await expect(rawDiff).toHaveCount(0);await c.getByText('검사·변경 차이 원문 보기',{exact:true}).first().click();await expect(rawDiff.first()).toContainText('/spec/replicas');await expect(c.getByLabel('예상 부작용')).toContainText('원복 가능');await c.getByRole('button',{name:'진행',exact:true}).scrollIntoViewIfNeeded();await layout(page);await capture(page,info,'command-confirm');
 const confirmed=page.waitForRequest(r=>/\/commands\/\d+\/confirm$/.test(r.url()));await c.getByRole('button',{name:'진행',exact:true}).focus();await page.keyboard.press('Enter');const sent=await confirmed;expect(sent.headers()['x-liveprobe-client']).toBe('dashboard');expect(sent.postDataJSON().plan_sha256).toMatch(/^[a-f0-9]{64}$/);await expect(c.locator('header [role="status"]')).toHaveText('실행 완료',{timeout:10000});await expect(c).toContainText('검증 결과');await layout(page);await capture(page,info,'command-succeeded');
 page.once('dialog',d=>d.accept());await c.getByRole('button',{name:'원복',exact:true}).click();await expect(c.locator('header [role="status"]')).toHaveText('원복 완료',{timeout:10000});
});
test('클러스터 범위 변경은 경고를 보여 주고 취소하면 실행하지 않는다',async({page,request},info)=>{
 await room(page,request);const c=await send(page,'클러스터 노드의 새 파드 배치를 차단하세요.');await expect(c.getByRole('alert')).toContainText('클러스터 전체 영향');await expect(c).toContainText('중단 가능성 있음');await c.getByRole('button',{name:'진행',exact:true}).scrollIntoViewIfNeeded();await layout(page);await capture(page,info,'command-cluster-warning');await c.getByRole('button',{name:'취소',exact:true}).click();await expect(c.locator('header [role="status"]')).toHaveText('취소됨');await expect(c.getByRole('button',{name:'진행',exact:true})).toHaveCount(0);
});
test('비밀값은 키별 마스킹 입력 후 즉시 지워지고 원문·대화·저장소에 나타나지 않는다',async({page,request},info)=>{
 const i=await room(page,request);const c=await send(page,'데이터베이스 비밀값을 변경하세요.');await expect(c).toContainText('원복 불가');await c.getByRole('button',{name:'진행',exact:true}).click();const fields=c.locator('input');await expect(fields).toHaveCount(2);for(const input of await fields.all()){await expect(input).toHaveAttribute('type','password');await expect(input).toHaveAttribute('autocomplete','off');}
 await c.getByRole('button',{name:'비밀값 전달'}).scrollIntoViewIfNeeded();await layout(page);await capture(page,info,'command-secret-form');const sentinel='p15-only-test-value-5839';await c.getByLabel('비밀값 DB_PASSWORD').fill(sentinel);await c.getByLabel('비밀값 DB_USER').fill('local-test-user');await c.getByRole('button',{name:'비밀값 전달'}).click();await expect(page.locator('body')).not.toContainText(sentinel);await expect.poll(()=>page.locator('input[type=password]').evaluateAll(es=>es.every(e=>e.value===''))).toBe(true);await expect.poll(()=>page.evaluate(s=>[...document.querySelectorAll('input')].some(e=>e.value===s),sentinel)).toBe(false);await expect(c.locator('header [role="status"]')).toHaveText('실행 완료',{timeout:10000});await expect(c.getByRole('button',{name:'원복',exact:true})).toHaveCount(0);
 const text=JSON.stringify(await(await request.get(`/api/incidents/${i.id}/commands`)).json())+JSON.stringify(await(await request.get(`/api/incidents/${i.id}/events?since=0`)).json());expect(text).not.toContain(sentinel);expect(await page.evaluate(()=>JSON.stringify({...localStorage,...sessionStorage}))).not.toContain(sentinel);await layout(page);
});
test('진행 중 steering 응답과 일시정지·재개 및 종료 경합 시 지시 생성',async({page,request},info)=>{
 const i=await room(page,request,true);await page.getByRole('textbox',{name:'운영자 메시지'}).fill('로그와 연결 풀을 먼저 확인하세요.');await page.getByRole('button',{name:'보내기',exact:true}).click();await expect(page.locator('.ack-bubble')).toContainText('다음 단계');await expect(page.locator('.operator-bubble')).toContainText('로그와 연결 풀');await page.getByRole('button',{name:'일시정지',exact:true}).click();await expect(page.getByRole('button',{name:'재개',exact:true})).toBeVisible();await page.getByRole('button',{name:'재개',exact:true}).click();await expect(page.getByRole('button',{name:'일시정지',exact:true})).toBeVisible();await layout(page);await capture(page,info,'steering');
 // Finish analysis after the browser submits but before the server classifies the message.
 await page.route(`**/api/incidents/${i.id}/messages`,async route=>{
  const finished=await request.post('/api/mock/finish-analysis',{headers:{'X-LiveProbe-Client':'dashboard'},data:{incident_id:i.id}});
  expect(finished.ok()).toBe(true);
  await route.fallback();
 },{times:1});
 const c=await send(page,'중단된 작업의 주문 서비스 파드를 늘려 주세요.');
 await expect(c).toContainText('정말 진행하시겠습니까?');
});
test('계획 해시 충돌은 실행 성공으로 표시하지 않는다',async({page,request})=>{
 await room(page,request);const c=await send(page,'주문 서비스 파드를 늘려 주세요.');
 await page.route('**/api/commands/*/confirm',route=>{
  const {plan_sha256}=route.request().postDataJSON();
  expect(plan_sha256).toMatch(/^[a-f0-9]{64}$/);
  const mismatchedHash=(plan_sha256[0]==='a'?'b':'a')+plan_sha256.slice(1);
  return route.fallback({postData:JSON.stringify({plan_sha256:mismatchedHash})});
 });
 const conflict=page.waitForResponse(r=>/\/commands\/\d+\/confirm$/.test(r.url()));
 await c.getByRole('button',{name:'진행',exact:true}).click();
 expect((await conflict).status()).toBe(409);
 await expect(c.getByRole('alert')).toContainText('계획이 바뀌었을 수');
 await expect(c.getByText('정말 진행하시겠습니까?',{exact:true})).toBeVisible();
 await expect(c.locator('header [role="status"]')).not.toHaveText('실행 완료');
});
