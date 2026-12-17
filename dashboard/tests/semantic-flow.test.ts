import test from 'node:test';
import assert from 'node:assert/strict';
import type {FlowNode,Action} from '../src/api.ts';
import type {WorkEvent} from '../src/ApplicationWorkTrace.tsx';
import {applicationFlow,isAppStep} from '../src/applicationFlow.ts';
import {semanticFlow,semanticForSource} from '../src/semanticFlow.ts';
import {phaseOf} from '../src/roomWorkflow.ts';
import {flowTitle} from '../src/narrative.ts';
import {activeStageActors, waitingRunnerStages} from '../src/stageWork.ts';
import type {AppActivity, RunnerContact} from '../src/ApplicationWorkTrace.tsx';
import type {RunEvent} from '../src/feed.ts';

const source=(id:string,type:string,status='done',extra:Partial<FlowNode>={}):FlowNode=>({
  id,type,status,label:id,role:null,role_ko:id,job_ko:'',model:null,effort:null,tokens:null,cost_usd:null,duration_ms:null,
  inputs:[],conclusion_ko:null,conclusion_raw:null,lane:0,depth:0,group:null,...extra
});
const edge=(source:string,target:string,kind='flow')=>({id:source+'>'+target,source,target,kind,label:null});
const action=(id:number,status:string)=>source('action:'+id,'action',status==='pending_approval'?'running':'done',
  {card:{kind:'action',action_id:id,type:'scale_replicas',type_ko:'레플리카 변경',target:'dev/inventory',status,status_ko:'',changes:[]}});

function buildApplication(sequence:[string,WorkEvent['data']?][],states:string[]) {
  const events=sequence.map(([event,data],index)=>({id:index+1,at:100,event,data:data??{}}));
  return applicationFlow({id:'inventory',state:states.at(-1)!,stages:states.map(state=>({state,occurred_at:100})),
    cursor:events.length,has_more:false,events},{id:'inventory',created_at:100});
}

test('current work follows running Kubernetes roles, independent of selection and historical states',()=>{
  const raw = {nodes:[
    source('g','group','running'),source('model','agent','running',{role:'cause_reasoner',call_id:'first'}),
    source('critic','agent','running',{role:'critic',call_id:'second'}),
    source('verify','verify','running',{role:'verifier',call_id:'third'}),
    source('wait','agent','planned',{role:'other'}),action(2,'pending_approval')
  ],edges:[]};
  const {nodes}=semanticFlow(raw);
  const current=activeStageActors(nodes,{coreLive:true});
  assert.deepEqual([...current.keys()],['stage:investigation','stage:verification']);
  assert.equal(current.get('stage:investigation')?.length,2);
  assert.deepEqual([...activeStageActors(nodes,{coreLive:false})],[]);
  const ended = [{kind:'agent_finished',detail:{call_id:'third'}} as RunEvent];
  assert.equal(activeStageActors(nodes,{coreLive:true, events:ended}).has('stage:verification'),false);
});

test('Application working roles require an observed call in the current stage and retire after completion or retry',()=>{
  const states = ['detected','analyzing'];
  const sequence:[string,WorkEvent['data']?][] = states.map(s=>[s]);
  const check = () => {
    const raw=buildApplication(sequence,states);
    const application = {state:states.at(-1)!,events:sequence.map(([event,data],id)=>({event,data:data??{},id,at:id}))} as AppActivity;
    return activeStageActors(semanticFlow(raw).nodes,{application});
  };
  assert.equal(check().size,0);
  sequence.push(['role_started',{role:'analyst',call_id:'a'}], ['role_started',{role:'verifier',call_id:'v'}]);
  assert.deepEqual([...check().keys()],['stage:investigation','stage:verification']);
  sequence.push(['role_completed',{role:'verifier',call_id:'v'}],['analysis_retry',{role:'analyst'}]);
  assert.equal(check().size,0);
  sequence.push(['role_started',{role:'analyst',call_id:'retry'}]);
  assert.equal(check().size,1);
  states.push('awaiting_prd_approval'); sequence.push(['awaiting_prd_approval']);
  assert.equal(check().size,0);
});

