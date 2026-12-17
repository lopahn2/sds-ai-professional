"""Application investigation team proposed by the classifier, normalized within fixed floors (2026-11-28)."""
from app.application.team_policy import normalize, tier_model

MODELS = {'analyst': 'gpt-6.1-sol', 'specialist': 'gpt-6.1-sol', 'critic': 'gpt-6.2-astra', 'verifier': 'gpt-6.1-sol'}


def roles(team):
    return [(r['role'], r['added_by']) for r in team['roles']]


def test_the_ai_team_runs_as_proposed_with_the_verifier_last():
    team = {'template': 'normal', 'why_ko': '단일 서비스 입력 오류라 보통 팀이면 충분합니다.', 'roles': [
        {'role': 'verifier', 'purpose_ko': '검증', 'tier': 'balanced'},
        {'role': 'analyst', 'purpose_ko': '입력 분기 확인', 'tier': 'balanced'},
        {'role': 'critic', 'purpose_ko': '반론', 'tier': 'low'}, {'role': 'analyst', 'purpose_ko': 'dup', 'tier': 'high'}]}
    out = normalize(team, level=1, distinct_frames=False, models=MODELS)
    assert roles(out) == [('analyst', 'ai'), ('critic', 'ai'), ('verifier', 'ai')]
    assert out['template'] == 'normal' and out['proposed_by'] == 'ai' and out['enforced_ko'] == []
    assert [r['effort'] for r in out['roles']] == ['medium', 'low', 'medium']      # effort follows the tier


def test_floors_add_the_specialist_critic_and_verifier():
    out = normalize({'template': 'simple', 'why_ko': 'x', 'roles': [{'role': 'analyst', 'purpose_ko': 'a', 'tier': 'low'}]},
                    level=2, distinct_frames=True, models=MODELS)
    assert roles(out) == [('analyst', 'ai'), ('specialist', 'rule'), ('critic', 'rule'), ('verifier', 'rule')]
    assert len(out['enforced_ko']) == 3


def test_without_a_proposal_the_previous_team_and_models_stay():
    out = normalize(None, level=2, distinct_frames=False, models=MODELS)
    assert roles(out) == [('analyst', 'rule'), ('specialist', 'rule'), ('critic', 'rule'), ('verifier', 'rule')]
    assert [r['model'] for r in out['roles']] == [MODELS[r] for r in ('analyst', 'specialist', 'critic', 'verifier')]
    assert all(r['effort'] is None for r in out['roles'])                       # configured effort is kept


def test_tier_models_come_from_the_kubernetes_scoring_for_the_same_vendor():
    from app.config import AppConfig
    cfg = AppConfig()
    low, _, _ = tier_model('low', 'gpt-6.1-sol', cfg)
    high, effort, reason = tier_model('high', 'gpt-6.1-sol', cfg)
    assert not low.startswith('claude') and not high.startswith('claude') and effort == 'high'
    assert '품질·비용' in reason
    assert tier_model('high', 'gpt-6.1-sol', None)[0] == 'gpt-6.1-sol'           # no scoring config: configured model
