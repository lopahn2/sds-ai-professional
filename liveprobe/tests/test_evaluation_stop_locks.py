"""PostgreSQL lock interleavings for evaluation stop, using disposable databases."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, local
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from app import db, eval_remedy, evalrun, mixed_remediation
from app import evaluation_application as authority
from app.application.control import ControlPlane
from app.application.settings import ApplicationSettings
from app.application.storage import Incident as AppIncident, Store
from app.models import CodeActionLink, Incident, RunControl, Setting
from conftest import TEST_DB_ADMIN, needs_db
from test_mixed_remediation import mixed, service
from test_u2_evaluation_remedy import RESOURCES, RUN, reservation

pytestmark = needs_db


def lease(session):
    return session.get(Setting, evalrun.QUARANTINE_PREFIX + RUN)


@pytest.fixture(autouse=True)
def bounded_core_transactions(db_url):
    engine = db.engine()
    def bound(connection):
        connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '8s'")
    event.listen(engine, 'begin', bound)
    try:
        yield
    finally:
        event.remove(engine, 'begin', bound)


@pytest.fixture
def app_store(db_url, monkeypatch):
    name = 'liveprobe_application_pytest_' + uuid4().hex
    admin = create_engine(TEST_DB_ADMIN, isolation_level='AUTOCOMMIT')
    with admin.begin() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    settings = ApplicationSettings(database_url=make_url(db_url).set(database=name).render_as_string(hide_password=False),
                                   isolated_database=True, testing=True)
    store = Store(settings, core_process=True)
    try:
        store.initialize()
        monkeypatch.setattr(authority, 'control_from_env', lambda: ControlPlane(store, settings))
        yield store
    finally:
        store.engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def wait_for_blocker(observer, pids, waiter, blocker):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if waiter in pids and blocker in observer.scalars(
                text("SELECT unnest(pg_blocking_pids(:pid))"), {'pid': pids[waiter]}):
            return
        time.sleep(.01)
    pytest.fail(f'{waiter} did not reach the contested lock')


def test_held_application_mutex_bounds_stop_and_retains_reservation(app_store):
    iid = reservation(RESOURCES, linked=True)
    with db.session() as s:
        s.add(CodeActionLink(incident_id=iid, action_id='a1', application_id='app1', request={},
                             request_sha256='f' * 64, state='linked', created_by='test'))
    with app_store.transaction() as app:
        until = app_store.database_time(app) + 30
        app.add(AppIncident(id='app1', state='analyzing', document={
            'data': {'evaluation_origin': True, 'evaluation_analysis_db_until': until}}))
    with db.session() as s:
        row = lease(s)
        row.value = {**row.value, 'analysis_db_until': until}
    with app_store.transaction():
        start = time.monotonic()
        assert evalrun._stop_evaluation(iid)
        assert time.monotonic() - start < 5
        with db.session() as s:
            assert s.get(RunControl, iid).state == 'stopping'
            assert not evalrun.evaluation_write_permitted(s, s.get(Incident, iid))
            assert not authority.analysis_settlement_proven(s, iid, lease(s))
        with pytest.raises(RuntimeError, match='unsettled'):
            evalrun.release_case(RUN)
    assert evalrun._stop_evaluation(iid)
    with db.session() as s:
        assert lease(s).value['analysis_stop_proof']['kind'] == 'revoked'


def test_dispatch_close_can_insert_control_while_stop_holds_incident(db_url, monkeypatch):
    iid = reservation(RESOURCES, linked=True)
    dispatch = {'id': 'd', 'job_id': 'j', 'fence': 1}
    with db.session() as s:
        s.delete(s.get(RunControl, iid))
        row = lease(s)
        row.value = {**row.value, 'application_stop_requested': True, 'application_dispatch': dispatch}
    incident_locked = Event()
    lock = authority.dispatch_row

    def signal_before_reservation(s, run):
        incident_locked.set()
        return lock(s, run)

    monkeypatch.setattr(authority, 'dispatch_row', signal_before_reservation)
    with ThreadPoolExecutor(1) as pool:
        with db.session() as closer:
            closer.execute(text("SET LOCAL lock_timeout = '3s'"))
            row = lock(closer, RUN)
            stop = pool.submit(evalrun._stop_evaluation, iid)
            assert incident_locked.wait(3)
            authority._close_dispatch(closer, row, dispatch)
            closer.flush()  # PostgreSQL acquires KEY SHARE for the new FK here.
        assert stop.result(timeout=5)
    with db.session() as s:
        assert s.get(RunControl, iid).state == 'stopping' and not lease(s).value['application_dispatch']


@pytest.mark.parametrize('first,legacy', [('finish', False), ('end', False), ('finish', True)])
def test_positive_finish_and_reserved_end_lock_incident_first(db_url, monkeypatch, first, legacy):
    iid = reservation(RESOURCES, linked=True)
    op = uuid4().hex
    with db.session() as s:
        row = lease(s)
        row.value = {**row.value, 'remedy_operation': op, 'evaluation_fixture_created_at': 'test'}
        s.add(Setting(key=eval_remedy.PREFIX + op, value={'incident_id': iid, 'status': 'running',
                      'prepared': {'run_id': RUN, 'mode': 'positive_control'}}))

    # Hold the live driver claim so end returns its normal pending receipt
    # after the contended stop transaction, before engine construction.
    if legacy:
        # Negative control: change only this test's finish session to acquire
        # its reservation before the incident, as in round 1.
        original = eval_remedy._operation

        def reservation_first(session, operation_id, *, lock=False):
            if not lock:
                eval_remedy._lease(session, RUN, lock=True)
            return original(session, operation_id, lock=lock)

        monkeypatch.setattr(eval_remedy, '_operation', reservation_first)

    role = local()
    observed, pids = {}, {}
    acquired = {name: Event() for name in ('finish', 'end')}
    proceed = Event()

    def before(conn, cursor, sql, params, ctx, many):
        name = getattr(role, 'name', None)
        if name and name not in observed and 'FOR ' in sql:
            observed[name] = sql
            pids[name] = conn.connection.driver_connection.info.backend_pid

    def after(conn, cursor, sql, params, ctx, many):
        name = getattr(role, 'name', None)
        if name and observed.get(name) == sql and not acquired[name].is_set():
            acquired[name].set()
            assert proceed.wait(6)

    def operation(name):
        role.name = name
        if name == 'finish':
            return eval_remedy._finish(op, 'succeeded')
        return evalrun.end_reserved_evaluation(iid, RUN, None, None)

    engine = db.engine()
    event.listen(engine, 'before_cursor_execute', before)
    event.listen(engine, 'after_cursor_execute', after)
    try:
        with engine.begin() as driver, ThreadPoolExecutor(2) as pool:
            assert evalrun._lock_driver(driver, iid)
            pending = {first: pool.submit(operation, first)}
            other = 'end' if first == 'finish' else 'finish'
            try:
                assert acquired[first].wait(3)
                pending[other] = pool.submit(operation, other)
                # With unlike first locks both sessions must actually own their
                # row before either can request the other's row.
                deadline = time.monotonic() + 3
                while other not in observed and time.monotonic() < deadline:
                    time.sleep(.01)
                assert other in observed
                if ('FROM incidents' in observed[first]) == ('FROM incidents' in observed[other]):
                    with engine.connect() as observer:
                        wait_for_blocker(observer, pids, other, pids[first])
                else:
                    assert acquired[other].wait(3)
            finally:
                proceed.set()
            if legacy:
                errors = [future.exception(timeout=8) for future in pending.values()]
                deadlock, = [exc for exc in errors if exc is not None]
                assert isinstance(deadlock, OperationalError) and deadlock.orig.sqlstate == '40P01'
                return
            assert pending['end'].result(timeout=8) == {'settled': False}
            assert pending['finish'].result(timeout=8) is None
    finally:
        event.remove(engine, 'before_cursor_execute', before)
        event.remove(engine, 'after_cursor_execute', after)
    assert all('FROM incidents' in sql and 'FOR NO KEY UPDATE' in sql for sql in observed.values())
    with db.session() as s:
        assert lease(s).value['settling'] and s.get(Incident, iid).status == 'closed'


def test_stop_and_manual_settlement_contend_on_reservation(db_url):
    iid = reservation(RESOURCES, linked=True)
    engine = db.engine()
    role = local()
    pids = {}

    def observe(conn, cursor, sql, params, ctx, many):
        if getattr(role, 'name', None):
            pids[role.name] = conn.connection.driver_connection.info.backend_pid

    def operation(name):
        role.name = name
        if name == 'stop':
            return evalrun._stop_evaluation(iid)
        return evalrun.settle_case(RUN, {'reservation': RUN, 'incident_id': iid, 'operator': 'test',
            'baseline': [{**RESOURCES[0], 'matched': True, 'evidence': 'baseline'}],
            'inflight': {'ended': True, 'evidence': 'complete'}})

    event.listen(engine, 'before_cursor_execute', observe)
    try:
        with ThreadPoolExecutor(2) as pool:
            with db.session() as holder, engine.connect() as observer:
                authority.dispatch_row(holder, RUN)
                holder_pid = holder.scalar(text("SELECT pg_backend_pid()"))
                stop = pool.submit(operation, 'stop')
                wait_for_blocker(observer, pids, 'stop', holder_pid)
                settlement = pool.submit(operation, 'settle')
                wait_for_blocker(observer, pids, 'settle', pids['stop'])
            assert stop.result(timeout=8) and settlement.result(timeout=8) > 0
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    with db.session() as s:
        assert lease(s) is None


def test_mixed_dev_read_bounds_concurrent_stop(app_store):
    iid = reservation(RESOURCES, linked=True)
    with db.session() as s:
        s.add(CodeActionLink(incident_id=iid, action_id='a1', application_id='app1', request={},
                             request_sha256='f' * 64, state='linked', created_by='test'))
    with app_store.transaction() as s:
        s.add(AppIncident(id='app1', state='dev_infra_pending', document={'data': {}}))
    service = SimpleNamespace(sessions=db.session, instance='test',
                              control=SimpleNamespace(store=app_store, environment_paused=lambda _: False))
    reading = Event()
    pids = {}

    def app_query(conn, cursor, sql, params, ctx, many):
        if not reading.is_set() and 'FROM application_incidents' in sql and 'FOR UPDATE' not in sql:
            pids['reader'] = conn.connection.driver_connection.info.backend_pid
            reading.set()

    bounded_engine = app_store.bounded_factory.kw['bind']
    event.listen(bounded_engine, 'before_cursor_execute', app_query)
    try:
        with ThreadPoolExecutor(2) as pool:
            with app_store.factory.begin() as holder, app_store.engine.connect() as observer:
                holder.get(AppIncident, 'app1', with_for_update=True)
                holder.execute(text('LOCK TABLE application_incidents IN ACCESS EXCLUSIVE MODE'))
                holder_pid = holder.scalar(text('SELECT pg_backend_pid()'))
                advance = pool.submit(mixed_remediation.advance, service, 'app1', 'release', None)
                assert reading.wait(3)
                wait_for_blocker(observer, pids, 'reader', holder_pid)
                stop = pool.submit(evalrun._stop_evaluation, iid)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    with db.session() as s:
                        if s.get(RunControl, iid).state == 'stopping':
                            break
                    time.sleep(.01)
                else:
                    pytest.fail('Core stop did not commit during the blocked read')
                assert not advance.done()
                assert advance.result(timeout=4) == mixed_remediation.result('waiting', 'release', 'mixed_dev_read_unavailable')
            assert stop.result(timeout=5)
        with db.session() as s:
            assert lease(s).value['application_stop_requested']
    finally:
        event.remove(bounded_engine, 'before_cursor_execute', app_query)


def test_core_application_connection_expires_without_server_reply(app_store):
    from app import application_io

    with app_store.read(bounded=True) as s:
        raw = s.connection().connection.driver_connection
        expected = {b'connect_timeout': b'3', b'tcp_user_timeout': b'4000', b'keepalives': b'1',
                    b'keepalives_idle': b'2', b'keepalives_interval': b'1', b'keepalives_count': b'2'}
        assert {p.keyword: p.val for p in raw.pgconn.info if p.keyword in expected} == expected
        assert s.scalar(text("SHOW lock_timeout")) == '2s'
        assert s.scalar(text("SHOW statement_timeout")) == '3s'
    with pytest.raises(OperationalError):
        with application_io.budget(time.monotonic() + .25), app_store.read() as s:
            s.execute(text("SET LOCAL statement_timeout = 0"))
            raw = s.connection().connection.driver_connection
            s.execute(text('SELECT pg_sleep(2)'))
    assert raw.closed
    with app_store.read() as s:
        assert s.scalar(text('SELECT 1')) == 1


def test_second_link_dns_wait_does_not_hold_incident(app_store, monkeypatch, tmp_path):
    from app import application_io, unified
    from test_u2_evaluation_remedy import WORKLOAD

    iid = reservation(RESOURCES, linked=True)
    with db.session() as s:
        inc = s.get(Incident, iid)
        inc.handoff = {'remediation': {'kind': 'both'}}
        earlier = Incident(fingerprint='prior', workload=WORKLOAD, namespace='dev', status='closed')
        s.add(earlier)
        s.flush()
        for root, child in [(earlier.id, 'prior'), (iid, 'current')]:
            s.add(CodeActionLink(incident_id=root, action_id=child, application_id=child, request={},
                                 request_sha256='f' * 64, state='linked', created_by='test'))
    control = ControlPlane(app_store, app_store.settings)
    coordinator = unified.UnifiedService(SimpleNamespace(state=SimpleNamespace(control=control)), 'test')
    monkeypatch.setattr(unified, '_SERVICE', coordinator)
    monkeypatch.setattr(mixed_remediation, 'dev_target', lambda *_: {'service': WORKLOAD})
    resolving = tmp_path / 'resolving'
    release = tmp_path / 'release'
    normal = application_io.resolved_endpoint
    def dns(params):
        if getattr(role, 'prior', False):
            return application_io._resolve_process(
                f"import time, pathlib\npathlib.Path({str(resolving)!r}).touch()\n"
                f"while not pathlib.Path({str(release)!r}).exists(): time.sleep(.01)\nprint('{{}}')", None)
        return normal(params)
    role = local()
    blocks = coordinator.blocks_target
    def check_prior(app_id):
        assert app_id == 'prior'
        role.prior = True
        return blocks(app_id)
    monkeypatch.setattr(application_io, 'resolved_endpoint', dns)
    monkeypatch.setattr(coordinator, 'blocks_target', check_prior)
    with ThreadPoolExecutor(2) as pool:
        advance = pool.submit(coordinator.advance_mixed, 'current', 'rel')
        try:
            until = time.monotonic() + 3
            while not resolving.exists() and time.monotonic() < until:
                time.sleep(.01)
            assert resolving.exists()
            stop = pool.submit(evalrun._stop_evaluation, iid, cap_fence_id='c' * 32)
            assert stop.result(timeout=2)
            with db.session() as s:
                assert s.get(RunControl, iid).state == 'stopping'
            assert not advance.done()
        finally:
            release.touch()
        advance.result(timeout=3)


def test_general_mixed_patch_commits_after_four_seconds(app_store, mixed, monkeypatch):
    from sqlalchemy import select
    from app.application.storage import Job
    from app.models import Action
    from test_mixed_remediation import REL

    service, child, kube = mixed
    with service.control.store.read() as source, app_store.transaction() as dest:
        for model in (AppIncident, Job):
            for row in source.scalars(select(model)):
                dest.merge(row)
    monkeypatch.setattr(service.control, 'store', app_store)
    patch = kube.patch_deployment_json
    def slow_patch(*args):
        time.sleep(4.2)
        return patch(*args)
    monkeypatch.setattr(kube, 'patch_deployment_json', slow_patch)
    assert service.advance_mixed(child, REL)['state'] == 'verified'
    with db.session() as s:
        action = s.scalar(select(Action))
        assert action.executed and action.status == 'succeeded'
    assert len(kube.writes) == 1


@pytest.mark.parametrize('source', ['PGOPTIONS', 'service', 'dsn'])
def test_bounded_revoke_uses_ordinary_search_path(app_store, monkeypatch, tmp_path, source):
    from dataclasses import replace
    from app import application_io

    child = 'same-id'
    with app_store.engine.begin() as conn:
        conn.execute(text('CREATE SCHEMA scoped'))
        for table in ('application_incidents', 'application_events', 'application_mutex'):
            conn.execute(text(f'CREATE TABLE scoped.{table} (LIKE public.{table} INCLUDING ALL)'))
        conn.execute(text('INSERT INTO scoped.application_mutex SELECT * FROM public.application_mutex'))
    with app_store.transaction() as session:
        session.add(AppIncident(id=child, state='analyzing', document={'data': {}}))
    app_store.engine.dispose()
    options = '-c search_path=scoped,public'
    monkeypatch.setenv('PGOPTIONS', options if source == 'PGOPTIONS' else '-c search_path=public')
    if source == 'service':
        service_file = tmp_path / 'pg_service.conf'
        service_file.write_text(f'[scoped_test]\noptions={options}\n')
        monkeypatch.setenv('PGSERVICEFILE', str(service_file))
        monkeypatch.setenv('PGSERVICE', 'scoped_test')
    if source == 'dsn':
        url = app_store.engine.url.update_query_dict({'options': options})
        settings = replace(app_store.settings, database_url=url.render_as_string(hide_password=False))
        app_store = Store(settings, core_process=True)
        monkeypatch.setattr(authority, 'control_from_env', lambda: ControlPlane(app_store, settings))
    try:
        with app_store.transaction() as session:
            assert session.scalar(text('SELECT current_schema()')) == 'scoped'
            session.add(AppIncident(id=child, state='analyzing', document={'data': {}}))
        with application_io.budget(), app_store.read() as session:
            assert session.scalar(text('SELECT current_schema()')) == 'scoped'
            assert session.get(AppIncident, child).state == 'analyzing'
        iid = reservation(RESOURCES, linked=True)
        with db.session() as s:
            s.add(CodeActionLink(incident_id=iid, action_id='a1', application_id=child, request={},
                                 request_sha256='f' * 64, state='linked', created_by='test'))
        assert evalrun._stop_evaluation(iid)
        with app_store.read() as s:
            assert s.get(AppIncident, child).document['data']['evaluation_analysis_revoked']
            assert s.scalar(text('SELECT state FROM public.application_incidents WHERE id=:id'), {'id': child}) == 'analyzing'
    finally:
        app_store.engine.dispose()


def test_patch_window_fences_reclaim_and_preserves_grant(app_store, monkeypatch):
    from app.application.worker import AnalysisBlocked, AnalysisWorker

    control = ControlPlane(app_store, app_store.settings)
    worker = AnalysisWorker(control)
    now = time.time()
    monkeypatch.setattr(control, 'clock', lambda: now)
    with app_store.transaction() as session:
        grant = app_store.database_time(session) + 30
        session.add(AppIncident(id='patch', state='analyzing', document={'environment': 'dev', 'data': {
            'evaluation_origin': True, 'evaluation_analysis_db_until': grant,
            'analysis_lease': {'owner': 'old', 'until': now + 1, 'round': 1, 'calls': 4}}}))
    worker._open_patch_window('patch', 'old')
    now += 2
    assert worker._claim() is None
    data = control.detail('patch')['data']
    assert data['evaluation_analysis_db_until'] == grant
    now = data['analysis_lease']['until']
    _, new_owner, _ = worker._claim()
    with pytest.raises(AnalysisBlocked, match='analysis_fence_conflict'):
        worker._open_patch_window('patch', 'old')
    with app_store.transaction() as session:
        row = worker._owned(session, 'patch', new_owner)
        control.data(row, 'evaluation_analysis_revoked', True)
    with pytest.raises(AnalysisBlocked, match='evaluation_stopped'):
        worker._open_patch_window('patch', new_owner)


def test_expired_review_reclaimed_despite_longer_stored_lease(app_store):
    from app.application import evidence_inquiry
    from app.application.worker import AnalysisBlocked, AnalysisWorker

    now = time.time()
    control = ControlPlane(app_store, app_store.settings, clock=lambda: now)
    worker = AnalysisWorker(control)
    with app_store.transaction() as session:
        session.add(AppIncident(id='review', state='analyzing', document={'environment': 'dev', 'data': {
            'analysis_lease': {'owner': 'old', 'until': now + 600},
            'evidence_inquiry': {'state': 'reviewing', 'deadline': now, 'evidence_refs': []}}}))
    with app_store.transaction() as session, pytest.raises(AnalysisBlocked, match='analysis_fence_conflict'):
        worker._owned(session, 'review', 'old')
    assert worker._claim() is None
    detail = control.detail('review')
    assert (detail['state'], detail['error']['code']) == ('awaiting_operator', evidence_inquiry.EXHAUSTED)


def test_send_refusal_commits_under_contended_application_mutex(app_store, monkeypatch):
    from app.application import worker as worker_module

    now = time.time()
    control = ControlPlane(app_store, app_store.settings, clock=lambda: now)
    worker = worker_module.AnalysisWorker(control)
    with app_store.transaction() as session:
        session.add(AppIncident(id='refusal', state='analyzing', document={'data': {
            'analysis_lease': {'owner': 'owned', 'until': now + 5, 'calls': 1}}}))

    requested, connected = Event(), Event()
    pids = {}
    def contender():
        assert requested.wait(5)
        with app_store.session() as session:
            pids['waiter'] = session.scalar(text('SELECT pg_backend_pid()'))
            connected.set()
            session.execute(text('SELECT id FROM application_mutex WHERE id=1 FOR UPDATE')).all()
            incident = control.get(session, 'refusal')
            return incident.state, incident.document['error']['code']

    get = control.get
    def get_owner(session, iid):
        if not requested.is_set():
            pids['owner'] = session.scalar(text('SELECT pg_backend_pid()'))
        return get(session, iid)

    seconds = worker_module._call_seconds
    def at_refusal(data, role, clock):
        nonlocal now
        remaining = seconds(data, role, clock)
        assert remaining == 0
        requested.set()
        assert connected.wait(3)
        with app_store.engine.connect() as observer:
            wait_for_blocker(observer, pids, 'waiter', pids['owner'])
        now += 6
        return remaining

    monkeypatch.setattr(control, 'get', get_owner)
    monkeypatch.setattr(worker_module, '_call_seconds', at_refusal)
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiter = pool.submit(contender)
        with pytest.raises(worker_module.SendRefused, match='model_timeout'):
            with worker._send_window('refusal', 'owned', 'patch', 'model_timeout'):
                pytest.fail('refused send reached provider')
        assert waiter.result(timeout=3) == ('handoff', 'model_timeout')


def test_reclaim_preserves_budget_until_final_classifier_authorization(app_store):
    from app.application.worker import AnalysisWorker, SendRefused

    now = time.time()
    control = ControlPlane(app_store, app_store.settings, clock=lambda: now)
    worker = AnalysisWorker(control)
    with app_store.transaction() as session:
        session.add(AppIncident(id='charge', state='analyzing', document={'environment': 'dev', 'data': {
            'analysis_lease': {'owner': 'old', 'round': 1, 'until': now, 'calls': 10}}}))
    _, owner, _ = worker._claim()
    with pytest.raises(SendRefused, match='analysis_fence_conflict'):
        with worker._send_window('charge', 'old', 'classifier', 'model_timeout', charge_reserve=3):
            pytest.fail('stale owner authorized')
    assert control.detail('charge')['data']['analysis_lease']['calls'] == 10
    with worker._send_window('charge', owner, 'classifier', 'model_timeout', charge_reserve=3):
        pass
    assert control.detail('charge')['data']['analysis_lease']['calls'] == 11


def test_model_worker_progress_budget_bounds_contended_mutex(app_store):
    from app import application_io

    # Use the standalone worker's store while a different connection owns the mutex.
    store = Store(app_store.settings)
    try:
        with app_store.transaction():
            start = time.monotonic()
            with pytest.raises(OperationalError), application_io.budget(start + 2), store.transaction(bounded=True):
                pytest.fail('contended progress acquired mutex')
            assert time.monotonic() - start < 2.7
        with store.transaction(bounded=True) as session:
            assert session.scalar(text('SELECT 1')) == 1
    finally:
        store.engine.dispose()
        store.bounded_factory.kw['bind'].dispose()


@pytest.mark.parametrize('contended', [False, True], ids=['refund', 'refund-lock-timeout'])
def test_owned_unsent_refund_commits_with_handoff(app_store, contended):
    from contextlib import ExitStack
    from app.application.worker import AnalysisWorker, CLASSIFIER, SendRefused
    from app.llm.codex_cli import CodexCLIProvider, UnsentDeadline

    control = ControlPlane(app_store, app_store.settings)
    with app_store.transaction() as session:
        session.add(AppIncident(id='refund', state='analyzing', document={'environment': 'dev', 'data': {
            'analysis_lease': {'owner': 'owner', 'until': control.clock() + 120, 'calls': 10}}}))

    unsent = UnsentDeadline()
    with ExitStack() as locks:
        class UnsentCLI(CodexCLIProvider):
            def complete(self, *, spawn_guard, **kwargs):
                spawn_guard()
                assert control.detail('refund')['data']['analysis_lease']['calls'] == 11
                if contended:
                    locks.enter_context(app_store.transaction())
                raise unsent

        worker = AnalysisWorker(control, UnsentCLI())
        code = 'model_transport_failed'
        with pytest.raises(UnsentDeadline if contended else SendRefused) as caught:
            worker._call_once('refund', 'owner', 'classifier', {}, CLASSIFIER, 'low', None, {}, 3, failure_code=code)

    if contended:
        assert caught.value is unsent and unsent.failure_code == code
        with app_store.transaction() as session:
            worker._handoff_unsent(session, 'refund', 'owner', unsent.failure_code)
    row = control.detail('refund')
    assert (row['state'], row['error']['code']) == ('handoff', code)
    assert row['data']['analysis_lease']['calls'] == (11 if contended else 10)
