"""Evaluation authority at the Application runner's synchronous write boundary."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import logging
import time

from fastapi import HTTPException

from sqlalchemy import select

from . import application_io, db
from .evalguard import reserved_fields_allow
from .models import CodeActionLink, Incident, RunControl, Setting
from .runtime_fencing import FENCE_ANNOTATION, LEASE_ANNOTATION, OWNER_ANNOTATION

MARKERS = (OWNER_ANNOTATION, LEASE_ANNOTATION, FENCE_ANNOTATION)
OWNER_FIELDS = frozenset('/metadata/annotations/' + key.replace('/', '~1') for key in MARKERS)
ACTIVE_JOBS = ('queued', 'leased', 'reconciliation_required')


def core_session():
    try:
        db.engine()
    except AssertionError:
        from .config import get_settings

        db.init_db(get_settings().sqlalchemy_url())
    return db.session()


def owns_application_change(resources, target, fields):
    if not fields or not isinstance(target.get('image_field'), str):
        return False
    image_field = target['image_field']
    if not image_field.startswith('/spec/template/spec/containers/') or not image_field.endswith('/image'):
        return False
    # An image reservation includes only the three server-defined CAS markers
    # on the same deployment and UID.
    return (set(fields) <= OWNER_FIELDS | {image_field}
            and reserved_fields_allow(resources, target, [image_field], require_uid=True))


class EvaluationAuthorityUnavailable(HTTPException):
    def __init__(self, app_id, error):
        self.app_id = app_id
        super().__init__(503, detail={'code': 'evaluation_authority_unavailable', 'exception': type(error).__name__})


@contextmanager
def _authority_errors(app_id):
    try:
        yield
    except EvaluationAuthorityUnavailable:
        raise
    except Exception as exc:
        error = EvaluationAuthorityUnavailable(app_id, exc)
        logging.getLogger(__name__).warning('%s application=%s exception=%s', error.detail['code'],
                                            app_id, error.detail['exception'])
        raise error from None


def application_authority(document, app_id, *, change=None, job=None, session=None, analysis_db_time=None):
    with _authority_errors(app_id):
        from .config import get_app_config
        from .evalrun import _driver, active_evaluation_reservation, evaluation_write_permitted
        from .lifecycle import deadline_passed
        from .remediation_plans import safe_mode

        data = document.get('data') or {}
        if not data.get('evaluation_origin'):
            return 'ordinary'
        if (document.get('environment') != 'dev' or not get_app_config().is_active_environment('dev')
                or (job is not None and safe_mode())):
            return None

        with (core_session() if session is None else nullcontext(session)) as session:
            if operation := data.get('evaluation_remedy'):
                if analysis_db_time is not None:
                    return None
                from .eval_remedy import operation_authority
                scope = operation_authority(session, operation, application_id=app_id)
                lease = scope['lease'] if scope else None
                deadline = datetime.fromisoformat(lease['until']).timestamp() if lease else 0
            else:
                origin = data.get('unified_origin') or {}
                incident = session.get(Incident, origin.get('incident_id')) if origin.get('incident_id') else None
                link = session.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == incident.id)) if incident else None
                if analysis_db_time is not None and incident and incident.evaluation_run_id:
                    # Serialize issuance with stop. The App clock sample precedes the
                    # Core query. No Application I/O occurs under this reservation lock.
                    reservation = dispatch_row(session, incident.evaluation_run_id)
                if (not link or link.application_id != app_id or link.action_id != origin.get('action_id')
                        or link.request_sha256 != origin.get('request_sha256')
                        # The link request (bound by request_sha256 above) names the workload the action deploys.
                        or (incident.namespace, (link.request or {}).get('service') or incident.workload)
                        != (document['environment'], document['service'])
                        or deadline_passed(incident) or not evaluation_write_permitted(session, incident)):
                    return None
                lease = active_evaluation_reservation(session, incident)
                deadline = min(incident.evaluation_deadline.replace(
                    tzinfo=incident.evaluation_deadline.tzinfo or timezone.utc).timestamp(),
                    _driver(session, incident.id).get('deadline', 0))
            if (not lease or lease.get('application_stop_requested') or min(deadline,
                    datetime.fromisoformat(lease['until']).timestamp()) <= time.time()
                    or f"dev/{document['service']}" not in lease['workloads']):
                return None
            authority = {**lease, 'application_write_deadline': min(deadline, datetime.fromisoformat(lease['until']).timestamp())}
            if analysis_db_time is not None:
                from .application.control import ANALYSIS_CLOCK_MARGIN, ANALYSIS_GRANT_SECONDS
                remaining = authority['application_write_deadline'] - time.time() - ANALYSIS_CLOCK_MARGIN
                if remaining <= 0:
                    return None
                until = analysis_db_time + min(ANALYSIS_GRANT_SECONDS, remaining)
                # Record the upper bound before the App grant can commit, including
                # renewals whose App transaction is delayed across a stop.
                reservation.value = {**reservation.value, 'analysis_db_until':
                                     max(until, reservation.value.get('analysis_db_until', 0))}
                authority['analysis_db_until'] = until
            if change is None:
                return authority
            if job.kind not in ('deploy', 'verify') or job.payload.get('stage') != 'dev':
                return None
            for target in job.payload.get('targets', []):
                if (target['environment'], target['service'], target['uid']) != (
                        change.namespace, change.name, change.uid):
                    continue
                if (change.namespace, change.name) != (document['environment'], document['service']):
                    return None
                resource = {'kind': 'Deployment', 'namespace': change.namespace, 'name': change.name,
                            'uid': change.uid, 'image_field': change.image_field}
                if job.kind == 'verify' and set(change.fields) - OWNER_FIELDS:
                    return None
                return authority if owns_application_change(lease['mutable_resources'], resource, change.fields) else None
    return None


def dispatch_row(session, run_id):
    from sqlalchemy import update
    from .evalrun import QUARANTINE_PREFIX

    key = QUARANTINE_PREFIX + run_id
    if session.get_bind().dialect.name == 'sqlite':
        session.execute(update(Setting).where(Setting.key == key).values(key=Setting.key))
    return session.get(Setting, key, with_for_update=True, populate_existing=True)


def _application_dispatch_row(session, document):
    from .eval_remedy import _operation

    data = document['data']
    if operation := data.get('evaluation_remedy'):
        run_id = _operation(session, operation).value['prepared']['run_id']
    else:
        origin = data.get('unified_origin') or {}
        incident = session.get(Incident, origin.get('incident_id')) if origin.get('incident_id') else None
        run_id = incident.evaluation_run_id if incident else None
    return dispatch_row(session, run_id) if run_id else None


def _remember_dispatch_close(row, dispatch):
    closed = dict(row.value.get('application_dispatch_closed_ids') or {})
    for receipt in (row.value.get('application_dispatch_closed'), dispatch):
        if receipt is not None:
            lease_key = f"{receipt['job_id']}:{receipt['fence']}"
            closed[lease_key] = list(dict.fromkeys([*closed.get(lease_key, []), receipt['id']]))
    row.value = {**row.value, 'application_dispatch_closed': dispatch, 'application_dispatch_closed_ids': closed}


def _close_dispatch(session, row, dispatch):
    from .evalrun import _reserved_incident_id

    _remember_dispatch_close(row, dispatch)
    row.value = {**row.value, 'application_dispatch': None}
    if row.value.get('application_stop_requested') and (iid := _reserved_incident_id(row)) is not None:
        control = session.get(RunControl, iid)
        if control is None:
            session.add(RunControl(incident_id=iid, state='stopping'))
        else:
            control.state = 'stopping'


def finish_dispatch(document, job, request, *, may_open):
    """Acknowledge an authenticated finish even after its job's lease has expired."""
    with core_session() as session:
        row = _application_dispatch_row(session, document)
        if row is None:
            return
        dispatch = {'id': request.dispatch_id, 'job_id': job.id, 'fence': job.fence}
        active = row.value.get('application_dispatch')
        if active and all(active.get(key) == value for key, value in dispatch.items()):
            if request.dispatch_transport_unknown:
                row.value = {**row.value, 'application_dispatch': {**active, 'transport_unknown': True}}
            else:
                _close_dispatch(session, row, dispatch)
        elif may_open:
            # A finish can overtake its open. Keep earlier closes when the runner retries by ID.
            _remember_dispatch_close(row, dispatch)


