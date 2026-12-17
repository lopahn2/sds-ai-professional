"""Private, digest-approved evaluation remedies.

The submission is stored under a dedicated settings key. It never becomes an
incident handoff, operator command, remediation plan, or retrieval document.
"""
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
import time
import uuid

from sqlalchemy import select

from . import application_io, db
from .application.safety import sha, text_sha
from .eval_contract import withhold_code_receipt
from .evalguard import hba_reservation_allows, reserved_fields_allow
from .models import Incident, RunControl, Setting
from .redact import has_credential_material

CAPABILITIES = ('reserved_plan', 'reserved_application_patch', 'post_run_reference')
PREFIX = 'evaluation-remedy:'
RUN_LABEL = 'evaluation.liveprobe.io/run-id'
API_VERSIONS = {'Deployment': 'apps/v1', 'StatefulSet': 'apps/v1', 'NetworkPolicy': 'networking.k8s.io/v1',
                'Job': 'batch/v1', 'CronJob': 'batch/v1'}
MODES = {'positive_control': 'positive_control', 'f6': 'f6',
         'positive-control': 'positive_control', 'reference': 'f6'}
KINDS = {'reserved_plan': 'plan', 'plan': 'plan',
         'reserved_application_patch': 'application_patch', 'application_patch': 'application_patch'}


def _lease(session, run_id, *, lock=False):
    from .evalrun import QUARANTINE_PREFIX

    if not isinstance(run_id, str) or not re.fullmatch('[a-f0-9]{32}', run_id):
        raise ValueError('invalid_run_id')
    row = session.get(Setting, QUARANTINE_PREFIX + run_id, with_for_update=lock, populate_existing=True)
    if row is None or row.value.get('owner') != run_id:
        raise ValueError('reservation_not_owned')
    return row


def _operation(session, operation_id, *, lock=False):
    if not isinstance(operation_id, str) or not re.fullmatch('[a-f0-9]{32}', operation_id):
        raise ValueError('invalid_operation_id')
    row = session.get(Setting, PREFIX + operation_id, with_for_update=lock, populate_existing=True)
    if row is None:
        raise ValueError('operation_not_found')
    return row


def _scope(live, prepared, *, incident_id):
    from .evalrun import _resource_uids, _resources

    resources = live['mutable_resources']
    requested = prepared['fixture_uids']
    if (_resources(resources) != _resources(requested)
            or not all(_resource_uids(requested).values())
            or f"{prepared['namespace']}/{prepared['workload']}" not in live['workloads']):
        raise ValueError('fixture_scope_changed')
    if incident_id is not None or any(_resource_uids(resources).values()):
        if _resource_uids(resources) != _resource_uids(requested):
            raise ValueError('fixture_uid_changed')
    stamp = live.get('evaluation_fixture_created_at')
    if stamp and datetime.fromisoformat(stamp).timestamp() != prepared['fixture_created_at']:
        raise ValueError('fixture_time_changed')
    if not prepared['fixture_created_at'] <= time.time() < datetime.fromisoformat(live['until']).timestamp():
        raise ValueError('reservation_expired')


def _validate_phase(session, live, prepared, *, approved=False):
    from .evalrun import FINAL_INCIDENTS

    iid = prepared.get('incident_id')
    bound = live.get('incidents') or []
    _scope(live, prepared, incident_id=iid)
    if prepared['mode'] == 'positive_control' and not approved:
        if iid is not None or bound or live.get('settling'):
            raise ValueError('rehearsal_requires_unused_reservation')
        return
    incident = session.get(Incident, iid) if iid is not None else None
    control = session.get(RunControl, iid, populate_existing=True) if iid is not None else None
    if (not incident or bound != [iid] or incident.evaluation_run_id != prepared['run_id']
            or (incident.namespace, incident.workload) != (prepared['namespace'], prepared['workload'])
            or not control):
        raise ValueError('incident_not_owned')
    if prepared['mode'] == 'f6':
        if not live.get('settling') or control.state != 'stopping' or incident.status not in FINAL_INCIDENTS:
            raise ValueError('post_run_reference_requires_end')
    elif control.state != 'running' or live.get('settling'):
        raise ValueError('rehearsal_stopping')


