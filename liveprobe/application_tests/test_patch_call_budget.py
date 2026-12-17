import json

import pytest

from app.application import evidence_inquiry
from app.application.worker import (ANALYSIS_CLAIM_SECONDS, CALL_LIMIT, PATCH, PATCH_CALL_SECONDS,
                                    PATCH_CONTRACT_ATTEMPTS, PATCH_RECEIPT_SECONDS, AnalysisBlocked)
from app.llm.base import LLMError
from test_core_analysis import SyntheticTransport
from test_core_support import Harness


@pytest.fixture
def analysis():
    provider = SyntheticTransport()
    h = Harness(provider)
    try:
        yield h, h.app.state.worker, provider, h.seed_source()
    finally:
        h.close()


@pytest.mark.parametrize(('kind', 'attempts', 'code'), [
    ('timeout', 2, 'model_timeout'), ('provider', 2, 'model_transport_failed'),
    ('auth', 1, 'model_transport_failed'), ('config', 1, 'model_transport_failed'),
    ('quota', 1, 'model_transport_failed'), ('invalid_output', 1, 'model_transport_failed'),
    ('internal', 1, 'analysis_internal_error'), ('provider_recovers', 2, None),
])
def test_patch_transport_outcome(analysis, monkeypatch, kind, attempts, code):
    h, worker, provider, iid = analysis
    complete = provider.complete
    patch_calls = []
    private = 'private diagnostic /unpublished/path'

    def transport(**kwargs):
        if kwargs['role'] == 'patch':
            patch_calls.append(kwargs)
            assert kwargs['timeout'] == 300
            if kind == 'internal':
                raise RuntimeError(private)
            if kind != 'provider_recovers' or len(patch_calls) == 1:
                h.now += kwargs['timeout'] if kind == 'timeout' else 1
                raise LLMError('provider' if kind == 'provider_recovers' else kind, private)
        else:
            assert kwargs['timeout'] == 120
        return complete(**kwargs)

    monkeypatch.setattr(provider, 'complete', transport)
    assert worker.run_once()
    detail = h.detail(iid)
    events = worker.control.events(iid)
    assert len(patch_calls) == attempts
    retries = [event['data'] for event in events if event['kind'] == 'analysis_retry']
    if attempts == 2:
        assert patch_calls[0] == patch_calls[1]
        assert retries == [{'role': 'patch', 'reason': kind.split('_')[0], 'attempt': 2}]
    else:
        assert retries == []
    assert private not in json.dumps([detail, events])
    if code:
        assert detail['state'] == 'handoff'
        assert detail['error']['code'] == code
        assert worker.control.model_status(True)['last_failure_code'] == code
        if kind == 'internal':
            assert detail['stages'][-1]['details'] == {'code': code, 'exception': 'RuntimeError'}
    else:
        assert detail['state'] == 'test_build_queued'


@pytest.mark.parametrize('boundary', ['reserve', 'lease'])
def test_transport_retry_requires_time_and_unreserved_call(analysis, monkeypatch, boundary):
    h, worker, provider, iid = analysis
    # Classifier reserves three calls for later roles.
    if boundary == 'reserve':
        with worker.control.store.transaction() as session:
            worker.control.data(worker.control.get(session, iid), 'analysis_lease',
                                {'calls': CALL_LIMIT - 4, 'round': 1})

    def fail(**kwargs):
        if boundary == 'lease':
            h.now += 899.5
        raise LLMError('timeout', 'private')

    monkeypatch.setattr(provider, 'complete', fail)
    assert worker.run_once()
    assert h.detail(iid)['error']['code'] == 'model_timeout'
    events = [e['kind'] for e in worker.control.events(iid)]
    assert events.count('role_started') == 1 and 'analysis_retry' not in events


