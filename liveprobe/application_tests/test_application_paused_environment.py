from sqlalchemy import select

from app.application.storage import Incident, Job, SourceInquiry
from app.config import AppConfig
from app.source_investigation import claim as claim_source
from test_core_support import Harness, HUMAN, PREFIX


def test_paused_prd_is_readable_and_excluded_from_new_intake_and_claims(monkeypatch):
    harness = Harness()
    try:
        response = harness.client.post(PREFIX + '/incidents', headers=HUMAN,
            json={'environment': 'prd', 'service': 'order', 'reason': 'old PRD incident'})
        assert response.status_code == 201
        prd = response.json()['id']
        dev = harness.create()
        config = AppConfig(target_namespaces=['dev'], historical_namespaces=['stg', 'prd'])
        monkeypatch.setattr('app.config.get_app_config', lambda: config)

        catalog = harness.client.get(PREFIX + '/catalog').json()
        assert catalog['environments'] == ['dev']
        assert catalog['historical_environments'] == ['dev', 'stg', 'prd']
        refused = harness.client.post(PREFIX + '/incidents', headers=HUMAN,
            json={'environment': 'prd', 'service': 'order', 'reason': 'new PRD incident'})
        assert refused.status_code == 409 and refused.json()['code'] == 'environment_paused'
        job = harness.claim(['collect'])
        assert job['incident_id'] == dev
        assert harness.claim(['collect']) is None
        assert harness.detail(prd)['state'] == 'collecting'

        with harness.app.state.store.transaction() as session:
            assert session.scalar(select(Job).where(Job.incident_id == prd)).status == 'queued'
            session.get(Incident, prd).state = 'analysis_queued'
            session.add(Job(id='queued-prd-promotion', incident_id=dev, kind='deploy', payload={'stage': 'prd'},
                            created_at=harness.now, status='queued', idempotency_key='queued-prd-promotion'))
            for index, environment in enumerate(('prd', 'dev'), 1):
                session.add(SourceInquiry(id='probe_' + environment, incident_id=index, created_at=harness.now + index,
                                          expires_at=harness.now + 60, payload={'environment': environment}, state='queued'))
        assert harness.app.state.worker._claim() is None
        assert harness.detail(prd)['state'] == 'analysis_queued'
        assert harness.claim(['deploy']) is None
        assert claim_source(harness.app.state.control, {'subject': 'fixture', 'runner_role': 'source'})['id'] == 'probe_dev'
        approval = harness.client.post(PREFIX + '/incidents/' + dev + '/approve-prd', headers=HUMAN,
            json={'release_id': 'fixture', 'artifact_sha256': 'fixture', 'plan_sha256': 'fixture', 'image': 'fixture'})
        assert approval.status_code == 409 and approval.json()['code'] == 'environment_paused'
        with harness.app.state.store.read() as session:
            assert session.get(Job, 'queued-prd-promotion').status == 'queued'
            assert session.get(SourceInquiry, 'probe_prd').state == 'queued'
    finally:
        harness.close()


def test_claim_skips_paused_and_owned_rows_and_still_closes_expired_reviews(monkeypatch):
    harness = Harness()
    try:
        cases = []
        for label in ('paused', 'owned', 'expired', 'current', 'later'):
            response = harness.client.post(PREFIX + '/incidents', headers=HUMAN,
                json={'environment': 'dev', 'service': 'order', 'reason': f'analysis queue {label}'})
            assert response.status_code == 201
            cases.append(response.json()['id'])
            assert harness.report(harness.claim(['collect']), harness.collect()).status_code == 200
            assert harness.report(harness.claim(['source']), harness.source()).status_code == 200
        paused, owned, expired, current, later = cases
        store, worker = harness.app.state.store, harness.app.state.worker
        with store.transaction() as session:
            for index, incident_id in enumerate((paused, owned, expired, current, later)):
                session.get(Incident, incident_id).created_at = harness.now + index
            row = session.get(Incident, paused)
            row.document = {**row.document, 'environment': 'prd'}
            row = session.get(Incident, owned)
            row.state = 'analyzing'
            worker.control.data(row, 'analysis_lease', {'owner': 'existing', 'until': harness.now + 1})
            row = session.get(Incident, expired)
            worker.control.data(row, 'evidence_inquiry', {'state': 'reviewing', 'deadline': harness.now - 1,
                                                         'job_id': 'historic-inquiry'})
        config = AppConfig(target_namespaces=['dev'], historical_namespaces=['stg', 'prd'])
        monkeypatch.setattr('app.config.get_app_config', lambda: config)

        incident_id, owner, document = worker._claim()
        assert incident_id == current
        assert document['data']['analysis_lease']['owner'] == owner
        assert document['data']['source_snapshot']['id'] == 'snapshot-one'
        assert harness.detail(expired)['error']['code'] == 'additional_observation_exhausted'
        assert harness.detail(owned)['data']['analysis_lease']['owner'] == 'existing'
        assert harness.detail(paused)['state'] == 'analysis_queued'
        assert worker._claim()[0] == later
    finally:
        harness.close()


