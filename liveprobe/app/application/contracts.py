"""버전 1 공개 API 입력 및 runner 결과의 검증 가능한 JSON 계약."""
from typing import Any, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from .safety import text_sha

KINDS = ('collect', 'source', 'test_build', 'deploy', 'verify', 'reconcile', 'qa', 'recovery', 'investigate', 'current_version_check',
         'publish_pr', 'merge_pr')


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class HumanSessionStart(Strict):
    scope: Literal['incident:read', 'incident:create', 'tester', 'prd-approver', 'operator']


class HumanSessionApprove(HumanSessionStart):
    user_code: str = Field(min_length=8, max_length=9)


class Signal(Strict):
    source: str = Field(min_length=1, max_length=128)
    observed_at: AwareDatetime
    sample: str = Field(min_length=1, max_length=4000)
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')

    @model_validator(mode='after')
    def matching_hash(self):
        if text_sha(self.sample) != self.sha256:
            raise ValueError('signal_hash_invalid')
        return self


class CreateIncident(Strict):
    environment: Literal['dev', 'prd']
    service: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=4000)
    reproduction: str | None = None
    signal: Signal | None = None
    source_image: str | None = Field(default=None, max_length=400,
                                    pattern=r'^[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}$')


class Claim(Strict):
    worker_id: str = Field(min_length=1, max_length=100, pattern=r'^[A-Za-z0-9._-]+$')
    capabilities: list[Literal['collect', 'source', 'test_build', 'deploy', 'verify', 'reconcile', 'qa', 'recovery','investigate','current_version_check',
                               'publish_pr', 'merge_pr']] = Field(min_length=1, max_length=12)
    evaluation_write_guard: bool = False
    evaluation_dispatch_fence: bool = False


class Lease(Strict):
    lease_token: str = Field(min_length=16, max_length=128)
    fencing_token: int = Field(ge=1)


class WriteTarget(Strict):
    namespace: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    uid: str = Field(min_length=1, max_length=128)
    resource_version: str | None = Field(default=None, min_length=1, max_length=128)
    image_field: str = Field(pattern=r'^/spec/template/spec/containers/[0-9]+/image$')
    fields: list[str] = Field(min_length=1, max_length=4)


class Heartbeat(Lease):
    start_write: bool = Field(default=False, strict=True)
    write_target: WriteTarget | None = None
    dispatch_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    finish_dispatch: bool = Field(default=False, strict=True)
    dispatch_transport_unknown: bool = Field(default=False, strict=True)


class Progress(Lease):
    seq: int = Field(ge=1, le=10000)
    phase: str = Field(min_length=1,max_length=48)
    file: str | None = Field(default=None,max_length=360)


class Report(Lease):
    result: dict[str, Any]


class ArtifactUpload(Lease):
    """One QA step screenshot (PNG, at most 300 KB) for a hash the receipt will name."""
    flow_id: str = Field(pattern=r'^[A-Za-z0-9._-]{1,100}$')
    step_id: str = Field(pattern=r'^[a-z_]{1,32}$')
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    png_base64: str = Field(min_length=8, max_length=410000)


class Target(Strict):
    environment: Literal['dev', 'stg', 'prd']
    service: str
    system: str
    uid: str = Field(min_length=1, max_length=128)
    resource_version: str = Field(min_length=1, max_length=128)
    container: str = Field(min_length=1, max_length=128)
    image: str = Field(pattern=r'^\S+@sha256:[a-f0-9]{64}$')
    template_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


class UserTest(Strict):
    release_id: str
    artifact_sha256: str
    plan_sha256: str
    image: str
    passed: bool = Field(strict=True)
    notes_ko: str = Field(min_length=1, max_length=4000)


class EndRelease(Strict):
    release_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=500)


class RestoreEvidence(Strict):
    release_id: str = Field(min_length=1, max_length=128)
    plan_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    backup_ref: str = Field(min_length=1, max_length=500)
    restore_check_ko: str = Field(min_length=1, max_length=2000)
    confirmed: bool = Field(strict=True)


