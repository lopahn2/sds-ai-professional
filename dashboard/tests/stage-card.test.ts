import test from 'node:test';
import assert from 'node:assert/strict';
import type {AgentCard, FlowNode} from '../src/api.ts';
import type {WorkEvent} from '../src/ApplicationWorkTrace.tsx';
import {applicationFlow} from '../src/applicationFlow.ts';
import {semanticFlow} from '../src/semanticFlow.ts';
import {LEGACY_KO, PENDING_KO, readingNote, readingOf, salvage} from '../src/readingText.ts';
import {appEvidence, appSource, composition, k8sEvidence, k8sSource, uniqueQuotes, type AppObservation} from '../src/evidenceGroups.ts';
import {appInvestigationGoals, k8sInvestigationGoals, type AppRoleResult} from '../src/stageGoals.ts';
import {appClaims, approvalHold, deriveStageBrief, flowStatusTone, type AppSource} from '../src/stageBrief.ts';

// ---------------------------------------------------------------- reading rule
test('a displayable Korean passage is shown as it is', () => {
  assert.deepEqual(readingOf('재고 예약 요청에서 0으로 나누기 예외가 발생했습니다.'), {text: '재고 예약 요청에서 0으로 나누기 예외가 발생했습니다.'});
  assert.equal(salvage('분기가 원인입니다. 근거: source:src/App.java'), '분기가 원인입니다.');
  assert.equal(salvage('found.trim() 호출로 NullPointerException이 발생했습니다. 입력 전용 분기 두 곳이 원인입니다.'), '입력 전용 분기 두 곳이 원인입니다.', 'a sentence naming an exception class stays hidden; the rest remains')
  assert.equal(salvage('IllegalStateException으로 재고 조회가 실패했습니다. 따라서 단일 서비스의 국소 코드 원인으로 분류합니다. 최초 로그는 과거 관측입니다.'), '단일 서비스의 국소 코드 원인으로 분류합니다. 최초 로그는 과거 관측입니다.', 'a kept sentence loses the connective that pointed at the hidden one')
  assert.equal(salvage('IllegalStateException이 났습니다. 이에 따라, 재시도를 멈췄습니다.'), '재시도를 멈췄습니다.')
  assert.equal(salvage('따라서 첫 문장부터 읽을 수 있으면 그대로 둡니다.'), '따라서 첫 문장부터 읽을 수 있으면 그대로 둡니다.', 'nothing was hidden, so nothing is trimmed')
});
test('a passage being summarised reads 정리 중', () => {
  assert.deepEqual(readingOf(null, {state: 'pending'}), {note: PENDING_KO});
  assert.deepEqual(readingOf(null, {state: 'running'}), {note: PENDING_KO});
  assert.deepEqual(readingOf(null, {era: 'current', preparing: true}), {note: PENDING_KO});
});
test('records that predate the summary pipeline read 과거 데이터 없음', () => {
  assert.deepEqual(readingOf(null, {state: 'legacy'}), {note: LEGACY_KO});
  assert.deepEqual(readingOf(null, {era: 'legacy'}), {note: LEGACY_KO});
  assert.deepEqual(readingOf(null), {note: LEGACY_KO}, 'an older server sends neither state nor era');
});
test('a failed or filtered summary of current data is omitted, never shown as a failure', () => {
  for (const state of ['failed', 'missing', 'unobserved']) assert.equal(readingOf(null, {state}), null, state);
  assert.equal(readingOf('java.lang.IllegalStateException: stock', {state: 'ready'}), null);
  assert.equal(readingOf(null, {era: 'current'}), null);
  for (const state of ['pending', 'running', 'failed', 'missing', 'unobserved', 'legacy', undefined, null, 'other']) {
    const note = readingNote(state);
    assert.ok(!note || !/실패|해석 미관측|미기록/.test(note), String(state));
  }
});

