"""Actual SIMPLE graph and persisted independent review continue one incident."""
from copy import deepcopy
from fastapi import HTTPException
import pytest
from sqlalchemy import select, func
from app import db
from app.config import AppConfig, Settings
from app.evidence import Bundle, freeze_collection
from app.engine import Engine
from app.models import Incident, AgentRun, Evidence, CodeActionLink, WorkflowRun
from app.router import Decision
from app.workflows import AgentCall, build_simple_graph
from app.unified import UnifiedService, auto_continue
from app.application.main import create_app
from app.application.settings import ApplicationSettings
from conftest import needs_db
from isolated_sqlite import isolated_k8s_db

REFS=[{'file':'services/order.py','line':12,'symbol':'parse_order'}]
QUOTE='TypeError: order parser failed'
REPOSITORY = 'liveprobe/order'
IMAGE = REPOSITORY + '@sha256:' + 'a' * 64


def message(kind='code_fix'):
    cause='Order parser TypeError'
    return {'summary':cause,'summary_ko':'주문 코드의 파싱 오류입니다.',
        'evidence':[{'ref':'E7_error_logs','quote':QUOTE,'supports':cause},
                    {'ref':'E8_code_refs','quote':QUOTE,'supports':cause}],
        'root_cause_candidates':[{'cause':cause,'confidence':.95,'evidence_refs':['E7_error_logs', 'E8_code_refs']}],
        'counter_evidence':[],'confidence':.95,'verdict':'supported',
        'candidate_verdicts':[{'index':0,'verdict':'supported','reason':'실제 예외 인용 확인'}],
        'next_action':'handoff','action':None,'recommended_steps':[],
        'remediation':{'kind':kind,'why':'observed code exception','code_refs':deepcopy(REFS),'repro':None}}


def state():
    return {'incident':{'namespace':'dev','workload':'order','severity_level':'SIMPLE'},
        'features':{},'evidence':{'E7_error_logs':[QUOTE],'E8_code_refs':code_bundle().code_refs},
        'rag':[],'min_confidence':.6,'allowlist':['rollout_undo']}


def code_bundle():
    frames = [{**REFS[0], 'image': IMAGE}]
    return Bundle('dev', 'order', logs=[QUOTE], code_refs={
        'frames': frames, 'exceptions': [{'type': 'TypeError', 'message': QUOTE, 'frames': frames}]},
        source_view={'workload': {'source': 'receipt_verified', 'image': IMAGE}})


def record_collection(session, engine, bundle):
    workflow = WorkflowRun(incident_id=1, status='running', phase='analysis',
                           snapshot={'collection': freeze_collection(bundle)})
    session.add_all([workflow, Evidence(incident_id=1, source='code_refs', payload=bundle.code_refs)])
    session.flush()
    engine._workflow_run_id = workflow.id


def test_real_simple_graph_verifies_code_cause_without_creating_kubernetes_action():
    from app.code_defect_handoff import candidate_digest

    roles=[]
    def call(role,prompt):
        roles.append(role)
        return AgentCall(True,message(),len(roles))
    result=build_simple_graph(call).invoke(state())
    assert roles==['signal_analyst','result_verifier']
    assert result['outcome']=='handoff' and result['handoff']['workflow_status']=='verified'
    assert not result.get('action')
    candidate, = result['handoff']['root_cause_candidates']
    assert result['handoff']['verification']['reviewed_candidates'] == [
        {'agent_run_id': 2, 'index': 0, 'sha256': candidate_digest(candidate)}]


@pytest.mark.parametrize('mutation',['conflicting_refs','low_confidence','forged_quote','high_risk'])
def test_unverified_or_conflicting_simple_code_cause_never_marks_verified(mutation):
    current=state(); a=message();v=message()
    if mutation=='conflicting_refs':
        extra={'file':'services/other.py','line':20,'symbol':'other'}
        current['evidence']['E8_code_refs']['frames'].append(extra)
        v['remediation']['code_refs']=[extra]
    elif mutation=='low_confidence':v['confidence']=.1
    elif mutation=='forged_quote':v['evidence'][0]['quote']='invented quote not in source'
    else:current['incident']['severity_level']='HIGH_RISK'
    result=build_simple_graph(lambda role,prompt:AgentCall(True,deepcopy(a if role=='signal_analyst' else v),1)).invoke(current)
    assert result['outcome']=='handoff'
    assert result['handoff'].get('workflow_status')!='verified'


