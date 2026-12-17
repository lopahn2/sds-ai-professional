"""사건 상태 전이와 durable runner 큐. 네트워크/명령 실행 권한을 갖지 않는다."""
import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import secrets
import time
import uuid
from sqlalchemy import select
from pydantic import ValidationError
from .contracts import Target
from ..environments import ACTIVE_ENVIRONMENTS, ACTIVE_RELEASE_PROTOCOLS
from .safety import fail, scrub, scrub_source, scrub_source_text, sha, text_sha, safe_source_path
from .source_proof import same_manifest, sensitive_source_content, validate_executable_paths
from .storage import Incident, Event, Job, RunnerObservation
from .releases import ReleaseControl
from .pr_release import PR_JOB_STATES
from .qa_release import open_application_question
from .merge_policy import merge_window_start
from .catalog import Catalog, SERVICE_SYSTEMS, container_name
from . import evidence_inquiry
from .qa_artifacts import discard_pending

ANALYSIS_GRANT_SECONDS = 30
ANALYSIS_CLOCK_MARGIN = 1


def uid():
    return uuid.uuid4().hex


def guarded_runner_write(job):
    # Production verification removes deployment ownership annotations with a PATCH.
    return ((job.kind in ('deploy', 'verify') and job.payload.get('stage') == 'prd')
            or (job.kind in PR_JOB_STATES and job.payload.get('reconcile_only') is not True))