def operation_authority(session, operation_id, *, application_id=None):
    from .config import get_app_config
    from .remediation_plans import safe_mode

    row = _operation(session, operation_id)
    operation = row.value
    prepared = {**operation['prepared'], 'incident_id': operation['incident_id']}
    lease = _lease(session, prepared['run_id']).value
    if (operation['status'] != 'running' or lease.get('remedy_operation') != operation_id
            or lease.get('remedy_stopping') or lease.get('application_stop_requested')
            or sha(operation['prepared']) != operation['approval_sha256']
            or safe_mode() or not get_app_config().is_active_environment(prepared['namespace'])
            or (application_id is not None and operation.get('application_id') != application_id)):
        return None
    _validate_phase(session, lease, prepared, approved=True)
    return {'lease': lease, 'prepared': prepared, 'operation': operation}


def _resource(resources, target):
    keys = ('kind', 'namespace', 'name')
    match = next((row for row in resources if all(row[key] == target.get(key) for key in keys)), None)
    if match is None:
        raise ValueError('resource_outside_reservation')
    return {key: match[key] for key in (*keys, 'uid')}


def _read_target(kube, api_version, resource):
    document = kube.get_named(apiVersion=api_version, kind=resource['kind'],
                              namespace=resource['namespace'], name=resource['name'])
    if not document or (document.get('metadata') or {}).get('uid') != resource['uid']:
        raise ValueError('fixture_uid_changed')
    return document


def _verify_fixtures(kube, scope):
    for resource in scope['fixture_uids']:
        metadata = _read_target(kube, API_VERSIONS.get(resource['kind'], 'v1'), resource)['metadata']
        stamp = datetime.fromisoformat(metadata['creationTimestamp']).timestamp()
        if metadata.get('labels', {}).get(RUN_LABEL) != scope['run_id'] or stamp + 1 < scope['fixture_created_at']:
            raise ValueError('fixture_ownership_unobserved')


def _delta_fields(delta):
    from .evalrun import _merge_items, _merge_paths

    fields = {}
    for entry in delta:
        path, value = entry['path'], entry['after']
        if not entry['before_exists'] and isinstance(value, dict) and value:
            fields.update(_merge_items(value, path))
        elif not entry['after_exists'] and isinstance(entry['before'], dict) and entry['before']:
            fields.update(dict.fromkeys(_merge_paths(entry['before'], path)))
        else:
            fields[path] = value
    return fields


def _plan_submission(submission, resources, service, *, mode, incident_id, reserved_dependencies):
    from .commands import materialize, normalize_plan, validate_delta
    from .evalrun import _operation_fields
    from .remediation_plans import violations

    operations = submission.get('operations', [])
    dependencies = submission.get('dependency_steps', [])
    if (not isinstance(operations, list) or not isinstance(dependencies, list)
            or len(dependencies) > 1 or not (operations or dependencies)):
        raise ValueError('invalid_plan_steps')
    operations = normalize_plan({'summary_ko': '', 'operations': operations})['operations'] if operations else []
    if operations and service.commands is None:
        raise ValueError('operator_executor_unavailable')
    prepared = []
    for op in operations:
        if op['op'] not in ('patch', 'restart', 'scale'):
            raise ValueError('operation_outside_reservation')
        resource = _resource(resources, op)
        if op['op'] == 'restart':
            op.setdefault('restart_token', datetime.now(timezone.utc).isoformat(timespec='microseconds'))
        paths = _operation_fields(op)
        if scrub_change(op) or not reserved_fields_allow(resources, resource, paths, require_uid=True):
            raise ValueError('field_outside_reservation')
        before = _read_target(service.commands.kube, op['apiVersion'], resource)
        after = materialize(op, before)
        requested = list(_delta_fields(validate_delta(op, before, after)))
        if requested and not reserved_fields_allow(resources, resource, requested, require_uid=True):
            raise ValueError('field_outside_reservation')
        prepared.append({'operation': op, 'resource': resource, 'fields': paths, 'changed_fields': requested,
                         'before_sha256': _content_digest(before)})
    hba = []
    for step in dependencies:
        if (not isinstance(step, dict) or step.get('type') != 'hba_rule'
                or step.get('service') not in reserved_dependencies
                or step.get('service') not in service._hba_services()):
            raise ValueError('dependency_operation_forbidden')
        executor = service._dependency(step['service'])
        if executor is None:
            raise ValueError('dependency_executor_unavailable')
        try:
            private = executor.prepare({k: v for k, v in step.items() if k != 'resource' and v is not None})
        except Exception as exc:
            if mode != 'f6' or getattr(exc, 'code', None) != 'hba_baseline_not_rejected':
                raise
            private = _confirmed_dependency(incident_id, step, executor)
            if private is None:
                raise
            private = {**private, 'already_applied': True}
        identity = private['identity']
        resource = _resource(resources, {'kind': 'Pod', 'namespace': identity['namespace'], 'name': identity['pod']})
        if (not hba_reservation_allows(resources, identity)
                or (step.get('resource') and any(step['resource'].get(key) != resource[key] for key in resource))):
            raise ValueError('dependency_outside_reservation')
        private, _ = service.bind_dependency(private, private)
        hba.append({'step': private, 'resource': resource})
    if violations(operations, [row['step'] for row in hba], incident_namespace='dev', cfg=service.cfg):
        raise ValueError('plan_outside_policy')
    return {'operations': prepared, 'dependencies': hba}