def dispatch_permit(document, app_id, job, request, deadline):
    """Hold the reservation's dispatch fence across the runner's transport call."""
    with _authority_errors(app_id), core_session() as session:
        row = _application_dispatch_row(session, document)
        if row is None:
            return None
        dispatch = {'id': request.dispatch_id, 'job_id': job.id, 'fence': job.fence}
        active = row.value.get('application_dispatch')
        closed_ids = (row.value.get('application_dispatch_closed_ids') or {}).get(f'{job.id}:{job.fence}', ())
        if active or request.dispatch_id in closed_ids or row.value.get('application_dispatch_closed') == dispatch:
            return None
        authority = application_authority(document, app_id, change=request.write_target, job=job, session=session)
        if not authority:
            return None
        until = min(deadline, authority['application_write_deadline'])
        if until <= time.time():
            return None
        if request.write_target is not None and request.write_target.resource_version is not None:
            dispatch['target'] = request.write_target.model_dump(include={'namespace', 'name', 'uid', 'resource_version'})
        row.value = {**row.value, 'application_dispatch': {**dispatch, 'deadline': until}}
        return until


def reconcile_dispatch(document, original, result):
    """Release the original dispatch when readback proves its CAS can no longer apply."""
    with core_session() as session:
        row = _application_dispatch_row(session, document)
        active = row.value.get('application_dispatch') if row is not None else None
        if not active or (active['job_id'], active['fence']) != (original.id, original.fence):
            return True
        if original.status != 'reconciliation_required':
            return False
        target = active.get('target')
        if target:
            ended = any((observed.get('environment'), observed.get('service'), observed.get('uid')) == (
                target['namespace'], target['name'], target['uid'])
                and isinstance(observed.get('resource_version'), str)
                and observed['resource_version'] and observed['resource_version'] != target['resource_version']
                for observed in result['targets'])
        else:
            # Older dispatches lack the exact RV. A confirmed change still invalidates the original
            # CAS: deploy tests the previous image and verification tests the original markers.
            payload = original.payload
            ended = result.get('write_outcome') == 'written' and (
                (original.kind == 'verify' and result.get('marker_state') == 'absent')
                or (original.kind == 'deploy' and all(t['previous_image'] != payload['artifact']['image']
                                                      for t in payload['targets'])))
        if not ended:
            return False
        _close_dispatch(session, row, {key: active[key] for key in ('id', 'job_id', 'fence')})
        return True


