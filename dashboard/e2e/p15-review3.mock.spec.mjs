import { test, expect } from '@playwright/test';
import { mock, resetMock, tab, layout, openInfraMap } from './p15-helpers.mjs';
test.skip(!mock, '조회 경합과 서버 실패는 모의 API에서만 재현한다.');
test.beforeEach(async ({ request }) => resetMock(request));

test('같은 필터의 오래된 실패가 최신 목록 성공 뒤 오류 경고를 만들지 않는다', async ({ page, request }) => {
 // The incident list reads the unified console page (Kubernetes and Application in one list).
 const {items}=await(await request.get('/api/console/incidents?limit=1')).json();const base=items[0];
 let calls=0,held,announce;const waiting=new Promise(r=>announce=r);
 await page.route('**/api/console/incidents?*',async route=>{
  if(new URL(route.request().url()).searchParams.get('limit')!=='50')return route.fallback();
  const call=++calls;if(call===2){held=route;announce();return;}
  return route.fulfill({json:{items:[{...base,id:320+call,workload:call===1?'초기 목록':'최신 목록'}],total:1}});
 });
 await page.goto('/incidents');await expect(page.getByText('초기 목록',{exact:true})).toBeVisible();await waiting;
 await expect(page.getByText('최신 목록',{exact:true})).toBeVisible({timeout:7000});
 await held.fulfill({status:503,json:{detail:'이전 주기 요청 실패'}});await page.waitForTimeout(600);
 expect(await page.getByRole('alert').count()).toBe(0);await expect(page.locator('.incident-list')).toContainText('최신 목록');
});

test('혼합 연결의 숨긴 문구는 자원 상세에서 요청률과 전체 흐름·차단·오류를 모두 보존한다',async({page,request})=>{
 const o=await(await request.get('/api/overview')).json();
 delete o.cluster.environments; o.workloads=[];o.incidents.open=[];o.topology={generated_at:10000,nodes:['a','b'].map((id,j)=>({id,name:id,namespace:j?'other':'shop',kind:'Deployment',status:'ready'})),structure_edges:[],observed_edges:[{from:'a',to:'b',flows:26,ok:12,dropped:13,errors:1,req_rate:10,err_rate:0.1,last_seen:10000,state:'degraded',ports:{},drop_reasons:{},via_service:{}}],freshness:{state:'connected',stale:false,stale_after_s:60},network_alerts:[]};
 await page.route('**/api/overview',r=>r.fulfill({json:o}));await page.goto('/'); await openInfraMap(page);await page.getByRole('combobox',{name:'지도 자원 선택'}).selectOption('a');
 const d=page.getByRole('complementary',{name:'자원 상세'});await expect(d).toBeVisible();await expect(page.locator('.react-flow__edge-text')).toHaveCount(0);
 for(const value of ['10/초','오류 10%','흐름 26','차단 13','오류 1'])await expect(d).toContainText(value);await layout(page);
});

test('해석 조회 실패 중에도 최신 상세가 인계되면 인수 카드와 종료 후 지시 경로를 쓴다',async({page,request})=>{
 const {items}=await(await request.get('/api/incidents?limit=200')).json();const i=items.find(x=>x.status==='resolved');
 const headers={'X-LiveProbe-Client':'dashboard'};
 const a=await(await request.post('/api/mock/pending-action',{headers,data:{incident_id:i.id}})).json();
 let changed=false;
 await page.route(`**/api/incidents/${i.id}/narrative`,r=>changed?r.fulfill({status:503,json:{detail:'해석 조회 실패'}}):r.fallback());
 await page.route(`**/api/actions/${a.id}/approve`,async route=>{
  const rejected=await request.post(`/api/actions/${a.id}/reject`,{headers,data:{reason:'다른 운영자가 인계했습니다.'}});
  expect(rejected.ok()).toBe(true);
  changed=true;
  await route.fallback();
 });
 await page.goto(`/incidents/${i.id}`);await tab(page,'대화');const card=page.getByRole('article',{name:`조치 승인 요청 ${a.id}`});await expect(card).toBeVisible();
 page.once('dialog',dialog=>void dialog.accept());await card.getByRole('button',{name:'승인',exact:true}).click();
 await expect(page.locator('.room-error')).toContainText('상황 정보');await expect(card).toHaveCount(0);
 await expect(page.getByRole('article',{name:'운영자 인계'})).toBeVisible();await page.getByRole('button',{name:'후속 작업 요청',exact:true}).click();await expect(page.getByRole('textbox',{name:'후속 작업 요청 내용'})).toHaveAttribute('maxlength','8000');
 await expect(page.getByRole('button',{name:'일시정지',exact:true})).toHaveCount(0);await layout(page);
 const sent=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().endsWith(`/api/incidents/${i.id}/messages`));
 await page.getByRole('textbox',{name:'후속 작업 요청 내용'}).fill('후속 상태를 확인하세요');await page.getByRole('button',{name:'계획 요청',exact:true}).click();
 const response=await sent;
 expect(response.status()).toBe(202);
 expect(await response.json()).toMatchObject({intent:'cluster_change',command_id:expect.any(Number)});
 await expect(page.locator('.command-card').last()).toContainText('정말 진행하시겠습니까?');
});
