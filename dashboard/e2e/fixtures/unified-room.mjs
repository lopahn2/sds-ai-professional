import {mockLocalOperator, mockNonce} from './local-operator.mjs';
import {readFileSync} from 'node:fs';

const narrative = JSON.parse(readFileSync(new URL('./narrative-971.json', import.meta.url)));
export const fingerprint = {
  release_id: 'release-a', artifact_sha256: 'a'.repeat(64), plan_sha256: 'b'.repeat(64),
  image: 'registry/inventory@sha256:' + 'c'.repeat(64),
};
const names = {awaiting_user_test:'dev 사용자 시험 대기', awaiting_prd_approval:'prd 승인 대기', prd_deploy_queued:'prd 배포 대기'};
const id = 'native-a';

export async function mockUnifiedRoom(page, {state='awaiting_user_test', linked=true, protocol='dev-prd/v2'}={}) {
  const expiry = Date.now()/1000 + 600;
  const summary = {
    enabled:linked, linked, incident_id:971, action_id:linked?'action-a':null, application_id:linked?id:null,
    phase:linked?'code_action':'kubernetes', state, state_ko:names[state], eligible:false, blocks_cluster:linked,
    summary_ko:'수정한 서비스의 동작을 확인합니다.', problem_ko:'주문 처리에 실패합니다.', cause_ko:'연결 반환 처리가 빠졌습니다.',
    next_ko:'dev 버전에서 주문 동작을 확인하세요.', runner_observed:null, observed_at:null, protocol,
  };
  const application = {id,state,environment:'dev',service:'inventory',system:'trade',created_at:1000,stages:[],
    data:{analysis:{roles:[{role:'analyst',model:'gpt-6.2-sol',effort:'medium',usage:{input_tokens:120,output_tokens:null},
      occurred_at:1000,result:{summary_ko:'연결 반환 누락을 확인했습니다.'}}]},patch:{summary_ko:'연결 반환을 보완했습니다.'},
      raw:'RAW_ONLY_SENTINEL',merge_review:null}};
  const release = {release_id:fingerprint.release_id,artifact_sha256:fingerprint.artifact_sha256,plan_sha256:fingerprint.plan_sha256,
    artifact:{image:fingerprint.image,source_tree_sha256:'8'.repeat(64)},valid:true,protocol,
    stage_results:{dev:{verified:true}},user_test:null};
  const currentFingerprint = () => ({release_id:release.release_id,artifact_sha256:release.artifact_sha256,
    plan_sha256:release.plan_sha256,image:release.artifact.image});
  const matchesRelease = proof => !!proof && Object.entries(currentFingerprint()).every(([key,value])=>proof[key]===value);
  const testReceipt = () => ({...fingerprint,id:'test-a',kind:'human',passed:true,invalidated:false,expires_at:expiry});
  if (protocol==='dev-qa-prd/v3' && state==='awaiting_prd_approval') {
    release.qa={...fingerprint, outcome:'passed', accepted:true, observed_image:fingerprint.image, receipt_id:'e'.repeat(64)};
    release.risk={schema:'prd-risk/v9',assessment:'complete',missing:[],destructive:true,approval_blocked:true,
      block_code:'destructive_change_evidence_missing',data_impact:'restore_evidence_required',
      changed_files:[{file:'src/order_service.py',kind:'code',destructive:true,data_access:false,statements:[]}],
      preservation_ko:'문서·등록된 시험 파일·정적 자산 외의 파일이 변경되면 백업 위치와 복원 확인 근거가 필요합니다.'};
    release.risk_sha256='f'.repeat(64);
  } else if (state==='awaiting_prd_approval') release.user_test=testReceipt();
  application.data.release=release;
  application.data.unified_origin={incident_id:971, action_id:'action-a'};
  const original={id:'E1',source:'pod_log',service:'inventory',environment:'dev',observed_at:1001,text:'RAW_ONLY_SENTINEL'};
  application.data.collection={evidence:[original],observed_at:1001,current_evidence_refs:[original.id]};
  application.data.display_readings={'evidence/0':{state:'ready',ko:'연결을 반환하지 않아 주문 요청이 지연됐습니다.'}};
  application.data.evidence_assessment={verdict:{state:'not_determined',label_ko:'판단 보류',
    detail_ko:'배포 준비 시각, 대상 Pod 로그 또는 리소스 이벤트를 확인할 수 없습니다.'},findings:[]};
  const events=[];
  const event=(name,data={})=>{const id=events.length+1;events.push({id,at:1000+id,event:name,data});};
  const stage=name=>{event(name);application.stages.push({state:name,occurred_at:events.at(-1).at,round:1});};
  for(const name of ['detected','collecting','analyzing'])stage(name);
  const dispatch={role:'analyst',call_id:'call-1',model:'gpt-6.2-sol',effort:'medium'};
  event('role_started',{...dispatch,request_ko:'연결 반환 실패 원인을 조사하세요.'});
  event('role_completed',{...dispatch,summary_ko:'연결 반환 누락을 확인했습니다.'});
  if(state!=='analyzing'){
    for(const name of ['patch_proposed','test_build_queued','test_build_passed','dev_verified'])stage(name);
    if(release.qa)stage('qa_passed');
    stage(state);
  }
  function transition(next) {
    state=next; application.state=next; summary.state=next; summary.state_ko=names[next];stage(next);
  }
  const requests=[], writes=[], created=new Map();
  await mockLocalOperator(page);
  const fixture={summary,application,release,requests,writes,created,events,denyDetails:false,loseFirstCreate:false,
    observeMerge(prNumber=19){
      const observedAt=Date.now()/1000;
      const proof={...currentFingerprint(),pr_number:prNumber,merge_commit:'7'.repeat(40),
        human_merge_observed:true,system_merge_observed:false,observed_at:observedAt,expires_at:observedAt+60};
      application.data.merge_review=proof;
      return proof;
    },
  };
  await page.route('**/api/**',async route=>{
    const req=route.request(), url=new URL(req.url()), path=url.pathname, headers=await req.allHeaders();
    const send=(json,status=200,extra={})=>route.fulfill({json,status,headers:{'Cache-Control':'no-store',...extra}});
    const active=(headers.cookie||'').split('; ').includes('lp_operator_csrf='+mockNonce);
    const csrf=()=>active && headers['x-liveprobe-operator-csrf']===mockNonce && headers.origin===url.origin;
    const body=req.postDataJSON();
    requests.push({path,search:url.search,method:req.method(),headers,body});
    if(req.method()!=='GET'){
      if(!csrf() || headers.authorization)return send({detail:'PRIVATE_ERROR_SENTINEL'},403);
      writes.push({path,body,subject:'local-operator',csrf:headers['x-liveprobe-operator-csrf']});
      if(path==='/api/unified/incidents'){
        if(!created.has(body.request_id))created.set(body.request_id,971);
        if(fixture.loseFirstCreate){fixture.loseFirstCreate=false;return send({},503);}
        return send({incident_id:created.get(body.request_id),code_action:summary},201);
      }
      if(path.endsWith('/user-test')){release.user_test=testReceipt();transition('awaiting_prd_approval');}
      else if(path.endsWith('/review-merge')){
        if(!['awaiting_user_test','awaiting_prd_approval'].includes(state))return send({detail:{code:'merge_review_state_conflict'}},409);
        if(!matchesRelease(body))return send({detail:{code:'release_fingerprint_conflict'}},409);
        if(!Number.isInteger(body.pr_number)||body.pr_number<1)return send({detail:'invalid_pr_number'},422);
        return send({incident_id:id,state,merge_review:fixture.observeMerge(body.pr_number)});
      }
      else if(path.endsWith('/approve-prd')){
        const merge=application.data.merge_review;
        if(!matchesRelease(merge)||merge.human_merge_observed!==true||merge.expires_at<=Date.now()/1000)
          return send({detail:{code:'pull_request_merge_unobserved'}},409);
        if(state!=='awaiting_prd_approval')return send({detail:{code:'approval_state_conflict'}},409);
        if(!matchesRelease(body))return send({detail:{code:'release_fingerprint_conflict'}},409);
        const restore=body.restore_evidence;
        if(protocol==='dev-qa-prd/v3'){
          if(!matchesRelease(release.qa))return send({detail:{code:'qa_receipt_required'}},409);
          if(body.qa_receipt_id!==release.qa.receipt_id||body.risk_sha256!==release.risk_sha256)
            return send({detail:{code:'approval_evidence_conflict'}},409);
          if(release.risk.destructive&&(!restore||restore.confirmed!==true||restore.release_id!==release.release_id
            ||restore.plan_sha256!==release.plan_sha256||!restore.backup_ref?.trim()||!restore.restore_check_ko?.trim()))
            return send({detail:{code:'destructive_change_evidence_missing'}},409);
        } else if(body.user_test_id!==release.user_test?.id||!matchesRelease(release.user_test)){
          return send({detail:{code:'user_test_invalid_or_expired'}},409);
        }
        release.approval={id:'approval-a',kind:'human',subject:'local-operator',plan_sha256:release.plan_sha256,
          artifact_sha256:release.artifact_sha256,...(restore?{restore_evidence:restore}:{})};
        transition('prd_deploy_queued');
        return send({incident_id:id,state,approval:release.approval});
      } else return send({},404);
      return send({ok:true});
    }
    if(path.endsWith('/code-action/detail')){
      if(!active || fixture.denyDetails)return send({detail:'PRIVATE_ERROR_SENTINEL'},403);
      return send({summary,application,release:{incident_id:id,state,release},events:[]});
    }
    if(path.endsWith('/code-action'))return send(summary);
    const native='/api/application/v1/incidents/'+id;
    if(path===native || path===native+'/activity' || path===native+'/current-version-check'){
      if(!linked || !active || fixture.denyDetails)return send({detail:'PRIVATE_ERROR_SENTINEL'},403);
      if(path===native+'/activity'){
        const after=Number(url.searchParams.get('after')||0), page=events.filter(event=>event.id>after);
        return send({id,state,stages:application.stages,events:page,cursor:page.at(-1)?.id??after,has_more:false,active_jobs:[]});
      }
      if(path.endsWith('/current-version-check'))return send({eligible:false,reason_ko:'원래 요청을 확인하지 못했습니다.',
        release_id:release.release_id,service:application.service,environment:application.environment,latest:null});
      if(url.searchParams.get('view')==='stage'){
        const {raw,...data}=application.data;
        // The stage view never carries evidence text, only ids, sources and times.
        const evidence=(application.data.collection?.evidence ?? [original]).map(({text,...safe})=>({...safe,has_original:true}));
        return send({...application,data:{...data,collection:{...data.collection,evidence}}});
      }
      return send(application);
    }
    if(path.endsWith('/narrative')){
      const n=structuredClone(narrative);n.view_mode='live';n.incident.status=linked?'action_pending':'handed_off';n.incident.closed_at=null;
      if(linked)n.flow.nodes.push({id:'code-action-action-a',type:'code_action',label:'코드 수정 조치',role_ko:'코드 수정 조치',
        job_ko:'수정하고 검증합니다.',status:'running',inputs:[],lane:0,depth:Math.max(...n.flow.nodes.map(row=>row.depth))+1,card:null});
      return send(n);
    }
    if(path==='/api/incidents/971')return send({incident:{...narrative.incident,status:linked?'action_pending':'handed_off',closed_at:null},actions:[]});
    if(path.endsWith('/events'))return send({events:[],control:'running',streaming:false,execution_mode:'live'});
    if(path==='/api/unified/catalog')return send({enabled:true,profiles_configured:true,environments:['dev','prd'],
      services:[{service:'inventory',system:'trade',profile_id:'inventory'}]});
    if(path==='/api/console/incidents')return send({items:[{id:'legacy-native-17',native_id:'legacy-native-17',kind:'application',
      environment:'stg',namespace:'stg',workload:'inventory',system:'trade',status:'resolved',title:'퇴역 환경의 주문 이력',
      created_at:'2026-09-01T03:00:00Z',application_state:'completed'}],total:1,as_of:1000,newer_since_as_of:0,application_coverage:'observed'});
    if(path==='/api/unified/summaries')return send({incidents:[{id:'legacy-native-17',environment:'stg',service:'inventory',
      reason:'퇴역 환경의 주문 이력',state:'completed',root_incident_id:null}],total:1,as_of:1000});
    if(path==='/api/stream')return route.fulfill({contentType:'text/event-stream',body:': fixture\n\n'});
    if(path==='/api/llm/accounts')return send({accounts:[],mode:'mock'});
    return send({items:[],commands:[],incidents:[],total:0});
  });
  return fixture;
}