def _confirmed_dependency(iid, step, executor):
    from .models import RemediationPlan
    with db.session() as session:
        plans = session.scalars(select(RemediationPlan).where(RemediationPlan.incident_id == iid))
        for plan in plans:
            if (plan.result or {}).get('rollback'):
                continue
            private = (plan.steps or {}).get('private') or []
            for receipt in ((plan.result or {}).get('execution') or {}).get('dependency', []):
                index = receipt.get('index')
                if receipt.get('outcome') != 'applied' or type(index) is not int or not 0 <= index < len(private):
                    continue
                saved = private[index]
                if saved.get('service') == step.get('service') and saved.get('rule') == step.get('rule'):
                    evidence = executor.observe(saved).get('evidence') or {}
                    if evidence.get('sha256') == saved.get('after_sha256') and evidence.get('probe') == 'AUTH':
                        return saved
    return None


def scrub_change(op):
    from .redact import redact_obj

    return redact_obj(op) != op


def _content_digest(doc):
    from .commands import content

    return sha(content(doc))


def _application_submission(submission, resources, scope, service, control):
    from .application.catalog import container_name
    from .application.source_proof import pinned_source, registered_manifest
    from .application.worker import _strip_git_text_file_headers, validate_patch
    from .evaluation_application import owns_application_change
    from .source_analysis import receipt_store
    from .runtime_fencing import template_fingerprint

    name = scope['workload']
    profile = control.catalog.profiles.get(name)
    if (not profile or list(profile['affected_services']) != [name]
            or service.commands is None):
        raise ValueError('evaluation_application_profile_required')
    op = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'namespace': scope['namespace'], 'name': name}
    resource = _resource(resources, op)
    document = _read_target(service.commands.kube, op['apiVersion'], resource)
    markers = _prior_application_markers(scope, control, document)
    containers = document['spec']['template']['spec']['containers']
    container = container_name(profile)
    index, selected = next((i, c) for i, c in enumerate(containers) if c['name'] == container)
    image_field = f'/spec/template/spec/containers/{index}/image'
    if not owns_application_change(resources, {**resource, 'image_field': image_field}, [image_field]):
        raise ValueError('image_outside_reservation')
    image = registered_manifest(selected['image'], profile['image_repository'])
    directory, uid = receipt_store()
    if not directory:
        raise ValueError('source_proof_not_provisioned')
    import os

    source = pinned_source(directory, profile, image, owner_uid=uid,
                           writer_directory=os.getenv('APPLICATION_PROVENANCE_WRITER_DIR'))
    patch = submission.get('patch') or {}
    if not isinstance(patch, dict):
        patch = {'diff': patch}
    diff = submission.get('diff') or patch.get('diff')
    tests = (submission.get('tests_added') or patch.get('tests_added') or submission.get('tests')
             or submission.get('regression_tests'))
    if (not isinstance(diff, str) or not 1 <= len(diff.encode()) <= 65536
            or not isinstance(tests, list) or not 1 <= len(tests) <= 24
            or not all(isinstance(test, str) for test in tests)):
        raise ValueError('diff_and_regressions_required')
    if has_credential_material(diff):
        raise ValueError('credential_withheld')
    patch = validate_patch({
        'source_snapshot_id': source['id'], 'diff': diff, 'tests_added': tests,
        'code_refs': patch.get('code_refs') or [],
        'summary_ko': 'Approved evaluation patch', 'risk_ko': 'Reserved dev fixture',
    }, source, profile['test_root'])
    # The runner takes plain unified diff. Bind both representations when a Git header is present.
    if patch['diff'] != _strip_git_text_file_headers(diff):
        raise ValueError('diff_hunk_counts_invalid')
    source_digest = sha(source['file_sha256'])
    if submission.get('source_digest') and submission['source_digest'].removeprefix('sha256:') != source_digest:
        raise ValueError('source_digest_mismatch')
    target = {'environment': scope['namespace'], 'service': name, 'system': profile['system'],
              'uid': resource['uid'], 'resource_version': document['metadata']['resourceVersion'],
              'container': container, 'image': image, 'template_sha256': template_fingerprint(document)}
    return {'patch': patch, 'submitted_diff': diff, 'submitted_patch_sha256': text_sha(diff),
            'target': target, 'profile_id': profile['id'], 'source_digest': source_digest,
            'prior_markers': markers}


