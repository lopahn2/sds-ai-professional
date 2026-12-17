"""Round-three regressions with synthetic GitHub and real database transactions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import copy
import dataclasses
import json
import os
from pathlib import Path
from threading import Event
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import JSON, MetaData, create_engine, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from app import unified
from app.application.contracts import Claim, CreateIncident
from app.application.main import create_app
from app.application.merge_policy import GitHubMergeObserver
from app.application.pr_release import unresolved_pr_write
from app.application.safety import sha
from app.application.storage import Incident, Job, Store
from app.models import CodeActionLink, Incident as CoreIncident, Setting
from liveprobe.application_runner.executor import Executor
from liveprobe.application_runner.publish_pr import Publisher
from test_application_pr_release import HEAD, MERGED, SOURCE, approval_body, claim, flow, pass_qa, policy_file, published, report
from test_core_support import HUMAN, PREFIX
from test_rr_c_pr_leases import CLUSTER, SUCCESS, approve, approved, deploy_jobs, lease, proof
from test_rr_c_publisher import system


@pytest.fixture(scope='module')
def postgres_admin():
    url = os.environ.get('LIVEPROBE_TEST_DB_ADMIN')
    if not url:
        pytest.skip('dedicated PostgreSQL test server not configured')
    engine = create_engine(url, isolation_level='AUTOCOMMIT', hide_parameters=True)
    try:
        try:
            connection = engine.connect()
        except OperationalError:
            pytest.skip('dedicated PostgreSQL test server unreachable')
        with connection:
            yield connection, make_url(url)
    finally:
        engine.dispose()


@pytest.fixture(params=['sqlite', 'postgresql'])
def database_flow(flow, request):
    if request.param == 'sqlite':
        yield flow
        return
    admin, url = request.getfixturevalue('postgres_admin')
    name = 'liveprobe_application_rr_c_' + uuid4().hex
    admin.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    previous = flow.c.store
    settings = dataclasses.replace(flow.c.settings, database_url=url.set(database=name).render_as_string(hide_password=False),
                                   isolated_database=True)
    store = Store(settings)
    try:
        store.initialize()
        with previous.read() as session:
            seed = session.get(Incident, flow.iid)
            incident = Incident(id=seed.id, state=seed.state, document=seed.document, created_at=seed.created_at)
        with store.transaction() as session:
            session.add(incident)
        flow.c.store = store
        yield flow
    finally:
        flow.c.store = previous
        store.engine.dispose()
        admin.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


def standalone_v1(f):
    with f.c.store.transaction() as session:
        f.c.drop(f.c.get(session, f.iid), 'unified_origin')
    assert f.c.settings.unified_mode is False
    policy_file(f.repositories, version=1)
    pass_qa(f)
    assert f.c.detail(f.iid)['state'] == 'awaiting_prd_approval'


@pytest.fixture
def human_merge(flow, monkeypatch):
    repo = {'full_name': 'owner/source'}
    main = {'sha': MERGED}
    calls = []

    def get(_observer, path):
        calls.append(path)
        if path == '/repos/owner/source/pulls/7':
            return {'state': 'closed', 'merged': True, 'merge_commit_sha': MERGED,
                    'merged_at': '2030-03-17T17:46:40Z', 'merged_by': {'type': 'User', 'login': 'human-reviewer'},
                    'head': {'sha': HEAD, 'repo': repo}, 'base': {'ref': 'main', 'repo': repo}}
        assert path == '/repos/owner/source/git/ref/heads/main'
        return {'object': main}

    def source_tree(_observer, repository, commit, subdir):
        assert (repository, commit, subdir) == ('owner/source', MERGED, 'services/order')
        return flow.c.detail(flow.iid)['data']['release']['artifact']['source_tree_sha256']

    monkeypatch.setattr(GitHubMergeObserver, '_get', get)
    monkeypatch.setattr(GitHubMergeObserver, '_source_tree', source_tree)
    return main, calls


def review_human_merge(f):
    body = approval_body(f)
    fields = ('release_id', 'artifact_sha256', 'plan_sha256', 'image', 'pr_number')
    result = f.h.client.post(PREFIX + f'/incidents/{f.iid}/review-merge', headers=HUMAN,
                             json={key: body[key] for key in fields})
    assert result.status_code == 200, result.text


@contextmanager
def restart_without_policy(f, fault, monkeypatch):
    path = f.repositories
    if fault == 'missing_file':
        path.unlink()
    elif fault == 'unreadable_file':
        read_text = Path.read_text

        def unreadable(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError('synthetic unreadable repository policy')
            return read_text(candidate, *args, **kwargs)

        monkeypatch.setattr(Path, 'read_text', unreadable)
    elif fault == 'invalid_file':
        path.write_text('{invalid json')
    settings = dataclasses.replace(f.h.settings, repositories_file=None if fault == 'missing_setting' else str(path))
    app = create_app(settings, clock=lambda: f.h.now)
    try:
        with TestClient(app) as client:
            yield client, app.state.control
    finally:
        app.state.store.engine.dispose()


@pytest.mark.parametrize('fault', ['missing_setting', 'missing_file', 'unreadable_file', 'invalid_file'])
def test_standalone_v3_policy_unavailable_blocks_approval_and_claim(flow, monkeypatch, human_merge, fault):
    f = flow
    standalone_v1(f)
    url = PREFIX + f'/incidents/{f.iid}/approve-prd'
    body = approval_body(f)
    with monkeypatch.context() as broken:
        with restart_without_policy(f, fault, broken) as (client, _):
            rejected = client.post(url, headers=HUMAN, json=body)
            assert rejected.status_code == 409 and rejected.json()['code'] == 'pull_request_merge_unobserved'
            assert deploy_jobs(f) == 0

    policy_file(f.repositories, version=1)
    review_human_merge(f)
    assert approve(f).status_code == 200
    with restart_without_policy(f, fault, monkeypatch) as (_, control):
        denied = control.claim(Claim(worker_id='cluster', capabilities=['deploy']), CLUSTER)
        assert denied == {'job': None}
    with f.c.store.read() as session:
        job = session.scalar(select(Job).where(Job.incident_id == f.iid, Job.kind == 'deploy'))
        assert job.status == 'cancelled' and job.fence == 0


@pytest.mark.parametrize('phase', ['approval', 'claim'])
def test_standalone_v3_human_proof_is_rechecked_against_current_main(flow, human_merge, phase):
    f = flow
    main, calls = human_merge
    standalone_v1(f)
    review_human_merge(f)
    if phase == 'claim':
        assert approve(f).status_code == 200
    calls.clear()
    main['sha'] = HEAD
    if phase == 'approval':
        denied = approve(f)
        assert denied.status_code == 409 and denied.json()['code'] == 'pull_request_merge_unobserved'
        assert deploy_jobs(f) == 0
    else:
        assert f.c.claim(Claim(worker_id='cluster', capabilities=['deploy']), CLUSTER) == {'job': None}
    assert '/repos/owner/source/git/ref/heads/main' in calls


@pytest.mark.parametrize('component', ['leaf', 'parent'])
def test_publication_rejects_checkout_subdir_links_before_reading(system, tmp_path, monkeypatch, component):
    publisher = system.publisher
    config = publisher.repositories_file
    records = json.loads(config.read_text())
    records['systems']['order']['services']['order']['source_subdir'] = 'services/order'
    config.write_text(json.dumps(records))
    binding = publisher.system_binding('order')
    outside = tmp_path / 'outside'
    source_root = outside if component == 'leaf' else outside / 'order'
    (source_root / 'src').mkdir(parents=True)
    outside_file = source_root / 'src/main.py'
    outside_file.write_text(system.source['files']['src/main.py'])

    def checkout_link(args, **kwargs):
        outcome = system.transport(args, **kwargs)
        if args[:3] == ['git', 'checkout', '--detach']:
            services = kwargs['cwd'] / 'services'
            if component == 'leaf':
                services.mkdir()
                (services / 'order').symlink_to(outside, target_is_directory=True)
            else:
                services.symlink_to(outside, target_is_directory=True)
        return outcome

    read_bytes = Path.read_bytes

    def refuse_external_read(path):
        assert not path.resolve().is_relative_to(outside), 'publication read outside the checkout'
        return read_bytes(path)

    publisher.execute = checkout_link
    monkeypatch.setattr(Path, 'read_bytes', refuse_external_read)
    with pytest.raises(ValueError, match='symlink_forbidden'):
        publisher.publish('order', system.key, 'action-42', expected_policy=binding)
    assert outside_file.read_text() == system.source['files']['src/main.py']
    assert not (source_root / 'tests').exists() and system.transport.writes == []


@pytest.mark.parametrize('changed', ['policy_v1', 'switch_off'])
def test_lost_publication_is_settled_using_issued_policy(database_flow, system, monkeypatch, changed):
    f = database_flow
    f.repositories.write_text(system.publisher.repositories_file.read_text())
    with f.c.store.transaction() as session:
        row = f.c.get(session, f.iid)
        release = copy.deepcopy(row.document['data']['release'])
        release.update(artifact=system.artifact, artifact_sha256=sha(system.artifact))
        release['plan_sha256'] = f.c.release_fingerprint(release)
        f.c.data(row, 'release', release)
    pass_qa(f)
    original = claim(f, 'publish_pr')
    issued = original['payload']
    monkeypatch.setattr('liveprobe.application_runner.publish_pr.Publisher',
                        lambda *args, **kwargs: Publisher(*args, execute=system.transport, **kwargs))
    runner = Executor(system.publisher.registry, object(), object(), system.state,
                      {'repositories_file': str(f.repositories), 'provenance_dir': str(system.provenance)})
    runner.write_guard = lambda: f.c.heartbeat(original['id'], lease(original), SOURCE)
    written = runner.pull_request('publish_pr', issued)
    assert written['ok'] is True and len(system.transport.writes) == 2

    # The publication report was lost after both remote writes completed.
    f.h.now = original['lease_expires_at'] + 1
    if changed == 'policy_v1':
        policy_file(f.repositories, version=1)
    else:
        f.c.settings = dataclasses.replace(f.c.settings, system_merge=False)
    read = claim(f, 'publish_pr')
    assert read['payload']['reconcile_only'] is True and read['payload']['original_payload'] == issued
    with f.c.store.read() as session:
        assert unresolved_pr_write(session, f.iid)
    runner.write_guard = None
    observed = runner.pull_request('publish_pr', read['payload'])
    assert observed == {**written, 'write_outcome': 'not_written'}
    report(f, read, observed)

    detail = f.c.detail(f.iid)
    published = detail['data']['release']['pull_request']
    assert (published['state'], published['repository'], published['pr_number'], published['policy']) == (
        'published', issued['policy']['repository'], 7, issued['policy'])
    assert detail['state'] == 'handoff' and detail['error']['code'] == 'repository_policy_changed'
    with f.c.store.read() as session:
        assert session.get(Job, original['id']).status == 'completed'
        assert not unresolved_pr_write(session, f.iid)
    assert len(system.transport.writes) == 2 and deploy_jobs(f) == 0
    assert claim(f, 'publish_pr') is None and claim(f, 'merge_pr') is None
    supplement = f.h.client.post(PREFIX + f'/incidents/{f.iid}/supplements', headers=HUMAN,
                                  json={'kind': 'revise', 'request_id': 'reconciled-publication', 'note_ko': '정책 변경 후 다시 확인'})
    assert supplement.status_code == 200 and supplement.json()['supplement']['applied_as'] == 'new_round'


def test_publication_reconciliation_requires_the_issued_artifact_fingerprint(flow):
    f = flow
    pass_qa(f)
    original = claim(f, 'publish_pr')
    f.h.now = original['lease_expires_at'] + 1
    read = claim(f, 'publish_pr')
    assert read['payload']['reconcile_only'] is True

    changed_tree = '8' * 64
    with f.c.store.transaction() as session:
        row = f.c.get(session, f.iid)
        release = copy.deepcopy(row.document['data']['release'])
        release['artifact']['source_tree_sha256'] = changed_tree
        f.c.data(row, 'release', release)
    report(f, read, {**published(original, source_tree_sha256=changed_tree), 'write_outcome': 'not_written'})
    detail = f.c.detail(f.iid)
    assert detail['data']['pr_question']['reason'] == 'publication_outcome_unknown'
    assert detail['data']['release'].get('pull_request') is None
    with f.c.store.read() as session:
        assert unresolved_pr_write(session, f.iid)


def linked_coordinator(f, monkeypatch):
    engine = f.c.store.engine
    metadata = MetaData()
    for model in (CoreIncident, CodeActionLink, Setting):
        table = model.__table__.to_metadata(metadata)
        if engine.dialect.name == 'sqlite':
            for column in table.columns:
                if isinstance(column.type, JSONB):
                    column.type = JSON()
    metadata.create_all(engine)
    coordinator = unified.UnifiedService(f.h.app, 'round-three', session_factory=f.c.store.factory.begin)
    monkeypatch.setattr(unified, '_SERVICE', coordinator)
    with f.c.store.transaction() as session:
        session.add(CoreIncident(id=1, fingerprint='synthetic/round-three', namespace='dev', workload='order'))
        session.flush()
        session.add(CodeActionLink(action_id='round-three-link', incident_id=1, application_id=f.iid,
                                   request_sha256='0' * 64, request={}, state='linked', created_by='synthetic-operator'))
    return coordinator


@pytest.mark.parametrize('route', ['writer_report', 'read_only_reconciliation'])
def test_retargeted_merge_persists_unknown_write_and_blocks_target(database_flow, monkeypatch, route):
    f = database_flow
    coordinator = linked_coordinator(f, monkeypatch)
    approved(f)
    original = claim(f, 'merge_pr')
    job = original
    if route == 'read_only_reconciliation':
        f.h.now = original['lease_expires_at'] + 1
        job = claim(f, 'merge_pr')
        assert job['payload']['reconcile_only'] is True

    def retargeted(_observer, path):
        assert path == '/repos/owner/source/pulls/7'
        return {'merged': True, 'base': {'ref': 'other-branch', 'repo': {'full_name': 'owner/source'}}}

    monkeypatch.setattr(GitHubMergeObserver, '_get', retargeted)
    report(f, job, {'ok': False, 'error': 'merge_target_changed',
                    'write_outcome': 'unknown' if route == 'writer_report' else 'not_written'})
    detail = f.c.detail(f.iid)
    assert detail['state'] == 'handoff' and detail['data']['pr_question']['reason'] == 'merge_target_changed'
    assert detail['handoff_classification']['unknown_write'] is True
    assert detail['handoff_classification']['basis'] == 'unknown_write'
    with f.c.store.read() as session:
        assert session.get(Job, original['id']).status == 'reconciliation_required'
        assert unresolved_pr_write(session, f.iid)
        assert not unresolved_pr_write(session, 'another-incident')
        assert unified.active_link(session, 'dev', 'order')
    assert deploy_jobs(f) == 0 and claim(f, 'merge_pr') is None

    # Legacy handoffs can have the unsettled job without the document marker.
    with f.c.store.transaction() as session:
        row = f.c.get(session, f.iid)
        document = copy.deepcopy(row.document)
        document.pop('handoff_classification')
        row.document = document
    assert coordinator.blocks_target(f.iid)

    with pytest.raises(HTTPException) as exc:
        coordinator.create(CreateIncident(environment='dev', service='order', reason='synthetic new change'),
                           'competing-intake', {'subject': 'synthetic-operator'})
    assert exc.value.status_code == 409 and exc.value.detail['code'] == 'code_action_owns_target'
    with f.c.store.read() as session:
        assert session.scalars(select(CodeActionLink.action_id)).all() == ['round-three-link']


def test_same_id_approval_change_during_merge_observation_preserves_issued_write(database_flow, monkeypatch):
    f = database_flow
    approved(f)
    original = claim(f, 'merge_pr')
    started, resume = Event(), Event()

    def observe(_observer, **kwargs):
        started.set()
        assert resume.wait(5)
        return proof(f, kwargs)

    monkeypatch.setattr(GitHubMergeObserver, 'observe', observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(report, f, original, SUCCESS)
        try:
            assert started.wait(5)
            with f.c.store.transaction() as session:
                row = f.c.get(session, f.iid)
                release = copy.deepcopy(row.document['data']['release'])
                assert release['approval']['id'] == original['payload']['approval_id']
                release['approval']['expires_at'] += 1
                assert f.c.prd_authorized(release)
                f.c.data(row, 'release', release)
        finally:
            resume.set()
        with pytest.raises(HTTPException) as exc:
            reading.result(timeout=5)
    assert exc.value.status_code == 409 and exc.value.detail['code'] == 'job_state_conflict'
    assert deploy_jobs(f) == 0 and f.c.detail(f.iid)['data'].get('merge_review') is None
    with f.c.store.read() as session:
        saved = session.get(Job, original['id'])
        assert (saved.status, saved.fence, saved.result_hash) == ('reconciliation_required', 1, None)
    read = claim(f, 'merge_pr')
    assert read and read['payload']['reconcile_only'] is True and read['payload']['original_job_id'] == original['id']
    assert claim(f, 'merge_pr') is None
