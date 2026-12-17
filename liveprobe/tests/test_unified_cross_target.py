"""A confirmed code defect in another workload: the code lane requests, guards and reconciles that workload."""
import copy
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from app import db, evalrun, unified
from app.application.main import create_app
from app.application.settings import ApplicationSettings
from app.application.storage import Incident as AppIncident, Job as AppJob
from app.models import Action, AgentRun, CodeActionLink, Evidence, Incident, RunControl, Setting
from app.unified import UnifiedService, active_link, guard_command_targets, reservation_covers_image
from conftest import TEST_DB_ADMIN
from isolated_sqlite import isolated_k8s_db

REFS = [{'file': 'src/service.py', 'line': 7, 'symbol': 'handle'}]
ACTOR = {'subject': 'operator-test', 'kind': 'human'}
IMAGE = 'registry.local/svc-b@sha256:' + 'b' * 64
IMAGE_FIELD = '/spec/template/spec/containers/0/image'
RUN = '9' * 32


@pytest.fixture
def service(request, tmp_path, monkeypatch):
    monkeypatch.setenv('LIVEPROBE_SAFE_MODE', 'false')
    database = nullcontext(request.getfixturevalue('db_url')) if TEST_DB_ADMIN else isolated_k8s_db(tmp_path)
    with database:
        application = create_app(ApplicationSettings(database_url='sqlite:///:memory:', testing=True))
        application.state.store.initialize()
        coordinator = UnifiedService(application, 'test-installation')
        catalog = coordinator.control.catalog
        for name in ('svc-a', 'svc-b', 'svc-c'):
            catalog.services[name] = 'synthetic'
            catalog.profiles[name] = {'id': name, 'service': name, 'system': 'synthetic', 'language': 'python',
                                      'test_root': 'tests', 'affected_services': [name],
                                      'image_repository': f'registry.local/{name}'}
        monkeypatch.setattr('app.unified._SERVICE', coordinator)
        yield coordinator


@pytest.fixture
def handoff(monkeypatch):
    """Agent A's analysis owns the pinning; record the profile and candidate the lane passes in."""
    calls = []

    def evidence(session, incident, candidate, profile, *, declared_frames=None):
        calls.append({'workload': incident.workload, 'target': candidate.get('target_workload'),
                      'profile': profile['service']})
        return 'synthetic caller configuration evidence', IMAGE, None
    monkeypatch.setattr('app.code_defect_handoff.handoff_evidence', evidence)
    monkeypatch.setattr('app.code_defect_handoff.verifier_refusal', lambda *args: None)
    return calls


def add_incident(s, workload, *, kind='code_fix', status='handed_off', evaluation=False):
    remediation = {'kind': kind, 'why': 'verified code error', 'code_refs': copy.deepcopy(REFS), 'repro': None}
    inc = Incident(fingerprint=f'test/{workload}/{uuid4().hex}', namespace='dev', workload=workload, status=status,
                   severity_level='NORMAL', title='synthetic failure',
                   handoff={'workflow_status': 'verified', 'remediation': {**remediation, 'source': 'llm'}},
                   **({'evaluation_run_id': RUN, 'evaluation_deadline': datetime.now(timezone.utc) + timedelta(minutes=5)}
                      if evaluation else {}))
    s.add(inc)
    s.flush()
    s.add(Evidence(incident_id=inc.id, source='code_refs', payload={'frames': copy.deepcopy(REFS)}))
    s.add(AgentRun(incident_id=inc.id, role='group_verifier', provider='fake', model='synthetic',
                   status='succeeded', output={'verdict': 'supported', 'remediation': remediation}))
    s.flush()
    return inc


def candidate(target='svc-b'):
    return {'candidate': 'retry without backoff', 'evidence_refs': ['E12_source'], 'target_workload': target}


def reserve(service, iid, facts):
    with db.session() as s:
        inc = s.get(Incident, iid)
        return service.reserve_code_defect(s, inc, None, facts, 'liveprobe', automatic=True)


def link_of(iid):
    with db.session() as s:
        link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
        return None if link is None else copy.deepcopy(link.request)


