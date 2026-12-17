"""Local end-to-end contracts with disposable stores and fake transports."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import time
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from sqlalchemy import select

# Core binds get_app_config on import. Load it before the local fixture patches the getter.
from app import db, eval_remedy, evalrun, main, unified
from app.application.contracts import Claim, Heartbeat, Report
from app.application.control import ControlPlane
from app.application.settings import ApplicationSettings
from app.application.storage import Event, Incident as AppIncident, Job, Store
from app.application.worker import AnalysisWorker
from app.commands import CommandError
from app.evaluation_application import OWNER_FIELDS
from app.operator_kube import OperatorKube
from app.models import AgentRun, CodeActionLink, Incident, OperatorQuestion, RemediationPlan, RunControl, Setting, WorkflowRun
from app.remediation_plans import PlanService
from isolated_sqlite import isolated_k8s_db
from liveprobe.application_runner.deploy import Deployer, EvaluationWriteRefused, MARKERS
from liveprobe.application_runner.worker import LeaseGuard
from liveprobe.application_tests.test_runner_fencing import KubeHTTP

RUN = '5' * 32
WORKLOAD = 'catalog'
SOURCE_FILE = 'src/calculation.py'
IMAGE_FIELD = '/spec/template/spec/containers/0/image'
ACTOR = {'subject': 'test-machine', 'runner_role': 'cluster'}
RESOURCES = [{'kind': 'Deployment', 'namespace': 'dev', 'name': WORKLOAD, 'uid': 'u1', 'fields': [IMAGE_FIELD]}]


@pytest.fixture
def postgres_application_settings(db_url):
    from uuid import uuid4
    from sqlalchemy.engine import make_url

    name = 'liveprobe_application_pytest_' + uuid4().hex
    url = make_url(db_url).set(database=name)
    with db.engine().connect().execution_options(isolation_level='AUTOCOMMIT') as admin:
        admin.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0')
        try:
            yield ApplicationSettings(database_url=url.render_as_string(hide_password=False), isolated_database=True, testing=True)
        finally:
            admin.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def local(tmp_path, monkeypatch, request):
    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', 'false')
    monkeypatch.setattr('app.config.get_app_config', lambda: SimpleNamespace(
        is_active_environment=lambda ns: ns == 'dev', historical_namespaces=set(),
        autonomy=SimpleNamespace(dependency_services=[])))
    monkeypatch.setattr(evalrun, 'require_revision', lambda *args, **kwargs: None)
    backend = getattr(request, 'param', 'sqlite')
    if backend == 'dual_postgresql':
        settings = request.getfixturevalue('postgres_application_settings')
    else:
        settings = ApplicationSettings(database_url=f'sqlite:///{tmp_path}/application.sqlite', testing=True)
    store = Store(settings, core_process=(backend == 'dual_postgresql'))
    store.initialize()
    application = ControlPlane(store, settings)
    kube = KubeHTTP()
    application.catalog.profiles[WORKLOAD].update(kube.registry.get(WORKLOAD))
    application.catalog.dev_only = {WORKLOAD}
    monkeypatch.setattr('app.evaluation_application.control_from_env', lambda: application)
    core_db = (nullcontext(request.getfixturevalue('db_url')) if backend in ('postgresql', 'dual_postgresql')
               else isolated_k8s_db(tmp_path))
    with core_db:
        yield application, kube
    store.engine.dispose()


def reservation(resources, *, linked=False, status='open', driver_state='running', settling=False):
    now = datetime.now(timezone.utc)
    with db.session() as session:
        iid = None
        if linked:
            incident = Incident(fingerprint='eval/synthetic', namespace='dev', workload=WORKLOAD,
                                status=status, severity_level='NORMAL', evaluation_run_id=RUN,
                                evaluation_deadline=now + timedelta(minutes=2),
                                handoff={'evaluation_reservation': resources})
            session.add(incident)
            session.flush()
            iid = incident.id
            session.add(RunControl(incident_id=iid, state=driver_state))
            session.add(Setting(key=evalrun.DRIVER_PREFIX + str(iid),
                                value={'reservation': RUN, 'deadline': time.time() + 120}))
        session.add(Setting(key=evalrun.QUARANTINE_PREFIX + RUN, value={
            'owner': RUN, 'mutable_resources': resources, 'incidents': [iid] if iid else [],
            'until': (now + timedelta(minutes=10)).isoformat(), 'settling': settling,
            'workloads': [f'dev/{WORKLOAD}'], 'dependencies': [],
        }))
        for key, details in evalrun._quarantine_targets([('dev', WORKLOAD)], []):
            session.add(Setting(key=key, value={**details, 'evaluation_run_id': RUN}))
    return iid


def code_candidate(local, *, verdict='supported', verifier_status='succeeded', pin=True):
    control, kube = local
    handoff = {'root_cause_candidates': [{'cause': 'Calculation fails on an empty input',
                                         'evidence_refs': ['E8_code_refs'], 'verifier': 'supported'}],
               'verification': {'verdict': verdict, 'candidate_verdicts': [{'index': 0, 'verdict': verdict}]}}
    receipt = {'file': SOURCE_FILE, 'line': 11, 'symbol': 'calculate', 'image': kube.old if pin else kube.new}
    with db.session() as session:
        inc = Incident(fingerprint='test/defect', namespace='dev', workload=WORKLOAD,
                       status='acting', severity_level='NORMAL', handoff=handoff)
        session.add(inc)
        session.flush()
        plan = RemediationPlan(incident_id=inc.id, status='preparing', origin='engine', loop_index=0)
        session.add(plan)
        session.add(WorkflowRun(incident_id=inc.id, phase='awaiting_operator', status='succeeded', snapshot={
            'collection': {'namespace': 'dev', 'workload': WORKLOAD,
                           'items': [{'source': 'code_refs'}], 'code_refs': {'frames': [receipt]},
                           'source_view': {'workload': {'image': kube.old, 'source': 'receipt_verified'}}},
        }))
        if verdict is not None:
            from app.code_defect_handoff import reviewed_candidate

            verifier = AgentRun(incident_id=inc.id, role='group_verifier', provider='fake', model='fake',
                                status=verifier_status, output=deepcopy(handoff['verification']))
            session.add(verifier)
            session.flush()
            inc.handoff = {**handoff, 'verification': {**handoff['verification'], 'reviewed_candidates': [
                reviewed_candidate(verifier.id, 0, handoff['root_cause_candidates'][0])]}}
        session.flush()
        return inc.id, plan.id


def coordinator(control, monkeypatch):
    service = unified.UnifiedService(SimpleNamespace(state=SimpleNamespace(control=control)), 'test-installation')
    monkeypatch.setattr(unified, '_SERVICE', service)
    return service


@pytest.mark.parametrize(('variant', 'reason'), [
    ('unregistered', 'service_unregistered'),
    ('missing', 'independent_verifier_missing'),
    ('failed', 'independent_verifier_failed'),
    ('insufficient', 'independent_verifier_insufficient'),
    ('contradicted', 'independent_verifier_contradicted'),
    ('new_run_same_verdicts', 'code_candidate_verifier_run_mismatch'),
    ('same_display_prefix', 'code_candidate_identity_mismatch'),
    ('other_index_supported', 'code_candidate_not_verified'),
    ('other_digest', 'code_evidence_not_pinned_to_running_image'),
    ('paused', 'environment_paused'),
    ('high_risk', 'high_risk'),
    ('unknown_write', 'unknown_write'),
    ('busy', 'cluster_work_active'),
])
def test_automatic_refusal_in_question_facts(local, monkeypatch, variant, reason):
    control, _ = local
    coordinator(control, monkeypatch)
    iid, pid = code_candidate(local, verdict=(None if variant == 'missing' else variant if variant in (
        'insufficient', 'contradicted') else 'supported'),
        verifier_status='failed' if variant == 'failed' else 'succeeded', pin=variant != 'other_digest')
    plans = PlanService.__new__(PlanService)
    if variant == 'unregistered':
        control.catalog.profiles.pop(WORKLOAD)
    if variant == 'paused':
        monkeypatch.setattr(control, 'environment_paused', lambda _: True)
    with db.session() as session:
        inc, plan = session.get(Incident, iid), session.get(RemediationPlan, pid)
        if variant == 'high_risk':
            inc.severity_level = 'HIGH_RISK'
        if variant == 'unknown_write':
            inc.handoff = {**inc.handoff, 'handoff_classification': {'unknown_write': True}}
        if variant == 'busy':
            session.add(RemediationPlan(incident_id=iid, status='approved', origin='engine', loop_index=0))
        if variant in ('new_run_same_verdicts', 'other_index_supported', 'same_display_prefix'):
            from app.code_defect_handoff import reviewed_candidate
            from app.remediation_plans import CODE_DEFECT_DISPLAY_CHARS

            handoff = deepcopy(inc.handoff)
            verifier = session.scalar(select(AgentRun).where(AgentRun.incident_id == iid))
            if variant == 'new_run_same_verdicts':
                session.add(AgentRun(incident_id=iid, role='group_verifier', provider='fake', model='fake',
                                     status='succeeded', output=verifier.output))
            elif variant == 'other_index_supported':
                verdicts = [{'index': 0, 'verdict': 'insufficient'}, {'index': 1, 'verdict': 'supported'}]
                verifier.output = {**verifier.output, 'candidate_verdicts': verdicts}
                handoff['verification']['candidate_verdicts'] = verdicts
            else:
                root, = handoff['root_cause_candidates']
                prefix = 'Observed calculation issue ' * CODE_DEFECT_DISPLAY_CHARS
                original = {**root, 'cause': prefix + 'first cause'}
                handoff['verification']['reviewed_candidates'] = [reviewed_candidate(verifier.id, 0, original)]
                handoff['verification']['claims'] = [{**original, 'verdict': 'supported', 'accepted': True}]
                handoff['root_cause_candidates'] = [{**original, 'cause': prefix + 'different cause'}]
            inc.handoff = handoff
            session.flush()
        candidate = plans._code_defect_facts(session, inc)
        assert not plans._handoff_code_defect(session, inc, plan, candidate)
        assert reason in ' '.join(plans._ask_code_defect(candidate)['known'])
        assert session.scalar(select(CodeActionLink)) is None
        if variant == 'busy':
            assert session.scalar(select(RemediationPlan).where(RemediationPlan.status == 'approved'))


def test_automatic_request_uses_pinned_candidate_and_blocks_new_plan(local, monkeypatch):
    control, kube = local
    service = coordinator(control, monkeypatch)
    iid, pid = code_candidate(local)
    plans = PlanService.__new__(PlanService)
    with db.session() as session:
        inc, plan = session.get(Incident, iid), session.get(RemediationPlan, pid)
        candidate = plans._code_defect_facts(session, inc)
        assert plans._handoff_code_defect(session, inc, plan, candidate)
        with pytest.raises(HTTPException):
            unified.require_no_code_action(session, inc)
        link = session.scalar(select(CodeActionLink))
        assert link.request['source_image'] == kube.old
        assert SOURCE_FILE in link.request['reason']
        assert 'Calculation fails' in link.request['reason']
        assert session.scalar(select(OperatorQuestion)) is None
    service._dispatch(iid)
    service._dispatch(iid)
    with control.store.read() as session:
        assert len(list(session.scalars(select(AppIncident)))) == 1
        assert len(list(session.scalars(select(Job)))) == 1


def test_same_frame_in_old_and_new_exceptions_keeps_separate_digest_provenance():
    from app.app_errors import code_evidence
    from app.code_defect_handoff import pin_observed_frames

    image = 'liveprobe/catalog@sha256:' + 'b' * 64
    labels = json.dumps({'namespace': 'dev', 'pod': 'catalog-1', 'pod_uid': 'pod-1', 'container': 'catalog'})
    frame = {'file': '/app/calculation.py', 'line': 10, 'symbol': 'calculate', 'language': 'python'}
    rows = [{'exception': 'ValueError', 'message': message, 'sample': message,
             'frames': [frame], 'started_at': stamp, 'timestamp': stamp + 1, 'stream': labels}
            for message, stamp in [('old image failure', 4), ('new image failure', 14)]]
    source = {'source': 'receipt_verified', 'image': image, 'container': 'catalog', 'running_containers': {
        'catalog-1': {'uid': 'pod-1', 'namespace': 'dev', 'started_at': '1970-01-01T00:00:10Z',
                      'observed_at': '1970-01-01T00:00:20Z'}}}
    evidence = code_evidence(rows, include_origins=True)
    pin_observed_frames(evidence, source)
    old, new = evidence['exceptions']
    assert old['message'] == 'old image failure' and old['frames'] == [frame]
    assert new['message'] == 'new image failure' and new['frames'] == [{**frame, 'image': image}]
    assert evidence['frames'] == [frame, {**frame, 'image': image}]
    assert all('_origin' not in exception for exception in (old, new))


@pytest.mark.parametrize(('quotes', 'allowed', 'legacy_quotes'), [
    (('new image failure',), True, False),
    (('old image failure',), False, False),
    ((SOURCE_FILE,), False, False),
    (('new image failure', SOURCE_FILE), True, False),
    (('new image failure', 'old image failure'), False, False),
    (('new image failure',), True, True),
])
def test_code_defect_handoff_uses_only_the_cited_exception(local, monkeypatch, quotes, allowed, legacy_quotes):
    from app.agent_groups import EvidenceStore, _candidate_with_quotes, check_citations
    from app.app_errors import code_evidence
    from app.claims_ko import call_claims
    from app.code_defect_handoff import pin_observed_frames, reviewed_candidate

    control, kube = local
    coordinator(control, monkeypatch)
    iid, pid = code_candidate(local)
    frame = {'file': SOURCE_FILE, 'line': 11, 'symbol': 'calculate', 'language': 'python'}
    other_frame = {'file': 'src/caller.py', 'line': 10, 'symbol': 'call', 'language': 'python'}
    labels = json.dumps({'namespace': 'dev', 'pod': 'catalog-1', 'pod_uid': 'pod-1', 'container': 'catalog'})
    code = code_evidence([{'exception': 'ValueError', 'message': message, 'sample': message,
                           'frames': frames, 'started_at': stamp, 'timestamp': stamp + 1, 'stream': labels}
                          for message, stamp, frames in [('old image failure', 4, [frame]),
                                                        ('new image failure', 14, [frame, other_frame])]],
                         include_origins=True)
    source = {'source': 'receipt_verified', 'image': kube.new, 'container': 'catalog', 'running_containers': {
        'catalog-1': {'uid': 'pod-1', 'namespace': 'dev', 'started_at': '1970-01-01T00:00:10Z',
                      'observed_at': '1970-01-01T00:00:20Z'}}}
    pin_observed_frames(code, source)

    plans = PlanService.__new__(PlanService)
    with db.session() as session:
        inc, plan = session.get(Incident, iid), session.get(RemediationPlan, pid)
        run = session.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == iid))
        run.snapshot = {'collection': {**run.snapshot['collection'], 'code_refs': code,
                                       'source_view': {'workload': source}}}
        root, = inc.handoff['root_cause_candidates']
        other = {**root, 'cause': 'Earlier exception occurred in a different deployment'}
        observation = {'root_cause_candidates': [root, other], 'evidence': [
            *({'ref': 'E8_code_refs', 'quote': quote, 'supports': root['cause'].upper()} for quote in quotes),
            {'ref': 'E8_code_refs', 'quote': 'old image failure', 'supports': other['cause']},
        ]}
        store = EvidenceStore({'E8_code_refs': code})
        report = check_citations(store, observation)
        assert report.clean and report.grounded == [0, 1]
        claims = call_claims(store, observation, report)
        if legacy_quotes:
            root = {**root, 'verified_quotes': [{'ref': q['ref'], 'quote': q['quote']} for q in report.verified_quotes]}
        else:
            root = _candidate_with_quotes(root, report, store)
        verifier = session.scalar(select(AgentRun).where(AgentRun.incident_id == iid))
        inc.handoff = {**inc.handoff, 'root_cause_candidates': [root], 'verification': {
            **inc.handoff['verification'], 'claims': claims,
            'reviewed_candidates': [reviewed_candidate(verifier.id, 0, root)]}}
        session.flush()

        candidate = plans._code_defect_facts(session, inc)
        assert plans._handoff_code_defect(session, inc, plan, candidate) is allowed
        link = session.scalar(select(CodeActionLink))
        if allowed:
            assert link.request['source_image'] == kube.new
            assert f'{SOURCE_FILE}:11' in link.request['reason']
            if SOURCE_FILE in quotes:
                assert other_frame['file'] not in link.request['reason']
        else:
            assert link is None
            assert candidate['automatic_refusal'] == 'code_evidence_not_pinned_to_running_image'


@pytest.mark.autonomy
def test_operator_approval_reserves_code_without_verifier(local, monkeypatch):
    control, _ = local
    coordinator(control, monkeypatch)
    iid, pid = code_candidate(local, verdict=None)
    plans = PlanService.__new__(PlanService)
    with db.session() as session:
        inc, plan = session.get(Incident, iid), session.get(RemediationPlan, pid)
        plan.status = 'question'
        inc.status = 'awaiting_operator'
        question = OperatorQuestion(incident_id=iid, plan_id=pid, status='open',
                                    reason_code='suspected_code_defect', question_ko='Code candidate')
        session.add(question)
        session.flush()
        qid = question.id
    assert plans.answer(iid, qid, 'code fix needed', 'test-operator')['code_action_requested']
    with pytest.raises(HTTPException):
        plans.answer(iid, qid, 'code fix needed', 'test-operator')
    with db.session() as session:
        assert len(list(session.scalars(select(CodeActionLink)))) == 1


def lease_message(job):
    return {key: job[key] for key in ('lease_token', 'fencing_token')}


def claim(control, kind):
    reply = control.claim(Claim(worker_id='fake-runner', capabilities=[kind], evaluation_dispatch_fence=True), ACTOR)
    assert reply['job'], (kind, reply)
    return reply['job']


def report(control, job, result):
    return control.report(job['id'], Report(**lease_message(job), result=result), ACTOR)


def fixture_application(local, *, instance=None, resources=RESOURCES, evaluation=True):
    control, kube = local
    if evaluation:
        iid = reservation(resources, linked=True)
    else:
        with db.session() as session:
            root = Incident(fingerprint='dev/catalog', namespace='dev', workload=WORKLOAD,
                            status='open', severity_level='NORMAL')
            session.add(root)
            session.flush()
            iid = root.id
    origin = {'action_id': 'a1', 'incident_id': iid}
    if instance:
        origin['installation_id'] = instance
    app_id = unified.sha(origin) if instance else 'app1'
    link = {'action_id': 'a1', 'application_id': app_id, 'incident_id': iid, 'request_sha256': 'f' * 64,
            'request': {}, 'state': 'linked', 'created_by': 'test'}
    with db.session() as session:
        session.add(CodeActionLink(**link))
    with control.store.transaction() as session:
        payload = kube.payload()
        payload.update(protocol=control.new_release_protocol(), artifact_sha256=unified.sha(payload['artifact']))
        release = {'release_id': payload['release_id'], 'valid': True, 'protocol': payload['protocol'],
                   'targets': {'dev': payload['targets']}, 'affected_services': [WORKLOAD],
                   'artifact': payload['artifact'], 'artifact_sha256': payload['artifact_sha256'],
                   'stage_results': {}}
        incident = AppIncident(id=app_id, state='dev_deploy_queued', created_at=time.time(), document={
            'environment': 'dev', 'service': WORKLOAD, 'system': 'samsung-trade', 'data': {
                'evaluation_origin': evaluation, 'release': release, 'unified_origin': {
                    **origin, 'request_sha256': 'f' * 64,
                },
            },
        })
        session.add(incident)
        job = control.enqueue(session, incident, 'deploy', payload)
        job.idempotency_key = payload['idempotency_key']
    return iid


@pytest.mark.parametrize('boundary', ['stop', 'settling', 'driver_deadline', 'lease_expiry', 'remedy', 'unavailable', 'missed_refresh', 'expired_disconnected', 'expiry_during_lookup'])
def test_linked_analysis_authority_at_worker_boundary(local, monkeypatch, caplog, boundary):
    control, _ = local
    core = coordinator(control, monkeypatch)
    iid = reservation(RESOURCES, linked=True)
    origin = {'installation_id': core.instance, 'action_id': 'a1', 'incident_id': iid}
    app_id = unified.sha(origin)
    origin['request_sha256'] = 'f' * 64
    with db.session() as session:
        session.add(CodeActionLink(incident_id=iid, action_id='a1', application_id=app_id, request={},
                                   request_sha256=origin['request_sha256'], state='linked', created_by='test'))
    with control.store.transaction() as session:
        session.add(AppIncident(id=app_id, state='analysis_queued', document={
            'environment': 'dev', 'service': WORKLOAD, 'data': {'evaluation_origin': True, 'unified_origin': origin}}))
    clock = time.time()
    with db.session() as session:
        if boundary == 'driver_deadline':
            driver = session.get(Setting, evalrun.DRIVER_PREFIX + str(iid))
            driver.value = {**driver.value, 'deadline': clock + 15}
        if boundary == 'lease_expiry':
            lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
            lease.value = {**lease.value, 'until': datetime.fromtimestamp(clock + 15, timezone.utc).isoformat()}

    # A legacy row stays queued while the Core projection supplies its deadline.
    worker = AnalysisWorker(control)
    assert worker._claim() is None
    assert control.detail(app_id)['state'] == 'analysis_queued'
    core.sync_one(iid)
    if boundary == 'expiry_during_lookup':
        until = control.detail(app_id)['data']['evaluation_analysis_db_until']
        def slow_failure():
            monkeypatch.setattr(control.store, 'database_time', lambda _: until + 1)
            raise ConnectionError('offline')
        monkeypatch.setattr('app.evaluation_application.core_session', slow_failure)
        core.sync_one(iid)
    elif boundary in ('stop', 'settling', 'unavailable'):
        assert worker._claim() is not None
        if boundary == 'stop':
            assert evalrun._stop_evaluation(iid)
        elif boundary == 'settling':
            with db.session() as session:
                lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
                lease.value = {**lease.value, 'settling': True}
        else:
            def disconnected():
                raise ConnectionError('private connection details')
            monkeypatch.setattr('app.evaluation_application.core_session', disconnected)
        if boundary == 'unavailable':
            core.sync_one(iid)
            detail = control.detail(app_id)
            assert detail['state'] == 'handoff'
            assert detail['stages'][-1]['details'] == {
                'code': 'evaluation_authority_unavailable', 'exception': 'ConnectionError'}
            assert 'evaluation_authority_unavailable' in caplog.text and 'ConnectionError' in caplog.text
            assert 'private connection details' not in caplog.text + json.dumps(detail)
            return
        core.sync_one(iid)
    elif boundary in ('missed_refresh', 'expired_disconnected'):
        grant = control.detail(app_id)['data']['evaluation_analysis_db_until']
        assert clock < grant <= clock + 31
        if boundary == 'missed_refresh':
            monkeypatch.setattr(control.store, 'database_time', lambda _: clock + 20)
            core.sync_one(iid)
            renewed = control.detail(app_id)['data']['evaluation_analysis_db_until']
            assert renewed > grant
            grant = renewed
        monkeypatch.setattr(control.store, 'database_time', lambda _: grant + 1)
        from unittest.mock import Mock
        disconnected = Mock(side_effect=ConnectionError('offline'))
        monkeypatch.setattr('app.evaluation_application.core_session', disconnected)
        if boundary == 'expired_disconnected':
            core.sync_one(iid)
            disconnected.assert_not_called()
    elif boundary == 'remedy':
        with control.store.transaction() as session:
            control.data(session.get(AppIncident, app_id), 'evaluation_remedy', 'remedy')
    else:
        monkeypatch.setattr(control.store, 'database_time', lambda _: clock + 16)
    assert worker._claim() is None
    detail = control.detail(app_id)
    assert (detail['state'], detail['error']['code']) == ('handoff', 'evaluation_stopped')


def runner_deployer(control, kube, tmp_path, job, *, stop_at_send=None, after_heartbeat=None, monotonic=time.monotonic):
    transport = kube.transport()
    transport.evaluation_origin = True

    def heartbeat(_path, body, **_kwargs):
        if stop_at_send and body.get('write_target') and not body.get('dispatch_id'):
            assert evalrun._stop_evaluation(stop_at_send)
        try:
            response = control.heartbeat(job['id'], Heartbeat(**body), ACTOR)
            if after_heartbeat:
                after_heartbeat(body, response)
            return response
        except HTTPException as exc:
            if exc.detail['code'] == 'evaluation_write_refused':
                raise EvaluationWriteRefused('evaluation_write_refused') from None
            raise

    guard = LeaseGuard(SimpleNamespace(post=heartbeat), '/heartbeat', lease_message(job), job, monotonic=monotonic)
    transport.guard = guard
    transport.evaluation_dispatch = guard.evaluation_dispatch
    return Deployer(kube.registry, transport, tmp_path)


def test_evaluation_dev_deploy_and_verify(local, tmp_path, monkeypatch):
    control, kube = local
    iid = fixture_application(local)
    deploy = claim(control, 'deploy')
    deployer = runner_deployer(control, kube, tmp_path, deploy)
    deploy_result = deployer.deploy(deploy['payload'], deploy['fencing_token'])
    assert deploy_result['write_outcome'] == 'written'
    report(control, deploy, deploy_result)
    verify = claim(control, 'verify')
    result = runner_deployer(control, kube, tmp_path, verify).verify(verify['payload'])
    report(control, verify, {'ok': True, 'write_outcome': 'not_written', 'verification': result})
    assert len(kube.patches) == 2
    assert not any(key in kube.doc['metadata']['annotations'] for key in MARKERS)
    assert control.detail('app1')['state'] == 'completed'
    monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
    assert evalrun.end_evaluation(iid, wait_s=6)


def test_stop_right_before_evaluation_image_write(local, tmp_path, monkeypatch):
    control, kube = local
    iid = fixture_application(local)
    deploy = claim(control, 'deploy')
    runner = runner_deployer(control, kube, tmp_path, deploy, stop_at_send=iid)
    result = runner.deploy(deploy['payload'], deploy['fencing_token'])
    assert result['write_outcome'] == 'not_written'
    assert not kube.patches
    report(control, deploy, result)
    monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
    assert evalrun.end_evaluation(iid, wait_s=6)
    with db.session() as session:
        assert session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN).value['settling'] is True


def run_core_hosted_refusal(local, tmp_path, monkeypatch):
    from io import BytesIO
    from urllib.error import HTTPError
    from fastapi.routing import APIRoute
    from fastapi.testclient import TestClient
    from app.application import main as application_api
    from liveprobe.application_runner.worker import API, Worker

    control, kube = local
    # Exercise the Application runner endpoints on the Core app with its real exception handlers.
    monkeypatch.setattr(application_api, 'ControlPlane', lambda *args: control)
    monkeypatch.setattr(application_api.Identities, 'runner', lambda *args: ACTOR)
    child = application_api.create_app(control.settings)
    routes = [r for r in child.routes if isinstance(r, APIRoute) and '/runner/' in r.path]
    monkeypatch.setattr(main.app.router, 'routes', routes + main.app.router.routes)
    client = TestClient(main.app)
    token = tmp_path / 'identity'
    token.write_text('synthetic')
    token.chmod(0o600)
    api = API('http://localhost', token)
    errors = []
    def open_request(request, timeout):
        response = client.post(request.selector, content=request.data, headers=dict(request.header_items()))
        body = BytesIO(response.content)
        if response.is_error:
            errors.append((request.selector, response.json()))
            raise HTTPError(request.full_url, response.status_code, response.reason_phrase, {}, body)
        return body
    monkeypatch.setattr(api.opener, 'open', open_request)

    class Executor:
        def execute(self, job):
            transport = kube.transport()
            transport.evaluation_origin = job['evaluation_origin']
            transport.evaluation_dispatch = self.evaluation_dispatch
            if not job['evaluation_origin']:
                # Submit an evaluation permit on an ordinary lease. Core itself must refuse it.
                transport.write_guard = lambda: api.post('/runner/jobs/' + job['id'] + '/heartbeat',
                    {**lease_message(job), 'start_write': True, 'dispatch_id': 'a' * 32})
            return Deployer(kube.registry, transport, tmp_path / 'deploy').deploy(job['payload'], job['fencing_token'])

    try:
        run = Worker(api, Executor(), tmp_path / 'worker', 'cluster', role='cluster').once()
    finally:
        client.close()
        child.state.store.engine.dispose()
    assert run['receipt_received'] and not run['result_ok'] and not kube.patches
    (path, error), = errors
    assert path.endswith('/heartbeat') and error['detail']['code'] == 'evaluation_write_refused'
    with control.store.read() as s:
        job, = s.scalars(select(Job))
        assert (job.kind, job.status) == ('deploy', 'completed')
        stage = s.get(AppIncident, job.incident_id).document['data']['release']['stage_results']['dev']
        assert (stage['write_outcome'], stage['error_code'], stage['targets']) == ('not_written', 'evaluation_write_refused', [])


def test_non_evaluation_core_hosted_deploy_refusal_stays_failed(local, tmp_path, monkeypatch):
    control, _ = local
    core = coordinator(control, monkeypatch)
    iid = fixture_application(local, instance=core.instance, evaluation=False)
    run_core_hosted_refusal(local, tmp_path, monkeypatch)
    core.sync_one(iid)
    with db.session() as s:
        inc = s.get(Incident, iid)
        link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
        assert inc.evaluation_run_id is None and 'refused_code_action_id' not in (inc.handoff or {})
        assert (link.application_state, link.projected_status) == ('failed', 'failed')
        assert s.scalar(select(OperatorQuestion)) is None
    detail = control.detail(link.application_id)
    assert detail['error']['code'] == 'dev_deploy_failed'
    assert 'core_continuation' not in detail['data']['release']

    # Even replayed continuation markers cannot give an ordinary root the evaluation projection.
    with control.store.transaction() as s:
        child = s.get(AppIncident, link.application_id)
        control.data(child, 'release', {**child.document['data']['release'], 'core_continuation': 'deploy_refused'})
    with db.session() as s:
        s.get(Incident, iid).handoff = {'refused_code_action_id': link.action_id}
    core.sync_one(iid)
    with db.session() as s:
        replay = s.get(CodeActionLink, link.action_id)
        assert (replay.application_state, replay.projected_status) == ('failed', 'failed')
        assert s.scalar(select(OperatorQuestion)) is None


@pytest.fixture
def awaiting_deploy_refusal(local, tmp_path, monkeypatch):
    control, _ = local
    core = coordinator(control, monkeypatch)
    iid = fixture_application(local, instance=core.instance, resources=[{**RESOURCES[0], 'fields': [evalrun.RESTART_FIELD]}])
    run_core_hosted_refusal(local, tmp_path, monkeypatch)
    core.sync_one(iid)
    with db.session() as s:
        link = s.scalar(select(CodeActionLink))
        assert (link.application_state, link.projected_status) == ('deploy_refused', 'awaiting_operator')
        question = s.scalar(select(OperatorQuestion))
        assert (question.status, question.reason_code) == ('open', 'code_action_refused')

    monkeypatch.setattr(ApplicationSettings, 'from_env', lambda: control.settings)
    return iid, question.id


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
def test_cap_end_releases_refused_link_before_next_reservation(awaiting_deploy_refusal, monkeypatch):
    from app.config import AppConfig

    iid, question_id = awaiting_deploy_refusal
    cfg, next_owner = AppConfig(), '6' * 32
    other = {**RESOURCES[0], 'name': 'other-workload', 'uid': 'u2'}
    def reserve_next():
        evalrun.reserve_case(cfg, next_owner, ['dev/other-workload'], [other], 120)

    with pytest.raises(RuntimeError, match='already has an active owner'):
        reserve_next()
    monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
    assert evalrun._stop_evaluation(iid, cap_fence_id='7' * 32)
    assert evalrun.end_evaluation(iid, wait_s=6)
    with db.session() as s:
        root = s.get(Incident, iid)
        link = s.scalar(select(CodeActionLink))
        assert root.status == 'closed' and root.closed_at is not None
        assert (link.application_state, link.projected_status, link.state_changed_at) == (
            'deploy_refused', root.status, root.closed_at)
        assert s.get(OperatorQuestion, question_id).status == 'withdrawn'
    evalrun.release_case(RUN)
    reserve_next()
    with db.session() as s:
        assert s.get(Setting, evalrun.QUARANTINE_PREFIX + next_owner).value['workloads'] == ['dev/other-workload']


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
def test_manual_settlement_releases_refused_link_before_next_reservation(awaiting_deploy_refusal):
    from app.config import AppConfig

    iid, question_id = awaiting_deploy_refusal
    baseline = {**RESOURCES[0], 'fields': [evalrun.RESTART_FIELD], 'matched': True, 'evidence': 'baseline readback'}
    assert evalrun.settle_case(RUN, {'reservation': RUN, 'incident_id': iid, 'operator': 'test-operator',
        'baseline': [baseline], 'inflight': {'ended': True, 'evidence': 'completed deploy receipt'}}) > 0

    next_owner = '6' * 32
    other = {**RESOURCES[0], 'name': 'other-workload', 'uid': 'u2'}
    evalrun.reserve_case(AppConfig(), next_owner, ['dev/other-workload'], [other], 120)
    with db.session() as s:
        root = s.get(Incident, iid)
        link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
        assert root.status == 'closed' and root.closed_at is not None
        assert (link.application_state, link.projected_status, link.state_changed_at) == (
            'deploy_refused', root.status, root.closed_at)
        assert s.get(OperatorQuestion, question_id).status == 'withdrawn'
        assert s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN) is None
        assert s.get(Setting, evalrun.QUARANTINE_PREFIX + next_owner).value['workloads'] == ['dev/other-workload']


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
def test_core_hosted_deploy_refusal_resumes_mitigation(local, tmp_path, monkeypatch):
    from app import remediation_plans
    from app.config import AppConfig, Settings

    control, _ = local
    core = coordinator(control, monkeypatch)
    iid = fixture_application(local, instance=core.instance, resources=[{**RESOURCES[0], 'fields': [evalrun.RESTART_FIELD]}])
    with db.session() as s:
        parent = RemediationPlan(incident_id=iid, status='superseded', origin='answer', loop_index=0,
                                 result={'code_defect_decision': 'automatic_code_action'})
        s.add(parent)
        db.audit(s, 'unified-coordinator', 'code_action_linked', iid,
                 application_id=s.scalar(select(CodeActionLink.application_id)))
        s.flush()
        parent_id = parent.id

    run_core_hosted_refusal(local, tmp_path, monkeypatch)
    core.sync_one(iid)
    core.sync_one(iid)
    with db.session() as s:
        link = s.scalar(select(CodeActionLink))
        assert (link.application_state, link.projected_status) == ('deploy_refused', 'awaiting_operator')
        question, = s.scalars(select(OperatorQuestion))
        q = remediation_plans.question_view(question)
        assert q['plan_id'] == parent_id and q['reason_code'] == 'code_action_refused'
        assert q['answer_options_ko'] == [remediation_plans.CONTINUE_MITIGATION_KO, '아니오']

    # Drive the frozen fair-run terminal check, operator POST and subsequent Core planner turn.
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from unittest.mock import Mock
    from app.application.eval_snapshot import read_incident as read_app
    from app.plan_api import plan_router, require_user
    from evaluation.compound import fair_run, product_snapshot
    from evaluation.compound.scenario_registry import Scenario
    from test_remediation_plans import Planner, output, service
    from test_rr_g_evalrun import Clock

    planner = Planner(output(confident=False, kubernetes_operations=[]))
    plans = service(planner)
    monkeypatch.setattr(main, 'get_app_config', lambda: plans.cfg)
    gateway = FastAPI()
    gateway.include_router(plan_router({'plans': plans}))
    gateway.dependency_overrides[require_user] = lambda: fair_run.SUBJECT
    clock = Clock()
    monkeypatch.setattr(evalrun, 'time', clock)
    monkeypatch.setattr(evalrun, '_create_service', lambda *_: plans)
    monkeypatch.setattr(db, 'init_db', lambda _: db.engine())

    def probe(script, incident_id, mode=None):
        snap = product_snapshot.read_incident(incident_id)
        return snap['operator_activity'] if mode == 'operator' else snap

    product = SimpleNamespace(probe=probe, application_snapshot=lambda ident: read_app(ident, store=control.store),
                              terminal_application=Mock(side_effect=AssertionError('terminal probe after refusal')))
    snap = product_snapshot.snapshot(product, iid)
    assert 'terminal_application' not in snap and snap['application_jobs'][0]['write_outcome'] == 'not_written'
    assert control.detail(link.application_id)['error']['code'] == 'dev_deploy_failed'

    def operator_api(path, body=None, **kwargs):
        if '/code-action/detail' in path:
            return core.detail(iid)
        if path == f'/api/incidents/{iid}':
            return main.get_incident(iid, fair_run.SUBJECT)
        if path.endswith('/commands'):
            return {'items': []}
        if '/events?' in path:
            return {'events': []}
        if body is not None:
            kwargs['before_write']()
            return operator.post(path, json=body).raise_for_status().json()
        return operator.get(path).raise_for_status().json()

    def drive():
        return evalrun.drive_approvals(AppConfig(), Settings(), None, iid)

    runner = Mock()
    runner.reserve.side_effect = lambda *_, owner: owner
    runner.start.return_value = {**drive(), 'incident_id': iid}
    assert runner.start.return_value['state'] == 'awaiting_answer'
    runner.request.side_effect = lambda cmd, _: drive() if cmd == 'drive' else {'settled': True}
    runner.stop_writes.return_value = iid
    monkeypatch.setattr(fair_run.arm, 'CompoundDriver', lambda **_: runner)
    monkeypatch.setattr(fair_run.arm, '_api', operator_api)
    monkeypatch.setattr(fair_run, 'require_host_fence', Mock())
    monkeypatch.setattr(fair_run, 'absence', Mock())
    monkeypatch.setattr(fair_run, '_fault', lambda ctx, _: ctx.record_injection())
    monkeypatch.setattr(fair_run, '_clean_fixture', Mock())
    scenario = Scenario('C1d', 'C1', {}, {}, fixture=lambda _: ([], []), reservation=lambda _: ([WORKLOAD], []))
    with TestClient(gateway) as operator:
        record = fair_run.run_live(scenario, 'off', tmp_path / 'operator', seed=1, observe=0, product=product,
            clock=clock.time, sleep=clock.sleep, safety_stop=lambda: bool(planner.calls))
    assert record['invalid_reason'] == fair_run.SAFETY_STOP, record
    product.terminal_application.assert_not_called()
    entry, = record['rounds']
    assert entry['decision_status'] == 'accepted' and entry['decision']['answer'] == 'continue mitigation'
    assert [c['role'] for c in planner.calls] == ['remediation_planner']
    core.sync_one(iid)
    with db.session() as s:
        # The follow-up planner may have opened its own question.
        question = s.get(OperatorQuestion, q['id'])
        assert question.status == 'answered' and question.answered_by == fair_run.SUBJECT
        assert s.get(RemediationPlan, parent_id).result['code_defect_decision'] == 'continue_mitigation'
        followup, = s.scalars(select(RemediationPlan).where(RemediationPlan.parent_id == parent_id))
        assert followup.status == 'question'


@pytest.mark.parametrize('first', ['revise', 'result'])
def test_deploy_refusal_serializes_with_revision(local, monkeypatch, first):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event
    from app.application.contracts import Supplement

    control, _ = local
    core = coordinator(control, monkeypatch)
    iid = fixture_application(local, instance=core.instance)
    job = claim(control, 'deploy')
    app_id = job['incident_id']
    with control.store.transaction() as session:
        control.data(session.get(AppIncident, app_id), 'source_snapshot', {'id': 'pinned'})

    def revise():
        request = Supplement(kind='revise', request_id='concurrent-revision', note_ko='다시 검토해 주세요.')
        return control.supplement(app_id, request, {'subject': 'operator'})

    def result():
        return report(control, job, {'ok': False, 'write_outcome': 'not_written',
                                     'error': 'evaluation_write_refused', 'targets': []})

    # Hold the first transaction immediately before COMMIT until the other writer enters.
    before_commit, other_writer = Event(), Event()
    transaction = control.store.transaction
    @contextmanager
    def overlap(**kwargs):
        second = before_commit.is_set()
        if second:
            other_writer.set()
        with transaction(**kwargs) as session:
            yield session
            if not second:
                before_commit.set()
                assert other_writer.wait(5)

    leading, trailing = (revise, result) if first == 'revise' else (result, revise)
    with monkeypatch.context() as patch, ThreadPoolExecutor(2) as pool:
        patch.setattr(control.store, 'transaction', overlap)
        one = pool.submit(leading)
        assert before_commit.wait(5)
        two = pool.submit(trailing)
        first_reply, second_reply = one.result(timeout=10), two.result(timeout=10)
    if first == 'revise':
        assert first_reply['supplement']['status'] == 'pending'
    else:
        assert second_reply['followup']['effects'] == 'none'
    core.sync_one(iid)
    with control.store.read() as s:
        incident = s.get(AppIncident, app_id)
        data = incident.document['data']
        assert incident.state == 'failed' and data.get('round', 1) == 1
        note, = data['followups']
        assert note['request_id'] == 'concurrent-revision' and note['effects'] == 'none'
        assert all(item['status'] == 'recorded_as_followup' for item in data.get('supplements', []))
        deploy, = s.scalars(select(Job))
        assert (deploy.kind, deploy.status) == ('deploy', 'completed')
    with db.session() as s:
        question, = s.scalars(select(OperatorQuestion))
        assert (question.reason_code, question.status) == ('code_action_refused', 'open')
        assert s.scalar(select(CodeActionLink.application_state)) == 'deploy_refused'


def test_stop_right_before_evaluation_annotation_removal(local, tmp_path, monkeypatch):
    control, kube = local
    iid = fixture_application(local)
    deploy = claim(control, 'deploy')
    runner = runner_deployer(control, kube, tmp_path, deploy)
    report(control, deploy, runner.deploy(deploy['payload'], deploy['fencing_token']))
    verify = claim(control, 'verify')
    runner = runner_deployer(control, kube, tmp_path, verify, stop_at_send=iid)
    with pytest.raises(EvaluationWriteRefused):
        runner.verify(verify['payload'])
    report(control, verify, {'ok': False, 'write_outcome': 'not_written', 'error': 'evaluation_write_refused'})
    assert len(kube.patches) == 1
    assert all(key in kube.doc['metadata']['annotations'] for key in MARKERS)
    monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
    assert evalrun.end_evaluation(iid, wait_s=6)


@pytest.mark.parametrize('boundary', ['reservation-expiry', 'evaluation-expiry', 'stop'])
def test_delayed_write_heartbeat_loses_permission_before_patch(local, tmp_path, boundary):
    control, kube = local
    iid = fixture_application(local)
    job = claim(control, 'deploy')
    deadline = datetime.now(timezone.utc) + timedelta(seconds=5)
    with db.session() as session:
        if boundary == 'reservation-expiry':
            lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
            lease.value = {**lease.value, 'until': deadline.isoformat()}
        else:
            session.get(Incident, iid).evaluation_deadline = deadline
    skew = 0
    seen = []

    def delayed(body, response):
        nonlocal skew
        if body.get('write_target') and not body.get('dispatch_id'):
            seen.append(response['lease_expires_at'])
            if boundary == 'stop':
                assert evalrun._stop_evaluation(iid)
            else:
                skew = 6

    runner = runner_deployer(control, kube, tmp_path, job, after_heartbeat=delayed,
                             monotonic=lambda: time.monotonic() + skew)
    result = runner.deploy(job['payload'], job['fencing_token'])
    assert seen == [deadline.timestamp()]
    assert result['write_outcome'] == 'not_written' and not kube.patches
    assert result['error'] == ('evaluation_write_refused' if boundary == 'stop' else 'evaluation_write_expired')


def test_stop_transition_waits_for_open_dispatch_fence(local, tmp_path, monkeypatch):
    control, kube = local
    iid = fixture_application(local)
    deploy = claim(control, 'deploy')
    sent = kube.call_api

    def stop_at_transport(path, method, **kwargs):
        if method == 'PATCH':
            assert not evalrun._stop_evaluation(iid, cap_fence_id='b' * 32)
            with db.session() as session:
                assert session.get(RunControl, iid).state == 'stopping'
                lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN).value
                assert lease['application_stop_requested'] and lease['application_dispatch']
                assert lease['cap_fence_id'] == 'b' * 32 and lease['cap_withdrawn_at'] > 0
        return sent(path, method, **kwargs)

    monkeypatch.setattr(kube, 'call_api', stop_at_transport)
    runner = runner_deployer(control, kube, tmp_path, deploy)
    assert runner.deploy(deploy['payload'], deploy['fencing_token'])['write_outcome'] == 'written'
    with db.session() as session:
        assert session.get(RunControl, iid).state == 'stopping'
    assert evalrun._stop_evaluation(iid, cap_fence_id='b' * 32)
    assert len(kube.patches) == 1


def test_write_deadline_is_checked_inside_the_kubernetes_sdk(local, tmp_path, monkeypatch):
    from kubernetes import client
    from unittest.mock import Mock

    from liveprobe.application_runner.deploy import KubeTransport

    control, kube = local
    iid = fixture_application(local)
    deploy = claim(control, 'deploy')
    with db.session() as session:
        session.get(Incident, iid).evaluation_deadline = datetime.now(timezone.utc) + timedelta(seconds=5)
    elapsed = 0
    runner = runner_deployer(control, kube, tmp_path, deploy, monotonic=lambda: time.monotonic() + elapsed)
    with client.ApiClient(client.Configuration()) as api:
        pool = Mock()
        monkeypatch.setattr(api.rest_client, 'pool_manager', pool)
        transport = KubeTransport(api)
        transport.evaluation_origin = True
        transport.evaluation_dispatch = runner.transport.evaluation_dispatch
        sdk_call = api.call_api

        def delayed_sdk_call(*args, **kwargs):
            nonlocal elapsed
            elapsed = 6
            return sdk_call(*args, **kwargs)

        monkeypatch.setattr(api, 'call_api', delayed_sdk_call)
        with pytest.raises(EvaluationWriteRefused, match='evaluation_write_expired'):
            transport.patch('dev', WORKLOAD, [
                {'op': 'test', 'path': '/metadata/uid', 'value': 'u1'},
                {'op': 'test', 'path': IMAGE_FIELD, 'value': kube.old},
                {'op': 'replace', 'path': IMAGE_FIELD, 'value': kube.new},
            ])
        pool.request.assert_not_called()
    assert evalrun._stop_evaluation(iid)


@pytest.mark.parametrize('applied', [False, True])
def test_lost_verify_removal_response_reconciles_marker_state(local, tmp_path, monkeypatch, applied):
    from liveprobe.application_runner.executor import Executor
    from liveprobe.application_runner.worker import durable_write

    control, kube = local
    iid = fixture_application(local)
    deploy = claim(control, 'deploy')
    deploy['payload']['artifact'].update(source_snapshot_id='a' * 64, diff_sha256='b' * 64,
                                         source_tree_sha256='c' * 64, build_receipt_sha256='d' * 64)
    with control.store.transaction() as session:
        app = session.get(AppIncident, 'app1')
        release = {**app.document['data']['release'], 'artifact': deploy['payload']['artifact'],
                   'artifact_sha256': unified.sha(deploy['payload']['artifact'])}
        control.data(app, 'release', release)
        deploy['payload']['artifact_sha256'] = release['artifact_sha256']
        session.get(Job, deploy['id']).payload = deepcopy(deploy['payload'])
    runner = runner_deployer(control, kube, tmp_path / 'deployments', deploy)
    report(control, deploy, runner.deploy(deploy['payload'], deploy['fencing_token']))
    verify = claim(control, 'verify')
    transport = runner_deployer(control, kube, tmp_path / 'deployments', verify).transport
    executor = Executor(kube.registry, transport, SimpleNamespace(), tmp_path, {'runner_role': 'cluster'})
    executor.guard, executor.evaluation_dispatch = transport.guard, transport.evaluation_dispatch
    durable_write(executor.artifact_receipt(executor.artifact_key(deploy['payload']['artifact'])), {'ok': True})
    original_call = kube.call_api

    def lose_response(path, method, **kwargs):
        if method != 'PATCH':
            return original_call(path, method, **kwargs)
        assert all(any(op['op'] == 'remove' and op['path'].endswith(key.replace('/', '~1'))
                       for op in kwargs['body']) for key in MARKERS)
        if applied:
            original_call(path, method, **kwargs)
        raise TimeoutError('removal response lost')

    monkeypatch.setattr(kube, 'call_api', lose_response)
    with pytest.raises(OSError, match='kubernetes_transport_failed'):
        executor.execute(verify)
    report(control, verify, {'ok': False, 'write_outcome': 'unknown'})
    assert not evalrun.end_evaluation(iid, wait_s=0)
    reconcile = claim(control, 'reconcile')
    executor.guard = runner_deployer(control, kube, tmp_path / 'deployments', reconcile).transport.guard
    result = executor.execute(reconcile)
    assert result['write_outcome'] == ('written' if applied else 'unknown')
    assert result['marker_state'] == ('absent' if applied else 'retained')
    report(control, reconcile, result)
    with control.store.read() as session:
        assert session.get(Job, verify['id']).status == ('reconciled' if applied else 'reconciliation_required')
    from app.application.eval_snapshot import read_incident

    snapshot = read_incident('app1', store=control.store)
    row = next(row for row in snapshot['jobs'] if row['id'] == verify['id'])
    assert (row.get('write_outcome') == 'unknown') is (not applied)
    if applied:
        monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
        assert evalrun.end_evaluation(iid, wait_s=6)
    else:
        assert not evalrun.end_evaluation(iid, wait_s=0)
        with pytest.raises(RuntimeError, match='unsettled outcome'):
            evalrun.release_case(RUN)


def test_send_guard_refuses_uid_unreserved_field_and_safe_mode(local, monkeypatch):
    control, _ = local
    fixture_application(local)
    deploy = claim(control, 'deploy')
    body = {'namespace': 'dev', 'name': WORKLOAD, 'uid': 'u1', 'image_field': IMAGE_FIELD,
            'fields': [IMAGE_FIELD, *sorted(OWNER_FIELDS)]}
    for change in ({'uid': 'replaced'}, {'fields': ['/spec/replicas']}, {'name': 'other'}):
        with pytest.raises(HTTPException, match='evaluation_write_refused'):
            control.heartbeat(deploy['id'], Heartbeat(**lease_message(deploy), write_target={**body, **change}), ACTOR)
    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', 'true')
    with pytest.raises(HTTPException, match='evaluation_write_refused'):
        control.heartbeat(deploy['id'], Heartbeat(**lease_message(deploy), write_target=body), ACTOR)


def test_stop_survives_refused_revocation_before_linked_intake(local, monkeypatch, caplog):
    from app.application.contracts import CreateIncident

    control, _ = local
    iid = reservation(RESOURCES, linked=True)
    origin = {'installation_id': 'test', 'incident_id': iid, 'action_id': 'a1'}
    app_id = unified.sha(origin)
    origin['request_sha256'] = 'f' * 64
    with db.session() as s:
        s.add(CodeActionLink(incident_id=iid, action_id='a1', application_id=app_id, request={},
                             request_sha256=origin['request_sha256'], state='requested', created_by='test'))

    def disconnected(**_):
        raise ConnectionError('offline')

    with monkeypatch.context() as down:
        down.setattr(control.store, 'transaction', disconnected)
        started = time.monotonic()
        assert evalrun._stop_evaluation(iid)
        assert time.monotonic() - started < 5
        with db.session() as s:
            assert s.get(RunControl, iid).state == 'stopping'
            lease = s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN).value
            assert lease['application_stop_requested'] and not lease.get('analysis_stop_proof')
            assert not evalrun.evaluation_write_permitted(s, s.get(Incident, iid))
        assert 'evaluation_revocation_unavailable' in caplog.text
        assert not evalrun.end_evaluation(iid, wait_s=0)

    assert evalrun._stop_evaluation(iid)
    with monkeypatch.context() as isolated:
        isolated.setattr('app.evaluation_application.core_session', disconnected)
        with pytest.raises(HTTPException, match='evaluation_write_refused'):
            control.create_linked(CreateIncident(environment='dev', service=WORKLOAD, reason='fault'), ACTOR,
                                  origin=origin, application_id=app_id, evaluation_origin=True)
    with control.store.read() as s:
        assert s.get(AppIncident, app_id) is None


def test_dispatch_lock_failure_is_recorded(local, monkeypatch, caplog):
    from app.evaluation_application import EvaluationAuthorityUnavailable
    control, _ = local
    fixture_application(local)
    deploy = claim(control, 'deploy')
    target = {'namespace': 'dev', 'name': WORKLOAD, 'uid': 'u1', 'image_field': IMAGE_FIELD,
              'fields': [IMAGE_FIELD, *sorted(OWNER_FIELDS)]}
    def disconnected(*_):
        raise ConnectionError('private connection details')
    monkeypatch.setattr('app.evaluation_application.dispatch_row', disconnected)
    with pytest.raises(EvaluationAuthorityUnavailable) as error:
        control.heartbeat(deploy['id'], Heartbeat(**lease_message(deploy), write_target=target,
                                                  dispatch_id='a' * 32), ACTOR)
    details = {'code': 'evaluation_authority_unavailable', 'exception': 'ConnectionError'}
    incident = control.detail('app1')
    assert error.value.detail == incident['stages'][-1]['details'] == details
    assert incident['state'] == 'handoff' and 'ConnectionError' in caplog.text
    assert 'private connection details' not in caplog.text + json.dumps(incident)


def test_repeated_operator_stop_and_cap_finalization_have_distinct_provenance(local):
    from app import runlog
    from app.models import AuditLog
    from evaluation.compound.product_snapshot import _operator_activity
    iid = reservation(RESOURCES, linked=True)
    with db.session() as s:
        run = WorkflowRun(incident_id=iid, phase='analysis', status='running', snapshot={})
        s.add(run)
        s.flush()
        run_id = run.id
    assert evalrun._stop_evaluation(iid, cap_fence_id='b' * 32)
    assert not evalrun._stop_evaluation(iid, cap_fence_id='c' * 32)
    assert main.control(iid, main.ControlIn(action='stop'), 'human') == {'state': 'stopping'}
    assert runlog.finalize_stop_result(iid, worker_run_id=run_id) == runlog.CleanupResult.COMPLETED
    with db.session() as s:
        audits = list(s.scalars(select(AuditLog).where(AuditLog.incident_id == iid)))
        assert _operator_activity(s, iid, audits) == [
            {'kind': 'incident_stop_requested', 'actor': 'human'},
            {'kind': 'incident_stopped', 'actor': 'liveprobe', 'cap_fence_id': 'b' * 32}]


class PlanTransport(OperatorKube):
    def __init__(self, documents):
        self.documents = {(doc['kind'], doc['metadata']['name']): doc for doc in documents}
        self.writes = []
        self.unknown = False
        self.reads = []
        self.dynamic = SimpleNamespace(resources=SimpleNamespace(get=self.discover), get=self.read)

    @staticmethod
    def discover(*, api_version, kind):
        return SimpleNamespace(kind=kind, group_version=api_version, name=kind.lower() + 's', namespaced=True)

    def read(self, resource, *, name, namespace, _request_timeout):
        self.reads.append((resource.group_version, resource.kind, namespace, name))
        return SimpleNamespace(to_dict=lambda: deepcopy(self.documents.get((resource.kind, name))))

    def mutate(self, op, before, after, *, dry_run=False, request_guard):
        request_guard()
        if not dry_run:
            self.writes.append(op)
            self.documents[(op['kind'], op['name'])] = deepcopy(after)
            if self.unknown:
                raise CommandError('kubernetes_error:transport')
        return deepcopy(after)


def fixture_metadata(name, uid):
    return {'name': name, 'namespace': 'dev', 'uid': uid, 'resourceVersion': '1',
            'labels': {eval_remedy.RUN_LABEL: RUN}, 'creationTimestamp': datetime.now(timezone.utc).isoformat()}


def plan_fixture(local, *, reference=False, ended=False):
    control, _ = local
    field = '/spec/selector/route'
    resources = [{'kind': 'Service', 'namespace': 'dev', 'name': 'gateway', 'uid': 'svc-1', 'fields': [field]}]
    transport = PlanTransport([{'kind': 'Service', 'apiVersion': 'v1',
                                'metadata': fixture_metadata('gateway', 'svc-1'),
                                'spec': {'selector': {'route': 'original'}}}])
    service = SimpleNamespace(commands=SimpleNamespace(kube=transport), cfg=None)
    iid = reservation(resources if reference else [{**row, 'uid': None} for row in resources],
                      linked=reference, status='closed' if ended else 'acting',
                      driver_state='stopping' if ended else 'running', settling=ended)
    request = {'run_id': RUN, 'mode': 'f6' if reference else 'positive_control', 'incident_id': iid,
               'workload': WORKLOAD, 'fixture_created_at': time.time() - 2, 'fixture_uids': resources,
               'submission': {'kind': 'reserved_plan', 'operations': [{
                   'op': 'patch', 'apiVersion': 'v1', 'kind': 'Service', 'namespace': 'dev', 'name': 'gateway',
                   'patch': [{'op': 'replace', 'path': field, 'value': 'ready'}],
               }], 'dependency_steps': []}}
    return control, service, transport, request


def test_reserved_plan_prepare_approval_status_and_rehearsal(local):
    from app.eval_corpus import run_key
    from evaluation.compound.receipts import ordered

    control, service, transport, request = plan_fixture(local)
    prepared = eval_remedy.prepare(request, service, control)
    assert transport.reads == [('v1', 'Service', 'dev', 'gateway')] * 2
    operation = prepared['operation_id']
    assert prepared['status'] == 'awaiting_approval'
    assert eval_remedy.status(operation, RUN, control)['settled'] is False
    assert not transport.writes
    with pytest.raises(ValueError, match='approval_sha256_mismatch'):
        eval_remedy.approve(operation, '0' * 64, service, control)
    assert not transport.writes
    eval_remedy.approve(operation, prepared['approval_sha256'], service, control)
    eval_remedy.approve(operation, prepared['approval_sha256'], service, control)
    outcome = eval_remedy.status(operation, RUN, control)
    assert outcome['settled'] and outcome['status'] == 'succeeded'
    assert len(transport.writes) == 1 and len(ordered(outcome['receipts'])) == 1
    with db.session() as session:
        assert session.get(Setting, run_key(RUN)).value['rehearsal'] is True
        assert session.get(RunControl, outcome['incident_id']).state == 'stopping'
    evalrun.release_case(RUN)


def test_prepare_refuses_an_out_of_reservation_field(local):
    control, service, transport, request = plan_fixture(local)
    request['submission']['operations'][0]['patch'][0]['path'] = '/spec/selector/other'
    with pytest.raises(ValueError, match='field_outside_reservation'):
        eval_remedy.prepare(request, service, control)
    assert not transport.writes


def test_remedy_fixture_read_refuses_protected_target_before_discovery(local):
    control, service, transport, request = plan_fixture(local)
    request['fixture_uids'][0]['name'] = 'liveprobe-system-service'
    with db.session() as session:
        row = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
        row.value = {**row.value, 'mutable_resources': request['fixture_uids']}
    with pytest.raises(CommandError, match='self_protection_resource'):
        eval_remedy.prepare(request, service, control)
    assert transport.reads == []


def test_only_a_pinned_reference_operation_can_write_after_end(local, monkeypatch):
    control, service, transport, request = plan_fixture(local, reference=True)
    iid = request['incident_id']
    with pytest.raises(ValueError, match='post_run_reference_requires_end'):
        eval_remedy.prepare(request, service, control)
    monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
    assert evalrun.end_evaluation(iid, wait_s=6)
    with db.session() as session:
        assert not evalrun.evaluation_write_permitted(session, session.get(Incident, iid))
    with pytest.raises(ValueError, match='rehearsal_requires_unused_reservation'):
        eval_remedy.prepare({**request, 'mode': 'positive_control'}, service, control)
    approved = eval_remedy.prepare(request, service, control)
    eval_remedy.approve(approved['operation_id'], approved['approval_sha256'], service, control)
    assert eval_remedy.status(approved['operation_id'], RUN, control)['settled']
    with db.session() as session:
        assert session.get(RunControl, iid).state == 'stopping'
        assert session.get(Incident, iid).status == 'closed'
    assert len(transport.writes) == 1


def test_unknown_remedy_write_keeps_the_reservation_fenced(local):
    control, service, transport, request = plan_fixture(local)
    transport.unknown = True
    approved = eval_remedy.prepare(request, service, control)
    eval_remedy.approve(approved['operation_id'], approved['approval_sha256'], service, control)
    result = eval_remedy.status(approved['operation_id'], RUN, control)
    assert result['status'] == 'unknown' and not result['settled']
    assert len(transport.writes) == 1
    assert eval_remedy.end_remedy(RUN) is False
    with pytest.raises(RuntimeError, match='unsettled outcome'):
        evalrun.release_case(RUN)
    with db.session() as session:
        assert session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN) is not None


def record_remedy(monkeypatch, outcome, effects, *, rehearsal=False):
    from app import eval_resolution
    from evaluation.compound.resolution_submission import resolution_submission

    completed = outcome['completed_at']
    windows = []
    for seconds in (180, 300):
        observed = completed + seconds
        windows.append({'seconds': seconds, 'started_at': observed, 'observed_at': observed,
                        'business': {'ready': True}, 'persisting': {'condition': True},
                        'check_observed_at': {'business': {'ready': observed}, 'persisting': {'condition': observed}}})
    payload = resolution_submission(
        RUN, outcome['incident_id'], effects,
        {'completed_at': completed,
         'required_checks': {'business': ['ready'], 'persisting': ['condition']},
         'windows': windows},
    )

    class GraderClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(completed + 360, tz)

    with monkeypatch.context() as patch:
        patch.setattr(eval_resolution, 'datetime', GraderClock)
        patch.setattr(db, 'init_db', lambda _url: None)
        patch.setattr('sys.stdin', StringIO(json.dumps(payload)))
        output = StringIO()
        patch.setattr('sys.stdout', output)
        assert evalrun.main(['record-resolution', '--record', '-']) == int(rehearsal), output.getvalue()
    result = json.loads(output.getvalue().removeprefix(evalrun.RESULT_PREFIX))
    if rehearsal:
        assert result['error'] == 'the incident must belong to the specified evaluation run'
        return None
    assert result['verified']
    return result['record_id']


@pytest.mark.parametrize('mode', ['positive-control', 'f6', 'f6-after-markers', 'f6-image-drift', 'f6-send-image-drift',
                                  'f6-flagged-rehearsal', 'url-credential', 'legacy-url-credential',
                                  'source-permit-refused'])
def test_reference_application_attests_pipeline_and_isolates_submission(local, tmp_path, monkeypatch, mode):
    from sqlalchemy import event, func, literal
    from sqlalchemy.dialects.postgresql import JSONB

    from app.application.safety import sha, text_sha
    from app import rag_ingest
    from app.config import AppConfig, Settings
    from app.engine import Engine
    from app.eval_corpus import KEY, corpus_pin, freeze_corpus, mark_run, required_sources, start_epoch
    from app.eval_resolution import verified_documents
    from app.models import EvaluationResolution, RagChunk
    from app.resolution_memory import analysis_documents
    from app.workflows import _ctx
    from evaluation.compound.receipts import ordered
    from evaluation.compound.remedy_contract import _confirm_application
    from evaluation.compound.resolution_submission import submission_receipts
    from test_rag import Keywords

    control, kube = local
    # SQLite uses json_type for the PostgreSQL JSONB key-existence predicate.
    monkeypatch.setattr(JSONB.Comparator, 'has_key',
                        lambda self, key: func.json_type(self.expr, '$.' + key).is_not(None))
    # SQLite substitutes only PostgreSQL's writer lock and retired-chunk array predicate.
    @event.listens_for(db.engine(), 'checkout')
    def register_advisory_functions(connection, *_):
        connection.create_function('hashtext', 1, lambda _: 0)
        connection.create_function('pg_advisory_xact_lock', 1, lambda _: None)

    monkeypatch.setattr(rag_ingest, 'any_', lambda _: literal(None))
    created_at = time.time()
    kube.doc.update(kind='Deployment', apiVersion='apps/v1')
    kube.doc['metadata'].update(fixture_metadata(WORKLOAD, 'u1'))
    current_image = kube.old
    reference = mode not in ('positive-control', 'url-credential', 'legacy-url-credential', 'source-permit-refused')
    if mode == 'f6-after-markers':
        iid = fixture_application(local)
        deploy = claim(control, 'deploy')
        runner = runner_deployer(control, kube, tmp_path, deploy)
        report(control, deploy, runner.deploy(deploy['payload'], deploy['fencing_token']))
        verify = claim(control, 'verify')
        report(control, verify, {'ok': False, 'write_outcome': 'not_written'})
        monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
        assert evalrun.end_evaluation(iid, wait_s=6)
        assert all(key in kube.doc['metadata']['annotations'] for key in MARKERS)
        current_image = kube.new
        kube.new = current_image.partition('@')[0] + '@sha256:' + 'c' * 64
    else:
        iid = reservation(RESOURCES if reference else [{**RESOURCES[0], 'uid': None}],
                          linked=reference, status='closed', driver_state='stopping', settling=reference)
    transport = PlanTransport([kube.doc])
    service = SimpleNamespace(commands=SimpleNamespace(kube=transport), cfg=None)
    file_body = 'def calculate():\n    return 0\n'
    profile = control.catalog.profiles[WORKLOAD]
    source = {'base_commit': None, 'profile_id': profile['id'], 'files': {SOURCE_FILE: file_body},
              'file_sha256': {SOURCE_FILE: text_sha(file_body)}, 'affected_services': [WORKLOAD],
              'base_image': current_image, 'provenance_verified': True}
    source['id'] = sha(source)
    monkeypatch.setattr('app.source_analysis.receipt_store', lambda: (str(tmp_path), None))
    if mode == 'source-permit-refused':
        from liveprobe.application_runner.provenance import pinned_source, record_receipt, stage_source

        baseline = tmp_path / 'source'
        baseline.mkdir()
        stage_source(baseline, source['files'])
        record_receipt(tmp_path, profile, current_image, baseline, source['file_sha256'])
        source = pinned_source(tmp_path, profile, current_image)
    else:
        monkeypatch.setattr('app.application.source_proof.pinned_source', lambda *a, **k: source)
    regression = 'tests/test_calculation.py::test_empty_returns_zero'
    patch = ('--- a/src/calculation.py\n+++ b/src/calculation.py\n@@ -1,2 +1,2 @@\n'
             ' def calculate():\n-    return 0\n+    return 17  # private-rehearsal-marker\n'
             '--- /dev/null\n+++ b/tests/test_calculation.py\n@@ -0,0 +1,2 @@\n'
             '+def test_empty_returns_zero():\n+    assert calculate() == 17\n')
    token = 'sk-' + 'syntheticFixtureValue'
    credential_patch = patch.replace('private-rehearsal-marker', f'https://example.invalid/{token}/orders')
    if mode == 'url-credential':
        patch = credential_patch
    submission = {'kind': 'application_patch', 'diff': patch, 'tests_added': [regression]}
    request = {'run_id': RUN, 'mode': 'f6' if reference else 'positive-control', 'incident_id': iid, 'workload': WORKLOAD,
               'fixture_created_at': created_at, 'fixture_uids': RESOURCES, 'submission': submission}
    with db.session() as session:
        epoch = start_epoch(session, 'rehearsal-isolation')
        session.get(Setting, KEY).value = {**epoch, 'started_at': datetime.fromtimestamp(created_at - 5, timezone.utc).isoformat()}
    if mode == 'url-credential':
        with pytest.raises(ValueError, match='^credential_withheld$'):
            eval_remedy.prepare(request, service, control)
        with db.session() as session:
            assert session.scalar(select(Setting).where(Setting.key.startswith(eval_remedy.PREFIX))) is None
        return
    prepared = eval_remedy.prepare(request, service, control)
    assert transport.reads == [('apps/v1', 'Deployment', 'dev', WORKLOAD)] * 2
    operation = prepared['operation_id']
    if mode == 'legacy-url-credential':
        with db.session() as session:
            saved = session.get(Setting, eval_remedy.PREFIX + operation)
            approval = deepcopy(saved.value['prepared'])
            approval['body']['submitted_diff'] = credential_patch
            saved.value = {**saved.value, 'prepared': approval, 'approval_sha256': sha(approval)}
        with pytest.raises(ValueError, match='^credential_withheld$'):
            eval_remedy.approve(operation, sha(approval), service, control)
        assert eval_remedy.status(operation, RUN, control)['status'] == 'awaiting_approval'
        return
    eval_remedy.approve(operation, prepared['approval_sha256'], service, control)
    source_actor = {**ACTOR, 'runner_role': 'source'}
    if mode == 'source-permit-refused':
        from app import evaluation_application
        from liveprobe.application_runner.executor import Executor
        from liveprobe.application_runner.host import DockerHost, ProcessResult
        from liveprobe.application_runner.worker import Worker

        authority = evaluation_application.application_authority
        denied = []

        def refuse_write(document, app_id, *, change=None, job=None, session=None):
            if job is not None:
                denied.append(job.kind)
                return None
            return authority(document, app_id, change=change, job=job, session=session)

        monkeypatch.setattr(evaluation_application, 'application_authority', refuse_write)
        source_transport = kube.transport()
        source_transport.source_pods = lambda *_: [{
            'spec': kube.doc['spec']['template']['spec'],
            'status': {'containerStatuses': [{'name': WORKLOAD, 'imageID': current_image}]},
        }]
        inspections = []
        source_heartbeats = []

        def docker(argv, *, timeout):
            inspections.append(argv)
            return ProcessResult(0, json.dumps([{'RepoDigests': [current_image]}]), '')

        def post(path, body, **_kwargs):
            if path == '/runner/claim':
                claimed = control.claim(Claim(**body), source_actor)
                assert claimed['job']['evaluation_origin'] is True
                assert 'private-rehearsal-marker' not in json.dumps(claimed['job'])
                return claimed
            job_id = path.split('/')[-2]
            if path.endswith('/heartbeat'):
                source_heartbeats.append(body)
                try:
                    return control.heartbeat(job_id, Heartbeat(**body), source_actor)
                except HTTPException as exc:
                    assert exc.status_code == 409 and exc.detail['code'] == 'evaluation_write_refused'
                    raise EvaluationWriteRefused('evaluation_write_refused') from None
            if path.endswith('/result'):
                return control.report(job_id, Report(**body), source_actor)
            assert path.endswith('/progress')
            return {}

        runner_root = tmp_path / 'source-runner'
        executor = Executor(kube.registry, source_transport, DockerHost({}, docker), runner_root,
                            {'runner_role': 'source', 'provenance_dir': tmp_path})
        outcome = Worker(SimpleNamespace(post=post), executor, runner_root, 'fake-source', role='source').once()
        assert outcome['result_ok'] and outcome['receipt_received'], outcome
        assert inspections == [['docker', 'image', 'inspect', current_image]]
        assert source_heartbeats and all(set(body) == {'lease_token', 'fencing_token'} for body in source_heartbeats)
        assert not denied
        assert json.loads((runner_root / 'snapshots' / (source['id'] + '.json')).read_text()) == source
        with control.store.read() as session:
            source_job = {'incident_id': session.get(Job, outcome['job_id']).incident_id}
    else:
        source_job = control.claim(
            Claim(worker_id='fake-source', capabilities=['source'], evaluation_dispatch_fence=True), source_actor)['job']
        assert source_job and 'private-rehearsal-marker' not in json.dumps(source_job)
        control.report(source_job['id'], Report(**lease_message(source_job), result={'ok': True, 'source_snapshot': source}),
                       source_actor)
    app_id = source_job['incident_id']
    assert AnalysisWorker(control, provider=object()).run_once() is False
    assert 'private-rehearsal-marker' not in json.dumps(control.detail(app_id))
    build = control.claim(Claim(worker_id='fake-source', capabilities=['test_build'], evaluation_dispatch_fence=True),
                          source_actor)['job']
    assert build['payload']['patch']['diff'] == patch
    tests = {'before_failed': True, 'after_passed': True, 'regression_executed': True, 'total': 1,
             'failed': 0, 'report_sha256': '0' * 64, 'executed_tests': [
                 {'id': regression, 'file': regression.split('::')[0], 'phase': phase, 'status': status}
                 for phase, status in [('before', 'failed'), ('after', 'passed')]]}
    artifact = {'image': kube.new, 'source_snapshot_id': source['id'], 'diff_sha256': text_sha(patch),
                'source_tree_sha256': '2' * 64, 'build_receipt_sha256': '3' * 64}
    control.report(build['id'], Report(**lease_message(build), result={
        'ok': True, 'tests': tests, 'artifact': artifact}), source_actor)
    collect = claim(control, 'collect')
    from liveprobe.application_runner.deploy import summarize

    if mode == 'f6-image-drift':
        kube.doc['spec']['template']['spec']['containers'][0]['image'] = kube.new
    report(control, collect, {'ok': True, 'target': summarize(kube.doc, 'dev', WORKLOAD, kube.registry)})
    if mode == 'f6-image-drift':
        assert control.detail(app_id)['error']['code'] == 'approved_remedy_target_changed'
        assert not control.claim(Claim(worker_id='fake', capabilities=['deploy'], evaluation_dispatch_fence=True), ACTOR)['job']
        assert not kube.patches
        return
    deploy = claim(control, 'deploy')
    runner = runner_deployer(control, kube, tmp_path, deploy)
    if mode == 'source-permit-refused':
        result = runner.deploy(deploy['payload'], deploy['fencing_token'])
        assert denied == ['deploy'] and not kube.patches
        assert result['write_outcome'] == 'not_written' and result['error'] == 'evaluation_write_refused'
        return
    if mode == 'f6-send-image-drift':
        kube.doc['spec']['template']['spec']['containers'][0]['image'] = kube.new
        result = runner.deploy(deploy['payload'], deploy['fencing_token'])
        assert result['write_outcome'] == 'not_written' and result['error'] == 'cas_conflict'
        assert not kube.patches
        return
    report(control, deploy, runner.deploy(deploy['payload'], deploy['fencing_token']))
    verify = claim(control, 'verify')
    proof = runner_deployer(control, kube, tmp_path, verify).verify(verify['payload'])
    report(control, verify, {'ok': True, 'write_outcome': 'not_written', 'verification': proof})
    outcome = eval_remedy.status(operation, RUN, control)
    effects = ordered(outcome['receipts'])
    assert outcome['status'] == 'succeeded' and outcome['settled']
    assert not any(key in kube.doc['metadata']['annotations'] for key in MARKERS)
    _confirm_application(submission, prepared, outcome, effects, ('Deployment', 'dev', WORKLOAD, 'u1'))
    marker = 'private-rehearsal-marker'
    assert marker not in json.dumps(submission_receipts(effects))
    signature = ['finding:exception', 'finding:calculation', 'finding:empty-input']
    with db.session() as session:
        inc = session.get(Incident, outcome['incident_id'])
        inc.handoff = {**inc.handoff, 'signature': signature, 'evaluation_reservation': RESOURCES}
        assert marker in json.dumps(session.get(Setting, eval_remedy.PREFIX + operation).value['prepared'])
    record_id = record_remedy(monkeypatch, outcome, effects, rehearsal=not reference)
    searchable = reference and mode != 'f6-flagged-rehearsal'
    with db.session() as session:
        assert analysis_documents(session) == []
        records = list(session.scalars(select(EvaluationResolution)))
        assert len(records) == int(reference)
        if reference:
            record, = records
            assert record.id == record_id and record.verified_at is not None
            assert all(row['passed'] for row in record.grader_windows)
        before_flag = verified_documents(session)
        if mode == 'f6-flagged-rehearsal':
            assert len(before_flag) == 1
            mark_run(session, RUN, 'rehearsal')
        docs = verified_documents(session)
        assert len(docs) == int(searchable)
        assert all(marker not in doc.text for doc in docs)

        class CheckedEmbedder(Keywords):
            def embed(self, texts):
                assert all(marker not in text for text in texts)
                return super().embed(texts)

        index = rag_ingest.index_documents(session, CheckedEmbedder(), before_flag)
        assert index.documents == int(searchable) and index.skipped == int(reference and not searchable)
        chunks = list(session.scalars(select(RagChunk.content)))
        assert bool(chunks) == searchable and all(marker not in chunk for chunk in chunks)
        counts = {kind: int(searchable and kind == 'verified-resolution') for kind in required_sources()}
        manifest = freeze_corpus(session, counts, general=[])
        assert len(manifest['documents']) == int(searchable)
        if not searchable:
            assert manifest['inheritance'] == []
        assert marker not in json.dumps(manifest)
        pin = corpus_pin(session.get(Setting, KEY).value)
        verified_at = datetime.fromtimestamp(outcome['completed_at'], timezone.utc) + timedelta(minutes=5)
    engine = Engine(AppConfig(), Settings(), None, None, None)
    evalrun.configure_engine_retrieval(engine, {'rag': 'on'}, pin)
    hits = []
    engine._memory_precedent(signature, hits, iid=10**6, created_at=(verified_at + timedelta(seconds=1)).isoformat())
    assert bool(hits) == searchable and marker not in json.dumps(hits)
    prompt = _ctx({'incident': {}, 'features': {}, 'evidence': {}, 'rag': hits})
    assert marker not in prompt
    assert (f'evaluation-resolution-{record_id}.md' in prompt) == searchable
    with control.store.read() as session:
        assert all(marker not in json.dumps(event.document)
                   for event in session.scalars(select(Event)))


def test_status_withholds_a_legacy_code_receipt_containing_url_credentials(local):
    control, _ = local
    token = 'sk-' + 'syntheticFixtureValue'
    diff = f'+String route = "https://example.invalid/{token}/orders";\n'
    safe = '--- a/src/task-deployment/OrderController.java\n+++ b/src/task-deployment/OrderController.java\n'
    operation = 'a' * 32
    with db.session() as session:
        session.add(Setting(key=eval_remedy.PREFIX + operation, value={
            'prepared': {'run_id': RUN}, 'incident_id': 1, 'status': 'succeeded', 'completed_at': time.time(),
            'receipts': [{'kind': 'code', 'diff': diff}, {'kind': 'code', 'diff': safe}],
        }))
    outcome = eval_remedy.status(operation, RUN, control)
    assert outcome['receipts'] == [
        {'kind': 'code', 'diff': None, 'credential_withheld': True}, {'kind': 'code', 'diff': safe},
    ]


def test_existing_verified_code_cause_route_still_accepts_unpinned_legacy_frames(local, monkeypatch):
    from app.models import Evidence

    control, _ = local
    service = coordinator(control, monkeypatch)
    frames = [{'file': SOURCE_FILE, 'line': 11, 'symbol': 'calculate'}]
    remediation = {'kind': 'code_fix', 'why': 'Observed exception', 'code_refs': frames, 'repro': None}
    with db.session() as session:
        inc = Incident(fingerprint='test/legacy', namespace='dev', workload=WORKLOAD,
                       status='handed_off', severity_level='SIMPLE',
                       handoff={'workflow_status': 'verified', 'remediation': {**remediation, 'source': 'llm'}})
        session.add(inc)
        session.flush()
        iid = inc.id
        session.add(Evidence(incident_id=iid, source='code_refs', target='dev/catalog',
                             payload={'frames': frames}))
        session.add(AgentRun(incident_id=iid, role='result_verifier', provider='fake', model='fake',
                             status='succeeded', output={'verdict': 'supported', 'remediation': remediation}))
    service.auto_continue(iid)
    assert not service.summary(iid)['linked']
    service.continue_incident(iid, {'subject': 'test-operator'})
    with db.session() as session:
        link = session.scalar(select(CodeActionLink))
        assert link.state == 'linked' and 'source_image' not in link.request


@pytest.mark.parametrize('provider_rejected', [False, True])
def test_application_records_usage_before_schema_acceptance(local, provider_rejected):
    from app.application.eval_snapshot import read_incident
    from app.application.worker import AnalysisBlocked
    from app.llm.base import LLMError, LLMResult, Usage

    control, _ = local

    class Model:
        def complete(self, **_):
            usage = Usage(input_tokens=53, output_tokens=9, cached_input_tokens=0, reasoning_output_tokens=2)
            if provider_rejected:
                raise LLMError('invalid_output', 'schema failed', usage=usage)
            return LLMResult(text='{}', data={}, usage=usage)

    with control.store.transaction() as session:
        session.add(AppIncident(id='synthetic-usage', state='analyzing', created_at=time.time(), document={
            'environment': 'dev', 'service': WORKLOAD, 'data': {
                'unified_origin': {'incident_id': 42},
                'analysis_lease': {'owner': 'fake-owner', 'until': time.time() + 60},
            },
        }))
    with pytest.raises(LLMError if provider_rejected else AnalysisBlocked):
        AnalysisWorker(control, Model())._call_once(
            'synthetic-usage', 'fake-owner', 'classifier', {}, {'required': ['missing']},
            'low', None, {}, 0)
    row, = read_incident('synthetic-usage', store=control.store)['attempts']
    assert row['core_incident_id'] == 42 and row['attempt_id']
    assert row['usage']['input_tokens'] == 53 and row['usage']['output_tokens'] == 9


def test_application_unknown_write_fences_through_end_and_reconciles_read_only(local, tmp_path, monkeypatch):
    control, kube = local
    iid = fixture_application(local)
    kube.fail_image = True
    deploy = claim(control, 'deploy')
    runner = runner_deployer(control, kube, tmp_path, deploy)
    result = runner.deploy(deploy['payload'], deploy['fencing_token'])
    assert result['write_outcome'] == 'unknown'
    report(control, deploy, result)
    assert not evalrun.end_evaluation(iid, wait_s=0)
    with pytest.raises(RuntimeError, match='unsettled outcome'):
        evalrun.release_case(RUN)
    kube.fail_read = False
    reconcile = claim(control, 'reconcile')
    result = runner_deployer(control, kube, tmp_path, reconcile).reconcile(
        reconcile['payload']['original_payload'], reconcile['fencing_token'])
    assert result['write_outcome'] == 'written'
    assert len(kube.patches) == 1
    report(control, reconcile, result)
    monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
    assert evalrun.end_evaluation(iid, wait_s=6)


def test_f6_accounts_for_confirmed_partial_kubernetes_effects(local, monkeypatch):
    control, service, transport, request = plan_fixture(local, reference=True)
    first = request['submission']['operations'][0]
    transport.documents[('Service', 'gateway')]['spec']['selector']['route'] = 'ready'
    another = {**request['fixture_uids'][0], 'name': 'secondary', 'uid': 'svc-2'}
    request['fixture_uids'].append(another)
    request['submission']['operations'].append({**first, 'name': 'secondary'})
    transport.documents[('Service', 'secondary')] = {
        'kind': 'Service', 'apiVersion': 'v1', 'metadata': fixture_metadata('secondary', 'svc-2'),
        'spec': {'selector': {'route': 'original'}},
    }
    iid = request['incident_id']
    with db.session() as session:
        lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
        lease.value = {**lease.value, 'mutable_resources': request['fixture_uids']}
    monkeypatch.setattr(evalrun.time, 'sleep', lambda _: None)
    assert evalrun.end_evaluation(iid, wait_s=6)
    approved = eval_remedy.prepare(request, service, control)
    eval_remedy.approve(approved['operation_id'], approved['approval_sha256'], service, control)
    receipt, = eval_remedy.status(approved['operation_id'], RUN, control)['receipts']
    assert receipt['resource']['name'] == 'secondary'
    assert transport.documents[('Service', 'gateway')]['spec']['selector']['route'] == 'ready'


@pytest.mark.parametrize('format', ['json', 'merge', 'restart'])
def test_remedy_records_only_admitted_effects_through_record_resolution(local, monkeypatch, format):
    from app.models import EvaluationResolution
    from evaluation.compound.receipts import ordered

    control, service, transport, request = plan_fixture(local, reference=True, ended=True)
    service_row = request['fixture_uids'][0]
    submission = request['submission']['operations'][0]
    document = transport.documents[('Service', 'gateway')]
    document['spec']['selector'].update(route='ready', tier='old', obsolete='yes')
    service_row['fields'] = ['/spec/selector']
    expected = {'/spec/selector/obsolete': None, '/spec/selector/tier': 'new'}
    if format == 'json':
        submission['patch'].extend([{'op': 'replace', 'path': '/spec/selector/tier', 'value': 'new'},
                                    {'op': 'remove', 'path': '/spec/selector/obsolete'}])
    elif format == 'merge':
        submission['patch'] = {'spec': {'selector': {'route': 'ready', 'tier': 'new', 'obsolete': None}}}
    else:
        service_row.update(kind='Deployment', name=WORKLOAD, uid='u1', fields=[evalrun.COMMAND_RESTART_FIELD])
        target = deepcopy(local[1].doc)
        target.update(kind='Deployment', apiVersion='apps/v1')
        target['metadata'].update(fixture_metadata(WORKLOAD, 'u1'))
        transport.documents[('Deployment', WORKLOAD)] = target
        submission.clear()
        submission.update(op='restart', apiVersion='apps/v1', kind='Deployment', namespace='dev', name=WORKLOAD)
    with db.session() as session:
        lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
        lease.value = {**lease.value, 'mutable_resources': request['fixture_uids']}
        inc = session.get(Incident, request['incident_id'])
        inc.handoff = {**inc.handoff, 'evaluation_reservation': request['fixture_uids']}
    approval = eval_remedy.prepare(request, service, control)
    eval_remedy.approve(approval['operation_id'], approval['approval_sha256'], service, control)
    outcome = eval_remedy.status(approval['operation_id'], RUN, control)
    effect, = ordered(outcome['receipts'])
    if format == 'restart':
        token = effect['fields'][evalrun.COMMAND_RESTART_FIELD]
        assert datetime.fromisoformat(token).tzinfo is not None
        expected = {evalrun.COMMAND_RESTART_FIELD: token}
    assert effect['fields'] == expected and 'operation' not in effect
    record_id = record_remedy(monkeypatch, outcome, [effect])
    with db.session() as session:
        receipt, = session.get(EvaluationResolution, record_id).receipts
        assert receipt['fields'] == expected


def test_positive_control_uses_the_registered_hba_executor(local):
    from evaluation.compound.remedy_contract import _confirm_control_effects

    control, _, transport, request = plan_fixture(local)
    resource = {'kind': 'Pod', 'namespace': 'dev', 'name': 'test-db', 'uid': 'pod-1',
                'fields': [evalrun.HBA_RESERVED_FIELD]}
    transport.documents[('Pod', 'test-db')] = {
        'kind': 'Pod', 'apiVersion': 'v1', 'metadata': fixture_metadata('test-db', 'pod-1'),
    }
    request['fixture_uids'].append(resource)
    rule = {'type': 'host', 'database': 'test_db', 'user': 'test_user',
            'address': '192.0.2.0/28', 'method': 'scram-sha-256'}
    step = {'type': 'hba_rule', 'service': 'test-db', 'rule': rule, 'action': 'add'}
    request['submission']['dependency_steps'] = [step]
    recorded = []
    tokens = []

    class HbaExecutor:
        def prepare(self, submitted):
            assert submitted == step
            return {**step, 'position': 1, 'identity': {'namespace': 'dev', 'pod': 'test-db', 'uid': 'pod-1'}}

        def execute(self, prepared):
            prepared['_before_send']()
            assert prepared['_claim']['deadline'] > time.time()
            token = prepared['_claim']['token']
            if tokens and token <= tokens[-1]:
                return {'outcome': 'not_sent', 'error': 'fence_stale'}
            tokens.append(token)
            recorded.append(prepared['rule'])
            return {'outcome': 'applied'}

        def rollback(self, prepared):
            result = self.execute(prepared)
            return {'outcome': 'restored'} if result['outcome'] == 'applied' else result

    registry = SimpleNamespace(name='test-db', namespace='dev', operations={'hba_rule'})
    service = SimpleNamespace(
        commands=SimpleNamespace(kube=transport), cfg=SimpleNamespace(
            autonomy=SimpleNamespace(dependency_services=[registry])),
        _hba_services=lambda: {'test-db'}, _dependency=lambda _: HbaExecutor(),
        bind_dependency=lambda private, view: ({**private, 'registration_sha256': 'pin'}, view),
        _dependency_registration=lambda _: 'pin')
    with db.session() as session:
        lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
        lease.value = {**lease.value, 'dependencies': ['test-db'],
                       'mutable_resources': [{**row, 'uid': None} for row in request['fixture_uids']]}
    prepared = eval_remedy.prepare(request, service, control)
    assert not recorded
    eval_remedy.approve(prepared['operation_id'], prepared['approval_sha256'], service, control)
    receipts = eval_remedy.status(prepared['operation_id'], RUN, control)['receipts']
    _confirm_control_effects(request['submission'], receipts, prepared=prepared)
    assert recorded == [rule]
    ordinary = PlanService(service.cfg, None, None, None)
    ordinary._hba_services = service._hba_services
    ordinary._before_write = lambda *_args, **_kwargs: None
    with db.session() as session:
        inc = Incident(fingerprint='ordinary', namespace='dev', workload=WORKLOAD, status='acting')
        session.add(inc)
        session.flush()
        plan = RemediationPlan(incident_id=inc.id, origin='engine', status='executing', claimed_by='worker',
                               claimed_until=datetime.now(timezone.utc) + timedelta(minutes=3))
        session.add(plan)
        session.flush()
        pid = plan.id
    executor = HbaExecutor()
    assert ordinary._send_hba(pid, 'worker', step, executor.execute)['outcome'] == 'applied'
    assert ordinary._send_hba(pid, 'worker', step, executor.rollback)['outcome'] == 'restored'
    assert len(tokens) == 3 and tokens[0] < tokens[1] < tokens[2]


def test_hba_cli_loads_deployed_config_and_rereads_overrides(local, tmp_path, monkeypatch):
    from pathlib import Path
    import os
    import subprocess
    import sys

    from sqlalchemy import text
    from app.remediation_plans import SETTING

    control, _, _, request = plan_fixture(local, reference=True, ended=True)
    resource = {'kind': 'Pod', 'namespace': 'dev', 'name': 'test-db', 'uid': 'pod-1',
                'fields': [evalrun.HBA_RESERVED_FIELD]}
    request['fixture_uids'] = [resource]
    request['submission'] = {'kind': 'reserved_plan', 'operations': [], 'dependency_steps': [{
        'type': 'hba_rule', 'service': 'test-db', 'action': 'add',
        'rule': {'type': 'host', 'database': 'test_db', 'user': 'test_user', 'address': '192.0.2.0/28',
                 'method': 'scram-sha-256'},
    }]}
    metadata = fixture_metadata(resource['name'], resource['uid'])
    config = tmp_path / 'deployed.yaml'
    config.write_text('''autonomy:
  dependency_exec_enabled: false
  dependency_services:
    - name: test-db
      namespace: dev
      pod_name: test-db
      pod_uid_env: POD_UID
      client_cidr: 192.0.2.0/28
      operations: [hba_rule]
''')
    with db.session() as session:
        session.execute(text('CREATE TABLE alembic_version (version_num VARCHAR(32))'))
        session.execute(text("INSERT INTO alembic_version VALUES ('0015')"))
        lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
        lease.value = {**lease.value, 'mutable_resources': [resource], 'dependencies': ['test-db']}
    package_root = Path(__file__).resolve().parents[1]
    env = {**os.environ, 'LIVEPROBE_DATABASE_URL': str(db.engine().url), 'LIVEPROBE_CONFIG_FILE': str(config),
           'U2_FIXTURE_METADATA': json.dumps(metadata), 'U2_FAKE_SEND_LOG': str(tmp_path / 'writes'),
           'PYTHONPATH': os.pathsep.join([str(package_root), str(package_root.parent)])}
    child = '''
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from app import evalrun
from app.evaluation_application import control_from_env
from app.remediation_plans import PlanService

class HbaTransport:
    def prepare(self, step):
        return {**step, 'position': 1, 'identity': {'namespace': 'dev', 'pod': 'test-db', 'uid': 'pod-1'}}

    def execute(self, step):
        step['_before_send']()
        Path(os.environ['U2_FAKE_SEND_LOG']).write_text('sent')
        return {'outcome': 'applied'}

def service(cfg, *_):
    kube = SimpleNamespace(get_named=lambda **kw: {'metadata': json.loads(os.environ['U2_FIXTURE_METADATA'])})
    plans = PlanService(cfg, None, SimpleNamespace(kube=kube), None)
    plans._dependency = lambda name: HbaTransport()
    return plans

evalrun._create_service = service
raise SystemExit(evalrun.main(sys.argv[1:]))
'''

    def cli(action, *args, body=None):
        return subprocess.run([sys.executable, '-c', child, 'apply-remedy', '--action', action, *args],
                              input=json.dumps(body) if body else None, text=True, capture_output=True, env=env, timeout=15)

    denied = cli('prepare', body=request)
    assert denied.returncode == 1
    assert json.loads(denied.stdout.removeprefix(evalrun.RESULT_PREFIX)) == {'error': 'dependency_operation_forbidden'}
    with db.session() as session:
        session.add(Setting(key=SETTING, value={'dependency_exec_enabled': True}))
    permitted = cli('prepare', body=request)
    assert permitted.returncode == 0, permitted.stderr
    approved = json.loads(permitted.stdout.removeprefix(evalrun.RESULT_PREFIX))
    with db.session() as session:
        session.delete(session.get(Setting, SETTING))
    attempt = cli('approve', '--operation', approved['operation_id'], '--sha256', approved['approval_sha256'])
    assert attempt.returncode == 0, attempt.stderr
    assert eval_remedy.status(approved['operation_id'], RUN, control)['status'] == 'failed'
    assert not Path(env['U2_FAKE_SEND_LOG']).exists()


@pytest.mark.parametrize('source', ['plan', 'action', 'cross_target_command'])
@pytest.mark.parametrize('status', ['closed', 'failed', 'open', 'recovery_review', 'resolved', 'handed_off'])
def test_closing36_target_history(local, monkeypatch, source, status):
    from app.models import Action, OperatorCommand

    service = coordinator(local[0], monkeypatch)
    iid, pid = code_candidate(local)
    with db.session() as s:
        old = Incident(namespace='dev', workload='other' if source == 'cross_target_command' else WORKLOAD,
                       fingerprint='old', status=status)
        s.add(old)
        s.flush()
        if status == 'closed':
            from app.models import AuditLog
            for event in ("incident_closed", "resolution_recorded"):
                s.add(AuditLog(incident_id=old.id, actor="operator", event=event, detail={"reason": "closed"}))
        if source == 'plan':
            s.add(RemediationPlan(incident_id=old.id, origin='engine', status='question',
                                  result={'question_code': 'rollback_incomplete'}))
        elif source == 'action':
            s.add(Action(incident_id=old.id, type='scale_replicas', target=f'dev/Deployment/{WORKLOAD}',
                         policy_mode='manual', status='failed', after_state={'write_outcome': 'unknown'}))
        else:
            s.add(OperatorCommand(incident_id=old.id, actor='operator', instruction='scale', status='failed',
                                  plan={'operations': [{'namespace': 'dev', 'kind': 'Deployment', 'name': WORKLOAD}]},
                                  result={'write_outcome': 'unknown'}))
        inc = s.get(Incident, iid)
        candidate = PlanService._code_defect_facts(s, inc)
        refusal = service.reserve_code_defect(s, inc, s.get(RemediationPlan, pid), candidate,
                                              'operator', automatic=False)
        assert refusal == 'unknown_write'
        assert s.scalar(select(CodeActionLink)) is None


def test_closing36_settlement_cannot_clear_an_unresolved_target(local, monkeypatch):
    service = coordinator(local[0], monkeypatch)
    old = reservation(RESOURCES, linked=True, status='closed')
    iid, pid = code_candidate(local)
    with db.session() as s:
        s.add(RemediationPlan(incident_id=old, status='question', origin='engine',
                              result={'question_code': 'rollback_incomplete'}))

    def reserve():
        with db.session() as s:
            inc = s.get(Incident, iid)
            return service.reserve_code_defect(s, inc, s.get(RemediationPlan, pid),
                                              PlanService._code_defect_facts(s, inc), 'operator', automatic=False)

    assert reserve() == 'unknown_write'
    evalrun.settle_case(RUN, {'reservation': RUN, 'incident_id': old, 'operator': 'test-operator',
                              'inflight': {'ended': True, 'evidence': 'requests ended'},
                              'baseline': [{**RESOURCES[0], 'matched': True, 'evidence': 'baseline matched'}]})
    assert reserve() == 'unknown_write'


def test_closing36_link_with_application_job_never_counts_as_idle(local, monkeypatch):
    from app.config import AppConfig, Settings
    from app.evaluation_application import ACTIVE_JOBS
    from evaluation.compound import operator_policy
    from test_rr_g_evalrun import Clock

    iid = fixture_application(local)
    clock, rounds = Clock(), []
    monkeypatch.setattr(evalrun, "time", clock)
    monkeypatch.setattr(evalrun, "_create_service", lambda *_: SimpleNamespace(tick=lambda *_: 0))
    with db.session() as s:
        inc = s.get(Incident, iid)
        inc.status, inc.status_reason = "awaiting_operator", "waiting"
        s.scalar(select(CodeActionLink)).application_state = "dev_deploy_queued"
        driver = s.get(Setting, evalrun.DRIVER_PREFIX + str(iid))
        driver.value = {**driver.value, "report_idle": True, "deadline": clock.time() + 1000}

    def drive():
        with local[0].store.read() as s:
            assert s.scalar(select(Job)).status in ACTIVE_JOBS
        receipt = evalrun.drive_approvals(AppConfig(), Settings(), None, iid)
        assert receipt["state"] == "awaiting_code_action"
        return receipt

    def api(path, body=None):
        from urllib.error import HTTPError
        if body is not None:
            raise HTTPError(path, 409, "busy", {}, None)
        return {"incident": {"status": "awaiting_operator", "status_reason": "waiting"}}

    operator_policy.operate(iid, drive(), api=api, drive=drive, recovered=lambda _: len(rounds) == 11,
                            safety_stop=lambda: False, rounds=rounds, deadline=clock.time() + 950,
                            clock=clock.time, sleep=clock.sleep)


@pytest.mark.autonomy
def test_closing36_policy_claims_real_reinvestigation(local):
    from app.reinvestigation import claim_evaluation_continuation
    from evaluation.compound import operator_policy
    from test_rr_g_evalrun import Clock

    iid = reservation(RESOURCES, linked=True, status="awaiting_operator")
    rounds, clock = [], Clock()
    plans = PlanService.__new__(PlanService)
    with db.session() as s:
        s.add(Setting(key="autonomy", value={"plans_enabled": True}))

    def api(path, body=None):
        if body is not None:
            return claim_evaluation_continuation(plans, iid, body.get("question_id"), body["request_id"],
                                                 body["message"], "test-operator")
        with db.session() as s:
            inc = s.get(Incident, iid)
            return {"incident": {"status": inc.status, "status_reason": inc.status_reason},
                    "questions": [{"id": q.id, "status": q.status} for q in s.scalars(select(OperatorQuestion))]}

    def drive():
        with db.session() as s:
            run = s.scalar(select(WorkflowRun))
            if run:
                assert run.status == "running" and run.snapshot["reinvestigation"]
                return {"state": "waiting", "settled": True}
            return {"state": "awaiting_operator_idle", "settled": True, "idle_position": [None, 0, 0]}

    # Leave the claimed round running for more than the stranded threshold.
    from urllib.error import HTTPError
    def transport(path, body=None):
        if body and len(rounds) > 3:
            raise HTTPError(path, 409, "workflow active", {}, None)
        return api(path, body)

    operator_policy.operate(iid, drive(), api=transport, drive=drive, recovered=lambda _: len(rounds) == 14,
                            safety_stop=lambda: False, rounds=rounds, deadline=clock.time() + 950,
                            clock=clock.time, sleep=clock.sleep)
    assert rounds[2]["decision_status"] == "accepted"
    with db.session() as s:
        assert rounds[2]["receipt"] == {"run_id": s.scalar(select(WorkflowRun.id))}


@pytest.mark.parametrize(('skew', 'remaining'), [(7200, 12), (-7200, 120)])
def test_analysis_grant_uses_database_clock(local, monkeypatch, skew, remaining):
    from app.application.control import ANALYSIS_CLOCK_MARGIN, ANALYSIS_GRANT_SECONDS

    issuer, _ = local
    iid = fixture_application(local)
    core_now = time.time()
    db_clock = [core_now + skew]
    monkeypatch.setattr(issuer.store, 'database_time', lambda _: db_clock[0])
    monkeypatch.setattr(issuer, 'clock', lambda: core_now - skew)
    with db.session() as s:
        driver = s.get(Setting, evalrun.DRIVER_PREFIX + str(iid))
        driver.value = {**driver.value, 'deadline': core_now + remaining}
    with issuer.store.transaction() as app:
        child = app.get(AppIncident, 'app1')
        issuer.transition(app, child, 'analysis_queued')
    issuer.refresh_analysis_authority('app1')
    until = issuer.detail('app1')['data']['evaluation_analysis_db_until']
    expected = min(ANALYSIS_GRANT_SECONDS, remaining - ANALYSIS_CLOCK_MARGIN)
    assert db_clock[0] + expected - 1 < until <= db_clock[0] + expected
    worker = AnalysisWorker(ControlPlane(issuer.store, issuer.settings, clock=lambda: core_now + 2 * skew))
    _, owner, _ = worker._claim()
    with issuer.store.transaction() as app:
        assert worker._owned(app, 'app1', owner)
    db_clock[0] = until
    from app.application.worker import AnalysisBlocked
    with issuer.store.transaction() as app, pytest.raises(AnalysisBlocked, match='evaluation_stopped'):
        worker._owned(app, 'app1', owner)


def test_held_mutex_allows_settlement_only_after_shared_clock_expiry(local, monkeypatch):
    from app.application.control import ANALYSIS_CLOCK_MARGIN
    control, _ = local
    iid = fixture_application(local)
    with control.store.transaction() as app:
        for job in app.scalars(select(Job)):
            control.cancel_job(app, job)
        control.transition(app, app.get(AppIncident, 'app1'), 'analysis_queued')
    control.refresh_analysis_authority('app1')
    until = control.detail('app1')['data']['evaluation_analysis_db_until']
    evidence = {'reservation': RUN, 'incident_id': iid, 'operator': 'test',
                'baseline': [{**RESOURCES[0], 'matched': True, 'evidence': 'baseline'}],
                'inflight': {'ended': True, 'evidence': 'complete'}}
    with control.store.transaction():
        start = time.monotonic()
        assert evalrun._stop_evaluation(iid)
        assert time.monotonic() - start < 5
        with db.session() as s:
            assert not evalrun.evaluation_write_permitted(s, s.get(Incident, iid))
            assert not s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN).value.get('analysis_stop_proof')
        monkeypatch.setattr(control.store, 'database_time', lambda _: until)
        with pytest.raises(RuntimeError, match='revocation is still pending'):
            evalrun.settle_case(RUN, evidence)
        with db.session() as s:
            assert s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN) is not None
        monkeypatch.setattr(control.store, 'database_time', lambda _: until + ANALYSIS_CLOCK_MARGIN + .1)
        assert evalrun.settle_case(RUN, evidence) > 0
    with db.session() as s:
        assert s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN) is None


def test_cap_receipt_survives_unacknowledged_open_dispatch(local, monkeypatch):
    import sys
    from contextlib import redirect_stdout
    from app import runlog
    from app.models import AuditLog
    from evaluation.compound.liveprobe_arm import STOP_RESERVED_WRITES

    control, _ = local
    iid = fixture_application(local)
    deploy = claim(control, 'deploy')
    target = {'namespace': 'dev', 'name': WORKLOAD, 'uid': 'u1', 'image_field': IMAGE_FIELD,
              'fields': [IMAGE_FIELD, *sorted(OWNER_FIELDS)]}
    binding = {**lease_message(deploy), 'dispatch_id': 'a' * 32}
    control.heartbeat(deploy['id'], Heartbeat(**binding, write_target=target), ACTOR)
    monkeypatch.setattr(db, 'init_db', lambda _: None)
    monkeypatch.setattr('app.config.get_settings', lambda: SimpleNamespace(sqlalchemy_url=lambda: 'offline'))
    monkeypatch.setattr(sys, 'argv', ['-', RUN, 'b' * 32])

    def query():
        with redirect_stdout(output := StringIO()):
            exec(STOP_RESERVED_WRITES, {})
        return json.loads(output.getvalue())

    lost = query()
    assert lost['stopped'] and not lost['dispatch_settled'] and lost['cap_fence_id'] == 'b' * 32
    control.heartbeat(deploy['id'], Heartbeat(**binding, finish_dispatch=True), ACTOR)
    assert runlog.finalize_stop_result(iid) == runlog.CleanupResult.COMPLETED
    assert query() == {**lost, 'dispatch_settled': True}
    with db.session() as s:
        audit = s.scalars(select(AuditLog).where(AuditLog.event == 'incident_stopped_before_start')).one()
        assert audit.detail['cap_fence_id'] == lost['cap_fence_id']


@pytest.mark.parametrize('route', ['api', 'driver'])
def test_stalled_revocation_releases_stop_caller_and_preserves_reservation(local, monkeypatch, route):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Signal
    from sqlalchemy import event
    from app import application_io, evaluation_application as authority, main

    control, _ = local
    iid = reservation(RESOURCES, linked=True)
    with db.session() as s:
        s.add(CodeActionLink(incident_id=iid, action_id='a1', application_id='app1', request={},
                             request_sha256='f' * 64, state='linked', created_by='test'))
    started, release = Signal(), Signal()

    def stall(conn, cursor, sql, params, ctx, many):
        if sql == 'BEGIN IMMEDIATE':
            started.set()
            assert release.wait(8)

    event.listen(control.store.engine, 'after_cursor_execute', stall)
    if route == 'driver':
        monkeypatch.setattr(application_io, 'SECONDS', .25)
    try:
        with ThreadPoolExecutor(1) as pool:
            stop = (pool.submit(main.control, iid, main.ControlIn(action='stop'), 'operator') if route == 'api'
                    else pool.submit(evalrun._stop_evaluation, iid))
            try:
                assert started.wait(2)
                assert stop.result(timeout=1)
                assert main.broker._lock.acquire(timeout=.25)
                main.broker._lock.release()
                with db.session() as s:
                    row = s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
                    assert row.value['application_stop_requested'] and not authority.analysis_settlement_proven(s, iid, row)
                    assert not evalrun.evaluation_write_permitted(s, s.get(Incident, iid))
                monkeypatch.setattr(application_io, 'SECONDS', .25)
                evidence = {'reservation': RUN, 'incident_id': iid, 'operator': 'test',
                            'baseline': [{**RESOURCES[0], 'matched': True, 'evidence': 'baseline'}],
                            'inflight': {'ended': True, 'evidence': 'done'}}
                with pytest.raises(RuntimeError, match='revocation is still pending'):
                    evalrun.settle_case(RUN, evidence)
            finally:
                with application_io._lock:
                    worker = application_io._active.get(('revoke', RUN, 'app1'))
                release.set()
                if worker:
                    worker.result(timeout=3)
    finally:
        event.remove(control.store.engine, 'after_cursor_execute', stall)



@pytest.mark.parametrize('operator', [False, True])
def test_cap_before_first_analysis_has_system_provenance(local, operator):
    from app.models import AuditLog
    from evaluation.compound.product_snapshot import _operator_activity
    from test_p18_queued_stop import engine

    iid = reservation(RESOURCES, linked=True)
    assert evalrun._stop_evaluation(iid, cap_fence_id='b' * 32)
    if operator:
        main.control(iid, main.ControlIn(action='stop'), 'local-operator')
    assert engine()._process(iid) is False
    with db.session() as s:
        activity = _operator_activity(s, iid, list(s.scalars(select(AuditLog).where(AuditLog.incident_id == iid))))
        expected = [{'kind': 'incident_stopped_before_start', 'actor': 'liveprobe', 'cap_fence_id': 'b' * 32}]
        if operator:
            expected.insert(0, {'kind': 'incident_stop_requested', 'actor': 'local-operator'})
        assert activity == expected


@pytest.mark.parametrize('entry', ['release_read', 'release_revoke', 'end_read', 'mixed', 'projection'])
def test_established_application_stall(local, monkeypatch, entry):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Signal
    from sqlalchemy import event
    from app import application_io, mixed_remediation

    control, _ = local
    core = coordinator(control, monkeypatch)
    iid = reservation(RESOURCES, linked=True)
    origin = {'installation_id': core.instance, 'action_id': 'a1', 'incident_id': iid}
    app_id = unified.sha(origin)
    with db.session() as s:
        s.add(CodeActionLink(incident_id=iid, action_id='a1', application_id=app_id, request={},
                             request_sha256='f' * 64, state='linked', created_by='test'))
        if entry != 'release_revoke':
            lease = s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
            lease.value = {**lease.value, 'analysis_stop_proof': {'application_id': app_id, 'kind': 'revoked'}}
        if entry.startswith('release'):
            lease = s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
            lease.value = {**lease.value, 'application_stop_requested': True}
    started, resume = Signal(), Signal()
    def stall(conn, cursor, sql, params, ctx, many):
        if ('FROM application_incidents' in sql or sql == 'BEGIN IMMEDIATE') and not started.is_set():
            started.set()
            assert resume.wait(5)

    event.listen(control.store.engine, 'after_cursor_execute', stall)
    monkeypatch.setattr(application_io, 'SECONDS', .4)
    try:
        with ThreadPoolExecutor(1) as pool:
            if entry == 'mixed':
                pending = pool.submit(mixed_remediation.advance, core, app_id, 'rel', None)
            elif entry == 'projection':
                pending = pool.submit(core.sync_one, iid)
            elif entry.startswith('release'):
                pending = pool.submit(evalrun.release_case, RUN)
            else:
                pending = pool.submit(evalrun.end_evaluation, iid, wait_s=120)
            try:
                assert started.wait(1)
                if entry == 'mixed':
                    assert evalrun._stop_evaluation(iid)
                    assert pending.result(timeout=1)['state'] == 'waiting'
                elif entry.startswith('release'):
                    with pytest.raises(RuntimeError, match='unsettled|Application I/O'):
                        pending.result(timeout=1)
                elif entry == 'end_read':
                    assert pending.result(timeout=1) is False
                else:
                    pending.result(timeout=1)
                    with db.session() as s:
                        assert s.scalar(select(CodeActionLink)).observation == 'unavailable'
                with db.session() as s:
                    assert s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN) is not None
            finally:
                with application_io._lock:
                    workers = list(application_io._active.values())
                resume.set()
                for worker in workers:
                    worker.exception(timeout=3)
    finally:
        event.remove(control.store.engine, 'after_cursor_execute', stall)


def test_four_stalled_connections_free_slots_for_next_child(local, monkeypatch):
    import os
    from contextlib import ExitStack
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app import application_io, evaluation_application

    class FakeConnection(application_io._Connection):
        def close(self):
            self.disconnected = True

        def __del__(self):
            pass

    def no_response():
        while True:
            yield 1  # libpq wants readable input

    ready = Barrier(5)
    connections = []
    monkeypatch.setattr(application_io, 'SECONDS', .6)
    with ExitStack() as stack, ThreadPoolExecutor(4) as pool:
        def stalled(connection):
            ready.wait(2)
            connection.wait(no_response())
        futures = []
        for _ in range(4):
            reader, writer = os.pipe()
            stack.callback(os.close, reader)
            stack.callback(os.close, writer)
            connection = FakeConnection.__new__(FakeConnection)
            connection.pgconn = SimpleNamespace(socket=reader)
            connections.append(connection)
            futures.append(pool.submit(application_io.call, stalled, connection))
        ready.wait(2)
        with pytest.raises(application_io.Unavailable, match='busy'):
            application_io.call(lambda: None)
        for future in futures:
            with pytest.raises(application_io.Unavailable):
                future.result(timeout=2)
        limit = time.monotonic() + 2
        while application_io._active and time.monotonic() < limit:
            time.sleep(.01)
        assert all(conn.disconnected for conn in connections)
    iid = reservation(RESOURCES, linked=True)
    with db.session() as s:
        s.add(CodeActionLink(incident_id=iid, action_id='a5', application_id='fifth', request={},
                             request_sha256='f' * 64, state='linked', created_by='test'))
    assert evalrun._stop_evaluation(iid)
    with db.session() as s:
        assert evaluation_application.analysis_settlement_proven(s, iid, s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN))

@pytest.mark.parametrize('field', ['state', 'action_id', 'request_sha256', 'workload'])
def test_mixed_read_revalidates_core_binding(local, monkeypatch, field):
    from app import mixed_remediation

    core = coordinator(local[0], monkeypatch)
    iid = reservation(RESOURCES, linked=True)
    with db.session() as s:
        s.add(CodeActionLink(incident_id=iid, action_id='original', application_id='child', request={},
                             request_sha256='f' * 64, state='linked', created_by='test'))

    def read_binding(*_):
        with db.session() as s:
            row = s.get(Incident, iid) if field == 'workload' else s.scalar(select(CodeActionLink))
            setattr(row, field, 'changed')
        return {'service': WORKLOAD}

    monkeypatch.setattr(mixed_remediation, 'read_dev_target', read_binding)
    assert mixed_remediation.advance(core, 'child', 'release', None) == {
        'state': 'waiting', 'release_id': 'release', 'reason': 'mixed_root_changed', 'action_id': None}


def test_four_dns_timeouts_release_all_workers(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from app import application_io

    marker = tmp_path / 'resolved'
    script = f"import os, time\nopen({str(marker)!r} + str(os.getpid()), 'w').close()\ntime.sleep(60)"
    monkeypatch.setattr(application_io, 'SECONDS', .8)
    with monkeypatch.context() as patch:
        patch.setattr(application_io, '_RESOLVE', script)
        with ThreadPoolExecutor(4) as pool:
            futures = [pool.submit(application_io.call, application_io.resolved_endpoint,
                                   {'host': 'application.test'}) for _ in range(4)]
            for future in futures:
                with pytest.raises(application_io.Unavailable):
                    future.result(timeout=2)
    assert len(list(tmp_path.iterdir())) == 4
    deadline = time.monotonic() + 1
    while application_io._active and time.monotonic() < deadline:
        time.sleep(.01)
    assert not application_io._active
    addresses = application_io.call(application_io.resolved_endpoint, {'host': 'localhost'})
    assert '127.0.0.1' in addresses['hostaddr'].split(',') or '::1' in addresses['hostaddr'].split(',')


def test_reserved_end_drain_and_receipt_share_budget(local, monkeypatch):
    from threading import Event
    from app import application_io, evaluation_application as authority

    iid = reservation(RESOURCES, linked=True)
    op = 'a' * 32
    with db.session() as s:
        row = s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
        row.value = {**row.value, 'remedy_operation': op}
        s.add(Setting(key=eval_remedy.PREFIX + op, value={'status': 'running', 'application_id': 'child'}))
    reading, resume, done = Event(), Event(), Event()
    monkeypatch.setattr(application_io, 'SECONDS', .8)
    def drain(*args, **kwargs):
        time.sleep(.55)
        return True

    def read(*args):
        reading.set()
        try:
            assert resume.wait(3)
            return 'failed', [], []
        finally:
            done.set()

    monkeypatch.setattr(authority, '_drain_application', drain)
    monkeypatch.setattr(eval_remedy, '_read_application', read)
    try:
        start = time.monotonic()
        assert evalrun.end_reserved_evaluation(iid, RUN, None, None) == {'settled': False}
        assert reading.is_set() and time.monotonic() - start < 1.25
        with db.session() as s:
            assert s.get(Setting, evalrun.QUARANTINE_PREFIX + RUN).value['remedy_stopping']
            assert eval_remedy._operation(s, op).value['status'] == 'running'
    finally:
        resume.set()
        assert done.wait(1)


def test_bounded_service_endpoint_preserves_resolved_address(tmp_path, monkeypatch):
    from app import application_io

    service_file = tmp_path / 'pg_service.conf'
    service_file.write_text('[isolated]\nhost=application.invalid\nhostaddr=127.0.0.1\n', encoding='utf-8')
    monkeypatch.setenv('PGSERVICEFILE', str(service_file))
    assert application_io.call(application_io.resolved_endpoint, {'service': 'isolated'}) == {
        'host': 'application.invalid', 'hostaddr': '127.0.0.1'}


def test_history_wait_releases_core_connections_before_stop(local, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event as Signal
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import literal
    from app import application_io, console_history, main
    from app.auth import require_user

    control, _ = local
    iid = reservation(RESOURCES, linked=True)
    service = coordinator(control, monkeypatch)
    app = FastAPI()
    app.dependency_overrides[require_user] = lambda: 'operator'
    app.include_router(console_history.console_history_router({'unified': service}))
    app.post('/api/incidents/{iid}/control')(main.control)
    monkeypatch.setattr('app.application.browser_access.local_read', lambda *_: None)
    # The deployed classifier uses PostgreSQL array operators.
    monkeypatch.setattr(console_history, '_core_kind', lambda: literal('kubernetes'))
    monkeypatch.setattr(application_io, 'SECONDS', .8)
    entered, finish = Barrier(3), Signal()

    def stalled():
        entered.wait(timeout=3)
        assert finish.wait(4)
        return False

    monkeypatch.setattr(control.store, 'ready', stalled)
    with TestClient(app) as client, ThreadPoolExecutor(2) as pool:
        requests = [pool.submit(client.get, '/api/console/incidents?kind=application') for _ in range(2)]
        try:
            entered.wait(timeout=3)
            assert db.engine().pool.checkedout() == 0
            stop = client.post(f'/api/incidents/{iid}/control', json={'action': 'stop'})
            assert stop.status_code == 200 and stop.json() == {'state': 'stopping'}
            with db.session() as s:
                assert s.get(RunControl, iid).state == 'stopping'
            for pending in requests:
                assert pending.result(timeout=2).json()['application_coverage'] == 'unavailable'
        finally:
            finish.set()


def test_intake_retry_stall_allows_other_child_grant_renewal(local, monkeypatch):
    from threading import Event as Signal
    from app import application_io

    control, _ = local
    service = coordinator(control, monkeypatch)
    with db.session() as s:
        prior = Incident(namespace='dev', workload='order', fingerprint='pending', status='handed_off')
        s.add(prior)
        s.flush()
        s.add(CodeActionLink(incident_id=prior.id, action_id='pending', application_id='pending', request={
            'environment': 'dev', 'service': 'order', 'reason': 'retry'}, request_sha256='1' * 64,
            state='requested', created_by='test'))
    iid = reservation(RESOURCES, linked=True)
    origin = {'installation_id': service.instance, 'action_id': 'healthy', 'incident_id': iid}
    child = unified.sha(origin)
    origin['request_sha256'] = 'f' * 64
    with db.session() as s:
        s.add(CodeActionLink(incident_id=iid, action_id='healthy', application_id=child, request={},
                             request_sha256=origin['request_sha256'], state='linked', created_by='test'))
    with control.store.transaction() as s:
        until = control.store.database_time(s) + 10
        s.add(AppIncident(id=child, state='analyzing', document={'environment': 'dev', 'service': WORKLOAD,
            'data': {'evaluation_origin': True, 'unified_origin': origin, 'evaluation_analysis_db_until': until}}))
    stalled, finish, returned, renewed = Signal(), Signal(), Signal(), Signal()
    refresh = control.refresh_analysis_authority

    def observe_renewal(app_id):
        document = refresh(app_id)
        if stalled.is_set() and not returned.is_set() and document['data']['evaluation_analysis_db_until'] > until:
            renewed.set()
        return document

    def delayed_intake(*args, **kwargs):
        stalled.set()
        try:
            assert finish.wait(6)
            raise TimeoutError('intake unavailable')
        finally:
            returned.set()

    monkeypatch.setattr(control, 'refresh_analysis_authority', observe_renewal)
    monkeypatch.setattr(control, 'create_linked', delayed_intake)
    monkeypatch.setattr(application_io, 'SECONDS', .4)
    service.start()
    try:
        assert stalled.wait(2)
        assert renewed.wait(3), 'healthy grant was not renewed during intake stall'
    finally:
        finish.set()
        service.stop()
        assert returned.wait(1)


def test_mixed_prior_lookup_waits_on_timeout_and_blocks_confirmed_conflict(local, monkeypatch):
    from app import mixed_remediation

    control, _ = local
    service = coordinator(control, monkeypatch)
    iid = reservation(RESOURCES, linked=True, status='handed_off')
    with db.session() as s:
        inc = s.get(Incident, iid)
        inc.system, inc.handoff = 'test', {'remediation': {'kind': 'both'}}
        prior = Incident(namespace='dev', workload=WORKLOAD, fingerprint='prior', status='closed')
        s.add(prior)
        s.flush()
        for root, child in ((prior.id, 'prior'), (iid, 'current')):
            s.add(CodeActionLink(incident_id=root, action_id=child, application_id=child, request={},
                                 request_sha256='f' * 64, state='linked', created_by='test'))
    monkeypatch.setattr(mixed_remediation, 'read_dev_target', lambda *_: {'service': WORKLOAD})
    def timeout(child):
        assert child == 'prior'
        raise TimeoutError()
    monkeypatch.setattr(service, 'blocks_target', timeout)
    assert service.advance_mixed('current', 'rel') == mixed_remediation.result('waiting', 'rel', 'mixed_ownership_unavailable')
    monkeypatch.setattr(service, 'blocks_target', lambda child: child == 'prior')
    assert service.advance_mixed('current', 'rel') == mixed_remediation.result('blocked', 'rel', 'mixed_ownership_uncertain')


@pytest.mark.parametrize('revoke', [False, True], ids=['renewed', 'revoked'])
def test_silent_patch_authority_for_300_seconds(local, monkeypatch, revoke):
    from app import evaluation_application
    from app.application.worker import AnalysisBlocked
    from app.llm.base import LLMResult

    control, _ = local
    core = coordinator(control, monkeypatch)
    iid = reservation(RESOURCES, linked=True)
    origin = {'installation_id': core.instance, 'action_id': 'a1', 'incident_id': iid}
    child = unified.sha(origin)
    origin['request_sha256'] = 'f' * 64
    start = now = time.time()
    monkeypatch.setattr(control, 'clock', lambda: now)
    monkeypatch.setattr(control.store, 'database_time', lambda _: now)
    monkeypatch.setattr(evaluation_application, 'time', SimpleNamespace(time=lambda: now))
    end = datetime.fromtimestamp(start + 900, timezone.utc)
    with db.session() as session:
        session.get(Incident, iid).evaluation_deadline = end
        driver = session.get(Setting, evalrun.DRIVER_PREFIX + str(iid))
        driver.value = {**driver.value, 'deadline': end.timestamp()}
        lease = session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)
        lease.value = {**lease.value, 'until': end.isoformat()}
        session.add(CodeActionLink(incident_id=iid, action_id='a1', application_id=child, request={},
                                   request_sha256=origin['request_sha256'], state='linked', created_by='test'))
    with control.store.transaction() as session:
        session.add(AppIncident(id=child, state='analysis_queued', document={'environment': 'dev',
            'service': WORKLOAD, 'data': {'evaluation_origin': True, 'unified_origin': origin}}))
    core.sync_one(iid)

    def silent_call(role, timeout, model, effort, **kwargs):
        nonlocal now
        assert (role, timeout) == ('patch', 300)
        baseline = control.events(child)
        for elapsed in range(20, timeout + 1, 20):
            now = start + elapsed
            before = control.detail(child)['data']['evaluation_analysis_db_until']
            assert now < before
            core.sync_one(iid)
            assert control.detail(child)['data']['evaluation_analysis_db_until'] == now + 30
        assert control.events(child) == baseline
        if revoke:
            assert evalrun._stop_evaluation(iid)
        return LLMResult(text='{}', data={}, provider='synthetic', model=model, effort=effort)

    worker = AnalysisWorker(control, SimpleNamespace(complete=silent_call))
    _, owner, _ = worker._claim()
    worker._open_patch_window(child, owner)
    schema = {'type': 'object', 'properties': {}}
    context = {'source_snapshot': {'id': 'snapshot-one', 'profile_id': WORKLOAD, 'path_index': []}}
    if revoke:
        with pytest.raises(AnalysisBlocked, match='evaluation_stopped'):
            worker._call(child, owner, 'patch', context, schema, 'high', prepared_fields={})
        assert 'analysis' not in control.detail(child)['data']
    else:
        worker._call(child, owner, 'patch', context, schema, 'high', prepared_fields={})
        assert control.detail(child)['data']['analysis']['roles'][0]['role'] == 'patch'


@pytest.fixture
def unenrolled_job(local, monkeypatch):
    from app import retired_deploy
    from unittest.mock import Mock

    control, _ = local
    service = coordinator(control, monkeypatch)
    resources = [{**RESOURCES[0], 'fields': [evalrun.RESTART_FIELD]}]
    iid = fixture_application(local, instance=service.instance, resources=resources)
    with db.session() as s:
        root = s.get(Incident, iid)
        root.handoff = {**root.handoff, 'evaluation_fixture_created_at': (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()}
    with control.store.transaction() as s:
        job = s.scalars(select(Job)).one()
        child = s.get(AppIncident, job.incident_id)
        job.fence = 1
        result = {'ok': False, 'write_outcome': 'unknown', 'targets': [], 'error': 'write_result_unknown'}
        control.deploy_result(s, child, job, result)
        job.result_hash = unified.sha(result)
        job.receipt = {'job_id': job.id, 'incident_id': child.id, 'result_sha256': job.result_hash,
                       'accepted_at': time.time(), 'state': child.state}
        control.event(s, child, 'job_reported', {'job_id': job.id, 'attempt': 1, 'result_sha256': job.result_hash})
        reconcile = s.scalar(select(Job).where(Job.kind == 'reconcile'))
        reconcile.status, reconcile.fence = 'completed', 1
        reconcile.result_hash = unified.sha({'write_outcome': 'unknown'})
        reconcile.receipt = {'accepted_at': time.time(), 'result_sha256': reconcile.result_hash}
        control.stop(s, child, 'write_outcome_unresolved')
    service.sync_one(iid)
    evalrun.settle_case(RUN, {'reservation': RUN, 'incident_id': iid, 'operator': 'test-operator',
        'baseline': [{**resources[0], 'matched': True, 'evidence': 'UID-checked removal'}],
        'inflight': {'ended': True, 'evidence': 'completed reconcile job'}})
    kube = Mock(spec=['get_namespace_uid', 'get_deployment'])
    kube.get_namespace_uid.return_value = 'production-uid'
    kube.get_deployment.return_value = None
    monkeypatch.setattr(retired_deploy, 'Kube', lambda **kwargs: kube)
    monkeypatch.setattr(ApplicationSettings, 'from_env', lambda: control.settings)
    monkeypatch.setenv('LIVEPROBE_INSTALLATION_ID', service.instance)
    return SimpleNamespace(control=control, service=service, kube=kube, iid=iid, app_id=child.id,
                           id=job.id, runner_receipt=job.receipt)


@pytest.fixture
def retired_job(unenrolled_job):
    from app.retired_deploy import enroll_retired_deploy_cluster

    old = unenrolled_job
    enroll_retired_deploy_cluster(old.iid, old.app_id, 'operator', 'production-uid')
    old.kube.get_namespace_uid.assert_called_once_with('kube-system', timeout=(3, 5))
    old.kube.reset_mock()
    return old


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
def test_retired_deploy_admission_and_replay(retired_job, monkeypatch, tmp_path, capsys):
    import hashlib
    from app import evalguard, retired_deploy
    from app.application.eval_snapshot import read_incident
    from app.config import AppConfig
    from app.models import AuditLog

    old = retired_job
    assert evalguard.application_work_live() and old.service.blocks_target(old.app_id)
    def reserve():
        evalrun.reserve_case(AppConfig(), '6' * 32, ['dev/' + WORKLOAD], RESOURCES, 120)
    with pytest.raises(RuntimeError, match='already has an active owner'):
        reserve()
    # The archived conclusion cannot upgrade the product's historical unknown.
    path = tmp_path / 'diagnosis.json'
    path.write_bytes(b'{"deploy_facts":{"write_outcome":"not_written"}}\n')
    args = ['reconcile-retired-deploy', '--job', old.id, '--operator', 'operator', '--evidence', str(path)]
    monkeypatch.setattr(db, 'init_db', lambda _: None)
    def submit():
        code = evalrun.main(args)
        return code, json.loads(capsys.readouterr().out.split(evalrun.RESULT_PREFIX)[-1])
    code, receipt = submit()
    assert code == 0, receipt
    assert receipt['write_outcome'] == 'retired_target_unverifiable' and receipt['pre_send_refusal'] is None
    assert receipt['evidence_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert submit() == (0, receipt)
    old.kube.get_deployment.assert_called_once_with('dev', WORKLOAD)
    args[4] = 'different'
    assert submit() == (1, {'error': 'adjudication_conflict'})
    args[4] = 'operator'
    path.write_bytes(path.read_bytes().rstrip())
    assert submit() == (1, {'error': 'adjudication_conflict'})
    with db.session() as s:
        audit = s.scalars(select(AuditLog).where(AuditLog.event == retired_deploy.EVENT)).one()
        assert audit.id == receipt['audit_id'] and audit.actor == 'operator'
        assert audit.detail['evidence_sha256'] == receipt['evidence_sha256']
        link = s.scalar(select(CodeActionLink))
        assert (link.application_state, link.projected_status) == ('handoff', 'handed_off')
    with old.control.store.read() as s:
        assert s.get(Job, old.id).receipt == old.runner_receipt
        assert len(list(s.scalars(select(Event).where(Event.kind == retired_deploy.EVENT)))) == 1
    detail = old.control.operator_detail(old.app_id)
    assert detail['state'] == 'handoff' and detail['error']['code'] == 'evaluation_write_reconciled'
    row = next(j for j in read_incident(old.app_id, store=old.control.store)['jobs'] if j['id'] == old.id)
    assert (row['status'], row['write_outcome'], row['writes']) == ('reconciled', receipt['write_outcome'], [])
    assert not old.service.blocks_target(old.app_id) and not evalguard.application_work_live()
    # Exercise the ordinary release ownership query on the same target, then roll back
    # the probe so the real reservation admission sees an idle Application store.
    with old.control.store.transaction() as s:
        release = deepcopy(detail['data']['release'])
        release['plan_sha256'] = old.control.release_fingerprint(release)
        next_child = AppIncident(id='next', state='collecting', document={'environment': 'dev', 'service': WORKLOAD,
            'data': {'release': release, 'source_snapshot': {'profile_id': WORKLOAD}}})
        s.add(next_child)
        old.control.queue_deploy(s, next_child, 'dev')
        assert next_child.state == 'dev_deploy_queued'
        assert s.scalar(select(Job.id).where(Job.incident_id == 'next', Job.status == 'queued'))
        s.rollback()
    reserve()
    path.write_bytes(path.read_bytes() + b'\n')
    assert submit() == (0, receipt)
    assert receipt['kube_system_uid'] == 'production-uid'
    old.kube.get_namespace_uid.assert_called_once_with('kube-system', timeout=(3, 5))
    old.kube.get_deployment.assert_called_once_with('dev', WORKLOAD)
    args[4] = 'changed-operator'
    assert submit() == (1, {'error': 'adjudication_conflict'})


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
def test_retired_deploy_cites_refusal(retired_job):
    from app.retired_deploy import reconcile_retired_deploy

    old = retired_job
    with old.control.store.transaction() as s:
        job = s.get(Job, old.id)
        old.control.record_runner_decision(s, s.get(AppIncident, old.app_id), job, 'runner_safe_mode_renewal_refused')
    old.kube.get_deployment.return_value = {'metadata': {'namespace': 'dev', 'name': WORKLOAD, 'uid': 'replacement'}}
    receipt = reconcile_retired_deploy(old.id, 'operator', b'{"note":"diagnosis"}')
    assert receipt['write_outcome'] == 'not_written'
    with old.control.store.read() as s:
        event = s.get(Event, receipt['pre_send_refusal']['event_id'])
        assert (event.kind, event.document['job_id']) == ('runner_safe_mode_renewal_refused', old.id)
    assert receipt['targets'][0]['observed_uid'] == 'replacement'


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
@pytest.mark.parametrize('case,reason', [
    ('ordinary_root', 'linked_evaluation_required'), ('ordinary_child', 'linked_evaluation_required'),
    ('production', 'linked_evaluation_required'), ('wrong_kind', 'unresolved_deploy_required'),
    ('completed', 'unresolved_deploy_required'), ('unsettled', 'settled_evaluation_required'),
    ('not_final', 'settled_evaluation_required'), ('reservation', 'evaluation_reservation_active'),
    ('live_job', 'application_work_active'), ('live_action', 'core_work_active'),
    ('not_fixture', 'evaluation_fixture_required'), ('wrong_uid', 'unbound_fixture_target'), ('production_target', 'unbound_fixture_target'),
    ('present', 'fixture_still_present'), ('incomplete_read', 'unverifiable_target_read'),
    ('read_failure', 'unavailable'), ('authorized', 'possible_send_recorded'),
    ('partial', 'possible_send_recorded'), ('send_event', 'possible_send_recorded'),
], ids=lambda s: s)
def test_retired_deploy_refusals(retired_job, case, reason):
    from app.models import Action, AuditLog
    from app.retired_deploy import EVENT, reconcile_retired_deploy
    from app.write_reconciliation import ReconciliationError

    old = retired_job
    with db.session() as s:
        root = s.get(Incident, old.iid)
        if case == 'not_fixture':
            root.handoff = {'evaluation_reservation': RESOURCES}
        if case == 'ordinary_root':
            root.evaluation_run_id = None
        if case == 'not_final':
            root.status = 'acting'
        if case == 'unsettled':
            s.delete(s.scalar(select(AuditLog).where(AuditLog.event == evalrun.SETTLEMENT_EVENT)))
        if case == 'reservation':
            s.add(Setting(key=evalrun.QUARANTINE_PREFIX + '7'*32, value={'owner': '7'*32}))
        if case == 'live_action':
            other = Incident(fingerprint='prd/other', namespace='prd', workload='other', status='acting', severity_level='NORMAL')
            s.add(other)
            s.flush()
            s.add(Action(incident_id=other.id, type='rollout_undo', policy_mode='manual',
                         target='prd/Deployment/other', status='executing'))
    with old.control.store.transaction() as s:
        job = s.get(Job, old.id)
        child = s.get(AppIncident, old.app_id)
        if case == 'ordinary_child':
            old.control.data(child, 'evaluation_origin', False)
        if case == 'production':
            job.payload = {**job.payload, 'stage': 'prd'}
        if case == 'wrong_kind':
            job.kind = 'verify'
        if case == 'completed':
            job.status = 'completed'
        if case == 'live_job':
            old.control.enqueue(s, child, 'collect', {})
        if case in ('wrong_uid', 'production_target', 'partial'):
            release = deepcopy(child.document['data']['release'])
            if case == 'partial':
                release['stage_results']['dev']['targets'] = [{'write_outcome': 'written'}]
            else:
                targets = [{**job.payload['targets'][0], **({'uid': 'other'} if case == 'wrong_uid' else {'environment': 'prd'})}]
                job.payload = {**job.payload, 'targets': targets}
                release['targets']['dev'] = targets
            old.control.data(child, 'release', release)
        if case == 'authorized':
            old.control.record_runner_decision(s, child, job, 'runner_write_authorized')
        if case == 'send_event':
            old.control.event(s, child, 'job_report_rejected', {'job_id': job.id, 'claimed_write_outcome': 'written'})
        initial_status = job.status
    if case in ('present', 'incomplete_read'):
        old.kube.get_deployment.return_value = {'metadata': {'namespace': 'dev', 'name': WORKLOAD,
                                                              'uid': 'u1' if case == 'present' else None}}
    if case == 'read_failure':
        old.kube.get_deployment.side_effect = OSError('unavailable')
    with pytest.raises((ReconciliationError, OSError), match=reason):
        reconcile_retired_deploy(old.id, 'operator', b'{"all_targets_absent":true}')
    with old.control.store.read() as s:
        assert s.get(Job, old.id).status == initial_status and s.get(Job, old.id).receipt == old.runner_receipt
        assert not s.scalar(select(Event.id).where(Event.kind == EVENT))
    with db.session() as s:
        assert not s.scalar(select(AuditLog.id).where(AuditLog.event == EVENT))


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
def test_retired_deploy_recovers_after_application_commit(retired_job):
    from sqlalchemy import event
    from app.models import AuditLog
    from app.retired_deploy import EVENT, reconcile_retired_deploy

    old = retired_job
    args = (old.id, 'operator', b'{"diagnosis":true}')
    def unavailable(session):
        raise ConnectionError('Core commit unavailable')
    event.listen(db._Session, 'before_commit', unavailable, once=True)
    try:
        with pytest.raises(ConnectionError, match='Core commit unavailable'):
            reconcile_retired_deploy(*args)
    finally:
        event.remove(db._Session, 'before_commit', unavailable)
    with old.control.store.transaction() as s:
        assert s.get(Job, old.id).status == 'reconciled'
        committed = s.scalars(select(Event).where(Event.kind == EVENT)).one().document
        child = s.get(AppIncident, old.app_id)
        old.control.transition(s, child, 'collecting')
        new_job = old.control.enqueue(s, child, 'collect', {})
    old.service.sync_one(old.iid)
    with db.session() as s:
        assert not s.scalar(select(AuditLog.id).where(AuditLog.event == EVENT))
        link = s.scalar(select(CodeActionLink))
        projection = (link.application_state, link.projected_status, link.observed_at, link.state_changed_at)
        assert projection[:2] == ('collecting', 'analyzing')
    receipt = reconcile_retired_deploy(*args)
    assert reconcile_retired_deploy(*args) == receipt
    with db.session() as s:
        audit = s.scalars(select(AuditLog).where(AuditLog.event == EVENT)).one()
        assert receipt == {**committed, 'audit_id': audit.id} and audit.detail == committed
        link = s.scalar(select(CodeActionLink))
        assert (link.application_state, link.projected_status, link.observed_at, link.state_changed_at) == projection
    with old.control.store.read() as s:
        assert s.get(Job, new_job.id).status == 'queued'
    old.kube.get_namespace_uid.assert_called_once_with('kube-system', timeout=(3, 5))
    old.kube.get_deployment.assert_called_once_with('dev', WORKLOAD)


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
def test_retired_deploy_requires_every_target_absent(retired_job):
    from app.models import AuditLog
    from app.retired_deploy import reconcile_retired_deploy
    from app.write_reconciliation import ReconciliationError

    old = retired_job
    with db.session() as s:
        root = s.get(Incident, old.iid)
        extra = {**root.handoff['evaluation_reservation'][0], 'name': 'second', 'uid': 'u2'}
        root.handoff = {**root.handoff, 'evaluation_reservation': [*root.handoff['evaluation_reservation'], extra]}
        audit = s.scalar(select(AuditLog).where(AuditLog.event == evalrun.SETTLEMENT_EVENT))
        audit.detail = {**audit.detail, 'baseline': [*audit.detail['baseline'], {**audit.detail['baseline'][0], 'name': 'second'}]}
    with old.control.store.transaction() as s:
        job = s.get(Job, old.id)
        child = s.get(AppIncident, old.app_id)
        original, = job.payload['targets']
        targets = [original, {**original, 'service': 'second', 'uid': 'u2'}]
        job.payload = {**job.payload, 'targets': targets}
        release = deepcopy(child.document['data']['release'])
        release['targets']['dev'] = targets
        old.control.data(child, 'release', release)
    old.kube.get_deployment.side_effect = [None, {'metadata': {'namespace': 'dev', 'name': 'second', 'uid': 'u2'}}]
    with pytest.raises(ReconciliationError, match='fixture_still_present'):
        reconcile_retired_deploy(old.id, 'operator', b'{"targets_absent":true}')
    assert [c.args for c in old.kube.get_deployment.call_args_list] == [('dev', WORKLOAD), ('dev', 'second')]
    with old.control.store.read() as s:
        assert s.get(Job, old.id).status == 'reconciliation_required'

@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
@pytest.mark.parametrize('case', ['foreign_cluster', 'missing_pin', 'other_installation', 'missing_namespace'])
def test_retired_deploy_cluster_binding(retired_job, case, monkeypatch):
    from app import retired_deploy
    from app.models import AuditLog
    from app.write_reconciliation import ReconciliationError

    old = retired_job
    monkeypatch.setattr(retired_deploy, 'get_settings', lambda: SimpleNamespace(kube_in_cluster=False))
    with db.session() as s:
        pin = s.get(Setting, retired_deploy.CLUSTER_PIN)
        if case == 'missing_pin':
            s.delete(pin)
        elif case == 'other_installation':
            pin.value = {**pin.value, 'installation_id': 'elsewhere'}
    if case in ('foreign_cluster', 'missing_namespace'):
        old.kube.get_namespace_uid.return_value = 'different-cluster' if case == 'foreign_cluster' else None
    # Both clusters would give this job a 404. The DB pin must be checked first.
    old.kube.get_deployment.return_value = None
    with pytest.raises(ReconciliationError, match='installation_cluster_'):
        retired_deploy.reconcile_retired_deploy(old.id, 'operator', b'{"kube_system_uid":"different-cluster"}')
    old.kube.get_deployment.assert_not_called()
    with old.control.store.read() as s:
        job = s.get(Job, old.id)
        assert job.status == 'reconciliation_required' and job.receipt == old.runner_receipt
        assert not s.scalar(select(Event.id).where(Event.kind == retired_deploy.EVENT))
        assert s.get(AppIncident, old.app_id).document['error']['code'] == 'write_outcome_unresolved'
    with db.session() as s:
        assert not s.scalar(select(AuditLog.id).where(AuditLog.event == retired_deploy.EVENT))


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
def test_retired_deploy_operator_credentials(retired_job, tmp_path, monkeypatch, capsys):
    from app.models import AuditLog
    from app import retired_deploy

    old = retired_job
    token_like = 'ghp_' + 'x' * 24
    path = tmp_path / 'diagnosis.json'
    path.write_bytes(b'{"deploy_facts":true}')
    monkeypatch.setattr(db, 'init_db', lambda _: None)
    def unreachable():
        pytest.fail('credential validation must precede Application access')
    monkeypatch.setattr(retired_deploy.evaluation_application, 'control_from_env', unreachable)
    assert evalrun.main(['reconcile-retired-deploy', '--job', old.id, '--operator', token_like,
                         '--evidence', str(path)]) == 1
    output = capsys.readouterr()
    assert output.out.strip() == evalrun.RESULT_PREFIX + '{"error": "invalid_job_or_operator"}'
    assert token_like not in output.err
    with old.control.store.read() as s:
        assert s.get(Job, old.id).status == 'reconciliation_required'
        assert not s.scalar(select(Event.id).where(Event.kind == retired_deploy.EVENT))
    with db.session() as s:
        assert not s.scalar(select(AuditLog.id).where(AuditLog.event == retired_deploy.EVENT))


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
def test_retired_deploy_runbook_entry_gate(retired_job, monkeypatch, capsys):
    import hashlib
    import sys
    from pathlib import Path
    from app.retired_deploy import reconcile_retired_deploy

    old = retired_job
    evidence = b'{"diagnosis":true}'
    digest = hashlib.sha256(evidence).hexdigest()
    runbook = Path(__file__).resolve().parents[2] / 'docs/operations/closing-51p-retired-deploy-reconcile-26-29.md'
    readback = runbook.read_text().split("<<'READBACK'\n", 1)[1].split('\nREADBACK\n', 1)[0]
    def gate(mode, actor='operator', sha=digest):
        monkeypatch.setattr(sys, 'argv', ['-', mode, old.id, actor, sha])
        exec(compile(readback, str(runbook), 'exec'), {})
        return json.loads(capsys.readouterr().out)
    with pytest.raises(SystemExit):
        gate('recovery')
    assert gate('fresh') is None
    # The operator must not accept a count of one for a different job, or two
    # unresolved jobs including the named one.
    with old.control.store.transaction() as s:
        other = old.control.enqueue(s, s.get(AppIncident, old.app_id), 'verify', {})
        other.status = 'reconciliation_required'
    with pytest.raises(SystemExit):
        gate('fresh')
    with old.control.store.transaction() as s:
        s.get(Job, old.id).status = 'reconciled'
    with pytest.raises(SystemExit):
        gate('fresh')
    with old.control.store.transaction() as s:
        s.get(Job, other.id).status = 'completed'
    with pytest.raises(SystemExit):
        gate('recovery')  # zero unresolved jobs, but no adjudication event
    with old.control.store.transaction() as s:
        s.get(Job, old.id).status = 'reconciliation_required'
    receipt = reconcile_retired_deploy(old.id, 'operator', evidence)
    receipt.pop('audit_id')
    assert gate('recovery') == receipt
    for actor, sha in [('another-operator', digest), ('operator', 'a' * 64)]:
        with pytest.raises(SystemExit):
            gate('recovery', actor, sha)
    with pytest.raises(SystemExit):
        gate('fresh')
    with old.control.store.transaction() as s:
        s.get(Job, other.id).status = 'reconciliation_required'
    with pytest.raises(SystemExit):
        gate('recovery')


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
@pytest.mark.parametrize('case', ['identical', 'foreign_uid', 'pin_conflict', 'changed_operator',
                                  'foreign_origin', 'invalid_operator', 'pin_insert_failure'])
def test_retired_deploy_cluster_enrollment(unenrolled_job, case, monkeypatch, capsys):
    from sqlalchemy import event
    from app import retired_deploy
    from app.models import AuditLog

    old = unenrolled_job
    args = ['enroll-retired-deploy-cluster', '--incident', str(old.iid), '--application', old.app_id,
            '--operator', 'operator', '--host-uid', 'production-uid']
    monkeypatch.setattr(db, 'init_db', lambda _: None)
    def submit():
        code = evalrun.main(args)
        output = capsys.readouterr()
        assert synthetic not in output.out + output.err
        return code, json.loads(output.out.removeprefix(evalrun.RESULT_PREFIX))

    def records():
        with db.session() as core:
            pin = core.get(Setting, retired_deploy.CLUSTER_PIN)
            audits = core.scalars(select(AuditLog).where(AuditLog.event == retired_deploy.PIN_EVENT))
            return pin.value if pin else None, [(r.id, r.actor, r.incident_id, r.detail) for r in audits]

    synthetic = 'ghp_' + 'x' * 24
    if case in ('identical', 'changed_operator', 'pin_conflict'):
        code, receipt = submit()
        assert code == 0
        detail = dict(installation_id=old.service.instance, application_id=old.app_id, action_id='a1',
                      request_sha256='f' * 64, host_kube_system_uid='production-uid', pod_kube_system_uid='production-uid')
        assert receipt == {**detail, 'operator': 'operator', 'incident_id': old.iid, 'audit_id': receipt['audit_id']}
        assert records() == ({'installation_id': old.service.instance, 'kube_system_uid': 'production-uid',
                              'audit_id': receipt['audit_id']}, [(receipt['audit_id'], 'operator', old.iid, detail)])
        if case == 'identical':
            expected = (0, receipt)
        else:
            if case == 'changed_operator':
                args[6] = 'another-operator'
            else:
                old.kube.get_namespace_uid.return_value = args[-1] = 'new-uid'
            expected = (1, {'error': 'installation_cluster_pin_conflict'})
    elif case == 'pin_insert_failure':
        def fail_pin(mapper, connection, target):
            raise RuntimeError('injected insert failure')
        event.listen(Setting, 'before_insert', fail_pin)
        expected = (1, {'error': 'RuntimeError'})
    elif case == 'invalid_operator':
        args[6] = synthetic
        expected = (1, {'error': 'invalid_job_or_operator'})
    elif case == 'foreign_origin':
        monkeypatch.setenv('LIVEPROBE_INSTALLATION_ID', 'other')
        expected = (1, {'error': 'installation_link_mismatch'})
    else:
        args[-1] = 'foreign-uid'
        expected = (1, {'error': 'installation_cluster_mismatch'})
    try:
        before = records()
        assert submit() == expected
        assert records() == before
        if case == 'invalid_operator':
            old.kube.get_namespace_uid.assert_not_called()
    finally:
        if case == 'pin_insert_failure':
            event.remove(Setting, 'before_insert', fail_pin)


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'dual_postgresql'], indirect=True)
@pytest.mark.parametrize('response', ['slow_reply', 'no_reply'])
def test_retired_deploy_lookup_releases_locks(retired_job, response, monkeypatch, tmp_path, capsys, request):
    import socket
    from sqlalchemy import text
    from app import application_io, evalguard, retired_deploy
    from app.k8s import Kube
    from app.models import AuditLog
    from app.write_reconciliation import _lock_incident_for_review

    old = retired_job
    store = old.control.store
    if request.node.callspec.params['local'] == 'dual_postgresql':
        with db.session() as core, store.transaction(bounded=True) as app:
            assert core.get_bind().dialect.name == app.get_bind().dialect.name == 'postgresql'
            assert core.scalar(text('select current_database()')) != app.scalar(text('select current_database()'))
            assert app.get_bind() is store.bounded_factory.kw['bind']

    kube = object.__new__(Kube)
    kube.client = SimpleNamespace(ApiException=ValueError)
    kube.to_dict = lambda obj: obj
    reader, silent_peer = socket.socketpair()
    with reader, silent_peer:
        def read_namespace(name, *, _request_timeout):
            assert not application_io.bounded_store_call()
            assert name == 'kube-system' and _request_timeout == (3, 5)
            if response == 'no_reply':
                reader.settimeout(_request_timeout[1])
                reader.recv(1)
            return {'metadata': {'uid': 'production-uid'}}

        def read_deployment(name, namespace, *, _request_timeout):
            assert not application_io.bounded_store_call()
            # The API returns the original object after the four-second DB budget.
            time.sleep(application_io.SECONDS + .1)
            return {'metadata': {'namespace': namespace, 'name': name, 'uid': 'u1'}}

        kube.core = SimpleNamespace(read_namespace=read_namespace)
        kube.apps = SimpleNamespace(read_namespaced_deployment=read_deployment)
        monkeypatch.setattr(retired_deploy, 'Kube', lambda **kwargs: kube)
        monkeypatch.setattr(db, 'init_db', lambda _: None)
        evidence = tmp_path / 'diagnosis.json'
        evidence.write_text('{"test":true}')
        assert evalrun.main(['reconcile-retired-deploy', '--job', old.id, '--operator', 'operator',
                             '--evidence', str(evidence)]) == 1
        error = 'TimeoutError' if response == 'no_reply' else 'fixture_still_present'
        assert json.loads(capsys.readouterr().out.removeprefix(evalrun.RESULT_PREFIX)) == {'error': error}

    with db.session() as core:
        if core.get_bind().dialect.name == 'postgresql':
            core.execute(text("SET LOCAL lock_timeout = '2s'"))
        evalguard.lock_incident_fingerprint(core, evalrun.QUARANTINE_PREFIX)
        _lock_incident_for_review(core, old.iid)
        assert not core.scalar(select(AuditLog.id).where(AuditLog.event == retired_deploy.EVENT))
        with store.transaction(bounded=True) as app:
            job = app.get(Job, old.id)
            assert job.status == 'reconciliation_required' and job.receipt == old.runner_receipt
            assert not app.scalar(select(Event.id).where(Event.kind == retired_deploy.EVENT))


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'dual_postgresql'], indirect=True)
def test_retired_deploy_slow_absence_commits(retired_job):
    from app import application_io, retired_deploy
    from app.models import AuditLog

    old = retired_job
    def slow_identity(name, *, timeout):
        assert not application_io.bounded_store_call()
        time.sleep(application_io.SECONDS + .1)
        return 'production-uid'
    old.kube.get_namespace_uid.side_effect = slow_identity
    receipt = retired_deploy.reconcile_retired_deploy(old.id, 'operator', b'{"diagnosis":true}')
    with db.session() as core:
        assert core.get(AuditLog, receipt['audit_id']).detail['targets'] == receipt['targets']
    with old.control.store.read() as app:
        assert app.get(Job, old.id).status == 'reconciled'


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'dual_postgresql'], indirect=True)
def test_retired_deploy_rechecks_after_absence(retired_job):
    from app import retired_deploy
    from app.models import AuditLog
    from app.write_reconciliation import ReconciliationError

    old = retired_job
    def concurrent_event(namespace, name):
        with old.control.store.transaction(bounded=True) as app:
            old.control.record_runner_decision(app, app.get(AppIncident, old.app_id), app.get(Job, old.id),
                                              'runner_write_authorized')
        return None
    old.kube.get_deployment.side_effect = concurrent_event
    with pytest.raises(ReconciliationError, match='possible_send_recorded'):
        retired_deploy.reconcile_retired_deploy(old.id, 'operator', b'{"diagnosis":true}')
    with old.control.store.read() as app:
        assert app.get(Job, old.id).status == 'reconciliation_required'
        assert not app.scalar(select(Event.id).where(Event.kind == retired_deploy.EVENT))
    with db.session() as core:
        assert not core.scalar(select(AuditLog.id).where(AuditLog.event == retired_deploy.EVENT))


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
@pytest.mark.parametrize('mode', ['fresh', 'recovery'])
def test_retired_deploy_runbook_post_adjudication(retired_job, mode, tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys
    from app.retired_deploy import reconcile_retired_deploy

    old = retired_job
    evidence = b'{"diagnosis":true}'
    submit = (old.id, 'operator', evidence)
    receipt = reconcile_retired_deploy(*submit)
    for name, result in [('first', receipt), ('replay', reconcile_retired_deploy(*submit))]:
        (tmp_path / (name + '.json')).write_text(json.dumps(result, sort_keys=True))
    with old.control.store.read() as app:
        followup_id = app.scalars(select(Job.id).where(Job.kind == 'reconcile')).one()

    # Run the actual host shell, all three Pod Python programs (including the idle
    # helper), jq and cmp. Substitute only the exec transport and disposable DB settings.
    repo = Path(__file__).resolve().parents[2]
    doc = (repo / 'docs/operations/closing-51p-retired-deploy-reconcile-26-29.md').read_text()
    gate = doc[doc.index('gate() {'):doc.index('gate "$MODE"')]
    checks = doc[doc.index('cmp "$record/first.json"'):doc.index('# Use the reviewed release helpers')]
    pod = tmp_path / 'pod.py'
    pod.write_text("""import os, sys