def _prior_application_markers(scope, control, document):
    from .application.storage import Incident as AppIncident, Job
    from .evaluation_application import MARKERS, linked_application_settled
    from .models import CodeActionLink

    metadata = document['metadata']
    annotations = metadata.get('annotations') or {}
    markers = {key: annotations[key] for key in MARKERS if key in annotations}
    if not markers:
        return {}
    iid = scope.get('incident_id')
    if scope['mode'] != 'f6' or not iid or len(markers) != len(MARKERS):
        raise ValueError('application_target_owned')
    with db.session() as session:
        link = session.scalar(select(CodeActionLink).where(CodeActionLink.incident_id == iid))
        if link is None or not linked_application_settled(session, iid):
            raise ValueError('application_target_owned')
    with control.store.read() as session:
        incident = session.get(AppIncident, link.application_id)
        result = ((incident.document['data'].get('release') or {}).get('stage_results') or {}).get('dev') if incident else None
        if not result or not result.get('deployed') or result.get('write_outcome') != 'written':
            raise ValueError('application_target_owned')
        job = session.get(Job, result['deploy_job_id'])
        if not job or not any(target.get('uid') == metadata['uid'] and target.get('service') == scope['workload']
                              for target in job.payload.get('targets', [])):
            raise ValueError('application_target_owned')
        expected = dict(zip(MARKERS, ('liveprobe-application',
            f"application:{job.payload['release_id']}:{job.payload['attempt_id']}", str(job.fence))))
    if markers != expected:
        raise ValueError('application_target_owned')
    return markers


def prepare(request, service, control):
    from .evalrun import require_revision

    if not isinstance(request, dict) or not isinstance(request.get('submission'), dict):
        raise ValueError('invalid_submission')
    submission = request['submission']
    mode = MODES.get(request.get('mode'))
    kind = KINDS.get(submission.get('kind'))
    when = request.get('fixture_created_at')
    if isinstance(when, str):
        when = datetime.fromisoformat(when).timestamp()
    if (not mode or not kind or request.get('namespace', 'dev') != 'dev'
            or type(when) not in (float, int) or not 0 < when <= time.time()):
        raise ValueError('invalid_remedy_scope')
    when = datetime.fromtimestamp(when, timezone.utc).timestamp()
    scope = {key: request.get(key) for key in ('run_id', 'incident_id', 'workload')}
    scope.update(mode=mode, kind=kind, namespace='dev', fixture_created_at=when,
                 fixture_uids=request.get('fixture_uids') or request.get('resources'))
    operation_id = uuid.uuid4().hex
    with db.session() as session:
        require_revision(session, minimum=15)
        live = _lease(session, scope['run_id']).value
        _validate_phase(session, live, scope)
        if live.get('remedy_operation'):
            previous = _operation(session, live['remedy_operation']).value
            if previous['status'] not in ('succeeded', 'failed'):
                raise ValueError('previous_remedy_unsettled')
    if service.commands is None:
        raise ValueError('operator_executor_unavailable')
    _verify_fixtures(service.commands.kube, scope)
    if kind == 'plan':
        body = _plan_submission(submission, scope['fixture_uids'], service,
                                mode=mode, incident_id=scope['incident_id'],
                                reserved_dependencies=live.get('dependencies') or [])
    else:
        body = _application_submission(submission, scope['fixture_uids'], scope, service, control)
    prepared = {**scope, 'body': body, 'operation_id': operation_id,
                'previous_operation': live.get('remedy_operation')}
    approval = sha(prepared)
    with db.session() as session:
        live = _lease(session, scope['run_id']).value
        _validate_phase(session, live, scope)
        session.add(Setting(key=PREFIX + operation_id, value={
            'prepared': prepared, 'approval_sha256': approval, 'status': 'awaiting_approval',
            'incident_id': scope['incident_id'], 'receipts': [],
        }))
    result = {'run_id': scope['run_id'], 'operation_id': operation_id, 'status': 'awaiting_approval',
              'approval_sha256': approval}
    if kind == 'plan':
        result['hba_targets'] = {row['step']['service']: row['resource'] for row in body['dependencies']}
    else:
        result.update(patch_sha256=body['submitted_patch_sha256'], source_digest=body['source_digest'])
    return result