def test_patch_window_owner_reclaim_and_inquiry_deadline(analysis):
    h, worker, _, iid = analysis
    _, old_owner, document = worker._claim()
    original = document['data']['analysis_lease']['until']
    h.now = original - 10
    worker._open_patch_window(iid, old_owner)
    with worker.control.store.transaction() as session:
        row = worker._owned(session, iid, old_owner)
        assert worker.control.supplement_blocker(session, row) == 'analysis_in_progress'
        extended = row.document['data']['analysis_lease']['until']
    assert extended == h.now + 605
    h.now = original + 1
    assert worker._claim() is None
    with worker.control.store.transaction() as session:
        assert not evidence_inquiry.queue(worker.control, session, worker._owned(session, iid, old_owner))
    h.now = extended
    with pytest.raises(AnalysisBlocked, match='analysis_fence_conflict'):
        worker._open_patch_window(iid, old_owner)
    _, new_owner, _ = worker._claim()
    with pytest.raises(AnalysisBlocked, match='analysis_fence_conflict'):
        worker._open_patch_window(iid, old_owner)
    assert new_owner != old_owner


def test_patch_timeout_clipped_to_remaining_lease(analysis, monkeypatch):
    h, worker, provider, iid = analysis
    _, owner, _ = worker._claim()
    worker._open_patch_window(iid, owner)
    h.now = h.detail(iid)['data']['analysis_lease']['until'] - 43.75
    complete = provider.complete
    timeouts = []

    def transport(**kwargs):
        timeouts.append(kwargs['timeout'])
        return complete(**kwargs)

    monkeypatch.setattr(provider, 'complete', transport)
    context = {'source_snapshot': {'id': 'snapshot-one', 'profile_id': 'order', 'path_index': []}}
    worker._call(iid, owner, 'patch', context, PATCH, 'high', prepared_fields={})
    assert timeouts == [38]


def test_patch_window_fits_claim_lease():
    window = PATCH_CONTRACT_ATTEMPTS * PATCH_CALL_SECONDS + PATCH_RECEIPT_SECONDS
    assert window == 605
    assert window <= ANALYSIS_CLAIM_SECONDS == 900


def test_review_deadline_fences_late_patch(analysis, monkeypatch):
    h, worker, provider, iid = analysis
    deadline = h.now + 10
    c = worker.control
    with c.store.transaction() as session:
        c.data(c.get(session, iid), 'evidence_inquiry', {'state': 'reviewing', 'deadline': deadline,
               'question': 'Check this observation', 'evidence_refs': ['E1-order']})
    complete = provider.complete
    patch_timeouts = []

    def late_reply(**kwargs):
        if kwargs['role'] == 'patch':
            lease = h.detail(iid)['data']['analysis_lease']
            assert lease['until'] == lease['patch_until'] == deadline
            patch_timeouts.append(kwargs['timeout'])
            h.now = deadline + 1
        return complete(**kwargs)

    monkeypatch.setattr(provider, 'complete', late_reply)
    assert worker.run_once()
    assert patch_timeouts == [5]
    data = h.detail(iid)['data']
    assert data['evidence_inquiry']['state'] == 'reviewing'
    assert 'patch' not in data
    assert not any(r['role'] == 'patch' for r in data['analysis']['roles'])
    assert not worker.run_once()  # Existing expiry path on the next claim.
    detail = h.detail(iid)
    assert detail['state'] == 'awaiting_operator'
    assert detail['data']['evidence_inquiry']['review_code'] == evidence_inquiry.EXHAUSTED
    assert h.claim(['test_build']) is None