@pytest.fixture
def coordinator(monkeypatch):
    application=create_app(ApplicationSettings(database_url='sqlite:///:memory:',testing=True))
    application.state.store.initialize()
    service=UnifiedService(application,'workflow-test')
    service.control.catalog.profiles['order']['image_repository'] = REPOSITORY
    monkeypatch.setattr('app.unified._SERVICE',service)
    return service


@needs_db
def test_real_simple_graph_engine_persistence_and_auto_hook_continue_same_root(db_url,coordinator,monkeypatch):
    cfg=AppConfig()
    engine=Engine(cfg,Settings(_env_file=None),None,None,None)
    bundle=code_bundle()
    with db.session() as s:
        s.add(Incident(id=1,fingerprint='simple-test',namespace='dev',workload='order',status='analyzing',severity_level='SIMPLE',title='order code exception'))
        s.flush()
        record_collection(s, engine, bundle)
    def call(role,prompt):
        output=message()
        with db.session() as s:
            run=AgentRun(incident_id=1,role=role,provider='synthetic-test',model='synthetic',status='succeeded',output=output)
            s.add(run);s.flush();run_id=run.id
        return AgentCall(True,output,run_id)
    monkeypatch.setattr(engine,'_agent_runner',lambda *a,**kw:call)
    monkeypatch.setattr(engine,'_rag',lambda query:[])
    decision=Decision('SIMPLE','simple_group',{},'test',.95,'rules',policy={'selected_model':'synthetic'})
    engine._run_decision(1,decision,bundle,{'namespace':'dev','workload':'order','signals':['AppError']},'adaptive',{})
    with db.session() as s:
        inc=s.get(Incident,1)
        assert inc.handoff['workflow_status']=='verified'
        assert inc.handoff['remediation']['source']=='llm'
        assert inc.handoff['code_cause_verification']['verified']
    auto_continue(1)
    assert coordinator.summary(1)['linked']
    assert coordinator.summary(1)['state']=='collecting'


@needs_db
def test_both_code_marker_survives_successful_mitigation_and_rejects_new_failed_review(db_url,coordinator):
    engine=Engine(AppConfig(),Settings(_env_file=None),None,None,None)
    bundle=Bundle('dev','order',logs=[QUOTE],code_refs={'frames':deepcopy(REFS)})
    output=message('both')
    with db.session() as s:
        s.add(Incident(id=1,fingerprint='both-test',namespace='dev',workload='order',status='resolved',severity_level='COMPLEX',title='mitigated but needs code fix',handoff={}))
        s.flush()
        s.add(Evidence(incident_id=1,source='code_refs',payload=bundle.code_refs))
        s.add(AgentRun(incident_id=1,role='group_verifier',provider='synthetic-test',model='synthetic',status='succeeded',output=output))
    engine._save_remediation(1,bundle,output,verified=True)
    assert coordinator.summary(1)['eligible']
    with db.session() as s:
        s.add(AgentRun(incident_id=1,role='group_verifier',provider='synthetic-test',model='synthetic',status='failed',output=None))
    assert not coordinator.summary(1)['eligible']
    engine._save_remediation(1,bundle,output,verified=False)
    with db.session() as s: assert s.get(Incident,1).handoff['code_cause_verification']['verified'] is False
    assert not coordinator.summary(1)['eligible']


