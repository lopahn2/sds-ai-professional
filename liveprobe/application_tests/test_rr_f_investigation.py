"""Exercise the Application worker with a synthetic model and a real incident store."""
from contextlib import contextmanager
from dataclasses import replace
import json

import pytest

from app.application.worker import CALL_LIMIT
from app.config import AppConfig
from test_core_analysis import CITATIONS, SyntheticTransport
from test_core_support import Harness, HUMAN, PREFIX, digest


class TeamTransport(SyntheticTransport):
    def __init__(self, roles, *, level=1, risk='low'):
        super().__init__(level=level, risk=risk)
        self.roles = roles

    def complete(self, role, prompt, **kwargs):
        result = super().complete(role, prompt, **kwargs)
        if role == 'classifier':
            result.data['team'] = {'template': 'normal', 'why_ko': '입력 검증을 조사합니다.', 'roles': [
                {'role': item, 'tier': 'high' if item == 'critic' else 'balanced', 'purpose_ko': '원인을 확인합니다.'}
                for item in self.roles]}
        return result


@contextmanager
def harness(provider, **settings):
    h = Harness(provider, **settings)
    try:
        yield h, h.app.state.control, h.app.state.worker
    finally:
        h.close()


def calls(provider):
    return [entry['role'] for entry in provider.calls]


def source_with_order_java(h):
    source = h.source()
    pinned = source['source_snapshot']
    path = 'src/main/java/inventory/Order.java'
    body = 'package inventory;\nclass Order {\n void reserve() {}\n void receipt() {}\n void fees() {}\n}\n'
    pinned['files'][path], pinned['file_sha256'][path] = body, digest(body)
    return source


def test_verifier_only_proposal_needs_positive_cause_assessment_before_patch():
    class VerifierOnly(TeamTransport):
        def complete(self, role, prompt, **kwargs):
            result = super().complete(role, prompt, **kwargs)
            if role == 'analyst':
                result.data['fixable'] = False
            return result

    provider = VerifierOnly(['verifier'])
    with harness(provider) as (h, _, worker):
        incident = h.seed_source()
        assert worker.run_once()
        assert calls(provider) == ['classifier', 'analyst', 'verifier']
        assert h.detail(incident)['error']['code'] == 'application_fix_not_supported'
        assert h.claim(['test_build', 'deploy']) is None


@pytest.mark.parametrize('reentry', ['expired_claim', 'patch_revision'])
def test_round_call_cap_survives_lease_takeover_and_runner_patch_revision(reentry):
    provider = SyntheticTransport()
    with harness(provider) as (h, control, worker):
        incident = h.seed_source()
        if reentry == 'patch_revision':
            assert worker.run_once()
            job = h.claim(['test_build'])
            assert h.report(job, {'ok': False, 'write_outcome': 'not_written',
                                  'error': 'java_test_compile_failed'}).status_code == 200
            assert h.detail(incident)['state'] == 'analysis_queued'
        else:
            assert worker._claim()[0] == incident
            assert h.detail(incident)['state'] == 'analyzing'
        with control.store.transaction() as session:
            row = control.get(session, incident)
            lease = row.document['data']['analysis_lease']
            control.data(row, 'analysis_lease', {**lease, 'calls': CALL_LIMIT,
                                                'until': h.now if reentry == 'expired_claim' else lease['until']})
        before = calls(provider)
        assert worker.run_once()
        assert calls(provider) == before
        assert h.detail(incident)['error']['code'] == 'analysis_call_budget_exhausted'
        assert h.detail(incident)['data']['analysis_lease']['calls'] == CALL_LIMIT
        assert h.claim(['test_build', 'deploy']) is None