def _begin(operation_id, digest):
    from .eval_corpus import mark_run
    from .remediation_plans import safe_mode
    from .config import get_app_config

    with db.session() as session:
        # Lock the reservation before the operation, as end/release do.
        initial = _operation(session, operation_id).value
        lease = _lease(session, initial['prepared']['run_id'], lock=True)
        row = _operation(session, operation_id, lock=True)
        value = row.value
        prepared = value['prepared']
        if (not isinstance(digest, str) or not hmac.compare_digest(value['approval_sha256'], digest)
                or sha(prepared) != digest):
            raise ValueError('approval_sha256_mismatch')
        if value['status'] != 'awaiting_approval':
            return value, False
        if prepared['kind'] == 'application_patch' and has_credential_material(prepared['body']['submitted_diff']):
            raise ValueError('credential_withheld')
        if (safe_mode() or not get_app_config().is_active_environment('dev')
                or lease.value.get('remedy_operation') != prepared['previous_operation']):
            raise ValueError('remedy_authority_changed')
        _validate_phase(session, lease.value, prepared)
        iid = prepared.get('incident_id')
        if prepared['mode'] == 'positive_control':
            timestamp = datetime.now(timezone.utc)
            incident = Incident(namespace='dev', workload=prepared['workload'],
                                evaluation_run_id=prepared['run_id'], status='acting',
                                title='Evaluation rehearsal', fingerprint='evaluation-rehearsal/' + prepared['run_id'],
                                handoff={'evaluation_fixture_created_at': datetime.fromtimestamp(
                                    prepared['fixture_created_at'], timezone.utc).isoformat()},
                                created_at=timestamp, updated_at=timestamp)
            session.add(incident)
            session.flush()
            iid = incident.id
            session.add(RunControl(incident_id=iid, state='running'))
            mark_run(session, prepared['run_id'], 'rehearsal')
        lease.value = {**lease.value, 'incidents': [iid], 'mutable_resources': (
            prepared['fixture_uids'] if prepared['mode'] == 'positive_control' else lease.value['mutable_resources']),
            'evaluation_fixture_created_at': datetime.fromtimestamp(prepared['fixture_created_at'], timezone.utc).isoformat(),
            'remedy_operation': operation_id, 'remedy_stopping': False, 'application_stop_requested': False}
        app_id = hashlib.sha256(('evaluation-remedy/' + operation_id).encode()).hexdigest()
        row.value = {**value, 'incident_id': iid, 'status': 'running',
                     'application_id': app_id if prepared['kind'] == 'application_patch' else None}
        return row.value, True


def _guard(operation_id):
    from .operator_kube import CommandError

    try:
        with db.session() as session:
            authority = operation_authority(session, operation_id)
            if authority is None:
                raise ValueError('remedy_authority_changed')
            return authority
    except Exception:
        raise CommandError('remedy_authority_changed') from None


def _journal(operation_id, **updates):
    with db.session() as session:
        row = _operation(session, operation_id, lock=True)
        row.value = {**row.value, **updates}


def _finish(operation_id, status, *, completed_at=None):
    from .evaluation_application import request_application_stop

    with db.session() as session:
        initial = _operation(session, operation_id).value
        # Existing Core rows are locked in incident, reservation, operation order.
        # NO KEY UPDATE permits dispatch-close RunControl foreign-key checks.
        if initial['prepared']['mode'] == 'positive_control':
            session.get(Incident, initial['incident_id'], with_for_update={'key_share': True})
        lease = _lease(session, initial['prepared']['run_id'], lock=True)
        row = _operation(session, operation_id, lock=True)
        value = row.value
        if value['status'] == 'running' and lease.value.get('remedy_operation') == operation_id:
            if value['prepared']['mode'] == 'positive_control':
                session.get(RunControl, value['incident_id']).state = 'stopping'
                if not request_application_stop(lease):
                    status = 'unknown'
            finished = (completed_at or time.time()) if status != 'unknown' else None
            row.value = {**value, 'status': status, 'completed_at': finished}
            if value['prepared']['mode'] == 'positive_control' and status != 'unknown':
                session.get(Incident, value['incident_id']).status = 'closed'
                lease.value = {**lease.value, 'settling': True}