@needs_db
def test_group_both_marker_survives_actual_engine_early_return_after_mitigation(db_url,coordinator,monkeypatch):
    import app.engine as engine_module
    from app.code_defect_handoff import reviewed_candidate
    engine=Engine(AppConfig(),Settings(_env_file=None),None,None,None)
    bundle=code_bundle()
    output=message('both')
    with db.session() as s:
        s.add(Incident(id=1,fingerprint='both-return',namespace='dev',workload='order',status='analyzing',severity_level='COMPLEX',title='code failure'))
        s.flush()
        record_collection(s, engine, bundle)
        review=AgentRun(incident_id=1,role='group_verifier',provider='synthetic-test',model='synthetic',status='succeeded',output=output)
        s.add(review);s.flush();review_id=review.id
    candidate = {**output['root_cause_candidates'][0], 'verified_quotes': [{'ref': 'E8_code_refs', 'quote': QUOTE}]}
    result={'status':'verified','remediation':output['remediation'],'summary':'verified code and mitigation',
        'action':{'propose':True,'type':'rollout_restart','why':'bounded process mitigation'},
        'root_cause_candidates':[candidate],'confidence':.95,
        'verification': {'verdict': 'supported', 'reviewed_candidates': [
            reviewed_candidate(review_id, 0, candidate)]}}
    monkeypatch.setattr(engine_module,'run_group',lambda *a,**kw:deepcopy(result))
    monkeypatch.setattr(engine,'_rag',lambda query:[])
    def mitigation(iid,level,proposal,summary):
        assert proposal['type']=='rollout_restart'
        engine._set_status(iid,'resolved',status_reason='synthetic mitigation verified')
        return True
    monkeypatch.setattr(engine,'_propose_and_run',mitigation)
    engine._run_group(1,Decision('COMPLEX','complex_group',{},'test',.95,'rules',policy={}),bundle,
        {'namespace':'dev','workload':'order','signals':['AppError']})
    with db.session() as s:
        inc=s.get(Incident,1)
        assert inc.status == 'resolved'
        assert inc.handoff['workflow_status'] == 'verified'
        assert inc.handoff['code_cause_verification']['verified']
        assert inc.handoff['code_cause_verification']['verifier_run_id']==review_id
    auto_continue(1)
    assert coordinator.summary(1)['state']=='collecting'


@pytest.mark.parametrize('case', ['pinned', 'unbound', 'different_frame', 'different_candidate'])
def test_auto_continuation_requires_its_verified_candidate_to_bind_the_remediation_frame(
        case, coordinator, tmp_path):
    from app.code_defect_handoff import reviewed_candidate

    frame = dict(REFS[0])
    if case != 'unbound':
        frame['image'] = IMAGE
    cited = (dict(file='services/other.py', line=21, symbol='unrelated', image=IMAGE)
             if case == 'different_frame' else frame)
    frames = [frame] if cited == frame else [frame, cited]
    exception = {'type': 'TypeError', 'message': QUOTE, 'frames': [cited]}
    code = {'frames': frames, 'exceptions': [exception]}
    output = message()
    candidate = {**output['root_cause_candidates'][0], 'evidence_refs': ['E8_code_refs'],
                 'verified_quotes': [{'ref': 'E8_code_refs', 'quote': QUOTE}]}
    reviewed = ({'cause': 'Different supported diagnosis', 'evidence_refs': ['E7_error_logs']}
                if case == 'different_candidate' else candidate)
    candidates = [candidate] if reviewed == candidate else [reviewed, candidate]

    with isolated_k8s_db(tmp_path), db.session() as session:
        incident = Incident(fingerprint='automatic-code-handoff', namespace='dev', workload='order',
                            status='handed_off', severity_level='SIMPLE')
        session.add(incident)
        session.flush()
        workflow = WorkflowRun(incident_id=incident.id, phase='handed_off', status='succeeded', snapshot={
            'collection': {'namespace': 'dev', 'workload': 'order', 'code_refs': code,
                           'items': [{'source': 'code_refs'}],
                           'source_view': {'workload': {'source': 'receipt_verified', 'image': IMAGE}}}})
        session.add(workflow)
        session.flush()
        verifier = AgentRun(incident_id=incident.id, role='result_verifier', provider='synthetic-test',
                            model='synthetic', status='succeeded', output=output)
        session.add_all([verifier, Evidence(incident_id=incident.id, source='code_refs', payload=code)])
        session.flush()
        iid = incident.id
        incident.handoff = {
            'root_cause_candidates': candidates,
            'verification': {'verdict': 'supported', 'reviewed_candidates': [reviewed_candidate(verifier.id, 0, reviewed)]},
            'remediation': {**output['remediation'], 'source': 'llm'},
            'code_cause_verification': {'verified': True, 'verifier_run_id': verifier.id,
                                        'workflow_run_id': workflow.id},
        }
        session.commit()

        if case == 'pinned':
            auto_continue(iid)
            assert coordinator.summary(iid)['state'] == 'collecting'
            request = session.scalar(select(CodeActionLink.request).where(CodeActionLink.incident_id == iid))
            assert request['source_image'] == IMAGE
            assert 'services/order.py:12' in request['reason']
        else:
            with pytest.raises(HTTPException) as refused:
                coordinator.continue_incident(iid, {'subject': 'liveprobe', 'kind': 'machine'}, automatic=True)
            expected = ('code_candidate_identity_mismatch' if case == 'different_candidate'
                        else 'code_evidence_not_pinned_to_running_image')
            assert refused.value.detail['code'] == expected
            assert session.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid)) is None
