"""코드 수정 기능의 배포 단계(dev → prd)와 release 절차 버전의 단일 정의.

Kubernetes 관제 대상은 여기가 아니라 설정의 `target_namespaces`가 정한다. 이름은 자유롭다.
순수 모듈: DB·네트워크·설정을 import하지 않는다.
"""
from __future__ import annotations

ACTIVE_ENVIRONMENTS: tuple[str, ...] = ('dev', 'prd')
RETIRED_ENVIRONMENTS: tuple[str, ...] = ()
# 화면·CSV 필터 표시 순서(과거 승격 순서 유지).
HISTORICAL_ENVIRONMENTS: tuple[str, ...] = ('dev', 'prd')

LEGACY_RELEASE_PROTOCOL = 'dev-stg-prd/v1'
RELEASE_PROTOCOL = 'dev-prd/v2'
# dev 사람 시험 대신 실행기의 실제 dev 화면 QA 영수증과 prd 위험 그림을 승인 근거로 쓰는 절차.
# 기존 v2 기록(사람 dev 시험 대기 포함)은 그대로 v2로 진행·조회한다. 새 release에서만 선택한다.
QA_RELEASE_PROTOCOL = 'dev-qa-prd/v3'
ACTIVE_RELEASE_PROTOCOLS: tuple[str, ...] = (RELEASE_PROTOCOL, QA_RELEASE_PROTOCOL)
PROTOCOL_STAGES = {LEGACY_RELEASE_PROTOCOL: ('dev', 'stg', 'prd'), RELEASE_PROTOCOL: ('dev', 'prd'),
                   QA_RELEASE_PROTOCOL: ('dev', 'prd')}
# 사람 사용자 시험을 수행하는 환경(프로토콜별). prd 승인 직전 단계다. v3는 사람 시험이 없다.
USER_TEST_ENVIRONMENT = {LEGACY_RELEASE_PROTOCOL: 'stg', RELEASE_PROTOCOL: 'dev'}
RETIRED_CODE = 'environment_retired'


def is_active(environment: str | None) -> bool:
    return environment in ACTIVE_ENVIRONMENTS


def is_retired(environment: str | None) -> bool:
    return environment in RETIRED_ENVIRONMENTS


def is_known(environment: str | None) -> bool:
    return environment in HISTORICAL_ENVIRONMENTS


def release_protocol(release: dict | None) -> str:
    """protocol 필드가 없는 기존 release는 v1(dev→stg→prd) 기록으로 읽는다. 기록을 다시 쓰지 않는다."""
    value = (release or {}).get('protocol')
    return value if value in PROTOCOL_STAGES else LEGACY_RELEASE_PROTOCOL


def previous_stage(protocol: str, stage: str) -> str | None:
    stages = PROTOCOL_STAGES.get(protocol, ())
    if stage not in stages:
        return None
    index = stages.index(stage)
    return stages[index - 1] if index else None


def next_stage(protocol: str, stage: str) -> str | None:
    stages = PROTOCOL_STAGES.get(protocol, ())
    if stage not in stages:
        return None
    index = stages.index(stage)
    return stages[index + 1] if index + 1 < len(stages) else None
