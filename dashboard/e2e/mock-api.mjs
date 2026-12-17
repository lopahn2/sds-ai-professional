// 로컬 전용 계약 서버. 외부 접속·클러스터 변경·의존 패키지·요청 본문 기록 없음.
import http from 'node:http';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
const fixture = name => JSON.parse(readFileSync(new URL(`./fixtures/${name}.json`, import.meta.url), 'utf8'));
const clone = x => structuredClone(x); const now = () => new Date().toISOString();
const templates = fixture('command-plans');
let narratives, eventLogs, overview, commands, nextId, messageReplies, nextMessageId, automationMode, modelSettings, actions;
const role = (model = 'gpt-6.2-sol', effort = 'medium') => ({ model, effort });
const groups = {
  SIMPLE: { primary_mode: 'router', roles: { signal_analyst: role('gpt-6-luna','low'), result_verifier: role() } },
  NORMAL: { primary_mode: 'router', roles: { k8s_analyst: role(), log_summarizer: role('gpt-6-luna','low'), coordinator: role(), group_verifier: role() } },
  COMPLEX: { primary_mode: 'router', roles: { k8s_log_analyst: role(), cause_reasoner: role(), challenger: role('gpt-6.2-astra','high'), recovery_planner: role(), group_verifier: role() } },
  HIGH_RISK: { primary_mode: 'router', roles: { evidence_curator: role('gpt-6.2-astra','high'), safety_verifier: role('gpt-6.2-astra','xhigh') } },
};
function reset() {
  narratives = new Map([971,987,990,976,1976].map(id => [id, fixture(`narrative-${id}`)]));
  eventLogs = new Map([...narratives.keys()].map(id => [id, fixture(`events-${id}`)]));
  overview = fixture('overview-envs'); commands = new Map(); nextId = 1; automationMode = 'approval'; actions = new Map();
  messageReplies = new Map(); nextMessageId = 1;
  const draft = { router: role('gpt-6-luna','low'), groups: clone(groups) };
  modelSettings = { revision: 0, source: 'config', provider: 'codex_cli', editable: true, ...draft, defaults: clone(draft), catalog: ['gpt-6-luna','gpt-6.2-sol','gpt-6.2-astra'].map(model => ({ model, efforts: ['low','medium','high','xhigh'] })), limits: { model_ladder: ['gpt-6-luna','gpt-6.2-sol','gpt-6.2-astra'], max_cost_usd: { NORMAL:1.3,COMPLEX:2.3 } } };
}
reset();
function append(id, kind, summary, detail = {}) { const log = eventLogs.get(id); if (log) log.events.push({ seq: (log.events.at(-1)?.seq ?? 0)+1, kind, actor: 'liveprobe', summary, detail, at: now() }); }
function advance(c) {
  const elapsed = Date.now() - Date.parse(c.updated_at);
  if (c.status === 'planning' && elapsed > 500) { c.status = 'awaiting_confirmation'; c.updated_at = now(); append(c.incident_id,'command_planned','운영자 지시 계획 수립 완료',{command_id:c.id}); }
  if (['executing','rolling_back'].includes(c.status) && elapsed > 600) { const back = c.status === 'rolling_back'; c.status = back ? 'rolled_back' : 'succeeded'; c.result = { ok: true, summary_ko: '요청한 변경을 적용했습니다.' }; c.verification = { ok:true, summary_ko:'변경 후 상태를 확인했습니다.' }; if (back) c.rollback = { ok:true, summary_ko:'이전 상태로 되돌렸습니다.' }; c.updated_at=now(); append(c.incident_id,back?'command_rolled_back':'command_executed',back?'지시 원복 완료':'지시 실행 완료',{command_id:c.id}); }
  return c;
}
function createCommand(id, instruction, messageId = null) {
  const kind = /비밀|Secret|secret/.test(instruction) ? 'secret' : /노드|클러스터/.test(instruction) ? 'cluster' : 'scale';
  const plan = clone(templates[kind]);
  const hash = createHash('sha256').update(JSON.stringify(plan)).digest('hex');
  const c = { id: nextId++, incident_id:id, message_id:messageId, instruction, status:'planning', ...plan, plan_sha256:hash, confirm_question:'정말 진행하시겠습니까?', result:null, verification:null, rollback:null, error:null, created_at:now(), updated_at:now() };
  commands.set(c.id,c); return c;
}
const finishedAnalysis = new Set(['resolved', 'handed_off', 'failed', 'closed', 'recovery_review']);
const openQuestion = n => n.flow.nodes.findLast(node => node.card?.kind === 'question' && node.card.status === 'open');
const questionNode = (n, qid) => n.flow.nodes.find(node => node.id === `question:${qid}`);

function addQuestion(n, plan, reason, question, known, missing, observations) {
  const id = n.incident.id;
  const card = {
    kind: 'question', id: 5, incident_id: id, plan_id: plan.id, reason_code: reason,
    known_ko: known, missing_ko: missing, observations_ko: observations, question_ko: question,
    question_kind: 'decision', can_reinvestigate: true, can_supplement: true, retry_at: null, status: 'open',
    answer: null, answered_by: null, answered_at: null, created_at: now(),
  };
  n.flow.nodes.push({id:'question:5',type:'question',label:'운영자 질문',status:'running',role:null,role_ko:'운영자 질문',
    job_ko:'',inputs:[],conclusion_ko:question,conclusion_raw:null,lane:0,depth:21,at:card.created_at,card});
  n.incident.status_reason = question;
  append(id, 'operator_question', question, {question_id: card.id, reason_code: reason, question: card});
}