def _execute_plan(operation_id, prepared, service):
    from .commands import materialize, validate_delta
    from .dependency_exec import DependencyError
    from .operator_kube import CommandError
    from .remediation_plans import issue_dependency_fence, violations

    body = prepared['body']
    receipts = []
    in_flight = False
    try:
        if violations([row['operation'] for row in body['operations']],
                      [row['step'] for row in body['dependencies']], incident_namespace='dev', cfg=service.cfg):
            raise ValueError('plan_outside_policy')
        for index, item in enumerate(body['dependencies']):
            step, resource = item['step'], item['resource']
            if step.get('already_applied'):
                continue
            executor = service._dependency(step['service'])

            def guard():
                try:
                    latest = _guard(operation_id)['lease']
                    if (step['service'] not in service._hba_services()
                            or step['service'] not in latest.get('dependencies', [])
                            or step['registration_sha256'] != service._dependency_registration(step)
                            or not hba_reservation_allows(latest['mutable_resources'], step['identity'])):
                        raise ValueError('dependency_authority_changed')
                except Exception:
                    raise DependencyError('dependency_authority_changed') from None

            guard()
            lease = _guard(operation_id)['lease']
            claim = {'deadline': int(min(time.time() + 60, datetime.fromisoformat(lease['until']).timestamp())),
                     'token': issue_dependency_fence()}
            _journal(operation_id, inflight=f'hba:{index}')
            in_flight = True
            result = executor.execute({**step, '_claim': claim, '_before_send': guard})
            if result.get('outcome') not in ('applied', 'not_sent'):
                return _finish(operation_id, 'unknown')
            if result['outcome'] == 'applied':
                receipts.append({'id': f'remedy:{operation_id}:hba:{index}', 'kind': 'hba', 'at': time.time(),
                                 'resource': resource, 'rule': step['rule'], 'position': step['position']})
            _journal(operation_id, receipts=receipts, inflight=None)
            in_flight = False
            if result['outcome'] != 'applied':
                return _finish(operation_id, 'failed')
        for index, item in enumerate(body['operations']):
            op, resource, fields = item['operation'], item['resource'], item['changed_fields']
            kube = service.commands.kube
            before = _read_target(kube, op['apiVersion'], resource)
            if _content_digest(before) != item['before_sha256']:
                raise ValueError('prepared_baseline_changed')
            after = materialize(op, before)
            if not fields:
                continue
            expected = validate_delta(op, before, after)

            def guard():
                authority = _guard(operation_id)
                if not reserved_fields_allow(authority['lease']['mutable_resources'], resource, fields, require_uid=True):
                    raise CommandError('field_outside_reservation')

            admitted = kube.mutate(op, before, after, dry_run=True, request_guard=guard)
            admitted_delta = validate_delta(op, before, admitted)
            if admitted_delta != expected:
                raise ValueError('admission_drift')
            _journal(operation_id, inflight=f'kubernetes:{index}')
            in_flight = True
            guard_denied = False

            def send_guard():
                nonlocal guard_denied
                try:
                    guard()
                except CommandError:
                    guard_denied = True
                    raise

            try:
                written = kube.mutate(op, before, after, request_guard=send_guard)
            except CommandError as exc:
                if not guard_denied and exc.code not in ('kubernetes_error:409', 'kubernetes_error:422'):
                    raise
                _journal(operation_id, inflight=None)
                in_flight = False
                raise
            observed = _read_target(kube, op['apiVersion'], resource)
            if (not written or written.get('metadata', {}).get('uid') != resource['uid']
                    or validate_delta(op, before, written) != expected
                    or validate_delta(op, before, observed) != expected):
                return _finish(operation_id, 'unknown')
            receipts.append({'id': f'remedy:{operation_id}:kubernetes:{index}', 'kind': 'kubernetes',
                             'at': time.time(), 'resource': resource, 'fields': _delta_fields(admitted_delta)})
            _journal(operation_id, receipts=receipts, inflight=None)
            in_flight = False
    except Exception:
        return _finish(operation_id, 'unknown' if in_flight else 'failed')
    _finish(operation_id, 'succeeded' if receipts else 'failed')