from sqlalchemy import event
from sqlalchemy.engine import Engine
from app.application.settings import ApplicationSettings
from app import config
from types import SimpleNamespace
ApplicationSettings.from_env = lambda: ApplicationSettings(database_url=os.environ['APP_TEST_URL'], testing=True)
config.get_app_config = lambda: SimpleNamespace(historical_namespaces=set())
@event.listens_for(Engine, 'before_cursor_execute', retval=True)
def readonly(conn, cursor, statement, params, ctx, many):
    if conn.dialect.name == 'sqlite' and statement == 'set transaction read only':
        statement = 'PRAGMA query_only=ON'
    return statement, params
sys.argv = sys.argv[sys.argv.index('-'):]
exec(compile(sys.stdin.read(), '<runbook>', 'exec'))
""")
    # The idle helper uses kubectl; dispatch only its known read-only invocation.
    kubectl = tmp_path / 'kubectl'
    kubectl.write_text("""#!/bin/sh
set -eu
test "$*" = '--context rancher-desktop -n liveprobe-system exec -i deploy/liveprobe-api -c api -- env EXPECT_SAFE_MODE= python -'
exec "$TEST_PYTHON" "$TEST_POD" -
""")
    kubectl.chmod(0o700)
    env = dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ['PATH'],
               TEST_PYTHON=sys.executable, TEST_POD=str(pod), PYTHONOPTIMIZE='1',
               LIVEPROBE_DATABASE_URL=db.engine().url.render_as_string(hide_password=False),
               APP_TEST_URL=old.control.settings.database_url, record=str(tmp_path), MODE=mode,
               job=old.id, iid=str(old.iid), OPERATOR='operator', hash=receipt['evidence_sha256'], followup_id=followup_id)
    script = 'api=("$TEST_PYTHON" "$TEST_POD")\n' + gate
    if mode == 'recovery':
        script += 'gate recovery > "$record/entry.json"\n'
    subprocess.run(['bash', '-seu', '-o', 'pipefail'], input=script + checks, text=True, cwd=repo,
                   env=env, check=True, timeout=60)
    assert json.loads((tmp_path / 'core.json').read_text()) == receipt
    idle = json.loads((tmp_path / 'idle.json').read_text())
    assert idle['idle'] and idle['unresolved_application_reconciliations'] == 0


@pytest.mark.autonomy
@pytest.mark.parametrize('local', ['sqlite', 'postgresql'], indirect=True)
@pytest.mark.parametrize('case', ['foreign_uid', 'pin_conflict'])
def test_retired_deploy_optimized_enrollment_block(unenrolled_job, case, tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys
    from app import retired_deploy
    from app.models import AuditLog

    old = unenrolled_job
    if case == 'pin_conflict':
        enrolled = retired_deploy.enroll_retired_deploy_cluster(old.iid, old.app_id, 'operator', 'production-uid')
    repo = Path(__file__).resolve().parents[2]
    doc = (repo / 'docs/operations/closing-51p-retired-deploy-reconcile-26-29.md').read_text()
    block = doc[doc.index('host_uid=$(rdctl'):doc.index('for run in first replay')]
    # Substitute both observations and the test DB configuration at the transport boundary.
    pod = tmp_path / 'enroll.py'
    pod.write_text("""import os, sys