// ---------------------------------------------------------------- evidence grouping
test('Kubernetes ids of one source merge; code references and unknown ids stay apart', () => {
  assert.equal(k8sSource('E3').key, 'E3');
  assert.equal(k8sSource('E3_service').key, 'E3');
  assert.equal(k8sSource('E3_service#0').key, 'E3');
  assert.equal(k8sSource('E8_code_refs').group, '코드 위치');
  assert.equal(k8sSource('E8_node').group, '노드 상태');
  assert.equal(k8sSource('E10_investigation').group, '추가 근거 탐색');
  assert.equal(k8sSource('R2').group, '참고 문서');
  assert.equal(k8sSource('made-up').group, '수집되지 않은 근거');
});
test('repeated and contained excerpts are dropped', () => {
  assert.deepEqual(uniqueQuotes(['a b', 'a  b', 'x a b y', 'z', '']), ['x a b y', 'z']);
});
const observations: AppObservation[] = [{id: 'E1-inventory', source: 'pod_log', service: 'inventory', at: 1000, ko: '재고 예약 중 0으로 나누기 예외', state: 'ready'},
  {id: 'E2-inventory', source: 'rollout', service: 'inventory', at: 2000, ko: null, state: 'legacy'}];
test('Application citations of one file merge by path; source code never gets a model summary', () => {
  const s = appEvidence([
    {ref: 'source:src/main/java/App.java', quote: 'if (q == 7) return 1/0;', role: '원인 분석'},
    {ref: 'source:src/main/java/App.java', quote: 'if (q == 7) return 1/0;', role: '심층 원인 추론'},
    {ref: 'file_sha256:src/main/java/App.java', quote: 'return item.trim();', role: '원인 분석'},
    {ref: 'E1-inventory', quote: 'ArithmeticException', role: '원인 분석'},
    {ref: 'E2-inventory', quote: 'rollout 41', role: '원인 분석'},
    {ref: 'original:signal', quote: 'HTTP 500', role: '원인 분석'},
    {ref: 'weird-ref', quote: 'x', role: '원인 분석'},
  ], observations);
  const code = s.groups.find(g => g.label === '소스 코드')!;
  assert.equal(code.rows.length, 1);
  assert.deepEqual([code.rows[0].label, code.rows[0].count, code.rows[0].detail], ['App.java', 3, 'src/main/java/App.java']);
  assert.deepEqual(code.rows[0].roles, ['원인 분석', '심층 원인 추론']);
  assert.equal(code.rows[0].quotes.length, 2);
  assert.ok(code.rows[0].fingerprint);
  assert.equal(code.rows[0].summary, null);
  const log = s.groups.find(g => g.label === '애플리케이션 로그')!;
  assert.deepEqual([log.rows[0].label, log.rows[0].summary], ['inventory · 애플리케이션 로그', {text: '재고 예약 중 0으로 나누기 예외'}]);
  assert.deepEqual(s.groups.find(g => g.label === '배포 변경')!.rows[0].summary, {note: LEGACY_KO});
  assert.equal(s.groups.at(-1)!.label, '출처 미확인');
  assert.equal(s.refs, 5);
  assert.equal(s.citations, 7);
  assert.equal(s.groups[0].label, '소스 코드', 'the most cited group comes first');
  for (const part of ['코드 1', '로그 1', '배포 1', '최초 신호 1']) assert.ok(composition(s).includes(part), part);
  assert.equal(appSource('followup:abc', []).group, '추가 근거 탐색');
});
test('Kubernetes quotes merge by source with their roles, count and Korean summary', () => {
  const card = (quotes: AgentCard['quotes'], extra: Partial<AgentCard> = {}) => ({kind: 'agent', candidates: [], quotes, ...extra}) as unknown as AgentCard;
  const q = (ref: string, quote: string, known = true) => ({ref, ref_ko: null, ref_known: known, quote, supports_raw: '', candidate_index: null});
  const s = k8sEvidence([
    {role: '원인 추론', card: card([q('E7_error_logs', 'OOMKilled'), q('E7_error_logs#0', 'OOMKilled'), q('E3_service', 'no endpoints')], {reading_era: 'current'} as Partial<AgentCard>)},
    {role: '반론 검토', card: card([q('E7', 'exit 137'), q('E99_nope', '?', false)], {reading_era: 'current'} as Partial<AgentCard>)},
  ], [{id: 1, source: 'loki', source_ko: '로그', target: 'x', ok: true, error: null, summary_ko: '메모리 부족으로 종료', ref: 'E7_error_logs', collected_at: '2026-11-21T01:00:00Z'}], []);
  const logs = s.groups.find(g => g.label === '오류 로그')!;
  assert.equal(logs.rows.length, 1);
  assert.deepEqual([logs.rows[0].count, logs.rows[0].roles, logs.rows[0].quotes], [3, ['원인 추론', '반론 검토'], ['OOMKilled', 'exit 137']]);
  assert.deepEqual(logs.rows[0].summary, {text: '메모리 부족으로 종료'});
  assert.equal(s.groups.find(g => g.label === '추가 근거 탐색')!.rows[0].known, false);
});