def test_reservation_scope_requires_the_workload_and_its_image_field():
    lease = {'workloads': ['dev/svc-a', 'dev/svc-b'], 'mutable_resources': [
        {'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-b', 'uid': 'u2', 'fields': [IMAGE_FIELD]}]}
    assert reservation_covers_image(lease, 'dev', 'svc-b')
    assert reservation_covers_image({**lease, 'mutable_resources': [
        {'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-b', 'fields': ['spec.template.spec.containers.1.image']}]},
        'dev', 'svc-b')
    assert reservation_covers_image({**lease, 'mutable_resources': [
        {'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-b', 'fields': ['/spec/template']}]}, 'dev', 'svc-b')
    assert not reservation_covers_image({**lease, 'workloads': ['dev/svc-a']}, 'dev', 'svc-b')
    assert not reservation_covers_image({**lease, 'mutable_resources': [
        {'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-b', 'fields': ['/spec/replicas']}]}, 'dev', 'svc-b')
    assert not reservation_covers_image({**lease, 'mutable_resources': [
        {'kind': 'ConfigMap', 'namespace': 'dev', 'name': 'svc-b', 'fields': [IMAGE_FIELD]}]}, 'dev', 'svc-b')
    assert not reservation_covers_image(None, 'dev', 'svc-b')


def test_reserve_requests_target_service_profile_and_image_and_dispatches_it(service, handoff, monkeypatch):
    locks = []
    original = unified.target_lock

    def recording(session, namespace, workload, *, wait=True):
        locks.append((namespace, workload, wait))
        return original(session, namespace, workload, wait=wait)
    monkeypatch.setattr(unified, 'target_lock', recording)
    with db.session() as s:
        iid = add_incident(s, 'svc-b').id
    assert reserve(service, iid, candidate('svc-a')) is None
    # Sorted (namespace, workload): the other workload is only tried, the incident's own waits as before.
    assert locks[:2] == [('dev', 'svc-a', False), ('dev', 'svc-b', True)]
    assert handoff == [{'workload': 'svc-b', 'target': 'svc-a', 'profile': 'svc-a'}]
    request = link_of(iid)
    assert (request['environment'], request['service'], request['source_image']) == ('dev', 'svc-a', IMAGE)

    service._dispatch(iid)
    with db.session() as s:
        link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
        app_id = link.application_id
        assert link.state == 'linked'
        # The link owns both workloads; an unrelated one stays free.
        assert active_link(s, 'dev', 'svc-a') and active_link(s, 'dev', 'svc-b') and not active_link(s, 'dev', 'svc-c')
    with service.control.store.read() as s:
        document = s.get(AppIncident, app_id).document
        assert (document['environment'], document['service']) == ('dev', 'svc-a')
        assert document['data']['expected_source_image'] == IMAGE
    assert service.summary(iid)['target_service'] == 'svc-a'


def test_same_workload_reservation_is_unchanged(service, handoff, monkeypatch):
    locks = []
    original = unified.target_lock
    monkeypatch.setattr(unified, 'target_lock', lambda session, namespace, workload, *, wait=True: (
        locks.append((namespace, workload, wait)), original(session, namespace, workload, wait=wait))[1])
    with db.session() as s:
        iid = add_incident(s, 'svc-a').id
    assert reserve(service, iid, {**candidate(), 'target_workload': None}) is None
    assert {workload for _, workload, _ in locks} == {'svc-a'}
    assert handoff[0]['profile'] == 'svc-a' and link_of(iid)['service'] == 'svc-a'
    assert 'target_service' not in service.summary(iid)