@pytest.mark.parametrize('level,expected', [(1, ['classifier', 'analyst', 'verifier', 'patch']), (2, ['classifier'])])
def test_reclassification_reserves_analyst_verifier_patch_and_mandatory_review(level, expected):
    class Reviewing(TeamTransport):
        def complete(self, role, prompt, **kwargs):
            result = super().complete(role, prompt, **kwargs)
            if role in ('analyst', 'verifier'):
                context, _ = json.JSONDecoder().raw_decode(prompt.split(f'\nRole: {role}\n', 1)[1])
                result.data['citations'].append({'ref': context['review_evidence']['evidence_refs'][0],
                                                 'quote': 'quantity zero failed'})
            return result

    provider = Reviewing(['analyst', 'specialist', 'critic', 'verifier'], level=level)
    with harness(provider) as (h, control, worker):
        incident = h.seed_source()
        with control.store.transaction() as session:
            row = control.get(session, incident)
            control.data(row, 'analysis_lease', {'calls': CALL_LIMIT - 4, 'round': 1})
            control.data(row, 'evidence_inquiry', {'state': 'reviewing', 'deadline': h.now + 600,
                'question': '입력값을 확인합니다.', 'evidence_refs': ['E2-order']})
            collection = row.document['data']['collection']
            control.data(row, 'collection', {**collection, 'evidence': [*collection['evidence'],
                {**collection['evidence'][0], 'id': 'E2-order', 'text': 'quantity zero failed'}]})
        assert worker.run_once()
        assert calls(provider) == expected
        detail = h.detail(incident)
        if level == 1:
            assert detail['state'] == 'test_build_queued'
            assert detail['data']['analysis_lease']['calls'] == CALL_LIMIT
        else:
            assert detail['error']['code'] == 'analysis_call_budget_exhausted'


@pytest.mark.parametrize('log,locations', [
    ('  File "/fixture/src/main.py", line 2, in fees\nValueError: invalid quantity\n'
     '  File "/fixture/src/main.py", line 4, in receipt\nValueError: invalid price',
     ['src/main.py:2:fees', 'src/main.py:4:receipt']),
    ('java.lang.IllegalStateException: invalid quantity\n\tat inventory.Order.fees(Order.java:11)\n'
     'java.lang.IllegalStateException: invalid price\n\tat inventory.Order.receipt(Order.java:18)',
     ['inventory.Order.fees(Order.java:11)', 'inventory.Order.receipt(Order.java:18)']),
])
def test_independent_exception_locations_from_one_evidence_row_add_specialist(log, locations):
    provider = TeamTransport(['analyst', 'verifier'])
    with harness(provider) as (h, _, worker):
        incident = h.create()
        collection = h.collect()
        collection['evidence'].append({**collection['evidence'][0], 'id': 'E2-order', 'text': log})
        assert h.report(h.claim(['collect']), collection).status_code == 200
        assert h.report(h.claim(['source']), source_with_order_java(h)).status_code == 200
        assert worker.run_once()
        assert calls(provider) == ['classifier', 'analyst', 'specialist', 'critic', 'verifier', 'patch']
        assert [row[1] for row in h.detail(incident)['data']['analysis_routing']['observed_exception_frames']] == locations


def test_rule_critic_receives_analysis_when_verifier_was_proposed_first():
    provider = TeamTransport(['verifier', 'analyst'], level=2)
    with harness(provider) as (h, _, worker):
        incident = h.seed_source()
        assert worker.run_once()
        assert calls(provider) == ['classifier', 'analyst', 'critic', 'verifier', 'patch']
        prompt = provider.calls[2]['prompt'].split('\nRole: critic\n', 1)[1]
        data, _ = json.JSONDecoder().raw_decode(prompt)
        assert data['analyst']['fixable'] is True
        assert h.detail(incident)['state'] == 'test_build_queued'


@pytest.mark.parametrize('failure', ['application_team_no_eligible_model', 'application_model_provider_mismatch'])
def test_scoring_rejects_unpriced_and_wrong_vendor_models_before_team_calls(monkeypatch, failure):
    cfg = AppConfig()
    provider = TeamTransport(['analyst', 'critic', 'verifier'], level=2)
    monkeypatch.setattr('app.application.worker._scoring_config', lambda **_: cfg)
    with harness(provider) as (h, control, worker):
        if failure == 'application_team_no_eligible_model':
            cfg.llm.prices = {key: value for key, value in cfg.llm.prices.items() if key.startswith('claude')}
            rejected_role = 'analyst'
        else:
            control.settings = replace(h.settings, critic_model='claude-opus-demo')
            rejected_role = 'critic'
        incident = h.seed_source()
        assert worker.run_once()
        assert calls(provider) == ['classifier']
        assert h.detail(incident)['data']['analysis_routing']['team_error'] == {'code': failure, 'role': rejected_role}