@pytest.mark.parametrize(('retry_duration', 'timeouts', 'handoff', 'remaining'), [
    (300, [300, 300], 'patch_snapshot_mismatch', 5.5),
    (297.5, [300, 300, 3], 'model_timeout', 5),
])
def test_transport_and_contract_retries_share_receipt_reserve(
        analysis, monkeypatch, retry_duration, timeouts, handoff, remaining):
    h, worker, provider, iid = analysis
    complete = provider.complete
    observed = []

    def transport(**kwargs):
        if kwargs['role'] != 'patch':
            # Enter after the initial claim has less than a full patch window left.
            h.now += 100
            return complete(**kwargs)
        observed.append(kwargs['timeout'])
        if len(observed) == 1:
            h.now += 299.5
            raise LLMError('provider', 'synthetic')
        if len(observed) == 2:
            h.now += retry_duration
            result = complete(**kwargs)
            result.data['source_snapshot_id'] = 'wrong-snapshot'
            return result
        h.now += kwargs['timeout']
        raise LLMError('timeout', 'synthetic')

    monkeypatch.setattr(provider, 'complete', transport)
    assert worker.run_once()
    detail = h.detail(iid)
    events = worker.control.events(iid)
    starts = [e for e in events if e['kind'] == 'role_started']
    assert observed == timeouts
    assert sum(e['data']['role'] == 'patch' for e in starts) == len(timeouts)
    assert detail['data']['analysis_lease']['calls'] == len(starts)
    assert sum(e['kind'] == 'analysis_retry' for e in events) == 1
    assert sum(e['kind'] == 'patch_revision_requested' for e in events) == 1
    assert (detail['state'], detail['error']['code']) == ('handoff', handoff)
    assert detail['data']['analysis_lease']['until'] - detail['stages'][-1]['occurred_at'] == remaining
    assert h.claim(['test_build']) is None


def test_review_expiry_wins_over_longer_legacy_lease(analysis):
    h, worker, _, iid = analysis
    _, owner, document = worker._claim()
    lease_until = document['data']['analysis_lease']['until']
    deadline = h.now + 10
    with worker.control.store.transaction() as session:
        worker.control.data(worker.control.get(session, iid), 'evidence_inquiry', {
            'state': 'reviewing', 'deadline': deadline, 'question': 'Review', 'evidence_refs': ['E1-order']})
    worker._open_patch_window(iid, owner)
    lease = h.detail(iid)['data']['analysis_lease']
    assert lease['until'] == lease_until and lease['patch_until'] == deadline
    h.now = deadline
    with pytest.raises(AnalysisBlocked, match='analysis_fence_conflict'):
        worker._open_patch_window(iid, owner)
    assert worker._claim() is None
    assert h.detail(iid)['data']['evidence_inquiry']['review_code'] == evidence_inquiry.EXHAUSTED


def test_early_patch_entry_keeps_original_claim(analysis):
    h, worker, _, iid = analysis
    _, owner, doc = worker._claim()
    original = doc['data']['analysis_lease']['until']
    worker._open_patch_window(iid, owner)
    assert h.detail(iid)['data']['analysis_lease']['until'] == original == h.now + 900