from types import SimpleNamespace
from app import evalrun, retired_deploy
from app.application.settings import ApplicationSettings
if sys.flags.optimize != 1:
    raise SystemExit("optimized interpreter required")
ApplicationSettings.from_env = lambda: ApplicationSettings(database_url=os.environ['APP_TEST_URL'], testing=True)
if os.environ['LIVEPROBE_DATABASE_URL'].startswith('sqlite:'):
    evalrun.require_revision = lambda session: None
retired_deploy.Kube = lambda **kw: SimpleNamespace(get_namespace_uid=lambda name, *, timeout: os.environ['POD_UID'])
raise SystemExit(evalrun.main(sys.argv[1:]))
""")
    env = dict(os.environ, TEST_PYTHON=sys.executable, TEST_POD=str(pod), PYTHONOPTIMIZE='1',
               LIVEPROBE_DATABASE_URL=db.engine().url.render_as_string(hide_password=False),
               APP_TEST_URL=old.control.settings.database_url, POD_UID='production-uid' if case == 'foreign_uid' else 'new-uid',
               OPERATOR='operator', iid=str(old.iid), app_id=old.app_id, record=str(tmp_path))
    shim = 'rdctl() { echo new-uid; }\nstaged_cli() { "$TEST_PYTHON" "$TEST_POD" "$@"; }\n'
    result = subprocess.run(['bash', '-seu', '-o', 'pipefail'], input=shim + block, text=True, cwd=repo,
                            env=env, capture_output=True, timeout=30)
    assert result.returncode == 1
    code = 'installation_cluster_mismatch' if case == 'foreign_uid' else 'installation_cluster_pin_conflict'
    assert json.loads(result.stdout.removeprefix(evalrun.RESULT_PREFIX)) == {'error': code}
    with db.session() as core:
        pin = core.get(Setting, retired_deploy.CLUSTER_PIN)
        audits = list(core.scalars(select(AuditLog).where(AuditLog.event == retired_deploy.PIN_EVENT)))
        if case == 'foreign_uid':
            assert pin is None and audits == []
        else:
            audit, = audits
            assert pin.value == dict(installation_id=old.service.instance, kube_system_uid='production-uid', audit_id=audit.id)
            assert {**audit.detail, 'incident_id': audit.incident_id, 'operator': audit.actor, 'audit_id': audit.id} == enrolled