def request_application_stop(row, *, operator_confirmed=False):
    if row is None:
        return True
    value = {**row.value, 'application_stop_requested': True}
    active = value.get('application_dispatch')
    if operator_confirmed and active and active['deadline'] <= time.time():
        value.pop('application_dispatch')
    row.value = value
    return not value.get('application_dispatch')


def _revoke_after_stop(run_id, app_id, upper_bound):
    from .application.control import ANALYSIS_CLOCK_MARGIN
    from .application.storage import Event, Incident as AppIncident

    try:
        control = control_from_env()
        try:
            with control.store.transaction(bounded=True) as app:
                incident = app.get(AppIncident, app_id)
                if incident is None:
                    if not app.scalar(select(Event.id).where(Event.incident_id == app_id,
                                                             Event.kind == 'evaluation_analysis_revoked').limit(1)):
                        app.add(Event(incident_id=app_id, kind='evaluation_analysis_revoked',
                                      occurred_at=control.clock(), document={}))
                elif incident.state not in ('completed', 'handoff', 'failed'):
                    control.data(incident, 'evaluation_analysis_revoked', True)
                    if incident.state in ('analysis_queued', 'analyzing'):
                        control.stop(app, incident, 'evaluation_stopped')
            proof = 'revoked'
        except Exception as exc:
            logging.getLogger(__name__).warning('evaluation_revocation_unavailable application=%s exception=%s',
                                                app_id, type(exc).__name__)
            if upper_bound is None:
                return
            with control.store.read(bounded=True) as app:
                if control.store.database_time(app) <= upper_bound + ANALYSIS_CLOCK_MARGIN:
                    return
            proof = 'expired'
        with db.session() as session:
            if session.get_bind().dialect.name == 'postgresql':
                from sqlalchemy import text
                session.execute(text("SET LOCAL lock_timeout = '2s'"))
            row = dispatch_row(session, run_id)
            if row and row.value.get('application_stop_requested') and row.value.get('analysis_db_until') == upper_bound:
                row.value = {**row.value, 'analysis_stop_proof': {'application_id': app_id, 'kind': proof}}
    except Exception as exc:
        logging.getLogger(__name__).warning('evaluation_revocation_proof_unavailable application=%s exception=%s',
                                            app_id, type(exc).__name__)


def linked_analysis_id(session, iid):
    return session.scalar(select(CodeActionLink.application_id).where(
        CodeActionLink.incident_id == iid, CodeActionLink.state != 'intake_rejected'))