function answerQuestion(n, node, answer) {
  Object.assign(node.card, {status:'answered', answer, answered_by:'local-operator', answered_at:now(),
    can_reinvestigate:false, can_supplement:false});
  node.status = 'done';
  node.conclusion_ko = `답변 받음 · ${answer}`;
  n.incident.status_reason = '운영자 답변을 반영해 조치 계획을 다시 작성합니다.';
  const planId = 42;
  n.flow.nodes.push({id:`remediation:${planId}`,type:'remediation',label:'조치 계획',status:'running',
    role:null,role_ko:'조치 계획',job_ko:'',inputs:[],lane:0,depth:22,at:now(),
    card:{kind:'plan',id:planId,incident_id:n.incident.id,status:'planning',origin:'answer',parent_id:node.card.plan_id,
      loop_index:0,dependency_steps:[],summary_ko:null,kubernetes:null,envelope:null,result:null}});
  append(n.incident.id, 'note', '운영자 답변을 받았습니다. 그 답으로 조치 계획을 다시 만듭니다.',
    {question_id:node.card.id, plan_id:planId});
  return {question_id:node.card.id, plan_id:planId, status:'answered'};
}

const chatReinvestigate = new Set(['다시 조사', '재조사', '다시 분석', 'investigate again', 're-run']);
const chatStop = new Set(['중단', '멈춰', '그만', 'stop', '재조사 중단', '재조사를 중단', '조사 중단', '조사를 중단']);
function chatPhrase(text) {
  const boundary = /^[\s.!?,;:…。，！？"'“”‘’()[\]]+|[\s.!?,;:…。，！？"'“”‘’()[\]]+$/g;
  return text.toLowerCase().replace(/\s+/g, ' ').replace(boundary, '')
    .replace(/\s*(?:(?:해\s*)?(?:주세요|주십시오|줘)|하세요|부탁합니다|부탁드립니다)$|\s+please$/, '')
    .replace(boundary, '');
}

function claimReinvestigation(n, node, requestId) {
  Object.assign(node.card, {status:'reinvestigating', can_reinvestigate:false, can_supplement:false});
  node.conclusion_ko = '재조사 중';
  n.incident.status = 'analyzing';
  n.incident.status_reason = '새 근거를 수집해 다시 조사합니다.';
  n.incident.updated_at = now();
  const runId = node.card.id;
  node.reinvestigation = {requestId, runId};
  append(n.incident.id, 'status', n.incident.status_reason, {question_id:node.card.id, run_id:runId});
  return {question_id:node.card.id, run_id:runId, status:'reinvestigating'};
}
const changes = new Map(); // P18 mock-only change state; no GitHub or cluster transport.
const server = http.createServer(async (req,res) => {
  const u = new URL(req.url,'http://127.0.0.1'); const path = u.pathname; const method = req.method;
  const send = (value, status=200) => { res.writeHead(status, {'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'});res.end(JSON.stringify(value)); };
  if (path === '/api/stream') { res.writeHead(200, {'Content-Type':'text/event-stream','Cache-Control':'no-cache','Connection':'keep-alive'}); res.write(': 로컬 연결 유지\n\n'); const t=setInterval(()=>res.write(': 연결 유지\n\n'),10000);req.on('close',()=>clearInterval(t));return; }
  let body={};
  if (!['GET','HEAD'].includes(method)) {
    if(req.headers['x-liveprobe-client'] !== 'dashboard') return send({detail:'클라이언트 헤더가 필요합니다.'},403);
    let text=''; for await (const chunk of req) { text+=chunk; if(text.length>64000) return send({detail:'본문이 너무 큽니다.'},413); }
    try { body=text?JSON.parse(text):{}; } catch { return send({detail:'요청 형식을 확인하세요.'},400); }
  }
  // P18 changes block: intentionally independent of overview fixtures.
  if(path==='/api/mock/reset' && method==='POST') changes.clear();
  if(path==='/api/mock/change' && method==='POST') {
    const id=changes.size+1;const c={id,incident_id:Number(body.incident_id),system:'payment',service:'payment',namespace_origin:'prd',status:'built',
      patch_summary_ko:'예외 처리와 회귀 시험을 추가했습니다.',diff:'--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-bad\n+good\n--- /dev/null\n+++ b/tests/test_fix.py\n@@ -0,0 +1 @@\n+assert True\n',tests:{total:1,failed:0},build:{image:`local/payment:cr-${id}`,repository:'live-probe/payment'},stages:{},error:null,created_at:now(),updated_at:now()};
    // 서버(changes.py)가 실제로 남기는 단계 기록 모양을 그대로 재현한다.
    const pass={ok:true,rollout:{status:'통과'},health:{status:'통과'},repro:{status:'미수행'},exceptions:{status:'통과',count:0}};
    const verified=s=>({status:'verified',previous_image:'local/payment:base',new_image:c.build.image,started_at:now(),finished_at:now(),verification:pass,reverted:false,rollback:{},error:null});
    if(body.fixture==='prd_blocked'||body.fixture==='prd_failed_unconfirmed'){
      Object.assign(c.build,{pr_url:'https://github.com/live-probe/payment/pull/4',pr_number:4,head_sha:'b'.repeat(40),merge_sha:'c'.repeat(40),main_sha:'c'.repeat(40),merge_build:{image:'local/payment@sha256:'+'c'.repeat(64),commit:'c'.repeat(40)}});
      c.stages={dev:verified('dev'),stg:verified('stg')};
    }
    if(body.fixture==='prd_blocked'){
      const error='GitHub 병합 확인이 만료되어 실행 전에 중단했습니다. 병합 상태를 다시 확인한 뒤 승격하세요.';
      Object.assign(c.build,{pr_state:'MERGED',review_completed:true});c.status='stg_verified';c.error=error;
      c.stages.prd={status:'blocked',previous_image:'local/payment:base',new_image:c.build.merge_build.image,started_at:now(),finished_at:now(),verification:{},reverted:false,rollback:{status:'미수행'},error,blocked_reason:'github_merge_required'};
    }
    if(body.fixture==='prd_failed_unconfirmed'){
      const error='단계 검증 실패';
      Object.assign(c.build,{pr_state:'MERGED',review_completed:true});c.status='prd_failed';c.error=error;
      c.stages.prd={status:'failed',previous_image:'local/payment:base',new_image:c.build.merge_build.image,started_at:now(),finished_at:now(),verification:{ok:false,rollout:{status:'통과'},health:{status:'실패'},repro:{status:'미수행'},exceptions:{status:'미관측'}},reverted:false,rollback:{ok:false,status:'미확정',error:'원복 상태를 확정하지 못했습니다. 사람이 확인해야 합니다.'},error};
    }
    changes.set(id,c);return send(c,201);
  }
  const changeMatch=path.match(/^\/api\/changes(?:\/(\d+)(?:\/(plan|promote|cancel))?)?$/);
  if(changeMatch) {
    const advanceChange=c=>{if(c.status.endsWith('_deploying')&&Date.now()-Date.parse(c.updated_at)>500){const stage=c.status.split('_')[0];c.status=stage+'_verified';c.stages[stage]={...c.stages[stage],status:'verified',finished_at:now(),verification:{ok:true,rollout:{status:'통과'},health:{status:'통과'},repro:{status:'미수행'},exceptions:{status:'통과',count:0}},reverted:false};}return c;};
    if(!changeMatch[1])return send({items:[...changes.values()].filter(c=>!u.searchParams.has('incident_id')||c.incident_id===Number(u.searchParams.get('incident_id'))).map(advanceChange)});
    const c=changes.get(Number(changeMatch[1]));if(!c)return send({detail:'변경 요청을 찾지 못했습니다.'},404);advanceChange(c);const action=changeMatch[2];if(!action)return send(c);
    const stage=action==='plan'?u.searchParams.get('stage'):body.stage;
    if(action==='cancel'&&method==='POST'){if(c.status.endsWith('_deploying'))return send({detail:'검증 중입니다.'},409);c.status='cancelled';return send(c);}
    // 실제 서버(change_api.py)와 같게 새 승격은 단계·순서와 무관하게 410으로 거절한다(2026-11-13: Application으로 이관, stg 퇴역).
    if(action==='promote'&&method==='POST')return send({detail:'new_promotions_moved_to_application'},410);
    if(c.status!==({dev:'built',stg:'dev_verified',prd:'stg_verified'})[stage])return send({detail:'단계 순서를 확인하세요.'},409);
    const plan={stage,namespace:stage,deployment:c.service,container:c.service,previous_image:'local/payment:base',new_image:c.build.image,side_effects_ko:[`${stage} 환경 이미지 변경 및 파드 재시작, 중단 가능성이 있습니다.`],rollback_ko:'이전 이미지로 자동 원복하고 확인합니다.'};plan.plan_sha256=createHash('sha256').update(JSON.stringify(plan)).digest('hex');
    if(action==='plan')return send(plan);
    if(action==='promote'&&method==='POST'){if(body.confirm!==true)return send({detail:'명시적 확인이 필요합니다.'},422);if(body.plan_sha256!==plan.plan_sha256)return send({detail:'계획 해시 불일치'},409);c.status=stage+'_deploying';c.updated_at=now();c.stages[stage]={status:'executing',previous_image:plan.previous_image,new_image:plan.new_image,started_at:now(),reverted:false};return send(c);}
  }
  // End P18 changes block.
  if(path==='/api/mock/reset' && method==='POST'){reset();return send({ok:true});}
  if(path==='/api/mock/finish-analysis' && method==='POST'){
    const n = narratives.get(body.incident_id);
    if (n?.incident.status !== 'analyzing') return send({detail:'incident_not_analyzing'},409);
    Object.assign(n.incident,{status:'handed_off',updated_at:now(),closed_at:now()});
    n.headline.stage = {key:'handed_off',label:'운영자 인계'};
    append(n.incident.id,'completed','운영자에게 인계했습니다.',{outcome:'handed_off'});
    return send({status:n.incident.status});
  }
  // 시험 전용: 엔진이 Agent 경계에서 지시를 반영한 기록(operator_applied)을 남긴다.
  if(path==='/api/mock/apply' && method==='POST'){const id=Number(body.incident_id);const log=eventLogs.get(id);if(!log)return send({detail:'장애를 찾지 못했습니다.'},404);const m=[...log.events].reverse().find(e=>e.kind==='operator_message'&&(body.message_id==null||e.detail.message_id===body.message_id));if(!m)return send({detail:'지시를 찾지 못했습니다.'},404);const role=body.applied_to_role??m.detail.target_role??'coordinator';append(id,'operator_applied','운영자 지시를 반영했습니다.',{message_ids:[m.detail.message_id],applied_to_role:role,targeted_role:m.detail.target_role?[m.detail.target_role]:[],fallback:!!m.detail.target_role&&m.detail.target_role!==role});return send({ok:true},201);}
  // 시험 전용: 승인 대기 자동 조치 한 건을 만든다(실제 엔진의 approval 정책 결과와 같은 모양).
  // 2026-11-28 approve-then-execute: an AI plan awaiting approval and one open question, injected into a narrative.
  if(path==='/api/mock/pending-plan' && method==='POST'){const id=Number(body.incident_id);const n=narratives.get(id);if(!n)return send({detail:'장애를 찾지 못했습니다.'},404);
    const plan={kind:'plan',id:41,incident_id:id,status:'awaiting_approval',origin:'engine',loop_index:0,parent_id:null,summary_ko:`${n.incident.workload} 복제본을 2개로 늘립니다.`,reason:'HIGH_RISK policy: handoff',
      plan_sha256:'a'.repeat(64),cause_key:null,auto_approved:false,approved_by:null,approved_at:null,created_at:now(),
      envelope:{targets:[`dev/Deployment/${n.incident.workload}`],namespaces:['dev'],operations:['scale'],dependencies:[],irreversible:false},failure:null,result:null,
      dependency_steps:[],
      verification_ko:'준비 Pod 2개와 5xx 감소를 두 번 관측합니다.',rollback_ko:'복제본 수를 이전 상태로 되돌립니다.',
      kubernetes:{command_id:9,status:'awaiting_confirmation',plan:{operations:[{op:'scale',apiVersion:'apps/v1',kind:'Deployment',namespace:'dev',name:n.incident.workload,replicas:2}]},
        dry_run:[{op_index:0,ok:true,diff:[{path:'/spec/replicas',before:1,after:2}],error:null}],side_effects:{items_ko:['변경 대상: dev/Deployment. 복제본 수 1 → 2개.'],reversible:true,downtime:'possible',rollback_ko:'변경 필드만 원복합니다.'},error:null}};
    n.flow.nodes=n.flow.nodes.filter(x=>!x.id.startsWith('remediation:')&&!x.id.startsWith('question:'));
    n.flow.nodes.push({id:'remediation:41',type:'remediation',label:'조치 계획',status:'running',role:null,role_ko:'조치 계획',job_ko:'',model:null,effort:null,tokens:null,cost_usd:null,duration_ms:null,inputs:[],conclusion_ko:plan.summary_ko,conclusion_raw:null,lane:0,depth:20,group:null,at:now(),card:plan});
    if(body.question){
      plan.status='question'; plan.kubernetes=null; n.flow.nodes.at(-1).status='done';
      addQuestion(n,plan,'no_confident_plan','현재 근거로는 확실한 조치 계획을 만들 수 없습니다.',
        ['5xx가 stock에서만 납니다.'],['DB 연결 오류 여부'],['최신 수집에서 stock의 오류를 관측했습니다.']);
    }
    n.incident.status='awaiting_operator';return send({plan_id:41},201);}
  const planMatch=path.match(/^\/api\/plans\/(\d+)\/(approve|reject)$/);
  if(planMatch&&method==='POST'){const n=[...narratives.values()].find(x=>x.flow.nodes.some(y=>y.id===`remediation:${planMatch[1]}`));if(!n)return send({detail:'plan_not_found'},404);
    const node=n.flow.nodes.find(y=>y.id===`remediation:${planMatch[1]}`);
    if(planMatch[2]==='approve'){
      if(!/^[a-f0-9]{64}$/.test(body.plan_sha256 ?? ''))return send({detail:'invalid_plan_sha256'},422);
      if(body.plan_sha256!==node.card.plan_sha256)return send({detail:'plan_hash_mismatch'},409);
      if(node.card.approved_by==='local-operator')return send({id:node.card.id,status:node.card.status});
      if(node.card.status!=='awaiting_approval')return send({detail:'plan_not_approvable'},409);
      Object.assign(node.card,{status:'approved',approved_by:'local-operator',approved_at:now()});
      n.incident.status='acting';
    } else {
      if(node.card.status!=='awaiting_approval')return send({detail:'plan_not_rejectable'},409);
      node.card.status='rejected';node.status='skipped';
      addQuestion(n,node.card,'plan_rejected','운영자가 조치 계획을 거절했습니다.',
        body.reason ? [`거절 사유: ${body.reason}`] : [],[],[]);
    }
    return send({id:Number(planMatch[1]),status:node.card.status});}
  const answerMatch=path.match(/^\/api\/incidents\/(\d+)\/questions\/(\d+)\/answer$/);
  if(answerMatch&&method==='POST'){
    const n=narratives.get(Number(answerMatch[1]));const node=n && questionNode(n,Number(answerMatch[2]));
    if(!node)return send({detail:'question_not_found'},404);
    if(node.card.status!=='open'||n.incident.status!=='awaiting_operator')return send({detail:'question_not_open'},409);
    if(!node.card.can_supplement)return send({detail:'question_supplement_unavailable'},409);
    if(typeof body.answer!=='string'||!body.answer.trim()||body.answer.length>2000)return send({detail:'answer_invalid'},422);
    return send(answerQuestion(n,node,body.answer.trim()));
  }
  const reinvestigateMatch=path.match(/^\/api\/incidents\/(\d+)\/reinvestigate$/);
  if(reinvestigateMatch&&method==='POST'){
    if(!Number.isInteger(body.question_id)||body.question_id<1||!/^[a-zA-Z0-9_-]{1,96}$/.test(body.request_id ?? ''))
      return send({detail:'invalid_reinvestigation_request'},422);
    const n=narratives.get(Number(reinvestigateMatch[1]));const node=n && questionNode(n,body.question_id);
    if(!node)return send({detail:'question_not_found'},404);
    if(node.reinvestigation?.requestId===body.request_id)
      return send({question_id:body.question_id,run_id:node.reinvestigation.runId,status:'running'},202);
    if(node.card.status!=='open'||n.incident.status!=='awaiting_operator')return send({detail:'question_not_open'},409);
    if(!node.card.can_reinvestigate)return send({detail:'question_reinvestigation_unavailable'},409);
    return send(claimReinvestigation(n,node,body.request_id),202);
  }
  if(path==='/api/mock/pending-action' && method==='POST'){const id=Number(body.incident_id);const n=narratives.get(id);if(!n)return send({detail:'장애를 찾지 못했습니다.'},404);const a={id:700+actions.size,incident_id:id,type:'scale_replicas',target:`Deployment/${n.incident.workload}`,params:{replicas:2},policy_mode:'approval',status:'pending_approval',reason:'레플리카 부족으로 응답 지연이 관측되었습니다.',executed:false,created_at:now(),updated_at:now()};actions.set(a.id,a);n.incident.status='action_pending';return send(a,201);}
  const actionMatch=path.match(/^\/api\/actions\/(\d+)\/(approve|reject)$/);
  if(actionMatch&&method==='POST'){const a=actions.get(Number(actionMatch[1]));if(!a)return send({detail:'조치를 찾지 못했습니다.'},404);if(a.status!=='pending_approval')return send({detail:`action is ${a.status}, not pending_approval`},409);const n=narratives.get(a.incident_id);if(actionMatch[2]==='approve'){a.status='succeeded';a.executed=true;n.incident.status='resolved';append(a.incident_id,'action_executed','운영자 승인 후 조치를 실행했습니다.',{action_id:a.id});}else{a.status='rejected';a.reason=String(body.reason||'');n.incident.status='handed_off';n.incident.handoff={recommended_steps:['kubectl -n liveprobe-target get pods']};append(a.incident_id,'note','운영자가 조치를 거절했습니다.',{action_id:a.id});}a.updated_at=n.incident.updated_at=now();return send(a);}
  if(path==='/api/overview')return send(overview);
  if(path==='/api/topology')return send(overview.topology);
  if(path==='/api/incidents' || path==='/api/console/incidents'){
    // 정돈-04: same contract as the server — every filter on the whole set before total/paging; as_of pins later pages.
    let items=[...narratives.values()].reverse().map(n=>({...n.incident,stage:n.headline.stage})); const status=u.searchParams.get('status'), search=u.searchParams.get('search'), env=u.searchParams.get('environment'), origin=u.searchParams.get('origin'), asOf=u.searchParams.get('as_of');
    if(path==='/api/console/incidents'){
      items=items.map(i=>({...i,kind:i.code_action?.linked?'mixed':'kubernetes'}));
      const kind=u.searchParams.get('kind');
      if(kind && kind!=='all')items=items.filter(i=>i.kind===kind);
    }
    const activeView=path==='/api/incidents' && u.searchParams.get('view')==='active';
    if(activeView)items=items.filter(i=>['open','analyzing','action_pending','acting','recovery_review'].includes(i.status));
    if(status)items=items.filter(i=>i.status===status); if(search)items=items.filter(i=>(i.title+' '+i.workload).includes(search));
    if(env)items=items.filter(i=>(i.environment??i.namespace)===env); if(origin)items=items.filter(i=>(i.origin??'unconfirmed')===origin);
    const newest=Math.max(0,...[...narratives.keys()]); const anchor=asOf?Math.min(Number(asOf),newest):newest; items=items.filter(i=>i.id<=anchor);
    const total=items.length; const offset=Number(u.searchParams.get('offset')||0),limit=Number(u.searchParams.get('limit')||50);
    const page=items.slice(offset,offset+limit);
    if(activeView && u.searchParams.get('compact')==='true'){
      return send({items:page.map(({id,title,title_ko,namespace,environment,workload,system,status,severity_level,created_at,code_action})=>({
        id,title,title_ko,namespace,environment,workload,system,status,severity_level,created_at,
        ...(code_action ? {code_action:{state:code_action.state}} : {}),
      })),total,as_of:anchor});
    }
    return send({items:page,total,as_of:anchor,newer_since_as_of:[...narratives.keys()].filter(id=>id>anchor).length});
  }
  const claimMatch=path.match(/^\/api\/incidents\/(\d+)\/handoff\/claim$/);
  if(claimMatch&&method==='POST'){const n=narratives.get(Number(claimMatch[1]));if(!n)return send({detail:'장애를 찾지 못했습니다.'},404);if(n.incident.status!=='handed_off')return send({detail:'incident is not handed off'},409);n.incident.handoff={...(n.incident.handoff??{}),claimed_by:'operator',claimed_at:now()};return send(n.incident.handoff);}
  const closeMatch=path.match(/^\/api\/incidents\/(\d+)\/close$/);
  if(closeMatch&&method==='POST'){
    const n=narratives.get(Number(closeMatch[1]));if(!n)return send({detail:'장애를 찾지 못했습니다.'},404);
    const reason=String(body.reason||'').trim();
    if(body.confirm!==true)return send({detail:'explicit confirmation is required'},422);
    if(!reason||reason.length>500)return send({detail:'reason must be 1-500 characters'},422);
    const h=n.incident.handoff??{}, from=n.incident.status;
    const closed=handoff=>({id:n.incident.id,status:'closed',closed_by:handoff.closed_by,closed_at:handoff.closed_at,
      close_reason:handoff.close_reason,closed_from:handoff.closed_from,cluster_changed:false});
    if(from==='closed')return send(closed(h));
    if(!['handed_off','action_pending','awaiting_operator'].includes(from))
      return send({detail:`incident is ${from}; only a hand-off or a stale approval can be closed`},409);
    if([...actions.values()].some(a=>a.incident_id===n.incident.id&&a.status==='pending_approval'))
      return send({detail:'an action is still pending or running; approve or reject it first'},409);
    if([...commands.values()].some(c=>c.incident_id===n.incident.id&&['planning','awaiting_confirmation','awaiting_secret','executing','rolling_back'].includes(c.status)))
      return send({detail:'an operator command is still in progress; finish or cancel it first'},409);
    if(from==='awaiting_operator'){
      const plans=n.flow.nodes.filter(node=>node.card?.kind==='plan');
      if(plans.some(node=>['approved','executing','verifying'].includes(node.card.status)))
        return send({detail:'an approved remediation plan is still running'},409);
      for(const node of plans){
        if(['planning','preparing','awaiting_approval'].includes(node.card.status)){
          node.card.status='withdrawn';node.status='skipped';
        }
      }
      const question=openQuestion(n);
      if(question){
        Object.assign(question.card,{status:'withdrawn',can_reinvestigate:false,can_supplement:false,retry_at:null});
        question.status='done';
      }
    }
    const stamp=now();
    Object.assign(n.incident,{status:'closed',closed_at:stamp,updated_at:stamp,status_reason:`운영자 종료: ${reason}`,
      handoff:{...h,closed_by:'local-operator',closed_at:stamp,close_reason:reason,closed_from:from}});
    n.headline.stage={key:'closed',label:'운영자 종료'};
    n.headline.next='운영자가 종료했습니다. 클러스터는 변경하지 않았고 이 장애에는 더 이상 지시를 받지 않습니다.';
    const outcome=n.flow.nodes.find(node=>node.id==='outcome');
    if(outcome){outcome.label='운영자 종료';outcome.status='done';}
    append(n.incident.id,'completed',`운영자 종료: ${reason}`,{outcome:'closed',previous_status:from});
    return send(closed(n.incident.handoff));
  }
  const unifiedMatch=path.match(/^\/api\/incidents\/(\d+)\/code-action$/);
  if(unifiedMatch && method==='GET') return send({enabled:false,linked:false,incident_id:Number(unifiedMatch[1]),action_id:null,application_id:null,state:'disabled',phase:'kubernetes',state_ko:'통합 기능 비활성',summary_ko:'통합 기능이 비활성입니다.',next_ko:'기존 사건 흐름을 확인하세요.',runner_observed:null,observed_at:null,eligible:false,blocked_code:'disabled',blocks_cluster:false});
  const incidentMatch=path.match(/^\/api\/incidents\/(\d+)(?:\/(narrative|events|messages|commands|control))?$/);
  if(incidentMatch){
    const id=Number(incidentMatch[1]), action=incidentMatch[2], n=narratives.get(id);if(!n)return send({detail:'장애를 찾지 못했습니다.'},404);
    if(!action){const inc={...n.incident,status_reason:n.incident.status_reason??null,handoff:n.incident.handoff??null};return send({incident:inc,actions:[...actions.values()].filter(a=>a.incident_id===id),evidence:[],routing:[],agent_runs:[],audit:[]});}
    if(action==='narrative'){
      const copy=clone(n); let previous='outcome'; let depth=Math.max(0,...copy.flow.nodes.map(x=>x.depth))+1;
      for(const c of [...commands.values()].filter(c=>c.incident_id===id).map(advance)){
        const nid=`command:${c.id}`; const status=['failed','rejected'].includes(c.status)?'failed':c.status==='cancelled'?'skipped':['succeeded','rolled_back'].includes(c.status)?'done':'running';
        copy.flow.nodes.push({id:nid,type:'command',label:'운영자 지시 실행',role:null,role_ko:'운영자 지시 실행',job_ko:'운영자가 확인한 계획을 실행하고 결과를 검증합니다.',status,model:null,effort:null,tokens:null,cost_usd:null,duration_ms:null,inputs:[],conclusion_ko:c.plan?.summary_ko??null,conclusion_raw:c.instruction,lane:0,depth:depth++,group:null});copy.flow.edges.push({id:`${previous}>${nid}`,source:previous,target:nid,kind:'steer',label:'지시 실행'});previous=nid;
      }return send(copy);
    }
    if(action==='events')return send({...eventLogs.get(id),events:eventLogs.get(id).events.filter(e=>e.seq>Number(u.searchParams.get('since')||0))});
    if(action==='commands'&&method==='GET')return send({items:[...commands.values()].filter(c=>c.incident_id===id).map(advance)});
    if(action==='commands'&&method==='POST')return send({command:createCommand(id,String(body.instruction||''))},201);
    if(action==='messages'&&method==='POST'){
      // P18 W6: 단계 대상 지시(target_role·target_node). 등록되지 않은 역할은 422, 대상 역할이 아직 시작 전이면 보류(hold).
      const roleKo={signal_analyst:'신호 분석',result_verifier:'결과 확인',coordinator:'진행 조정',k8s_analyst:'쿠버네티스 분석',log_summarizer:'로그 요약',group_verifier:'독립 결과 확인',k8s_log_analyst:'쿠버네티스·로그 분석',cause_reasoner:'원인 추론',challenger:'반론 검토',recovery_planner:'복구 계획',evidence_curator:'근거 정리',safety_verifier:'안전 검증'};
      const targetRole=body.target_role??null, targetNode=body.target_node??null;
      if(targetRole!==null&&!roleKo[targetRole])return send({detail:'등록되지 않은 역할입니다.'},422);
      if(targetNode!==null&&(typeof targetNode!=='string'||targetNode.length>80))return send({detail:'invalid_target_node'},422);
      const text=typeof body.body==='string'?body.body.trim():'';
      if(!text||text.length>8000)return send({detail:'invalid_message'},422);
      const {client_message_id:clientId, question_id:qid}=body;
      if((clientId!=null&&(typeof clientId!=='string'||!/^[a-zA-Z0-9_-]{1,96}$/.test(clientId)))
        ||(qid!=null&&(!Number.isInteger(qid)||qid<1)))return send({detail:'invalid_message_binding'},422);
      const key=clientId==null?null:`${id}:${clientId}`;
      if(key&&messageReplies.has(key))return send(messageReplies.get(key),202);

      const question=openQuestion(n), bound=qid!=null||!!question;
      const stale=qid!=null&&question?.card.id!==qid;
      if(n.incident.status==='closed'&&!bound)
        return send({detail:'incident is closed by an operator; it accepts no further instructions'},409);
      const finished=finishedAnalysis.has(n.incident.status), followUp=finished&&!bound;
      if(text.length>2000&&!followUp&&!stale)return send({detail:'message too long (max 2000)'},422);

      const message_id=nextMessageId++;
      const targets={target_role:targetRole,target_node:targetNode};
      const phrase=chatPhrase(text);
      const stop=chatStop.has(phrase);
      const reinvestigating=questionNode(n,qid)?.card.status==='reinvestigating';
      const stopMatches=!stale||(!question&&n.incident.status==='analyzing'&&reinvestigating);
      const details={message_id,...targets};
      append(id,'operator_message',text,details);
      function reply(outcome, command) {
        const result={message_id,hold:false,...targets,...outcome};
        append(id,'steering_interpreted',result.ack_ko,{...details,intent:result.intent,ack_ko:result.ack_ko,
          hold:result.hold,command_id:command?.id??null});
        if(key)messageReplies.set(key,result);
        return send(command?{...result,command}:result,202);
      }
      if(stop&&stopMatches&&!finished){
        const ack_ko='다음 단계가 시작되기 전에 분석을 멈추고 운영자에게 인계합니다.';
        eventLogs.get(id).control='stopping';
        append(id,'stopped',ack_ko,details);
        return reply({intent:'stop',target_level:null,ack_ko,applies:'next_node_boundary'});
      }
      if(bound){
        if(!stale&&question?.card.id===qid&&n.incident.status==='awaiting_operator'){
          if(chatReinvestigate.has(phrase)&&question.card.can_reinvestigate){
            const claim=claimReinvestigation(n,question,`chat:${clientId??message_id}`);
            return reply({...claim,intent:'reinvestigate',ack_ko:'새 근거를 수집해 다시 조사합니다.'});
          }
          if(!chatReinvestigate.has(phrase)&&question.card.can_supplement)
            return reply({...answerQuestion(n,question,text),intent:'question_answer',ack_ko:'답변을 반영해 조치 계획을 다시 작성합니다.'});
          return reply({intent:'note',ack_ko:'이 질문에는 답변을 적용할 수 없어 메모로 저장했습니다.'});
        }
        return reply({intent:'note',ack_ko:'질문이 바뀌어 메모로 저장했습니다.'});
      }
      if(followUp&&!stop){
        const command=createCommand(id,text,message_id);
        return reply({intent:'cluster_change',command_id:command.id,applies:'command_confirmation_required',
          ack_ko:'실행 계획과 부작용을 준비합니다. 확인하기 전에는 변경하지 않습니다.'},command);
      }
      if(stop||chatReinvestigate.has(phrase))
        return reply({intent:'note',ack_ko:'메모로 저장했습니다.',target_level:null});

      const roleNodes=n.flow.nodes.filter(x=>x.role===targetRole);
      const hold=!!targetRole&&roleNodes.length>0&&roleNodes.every(x=>x.status==='planned');
      const ack_ko=targetRole?(hold?`${roleKo[targetRole]} 시작 전에 이 지시를 전달합니다.`:`${roleKo[targetRole]}은 이미 실행되어 다음 단계 Agent에게 전달합니다.`):'다음 단계 Agent에게 운영자 지시로 전달합니다. 근거가 아니라 지시로 취급하며 안전 규칙보다 우선하지 않습니다.';
      const target=(targetRole?roleNodes.at(-1):null)??n.flow.nodes.find(x=>x.role==='coordinator');
      if(target){n.flow.nodes.push({id:`steer:${message_id}`,type:'steer',label:`운영자 지시: ${text.slice(0,40)}`,role:null,role_ko:'운영자 지시',job_ko:'운영자의 조사 방향을 다음 단계에 반영합니다.',status:'planned',model:null,effort:null,tokens:null,cost_usd:null,duration_ms:null,inputs:[],conclusion_ko:null,conclusion_raw:text,lane:-1,depth:target.depth,group:null,at:now(),card:null});n.flow.edges.push({id:`steer:${message_id}>${target.id}`,source:`steer:${message_id}`,target:target.id,kind:'steer',label:hold?'시작 전 반영':'다음 단계 반영'});}
      return reply({intent:'instruction',target_level:null,ack_ko,applies:'next_node_boundary',hold});
    }
    if(action==='control'&&method==='POST'){
      const a=body.action;eventLogs.get(id).control=a==='pause'?'paused':a==='resume'?'running':'stopping';append(id,a==='pause'?'paused':a==='resume'?'resumed':'stopped','운영자가 분석 상태를 변경했습니다.');if(a==='stop'){n.incident.status='failed';n.incident.closed_at=now();n.headline.stage={key:'failed',label:'분석 중단'};}return send({control:eventLogs.get(id).control});
    }
  }
  const commandMatch=path.match(/^\/api\/commands\/(\d+)\/(confirm|cancel|rollback|secret-values)$/);
  if(commandMatch&&method==='POST'){
    const c=commands.get(Number(commandMatch[1])),action=commandMatch[2];if(!c)return send({detail:'지시를 찾지 못했습니다.'},404);
    advance(c);if(action!=='cancel'&&body.plan_sha256!==c.plan_sha256)return send({detail:'plan_hash_mismatch'},409);
    if(action==='cancel'){if(!['planning','awaiting_confirmation','awaiting_secret'].includes(c.status))return send({detail:'취소할 수 없는 상태입니다.'},409);c.status='cancelled';}
    if(action==='confirm'){if(c.status!=='awaiting_confirmation')return send({detail:'확인 대기 상태가 아닙니다.'},409);c.status=c.plan.operations.some(o=>o.op==='secret_update')?'awaiting_secret':'executing';append(c.incident_id,'command_confirmed','운영자가 실행을 확인했습니다.',{command_id:c.id});}
    if(action==='rollback'){if(c.status!=='succeeded'||!c.side_effects.reversible)return send({detail:'원복할 수 없습니다.'},409);c.status='rolling_back';}
    if(action==='secret-values'){
      if(c.status!=='awaiting_secret')return send({detail:'비밀값 입력 대기가 아닙니다.'},409);
      const keys=c.plan.operations.filter(o=>o.op==='secret_update').flatMap(o=>o.keys||[]);
      if(keys.some(k=>typeof body.values?.[k]!=='string'||!body.values[k])){body={};return send({detail:'필요한 비밀키를 모두 입력하세요.'},400);}
      // Read only to validate presence. Never put values in state, events, result, response, or logs.
      body={};c.status='executing';c.updated_at=now();return send({status:c.status,keys});
    }
    c.updated_at=now();return send(c);
  }
  if(path==='/api/settings'){if(method==='PUT')automationMode=body.automation_mode;return send({automation_mode:automationMode});}
  if(path==='/api/model-settings'){if(method==='PUT'){if(body.expected_revision!==modelSettings.revision)return send({detail:'설정 버전이 바뀌었습니다.'},409);modelSettings={...modelSettings,router:body.router,groups:body.groups,revision:modelSettings.revision+1,source:'database'};}return send(modelSettings);}
  if(path==='/api/llm/accounts')return send({mode:'single',active:'primary',accounts:[{name:'primary',state:'available'}]});
  if(path==='/api/policy/profile')return send({active:'assessment',requested:'assessment',downgraded_reason:null});
  if(path==='/api/review-ledger')return send({total:1,by_reason:{high_risk_level:1},items:[{id:1,created_at:now(),incident_id:990,reason_code:'high_risk_level',profile:'assessment',level:'HIGH_RISK',workload:'p14-net-sink',proposed:{},rationale:'통신 실패 경로가 미확인이라 자동 조치를 보류했습니다.',impact:'다른 서비스의 영향은 아직 미확인입니다.',outcome:'held_for_operator',rollback:null,operator_involved:false}]});
  if(path==='/api/review-ledger.csv'){res.writeHead(200,{'Content-Type':'text/csv; charset=utf-8'});return res.end('장애,사유\n990,고위험 판정\n');}
  return send({detail:'로컬 표본에 없는 경로입니다.'},404);
});
const port=Number(process.env.LIVEPROBE_MOCK_PORT||8015);server.listen(port,'127.0.0.1',()=>console.log(`로컬 모의 API 준비: ${port}`));