@pytest.mark.parametrize('delay_at', ['observer', 'waiting', 'cli_setup'])
@pytest.mark.parametrize('revoke', [False, True])
def test_delayed_cli_send_rechecks_authority_and_timeout(analysis, monkeypatch, tmp_path, delay_at, revoke):
    import sys
    from app.llm import codex_cli, progress

    h, worker, _, iid = analysis
    c = worker.control
    _, owner, doc = worker._claim()
    until = doc['data']['analysis_lease']['until']
    marker = tmp_path / 'sent'
    fake = tmp_path / 'cli'
    message = {'type': 'agent_message', 'text': json.dumps({'read_files': []})}
    output = json.dumps({'type': 'item.completed', 'item': message}) + '\n{"type":"turn.completed"}'
    fake.write_text(f'#!{sys.executable}\nimport sys\nfrom pathlib import Path\n'
                    f'Path({str(marker)!r}).write_text(sys.stdin.read())\nprint({output!r})\n')
    fake.chmod(0o700)
    cli = worker.provider = codex_cli.CodexCLIProvider(str(fake))
    with c.store.transaction() as session:
        incident = c.get(session, iid)
        c.data(incident, 'evaluation_origin', True)
        c.data(incident, 'evaluation_analysis_db_until', until + 1000)
    monkeypatch.setattr(c.store, 'database_time', lambda session: h.now)
    def delay():
        assert any(e['kind'] == 'role_started' for e in c.events(iid))
        h.now = until - 19
        if revoke:
            with c.store.transaction() as session:
                c.data(c.get(session, iid), 'evaluation_analysis_revoked', True)

    send = progress.Attempt.send
    def observer(attempt, phase, summary):
        send(attempt, phase, summary)
        if (phase, delay_at) in (('started', 'observer'), ('waiting', 'waiting')):
            delay()

    cmd = cli._cmd
    def prepare(*args):
        if delay_at == 'cli_setup':
            delay()
        return cmd(*args)

    timeouts = []
    exchange = progress.communicate_jsonl
    def communicate(proc, prompt, timeout, receive, **kwargs):
        timeouts.append(timeout)
        return exchange(proc, prompt, timeout, receive, **kwargs)

    monkeypatch.setattr(progress.Attempt, 'send', observer)
    monkeypatch.setattr(cli, '_cmd', prepare)
    monkeypatch.setattr(progress, 'communicate_jsonl', communicate)
    context = {'source_snapshot': {'id': 's', 'profile_id': 'order', 'path_index': []}}
    failure_code = 'model_timeout'
    if delay_at == 'cli_setup':
        failure_code = context['patch_contract_error'] = 'patch_snapshot_mismatch'
    def run():
        return worker._call(iid, owner, 'patch', context, {'type': 'object', 'properties': {}},
                            'high', prepared_fields={})
    if revoke:
        with pytest.raises(AnalysisBlocked, match=failure_code):
            run()
        assert h.detail(iid)['error']['code'] == failure_code
        assert not marker.exists() and not timeouts
    else:
        assert run() == {}
        assert marker.read_text() and len(timeouts) == 1 and 0 < timeouts[0] <= 14


@pytest.mark.parametrize('refusal', ['retry', 'pre_send'])
def test_refusal_commits_before_mutex_waiter(analysis, monkeypatch, refusal):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy import event

    h, worker, provider, iid = analysis
    c = worker.control
    requested, waiting = Event(), Event()
    sends = []
    def transport(**kwargs):
        sends.append(kwargs['role'])
        h.now += 895
        raise LLMError('provider', 'synthetic')

    def contend():
        assert requested.wait(3)
        def before_execute(conn, cursor, statement, params, context, many):
            if statement == 'BEGIN IMMEDIATE':
                waiting.set()
        event.listen(c.store.engine, 'before_cursor_execute', before_execute)
        try:
            with c.store.transaction() as session:
                row = c.get(session, iid)
                return row.state, row.document['error']['code']
        finally:
            event.remove(c.store.engine, 'before_cursor_execute', before_execute)

    from app.application import worker as worker_module
    from app.llm.progress import Attempt

    seconds = worker_module._call_seconds
    def check_time(data, role, now):
        remaining = seconds(data, role, now)
        if remaining < 1:
            requested.set()
            assert waiting.wait(3)
            h.now += 6  # A second acquisition would now see an expired lease.
        return remaining

    send = Attempt.send
    def observer(attempt, phase, summary):
        send(attempt, phase, summary)
        if refusal == 'pre_send' and phase == 'started':
            h.now += 895

    monkeypatch.setattr(Attempt, 'send', observer)
    monkeypatch.setattr(provider, 'complete', transport)
    monkeypatch.setattr(worker_module, '_call_seconds', check_time)
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiter = pool.submit(contend)
        assert worker.run_once()
        expected = 'model_transport_failed' if refusal == 'retry' else 'model_timeout'
        assert waiter.result(timeout=3) == ('handoff', expected)
    assert sends == (['classifier'] if refusal == 'retry' else [])


