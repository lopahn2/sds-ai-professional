"""Exercise dashboard team cards with responses from the public Application routes."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess

from test_core_support import HUMAN, PREFIX
from test_rr_f_investigation import TeamTransport, harness


def test_stage_projection_and_investigation_card_keep_the_selected_round_team(monkeypatch, tmp_path):
    class RoundTeams(TeamTransport):
        why = '입력 검증만 확인합니다.'
        tier = 'balanced'

        def complete(self, role, prompt, **kwargs):
            result = super().complete(role, prompt, **kwargs)
            if role == 'classifier':
                result.data['team']['why_ko'] = self.why
                result.data['team']['roles'][0]['tier'] = self.tier
            return result

    monkeypatch.setattr('app.application.worker._scoring_config', lambda **_: None)
    provider = RoundTeams(['analyst', 'verifier'])
    with harness(provider, analyst_model='gpt-6.2-sol') as (h, control, worker):
        incident = h.seed_source()
        url = f'{PREFIX}/incidents/{incident}'

        def get(suffix):
            response = h.client.get(url + suffix, headers=HUMAN)
            assert response.status_code == 200, response.json()
            return response.json()

        def snapshot():
            return {'doc': get('?view=stage'), 'activity': get('/activity')}

        assert worker.run_once()

        def expected(calls, labels):
            return {'why': provider.why, 'labels': labels,
                    'calls': [{key: call[key] for key in ('model', 'effort')} for call in calls]}

        teams = [expected(provider.calls[1:-1], ['원인 분석', '독립 검증'])]
        with control.store.transaction() as session:
            control.start_round(session, control.get(session, incident), 'operator_supplement',
                                '다른 입력도 확인합니다.', {'subject': 'synthetic-tester'})
        assert h.report(h.claim(['collect']), h.collect()).status_code == 200
        assert h.report(h.claim(['source']), h.source()).status_code == 200
        control.settings = replace(control.settings, analyst_model='gpt-6-luna')
        provider.level = 2
        provider.roles = ['analyst', 'critic', 'verifier']
        provider.why = '주문 처리 원인을 반론 검토합니다.'
        provider.tier = 'low'
        previous_calls = len(provider.calls)
        pending = None
        original_call = worker._call

        def before_critic(incident_id, owner, role, *args, **kwargs):
            nonlocal pending
            if role == 'critic':
                pending = snapshot()
            return original_call(incident_id, owner, role, *args, **kwargs)

        monkeypatch.setattr(worker, '_call', before_critic)
        assert worker.run_once()
        assert pending is not None
        assert [call['role'] for call in provider.calls[previous_calls:]] == [
            'classifier', 'analyst', 'critic', 'verifier', 'patch']
        teams.append(expected(provider.calls[previous_calls + 1:-1], ['원인 분석', '반론 검토', '독립 검증']))
        assert teams[0]['calls'][0] != teams[1]['calls'][0]
        finished = snapshot()

    fixture = tmp_path / 'stage-cards.json'
    fixture.write_text(json.dumps({'finished': finished, 'pending': pending, 'teams': teams}))
    dashboard = Path(__file__).resolve().parents[2] / 'dashboard'
    result = subprocess.run(['node', '--test', 'tests/rr-f-team.test.ts'], cwd=dashboard,
                            env={'PATH': os.environ.get('PATH', os.defpath), 'LIVEPROBE_RR_F_STAGE_FIXTURE': str(fixture)},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'public stage and activity responses drive both rounds' in result.stdout