// ---------------------------------------------------------------- goal check = the backend gate
const role = (r: Partial<AppRoleResult> & {role: string}): AppRoleResult => ({label: r.role, ...r});
test('Application investigation goals follow the worker gate', () => {
  const ok = appInvestigationGoals({roles: [role({role: 'analyst', confidence: .97, unresolved: []}), role({role: 'critic', accepted: true, unresolved: []})],
    running: [], level: 1, errorCode: null, retries: ['citation_not_grounded']});
  assert.deepEqual(ok.map(g => g.state), ['ok', 'ok', 'ok', 'ok']);
  assert.equal(ok[2].detail, '재시도 후 통과');
  const low = appInvestigationGoals({roles: [role({role: 'analyst', confidence: .79})], running: [], level: 1, errorCode: null, retries: []});
  assert.equal(low[0].state, 'fail');
  const gaps = appInvestigationGoals({roles: [role({role: 'analyst', confidence: .9, unresolved: ['요청 수량']})], running: [], level: 1, errorCode: null, retries: []});
  assert.deepEqual([gaps[1].state, gaps[1].detail], ['fail', '부족한 근거 1건']);
  const cited = appInvestigationGoals({roles: [role({role: 'analyst', confidence: .9})], running: [], level: 1, errorCode: 'citation_not_grounded', retries: []});
  assert.equal(cited[2].state, 'fail');
  const level2 = appInvestigationGoals({roles: [role({role: 'analyst', confidence: .9}), role({role: 'critic', accepted: true})], running: ['specialist'], level: 2, errorCode: null, retries: []});
  assert.equal(level2[3].state, 'working', 'level 2 also needs the specialist');
  assert.equal(level2[3].detail, '심층 원인 추론 진행 중', 'only the role actually running is named');
  const rejected = appInvestigationGoals({roles: [role({role: 'analyst', confidence: .9}), role({role: 'critic', accepted: false})], running: [], level: 1, errorCode: null, retries: []});
  assert.equal(rejected[3].state, 'fail');
});
test('Kubernetes investigation goals read rejections and unlinked quotes', () => {
  const run = (role: string, card: Partial<AgentCard>, status = 'done') => ({role, label: role, status, card: {kind: 'agent', candidates: [], ...card} as AgentCard});
  const goals = k8sInvestigationGoals([run('cause_reasoner', {acceptance: {rejected: true, reason_raw: '', reason_ko: '근거 부족'}, quotes: [{ref: 'E1', ref_ko: null, ref_known: false, quote: 'x', supports_raw: '', candidate_index: null}]}),
    run('challenger', {}, 'running')]);
  assert.deepEqual(goals.map(g => g.state), ['fail', 'fail', 'working']);
});