@pytest.mark.parametrize('case,code', [
    ('mixed', 'code_target_mixed_unsupported'),
    ('unregistered', 'service_unregistered'),
    ('cluster_work', 'cluster_work_active'),
    ('unknown_write', 'unknown_write'),
    ('active_link', 'code_action_owns_target'),
    ('quarantined', 'evaluation_quarantined'),
    ('busy', 'code_action_target_busy'),
])
def test_reserve_applies_every_guard_to_the_target(service, handoff, monkeypatch, case, code):
    target = 'svc-z' if case == 'unregistered' else 'svc-b'
    with db.session() as s:
        inc = add_incident(s, 'svc-a', kind='both' if case == 'mixed' else 'code_fix')
        iid = inc.id
        if case in ('cluster_work', 'unknown_write', 'active_link'):
            other = add_incident(s, 'svc-b')
            if case == 'cluster_work':
                s.add(Action(incident_id=other.id, type='rollout_restart', target='dev/Deployment/svc-b',
                             policy_mode='manual', status='proposed'))
            elif case == 'unknown_write':
                s.add(Action(incident_id=other.id, type='rollout_restart', target='dev/Deployment/svc-b',
                             policy_mode='auto', status='failed', executed=True,
                             after_state={'reconciliation': {'status': 'required', 'write_outcome': 'unknown'}}))
            other_id = other.id
        if case == 'quarantined':
            for key, details in evalrun._quarantine_targets([('dev', 'svc-b')], []):
                s.add(Setting(key=key, value={**details, 'evaluation_run_id': RUN}))
    if case == 'active_link':
        assert reserve(service, other_id, {**candidate(), 'target_workload': None}) is None
    if case == 'busy':
        monkeypatch.setattr(unified, 'try_target_lock', lambda session, namespace, workload: workload != 'svc-b')
    calls = len(handoff)
    assert reserve(service, iid, candidate(target)) == code
    assert link_of(iid) is None and len(handoff) == calls


@pytest.mark.skipif(not TEST_DB_ADMIN, reason='advisory target locks need PostgreSQL')
def test_reserve_never_waits_on_a_held_target_lock(service, handoff):
    with db.session() as s:
        iid = add_incident(s, 'svc-a').id
    holder = db._Session()
    try:
        unified.target_lock(holder, 'dev', 'svc-b')
        with db.session() as s:
            # A regression that waits on the held lock fails here instead of hanging.
            s.execute(text("SET LOCAL lock_timeout = '5s'"))
            assert service.reserve_code_defect(s, s.get(Incident, iid), None, candidate(), 'liveprobe',
                                               automatic=True) == 'code_action_target_busy'
    finally:
        holder.rollback()
        holder.close()
    assert reserve(service, iid, candidate()) is None


