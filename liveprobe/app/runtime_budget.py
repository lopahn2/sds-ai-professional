"""기존 실행 스냅샷에 사건 전체 예산과 비밀 없는 시도 계층을 저장한다."""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import time
import uuid

from .llm.base import LLMError, Usage

_active = ContextVar('incident_runtime', default=None)
_records = ContextVar('provider_attempt_records', default=None)
_trace = ContextVar('provider_call_trace', default=None)
_errors = ContextVar('provider_attempt_errors', default=None)
_planner_scope = ContextVar('planner_runtime_scope', default=None)


@contextmanager
def planner_scope(iid, plan_id, run_id):
    token = _planner_scope.set((iid, plan_id, run_id))
    try:
        yield
    finally:
        _planner_scope.reset(token)


@contextmanager
def call_trace(logical_call_id, validation_round, errors=None):
    token = _trace.set({'logical_call_id': logical_call_id, 'validation_round': validation_round})
    error_token = _errors.set(errors)
    try:
        yield
    finally:
        _errors.reset(error_token)
        _trace.reset(token)


def record_attempt_error(errors, kind, validation_round, *, account=None, reset_seconds=None):
    entry = {'kind': kind, 'validation_round': validation_round}
    if account is not None:
        entry['account'] = account
    if isinstance(reset_seconds, (int, float)) and 0 < reset_seconds < 86400 * 365:
        entry['reset_at'] = (datetime.now(timezone.utc) + timedelta(seconds=reset_seconds)).isoformat()
    errors.append(entry)


def cost_available(session, cfg, iid):
    from sqlalchemy import select
    from .models import WorkflowRun
    ledger = next((r.snapshot['incident_runtime'] for r in session.scalars(select(WorkflowRun).where(
        WorkflowRun.incident_id == iid).order_by(WorkflowRun.id)) if (r.snapshot or {}).get('incident_runtime')), None)
    limit = cfg.workflows.incident_cost_limit
    if ledger is None:
        ledger = _legacy_accounting(session, cfg, iid)
    return not ledger.get('legacy_unobserved_cost_runs') and ledger.get('charged_usd', 0) + ledger.get('reserved_usd', 0) < limit


def aggregate_usage(values):
    return Usage(**{name: sum(getattr(u, name) for u in values)
                    if values and all(getattr(u, name) is not None for u in values) else None
                    for name in ('input_tokens', 'output_tokens', 'cached_input_tokens', 'reasoning_output_tokens')})