class ControlPlane(ReleaseControl):
    def __init__(self, store, settings, clock=None):
        self.store, self.settings = store, settings
        self.clock = clock or time.time
        self.catalog = Catalog(settings)
        self.human_authorized = lambda subject, scope: False
        # Injected server-owned read-only merge observer. No runner/human request can set this.
        self.merge_authorized = lambda document: False
        # Installed by the unified coordinator, which owns the core quarantine store.
        self.release_target_quarantined = lambda document, targets: False

    def require_store(self):
        if not self.store.ready():
            fail(503, 'database_unconfigured', '독립 저장소 초기화가 필요합니다.')

    def environment_paused(self, environment):
        from ..config import get_app_config
        return environment in ACTIVE_ENVIRONMENTS and environment in get_app_config().historical_namespaces

    def require_active_environment(self, environment):
        if self.environment_paused(environment):
            fail(409, 'environment_paused', '일시 중지한 환경은 기록만 조회할 수 있습니다.')

    def public_catalog(self):
        catalog = self.catalog.public()
        catalog['environments'] = [env for env in catalog['environments'] if not self.environment_paused(env)]
        return catalog

    def event(self, session, incident, kind, data=None):
        if kind not in ("role_progress", "runner_progress", "job_queued", "job_claimed", "job_cancelled"):
            from .display_readings import schedule
            schedule(session, incident, self.clock())
        session.add(Event(incident_id=incident.id, occurred_at=self.clock(), kind=kind,
                          document=scrub(data or {})))

    def transition(self, session, incident, state, details=None):
        document = copy.deepcopy(incident.document)
        if state == 'analysis_queued' and incident.state not in ('analyzing', 'analysis_queued'):
            document.get('data', {}).pop('evaluation_analysis_db_until', None)
        if state != incident.state and document.get('data', {}).get('release_wait'):
            document['data']['release_wait'] = None
        document.setdefault('stages', []).append({'state': state, 'occurred_at': self.clock(),
                                                'details': scrub(details or {})})
        incident.state, incident.document = state, document
        self.event(session, incident, state, details)

    def data(self, incident, key, value):
        document = copy.deepcopy(incident.document)
        document.setdefault('data', {})[key] = scrub_source(value) if key == 'source_snapshot' else scrub(value)
        if key == 'patch' and isinstance(value.get('diff'), str):
            document['data'][key]['diff'] = scrub_source_text(value['diff'])
        incident.document = document

    def stop(self, session, incident, code, state='handoff', *, exception=None):
        evidence_inquiry.close_review(self, session, incident, state, code)
        document = copy.deepcopy(incident.document)
        if state == 'handoff':
            from ..handoff_classes import record, RECOVERY_EXHAUSTED
            data = document.get('data', {})
            attempts = [{'kind': 'patch_revision', 'reason': r.get('reason')}
                        for r in data.get('patch_revisions', [])]
            attempts.extend({'kind': 'role_review', 'role': r.get('role')}
                            for r in (data.get('analysis') or {}).get('roles', []))
            exhausted = {'analysis_unresolved_or_low_confidence', 'analysis_call_budget_exhausted', evidence_inquiry.EXHAUSTED, 'citation_not_grounded',
                         'citations_missing', 'model_output_invalid', 'patch_paths_invalid',
                         'patch_tests_missing', 'patch_node_test_not_declared', 'patch_code_reference_invalid',
                         'patch_source_unread',
                         'test_build_evidence_invalid', 'patch_revision_invalid'}
            # Missing proof, identity, and any uncertain write default to the authority boundary.
            classes = {k: RECOVERY_EXHAUSTED for k in exhausted} if attempts else {}
            decision = record(code, classes, attempts=attempts, unknown_write='unknown' in code)
            document['handoff_classification'] = decision
            document['error'] = {'code': code, 'class': decision['class'], 'message_ko': decision['label_ko']}
        elif state == 'awaiting_operator':
            # A question, not a failure: the work waits for the operator's answer (2026-11-30, #1806).
            document['error'] = {'code': code, 'message_ko': '진행하려면 운영자 답변이 필요합니다.'}
        else:
            document['error'] = {'code': code, 'message_ko': '실행 단계가 실패했습니다.'}
        details = {'code': code}
        if exception is not None:
            details['exception'] = exception
            document['error']['exception'] = exception
        incident.document = document
        self.transition(session, incident, state, details)

    def enqueue(self, session, incident, kind, payload):
        job_id = uid()
        job = Job(id=job_id, incident_id=incident.id, kind=kind, payload=copy.deepcopy(payload),
                  idempotency_key='application:' + job_id, created_at=self.clock(), status='queued', fence=0)
        session.add(job)
        self.event(session, incident, 'job_queued', {'job_id': job_id, 'kind': kind})
        return job

    def validate_intake(self, request):
        self.require_active_environment(request.environment)
        if request.service not in self.catalog.services:
            fail(422, 'service_unknown', '등록된 서비스가 아닙니다.')
        if request.service in self.catalog.dev_only and request.environment != 'dev':
            fail(422, 'service_dev_only', '이 시험 서비스는 dev에서만 사용할 수 있습니다.')
        if not self.catalog.configured:
            fail(503, 'profiles_unconfigured', '등록 카탈로그·실행 프로필이 필요합니다.')
        if request.reproduction is not None:
            # 현재 계약에 등록된 읽기 요청이 없으므로 자유 재현 명령은 받지 않는다.
            fail(422, 'reproduction_unregistered', '등록된 읽기 재현 요청만 허용합니다.')

    def create(self, request, actor):
        self.require_store()
        self.validate_intake(request)
        now = self.clock()
        reason = scrub(request.reason)
        signal = None
        if request.signal is not None:
            signal = scrub(request.signal.model_dump(mode='json'))
            signal['sample'] = signal['sample'][:2000]
            signal['sha256'] = text_sha(signal['sample'])
        with self.store.transaction() as session:
            # The common transaction mutex makes duplicate detection atomic even
            # across API instances. Never merge a different env/service/signature.
            from .visibility import visible_clause
            candidates = session.scalars(select(Incident).where(Incident.state.not_in(['completed', 'failed', 'handoff']),
                                                                visible_clause()).order_by(Incident.created_at))
            for existing in candidates:
                doc = existing.document
                if (doc['environment'] == request.environment and doc['service'] == request.service and
                    ' '.join(doc['reason'].split()) == ' '.join(reason.split())):
                    self.event(session, existing, 'signal_observed', {'actor': actor['subject'], 'signal': signal})
                    return self.serialize(existing)
            incident = Incident(id=uid(), created_at=now, state='detected', document={
                'environment': request.environment, 'service': request.service,
                'system': self.catalog.services[request.service], 'reason': reason,
                'stages': [], 'error': None, 'data': {'catalog_sha256': self.catalog.sha256}})
            if signal is not None:
                self.data(incident, 'signal', signal)
            session.add(incident)
            self.event(session, incident, 'detected', {'actor': actor['subject']})
            self.transition(session, incident, 'collecting')
            self.enqueue(session, incident, 'collect', {'environment': request.environment,
                'service': request.service, 'since': datetime.fromtimestamp(now - 900, timezone.utc).isoformat().replace('+00:00', 'Z'),
                'catalog_sha256': self.catalog.sha256})
            result = self.serialize(incident)
        return result

    def analysis_expired(self, session, data):
        if not data.get('evaluation_origin'):
            return False
        if data.get('evaluation_analysis_revoked') or data.get('evaluation_remedy'):
            return True
        until = data.get('evaluation_analysis_db_until')
        return until is not None and until <= self.store.database_time(session)

    def refresh_analysis_authority(self, app_id):
        from ..evaluation_application import application_authority

        with self.authority_transaction() as session:
            incident = self.get(session, app_id)
            if incident.state not in ('analysis_queued', 'analyzing'):
                return self.serialize(incident)
            data = incident.document['data']
            lease = None if self.analysis_expired(session, data) else application_authority(
                incident.document, incident.id, analysis_db_time=self.store.database_time(session))
            if (not lease or self.analysis_expired(session, data)
                    or lease['analysis_db_until'] <= self.store.database_time(session)):
                self.stop(session, incident, 'evaluation_stopped')
            else:
                self.data(incident, 'evaluation_analysis_db_until', lease['analysis_db_until'])
            return self.serialize(incident)

    @contextmanager
    def authority_transaction(self):
        from ..evaluation_application import EvaluationAuthorityUnavailable

        try:
            with self.store.transaction() as session:
                yield session
        except EvaluationAuthorityUnavailable as exc:
            # Roll back the interrupted operation before recording the failure. Existing
            # reconciliation and terminal states must keep their original outcome.
            with self.store.transaction() as session:
                incident = self.get(session, exc.app_id)
                if incident.state not in ('completed', 'failed', 'handoff', 'reconciliation_required'):
                    if (incident.state in ('analysis_queued', 'analyzing')
                            and self.analysis_expired(session, incident.document['data'])):
                        self.stop(session, incident, 'evaluation_stopped')
                    else:
                        self.stop(session, incident, exc.detail['code'], exception=exc.detail['exception'])
                    for job in session.scalars(select(Job).where(
                            Job.incident_id == incident.id, Job.status == 'queued', Job.kind != 'reconcile')):
                        self.cancel_job(session, job)
            raise

    def create_linked(self, request, actor, *, origin, application_id=None, request_sha256=None, mixed_required=False,
                      evaluation_origin=False, core_evidence=None):
        """Create exactly one code-action execution for the durable core reservation.

        The core owns authorization/eligibility. This method owns atomic idempotence under
        the Application mutex. Existing unrelated documents are never rebound or merged.
        `mixed_required` is derived by the core from the verified root cause (code+infra), never from a client.
        """
        import re
        self.require_store()
        required = {'installation_id', 'incident_id', 'action_id', 'request_sha256'}
        if (not isinstance(origin, dict) or set(origin) != required or
            not isinstance(origin['installation_id'], str) or not origin['installation_id'] or
            len(origin['installation_id']) > 128 or type(origin['incident_id']) is not int or origin['incident_id'] < 1 or
            not isinstance(origin['action_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', origin['action_id']) or
            not re.fullmatch(r'[a-f0-9]{64}', str(origin['request_sha256']))):
            fail(422, 'unified_origin_invalid')
        expected_id = sha({key: origin[key] for key in ('installation_id', 'incident_id', 'action_id')})
        if application_id is not None and application_id != expected_id:
            fail(409, 'unified_application_id_conflict')
        if request_sha256 is not None and request_sha256 != origin['request_sha256']:
            fail(409, 'unified_request_conflict')
        self.validate_intake(request)
        request_data = request.model_dump(mode='json')
        if request_data.get('source_image') is None:
            request_data.pop('source_image', None)
        request_fingerprint = sha(request_data)
        with self.store.transaction() as session:
            existing = session.get(Incident, expected_id)
            if existing is not None:
                data = existing.document.get('data', {})
                if (data.get('unified_origin') != origin or
                    data.get('unified_request_fingerprint') != request_fingerprint or
                    bool(data.get('mixed_required')) != bool(mixed_required)):
                    fail(409, 'unified_request_conflict')
                if evaluation_origin and not data.get('evaluation_origin'):
                    self.data(existing, 'evaluation_origin', True)
                return self.serialize(existing)
            now = self.clock()
            incident = Incident(id=expected_id, created_at=now, state='detected', document={
                'environment': request.environment, 'service': request.service,
                'system': self.catalog.services[request.service], 'reason': scrub(request.reason),
                'stages': [], 'error': None, 'data': {'catalog_sha256': self.catalog.sha256,
                    'unified_origin': copy.deepcopy(origin), 'unified_request_fingerprint': request_fingerprint,
                    **({'expected_source_image': request.source_image} if request.source_image else {}),
                    **({'mixed_required': True} if mixed_required is True else {}),
                    **({'evaluation_origin': True} if evaluation_origin is True else {})}})
            floor = now - 900
            if evaluation_origin:
                from ..evaluation_application import EvaluationAuthorityUnavailable, application_authority
                # Stop can overtake intake after Core reserves the deterministic child ID.
                if session.scalar(select(Event.id).where(Event.incident_id == expected_id,
                                                         Event.kind == 'evaluation_analysis_revoked').limit(1)):
                    fail(409, 'evaluation_write_refused')
                try:
                    lease = application_authority(incident.document, expected_id)
                except EvaluationAuthorityUnavailable as exc:
                    session.add(incident)
                    self.stop(session, incident, exc.detail['code'], exception=exc.detail['exception'])
                    return self.serialize(incident)
                if not lease:
                    fail(409, 'evaluation_write_refused')
                if stamp := lease.get('evaluation_fixture_created_at'):
                    floor = max(floor, datetime.fromisoformat(stamp).timestamp())
            session.add(incident)
            if core_evidence:
                self.data(incident, 'core_evidence', core_evidence)
            if request.signal is not None:
                signal = scrub(request.signal.model_dump(mode='json'))
                signal['sample'] = signal['sample'][:2000]
                signal['sha256'] = text_sha(signal['sample'])
                self.data(incident, 'signal', signal)
            self.event(session, incident, 'detected', {'actor': actor['subject'], 'origin': origin})
            self.transition(session, incident, 'collecting')
            self.enqueue(session, incident, 'collect', {'environment': request.environment, 'service': request.service,
                'since': datetime.fromtimestamp(floor, timezone.utc).isoformat().replace('+00:00', 'Z'),
                'catalog_sha256': self.catalog.sha256})
            return self.serialize(incident)

    def get(self, session, incident_id):
        incident = session.get(Incident, incident_id)
        if incident is None:
            fail(404, 'incident_not_found', '사건을 찾을 수 없습니다.')
        return incident

    def serialize(self, incident):
        doc = copy.deepcopy(incident.document)
        if (incident.state in ('awaiting_user_test','awaiting_prd_approval','completed') and
            (doc.get('error') or {}).get('code') == 'write_outcome_unresolved' and
            (doc.get('data', {}).get('release', {}).get('stage_results', {}).get('dev') or {}).get('verified') is True):
            doc['error'] = None
            doc.pop('handoff_classification', None)
        return {'id': incident.id, 'state': incident.state, 'created_at': incident.created_at, **doc}

    def detail(self, incident_id):
        self.require_store()
        # 정돈-02: 조회는 공용 쓰기 잠금 없이 읽고 rollback한다(진행 중 보고·승인 쓰기를 막지 않는다).
        with self.store.read() as session:
            return self.serialize(self.get(session, incident_id))

    def operator_detail(self, incident_id):
        self.require_store()
        with self.store.read() as session:
            from .display_readings import projection
            from .qa_release import application_question
            incident = self.get(session, incident_id)
            result = self.serialize(incident)
            data = result.setdefault("data", {})
            data["display_readings"] = projection(session, incident)
            question = application_question(result, incident.state)
            if question:
                data["application_question"] = question
            else:
                data.pop("application_question", None)
            return result

    LIST_STATE_GROUPS = {
        'automatic': ('source_queued', 'detected', 'collecting', 'source_pinning', 'analysis_queued', 'analyzing', 'patch_proposed',
                      'test_build_queued', 'test_build_passed', 'reconciliation_required',
                      'dev_infra_pending', 'dev_infra_verified', 'qa_queued', 'qa_passed', 'awaiting_recovery',
                      'pr_publishing', 'merge_queued',
                      *(env + suffix for env in ('dev', 'stg', 'prd')
                        for suffix in ('_targets_collecting', '_deploy_queued', '_verifying', '_verified'))),
        'waiting_people': ('awaiting_operator', 'awaiting_user_test', 'awaiting_prd_approval', 'qa_failed', 'recovery_review', 'awaiting_merge'),
        'handoff': ('handoff',),
        'closed': ('completed', 'failed'),
    }

    def list_live_incidents(self, *, limit, offset, as_of):
        """Page the two operational groups under one anchor and one read session."""
        from sqlalchemy import func
        from .summary_storage import read_summary_page

        self.require_store()
        states = self.LIST_STATE_GROUPS['automatic'] + self.LIST_STATE_GROUPS['waiting_people']
        with self.store.read() as session:
            newest = session.scalar(select(func.max(Incident.created_at)))
            anchor = newest if as_of is None or newest is None else min(as_of, newest)
            from .visibility import visible_clause
            scope = [Incident.state.in_(states), visible_clause()]
            if anchor is not None:
                scope.append(Incident.created_at <= anchor)
            total = session.scalar(select(func.count()).select_from(Incident).where(*scope)) or 0
            query = (select(Incident).where(*scope).order_by(Incident.created_at.desc(), Incident.id.desc())
                     .offset(offset).limit(limit))
            rows = read_summary_page(session, query) if total and session.bind.dialect.name == 'postgresql' else None
            if rows is None:
                rows = [self.serialize(row) for row in session.scalars(query)] if total else []
        return {'incidents': rows, 'total': total, 'as_of': anchor, 'live': True}

    def list_incidents(self, *, environment=None, service=None, system=None, state=None, group=None, work=None, search=None,
                       limit=200, offset=0, as_of=None, lower=None, upper=None, summary_only=False):
        """정돈-04: 필터를 DB에서 먼저 적용한 뒤 총건수·페이지를 같은 조건으로 계산한다(최신 200건 고정 아님).

        as_of(첫 페이지의 최신 created_at)를 넘기면 이후 페이지가 새 사건 유입에 밀리지 않는다. 조회 전용 세션."""
        from sqlalchemy import func, or_
        from .qa_release import WORK_STATES
        self.require_store()
        from .visibility import visible_clause
        scope = [visible_clause()]      # environment·service·system·search: the range the user is looking at
        if lower is not None:
            scope.append(Incident.created_at >= lower.timestamp())
        if upper is not None:
            scope.append(Incident.created_at < upper.timestamp())
        for key, value in (('environment', environment), ('service', service), ('system', system)):
            if value:
                scope.append(Incident.document[key].as_string() == value)
        if search and search.strip():
            term = search.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            scope.append(or_(Incident.document['reason'].as_string().ilike(f'%{term}%', escape='\\'),
                             Incident.id.like(f'{term}%', escape='\\')))
        status = []                     # state·group: the choice within that range
        if state:
            status.append(Incident.state == state)
        if group:
            status.append(Incident.state.in_(self.LIST_STATE_GROUPS[group]))
        if work:
            status.append(Incident.state.in_(WORK_STATES[work]))
        with self.store.read() as session:
            newest = session.scalar(select(func.max(Incident.created_at)))
            anchor = newest if as_of is None or newest is None else min(float(as_of), newest)
            pinned = [Incident.created_at <= anchor] if anchor is not None else []
            total = session.scalar(select(func.count()).select_from(Incident).where(*scope, *status, *pinned)) or 0
            query = (select(Incident).where(*scope, *status, *pinned)
                     .order_by(Incident.created_at.desc(), Incident.id.desc()).offset(offset).limit(limit))
            items = None
            if summary_only and session.bind.dialect.name == 'postgresql':
                from .summary_storage import read_summary_page
                items = read_summary_page(session, query)
            if items is None:
                items = [self.serialize(row) for row in session.scalars(query)]
            # 상태 분포는 상태·묶음 선택만 빼고 같은 범위로 센다(선택지별 결과 수 안내용).
            by_state = dict(session.execute(select(Incident.state, func.count()).where(*scope, *pinned)
                                            .group_by(Incident.state)).all())
            newer = (session.scalar(select(func.count()).select_from(Incident).where(Incident.created_at > anchor,
                                                                                     visible_clause())) or 0
                     if anchor is not None else 0)
        groups = {name: sum(by_state.get(s, 0) for s in members) for name, members in self.LIST_STATE_GROUPS.items()}
        by_work = {name: sum(by_state.get(s, 0) for s in members) for name, members in WORK_STATES.items()}
        return {'incidents': items, 'total': total, 'limit': limit, 'offset': offset, 'as_of': anchor,
                'newer_since_as_of': newer, 'by_state': by_state, 'by_group': groups, 'by_work': by_work,
                'filters': {'environment': environment or None, 'service': service or None, 'system': system or None,
                            'state': state or None, 'group': group or None, 'work': work or None,
                            'search': (search or '').strip() or None}}

    def events(self, incident_id, after=0):
        self.require_store()
        with self.store.read() as session:
            self.get(session, incident_id)
            rows = session.scalars(select(Event).where(Event.incident_id == incident_id, Event.id > after).order_by(Event.id).limit(500))
            return [{'id': row.id, 'incident_id': incident_id, 'occurred_at': row.occurred_at,
                     'kind': row.kind, 'data': row.document} for row in rows]

    def expire(self, session):
        from ..remediation_plans import safe_mode
        from . import current_version
        current_version.expire(self, session)
        evidence_inquiry.expire(self, session)
        for job in list(session.scalars(select(Job).where(Job.status == 'leased', Job.lease_until <= self.clock()))):
            incident = self.get(session, job.incident_id)
            evaluation = incident.document.get('data', {}).get('evaluation_origin')
            if evaluation and job.kind in ('deploy', 'verify'):
                if self.runner_decision_recorded(session, job, 'runner_write_authorized'):
                    self.preserve_unknown_write(session, incident, job, 'evaluation_write_lease_expired')
                else:
                    self.cancel_job(session, job)
            elif job.kind == 'deploy':
                self.preserve_unknown_write(session, incident, job, 'write_lease_expired')
            elif job.kind in PR_JOB_STATES and job.payload.get('reconcile_only') is not True:
                self.preserve_pr_write(session, incident, job, 'write_lease_expired')
            elif (job.kind == 'verify' and guarded_runner_write(job)
                  and (safe_mode() or self.runner_decision_recorded(session, job, 'runner_safe_mode_renewal_refused'))):
                self.cancel_job(session, job)
                if self.job_phase_valid(incident, job):
                    deploy = session.scalar(select(Job).where(Job.incident_id == job.incident_id, Job.kind == 'deploy',
                        Job.idempotency_key == job.payload.get('idempotency_key')))
                    if deploy is None:
                        self.stop(session, incident, 'safe_mode_verify_reconciliation_unavailable')
                    else:
                        self.preserve_unknown_write(session, incident, deploy, 'safe_mode_verify_lease_expired')
            else:
                if job.kind == 'qa':
                    discard_pending(session, job.id)
                job.status = 'queued'
                # A queued evaluation build may still owe a transport finish under this lease.
                if not (evaluation and job.kind == 'test_build'):
                    job.lease_hash = None

    def cancel_job(self, session, job):
        if job.kind == 'qa':
            discard_pending(session, job.id)
        job.status = 'cancelled'

    def preserve_unknown_write(self, session, incident, job, reason):
        """실행 중일 수 있는 deploy는 취소·미실행으로 바꾸지 않고 원래 job·대상 잠금을 유지한 채 read-only 조정만 배정한다."""
        job.status = 'reconciliation_required'
        self.transition(session, incident, 'reconciliation_required', {'job_id': job.id, 'reason': reason})
        self.enqueue(session, incident, 'reconcile', {'original_job_id': job.id, 'original_kind': job.kind,
            'original_payload': job.payload, 'idempotency_key': job.idempotency_key,
            'confirm_metadata_only': job.payload.get('stage') == 'dev'
            and not incident.document.get('data', {}).get('evaluation_origin')})

    def revoke_write_authorization(self, session, incident, job):
        """claim 이후 승인·시험 만료/권한 회수/지문 변경. 새 쓰기 허가를 멈추고 승격은 무효화하되 쓰기 사실은 reconcile로 확인한다."""
        reason = 'write_authorization_revoked'
        release = copy.deepcopy(incident.document['data'].get('release'))
        if release:
            release['valid'] = False
            release['invalidation_reason'] = reason
            for key in ('user_test', 'approval'):
                if release.get(key):
                    release[key]['invalidated'] = True
            self.data(incident, 'release', release)
        document = copy.deepcopy(incident.document)
        document['error'] = {'code': reason, 'message_ko': '배포 실행 중 승인·시험·권한·대상 지문이 무효가 되어 실제 쓰기 결과의 재확인이 필요합니다.'}
        incident.document = document
        self.preserve_unknown_write(session, incident, job, reason)

    def requires_runner_roles(self, document, job_kind=None):
        data = document.get('data', {})
        release = data.get('release')
        if (self.settings.unified_mode or data.get('unified_origin') or job_kind in ('qa', 'recovery', 'current_version_check')
                or self.qa_protocol(release)):
            return True
        if any(self.qa_protocol(row.get('release')) for row in data.get('rounds') or []):
            return True
        # A standalone upgrade can host v2 and v3 concurrently. Keep an existing release's protocol.
        return not release and self.settings.qa_required

    def job_phase_valid(self, incident, job):
        if job.kind in PR_JOB_STATES:
            return self.pr_job_current(incident, job)
        if job.kind == 'current_version_check':
            from .current_version import same_context
            return same_context(incident, job) and job.payload['deadline'] > self.clock()
        if job.kind == 'collect' and job.payload.get('purpose') == evidence_inquiry.PURPOSE:
            inquiry = incident.document.get('data', {}).get('evidence_inquiry') or {}
            return (incident.state == 'collecting' and job.id == inquiry.get('job_id')
                    and inquiry.get('state') == 'waiting' and inquiry.get('deadline', 0) > self.clock())
        if not self.requires_runner_roles(incident.document, job.kind):
            return True  # preserve historical standalone behavior
        if job.kind == 'collect':
            expected = (job.payload.get('environment', '') + '_targets_collecting'
                        if job.payload.get('purpose') == 'release_target' else 'collecting')
        elif job.kind == 'deploy':
            expected = job.payload.get('stage', '') + '_deploy_queued'
        elif job.kind == 'verify':
            expected = job.payload.get('stage', '') + '_verifying'
        else:
            expected = {'source': 'source_pinning', 'test_build': 'test_build_queued',
                        'reconcile': 'reconciliation_required', 'qa': 'qa_queued',
                        'recovery': 'awaiting_recovery'}.get(job.kind)
        return expected is not None and incident.state == expected

    def lease_violation(self, session, job, *, verify_deploy=False):
        """heartbeat/결과 보고 직전 재검증. 상태 변경은 호출자가 커밋한 뒤 409로 응답한다."""
        self.expire(session)
        if job.status != 'leased':
            return 'job_lease_expired'
        incident = self.get(session, job.incident_id)
        pr_write = job.kind in PR_JOB_STATES and job.payload.get('reconcile_only') is not True
        if not self.job_phase_valid(incident, job):
            if job.kind == 'deploy':
                self.preserve_unknown_write(session, incident, job, 'write_phase_changed')
            elif (job.kind == 'verify' and incident.document.get('data', {}).get('evaluation_origin')
                  and self.runner_decision_recorded(session, job, 'runner_write_authorized')):
                self.preserve_unknown_write(session, incident, job, 'write_phase_changed')
            elif pr_write:
                self.preserve_pr_write(session, incident, job, 'write_phase_changed')
            else:
                self.cancel_job(session, job)
                self.event(session, incident, 'job_cancelled', {'job_id': job.id, 'reason': 'incident_phase_changed'})
            return 'job_state_conflict'
        if job.kind == 'deploy' and verify_deploy and not self.deployment_authorized(incident, job):
            self.revoke_write_authorization(session, incident, job)
            return 'job_authorization_revoked'
        if pr_write and not self.pr_write_authorized(incident, job):
            self.preserve_pr_write(session, incident, job, 'write_authorization_revoked')
            return 'job_authorization_revoked'
        return None

    RUNNER_OBSERVATION_IDS = {None: 1, 'source': 2, 'cluster': 3, 'qa': 4}

    def runner_recent(self, role=None):
        if role is None and (self.settings.unified_mode or self.settings.qa_required):
            return self.runner_recent('source') and self.runner_recent('cluster') and self.runner_recent('qa')
        if role not in self.RUNNER_OBSERVATION_IDS or not self.store.ready():
            return False
        with self.store.read() as session:
            pulse = session.get(RunnerObservation, self.RUNNER_OBSERVATION_IDS[role])
            recent = bool(pulse and 0 <= self.clock() - pulse.last_claim_at <= self.settings.lease_seconds * 2)
            if recent or role is None:
                return recent
            # A long build's authenticated heartbeats can keep its lease alive without a new claim.
            return session.scalar(select(Job.id).where(Job.status == 'leased', Job.kind.in_(self.RUNNER_KINDS[role]),
                Job.lease_until > self.clock(), Job.worker_id.like('subject:%')).limit(1)) is not None

    def runner_status_for_incident(self, incident_id):
        """Read-only connection observation for the next actual external job's role.

        A cluster poll must not make an offline source runner look connected. Model
        analysis and human gates do not require an external runner at that moment.
        """
        self.require_store()
        result = {'observed': None, 'role': None, 'last_claim_at': None, 'lease_expires_at': None}
        with self.store.read() as session:
            incident = self.get(session, incident_id)
            jobs = session.scalars(select(Job).where(Job.incident_id == incident_id,
                Job.status.in_(['queued', 'leased'])).order_by(Job.created_at, Job.id))
            job = next((row for row in jobs if self.job_phase_valid(incident, row)), None)
            if job is None:
                return result
            role = next(name for name, kinds in self.RUNNER_KINDS.items() if job.kind in kinds)
            pulse = session.get(RunnerObservation, self.RUNNER_OBSERVATION_IDS[role])
            recent = bool(pulse and 0 <= self.clock() - pulse.last_claim_at <= self.settings.lease_seconds * 2)
            bound = (job.worker_id or '').startswith('subject:')
            lease = job.lease_until if job.status == 'leased' and (bound or not self.requires_runner_roles(incident.document, job.kind)) else None
            result.update(role=role, last_claim_at=pulse.last_claim_at if pulse else None,
                          lease_expires_at=lease, observed=recent or bool(lease and lease > self.clock()))
            return result

    MODEL_FAILURE_CODES = ('model_unconfigured', 'model_transport_failed', 'model_output_invalid',
                           'model_app_preamble_unavailable', 'model_timeout', 'analysis_internal_error')

    def model_status(self, configured):
        """정돈-07: '구성됨'과 '호출 성공 관측'을 분리한다. 저장된 역할 완료·모델 실패 이벤트만 읽는다(모델 호출 없음).

        state: unconfigured / configured_unverified(성공 기록 없음) / recent_success / recent_failure(마지막 기록이 실패)."""
        from sqlalchemy import func
        with self.store.read() as session:
            success = session.scalar(select(func.max(Event.occurred_at)).where(Event.kind == 'role_completed'))
            failure_at, failure_code = None, None
            for row in session.scalars(select(Event).where(Event.kind.in_(['handoff', 'failed']))
                                       .order_by(Event.id.desc()).limit(200)):
                code = (row.document or {}).get('code')
                if code in self.MODEL_FAILURE_CODES:
                    failure_at, failure_code = row.occurred_at, code
                    break
        if failure_at is not None and (success is None or failure_at > success):
            state = 'recent_failure'
        elif success is not None:
            state = 'recent_success'
        else:
            state = 'configured_unverified' if configured else 'unconfigured'
        return {'state': state, 'configured': bool(configured), 'last_success_at': success,
                'last_failure_at': failure_at, 'last_failure_code': failure_code}

    def waiting_people(self):
        """사람의 시험·승인을 기다리는 사건 수(자동 진행과 구분). 조회 전용."""
        from sqlalchemy import func
        from .visibility import visible_clause
        with self.store.read() as session:
            rows = dict(session.execute(select(Incident.state, func.count())
                                        .where(Incident.state.in_(self.LIST_STATE_GROUPS['waiting_people']),
                                               visible_clause())
                                        .group_by(Incident.state)).all())
        return {'awaiting_user_test': rows.get('awaiting_user_test', 0),
                'awaiting_prd_approval': rows.get('awaiting_prd_approval', 0)}

    # publish_pr / merge_pr: repository policy v2 only, with the source host's own repository login.
    RUNNER_KINDS = {'source': frozenset({'source', 'test_build', 'publish_pr', 'merge_pr'}),
                    'cluster': frozenset({'collect', 'deploy', 'verify', 'reconcile', 'recovery', 'current_version_check'}),
                    # Browser QA reads the registered dev UI only. It has no cluster write or repository identity.
                    'qa': frozenset({'qa'})}

    def runner_kinds(self, actor, *, linked=False):
        role = (actor or {}).get('runner_role')
        if role in self.RUNNER_KINDS:
            return self.RUNNER_KINDS[role]
        if self.settings.unified_mode or linked:
            fail(403, 'runner_role_separation_required')
        return frozenset({'collect', 'source', 'test_build', 'deploy', 'verify', 'reconcile'})

    def runner_lease(self, session, job, actor):
        """Principal binding survives stolen lease tokens and spoofed worker labels."""
        if job is None:
            fail(404, 'job_not_found')
        # Bound jobs are recognizable without schema changes to historical application_jobs.
        if (job.worker_id or '').startswith('subject:'):
            if not actor or job.worker_id != 'subject:' + sha(actor.get('subject')):
                fail(403, 'runner_job_subject_conflict')
            if job.kind not in self.runner_kinds(actor, linked=True):
                fail(403, 'runner_job_kind_forbidden')
        elif self.requires_runner_roles(self.get(session, job.incident_id).document, job.kind):
            # An old unbound lease cannot provide proof of role or subject for v3, even with its token.
            fail(403, 'runner_legacy_lease_forbidden')
        elif job.kind not in self.runner_kinds(actor):
            fail(403, 'runner_job_kind_forbidden')

    def claim(self, request, actor=None):
        self.require_store()
        allowed = set(request.capabilities) & self.runner_kinds(actor)
        response = self.claim_with_observation(request, actor, allowed)
        if isinstance(response, dict):
            return response
        job_id, scope, document = response
        observed = self.observe_prd_gate(document)
        return self.claim_with_observation(request, actor, allowed, (job_id, scope, observed))

    def claim_with_observation(self, request, actor, allowed, observation=None):
        from ..remediation_plans import safe_mode
        from ..evaluation_application import application_authority

        with self.authority_transaction() as session:
            safe = safe_mode()
            observation_id = self.RUNNER_OBSERVATION_IDS[(actor or {}).get('runner_role')]
            pulse = session.get(RunnerObservation, observation_id)
            if pulse is None:
                session.add(RunnerObservation(id=observation_id, last_claim_at=self.clock()))
            else:
                pulse.last_claim_at = self.clock()
            self.expire(session)
            self.resume_release_jobs(session)
            session.flush()
            job = None
            for candidate in session.scalars(select(Job).where(Job.status == 'queued', Job.kind.in_(allowed))
                                             .order_by(Job.created_at, Job.id)):
                not_before = (candidate.payload or {}).get('not_before')
                if type(not_before) in (int, float) and not_before > self.clock():
                    continue
                owner = self.get(session, candidate.incident_id)
                if (owner.document.get('data', {}).get('evaluation_origin')
                        and candidate.kind in ('test_build', 'deploy', 'verify', 'reconcile')
                        and not getattr(request, 'evaluation_dispatch_fence', False)):
                    continue
                if candidate.kind != 'reconcile':
                    authority = application_authority(owner.document, owner.id)
                    if not authority or (isinstance(authority, dict) and authority.get('application_dispatch')
                                         and candidate.kind in ('test_build', 'deploy', 'verify')):
                        continue
                if candidate.kind != 'reconcile' and candidate.kind not in PR_JOB_STATES and any(self.environment_paused(env) for env in (
                        owner.document.get('environment'), candidate.payload.get('environment'), candidate.payload.get('stage'))):
                    continue
                if self.requires_runner_roles(owner.document, candidate.kind) and not (actor or {}).get('runner_role'):
                    continue
                if (candidate.kind in PR_JOB_STATES and candidate.payload.get('reconcile_only') is not True
                        and candidate.fence > 0):
                    self.preserve_pr_write(session, owner, candidate, 'previous_write_lease')
                    continue
                if safe and guarded_runner_write(candidate):
                    # Skip queued writes before selecting a candidate for a remote prd gate check.
                    self.record_runner_decision(session, owner, candidate, 'runner_safe_mode_claim_blocked')
                    continue
                if not self.job_phase_valid(owner, candidate):
                    self.cancel_job(session, candidate)
                    self.event(session, owner, 'job_cancelled', {'job_id': candidate.id, 'reason': 'incident_phase_changed'})
                    continue
                if candidate.kind == 'deploy' and self.release_target_quarantined(
                        owner.document, candidate.payload.get('targets', [])):
                    continue
                if candidate.kind == 'merge_pr' and candidate.payload.get('reconcile_only') is not True:
                    approval = owner.document['data']['release'].get('approval') or {}
                    if self.clock() < merge_window_start(approval) < approval.get('expires_at', 0):
                        continue
                if (candidate.kind in PR_JOB_STATES and candidate.payload.get('reconcile_only') is not True
                        and not self.pr_write_authorized(owner, candidate)):
                    self.cancel_job(session, candidate)
                    self.event(session, owner, 'job_cancelled', {'job_id': candidate.id, 'reason': 'write_authorization_revoked'})
                    self.stop(session, owner, 'write_authorization_revoked')
                    continue
                job = candidate
                break
            if job is None:
                return {'job': None}
            incident = self.get(session, job.incident_id)
            release = incident.document.get('data', {}).get('release') or {}
            target = job.payload.get('stage', job.payload.get('environment'))
            if target == 'stg' or (release and release.get('protocol') not in ACTIVE_RELEASE_PROTOCOLS and job.kind not in ('reconcile', 'current_version_check')):
                self.cancel_job(session, job)
                self.stop(session, incident, 'legacy_release_read_only' if release else 'environment_retired')
                return {'job': None}
            if job.kind == 'deploy':
                if target == 'prd' and self.prd_gate_required(incident.document):
                    scope = self.prd_gate_key(incident)
                    if observation is None:
                        return job.id, copy.deepcopy(scope), copy.deepcopy(incident.document)
                    if observation[:2] != (job.id, scope):
                        return {'job': None}
                    incident.verified_prd_gate = observation[2]
                if not self.deploy_claim_valid(session, incident, job):
                    return {'job': None}
            deadline = self.lease_deadline(session, job)
            if (job.kind in PR_JOB_STATES and job.payload.get('reconcile_only') is not True
                    and deadline <= self.clock()):
                self.cancel_job(session, job)
                self.stop(session, incident, 'write_authorization_revoked')
                return {'job': None}
            token = secrets.token_urlsafe(32)
            worker = ('subject:' + sha(actor['subject'])) if actor and actor.get('runner_role') else request.worker_id
            job.status, job.worker_id, job.lease_hash = 'leased', worker, text_sha(token)
            job.fence += 1
            job.lease_until = deadline
            from .activity import record_contact
            record_contact(session, job, self.clock(), 'claim')
            self.event(session, incident, 'job_claimed', {'job_id': job.id, 'kind': job.kind, 'attempt': job.fence,
                        'expires_at': job.lease_until})
            return {'job': {'id': job.id, 'kind': job.kind, 'incident_id': job.incident_id,
                'evaluation_origin': bool(incident.document.get('data', {}).get('evaluation_origin')),
                'payload': copy.deepcopy(job.payload), 'lease_token': token, 'fencing_token': job.fence,
                'idempotency_key': job.idempotency_key, 'lease_expires_at': job.lease_until}}

    def lease_deadline(self, session, job):
        deadline = self.clock() + self.settings.lease_seconds
        if job.kind == 'current_version_check':
            deadline = min(deadline, job.payload['deadline'])
        if job.kind == 'collect' and job.payload.get('purpose') == evidence_inquiry.PURPOSE:
            inquiry = self.get(session, job.incident_id).document['data']['evidence_inquiry']
            deadline = min(deadline, inquiry['deadline'])
        if job.kind == 'merge_pr' and job.payload.get('reconcile_only') is not True:
            release = self.get(session, job.incident_id).document['data']['release']
            deadline = min(deadline, release['approval']['expires_at'])
        if job.kind == 'deploy' and job.payload.get('stage') == 'prd':
            release = self.get(session, job.incident_id).document['data']['release']
            limits = [release['approval']['expires_at']]
            if not self.qa_protocol(release):
                limits.append(release['user_test']['expires_at'])
            deadline = min(deadline, *limits)
        return deadline

    def lease_check(self, job, request):
        if job is None:
            fail(404, 'job_not_found')
        if job.lease_hash != text_sha(request.lease_token) or job.fence != request.fencing_token:
            fail(409, 'job_fence_conflict')

    def runner_decision_recorded(self, session, job, kind):
        return session.scalar(select(Event.id).where(
            Event.incident_id == job.incident_id, Event.kind == kind,
            Event.document['job_id'].as_string() == job.id,
            Event.document['attempt'].as_integer() == job.fence).limit(1)) is not None

    def record_runner_decision(self, session, incident, job, kind):
        if not self.runner_decision_recorded(session, job, kind):
            self.event(session, incident, kind, {'job_id': job.id, 'kind': job.kind, 'attempt': job.fence})

    def safe_mode_withdraws_lease(self, session, job):
        return (guarded_runner_write(job) and job.status == 'leased' and job.lease_until > self.clock()
                and not self.runner_decision_recorded(session, job, 'runner_write_authorized'))

    def heartbeat(self, job_id, request, actor=None):
        from ..remediation_plans import safe_mode
        from ..evaluation_application import application_authority, dispatch_permit, finish_dispatch

        self.require_store()
        observation = self.lease_observation(job_id, request, actor)
        with self.authority_transaction() as session:
            job = session.get(Job, job_id)
            self.runner_lease(session, job, actor)
            self.lease_check(job, request)
            incident = self.get(session, job.incident_id)
            evaluation = bool(incident.document.get('data', {}).get('evaluation_origin'))
            dispatch_id = getattr(request, 'dispatch_id', None)
            if getattr(request, 'finish_dispatch', False):
                if not evaluation or not dispatch_id:
                    fail(409, 'evaluation_write_refused')
                may_open = job.status == 'leased' and job.lease_until > self.clock() and self.job_phase_valid(incident, job)
                finish_dispatch(incident.document, job, request, may_open=may_open)
                return {'job_id': job.id, 'fencing_token': job.fence, 'lease_expires_at': job.lease_until,
                        'finished_dispatch': dispatch_id}
            safe = safe_mode()
            write_target = getattr(request, 'write_target', None)
            start_write = getattr(request, 'start_write', False) or write_target is not None
            guarded = guarded_runner_write(job) or evaluation and job.kind in ('deploy', 'verify')
            build_write = job.kind == 'test_build' and write_target is None and not safe
            authority = None
            if evaluation and start_write and (write_target is not None or build_write):
                authority = application_authority(incident.document, incident.id, change=write_target, job=job)
            if (evaluation and start_write and not authority) or (dispatch_id and not authority):
                code = 'evaluation_write_refused'
            elif safe and self.safe_mode_withdraws_lease(session, job):
                self.record_runner_decision(session, incident, job, 'runner_safe_mode_renewal_refused')
                code = 'safe_mode'
            else:
                self.apply_deploy_observation(incident, observation)
                code = self.lease_violation(session, job, verify_deploy=True)
            if code is None:
                deadline = self.lease_deadline(session, job)
                if (job.kind in PR_JOB_STATES and job.payload.get('reconcile_only') is not True
                        and deadline <= self.clock()):
                    self.preserve_pr_write(session, incident, job, 'write_lease_expired')
                    code = 'job_lease_expired'
                else:
                    write_deadline = min(deadline, authority['application_write_deadline']) if authority else deadline
                    if dispatch_id:
                        write_deadline = dispatch_permit(incident.document, incident.id, job, request, write_deadline)
                        if write_deadline is None:
                            fail(409, 'evaluation_write_refused')
                    job.lease_until = deadline
                    if guarded and safe:
                        self.record_runner_decision(session, incident, job, 'runner_safe_mode_in_flight_renewed')
                    elif guarded and start_write and (not evaluation or dispatch_id):
                        # The runner requests this at the synchronous guard immediately before dispatch.
                        self.record_runner_decision(session, incident, job, 'runner_write_authorized')
                    from .activity import record_contact
                    record_contact(session, job, self.clock(), 'heartbeat')
                    return {'job_id': job.id, 'fencing_token': job.fence, 'lease_expires_at': write_deadline}
        # 보존 전이를 커밋한 뒤 거부한다(트랜잭션 안에서 실패하면 전이가 롤백된다).
        fail(409, code)

    def report(self, job_id, request, actor=None):
        self.require_store()
        observation = self.lease_observation(job_id, request, actor, request.result)
        with self.authority_transaction() as session:
            job = session.get(Job, job_id)
            self.runner_lease(session, job, actor)
            self.lease_check(job, request)
            result_hash = sha(request.result)
            if job.result_hash is not None:
                if job.result_hash != result_hash:
                    fail(409, 'job_result_conflict')
                return job.receipt
            incident = self.get(session, job.incident_id)
            self.apply_deploy_observation(incident, observation)
            code = self.lease_violation(session, job, verify_deploy=True)
            if job.kind == 'merge_pr' and code is None and (observation is None or observation[0] != self.prd_gate_key(incident)):
                if job.payload.get('reconcile_only') is not True:
                    self.preserve_pr_write(session, incident, job, 'write_phase_changed')
                code = 'job_state_conflict'
            if code is not None:
                # 거부한 보고의 주장은 사실로 반영하지 않고 지문과 선언 결과만 남긴다. reconcile이 실제 상태를 재조회한다.
                outcome = request.result.get('write_outcome')
                self.event(session, self.get(session, job.incident_id), 'job_report_rejected', {
                    'job_id': job.id, 'kind': job.kind, 'code': code, 'result_sha256': result_hash,
                    'claimed_write_outcome': outcome if outcome in ('written', 'not_written', 'unknown') else None})
            else:
                # Source integrity is checked on the original report before data() sanitizes it.
                result = request.result if job.kind == 'source' else scrub(request.result)
                if job.kind == 'merge_pr':
                    self.merge_result(session, incident, job, result, observation[1])
                elif (job.kind == 'publish_pr' and result.get('write_outcome') == 'unknown'
                      and job.payload.get('reconcile_only') is not True):
                    self.preserve_pr_write(session, incident, job, 'publication_outcome_unknown')
                else:
                    if job.kind == 'qa' and observation is not None and observation[0] == self.prd_gate_key(incident):
                        incident.verified_pr_policy = observation[1]
                    self.apply_result(session, incident, job, result)
                    if (job.kind == 'source' and incident.state == 'analysis_queued'
                            and incident.document['data'].get('evaluation_remedy')):
                        from ..eval_remedy import queue_reference_build
                        queue_reference_build(self, session, incident)
                if job.kind == 'deploy' and result.get('write_outcome') == 'unknown':
                    job.status = 'reconciliation_required'
                elif job.status != 'reconciliation_required':
                    job.status = 'completed'
                job.result_hash = result_hash
                job.receipt = {'job_id': job.id, 'incident_id': incident.id, 'result_sha256': result_hash,
                               'state': incident.state, 'accepted_at': self.clock()}
                reported = {'job_id': job.id, 'kind': job.kind, 'attempt': job.fence, 'result_sha256': result_hash}
                if job.kind == 'test_build':
                    from .activity import test_observations
                    record = incident.document['data'].get('test_build') or {}
                    if record.get('job_id') == job.id:
                        reported.update(test_observations(record))
                self.event(session, incident, 'job_reported', reported)
                # Operator supplements that arrived during this job apply now, at a completed boundary.
                self.apply_pending_supplements(session, incident)
                job.receipt['state'] = incident.state
                return job.receipt
        fail(409, code)

    def lease_observation(self, job_id, request, actor, result=None):
        """Capture the authenticated lease context, then do remote reads outside the write mutex."""
        from ..remediation_plans import safe_mode

        with self.store.read() as session:
            job = session.get(Job, job_id)
            self.runner_lease(session, job, actor)
            self.lease_check(job, request)
            if job.result_hash is not None or job.status != 'leased' or job.lease_until <= self.clock():
                return None
            if result is None and safe_mode() and self.safe_mode_withdraws_lease(session, job):
                # Heartbeat records the refusal under the write mutex before returning 409.
                return None
            incident = self.get(session, job.incident_id)
            if not self.job_phase_valid(incident, job):
                return None
            kind = job.kind
            prd = kind == 'deploy' and job.payload.get('stage') == 'prd' and self.prd_gate_required(incident.document)
            if not prd and not (result is not None and kind in ('qa', 'merge_pr')):
                return None
            scope = copy.deepcopy(self.prd_gate_key(incident))
            document = copy.deepcopy(incident.document)
            read_only = job.payload.get('reconcile_only') is True
            merge_payload = copy.deepcopy(self.pr_payload(job)) if kind == 'merge_pr' else None
        if prd:
            return scope, self.observe_prd_gate(document)
        if kind == 'merge_pr':
            return scope, self.observe_merge_result(document, merge_payload, scrub(result), read_only=read_only)
        return scope, self.observe_pr_policy(document) if result.get('ok') is True else None

    def apply_deploy_observation(self, incident, observation):
        if observation is not None and type(observation[1]) is bool and observation[0] == self.prd_gate_key(incident):
            incident.verified_prd_gate = observation[1]

    def apply_result(self, session, incident, job, result):
        if job.kind == 'current_version_check':
            from .current_version import accept
            return accept(self, session, incident, job, result)
        if job.kind == 'collect' and job.payload.get('purpose') == 'release_target':
            return self.collect_release_result(session, incident, job, result)
        if job.kind == 'test_build':
            return self.test_build_result(session, incident, job, result)
        if job.kind == 'deploy':
            return self.deploy_result(session, incident, job, result)
        if job.kind == 'verify':
            return self.verify_result(session, incident, job, result)
        if job.kind == 'reconcile':
            return self.reconcile_result(session, incident, job, result)
        if job.kind == 'qa':
            return self.qa_result(session, incident, job, result)
        if job.kind == 'recovery':
            return self.recovery_result(session, incident, job, result)
        if job.kind == 'publish_pr':
            return self.pr_result(session, incident, job, result)
        if job.kind == 'collect':
            if result.get('ok') is not True:
                if job.payload.get('purpose') == evidence_inquiry.PURPOSE:
                    inquiry = incident.document['data']['evidence_inquiry']
                    return evidence_inquiry.finish(self, session, incident, inquiry, [], '추가 수집에 실패해 원인 후보를 구별할 수 없습니다.')
                return self.stop(session, incident, 'collect_failed', 'failed')
            try:
                target = Target.model_validate(result['target']).model_dump()
            except (ValidationError, KeyError):
                return self.stop(session, incident, 'collect_target_invalid')
            doc = incident.document
            if ((target['environment'], target['service'], target['system']) != (doc['environment'], doc['service'], doc['system'])
                or target['container'] != container_name(self.catalog.profiles[doc['service']])):
                return self.stop(session, incident, 'collect_target_mismatch')
            previous = doc['data'].get('collection')
            recollecting = bool(previous and doc['data'].get('round_request'))
            reviewing = job.payload.get('purpose') == evidence_inquiry.PURPOSE
            if 'logs' not in result or 'evidence' not in result or not result.get('observed_at'):
                if not (reviewing or recollecting):
                    return open_application_question(self, session, incident, 'collect_evidence_missing')
                return self.stop(session, incident, 'collect_evidence_missing')
            if (reviewing or recollecting) and not result['evidence']:
                return self.stop(session, incident, 'collect_evidence_missing')
            expected_image = doc['data'].get('expected_source_image')
            if expected_image:
                repository = self.catalog.profiles[doc['service']]['image_repository']
                if not same_manifest(target.get('image'), expected_image, repository):
                    return self.stop(session, incident, 'source_image_mismatch')
            allowed_services = {doc['service'], *self.catalog.dependencies.get(doc['service'], {}).values()}
            raw_logs, raw_evidence = result['logs'], result['evidence']
            if not isinstance(raw_logs, list) or not isinstance(raw_evidence, list):
                return self.stop(session, incident, 'collect_evidence_invalid')
            for row in raw_logs + raw_evidence:
                if (not isinstance(row, dict) or not isinstance(row.get('service'), str) or
                    row['service'] not in allowed_services or row.get('environment') != doc['environment'] or
                    not isinstance(row.get('text'), str) or not row['text']):
                    return self.stop(session, incident, 'collect_evidence_scope_invalid')
            logs = [{k: row[k] for k in ('service', 'environment', 'observed_at', 'text') if k in row}
                    for row in raw_logs]
            evidence = [{k: row[k] for k in ('id', 'service', 'environment', 'observed_at', 'source', 'text', 'quality') if k in row}
                        for row in raw_evidence]
            for row in logs + evidence:
                if len(row['text']) > 2000:
                    row['text'] = row['text'][:2000]
                    if row.get('quality') == 'observed':
                        row['quality'] = 'truncated'
            if reviewing:
                return evidence_inquiry.accept(self, session, incident, job, target, logs, evidence, result['observed_at'])
            if recollecting and not logs and not any(
                    row['service'] == doc['service'] and row.get('source') == 'deployment'
                    and row.get('quality') in ('observed', 'truncated') for row in evidence):
                return self.stop(session, incident, 'collect_evidence_missing')
            log_window = {'since': job.payload['since'], 'log_batches': len(logs)}
            if not recollecting:
                usable_evidence = bool(evidence) if logs else any(
                    row.get('source') in ('deployment', 'rollout', 'k8s_event')
                    and row.get('quality') in ('observed', 'truncated') for row in evidence)
                if not logs:
                    log_window.update(observed_at=result['observed_at'], status='empty')
                if not (usable_evidence or doc['data'].get('core_evidence')):
                    return open_application_question(self, session, incident, 'collect_evidence_missing',
                                                     log_window=log_window)
            self.data(incident, 'collection', {
                'round': doc['data'].get('round', 1), 'target': target, 'logs': logs, 'evidence': evidence,
                'observed_at': result['observed_at'],
                'log_window': log_window,
            })
            if previous:
                # The previous value is already scrubbed. Re-scrubbing the entire history would cap it at 2,000.
                incident.document = {**incident.document, 'data': {**incident.document['data'],
                    'collection_history': [*doc['data'].get('collection_history', []), previous]}}
            self.transition(session, incident, 'source_pinning')
            self.enqueue(session, incident, 'source', {'target': target, 'profile_id': self.catalog.profiles[doc['service']]['id']})
        elif job.kind == 'source':
            source = result.get('source_snapshot') or {}
            target = incident.document['data']['collection']['target']
            profile = self.catalog.profiles[incident.document['service']]
            if result.get('ok') is not True or not isinstance(source, dict) or source.get('provenance_verified') is not True:
                return self.stop(session, incident, 'source_provenance_unverified')
            repository = profile.get('image_repository') or target['image'].partition('@')[0]
            if (not same_manifest(source.get('base_image'), target['image'], repository) or not source.get('id')
                    or source.get('profile_id') != job.payload['profile_id']):
                return self.stop(session, incident, 'source_image_mismatch')
            files = source.get('files')
            hashes = source.get('file_sha256')
            if not isinstance(files, dict) or not files or not isinstance(hashes, dict):
                return self.stop(session, incident, 'source_files_missing')
            if files.keys() != hashes.keys():
                return self.stop(session, incident, 'source_integrity_invalid')
            for path, body in files.items():
                if (not safe_source_path(path) or not isinstance(body, str) or text_sha(body) != hashes.get(path)
                        or sensitive_source_content(path, body)):
                    return self.stop(session, incident, 'source_integrity_invalid')
            services = source.get('affected_services', [])
            if not services or any(service not in self.catalog.services for service in services) or incident.document['service'] not in services:
                return self.stop(session, incident, 'source_affected_services_invalid')
            if set(services) != set(profile['affected_services']):
                return self.stop(session, incident, 'source_affected_services_invalid')
            content = {k: source.get(k) for k in ('base_commit', 'base_image', 'files', 'file_sha256',
                                                  'profile_id', 'affected_services', 'provenance_verified')}
            if 'executable_paths' in source:
                try:
                    content['executable_paths'] = validate_executable_paths(source['executable_paths'], files)
                except ValueError:
                    return self.stop(session, incident, 'source_integrity_invalid')
            # Registered runners use content-addressed snapshots. Isolated fixture profiles can use synthetic IDs.
            if profile.get('image_repository') and source['id'] != sha(content):
                return self.stop(session, incident, 'source_integrity_invalid')
            self.data(incident, 'source_snapshot', {**content, 'id': source['id']})
            self.transition(session, incident, 'analysis_queued')
        else:
            self.stop(session, incident, 'result_stage_unimplemented')