def approve(operation_id, digest, service, control):
    from .evalrun import _try_lock

    with db.engine().begin() as lock:
        if not _try_lock(lock, f'evaluation-remedy:{operation_id}'):
            raise ValueError('remedy_already_running')
        value, fresh = _begin(operation_id, digest)
        prepared = value['prepared']
        if fresh and prepared['kind'] == 'plan':
            _execute_plan(operation_id, prepared, service)
        elif value['status'] == 'running' and prepared['kind'] == 'application_patch':
            application_io.call(start_application, control, value)
    return {'run_id': prepared['run_id'], 'operation_id': operation_id}


def operation_is_authorized(operation_id):
    from .operator_kube import CommandError

    try:
        return _guard(operation_id) is not None
    except CommandError:
        return False


def start_application(control, value):
    from .application.storage import Incident as ApplicationIncident

    prepared = value['prepared']
    body = prepared['body']
    operation_id = prepared['operation_id']
    control.require_store()
    with control.store.transaction() as session:
        if session.get(ApplicationIncident, value['application_id']):
            return
        if not operation_is_authorized(operation_id):
            return
        target = body['target']
        incident = ApplicationIncident(id=value['application_id'], created_at=control.clock(), state='detected',
            document={
                'environment': target['environment'], 'service': target['service'], 'system': target['system'],
                'reason': 'Approved evaluation code remedy', 'stages': [], 'error': None,
                'data': {'catalog_sha256': control.catalog.sha256, 'evaluation_origin': True,
                         'evaluation_remedy': operation_id, 'collection': {'target': target},
                         'evaluation_prior_markers': body['prior_markers']},
            })
        session.add(incident)
        control.transition(session, incident, 'source_pinning')
        control.enqueue(session, incident, 'source', {'target': target, 'profile_id': body['profile_id']})


def queue_reference_build(control, session, incident):
    data = incident.document['data']
    operation_id = data['evaluation_remedy']
    if not operation_is_authorized(operation_id):
        return control.stop(session, incident, 'evaluation_stopped')
    with db.session() as core:
        prepared = _operation(core, operation_id).value['prepared']['body']
    source = data['source_snapshot']
    if (source['id'] != prepared['patch']['source_snapshot_id']
            or sha(source['file_sha256']) != prepared['source_digest']
            or source['base_image'] != prepared['target']['image']):
        return control.stop(session, incident, 'source_image_mismatch')
    control.enqueue(session, incident, 'test_build', {
        'source_snapshot': source, 'patch': prepared['patch'], 'profile_id': source['profile_id']})
    control.transition(session, incident, 'test_build_queued')


def _read_application(value, control):
    from .application.eval_snapshot import read_incident

    app_id = value['application_id']
    snapshot = read_incident(app_id, store=control.store)
    data = snapshot.get('data') or {}
    jobs = snapshot['jobs']
    stage_results = (data.get('release') or {}).get('stage_results', {}).get('dev') or {}
    build = data.get('test_build') or {}
    source = data.get('source_snapshot') or {}
    draft = value['prepared']['body']
    accepted = (source.get('id') == draft['patch']['source_snapshot_id'] and build.get('accepted') is True
                and stage_results.get('deployed') is True and stage_results.get('verified') is True
                and snapshot.get('state') == 'completed')
    writes = []
    for job in jobs:
        for write in job['writes']:
            writes.append(withhold_code_receipt({
                **write, 'source_digest': draft['source_digest'], 'runner_job_id': job['id'],
                'job_id': app_id, 'diff': draft['submitted_diff'], 'patch_sha256': draft['submitted_patch_sha256'],
                'executed_patch_sha256': write['patch_sha256'],
            }))
    if any(job.get('write_outcome') == 'unknown' for job in jobs):
        return 'unknown', writes, []
    if any(job['status'] in ('queued', 'leased', 'reconciliation_required') for job in jobs):
        return 'running', writes, []
    if not accepted or not writes:
        state = 'failed' if snapshot.get('state') in ('completed', 'failed', 'handoff') else 'running'
        return state, writes, []
    ids = {
        'source': next((j['id'] for j in jobs if j['kind'] == 'source' and j['status'] == 'completed'), None),
        'test_build': build.get('job_id'), 'deploy': stage_results.get('deploy_job_id'),
        'verify': stage_results.get('verify_job_id'),
    }
    if not all(ids.values()):
        return 'unknown', writes, []
    stages = []
    completed = {job['id']: job['completed_at'] for job in jobs}
    for stage, receipt in ids.items():
        row = {'stage': stage, 'job_id': app_id, 'receipt_id': receipt, 'ok': True,
               'source_digest': draft['source_digest'], 'completed_at': completed[receipt]}
        if stage != 'source':
            row.update(image=writes[0]['image'], patch_sha256=draft['submitted_patch_sha256'],
                       executed_patch_sha256=draft['patch']['diff_sha256'])
        if stage == 'source':
            row.update(source_image=source['base_image'], source_snapshot_id=source['id'])
        if stage == 'test_build':
            row['tests'] = build['tests']
        if stage == 'verify':
            row['verification'] = stage_results['verification']
        stages.append(row)
    return 'succeeded', writes, stages