def test_lost_final_guard_keeps_tenth_call_for_replacement(analysis, monkeypatch):
    from app.application.worker import CLASSIFIER
    from app.llm.codex_cli import CodexCLIProvider
    from app.llm.progress import Attempt

    h, worker, synthetic, iid = analysis
    c = worker.control
    _, owner, doc = worker._claim()
    lease = doc['data']['analysis_lease']
    with c.store.transaction() as session:
        c.data(c.get(session, iid), 'analysis_lease', {**lease, 'calls': 10})
    replacements = []
    send = Attempt.send
    def overtake(attempt, phase, summary):
        send(attempt, phase, summary)
        if phase == 'waiting':
            h.now = lease['until']
            replacements.append(worker._claim())
    monkeypatch.setattr(Attempt, 'send', overtake)
    worker.provider = CodexCLIProvider('never-run-this-command')
    with pytest.raises(AnalysisBlocked, match='analysis_fence_conflict'):
        worker._call_once(iid, owner, 'classifier', {}, CLASSIFIER, 'low', None, {}, 3)
    (_, new_owner, _), = replacements
    assert h.detail(iid)['data']['analysis_lease']['calls'] == 10
    worker.provider = synthetic
    worker._call_once(iid, new_owner, 'classifier', {}, CLASSIFIER, 'low', None, {}, 3)
    assert h.detail(iid)['data']['analysis_lease']['calls'] == 11


@pytest.mark.parametrize('delay', ['popen', 'expired_lease', 'commit_response', 'commit_rollback'])
def test_unsent_refund_and_handoff_follow_ownership(analysis, monkeypatch, delay):
    from contextlib import contextmanager
    import signal
    from types import SimpleNamespace
    from app.application import worker as module
    from app.llm import codex_cli

    h, worker, _, iid = analysis
    c = worker.control
    _, owner, doc = worker._claim()
    until = doc['data']['analysis_lease']['until']
    h.now = until - 6  # one transmit second
    now = 10
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(codex_cli, 'time', clock)
    monkeypatch.setattr(module, 'time', clock)
    worker.provider = codex_cli.CodexCLIProvider()
    actions = []
    def spawn(*args, **kwargs):
        nonlocal now
        assert delay == 'popen' and kwargs['start_new_session']
        assert h.detail(iid)['data']['analysis_lease']['calls'] == 1
        now += 1
        actions.append('spawn')
        return SimpleNamespace(pid=123, stdin=None, stdout=None, stderr=None, wait=lambda: actions.append('reap'))
    monkeypatch.setattr(codex_cli.subprocess, 'Popen', spawn)
    monkeypatch.setattr(codex_cli.os, 'killpg', lambda pid, sig: actions.append((pid, sig)))

    transaction = c.store.transaction
    refunds = []
    @contextmanager
    def commit_response(**kwargs):
        nonlocal now
        with transaction(**kwargs) as session:
            after_delay = bool(actions) or now > 10
            yield session
            if after_delay:
                refunds.append(kwargs.get('bounded'))
            lease = c.get(session, iid).document['data']['analysis_lease']
            first_charge = now == 10 and lease['calls'] == 1
            if first_charge and delay == 'commit_rollback':
                now += 1
                raise ConnectionError('synthetic rollback')
        if first_charge and delay in ('expired_lease', 'commit_response'):
            now += 6
            if delay == 'expired_lease':
                h.now = until
            else:
                raise ConnectionError('synthetic lost commit response')

    monkeypatch.setattr(c.store, 'transaction', commit_response)
    with pytest.raises(module.SendRefused, match='model_timeout'):
        worker._call_once(iid, owner, 'classifier', {}, module.CLASSIFIER, 'low', None, {}, 3)
    assert actions == (['spawn', (123, signal.SIGKILL), 'reap'] if delay == 'popen' else [])
    assert refunds == [True]
    detail = h.detail(iid)
    if delay == 'expired_lease':
        assert detail['state'] == 'analyzing'
        _, replacement, doc = worker._claim()
        assert replacement != owner and doc['data']['analysis_lease']['calls'] == 1
    else:
        assert detail['data']['analysis_lease']['calls'] == 0
        assert (detail['state'], detail['error']['code']) == ('handoff', 'model_timeout')