def lease(workloads, resources, iid):
    return {'owner': RUN, 'incidents': [iid], 'workloads': workloads, 'mutable_resources': resources,
            'dependencies': [], 'until': (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()}


def seed_evaluation(workloads, resources):
    with db.session() as s:
        inc = add_incident(s, 'svc-a', status='acting', evaluation=True)
        s.add(RunControl(incident_id=inc.id, state='running'))
        s.add(Setting(key=evalrun.DRIVER_PREFIX + str(inc.id), value={'reservation': RUN, 'deadline': time.time() + 300}))
        s.add(Setting(key=evalrun.QUARANTINE_PREFIX + RUN, value=lease(workloads, resources, inc.id)))
        return inc.id


def test_evaluation_reserve_refuses_a_target_outside_the_reservation(service, handoff):
    resource = {'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-b', 'uid': 'u2', 'fields': ['/spec/replicas']}
    iid = seed_evaluation(['dev/svc-a', 'dev/svc-b'], [resource])
    assert reserve(service, iid, candidate()) == 'code_target_outside_reservation'
    assert link_of(iid) is None and not handoff


def test_evaluation_reserve_accepts_a_reserved_target_and_authority_binds_to_the_link(service, handoff, monkeypatch):
    from app.evaluation_application import application_authority

    resources = [{'kind': 'Deployment', 'namespace': 'dev', 'name': name, 'uid': 'u-' + name, 'fields': [IMAGE_FIELD]}
                 for name in ('svc-a', 'svc-b')]
    iid = seed_evaluation(['dev/svc-a', 'dev/svc-b'], resources)
    assert reserve(service, iid, candidate()) is None
    assert link_of(iid)['service'] == 'svc-b'
    monkeypatch.setattr('app.config.get_app_config', lambda: SimpleNamespace(
        is_active_environment=lambda ns: ns == 'dev', historical_namespaces=set()))
    with db.session() as s:
        link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
        origin = {'installation_id': service.instance, 'incident_id': iid, 'action_id': link.action_id,
                  'request_sha256': link.request_sha256}
        document = {'environment': 'dev', 'service': 'svc-b',
                    'data': {'evaluation_origin': True, 'unified_origin': origin}}
        authority = application_authority(document, link.application_id, session=s)
        assert authority and authority['owner'] == RUN
        # The incident's own workload is not what this link deploys.
        assert application_authority({**document, 'service': 'svc-a'}, link.application_id, session=s) is None


def test_continue_incident_automatic_requests_the_target(service, handoff, monkeypatch):
    from app.remediation_plans import PlanService

    monkeypatch.setattr(PlanService, '_code_defect_facts', staticmethod(lambda session, inc: candidate()))
    with db.session() as s:
        iid = add_incident(s, 'svc-a').id
    summary = service.continue_incident(iid, ACTOR, automatic=True)
    assert summary['linked'] and summary['target_service'] == 'svc-b'
    assert handoff == [{'workload': 'svc-a', 'target': 'svc-b', 'profile': 'svc-b'}]
    assert link_of(iid)['service'] == 'svc-b'
    with service.control.store.read() as s:
        assert s.get(AppIncident, summary['application_id']).document['service'] == 'svc-b'


@pytest.mark.parametrize('case,code', [('active_link', 'code_action_owns_target'),
                                       ('mixed', 'code_target_mixed_unsupported'),
                                       ('busy', 'code_action_target_busy')])
def test_continue_incident_refuses_an_owned_or_busy_target(service, handoff, monkeypatch, case, code):
    from app.remediation_plans import PlanService

    monkeypatch.setattr(PlanService, '_code_defect_facts', staticmethod(lambda session, inc: candidate()))
    with db.session() as s:
        iid = add_incident(s, 'svc-a', kind='both' if case == 'mixed' else 'code_fix').id
        other = add_incident(s, 'svc-b').id
    if case == 'active_link':
        assert reserve(service, other, {**candidate(), 'target_workload': None}) is None
    if case == 'busy':
        original = unified.target_lock

        def busy(session, namespace, workload, *, wait=True):
            if workload == 'svc-b' and not wait:
                unified.reject('code_action_target_busy')
            return original(session, namespace, workload, wait=wait)
        monkeypatch.setattr(unified, 'target_lock', busy)
    with pytest.raises(HTTPException) as exc:
        service.continue_incident(iid, ACTOR, automatic=True)
    assert exc.value.detail['code'] == code
    assert link_of(iid) is None


def test_command_targets_include_a_link_request_service(service, handoff, monkeypatch):
    from app.commands import CommandError

    with db.session() as s:
        iid = add_incident(s, 'svc-a').id
        bystander = add_incident(s, 'svc-c').id
    assert reserve(service, iid, candidate()) is None
    direct = SimpleNamespace(incident_id=bystander, rollback=None, plan={'operations': [
        {'namespace': 'dev', 'kind': 'Deployment', 'name': 'svc-b', 'op': 'restart'}]})
    indirect = SimpleNamespace(incident_id=bystander, rollback=None, plan={'operations': [
        {'namespace': 'dev', 'kind': 'ConfigMap', 'name': 'shared-config', 'op': 'patch'}]})
    free = SimpleNamespace(incident_id=bystander, rollback=None, plan={'operations': [
        {'namespace': 'dev', 'kind': 'Deployment', 'name': 'svc-c', 'op': 'restart'}]})
    with db.session() as s:
        for command in (direct, indirect):
            with pytest.raises(CommandError, match='code_action_owns_target'):
                guard_command_targets(s, command)
        guard_command_targets(s, free)
    # An indirect change checks every linked workload, the request's service included.
    checked = []
    monkeypatch.setattr(unified, 'active_link', lambda session, namespace, workload, **kwargs: (
        checked.append((namespace, workload)), False)[1])
    with db.session() as s:
        guard_command_targets(s, indirect)
    assert {('dev', 'svc-a'), ('dev', 'svc-b'), ('dev', 'svc-c')} <= set(checked)


def test_retired_deploy_origin_accepts_the_link_bound_target(service, handoff):
    from app import retired_deploy
    from app.write_reconciliation import ReconciliationError

    resources = [{'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-b', 'uid': 'u2', 'fields': [IMAGE_FIELD]}]
    iid = seed_evaluation(['dev/svc-a', 'dev/svc-b'], resources)
    assert reserve(service, iid, candidate()) is None
    with db.session() as s:
        link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
        link.state = 'linked'
        s.get(Incident, iid).status = 'failed'
        origin = {'installation_id': service.instance, 'incident_id': iid, 'action_id': link.action_id,
                  'request_sha256': link.request_sha256}
        app_id = link.application_id
    job = SimpleNamespace(incident_id=app_id, payload={'stage': 'dev', 'authorization_kind': 'auto_dev'})

    def child(service_name):
        return SimpleNamespace(id=app_id, document={'environment': 'dev', 'service': service_name, 'data': {
            'evaluation_origin': True, 'unified_origin': origin}})
    # The link-bound target passes the origin binding and stops at settlement; the incident's workload does not.
    with db.session() as s, pytest.raises(ReconciliationError, match='settled_evaluation_required'):
        retired_deploy._settled_origin(s, child('svc-b'), job)
    with db.session() as s, pytest.raises(ReconciliationError, match='linked_evaluation_required'):
        retired_deploy._settled_origin(s, child('svc-a'), job)


def test_reservation_covers_image_with_a_realistic_lease_shape():
    """The live lease shape: the caller Deployment carries the image field, the three application markers and a UID;
    the alerted workload carries tuning fields only (review round 2)."""
    from app.unified import reservation_covers_image

    tuning = ["/spec/replicas", "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt",
              "/spec/template/metadata/annotations/liveprobe.io~1restarted-at",
              "/spec/template/spec/containers/0/resources/limits/memory",
              "/spec/template/spec/containers/0/resources/limits/cpu",
              "/spec/template/spec/containers/0/resources/requests/cpu"]
    markers = [f"/metadata/annotations/liveprobe.io~1application-{name}" for name in ("owner", "lease", "fence")]
    lease = {"workloads": ["dev/svc-a", "dev/svc-b"], "mutable_resources": [
        {"kind": "Deployment", "namespace": "dev", "name": "svc-b", "uid": "uid-b",
         "fields": [*tuning, "/spec/template/spec/containers/0/image", *markers]},
        {"kind": "Deployment", "namespace": "dev", "name": "svc-a", "uid": "uid-a", "fields": tuning}]}
    assert reservation_covers_image(lease, "dev", "svc-b")
    assert not reservation_covers_image(lease, "dev", "svc-a")
    assert not reservation_covers_image({**lease, "workloads": ["dev/svc-a"]}, "dev", "svc-b")


# Closing-73: many finished code actions on one workload are checked in one Application read.

def _finished_links(service, workload, count):
    """`count` closed incidents on `workload`, each with a dispatched code action whose Application ended `failed`."""
    app_ids = []
    for _ in range(count):
        with db.session() as s:
            iid = add_incident(s, workload).id
        assert reserve(service, iid, {'candidate': 'synthetic defect', 'evidence_refs': ['E8_code_refs']}) is None
        service._dispatch(iid)
        with db.session() as s:
            link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
            app_ids.append(link.application_id)
            s.get(Incident, iid).status = 'closed'
        with service.control.store.session() as s:
            # The store's session does not commit by itself.
            s.get(AppIncident, app_ids[-1]).state = 'failed'
            s.query(AppJob).filter(AppJob.incident_id == app_ids[-1]).update({'status': 'completed'})
            s.commit()
    return app_ids


def test_many_finished_links_cost_one_application_read_and_do_not_own_the_target(service, handoff, monkeypatch):
    app_ids = _finished_links(service, 'svc-a', 12)
    calls = []
    original = unified.application_io.call

    def counting(operation, *args, **kwargs):
        calls.append((getattr(operation, '__name__', ''), args))
        return original(operation, *args, **kwargs)
    monkeypatch.setattr(unified.application_io, 'call', counting)
    with db.session() as s:
        assert not active_link(s, 'dev', 'svc-a')
    assert len(calls) == 1 and calls[0][0] == 'blocks_targets' and sorted(calls[0][1][0]) == sorted(app_ids)
    # The batched read agrees with the single check for every incident.
    assert not unified.application_blocks_targets(service.control, app_ids)
    assert not any(service.blocks_target(app_id) for app_id in app_ids)


@pytest.mark.parametrize('blocker', ['state', 'unknown_write', 'deploy_job', 'reconcile_job', 'pr_write'])
def test_one_live_application_among_many_still_owns_the_target(service, handoff, blocker):
    app_ids = _finished_links(service, 'svc-a', 5)
    victim = app_ids[2]
    with service.control.store.session() as s:
        if blocker == 'state':
            s.get(AppIncident, victim).state = 'dev_deploying'
        elif blocker == 'unknown_write':
            row = s.get(AppIncident, victim)  # still terminal, but one of its writes has an unknown outcome
            row.document = {**row.document, 'data': {**row.document.get('data', {}),
                                                     'release': {'stage_results': {'dev': {'write_outcome': 'unknown'}}}}}
        else:
            kind, status = {'deploy_job': ('deploy', 'reconciliation_required'), 'reconcile_job': ('reconcile', 'queued'),
                            'pr_write': ('publish_pr', 'reconciliation_required')}[blocker]
            s.add(AppJob(id=uuid4().hex, incident_id=victim, kind=kind, status=status, created_at=time.time(),
                         payload={}, idempotency_key=uuid4().hex))
        s.commit()
    with db.session() as s:
        assert active_link(s, 'dev', 'svc-a')
    assert unified.application_blocks_targets(service.control, app_ids)
    assert service.blocks_target(victim) and not service.blocks_target(app_ids[0])


def test_an_unavailable_application_read_still_reports_the_target_owned(service, handoff, monkeypatch):
    _finished_links(service, 'svc-a', 2)

    def failing(operation, *args, **kwargs):
        raise unified.application_io.Unavailable('Application I/O deadline expired')
    monkeypatch.setattr(unified.application_io, 'call', failing)
    with db.session() as s:
        assert active_link(s, 'dev', 'svc-a')
        with pytest.raises(unified.application_io.Unavailable):
            active_link(s, 'dev', 'svc-a', require_observation=True)


def test_single_check_doubles_stay_authoritative(service, handoff, monkeypatch):
    app_ids = _finished_links(service, 'svc-a', 3)
    monkeypatch.setattr(service, 'blocks_target', lambda app_id: app_id == app_ids[1])
    with db.session() as s:
        assert active_link(s, 'dev', 'svc-a')
    monkeypatch.setattr(service, 'blocks_target', lambda app_id: False)
    with db.session() as s:
        assert not active_link(s, 'dev', 'svc-a')
    # A service object that only has the single check (older doubles) keeps working.
    monkeypatch.setattr(unified, '_SERVICE', SimpleNamespace(blocks_target=lambda app_id: app_id == app_ids[0]))
    with db.session() as s:
        assert active_link(s, 'dev', 'svc-a')


def test_a_missing_application_incident_still_reports_the_target_owned(service, handoff):
    app_ids = _finished_links(service, 'svc-a', 3)
    with service.control.store.session() as s:
        s.delete(s.get(AppIncident, app_ids[1]))
        s.commit()
    with db.session() as s:
        assert active_link(s, 'dev', 'svc-a')
        with pytest.raises(unified.application_io.Unavailable):
            active_link(s, 'dev', 'svc-a', require_observation=True)


OWN = {'candidate': 'connection is not returned on one error path', 'evidence_refs': ['E12_source']}


def test_evaluation_reserve_refuses_the_own_workload_outside_the_reservation_and_keeps_the_code_lane_open(
        service, handoff):
    """Closing-74 (incident 2090). The own-workload request used to be reserved, refused at deploy time after the
    Application analysis, and the refused link then barred the reserved caller for the rest of the incident."""
    resources = [{'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-a', 'uid': 'u-a', 'fields': ['/spec/replicas']},
                 {'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-b', 'uid': 'u-b', 'fields': [IMAGE_FIELD]}]
    iid = seed_evaluation(['dev/svc-a', 'dev/svc-b'], resources)
    assert reserve(service, iid, OWN) == 'code_target_outside_reservation'
    assert reserve(service, iid, candidate('svc-a')) == 'code_target_outside_reservation'  # the same target, named
    with db.session() as s:
        assert 'refused_code_action_id' not in (s.get(Incident, iid).handoff or {})
    assert link_of(iid) is None and not handoff
    # The caller's image is reserved, so the code lane is still open for it.
    assert reserve(service, iid, candidate('svc-b')) is None
    assert link_of(iid)['service'] == 'svc-b'


def test_evaluation_reserve_refuses_the_own_workload_when_the_reservation_does_not_name_it(service, handoff):
    resource = {'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-b', 'uid': 'u-b', 'fields': [IMAGE_FIELD]}
    iid = seed_evaluation(['dev/svc-b'], [resource])
    assert reserve(service, iid, OWN) == 'code_target_outside_reservation'
    assert link_of(iid) is None and not handoff


def test_evaluation_reserve_keeps_an_own_workload_request_whose_image_is_reserved(service, handoff):
    resource = {'kind': 'Deployment', 'namespace': 'dev', 'name': 'svc-a', 'uid': 'u-a', 'fields': [IMAGE_FIELD]}
    iid = seed_evaluation(['dev/svc-a'], [resource])
    assert reserve(service, iid, OWN) is None
    assert link_of(iid)['service'] == 'svc-a'
    assert handoff == [{'workload': 'svc-a', 'target': None, 'profile': 'svc-a'}]


def test_an_own_workload_request_outside_an_evaluation_needs_no_reservation(service, handoff):
    with db.session() as s:
        iid = add_incident(s, 'svc-a').id
    assert reserve(service, iid, OWN) is None
    assert link_of(iid)['service'] == 'svc-a'


def test_a_refused_link_still_bars_later_requests_of_the_incident(service, handoff):
    """Unchanged rule: a link that deploy-time authority refused keeps the code lane closed for the incident."""
    resources = [{'kind': 'Deployment', 'namespace': 'dev', 'name': name, 'uid': 'u-' + name, 'fields': [IMAGE_FIELD]}
                 for name in ('svc-a', 'svc-b')]
    iid = seed_evaluation(['dev/svc-a', 'dev/svc-b'], resources)
    assert reserve(service, iid, OWN) is None
    with db.session() as s:
        link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
        inc = s.get(Incident, iid)
        inc.handoff = {**(inc.handoff or {}), 'refused_code_action_id': link.action_id}
    assert reserve(service, iid, candidate('svc-b')) == 'evaluation_write_refused'


@pytest.mark.parametrize('ended', ['failed', 'handoff', 'completed', 'intake_rejected'])
def test_an_ended_code_action_refuses_a_further_request_out_loud(service, handoff, ended):
    """Closing-74: None used to mean "handed off" here although nothing was left to run, and the incident idled."""
    with db.session() as s:
        iid = add_incident(s, 'svc-b').id
    assert reserve(service, iid, candidate('svc-a')) is None
    assert reserve(service, iid, candidate('svc-a')) is None  # still in flight: the reserved action is reused
    with db.session() as s:
        link = s.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
        if ended == 'intake_rejected':
            link.state = link.application_state = 'intake_rejected'
        else:
            link.state, link.application_state = 'linked', ended
    for facts in (candidate('svc-a'), candidate('svc-c'), {'candidate': 'own workload', 'evidence_refs': ['E12_source']}):
        assert reserve(service, iid, facts) == 'code_action_ended'
    with db.session() as s:
        assert len(s.scalars(select(CodeActionLink).where(CodeActionLink.incident_id == iid)).all()) == 1


@pytest.mark.parametrize('code', ['code_action_ended', 'code_target_outside_reservation'])
def test_the_refusal_reasons_have_operator_text(code):
    from app.remediation_plans import QUESTION_TEXT, question_text

    reason = unified.BLOCK_KO[code]
    assert QUESTION_TEXT[code] == reason
    assert reason in question_text('code_action_refused', {'code_action_refusal': code})