test('executor work requires a current lease and is attributed only to its owning card',()=>{
  const states=['detected','test_build_queued'];
  const sequence:[string,WorkEvent['data']?][]=[
    ['detected'],['test_build_queued'],['job_queued',{kind:'test_build',job_id:'j'}],
    ['runner_progress',{kind:'test_build',job_id:'j',phase:'edit_file',file:'Inventory.java'}],
  ];
  const work=(state:RunnerContact['state'],kind='test_build') => {
    const nodes=semanticFlow(buildApplication(sequence,states)).nodes;
    const application={state:states.at(-1),events:[],active_jobs:[{job_id:'j',kind,state}]} as AppActivity;
    if (state === 'waiting') assert.equal(waitingRunnerStages(nodes,application),'시험·빌드 · 실행기 인수 대기');
    if (state === 'contact_lost') assert.equal(waitingRunnerStages(nodes,application),'시험·빌드 · 실행기 연락 끊김');
    return [...activeStageActors(nodes,{application}).keys()];
  };
  assert.deepEqual(work('leased'),['stage:test_build']);
  assert.deepEqual(work('contact_lost'),[]);
  assert.deepEqual(work('waiting'),[]);
  states.push('completed');sequence.push(['completed']);
  assert.deepEqual(work('leased'),[]);
  sequence.splice(2,2,['job_queued',{kind:'current_version_check',job_id:'j'}]);
  assert.deepEqual(work('reclaimed','current_version_check'),['stage:recovery']);
});

test('inventory v2 separates seven stored calls into decisions, edits, tests and one human gate',()=>{
  const states=['detected','collecting','source_pinning','analysis_queued','analyzing','patch_proposed','test_build_queued',
    'test_build_passed','dev_targets_collecting','dev_deploy_queued','dev_verified','prd_targets_collecting','awaiting_user_test','awaiting_prd_approval'];
  const roles=['classifier','classifier','analyst','specialist','critic','verifier','patch'];
  const sequence:[string,WorkEvent['data']?][]=[];
  for (const state of states) {
    sequence.push([state]);
    if(state==='analyzing') for (const role of roles) sequence.push(['role_completed',{role,model:role==='critic'?'gpt-6-astra':'gpt-6.1-sol'}]);
    if(state==='test_build_queued') sequence.push(['job_queued',{job_id:'j',kind:'test_build'}],
      ['runner_progress',{job_id:'j',kind:'test_build',phase:'edit_file',file:'Inventory.java'}],['job_reported',{job_id:'j',kind:'test_build'}]);
  }
  const raw=buildApplication(sequence,states), flow=semanticFlow(raw,{incidentStatus:'awaiting_prd_approval'});
  assert.deepEqual(flow.nodes.map(n=>n.semantic.kind),['detection','evidence','routing','investigation','verification','action','test_build','dev_validation','approval']);
  const byKind=(kind:string)=>flow.nodes.find(n=>n.semantic.kind===kind)!;
  assert.equal(byKind('routing').semantic.members.filter(n=>n.role==='classifier').length,2);
  assert.deepEqual(byKind('investigation').semantic.members.map(n=>n.role).filter(Boolean),['analyst','specialist','critic']);
  assert.equal(byKind('test_build').status,'done');
  assert.equal(byKind('dev_validation').status,'manual_record');
  assert.equal(byKind('approval').status,'awaiting_approval');
  assert.ok(byKind('action').semantic.members.some(n=>n.role==='patch'));
  const edits=byKind('action').semantic.members.find(n=>isAppStep(n) && n.app.workKey==='job:j')!;
  assert.ok(isAppStep(edits) && edits.app.eventIds.length===1);
  assert.equal(semanticForSource(flow.nodes,'app-job:j')!.semantic.kind,'test_build');
  for (const [a,b] of [['routing','investigation'],['investigation','verification'],['verification','action'],['action','test_build']]) {
    assert.ok(flow.edges.some(e=>e.source===byKind(a).id && e.target===byKind(b).id),a+' → '+b);
  }
  assert.equal(phaseOf(byKind('action')),'repair');
  assert.equal(flowTitle(byKind('action')),'코드 수정');
});