@pytest.mark.parametrize('missing_ref', [False, True], ids=['wrong-quote', 'unknown-reference'])
def test_claim_checks_record_rejected_and_corrected_citations_with_distinct_call_ids(missing_ref):
    class Retries(TeamTransport):
        def complete(self, role, prompt, **kwargs):
            result = super().complete(role, prompt, **kwargs)
            if role in ('analyst', 'verifier'):
                result.data['cause_candidates'] = [{'cause_ko': '입력 처리 오류', 'evidence_refs': ['E1-order']}]
            if role == 'analyst' and 'prior_review' not in prompt:
                ref = 'E9-uncollected' if missing_ref else 'E1-order'
                result.data['cause_candidates'][0]['evidence_refs'] = [ref]
                result.data['citations'] = [{'ref': ref, 'quote': 'incorrect quote'}, CITATIONS[1]]
            if role == 'verifier':
                result.data['candidate_verdicts'] = [{'index': 0, 'verdict': 'supported', 'reason_ko': '로그와 일치합니다.'}]
            return result

    provider = Retries(['analyst', 'verifier'])
    with harness(provider) as (h, control, worker):
        incident = h.seed_source()
        assert worker.run_once()
        data = h.detail(incident)['data']
        claim_checks = data['claim_checks']
        assert [row['accepted'] for row in claim_checks] == [False, True, True]
        assert [row['quotes'][0]['verified'] for row in claim_checks] == [False, True, True]
        assert [row['verdict'] for row in claim_checks] == ['unconfirmed', 'supported', 'supported']
        assert claim_checks[0]['reasons'] == ['citation_not_grounded', 'claim_evidence_unverified']
        assert claim_checks[0]['quotes'][0]['unknown_ref'] is missing_ref
        assert claim_checks[0]['unknown_refs'] == (['E9-uncollected'] if missing_ref else [])
        assert [row['round'] for row in claim_checks] == [1, 1, 1]
        ids = [row['call_id'] for row in claim_checks]
        assert len(set(ids)) == 3
        assert ids == [row['call_id'] for row in data['analysis']['roles'] if row['role'] in ('analyst', 'verifier')]
        with control.store.transaction() as session:
            control.start_round(session, control.get(session, incident), 'operator_supplement',
                                '새 근거를 확인합니다.', {'subject': 'synthetic-tester'})
        stage = h.client.get(f'{PREFIX}/incidents/{incident}?view=stage', headers=HUMAN).json()['data']
        assert 'claim_checks' not in stage and stage['rounds'][0]['claim_checks'] == claim_checks
        activity = h.client.get(f'{PREFIX}/incidents/{incident}/activity', headers=HUMAN).json()['events']
        for item in activity:
            call_id = item['data'].get('call_id')
            if call_id in ids and item['event'] == 'role_completed':
                assert item['data']['claim_checks'] == [claim_checks[ids.index(call_id)]]


@pytest.mark.parametrize('level,risk', [(1, 'high'), (3, 'low')])
def test_high_risk_reaches_patch_and_stage_team_matches_actual_calls(monkeypatch, level, risk):
    provider = TeamTransport(['analyst', 'verifier'], level=level, risk=risk)
    monkeypatch.setattr('app.application.worker._scoring_config', lambda **_: AppConfig())
    with harness(provider) as (h, _, worker):
        incident = h.seed_source()
        assert worker.run_once()
        detail = h.detail(incident)
        assert detail['state'] == 'test_build_queued'
        assert 'application_question' not in detail['data']
        assert calls(provider) == ['classifier', 'analyst', 'critic', 'verifier', 'patch']
        response = h.client.get(f'{PREFIX}/incidents/{incident}?view=stage', headers=HUMAN)
        assert response.status_code == 200
        routing = response.json()['data']['analysis_routing']
        assert routing['effective_level'] == 3
        actual = [(r['role'], r['model'], r['effort']) for r in provider.calls[1:-1]]
        assert [(r['role'], r['model'], r['effort']) for r in routing['team']['roles']] == actual