@pytest.mark.parametrize('check_delay', [20, 301])
def test_final_deadline_starts_before_authority_lookup(analysis, monkeypatch, check_delay):
    from types import SimpleNamespace
    from app.application import worker as module

    h, worker, _, iid = analysis
    _, owner, _ = worker._claim()
    now = 1000
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: now))
    owned = worker._owned
    def slow_lookup(*args):
        nonlocal now
        now += check_delay
        return owned(*args)
    monkeypatch.setattr(worker, '_owned', slow_lookup)
    window = worker._send_window(iid, owner, 'patch', 'model_timeout', charge_reserve=0)
    if check_delay == 20:
        with window as (_, _, deadline):
            assert deadline == 1300 and deadline - now == 280
    else:
        with pytest.raises(module.SendRefused, match='model_timeout'), window:
            pytest.fail('authority lookup exhausted the entire call budget')
        assert h.detail(iid)['data']['analysis_lease']['calls'] == 0

@pytest.mark.parametrize('transmit_seconds', [1, 3])
def test_contended_progress_skips_write_and_preserves_deadline(analysis, monkeypatch, tmp_path, transmit_seconds):
    import signal
    import sys
    import time
    from app.application.worker import CLASSIFIER
    from app.llm import codex_cli, progress

    h, worker, _, iid = analysis
    c = worker.control
    _, owner, doc = worker._claim()
    h.now = doc['data']['analysis_lease']['until'] - PATCH_RECEIPT_SECONDS - transmit_seconds
    cli = tmp_path / 'cli'
    lines = [json.dumps({'type': 'item.updated', 'item': {
        'type': 'agent_message', 'text': json.dumps({'summary': summary})}}) for summary in ('first', 'second')]
    cli.write_text(f'#!{sys.executable}\nimport sys, time\nsys.stdin.read()\nprint({chr(10).join(lines)!r}, flush=True)\ntime.sleep(10)\n')
    cli.chmod(0o700)
    worker.provider = codex_cli.CodexCLIProvider(str(cli))

    waits, deadlines, kills = [], [], []
    send = progress.Attempt.send
    def block_first(attempt, phase, summary):
        if phase == 'responding' and not waits:
            with c.store.transaction():
                start = time.monotonic()
                send(attempt, phase, summary)
                waits.append(time.monotonic() - start)
        else:
            send(attempt, phase, summary)

    exchange = progress.communicate_jsonl
    def trace(proc, prompt, timeout, receive, *, deadline):
        deadlines.append(deadline)
        return exchange(proc, prompt, timeout, receive, deadline=deadline)

    killpg = codex_cli.os.killpg
    def kill(pid, sig):
        kills.append((time.monotonic(), sig))
        killpg(pid, sig)

    monkeypatch.setattr(progress.Attempt, 'send', block_first)
    monkeypatch.setattr(progress, 'communicate_jsonl', trace)
    monkeypatch.setattr(codex_cli.os, 'killpg', kill)
    with pytest.raises(LLMError) as exc:
        worker._call_once(iid, owner, 'classifier', {}, CLASSIFIER, 'low', None, {}, 3)
    assert exc.value.kind == 'timeout'
    assert len(waits) == 1 and 1.8 <= waits[0] < 2.6
    ((killed_at, sig),), (deadline,) = kills, deadlines
    assert sig == signal.SIGKILL
    assert deadline <= killed_at <= deadline + (2.3 if transmit_seconds == 1 else .4)
    output = [e['data']['text'] for e in c.events(iid)
              if e['kind'] == 'role_progress' and e['data']['phase'] == 'responding']
    assert len(output) == (0 if transmit_seconds == 1 else 1)
    assert all('first' not in value and 'second' in value for value in output)