def analysis_settlement_proven(session, iid, row):
    app_id = linked_analysis_id(session, iid)
    return not app_id or (row.value.get('analysis_stop_proof') or {}).get('application_id') == app_id


def revoke_analysis(run_id, app_id, until, *, wait=True):
    try:
        application_io.call(_revoke_after_stop, run_id, app_id, until, key=('revoke', run_id, app_id), wait=wait)
    except application_io.Unavailable as exc:
        logging.getLogger(__name__).warning('evaluation_revocation_pending application=%s exception=%s',
                                            app_id, type(exc).__name__)


def schedule_analysis_revocation(session, iid, row, *, wait=True):
    from sqlalchemy import event

    if row is None:
        return
    app_id = linked_analysis_id(session, iid)
    if app_id and (row.value.get('analysis_stop_proof') or {}).get('application_id') != app_id:
        run_id, until = row.value['owner'], row.value.get('analysis_db_until')
        event.listen(session, 'after_commit', lambda _: revoke_analysis(run_id, app_id, until, wait=wait), once=True)


def request_evaluation_stop(session, incident):
    run_id = getattr(incident, 'evaluation_run_id', None)
    if not run_id:
        return
    row = dispatch_row(session, run_id)
    request_application_stop(row)
    schedule_analysis_revocation(session, incident.id, row, wait=False)  # API callers hold the feed broker lock.


def control_from_env():
    from .application.control import ControlPlane
    from .application.settings import ApplicationSettings
    from .application.storage import Store

    settings = ApplicationSettings.from_env()
    return ControlPlane(Store(settings, core_process=True), settings)


def drain_application(application_id, *, control=None):
    return application_io.call(_drain_application, application_id, control=control)


def _drain_application(application_id, *, control):
    """Withdraw untouched work and wait for leased or uncertain writes to settle."""
    from .application.storage import Incident as AppIncident, Job

    control = control or control_from_env()
    with control.store.transaction(bounded=True) as session:
        incident = session.get(AppIncident, application_id)
        if incident is None:
            return True
        jobs = list(session.scalars(select(Job).where(Job.incident_id == incident.id)))
        for job in jobs:
            if job.status == 'queued' and job.kind != 'reconcile':
                control.cancel_job(session, job)
            elif job.status == 'leased' and job.lease_until <= control.clock():
                if job.kind in ('deploy', 'verify') and control.runner_decision_recorded(
                        session, job, 'runner_write_authorized'):
                    control.preserve_unknown_write(session, incident, job, 'evaluation_write_lease_expired')
                elif job.kind != 'reconcile':
                    control.cancel_job(session, job)
        session.flush()
        if session.scalar(select(Job.id).where(Job.incident_id == incident.id,
                                               Job.status.in_(ACTIVE_JOBS)).limit(1)):
            return False
        if incident.state not in ('completed', 'failed', 'handoff'):
            control.stop(session, incident, 'evaluation_stopped')
        return True


def linked_application_settled(session, iid, *, drain=False):

    link = session.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
    if link is None or link.state == 'intake_rejected':
        return True
    from .evalrun import QUARANTINE_PREFIX
    inc = session.get(Incident, iid)
    row = session.get(Setting, QUARANTINE_PREFIX + inc.evaluation_run_id)
    proof = (row.value.get('analysis_stop_proof') or {}) if row else {}
    app_id = link.application_id
    try:
        return application_io.call(_child_settled, app_id, proof, drain)
    except application_io.Unavailable:
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning('evaluation_application_settlement_unavailable application=%s exception=%s',
                                            link.application_id, type(exc).__name__)
        return False


def _child_settled(app_id, proof, drain):
    from .application.storage import Incident as AppIncident, Job
    control = control_from_env()
    # An expired grant proves only the model boundary. Runner jobs must
    # independently be settled, even when the mutex is unavailable.
    with control.store.read(bounded=True) as app:
        incident = app.get(AppIncident, app_id)
        idle = app.scalar(select(Job.id).where(Job.incident_id == app_id,
                          Job.status.in_(ACTIVE_JOBS)).limit(1)) is None
        if idle and (incident is None or incident.state in ('completed', 'failed', 'handoff')
                     or (proof.get('application_id') == app_id and
                         incident.state in ('analysis_queued', 'analyzing'))):
            return True
    return drain and drain_application(app_id, control=control)