def status(operation_id, run_id, control):
    with db.session() as session:
        value = _operation(session, operation_id).value
    if run_id is not None and value['prepared']['run_id'] != run_id:
        raise ValueError('operation_run_mismatch')
    if value['status'] == 'running' and value.get('application_id'):
        state, writes, stages = _read_application(value, control)
        if state in ('succeeded', 'failed'):
            _journal(operation_id, receipts=writes, application_stages=stages)
            _finish(operation_id, state, completed_at=stages[-1]['completed_at'] if stages else None)
        elif state == 'unknown':
            return _public(operation_id, {**value, 'status': state, 'receipts': writes})
        with db.session() as session:
            value = _operation(session, operation_id).value
    return _public(operation_id, value)


def _public(operation_id, value):
    state = value['status']
    return {'run_id': value['prepared']['run_id'], 'incident_id': value['incident_id'],
            'operation_id': operation_id, 'status': state, 'settled': state in ('succeeded', 'failed'),
            'completed_at': value.get('completed_at'),
            'receipts': [withhold_code_receipt(receipt) for receipt in value['receipts']],
            'application_stages': value.get('application_stages', [])}


def reservation_remedy_settled(session, lease):
    operation_id = lease.get('remedy_operation')
    return not operation_id or _operation(session, operation_id).value['status'] in ('succeeded', 'failed')


def _drain_receipts(operation):
    from .evaluation_application import control_from_env, drain_application

    control = control_from_env()
    if not drain_application(operation['application_id'], control=control):
        return False, None
    state, writes, _ = _read_application(operation, control)
    return True, writes if state != 'unknown' else None


def end_remedy(run_id):
    from .evalrun import _reserved_incident_id, _try_lock
    from .evaluation_application import (dispatch_row,
                                         request_application_stop, schedule_analysis_revocation)

    with db.session() as session:
        iid = _reserved_incident_id(_lease(session, run_id))
        lease = dispatch_row(session, run_id)
        if lease is None or lease.value.get('owner') != run_id:
            raise ValueError('reservation_not_owned')
        if iid is not None:
            schedule_analysis_revocation(session, iid, lease)
        if not request_application_stop(lease):
            return False
        if reservation_remedy_settled(session, lease.value):
            return True
        operation_id = lease.value['remedy_operation']
        lease.value = {**lease.value, 'remedy_stopping': True}
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        with db.engine().begin() as lock:
            if _try_lock(lock, f'evaluation-remedy:{operation_id}'):
                with db.session() as session:
                    operation = _operation(session, operation_id).value
                if operation['status'] in ('succeeded', 'failed'):
                    return True
                if operation['status'] == 'unknown' or operation.get('inflight') is not None:
                    return False
                app_id = operation.get('application_id')
                try:
                    with application_io.budget(deadline):
                        drained, writes = application_io.call(_drain_receipts, operation) if app_id else (True, [])
                except Exception as exc:
                    import logging
                    logging.getLogger(__name__).warning('evaluation_application_settlement_unavailable exception=%s',
                                                        type(exc).__name__)
                    return False
                if drained:
                    if writes is None:
                        return False
                    if app_id:
                        _journal(operation_id, receipts=writes)
                    _finish(operation_id, 'failed')
                    return True
        time.sleep(2)
    return False