class IncidentRuntime:
    """저장소 행 잠금 아래 예약하며 공급자 호출 동안에는 잠금을 보유하지 않는다."""
    def __init__(self, cfg, storage, *, clock=time.time, max_attempts=None, deadline_s=None):
        self.cfg, self.storage, self.clock = cfg, storage, clock
        policy = cfg.workflows
        self.max_attempts = (max_attempts if max_attempts is not None else
                             policy.incident_max_attempts or 2 * max(policy.max_agent_calls.values()))
        self.deadline_s = (deadline_s if deadline_s is not None else
                           policy.incident_deadline_s or policy.deadline_s)

    def reserve(self, role, prompt, model, timeout, account=None):
        from .runtime_resume import fingerprint
        price = self.cfg.llm.prices.get(model) or {}
        if 'input' not in price or 'output' not in price:
            raise LLMError('budget', '모델 비용 미관측으로 호출 중단')
        projection = ((len(prompt) / 3 + self.cfg.workflows.projected_input_overhead_tokens) * price['input']
                      + self.cfg.workflows.projected_output_tokens * price['output']) / 1e6
        with self.storage() as state:
            if state.get('legacy_unobserved_cost_runs', 0):
                raise LLMError('budget', '과거 호출 비용 미관측으로 사건 예산 확인 필요')
            state.setdefault('started_at', self.clock())
            state.setdefault('trace_id', uuid.uuid4().hex)
            elapsed = max(self.clock() - state['started_at'], state.get('quota_wait_s', 0))
            display_only = state.get('_display_only', False) and role == 'interpreter'
            if display_only:
                # 분석 완료 뒤의 화면 열람은 과거 벽시계 만료가 아니라 누적 예약 시간을 쓴다.
                # 호출·비용 원장과 분석 중 소비 시간은 그대로 유지한다.
                elapsed = max(state.get('analysis_time_s', 0), state.get('quota_wait_s', 0)) + state.get('display_time_s', 0)
            if (state.get('provider_attempts', 0) >= state.get('max_attempts', self.max_attempts)
                    or elapsed + timeout > self.deadline_s
                    or state.get('charged_usd', 0) + state.get('reserved_usd', 0) + projection
                       > self.cfg.workflows.incident_cost_limit):
                raise LLMError('budget', '사건 전체 호출·비용·시간 예산 소진')
            if display_only:
                state['display_time_s'] = state.get('display_time_s', 0) + timeout
            else:
                state['analysis_time_s'] = max(state.get('analysis_time_s', 0), elapsed + timeout)
            state['provider_attempts'] = state.get('provider_attempts', 0) + 1
            state['reserved_usd'] = state.get('reserved_usd', 0) + projection
            span = {'span_id': uuid.uuid4().hex, 'trace_id': state['trace_id'],
                    'parent': 'interpretation' if role == 'interpreter' else 'routing' if role == 'router' else 'analysis',
                    'role': role, 'model': model, 'account': account,
                    'input_sha256': fingerprint({'prompt': prompt, 'model': model}), 'status': 'running',
                    'projected_usd': projection,
                    **(_trace.get() or {'logical_call_id': uuid.uuid4().hex, 'validation_round': 1})}
            state.setdefault('spans', []).append(span)
            return span['span_id'], projection

    def finish(self, span_id, projection, usage, error_kind):
        from .llm import estimate_cost
        with self.storage() as state:
            span = next(s for s in state['spans'] if s['span_id'] == span_id)
            cost = estimate_cost(self.cfg, span['model'], usage)
            state['reserved_usd'] = max(0, state.get('reserved_usd', 0) - projection)
            state['charged_usd'] = state.get('charged_usd', 0) + (projection if cost is None else cost)
            span.update(status='failed' if error_kind else 'succeeded', error_kind=error_kind,
                        input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, cost_usd=cost)
            for name in ('input_tokens', 'output_tokens'):
                value = getattr(usage, name)
                state['known_' + name] = state.get('known_' + name, 0) + (value if value is not None else 0)
                missing = 'missing_' + name
                state[missing] = state.get(missing, 0) + int(value is None)
                state[name] = None if state[missing] else state['known_' + name]

    def wait(self, seconds, *, horizon=None):
        with self.storage() as state:
            state.setdefault('started_at', self.clock())
            state.setdefault('trace_id', uuid.uuid4().hex)
            state.setdefault('provider_attempts', 0)
            elapsed = max(self.clock() - state['started_at'], state.get('quota_wait_s', 0))
            if elapsed + (seconds if horizon is None else horizon) > self.deadline_s:
                raise LLMError('quota_wait', '한도 대기가 사건 시간 예산을 초과함')
            state['quota_wait_s'] = state.get('quota_wait_s', 0) + seconds
            state.setdefault('wait_spans', []).append({'span_id': uuid.uuid4().hex,
                'trace_id': state['trace_id'], 'parent': 'quota_wait', 'wait_s': seconds,
                **(_trace.get() or {})})


def attempt(provider, role, prompt, schema, model, effort, timeout, *, account=None):
    runtime = _active.get()
    reservation = runtime.reserve(role, prompt, model, timeout, account) if runtime else None
    usage, kind, duration = Usage(), None, 0
    try:
        from .llm.progress import provider_attempt
        with provider_attempt(role, model, getattr(provider, "name", "custom")):
            result = provider.complete(role, prompt, schema, model, effort, timeout)
        usage, duration = result.usage, result.duration_ms
        return result
    except Exception as exc:
        usage, kind, duration = getattr(exc, 'usage', Usage()), getattr(exc, 'kind', 'provider'), getattr(exc, 'duration_ms', 0) or 0
        errors = _errors.get()
        if errors is not None:
            attempt_kind = {'auth': 'account_auth_failed', 'quota': 'account_limited'}.get(kind, kind) if account else kind
            record_attempt_error(errors, attempt_kind, (_trace.get() or {}).get('validation_round', 1),
                                 account=account, reset_seconds=getattr(exc, 'reset_seconds', None))
        raise
    finally:
        if reservation:
            runtime.finish(*reservation, usage, kind)
        records = _records.get()
        if records is not None:
            records.append((usage, duration))


def complete(runtime, provider, role, prompt, schema, model, effort, timeout):
    records = []
    token, record_token = _active.set(runtime), _records.set(records)
    try:
        try:
            result = (provider.complete(role, prompt, schema, model, effort, timeout)
                      if getattr(provider, 'manages_provider_attempts', False)
                      else attempt(provider, role, prompt, schema, model, effort, timeout))
        except LLMError as exc:
            exc.usage = aggregate_usage([u for u, _ in records])
            exc.duration_ms = sum(d for _, d in records)
            exc.provider_attempts = len(records)
            raise
        result.usage = aggregate_usage([u for u, _ in records])
        result.duration_ms = sum(d for _, d in records)
        result.provider_attempts = len(records)
        return result
    finally:
        _records.reset(record_token)
        _active.reset(token)