class Approval(Strict):
    # v2: user_test_id. v3: qa_receipt_id + risk_sha256 of the exact QA receipt and prd risk picture reviewed.
    user_test_id: str | None = None
    release_id: str
    artifact_sha256: str
    plan_sha256: str
    image: str
    qa_receipt_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    risk_sha256: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    restore_evidence: RestoreEvidence | None = None
    # Policy v2: the PR the operator saw (optional; when given it must match the release's PR).
    pr_number: int | None = Field(default=None, ge=1, lt=2**31)
    pr_head: str | None = Field(default=None, pattern=r'^[a-f0-9]{40}$')


class CurrentVersionRequest(Strict):
    request_id: str = Field(pattern=r'^[A-Za-z0-9_-]{8,64}$')
    release_id: str | None = Field(max_length=128)


class Supplement(Strict):
    request_id: str = Field(pattern=r'^[A-Za-z0-9_-]{8,64}$')
    kind: Literal['revise', 'rerun_qa', 'answer'] = 'revise'
    note_ko: str = Field(min_length=1, max_length=4000)
    question_id: str | None = Field(default=None, min_length=1, max_length=128)
    round: int | None = Field(default=None, strict=True, ge=1)
    release_id: str | None = Field(default=None, min_length=1, max_length=128)
    plan_sha256: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')

    @model_validator(mode='after')
    def answer_binding(self):
        if self.kind == 'answer':
            if not self.question_id or self.round is None or (self.release_id is None) != (self.plan_sha256 is None):
                raise ValueError('question_id and round are required, with both release_id and plan_sha256 for a release')
        elif any(value is not None for value in (self.question_id, self.round, self.release_id, self.plan_sha256)):
            raise ValueError('question binding only applies to answers')
        return self


class ErrorResponse(Strict):
    code: str
    message_ko: str


class IncidentResponse(Strict):
    id: str
    state: str
    created_at: float
    environment: str
    service: str
    system: str
    reason: str
    handoff_classification: dict[str, Any] | None = None
    stages: list[dict[str, Any]] = []
    error: dict[str, Any] | None = None
    data: dict[str, Any] = {}


class JobResponse(Strict):
    id: str
    kind: str
    incident_id: str
    payload: dict[str, Any]
    lease_token: str
    fencing_token: int
    idempotency_key: str
    lease_expires_at: float
    evaluation_origin: bool = False


class ClaimResponse(Strict):
    job: JobResponse | None


class ReadyChecks(Strict):
    database: bool
    human_identity: bool
    machine_identity: bool
    profiles: bool
    model: bool
    runner: bool


class ModelStatus(Strict):
    state: Literal['unconfigured', 'configured_unverified', 'recent_success', 'recent_failure', 'unknown']
    configured: bool
    last_success_at: float | None = None
    last_failure_at: float | None = None
    last_failure_code: str | None = None


class WaitingPeople(Strict):
    awaiting_user_test: int
    awaiting_prd_approval: int


class ReadyResponse(Strict):
    ready: bool
    mode: Literal['isolated_test', 'runtime']
    checks: ReadyChecks
    code: str | None = None
    message_ko: str | None = None
    model_status: ModelStatus | None = None
    waiting_people: WaitingPeople | None = None


class CatalogResponse(Strict):
    historical_environments: list[str] = []
    systems: list[str]
    services: list[dict[str, Any]]
    environments: list[str]
    catalog_sha256: str
    profiles_configured: bool


class EventsResponse(Strict):
    events: list[dict[str, Any]]


class ReleaseResponse(Strict):
    incident_id: str
    state: str
    release: dict[str, Any] | None
    direct_prd_approval_available: bool = False
    waiting_on_environments: list[str] = Field(default_factory=list)
    # 실패하여 release가 생성되지 않은 시험도 정제 원장으로 조회한다.
    test_build: dict[str, Any] | None = None


class Receipt(Strict):
    job_id: str
    incident_id: str
    result_sha256: str
    state: str
    accepted_at: float