@pytest.mark.parametrize('partial', [False, True], ids=['unsent', 'partly-sent'])
def test_expiry_after_stdin_readiness_stops_next_write(analysis, monkeypatch, tmp_path, partial):
    import os
    import time
    from types import SimpleNamespace
    from app.application.worker import CLASSIFIER, SendRefused
    from app.llm import progress
    from app.llm.codex_cli import CodexCLIProvider

    h, worker, _, iid = analysis
    _, owner, _ = worker._claim()
    cli = tmp_path / 'cli'
    cli.write_text('#!/bin/sh\nexec cat >/dev/null\n')
    cli.chmod(0o700)
    worker.provider = CodexCLIProvider(str(cli))
    writes = []
    expired = False

    class LateSelector(progress.selectors.DefaultSelector):
        def select(self, timeout=None):
            nonlocal expired
            ready = super().select(timeout)
            if any(key.data == 'in' for key, _ in ready) and (not partial or writes):
                expired = True
            return ready

    def write_one_byte(fd, data):
        assert not expired, 'attempted a write after the guarded deadline'
        count = os.write(fd, data[:1])
        writes.append(count)
        return count

    monkeypatch.setattr(progress, 'time', SimpleNamespace(monotonic=lambda: float('inf') if expired else time.monotonic()))
    monkeypatch.setattr(progress, 'os', SimpleNamespace(read=os.read, set_blocking=os.set_blocking, write=write_one_byte))
    monkeypatch.setattr(progress.selectors, 'DefaultSelector', LateSelector)
    with pytest.raises(LLMError if partial else SendRefused) as caught:
        worker._call_once(iid, owner, 'classifier', {}, CLASSIFIER, 'low', None, {}, 3)
    assert expired and writes == ([1] if partial else [])
    detail = h.detail(iid)
    assert detail['data']['analysis_lease']['calls'] == int(partial)
    if partial:
        assert caught.value.kind == 'timeout'
    else:
        assert (detail['state'], detail['error']['code']) == ('handoff', 'model_timeout')


@pytest.mark.parametrize('prior_failure', [False, True], ids=['default-code', 'previous-code'])
def test_refund_mutex_timeout_preserves_unsent_handoff(analysis, monkeypatch, prior_failure):
    from contextlib import contextmanager
    from sqlalchemy.exc import OperationalError
    from app.llm.codex_cli import CodexCLIProvider, UnsentDeadline

    h, worker, _, iid = analysis
    calls, blocked_refunds = [], []
    unsent = UnsentDeadline()
    class UnsentCLI(CodexCLIProvider):
        def complete(self, *, spawn_guard, role, **kwargs):
            spawn_guard()
            calls.append(role)
            if prior_failure and len(calls) == 1:
                raise LLMError('provider', 'synthetic')
            raise unsent

    worker.provider = UnsentCLI()
    transaction = worker.control.store.transaction
    @contextmanager
    def contend(**kwargs):
        if kwargs.get('bounded') and len(calls) == 1 + prior_failure and not blocked_refunds:
            with transaction(), pytest.raises(OperationalError) as blocked:
                with transaction(**kwargs):
                    pytest.fail('refund acquired the held mutex')
            blocked_refunds.append(blocked.value)
            raise blocked.value
        with transaction(**kwargs) as session:
            yield session

    monkeypatch.setattr(worker.control.store, 'transaction', contend)
    assert worker.run_once()
    code = 'model_transport_failed' if prior_failure else 'model_timeout'
    detail = h.detail(iid)
    assert len(blocked_refunds) == 1 and 'locked' in str(blocked_refunds[0].orig)
    assert unsent.failure_code == code
    assert (detail['state'], detail['error']['code']) == ('handoff', code)
    assert len(calls) == detail['data']['analysis_lease']['calls'] == 1 + prior_failure
    assert calls == ['classifier'] * len(calls)