// ---------------------------------------------------------------- brief
const node = (id: string, type: string, status = 'done', extra: Partial<FlowNode> = {}): FlowNode => ({
  id, type, status, label: id, role: null, role_ko: id, job_ko: '', model: null, effort: null, tokens: null, cost_usd: null, duration_ms: null,
  inputs: [], conclusion_ko: null, conclusion_raw: null, lane: 0, depth: 0, group: null, ...extra,
});
test('tones map stage status for the badge', () => {
  assert.deepEqual(['running', 'done', 'failed', 'awaiting_approval', 'skipped'].map(flowStatusTone), ['info', 'ok', 'danger', 'warn', 'muted']);
});
test('an Application investigation brief: conclusion, models, goals, remaining and merged evidence', () => {
  const sequence: [string, WorkEvent['data']][] = [
    ['stage', {}], ['role_started', {role: 'classifier', call_id: 'c0', model: 'gpt-6-luna', effort: 'low'}],
    ['role_completed', {role: 'classifier', call_id: 'c0', model: 'gpt-6-luna', effort: 'low', confidence: .92, level: 1, summary_ko: '코드 결함으로 판단해 분석팀을 배정합니다.'}],
    ['role_started', {role: 'analyst', call_id: 'c1', model: 'gpt-6.1-sol', effort: 'medium'}],
    ['role_completed', {role: 'analyst', call_id: 'c1', model: 'gpt-6.1-sol', effort: 'medium', confidence: .97, unresolved: [], follow_up: ['q'], follow_up_ko: ['수정 후 quantity=7을 다시 시험합니다.'],
      summary_ko: 'AppFaultBusiness의 입력 전용 분기 2곳이 원인입니다.', readings: {summary_ko: {state: 'ready', ko: null}},
      citations: [{ref: 'source:src/App.java', quote: 'return 1/0;'}, {ref: 'source:src/App.java', quote: 'return null.trim();'}, {ref: 'E1-inventory', quote: 'ArithmeticException'}]}],
    ['role_started', {role: 'critic', call_id: 'c2', model: 'gpt-6.2-astra', effort: 'high'}],
    ['role_completed', {role: 'critic', call_id: 'c2', model: 'gpt-6.2-astra', effort: 'high', accepted: true, unresolved: [], confidence: .9, summary_ko: '반대 근거가 없습니다.'}],
  ];
  const events = sequence.map(([event, data], index) => ({id: index + 1, at: 100 + index, event, data}));
  const flow = applicationFlow({id: 'inventory', state: 'patching', stages: [{state: 'analysis_queued', occurred_at: 100}, {state: 'analyzing', occurred_at: 101}, {state: 'patching', occurred_at: 120}],
    cursor: events.length, has_more: false, events}, {id: 'inventory', created_at: 100});
  const {nodes, edges} = semanticFlow(flow);
  const investigation = nodes.find(n => n.semantic.kind === 'investigation')!;
  const ids = new Set(investigation.semantic.members.flatMap(m => 'app' in m ? (m as unknown as {app: {eventIds: number[]}}).app.eventIds : []));
  const app: AppSource = {doc: {id: 'inventory', state: 'patching', environment: 'dev', service: 'inventory', created_at: 100, data: {analysis_routing: {effective_level: 1}}},
    saved: {}, events: events.filter(e => ids.has(e.id)), roundEvents: events, observations, summary: {}};
  const brief = deriveStageBrief({node: investigation, nodes, edges, app});
  assert.equal(brief.lead, 'AppFaultBusiness의 입력 전용 분기 2곳이 원인입니다.');
  assert.deepEqual(brief.models, ['gpt-6.1-sol · 중간', 'gpt-6.2-astra · 높음']);
  assert.deepEqual(brief.goals.map(g => g.state), ['ok', 'ok', 'ok', 'ok']);
  assert.deepEqual(brief.remaining, ['수정 후 quantity=7을 다시 시험합니다.']);
  assert.equal(brief.evidence?.refs, 2);
  assert.equal(brief.evidence?.groups[0].rows[0].count, 2);
  assert.equal(brief.calls.length, 2);
  assert.ok(brief.lineage.some(l => l.label === '대응 경로 결정' && l.text.includes('코드 결함')), JSON.stringify(brief.lineage));
});
test('a Kubernetes investigation brief takes the strongest candidate and counts its evidence', () => {
  const card = {kind: 'agent', agent_run_id: 1, summary_raw: null, summary_ko: '노드 메모리 압박으로 재시작이 반복됩니다.', reading_era: 'current',
    candidates: [{cause_raw: 'memory', cause_ko: '메모리 한도가 낮아 OOM 종료가 반복됩니다.', confidence: .86}, {cause_raw: 'probe', cause_ko: '헬스 체크가 너무 짧습니다.', confidence: .4}],
    quotes: [{ref: 'E7_error_logs', ref_ko: '오류 로그', ref_known: true, quote: 'OOMKilled', supports_raw: '', candidate_index: 0}],
    counter_evidence: [{text_raw: 'x', text_ko: '최근 배포 변경은 없었습니다.'}], verdict: null, verdict_ko: null, next_action: 'act', next_action_ko: '메모리 한도를 올립니다.',
    counter_evidence_count: 1, error: null, accepts_steering: false, steer_target_role: ''} as unknown as AgentCard;
  const {nodes, edges} = semanticFlow({nodes: [node('a1', 'agent', 'done', {role: 'cause_reasoner', role_ko: '원인 추론', model: 'gpt-6.2-sol', effort: 'medium', agent_run_id: 1, card})], edges: []});
  const data = {incident: {id: 1}, flow: {nodes: [], edges: []}, raw: [], headline: {impact: ''}, interpreting: false} as never;
  const brief = deriveStageBrief({node: nodes[0], nodes, edges, core: {data, preparing: false}});
  assert.equal(brief.lead, '메모리 한도가 낮아 OOM 종료가 반복됩니다.');
  assert.deepEqual(brief.models, ['gpt-6.2-sol · 중간']);
  assert.deepEqual(brief.remaining, ['최근 배포 변경은 없었습니다.', '메모리 한도를 올립니다.']);
  assert.equal(brief.composition, '로그 1');
});
test('the approval hold explains why production approval waits', () => {
  assert.equal(approvalHold({state: 'awaiting_prd_approval', data: {}}, {}), '사람의 PR 병합을 검증할 연결 정보가 없어 prd 승인이 보류됐습니다.');
  assert.equal(approvalHold({state: 'x', data: {}}, {approval: {subject: 'kim'}}), 'prd 승인이 기록됐습니다.');
});

