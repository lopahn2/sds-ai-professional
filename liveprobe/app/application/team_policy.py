"""Compose the Application investigation team within role, model and call-budget floors."""
from __future__ import annotations

ROLES = ('analyst', 'specialist', 'critic', 'verifier')
TIERS = {'low': ('SIMPLE', 'low'), 'balanced': ('NORMAL', 'medium'), 'high': ('COMPLEX', 'high')}
TEMPLATES = ('simple', 'normal', 'complex', 'high_risk')
DEFAULT_PURPOSE = {
    'analyst': '관측 사실과 배포 소스를 대조해 원인 후보를 만듭니다.',
    'specialist': '여러 증상이 같은 원인으로 설명되는지 깊게 추론합니다.',
    'critic': '원인 판단을 반박해 약한 근거를 걸러 냅니다.',
    'verifier': '원인과 근거의 일치를 독립적으로 검증합니다.',
}
TEAM_PROMPT = (
    '\nAlso propose the investigation team in `team`, modelled on these Kubernetes group templates: '
    'simple = one analyst + verifier; normal = analyst + critic + verifier; complex = analyst + specialist + critic '
    '+ verifier; high_risk = analyst + specialist + critic + verifier, all at high tier. Choose the roles this '
    'incident needs, each with a one-sentence Korean purpose_ko and a tier (low / balanced / high). '
    'Explain the composition in why_ko. Include an analyst or specialist and put the independent verifier last.'
)


class TeamPolicyError(ValueError):
    def __init__(self, code, role=None):
        super().__init__(code)
        self.code, self.role = code, role


def check_model(model: str, *, anthropic: bool) -> None:
    if not model or model.startswith('claude') != anthropic:
        raise TeamPolicyError('application_model_provider_mismatch')


def tier_model(tier: str, fallback_model: str, cfg=None, *, anthropic: bool = False) -> tuple[str, str, str]:
    """Use the actual provider's scoring pool when available."""
    check_model(fallback_model, anthropic=anthropic)
    level, effort = TIERS.get(tier, TIERS['balanced'])
    if cfg is not None:
        from ..router import NoEligibleModel, score_models
        try:
            policy = score_models(level, cfg, anthropic=anthropic)
        except NoEligibleModel as exc:
            raise TeamPolicyError('application_team_no_eligible_model') from exc
        return policy['selected_model'], effort, f'{level} 수준 품질·비용 점수 최고 모델'
    return fallback_model, effort, '설정된 역할 모델'


def normalize(team: dict | None, *, level: int, distinct_frames: bool, models: dict[str, str], cfg=None,
              anthropic: bool = False, remaining_calls: int = 5, efforts: dict[str, str] | None = None) -> dict:
    """Reserve one patch call, then fit optional team roles around the required investigation."""
    proposed = team if isinstance(team, dict) else {}
    rows, enforced = {}, []
    for row in proposed.get('roles') or []:
        if not isinstance(row, dict) or row.get('role') not in ROLES or row['role'] in rows:
            continue
        role = row['role']
        rows[role] = {'role': role, 'tier': row.get('tier') if row.get('tier') in TIERS else 'balanced',
                      'purpose_ko': str(row.get('purpose_ko') or DEFAULT_PURPOSE[role])[:200], 'added_by': 'ai'}
    ai = bool(rows)

    def ensure(role, tier, why=None):
        if role not in rows:
            rows[role] = {'role': role, 'tier': tier, 'purpose_ko': DEFAULT_PURPOSE[role], 'added_by': 'rule'}
            if why:
                enforced.append(why)

    if not ai:
        for role in ('analyst', *(['specialist'] if level >= 2 else []), 'critic', 'verifier'):
            ensure(role, 'high' if level >= 2 and role in ('specialist', 'critic') else 'balanced')
        enforced.append('AI 팀 제안이 없어 기본 팀을 썼습니다.')
    if distinct_frames:
        ensure('specialist', 'high', '서로 다른 위치에서 독립 예외가 관측돼 심층 원인 추론을 넣었습니다.')
    if not {'analyst', 'specialist'}.intersection(rows):
        ensure('analyst', 'balanced', '수정 가능성을 판단할 원인 분석을 넣었습니다.')
    if level >= 2:
        ensure('critic', 'high', '수준 2 이상이라 반론 검토를 넣었습니다.')
    ensure('verifier', 'balanced', '독립 검증은 항상 넣습니다.')

    cause_role = 'specialist' if distinct_frames or 'analyst' not in rows else 'analyst'
    required = {cause_role, 'verifier'}
    if level >= 2:
        required.add('critic')
    extra_slots = remaining_calls - 1 - len(required)
    if extra_slots < 0:
        raise TeamPolicyError('analysis_call_budget_exhausted')
    optional = [role for role in rows if role not in required]
    if len(optional) > extra_slots:
        enforced.append('남은 호출 수에서 필수 분석·검증과 수정을 확보해 선택 역할을 줄였습니다.')
    selected = required.union(optional[:extra_slots])
    order = [role for role in rows if role in selected and role in ('analyst', 'specialist')]
    if 'critic' in selected:
        order.append('critic')
    order.append('verifier')
    team_rows = []
    for role in order:
        row = rows[role]
        try:
            configured_model = models.get(role) or ''
            if ai:
                model, effort, reason = tier_model(row['tier'], configured_model, cfg, anthropic=anthropic)
            else:
                check_model(configured_model, anthropic=anthropic)
                model, effort, reason = configured_model, (efforts or {}).get(role), '설정된 역할 모델'
        except TeamPolicyError as exc:
            raise TeamPolicyError(exc.code, role) from exc
        team_rows.append({**row, 'model': model, 'effort': effort, 'model_reason_ko': reason})
    template = proposed.get('template') if proposed.get('template') in TEMPLATES else None
    return {'template': template, 'why_ko': str(proposed.get('why_ko') or '')[:400] or None, 'roles': team_rows,
            'enforced_ko': enforced, 'proposed_by': 'ai' if ai else 'rule'}