def _legacy_accounting(session, cfg, iid):
    from sqlalchemy import select
    from .models import AgentRun
    from .llm import estimate_cost

    state = {'provider_attempts': 0, 'charged_usd': 0, 'analysis_time_s': 0, 'legacy_unobserved_cost_runs': 0}
    for prior in session.scalars(select(AgentRun).where(AgentRun.incident_id == iid)):
        attempts = prior.attempts if type(prior.attempts) is int and prior.attempts >= 0 else 1
        if not attempts:
            continue
        state['provider_attempts'] += attempts
        cost = prior.estimated_cost_usd
        if cost is None:
            cost = estimate_cost(cfg, prior.model, Usage(input_tokens=prior.input_tokens, output_tokens=prior.output_tokens))
        if cost is None:
            state['legacy_unobserved_cost_runs'] += 1
        else:
            state['charged_usd'] += cost
        state['analysis_time_s'] += (max(0, prior.duration_ms / 1000) if prior.duration_ms is not None
                                     else cfg.llm.timeout_s * attempts)
    return state


def for_incident(cfg, iid, *, display=False, run_id=None, plan_id=None, max_attempts=None):
    from sqlalchemy import select
    from . import db
    from .models import Incident, WorkflowRun

    scope = _planner_scope.get()
    if not display and run_id is None and plan_id is None and scope is not None and scope[0] == iid:
        _, plan_id, run_id = scope

    shared_keys = ('charged_usd', 'reserved_usd', 'legacy_unobserved_cost_runs')

    @contextmanager
    def storage():
        with db.session() as session:
            inc = session.scalar(select(Incident).where(Incident.id == iid).with_for_update())
            if inc is None:
                raise LLMError('budget', '사건이 없어 호출 중단')
            rows = list(session.scalars(select(WorkflowRun).where(WorkflowRun.incident_id == iid)
                                       .order_by(WorkflowRun.id).with_for_update()))
            row = next((r for r in rows if (r.snapshot or {}).get('incident_runtime')), None)
            if row is None and rows:
                row = next((r for r in reversed(rows) if not (r.snapshot or {}).get('reinvestigation')), rows[0])
            if row is None and display:
                row = WorkflowRun(incident_id=iid, status='succeeded', phase='interpretation',
                                  reason='화면 해석 예산 원장; 분석·조치 실행 아님', snapshot={})
                session.add(row)
                session.flush()
                rows.append(row)
            if row is None:
                raise LLMError('budget', '사건 실행 원장이 없어 호출 중단')
            snapshot = dict(row.snapshot or {})
            ledger = dict(snapshot.get('incident_runtime') or _legacy_accounting(session, cfg, iid))
            round_row = next((r for r in rows if r.id == run_id), None)
            if run_id is not None and (round_row is None or not (round_row.snapshot or {}).get('reinvestigation')):
                raise LLMError('budget', '재조사 실행 원장이 없어 호출 중단')
            plan_key = str(plan_id) if round_row is None and plan_id is not None else None
            if round_row is not None:
                state = dict((round_row.snapshot or {}).get('round_runtime') or {})
                created_at = round_row.created_at
                if created_at is not None:
                    state.setdefault('started_at', created_at.replace(tzinfo=created_at.tzinfo or timezone.utc).timestamp())
            elif plan_key is not None:
                state = dict((snapshot.get('planner_runtime') or {}).get(plan_key) or {})
            else:
                state = ledger
            if state is not ledger:
                if max_attempts is not None:
                    state.setdefault('max_attempts', max_attempts)
                state.update({key: ledger.get(key, 0) for key in shared_keys})
            state['_display_only'] = display and not any(r.status in ('running', 'resume_pending') for r in rows)
            yield state
            state.pop('_display_only', None)
            if state is not ledger:
                for key in shared_keys:
                    if key in state:
                        ledger[key] = state.pop(key)
            if round_row is not None:
                round_row.snapshot = {**(round_row.snapshot or {}), 'round_runtime': state}
            elif plan_key is not None:
                row.snapshot = {**snapshot, 'planner_runtime': {**(snapshot.get('planner_runtime') or {}), plan_key: state}}
            row.snapshot = {**(row.snapshot or {}), 'incident_runtime': ledger}

    return IncidentRuntime(cfg, storage, max_attempts=max_attempts)