// ---------------------------------------------------------------- 2026-11-28 situation, steps and claims
const coreData = {incident: {id: 1}, flow: {nodes: [], edges: []}, raw: [], headline: {impact: ''}, interpreting: false} as never;
test('the evidence brief leads with the situation, not the counts', () => {
  const card = {kind: 'evidence', total: 3, ok: 3, failed: 0, items: [],
    verdict: {state: 'fault_observed', label_ko: '장애 관측 중', detail_ko: '실패가 직접 보입니다.'},
    findings: [{kind: 'db_pool_state', label_ko: 'DB 커넥션 풀이 가득 찼습니다', detail_ko: '사용 중 5/5', refs: ['E6_metrics'], refs_ko: ['지표(Prometheus)'], severity: 'danger'}],
    digest: {state: 'ready', lines: [{text_ko: '요청의 99%가 실패합니다.', refs: ['E6_metrics'], refs_ko: ['지표(Prometheus)']}]}};
  const {nodes, edges} = semanticFlow({nodes: [node('evidence', 'evidence', 'done', {card} as never)], edges: []});
  const brief = deriveStageBrief({node: nodes[0], nodes, edges, core: {data: coreData, preparing: false}});
  assert.equal(brief.lead, '장애 관측 중 — DB 커넥션 풀이 가득 찼습니다');
  assert.equal(brief.checklist[0].severity, 'danger');
  assert.equal(brief.summary?.lines[0].text_ko, '요청의 99%가 실패합니다.');
  assert.deepEqual(brief.facts, [{label: '수집', value: '수집 3건 · 성공 3건 · 실패 0건'}]);
});
test('a routing card that is still deciding shows its steps and no decision', () => {
  const steps = ['features', 'rule', 'llm', 'final', 'model'].map(key => ({key, title_ko: key, detail_ko: '대기', items_ko: [], source: 'pending', done: false, running: key === 'llm'}));
  const card = {kind: 'routing', routing_id: null, level: null, level_ko: '판단 전', decided_by: null, decided_by_ko: null, confidence: null,
    steps, final_reason_ko: null, reason_raw: '', llm: null, model_policy: null, interpreting: false, pending_ko: '사건 수준 판단이 끝나지 않았습니다.'};
  const {nodes, edges} = semanticFlow({nodes: [node('router', 'router', 'running', {card} as never)], edges: []});
  const brief = deriveStageBrief({node: nodes[0], nodes, edges, core: {data: coreData, preparing: false}});
  assert.equal(brief.lead, '사건 수준 판단이 끝나지 않았습니다.');
  assert.doesNotMatch(brief.lead, /결정/);
  assert.deepEqual(brief.facts, []);
  assert.deepEqual(brief.steps.map(st => [st.done, st.running]), [[false, false], [false, false], [false, true], [false, false], [false, false]]);
});
test('the verification brief carries the per-claim table', () => {
  const claims = {verdict: 'supported', rows: [{index: 0, cause_ko: '풀 연결이 고정됐습니다.', cause_raw: 'x', confidence: .75, verdict: 'supported', verdict_ko: '지지',
    reason_raw: 'E7 shows it', reason_ko: null, evidence_refs: ['E7_error_logs'], quotes: [{ref: 'E7_error_logs', ref_ko: '로그', quote: 'sqlstate=25006'}], accepted: true}],
    forged: [], unknown_refs: [], verified_quote_count: 1};
  const card = {kind: 'agent', agent_run_id: 2, summary_raw: null, summary_ko: '1순위 후보가 지지됩니다.', reading_era: 'current', candidates: [],
    verdict: 'supported', verdict_ko: '근거로 지지', next_action: null, next_action_ko: null, counter_evidence_count: 0, error: null,
    accepts_steering: false, steer_target_role: '', claims} as unknown as AgentCard;
  const {nodes, edges} = semanticFlow({nodes: [node('v1', 'verify', 'done', {role: 'group_verifier', role_ko: '결과 확인', agent_run_id: 2, card})], edges: []});
  const brief = deriveStageBrief({node: nodes[0], nodes, edges, core: {data: coreData, preparing: false}});
  assert.equal(brief.claims?.rows[0].verdict_ko, '지지');
  assert.equal(brief.claims?.rows[0].quotes.length, 1);
});
test('an Application verifier with only raw model output has no recorded citation checks', () => {
  const ev = (data: object, id = 1) => ({id, at: 1, event: 'role_completed', data} as never);
  const cause = {cause_ko: '입력 분기에서 0으로 나눕니다.', evidence_refs: ['E1-inventory']};
  const verifier = ev({role: 'verifier', accepted: true, cause_candidates: [cause, {cause_ko: '배포 변경 때문입니다.', evidence_refs: ['E2-inventory']}],
    candidate_verdicts: [{index: 0, verdict: 'supported', reason_ko: 'E1에 예외가 그대로 있습니다.'}, {index: 1, verdict: 'refuted', reason_ko: '배포 전에도 실패했습니다.'}],
    citations: [{ref: 'E1-inventory', quote: '/ by zero'}]});
  const table = appClaims(verifier, [verifier]);
  assert.deepEqual(table?.rows.map(r => [r.verdict_ko, r.accepted, r.quotes.length]), [['대조 미기록', false, 0], ['대조 미기록', false, 0]]);
  const older = ev({role: 'verifier', accepted: true, citations: []}, 2);
  const analyst = ev({role: 'analyst', cause_candidates: [cause], citations: [{ref: 'E1-inventory', quote: '/ by zero'}]}, 3);
  assert.deepEqual(appClaims(older, [analyst, older])?.rows.map(r => [r.verdict_ko, r.accepted]), [['대조 미기록', false]]);
});
test('the Application routing brief lists the composed team with purpose, model and the floors applied', () => {
  const team = {template: 'normal', why_ko: '단일 서비스라 보통 팀이면 충분합니다.', proposed_by: 'ai', enforced_ko: ['수준 2 이상이라 반론 검토를 넣었습니다.'],
    roles: [{role: 'analyst', purpose_ko: '입력 분기 확인', model: 'gpt-6.1-sol', effort: 'medium', added_by: 'ai'},
            {role: 'critic', purpose_ko: '반론', model: 'gpt-6.2-astra', effort: 'high', added_by: 'rule'},
            {role: 'verifier', purpose_ko: '검증', model: 'gpt-6.1-sol', effort: 'medium', added_by: 'ai'}]};
  const classifier = {id: 2, at: 2, event: 'role_completed', data: {role: 'classifier', call_id: 'c0', level: 2, confidence: .8, summary_ko: '코드 결함입니다.'}};
  const flow = applicationFlow({id: 'a', state: 'analyzing', stages: [{state: 'analysis_queued', occurred_at: 1}], events: [
    {id: 1, at: 1, event: 'role_started', data: {role: 'classifier', call_id: 'c0'}}, classifier] as never, cursor: 2, has_more: false}, null);
  const {nodes, edges} = semanticFlow(flow);
  const node = nodes.find(n => n.semantic.kind === 'routing')!;
  const app = {doc: {id: 'a', state: 'analyzing', environment: 'dev', service: 'inventory', created_at: 1, data: {analysis_routing: {effective_level: 2, team}}},
    saved: {analysis_routing: {effective_level: 2, team}}, events: [classifier as never], roundEvents: [classifier as never], observations: [], summary: {}} as AppSource;
  const brief = deriveStageBrief({node, nodes, edges, app});
  assert.equal(brief.facts.find(f => f.label === '팀 구성 이유')?.value, '단일 서비스라 보통 팀이면 충분합니다.');
  assert.equal(brief.facts.find(f => f.label === '구성 주체')?.value, 'AI가 구성 · 보통 그룹 참고');
  assert.deepEqual(brief.steps.map(s => s.title), ['원인 분석', '반론 검토', '독립 검증', '규칙으로 보정']);
  assert.match(brief.steps[1].detail, /규칙으로 추가/);
});