def test_rollback_idle_check_distinguishes_paused_work_and_release_waits(monkeypatch, capsys):
    import json
    from contextlib import contextmanager
    from pathlib import Path
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app import db
    from app.application import storage
    from app.application.settings import ApplicationSettings
    from app.application.storage import ApplicationBase

    engine = create_engine('sqlite://')
    ApplicationBase.metadata.create_all(engine)
    factory = sessionmaker(engine)
    config = AppConfig(target_namespaces=['dev'], historical_namespaces=['stg', 'prd'])
    monkeypatch.setattr('app.config.get_app_config', lambda: config)
    monkeypatch.setattr(db, 'init_db', lambda _: None)

    class CoreSession:
        def execute(self, _):
            return SimpleNamespace(scalar_one=lambda: 0)

    @contextmanager
    def core_session():
        yield CoreSession()

    class ReadOnlySession:
        def __enter__(self):
            self.session = factory()
            return self

        def __exit__(self, *args):
            self.session.close()

        def execute(self, statement):
            if str(statement) == 'set transaction read only':
                return None
            return self.session.execute(statement)

        def __getattr__(self, name):
            return getattr(self.session, name)

    monkeypatch.setattr(db, 'session', core_session)
    monkeypatch.setattr(storage, 'Store', lambda _, *, core_process: SimpleNamespace(factory=ReadOnlySession, read=ReadOnlySession))
    monkeypatch.setattr(ApplicationSettings, 'from_env', classmethod(lambda cls: None))
    monkeypatch.setattr('app.remediation_plans.safe_mode', lambda: True)
    script = (Path(__file__).resolve().parents[2] / 'scripts/rollback-idle-check.sh').read_text()
    code = script.split("python - <<'EOF'\n", 1)[1].rsplit('\nEOF', 1)[0]

    def run(expect=''):
        monkeypatch.setenv('EXPECT_SAFE_MODE', expect)
        try:
            exec(compile(code, 'rollback-idle-check.sh', 'exec'), {})
        except SystemExit as exc:
            result = exc.code
        else:
            raise AssertionError('idle check did not exit')
        return result, json.loads(capsys.readouterr().out)

    def job(identifier, incident, *, kind='collect', status='queued', payload=None, lease_until=None):
        return Job(id=identifier, incident_id=incident, kind=kind, status=status, payload=payload or {},
                   created_at=1, idempotency_key=identifier, lease_until=lease_until)

    with factory.begin() as session:
        session.add_all([
            Incident(id='paused', state='collecting', created_at=1,
                     document={'environment': 'prd', 'data': {'release': {'release_id': 'legacy'}}}),
            Incident(id='waiting', state='collecting', created_at=1,
                     document={'environment': 'dev', 'data': {'release_wait': {
                         'release_id': 'waiting-release', 'environments': ['dev', 'prd']}}}),
            Incident(id='active', state='collecting', created_at=1, document={'environment': 'dev'}),
            job('legacy-job', 'paused', kind='deploy', payload={'stage': 'prd', 'release_id': 'legacy'}),
        ])
    rc, report = run()
    assert rc == 0 and report['idle'] and report['application_jobs'] == 0
    assert report['paused_application_jobs'] == 1
    assert {entry['release_id'] for entry in report['paused_application_releases']} == {'legacy', 'waiting-release'}
    assert all(entry['environments'] == ['prd'] for entry in report['paused_application_releases'])

    with factory.begin() as session:
        session.add(job('active-job', 'active'))
        session.add(job('unresolved', 'paused', status='reconciliation_required'))
    rc, report = run()
    assert rc == 1 and report['application_jobs'] == 1
    assert report['unresolved_application_reconciliations'] == 1
    with factory.begin() as session:
        session.delete(session.get(Job, 'active-job'))
        session.add(job('reconcile-job', 'paused', kind='reconcile'))
    rc, report = run()
    assert rc == 1 and report['application_jobs'] == 1
    with factory.begin() as session:
        session.delete(session.get(Job, 'reconcile-job'))
        session.add(job('pr-job', 'paused', kind='publish_pr'))
    rc, report = run()
    assert rc == 1 and report['application_jobs'] == 1
    with factory.begin() as session:
        session.delete(session.get(Job, 'pr-job'))
        session.add(job('payload-paused', 'active', payload={'environment': 'prd'}))
        session.add(job('stage-paused', 'active', payload={'stage': 'prd'}))
    rc, report = run()
    assert rc == 0 and report['application_jobs'] == 0 and report['paused_application_jobs'] == 3
    with factory.begin() as session:
        session.add(job('leased-job', 'paused', status='leased', lease_until=4102444800))
    rc, report = run('--expect-safe-mode')
    assert rc == 1 and report['application_jobs'] == 1 and report['safe_mode']
    with factory.begin() as session:
        session.get(Job, 'leased-job').lease_until = 1
    rc, report = run('--expect-safe-mode')
    assert rc == 0 and report['application_jobs'] == 0 and report['safe_mode']
    config.historical_namespaces = ['stg']
    rc, report = run()
    assert rc == 1 and report['paused_application_jobs'] == 0 and report['paused_application_releases'] == []
    engine.dispose()