test('Kubernetes projections keep actual changes apart and return rejected checks to the same investigation',()=>{
  const signal=source('s','signal'),group=source('g','group','running'), agent=source('a','agent','done',{role:'cause_reasoner'}),
    verifier=source('v','verify'),inquiry=source('inquiry','investigation'),originalOutcome=source('outcome','outcome','done',
      {card:{kind:'outcome',status:'resolved',status_ko:'정상',handoff:null}});
  const nodes=[signal,group,agent,verifier,inquiry,action(11,'succeeded'),action(12,'succeeded'),originalOutcome,source('plan:g:unused','agent','planned')];
  const edges=[edge('s','g'),edge('g','a'),edge('a','v'),edge('v','inquiry','review'),edge('inquiry','v','review'),edge('v','action:11'),
    edge('action:11','action:12'),edge('action:12','outcome')];
  const flow=semanticFlow({nodes,edges},{incidentStatus:'resolved',recoveryObserved:true,
    actions:[{id:12,policy_mode:'approval'} as Action]});
  assert.equal(flow.nodes.filter(n=>n.semantic.kind==='investigation').length,1);
  assert.equal(flow.nodes.filter(n=>n.semantic.kind==='action').length,2);
  assert.equal(semanticForSource(flow.nodes,'plan:g:unused'),undefined);
  assert.equal(semanticForSource(flow.nodes,'g')?.status,'done');
  assert.ok(flow.edges.some(e=>e.source==='stage:verification'&&e.target==='stage:investigation'&&e.kind==='review'));
  assert.ok(flow.edges.some(e=>e.source==='stage:approval'&&e.target==='stage:action:action:12'));
  assert.ok(flow.edges.some(e=>e.source==='stage:recovery'&&e.target==='stage:result'));
  assert.equal(semanticFlow({nodes,edges}).nodes.some(n=>n.semantic.kind==='recovery'),false);
  const rejected=semanticFlow({nodes:[action(21,'rejected')],edges:[]},{actions:[{id:21,policy_mode:'approval'} as Action]});
  assert.deepEqual(rejected.nodes.map(n=>[n.semantic.kind,n.status]),[['approval','failed']]);
});

test('only observed handoff remains and cannot request ownership again after close or a code continuation',()=>{
  const handoff=source('outcome','outcome','done',{card:{kind:'outcome',status:'handed_off',status_ko:'',handoff:null}});
  assert.equal(semanticFlow({nodes:[handoff],edges:[]},{incidentStatus:'handed_off'}).nodes[0].status,'awaiting_operator');
  const closed=source('outcome','outcome','done',{card:{kind:'outcome',status:'closed',status_ko:'',closed_from:'handed_off',handoff:null}});
  const past=semanticFlow({nodes:[closed],edges:[]},{incidentStatus:'closed'});
  assert.deepEqual(past.nodes.map(n=>[n.semantic.kind,n.status]),[['handoff','done'],['result','done']]);
  const mixed=semanticFlow({nodes:[handoff,source('link','code_action','running')],edges:[edge('outcome','link')]},{incidentStatus:'analyzing'});
  assert.equal(mixed.nodes.some(n=>n.semantic.kind==='handoff'),false);
});

test('current-image check is a recovery observation even while an archived approval is on screen',()=>{
  const states=['detected','awaiting_prd_approval'];
  const raw=buildApplication([['detected'],['awaiting_prd_approval'],['job_queued',{job_id:'check',kind:'current_version_check'}]],states);
  const {nodes}=semanticFlow(raw,{incidentStatus:states.at(-1)});
  assert.equal(semanticForSource(nodes,'app-job:check')?.semantic.kind,'recovery');
  assert.equal(nodes.some(n=>n.semantic.kind==='action'),false);
});

test('AI 조치 계획과 질문은 운영 승인 단계의 개별 카드가 되고, 승인·답변 대기를 표시한다',()=>{
  const plan=(id:number,status:string,origin='engine')=>source('remediation:'+id,'remediation',status==='awaiting_approval'?'running':'done',
    {label:origin==='loop'?'후속 조치 계획 1':'조치 계획',card:{kind:'plan',id,incident_id:7,status,origin,loop_index:origin==='loop'?1:0,parent_id:null,
      summary_ko:'stock 복제본을 늘립니다.',reason:null,plan_sha256:'a'.repeat(64),cause_key:null,auto_approved:false,approved_by:null,approved_at:null,created_at:null,
      envelope:null,failure:null,result:null,dependency_steps:[],verification_ko:null,rollback_ko:null,kubernetes:null}});
  const question=source('question:3','question','running',{card:{kind:'question',id:3,incident_id:7,plan_id:1,reason_code:'no_confident_plan',
    known_ko:['5xx가 stock에서만 납니다.'],missing_ko:['DB 오류 여부'],question_ko:'DB 접속 정보가 바뀌었나요?',status:'open',answer:null,answered_by:null,answered_at:null,created_at:null}});
  const nodes=semanticFlow({nodes:[source('signal','signal'),plan(1,'question'),question,plan(2,'awaiting_approval','loop')],
    edges:[edge('signal','remediation:1'),edge('remediation:1','question:3'),edge('question:3','remediation:2')]},{incidentStatus:'awaiting_operator'}).nodes;
  const stages=nodes.filter(n=>['plan','question'].includes(n.semantic.kind));
  assert.deepEqual(stages.map(n=>[n.semantic.kind,n.semantic.phase,n.status]),[
    ['plan','approve','done'],['question','approve','awaiting_operator'],['plan','approve','awaiting_approval']]);
  assert.equal(stages[2].label,'후속 조치 계획 1');
});
