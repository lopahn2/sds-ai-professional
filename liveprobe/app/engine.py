"""Incident engine: signal intake, settle window, evidence, routing, workflows, safety, persistence."""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import ValidationError
from sqlalchemy import BigInteger, cast, func, or_, select

from . import db, k8s
from . import business_http
from .config import AppConfig, Settings
from .db import audit
from .evidence import Bundle, _DeadlineReads, collect, compact_summary, freeze_collection
from .evidence_relations import RunScope
from .evidence_workload import WORKLOAD_KINDS, target_options
from .incidents import (ADMISSION_WEBHOOK_FAILURE, CNI_EVENT_SOURCE, CNI_VERSION_MISMATCH,
                        DISK_PRESSURE_EVICTION, DISK_PRESSURE_SOURCE,
                        HPA_METRICS_BLOCKED, HPA_METRICS_SOURCE, NODE_STARTUP_BLOCKED,
                        NODE_STARTUP_FINGERPRINT_PREFIX, NODE_STARTUP_SOURCE,
                        PROXY_LDS_REJECTED, REASON_CLASS,
                        RETIRED_INGRESS_API, Signal, ingest)
from .llm import AGENT_SCHEMA, ROUTER_SCHEMA, AgentOutput, LLMError, RouterOutput, estimate_cost
from .log_transport import is_log_transport_diagnostic
from .models import INCIDENT_CLOSED_STATES, Action, AgentRun, AuditLog, Citation, Evidence, Incident, IncidentEvent, RoutingDecision, WorkflowRun
from .lifecycle import transition, update_run
from .rag import RAG
from .agent_groups import (GROUP_DOCUMENT_CHARS, GROUP_EVIDENCE_CHARS, GROUP_SCHEMA, EvidenceStore, GroupController,
                           GroupMessage, StopGroup, check_citations, run_group)
from .analysis_acceptance import MULTIPLE_CANDIDATES, MULTIPLE_CANDIDATES_REASON
from .config import RoleModel
from .redact import redact, redact_obj
from . import router as R
from .route_latency import (ALERT as ROUTE_LATENCY_ALERT, METRIC as ROUTE_LATENCY_METRIC,
                            RECORDING_INTERVAL_SECONDS, observed_routes)
from . import safety
from .sse import broker
from . import runlog
from .evalguard import evaluation_lock_active
from .proposals import bounds_text
from .workflows import AgentCall, build_high_risk_graph, build_simple_graph, build_single_graph

log = logging.getLogger(__name__)


# Minimum settling time for plans without a workload rollout.
PLAN_SETTLE_SECONDS = 20
# Closing-64: recovery metrics are 1-minute PromQL rates. A change with no rollout has no completion point after which
# clients have moved, so its first recovery read waits until the whole rate window lies after the settle period.
RECOVERY_RATE_WINDOW_SECONDS = 60
POST_ACTION_CHECKS = 5      # pairs of reads, one recording interval apart, after a direct action
PLAN_ROLLOUT_POLL_SECONDS = 3


def _recovery_metric_options(signals) -> dict:
    from .observed_recovery import HTTP_SIGNALS

    return {option: True for option, needed in (
        ('include_route_latency', ROUTE_LATENCY_ALERT in signals),
        ('include_business_http', bool(HTTP_SIGNALS.intersection(signals))),
    ) if needed}


def _plan_rollout_complete(kube, namespace, kind, name, uid) -> bool:
    read_workload = kube.get_statefulset if kind == "StatefulSet" else kube.get_deployment
    workload = read_workload(namespace, name)
    if not workload:
        return False
    md, spec, status = workload["metadata"], workload["spec"], workload.get("status") or {}
    generation, observed = md.get("generation"), status.get("observedGeneration")
    desired = spec.get("replicas", 1)
    if ((uid and md.get("uid") != uid) or generation is None or observed != generation
            or any((status.get(field) or 0) != desired
                   for field in ("replicas", "updatedReplicas", "availableReplicas"))):
        return False
    if kind == "StatefulSet":
        revision = status.get("updateRevision")
        return bool(revision and status.get("currentRevision") == revision
                    and (status.get("currentReplicas") or 0) == desired)
    revision = k8s.revision_of(workload)
    template = k8s.strip_template(spec.get("template"))
    old_sets = {rs["metadata"]["name"] for rs in kube.list_replicasets(namespace)
                if k8s.owner_of(rs, "Deployment") == name
                and ((revision and k8s.revision_of(rs) != revision)
                     or k8s.strip_template(rs["spec"].get("template")) != template)}
    return not old_sets or not any(
        k8s.owner_of(pod, "ReplicaSet") in old_sets
        and (pod.get("status") or {}).get("phase") not in {"Succeeded", "Failed"}
        for pod in kube.list_pods(namespace))


@dataclass
class _WorkerAttempt:
    engine: Engine
    incident_id: int
    workflow_run_id: int | None = None


# 예외 객체나 Engine 공용 필드가 아닌, 이번 public process 호출만의 소유권 통로.
_worker_attempt: ContextVar[_WorkerAttempt | None] = ContextVar("worker_attempt", default=None)


@dataclass(frozen=True)
class _QueuePlacement:
    target: tuple[str, str]
    image_pull: bool

    @classmethod
    def for_incident(cls, inc: Incident) -> _QueuePlacement:
        reasons = inc.signal_reasons or []
        # A scheduling hint only. Evidence collection, routing and action policy
        # still evaluate the complete incident, including newly observed signals.
        image_pull = inc.status == "open" and bool(reasons) and all(
            REASON_CLASS.get(reason) == "image" for reason in reasons
        )
        return cls((inc.namespace, inc.workload), image_pull)


@dataclass
class _PendingIncident:
    placement: _QueuePlacement
    ready_at: float
    running: bool = False


class Engine:
    def __init__(self, cfg: AppConfig, settings: Settings, kube: Any, provider: Any, rag: RAG | None):
        self.cfg, self.settings, self.kube, self.provider, self.rag = cfg, settings, kube, provider, rag
        self._scheduled: dict[int, _PendingIncident] = {}
        self._work_changed = threading.Condition()
        self._stop = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._image_worker: threading.Thread | None = None
        self._cleanup_pending: set[int] = set()
        # Evaluation harness only (app/evalrun.py): restrict RAG kinds, capture the evidence store of the last run.
        self.exec_kube = None    # SafeActionKube (separate write identity) or None => typed actions are denied
        self.rag_kinds: list[str] | None = None
        # Memory sources the memory channel may match (None = all, incl. past analyses).
        self.memory_sources: list[str] | None = None
        self.memory_incident_ids: list[int] | None = None
        self.audit_memory_searches = False
        self.evaluation_rag: str | None = None
        self.evaluation_corpus_pin: dict | None = None
        self.capture: dict | None = None
        self.model_snapshot: dict | None = None
        self._workflow_run_id: int | None = None
        self.interpret_worker = None   # P15 display-only Korean readings (InterpretWorker); None in evaluation
        self.evidence_flow_snapshot = None
        self.evidence_dependency_executor = None

    # ------------------------------------------------------------------ intake
    def on_signal(self, sig: Signal) -> None:
        if evaluation_lock_active():  # Legacy global campaign. Scoped leases are checked atomically in ingest.
            return
        with db.session() as s:
            inc, outcome = ingest(s, self.cfg, sig, kube=self.kube)
            iid = inc.id if inc else None
            placement = _QueuePlacement.for_incident(inc) if inc else None
        if outcome == "created" and iid and placement:
            broker.publish(iid, "created", "open")
            self.schedule(iid, delay=self.cfg.settle_seconds, placement=placement)
            # A concurrent merge may have committed before this creator registered.
            if placement.image_pull and not self._image_signal_current(iid):
                self._demote(iid)
        elif outcome == "merged" and iid and placement:
            if not placement.image_pull:
                self._demote(iid)
            broker.publish(iid, "updated")

    def schedule(self, incident_id: int, delay: float = 0, *, placement: _QueuePlacement | None = None) -> None:
        if placement is None:
            with db.session() as s:
                inc = s.get(Incident, incident_id)
                if inc is None or NODE_STARTUP_BLOCKED in (inc.signal_reasons or []):
                    return
                placement = _QueuePlacement.for_incident(inc)
        if placement.target[0] in self.cfg.historical_namespaces:
            return
        with self._work_changed:
            if self._stop.is_set() or incident_id in self._scheduled:
                return
            self._scheduled[incident_id] = _PendingIncident(placement, time.monotonic() + delay)
            self._work_changed.notify_all()

    def _image_signal_current(self, iid: int) -> bool:
        try:
            with db.session() as s:
                inc = s.get(Incident, iid)
                return inc is not None and _QueuePlacement.for_incident(inc).image_pull
        except Exception:
            log.warning("사건 %s의 이미지 신호 재확인을 일반 작업자로 넘깁니다.", iid)
            return False

    def _demote(self, iid: int) -> None:
        with self._work_changed:
            task = self._scheduled.get(iid)
            if task and task.placement.image_pull:
                task.placement = _QueuePlacement(task.placement.target, False)
                self._work_changed.notify_all()

    def _claim(self, image_lane: bool) -> int | None:
        with self._work_changed:
            while not self._stop.is_set():
                now = time.monotonic()
                next_deadline = None
                seen_targets = set()
                # Insertion order is FIFO per workload, even across the two lanes.
                # A claimed or settling head blocks only its own target.
                for iid, task in self._scheduled.items():
                    target = task.placement.target
                    if target in seen_targets:
                        continue
                    seen_targets.add(target)
                    if task.running or task.placement.image_pull != image_lane:
                        continue
                    if task.ready_at <= now:
                        task.running = True
                        return iid
                    if next_deadline is None or task.ready_at < next_deadline:
                        next_deadline = task.ready_at
                self._work_changed.wait(None if next_deadline is None else max(0, next_deadline - time.monotonic()))
        return None

    def start(self) -> None:
        with self._work_changed:
            # 한 Engine의 시작은 한 번뿐이다. 죽은 작업자를 조용히 재시작하지 않는다.
            if self._worker_thread is not None or self._stop.is_set():
                return
            self._worker_thread = threading.Thread(target=self._worker, name="incident-worker", daemon=True)
            self._image_worker = threading.Thread(target=self._worker, args=(True,),
                                                  name="incident-image-pull", daemon=True)
            self._worker_thread.start()
            self._image_worker.start()

    def stop(self) -> None:
        with self._work_changed:
            self._stop.set()
            self._work_changed.notify_all()

    def worker_health(self) -> dict[str, bool]:
        with self._work_changed:
            alive = all(t is not None and t.is_alive()
                        for t in (self._worker_thread, self._image_worker))
            pending = bool(self._cleanup_pending)
            return {"alive": alive, "cleanup_pending": pending,
                    "ready": alive and not pending and not self._stop.is_set()}

    def recover_on_startup(self) -> None:
        """Explicit handling of incidents interrupted by a restart (never silent, never replay actions).

        Every recovery transition is also published as a durable SSE event (after the recovery
        commit) so connected dashboards learn of it and cursor replay includes it.
        """
        failed_ids: list[int] = []
        action_ids: list[int] = []
        run_ids: list[int] = []
        reopened_ids: list[int] = []
        stopped_reinvestigations: set[int] = set()
        pending: dict[int, tuple[float, _QueuePlacement]] = {}
        with db.session() as s:
            historical = self.cfg.historical_namespaces
            active = (Incident.namespace.not_in(historical) & Incident.evaluation_run_id.is_(None)
                      & ~Incident.fingerprint.startswith(NODE_STARTUP_FINGERPRINT_PREFIX))
            action_scope = (Incident.evaluation_run_id.is_(None)
                            & ~Incident.fingerprint.startswith(NODE_STARTUP_FINGERPRINT_PREFIX))
            from . import reinvestigation as RI, remediation_plans as plans
            from .models import OperatorQuestion, RunControl
            self._repair_recovered_reinvestigations(s, active)
            for question in s.scalars(select(OperatorQuestion).join(Incident, Incident.id == OperatorQuestion.incident_id)
                .where(active, OperatorQuestion.retry_state == "claimed", OperatorQuestion.retry_run_id.is_(None))
                .with_for_update(of=(Incident, OperatorQuestion))):
                inc = s.get(Incident, question.incident_id)
                control = s.get(RunControl, inc.id)
                if control is not None and control.state == "stopping":
                    if question.status in {"open", "reinvestigating"}:
                        RI.withdraw_for_stop(question)
                    else:
                        RI.cancel_retry(question)
                    stopped_reinvestigations.add(inc.id)
                    continue
                if question.status == "reinvestigating" and inc.status == "analyzing":
                    transition(inc, "awaiting_operator")
                    question.status = "open"
                    inc.status_reason = plans.question_text(question.reason_code)
                    reopened_ids.append(inc.id)
                question.retry_state = ("scheduled" if question.status == "open" and inc.status == "awaiting_operator"
                                        else "cancelled")
            for inc in s.scalars(select(Incident).where(Incident.status.in_(("analyzing", "acting")),
                                                       active).with_for_update(of=Incident)):
                prev = inc.status
                read_run = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == inc.id,
                    WorkflowRun.status.in_(("running", "resume_pending"))).order_by(WorkflowRun.id.desc())
                    .limit(1).with_for_update())
                if read_run is None and inc.id in stopped_reinvestigations:
                    continue
                control = s.get(RunControl, inc.id)
                stopping = control is not None and control.state == "stopping"
                if read_run is None and stopping:
                    # A previous recovery may have committed the interrupted row before finalizing stop.
                    latest = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == inc.id)
                                      .order_by(WorkflowRun.id.desc()).limit(1))
                    if latest is not None and latest.phase == "reinvestigation_interrupted":
                        stopped_reinvestigations.add(inc.id)
                        continue
                if read_run is not None and (read_run.snapshot or {}).get("reinvestigation"):
                    self._reopen_reinvestigation(s, inc, read_run, stopping=stopping)
                    if stopping:
                        stopped_reinvestigations.add(inc.id)
                    else:
                        reopened_ids.append(inc.id)
                    continue
                if (prev == 'analyzing' and read_run and 'collection' in (read_run.snapshot or {})
                        and (read_run.snapshot or {}).get('execution')
                        and s.scalar(select(Action.id).where(Action.incident_id == inc.id).limit(1)) is None):
                    read_run.status, read_run.phase = 'resume_pending', 'analysis'
                    read_run.reason = '완료된 읽기 자료 재사용 대기; 쓰기 재실행 없음'
                    pending[inc.id] = (0, _QueuePlacement.for_incident(inc))
                    audit(s, 'liveprobe', 'analysis_resume_pending', inc.id, workflow_run_id=read_run.id)
                    continue
                transition(inc, "failed")
                inc.status_reason = f"LiveProbe restarted while incident was '{prev}'; marked failed (no replay)"
                update_run(s, inc.id, "failed", prev, inc.status_reason)
                audit(s, "liveprobe", "incident_interrupted", inc.id, previous_status=prev)
                failed_ids.append(inc.id)
            for act in s.scalars(select(Action).join(Incident, Incident.id == Action.incident_id)
                                 .where(Action.status.in_(("executing", "approved")),
                                        action_scope)):
                act.status = "failed"
                act.reason = "LiveProbe restarted during action; outcome indeterminate, inspect target manually"
                act.after_state = {**(act.after_state or {}), 'reconciliation': {
                    'status': 'required', 'write_outcome': 'unknown'}}
                audit(s, "liveprobe", "action_interrupted", act.incident_id, action_id=act.id,
                      reconciliation='required', write_outcome='unknown')
                run = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == act.incident_id)
                               .order_by(WorkflowRun.id.desc()).limit(1))
                if run:
                    previous = (run.snapshot or {}).get('write_reconciliation') or {}
                    run.snapshot = {**(run.snapshot or {}), 'write_reconciliation': {
                        'action_ids': sorted(set([*previous.get('action_ids', []), act.id])), 'status': 'required'}}
                action_ids.append(act.incident_id)
            for run in s.scalars(select(WorkflowRun).join(Incident, Incident.id == WorkflowRun.incident_id)
                                 .where(WorkflowRun.status == "running", active)):
                run.status, run.reason = "failed", "LiveProbe restarted; work not replayed"
                run_ids.append(run.incident_id)
            for inc in s.scalars(select(Incident).where(Incident.status == "open", active)
                                 .order_by(Incident.id)):
                pending[inc.id] = (self.cfg.settle_seconds, _QueuePlacement.for_incident(inc))
        for iid in sorted(stopped_reinvestigations):
            runlog.finalize_stop(iid)
        for iid in reopened_ids:
            broker.publish(iid, "updated", "awaiting_operator")
            runlog.emit(iid, "note", "LiveProbe가 재시작되어 다시 조사할 수 있습니다.", {"reinvestigation_interrupted": True})
        for iid in dict.fromkeys(failed_ids):
            broker.publish(iid, "failed", "failed")
        # Interrupted actions/runs whose incident was not itself failed above (e.g. action_pending).
        for iid in dict.fromkeys(action_ids):
            if iid not in failed_ids:
                broker.publish(iid, "action")
        for iid in dict.fromkeys(run_ids):
            if iid not in failed_ids and iid not in action_ids:
                broker.publish(iid, "updated")
        for iid, (delay, placement) in pending.items():
            self.schedule(iid, delay=delay, placement=placement)

    @staticmethod
    def _repair_recovered_reinvestigations(s, incident_scope):
        """Settle questions whose recovery committed before the worker answered them."""
        from .models import OperatorQuestion

        recovered = ("resolved", "recovery_review")
        questions = s.scalars(select(OperatorQuestion)
            .join(Incident, Incident.id == OperatorQuestion.incident_id)
            .join(WorkflowRun, WorkflowRun.incident_id == Incident.id)
            .where(incident_scope, OperatorQuestion.status == "reinvestigating",
                   Incident.status.in_(recovered), WorkflowRun.status == "succeeded", WorkflowRun.phase.in_(recovered),
                   WorkflowRun.snapshot["reinvestigation"].as_boolean().is_(True),
                   cast(WorkflowRun.snapshot["question_id"].as_string(), BigInteger) == OperatorQuestion.id,
                   (OperatorQuestion.retry_state.is_distinct_from("claimed")
                    | (OperatorQuestion.retry_run_id == WorkflowRun.id)))
            .with_for_update(of=(Incident, OperatorQuestion)))
        for question in questions:
            if question.retry_state == "claimed":
                question.retry_state = "done"
            question.status = "answered"

    def _worker(self, image_lane: bool = False) -> None:
        while not self._stop.is_set():
            iid = self._claim(image_lane)
            if iid is None or self._stop.is_set():
                return
            if image_lane:
                image_only = self._image_signal_current(iid)
                with self._work_changed:
                    task = self._scheduled[iid]
                    if not image_only or not task.placement.image_pull:
                        task.placement = _QueuePlacement(task.placement.target, False)
                        task.running = False
                        self._work_changed.notify_all()
                        continue
                    if self._stop.is_set():
                        return
            attempt = _WorkerAttempt(self, iid)
            token = _worker_attempt.set(attempt)
            try:
                self.process(iid)
            except runlog.RunStopped as stop:
                self._finish_worker(iid, stop, worker_run_id=attempt.workflow_run_id)
            except Exception as e:  # noqa: BLE001
                log.error("사건 %s 처리 실패; 종료 기록을 확인합니다.", iid)
                self._finish_worker(iid, e, worker_run_id=attempt.workflow_run_id)
            finally:
                _worker_attempt.reset(token)
                with self._work_changed:
                    if iid not in self._cleanup_pending:
                        del self._scheduled[iid]
                        self._work_changed.notify_all()

    def _finish_worker(self, iid: int, error: Exception, *, worker_run_id: int | None = None) -> None:
        # 처리 자체는 재실행하지 않는다. 종료 기록만 새 트랜잭션에서 재확인한다.
        with self._work_changed:
            self._cleanup_pending.add(iid)
        while not self._stop.is_set():
            try:
                if isinstance(error, runlog.RunStopped):
                    result = runlog.finalize_stop_result(iid, worker_run_id=worker_run_id,
                                                  reason="운영자 중단")
                else:
                    result = self._record_worker_failure(iid, error,
                        worker_run_id=worker_run_id)
                if (isinstance(result, runlog.CleanupResult) and result.pending
                        and not isinstance(error, runlog.RunStopped)):
                    if self._stop.wait(1.0):
                        return
                    continue
                # 중단 소유 실행의 종료는 확정됐다. 남은 외부 조치/다른 실행은
                # callback·수동 조정이 재확인하며 사건은 비종결로 둔다.
                # DB 예외(아래 except)는 여전히 정리 확정 전 다음 사건을 막는다.
                with self._work_changed:
                    self._cleanup_pending.discard(iid)
                return
            except Exception:  # noqa: BLE001
                log.warning("사건 %s 종료 기록 보류; 저장소 재확인을 기다립니다.", iid)
                if self._stop.wait(1.0):
                    return

    def _record_worker_failure(self, iid: int, error: Exception, *,
                               worker_run_id: int | None = None) -> runlog.CleanupResult:
        # Broker와 같은 순서로 직렬화하고 사건·감사·재생 이벤트를 함께 확정한다.
        # commit 응답이 유실돼도 다음 조회는 terminal을 보므로 중복 기록하지 않는다.
        with broker._lock, db.session() as s:
            inc = s.scalar(select(Incident).where(Incident.id == iid).with_for_update())
            if inc is None:
                return runlog.CleanupResult.MISSING
            if worker_run_id is not None:
                run = s.scalar(select(WorkflowRun).where(WorkflowRun.id == worker_run_id).with_for_update())
                # rollback으로 사라진 ID와 취득 후 사건 연결 불일치는 다르다.
                if run is not None and run.incident_id != iid:
                    blocker = runlog.cleanup_blocker_locked(s, iid)
                    return blocker if blocker is not None else runlog.CleanupResult.INSPECTION_REQUIRED
                if run is not None and run.status in ("running", "resume_pending"):
                    run.status, run.phase, run.reason = "failed", "error", "내부 처리 오류"
            blocker = runlog.cleanup_blocker_locked(s, iid)
            if blocker is not None:
                return blocker
            if inc.status in INCIDENT_CLOSED_STATES:
                return runlog.CleanupResult.ALREADY_TERMINAL
            transition(inc, "failed")
            kind = type(error).__name__
            if kind not in {"OperationalError", "InterfaceError", "RuntimeError", "ValueError", "TimeoutError", "LLMError"}:
                kind = "Exception"
            inc.status_reason = f"내부 처리 오류 ({kind})"
            audit(s, "liveprobe", "incident_failed", iid, error=inc.status_reason)
            s.add(IncidentEvent(incident_id=iid, event="failed", status="failed"))
        # publish()는 별도 DB 쓰기이므로 재호출하지 않는다. 확정된 이벤트만 전달한다.
        loop = broker._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(broker._deliver, {"incident_id": iid, "event": "failed", "status": "failed"})
            except RuntimeError:
                log.warning("사건 %s 실패 기록 확정; 실시간 알림은 재생 조회로 확인합니다.", iid)
        return runlog.CleanupResult.COMPLETED

    # ------------------------------------------------------------ processing
    def _handoff_observed_authority(self, iid: int, ns: str, signal: str) -> None:
        from .admission_audit import SOURCE as ADMISSION_SOURCE
        from .handoff_classes import AUTHORITY_BOUNDARY, record

        if signal == ADMISSION_WEBHOOK_FAILURE:
            source, label, target_field = ADMISSION_SOURCE, "Kubernetes API 감사", "resource"
            summary = "Kubernetes API가 승인 웹훅을 호출하지 못해 리소스 변경 요청이 실패했습니다."
            boundary = "승인 웹훅 설정은 클러스터 범위라 운영자 확인이 필요합니다."
            reason_code = "admission_webhook_cluster_authority"
            next_step = "대상 승인 웹훅의 응답 버전·TLS·서비스 상태를 확인하세요."
            observed_field = "api_response_observed"
        elif signal == RETIRED_INGRESS_API:
            source, label, target_field = ADMISSION_SOURCE, "Kubernetes API 감사", "requested_api_version"
            summary = "클러스터가 더 이상 제공하지 않는 Ingress API로 변경을 요청해 적용에 실패했습니다."
            boundary = "요청 메타데이터에서 원본 선언과 배포 경로를 확인할 수 없어 변경 권한을 가진 운영자의 확인이 필요합니다."
            reason_code = "retired_ingress_manifest_authority"
            next_step = "배포 원본의 Ingress 선언을 networking.k8s.io/v1 형식으로 이전하고 실제 적용과 라우팅을 확인하세요."
            observed_field = "retired_ingress_api_rejection_observed"
        elif signal == CNI_VERSION_MISMATCH:
            source, label, target_field = CNI_EVENT_SOURCE, "kubelet CNI 경고", "node"
            summary = "노드의 CNI 설정 버전을 플러그인이 지원하지 않아 Pod 네트워크를 준비하지 못했습니다."
            boundary = "노드 CNI 설정은 클러스터 권한 범위라 운영자 확인이 필요합니다."
            reason_code = "node_cni_cluster_authority"
            next_step = "해당 노드의 CNI 설정 버전과 설치된 플러그인의 지원 버전을 대조하세요."
            observed_field = "cni_warning_observed"
        elif signal == NODE_STARTUP_BLOCKED:
            from .node_startup_feed import FAILURES

            source, label, target_field = NODE_STARTUP_SOURCE, "등록 전 노드 시작 관측", "node"
            summary = "노드가 시작 오류로 등록되지 않았습니다. 업무 요청 영향은 미관측입니다."
            boundary = "노드 설치·런타임·호스트 설정은 인프라 운영 권한이 필요합니다."
            reason_code = "node_startup_provisioning_authority"
            next_step = "시작 실패 원인을 확인하고 노드 등록, Ready 상태와 실제 업무 요청을 확인하세요."
            observed_field = "node_startup_block_observed"
        elif signal == DISK_PRESSURE_EVICTION:
            source, label, target_field = DISK_PRESSURE_SOURCE, "노드 디스크 압박과 Pod 퇴출", "node"
            summary = "노드의 임시 저장 공간이 부족해 kubelet이 Pod를 퇴출했습니다. 업무 요청 영향은 미관측입니다."
            boundary = "노드 저장 공간 관리는 클러스터 권한 범위라 운영자 확인이 필요합니다."
            reason_code = "node_disk_pressure_cluster_authority"
            next_step = "노드의 디스크 사용량과 inode를 확인한 뒤 압박 해제, 새 Pod 배치, 실제 업무 요청을 확인하세요."
            observed_field = "disk_eviction_observed"
        else:
            source, label, target_field = HPA_METRICS_SOURCE, "자원 지표 API와 HPA 상태", "api_service"
            summary = "자원 지표 API에 장애가 발생해 HPA의 자동 확장 계산이 중단됐습니다. 업무 요청 영향은 미관측입니다."
            boundary = "집계 지표 API 공급원은 클러스터 범위라 운영자 확인이 필요합니다."
            reason_code = "resource_metrics_cluster_authority"
            next_step = "자원 지표 API의 연결 상태를 복구한 뒤 영향받은 HPA의 지표 계산 재개를 확인하세요."
            observed_field = "hpa_metric_failure_observed"
        runlog.gate(iid, f"{label} 근거 확인")
        with db.session() as s:
            observation = s.scalar(select(AuditLog).where(
                AuditLog.incident_id == iid, AuditLog.event == "signal_observed",
                AuditLog.detail["reason"].as_string() == signal,
                AuditLog.detail["signal"]["source"].as_string() == source,
            ).order_by(AuditLog.id.desc()).limit(1))
            detail = observation.detail["signal"]["detail"] if observation else None
            if detail:
                observed = datetime.fromisoformat(detail["observed_at"]) if detail.get("observed_at") else observation.ts
                kind = {ADMISSION_WEBHOOK_FAILURE: ns, RETIRED_INGRESS_API: f"{ns}/Ingress",
                        CNI_VERSION_MISMATCH: "Node", HPA_METRICS_BLOCKED: "APIService",
                        DISK_PRESSURE_EVICTION: "Node", NODE_STARTUP_BLOCKED: "Node"}[signal]
                target = f"{kind}/{detail[target_field]}"
                s.add(Evidence(incident_id=iid, source=source, target=target,
                               payload=detail, collected_at=observed))
        if detail:
            if signal == NODE_STARTUP_BLOCKED and (explanation := FAILURES.get(detail.get("failure"))):
                summary = f"{detail['node']} 노드 미등록. {explanation} 업무 요청 영향은 미관측입니다."
            runlog.emit(iid, "evidence_collected", f"{label} 근거 1건", {"sources": [source], "errors": []})
        else:
            summary = f"{label} 관련 신호가 기록됐으나 대응하는 근거를 조회하지 못했습니다."
        decision = R.Decision("HIGH_RISK", R.WORKFLOW["HIGH_RISK"],
                              {"reason_code": reason_code, "signal_reasons": [signal],
                               observed_field: bool(detail)}, boundary, None, "rules_authority_boundary",
                              policy={"handoff_only": True, "selected_reason": boundary})
        self._record_decision(iid, decision)
        classification = record(reason_code, {reason_code: AUTHORITY_BOUNDARY},
                                authorization={"level": decision.level}, provenance={"source": source})
        self._set_status(iid, "handed_off", summary=summary, status_reason=boundary,
                         handoff={"summary": summary, "summary_ko": summary,
                                  "handoff_classification": classification,
                                  "recommended_steps": [next_step]})

    def _request_readings(self, iid: int) -> None:
        if self.interpret_worker is not None:
            try:
                self.interpret_worker.request(iid)
            except Exception:
                log.warning("display reading queue unavailable for incident %s", iid)

    def _set_status(self, iid: int, status: str, *, denied_target=None, **fields) -> None:
        with db.session() as s:
            inc = s.scalar(select(Incident).where(Incident.id == iid).with_for_update())
            if inc is None:
                raise ValueError("incident not found")
            self._persist_status(s, inc, status, fields, denied_target=denied_target)
        self._publish_status(iid, status, fields.get("status_reason"))

    @staticmethod
    def _persist_status(s, inc: Incident, status: str, fields: dict, *, denied_target=None) -> None:
        from . import remediation_plans
        requested = status
        if requested == 'handed_off':
            from .handoff_classes import AUTHORITY_BOUNDARY, record, RECOVERY_EXHAUSTED
            handoff = dict(fields.get('handoff') or inc.handoff or {})
            diagnostic = handoff.get('workflow_status') in ('unverified', 'stopped', 'failed', 'verified')
            code = 'group_diagnostic_exhausted' if diagnostic else 'operator_authority_required'
            if denied_target is not None:
                previous = (inc.handoff or {}).get("handoff_classification") or {}
                if previous.get("class") == AUTHORITY_BOUNDARY or previous.get("unknown_write"):
                    handoff["handoff_classification"] = previous
                    denied_target = None
                else:
                    handoff["handoff_classification"] = record("typed_executor_authority", {})
            if 'handoff_classification' not in handoff:
                handoff['handoff_classification'] = record(code, {'group_diagnostic_exhausted': RECOVERY_EXHAUSTED},
                    authorization={'level': inc.severity_level}, budget=handoff.get('budget'),
                    attempts=[{'kind': 'group_diagnosis', 'outcome': handoff['workflow_status']}] if diagnostic else [])
            fields['handoff'] = handoff
        status = remediation_plans.redirect(s, inc, status, fields.get("status_reason"), handoff=fields.get("handoff"),
                                            denied_target=denied_target)
        if status != requested:
            reason = inc.status_reason if inc.status == "awaiting_operator" else "AI가 조치 계획을 작성합니다. 승인하면 AI가 실행합니다."
            fields = {**fields, "status_reason": reason}
        transition(inc, status)
        for k, v in fields.items():
            if k == "handoff" and isinstance(v, dict):
                v = {**(inc.handoff or {}), **v}
            setattr(inc, k, v)
        update_run(s, inc.id, "failed" if status == "failed" else "succeeded" if status in (
            "resolved", "recovery_review", "handed_off", "awaiting_operator") else "running",
            status, fields.get("status_reason"))
        audit(s, "liveprobe", "incident_status", inc.id, status=status, reason=fields.get("status_reason"))

    def _publish_status(self, iid: int, status: str, reason: str | None) -> None:
        self._request_readings(iid)
        if status == "handed_off":
            with db.session() as s:
                current = s.get(Incident, iid)
                if current is not None and current.status == "awaiting_operator":
                    status = "awaiting_operator"
        if status == "awaiting_operator":
            broker.publish(iid, "updated", status)
            from .models import RemediationPlan
            with db.session() as s:
                pending = s.scalar(select(RemediationPlan.id).where(
                    RemediationPlan.incident_id == iid, RemediationPlan.status == "planning").limit(1))
            if pending:
                runlog.emit(iid, "plan_requested", "AI가 조치 계획을 작성합니다.",
                            {"status": status, "stop_reason": redact(str(reason))[:300] if reason else None})
            return
        broker.publish(iid, status if status in ("resolved", "handed_off", "failed") else "updated", status)
        if status in ("resolved", "handed_off", "failed"):
            runlog.emit(iid, "completed", {"resolved": "해결됨", "handed_off": "운영자 인계", "failed": "실패"}[status] +
                        (f": {redact(str(reason))[:300]}" if reason else ""),
                        {"outcome": status})
        elif status == "action_pending":
            runlog.emit(iid, "status", "운영자 승인을 기다립니다.", {"status": status})

    def process(self, iid: int, *, arm: dict | None = None) -> None:
        # Never mutate the engine-wide config: active calls retain their original placement.
        from copy import copy
        from .model_settings import snapshot_config
        runner = copy(self)
        runner.model_snapshot = None
        runner._workflow_run_id = None
        attempt = _worker_attempt.get()
        # 호출 중 중첩 process는 바깥 worker의 carrier를 상속하지 않는다.
        token = _worker_attempt.set(None)
        try:
            if arm is None:
                with db.session() as s:
                    runner.cfg, runner.model_snapshot = snapshot_config(s, self.cfg)
            if runner._process(iid, arm=arm) is False:
                return
            from .changes import auto_create_for_incident
            if arm is None:
                auto_create_for_incident(runner, iid)
                from .unified import auto_continue
                auto_continue(iid)
        finally:
            try:
                if attempt is not None and attempt.engine is self and attempt.incident_id == iid:
                    attempt.workflow_run_id = runner._workflow_run_id
            finally:
                _worker_attempt.reset(token)

    def _analysis_evidence_options(self, namespace, workload, run_scope=None):
        options = {}
        if run_scope is not None:
            options["run_scope"] = run_scope
        if self.evidence_flow_snapshot is not None:
            options["flow_snapshot"] = self.evidence_flow_snapshot
        if self.evidence_dependency_executor is not None:
            options["executor_for"] = lambda name: self.evidence_dependency_executor(namespace, workload, name)
        return options

    @staticmethod
    def _workload_audit(incident_id, workload):
        return select(AuditLog.detail).where(
            AuditLog.incident_id == incident_id, AuditLog.event == 'signal_observed',
            AuditLog.detail['object'].as_string().in_([f'{kind}/{workload}' for kind in sorted(WORKLOAD_KINDS)]))

    @classmethod
    def _fresh_workload_options(cls, session, incident):
        if incident is None:
            return {}
        row = session.scalar(cls._workload_audit(incident.id, incident.workload).order_by(AuditLog.id).limit(1))
        options = target_options(incident.workload, [row] if row else (), namespace=incident.namespace)
        if options.get('target_kind') != 'Pod':
            options.pop('target_pod_name', None)
            options.pop('target_pod_uid', None)
        return options

    def _collect_or_reuse(self, ns: str, workload: str, since: datetime | None, *,
                          include_route_latency: bool = False, include_business_http: bool = False,
                          run_scope=None, detection_incident_id: int | None = None) -> Bundle:
        from copy import deepcopy
        from .evidence import EvidenceItem

        def restore(value):
            value = deepcopy(value)
            if value.get('namespace') != ns or value.get('workload') != workload:
                raise ValueError('봉인된 수집 자료의 대상 불일치')
            for item in value.get('items', []):
                stamp = item.get('collected_at')
                if isinstance(stamp, str):
                    item['collected_at'] = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            value['items'] = [EvidenceItem(**item) for item in value.get('items', [])]
            return Bundle(**value)

        def reuse(snapshot):
            collection = snapshot['collection']
            attempts = snapshot.get('collection_attempts')
            if attempts is None:
                attempts = [*snapshot.get('prior_collections', []), collection]
            self._collection_attempts = [restore(item) for item in attempts]
            return restore(collection)

        if self._workflow_run_id is not None:
            with db.session() as s:
                row = s.get(WorkflowRun, self._workflow_run_id)
                if row and 'collection' in (row.snapshot or {}):
                    return reuse(row.snapshot)
        options = {"include_route_latency": True} if include_route_latency else {}
        if include_business_http:
            options['include_business_http'] = True
        options.update(self._analysis_evidence_options(ns, workload, run_scope))
        if run_scope:
            since = run_scope.created_at
        if detection_incident_id is not None and run_scope is None:
            with db.session() as session:
                source = AuditLog.detail["signal"]["detail"]["evidence"]["source"].as_string()
                observed = (AuditLog.incident_id == detection_incident_id, AuditLog.event == "signal_observed")
                triggers = select(func.min(AuditLog.id)).where(
                    *observed, source != "alert_history",
                ).group_by(source)
                opening = session.scalar(select(AuditLog.detail).where(*observed).order_by(AuditLog.id).limit(1))
                # The earliest alert may refer to a previous Pod; consider later alerts as well.
                observations = session.scalars(select(AuditLog.detail).where(
                    *observed, or_(AuditLog.id.in_(triggers), source == "alert_history"),
                ).order_by(AuditLog.id)).all()
            if opening is not None and opening not in observations:
                observations.insert(0, opening)
            if observations:
                options["detection_observations"] = observations
        bundle = collect(self.kube, self.cfg, self.settings, ns, workload, since=since, **options)
        self._collection_attempts = [bundle]
        core = [item for item in bundle.items if item.source in R.critical_sources(bundle)]
        if self.cfg.recovery.evidence_recollect and (any(item.error for item in core) or not R.has_workload_evidence(bundle)):
            if self._workflow_run_id is not None:
                with db.session() as session:
                    row = session.get(WorkflowRun, self._workflow_run_id)
                    iid = row.incident_id
                runlog.gate(iid, '핵심 근거 재수집')
                runlog.emit(iid, 'analysis_retry', '핵심 조회 근거가 부족해 한 번 다시 수집합니다.',
                            {'attempt': 2, 'sources': sorted({i.source for i in core if i.error})})
            second = collect(self.kube, self.cfg, self.settings, ns, workload, since=since, **options)
            # Preserve history separately, never mix stale errors into current features.
            self._collection_attempts.append(second)
            bundle = second
        if self._workflow_run_id is not None:
            frozen = freeze_collection(bundle)
            prior = [freeze_collection(attempt) for attempt in self._collection_attempts[:-1]]
            with db.session() as s:
                row = s.scalar(select(WorkflowRun).where(WorkflowRun.id == self._workflow_run_id).with_for_update())
                if row is None:
                    raise RuntimeError('수집 결과를 저장할 실행 원장 없음')
                snapshot = row.snapshot or {}
                if 'collection' in snapshot:
                    return reuse(snapshot)
                checkpoint = {**snapshot, 'collection': frozen}
                if prior:
                    checkpoint['prior_collections'] = prior
                row.snapshot = checkpoint
                return restore(frozen)
        return bundle

    def _process(self, iid: int, *, arm: dict | None = None) -> bool | None:
        """Run one incident. `arm` is set only by the evaluation harness (liveprobe/app/evalrun.py):
        {"strategy": "single"|"fixed_group"|"adaptive", "role": RoleModel (single arm), "level": fixed group level}."""
        arm = arm or {}
        stop_pending = False
        with db.session() as s:
            # 실행 시작과 대기 중 중단은 같은 사건 행 잠금으로 직렬화한다.
            from .models import RunControl
            inc = s.scalar(select(Incident).where(Incident.id == iid).with_for_update())
            if (inc is None or inc.namespace in self.cfg.historical_namespaces
                    or NODE_STARTUP_BLOCKED in (inc.signal_reasons or [])):
                return False
            resume = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == iid,
                WorkflowRun.status == 'resume_pending').order_by(WorkflowRun.id.desc()).limit(1).with_for_update())
            if inc.status != "open" and not (inc.status == 'analyzing' and resume):
                return False
            if resume:
                self._workflow_run_id = resume.id
                from .runtime_resume import source_fingerprint
                execution = (resume.snapshot or {}).get('execution') or {}
                if (execution.get('code_sha256') != source_fingerprint()
                        or s.scalar(select(Action.id).where(Action.incident_id == iid).limit(1)) is not None):
                    raise RuntimeError('봉인된 코드 지문 충돌 또는 쓰기 이력: 재개 중단')
                self.cfg = AppConfig.model_validate(execution['config'])
                self.model_snapshot = execution.get('model_snapshot')
            if inc.evaluation_run_id is not None:
                from .evalrun import _driver, arm_fixed_level, configure_engine_retrieval

                driver = _driver(s, iid)
                if (saved_arm := driver.get("arm")) is not None:
                    configure_engine_retrieval(self, saved_arm, driver.get("corpus_pin"))
                    if resume and not arm:
                        arm = {"strategy": saved_arm["strategy"], "level": arm_fixed_level(saved_arm)}
                        if arm["strategy"] == "single":
                            arm["role"] = RoleModel.model_validate(saved_arm["roles"]["signal_analyst"])
            ns, workload, created = inc.namespace, inc.workload, inc.created_at
            incident_view = {"id": inc.id, "namespace": ns, "workload": workload, "title": inc.title,
                             "signals": inc.signal_reasons, "created_at": inc.created_at.isoformat(),
                             "system": inc.system, "environment": self.cfg.environment(ns)}
            control = s.get(RunControl, iid)
            if control is not None and control.state == "stopping":
                stop_pending = True
            else:
                if s.scalar(select(WorkflowRun.id).where(WorkflowRun.incident_id == iid,
                        WorkflowRun.status == "running").limit(1)) is not None:
                    raise RuntimeError("다른 활성 실행 확인 필요")
                if resume:
                    run = resume
                    run.status, run.reason = 'running', None
                else:
                    from .runtime_resume import source_fingerprint
                    transition(inc, "analyzing")
                    run = WorkflowRun(incident_id=iid, status="running", phase="analysis", snapshot={
                        'execution': {'config': self.cfg.model_dump(mode='json'),
                            'code_sha256': source_fingerprint(), 'model_snapshot': self.model_snapshot}})
                    s.add(run)
                    s.flush()
                self._workflow_run_id = run.id
                audit(s, "liveprobe", "analysis_started", iid)
        from .runtime_budget import for_incident
        self._incident_runtime = for_incident(self.cfg, iid)
        if stop_pending:
            # 잠금 해제 후 공통 경계에서 재확인한다. 살아 있는 조치는 완료로 꾸미지 않는다.
            runlog.set_control(iid, "stop")
            if runlog.finalize_stop_result(iid).pending:
                raise runlog.RunStopped("대기 중 운영자 중단")
            return False
        broker.publish(iid, "updated", "analyzing")

        for signal in (ADMISSION_WEBHOOK_FAILURE, RETIRED_INGRESS_API, CNI_VERSION_MISMATCH,
                       HPA_METRICS_BLOCKED, DISK_PRESSURE_EVICTION, NODE_STARTUP_BLOCKED):
            if signal in incident_view["signals"]:
                self._handoff_observed_authority(iid, ns, signal)
                return

        # evidence -----------------------------------------------------------
        runlog.gate(iid, "근거 수집")
        options = _recovery_metric_options(incident_view['signals'])
        if run_scope := RunScope.from_incident(inc):
            options["run_scope"] = run_scope
        bundle = self._collect_or_reuse(ns, workload, created - timedelta(seconds=60),
                                        detection_incident_id=iid, **options)
        with db.session() as s:
            for attempt in self._collection_attempts:
                for it in attempt.items:
                    s.add(Evidence(incident_id=iid, source=it.source, target=it.target, payload=it.payload, error=it.error,
                                   collected_at=it.collected_at))
            if PROXY_LDS_REJECTED in incident_view["signals"]:
                observation = s.scalar(select(AuditLog).where(
                    AuditLog.incident_id == iid, AuditLog.event == "signal_observed",
                    AuditLog.detail["reason"].as_string() == PROXY_LDS_REJECTED,
                ).order_by(AuditLog.id.desc()).limit(1))
                if observation:
                    detail = observation.detail["signal"]["detail"]
                    target = f"{ns}/Pod/{detail['pod']}"
                    payload = {**detail, "received_at": observation.ts.isoformat()}
                    bundle.metrics["envoy_listener_rejection"] = payload
                    bundle.add("alertmanager", target, payload, collected_at=observation.ts)
                    s.add(Evidence(incident_id=iid, source="alertmanager", target=target,
                                   payload=payload, collected_at=observation.ts))
        broker.publish(iid, "updated", "analyzing")
        runlog.emit(iid, "evidence_collected", f"근거 {len(bundle.items)}건 수집", {
            "sources": sorted({it.source for it in bundle.items}),
            "errors": [{"source": it.source, "error": str(it.error)[:160]} for it in bundle.items if it.error][:5]})

        self._request_readings(iid)
        self._save_remediation(iid, bundle)
        # routing ------------------------------------------------------------
        strategy = arm.get("strategy", "adaptive")
        # Collection/LLM calls take time: incorporate signals merged since analysis began.
        with db.session() as s:
            current = s.get(Incident, iid)
            incident_view["signals"] = list(current.signal_reasons) if current else incident_view["signals"]
        if strategy == "adaptive" and self._try_endpoint_selector_authority(iid, bundle, incident_view):
            return
        from .observed_recovery import ready_after_recent_oom
        oom_followup = None
        if strategy == 'adaptive' and ready_after_recent_oom(bundle, incident_view['signals']):
            rule = R.decide(bundle, self.cfg.recent_rollout_minutes, cfg=self.cfg, signal_reasons=incident_view['signals'])
            if rule.level in ('NORMAL', 'COMPLEX') and not (rule.policy or {}).get('handoff_only'):
                reason = '최근 메모리 부족 종료 이후 Pod와 서비스 연결 상태를 두 차례 확인했습니다.'
                observed_route = replace(rule, rationale=reason, decided_by='evidence_state',
                                         policy={'version': self.cfg.router.version, 'selected_reason': reason,
                                                 'analysis_skipped': 'observed_oom_recovery'})
                recovered, oom_followup = self._observe_recovery(iid, bundle, incident_view, phase='pre_group',
                                                                 routing_on_recovery=observed_route)
                if recovered:
                    return
        decision = R.decide(bundle, self.cfg.recent_rollout_minutes,
                            llm_classify=(lambda p: self._classify(iid, p, bundle)) if strategy == "adaptive" else None,
                            cfg=self.cfg, signal_reasons=incident_view["signals"],
                            allow_authority_shortcut=strategy == 'adaptive')
        if strategy == "fixed_group" and decision.decided_by != "router_failure":
            # The fixed arm uses the requested group without an LLM routing call.
            decision = R.Decision(arm["level"], R.WORKFLOW[arm["level"]], decision.features,
                                  "fixed multi-agent arm: group fixed regardless of incident", 1.0, "fixed",
                                  llm=None, policy=R.score_models(arm["level"], self.cfg))
        base_cfg = self.cfg
        self._record_decision(iid, decision)

        if decision.decided_by == 'rules_authority_boundary':
            from .handoff_classes import record, AUTHORITY_BOUNDARY
            from .rollout_readiness import READINESS_PATH_AUTHORITY
            from .workload_signals import CSI_REGISTRATION_AUTHORITY
            runlog.gate(iid, '권한 경계 확인')
            code = decision.features['reason_code']
            if code == READINESS_PATH_AUTHORITY:
                proof = decision.features['rollout_readiness_failure']
                candidate = {'cause': f"리비전 {proof['current_revision']}의 readiness 경로 변경과 HTTP 404",
                             'evidence_refs': ['E1', 'E5']}
                next_step = (f"현재 {proof['current_replicaset']}의 readiness 경로를 이전 "
                             f"{proof['previous_replicaset']}와 대조한 뒤 새 Pod와 업무 요청을 확인하세요.")
            elif code == CSI_REGISTRATION_AUTHORITY:
                proof = decision.features['csi_registration_failure']
                candidate = {'cause': f"{proof['node']}의 CSI 드라이버 {proof['driver']} 등록 누락",
                             'evidence_refs': ['E1', 'E5']}
                next_step = (f"{proof['node']}의 CSI 등록과 드라이버 상태를 확인한 뒤 "
                             f"같은 PVC {proof['claim']}의 마운트와 업무 요청을 검증하세요.")
            else:
                candidate = {'cause': '현재 배포에 필요한 서비스 계정 누락', 'evidence_refs': ['E1']}
                next_step = '현재 배포의 서비스 계정 참조를 승인된 배포 설정과 대조하세요.'
            classification = record(code, {code: AUTHORITY_BOUNDARY}, authorization={'level': decision.level})
            self._set_status(iid, 'handed_off', summary=decision.rationale, status_reason=decision.rationale,
                             handoff={'summary': decision.rationale, 'summary_ko': decision.rationale,
                                      'root_cause_candidates': [candidate],
                                      'handoff_classification': classification,
                                      'recommended_steps': [next_step]})
            return
        if decision.decided_by == "router_failure" or (decision.policy or {}).get('handoff_only'):
            from .handoff_classes import record, RECOVERY_EXHAUSTED
            classification = record(decision.features.get('reason_code'), {c: RECOVERY_EXHAUSTED for c in R.RECOLLECTABLE_CODES},
                attempts=[{'kind': 'evidence_collection', 'attempt': n + 1,
                           'errors': sorted({i.source for i in b.items if i.error})}
                          for n, b in enumerate(self._collection_attempts)],
                budget={'evidence_recollect': self.cfg.recovery.evidence_recollect})
            self._set_status(iid, "handed_off", status_reason=decision.rationale,
                             handoff={"summary": decision.rationale, "root_cause_candidates": [],
                                      "handoff_classification": classification,
                                      "recommended_steps": ["inspect evidence and router failure"],
                                      "notes": ["router failure; no automatic action"]})
            return
        if (strategy == 'adaptive' and decision.level in ('NORMAL', 'COMPLEX')
                and bundle.workload_kind == 'Deployment' and not bundle.target_pod_name):
            if oom_followup is None:
                recovered, bundle = self._observe_recovery(iid, bundle, incident_view, phase='pre_group')
                if recovered:
                    return
            else:
                bundle = oom_followup
            latest = R.decide(bundle, self.cfg.recent_rollout_minutes, cfg=self.cfg, signal_reasons=incident_view['signals'])
            if R.LEVEL_ORDER[latest.level] > R.LEVEL_ORDER[decision.level] or latest.decided_by == 'router_failure':
                decision = latest
                self._record_decision(iid, decision)
                if latest.decided_by == 'router_failure':
                    from .handoff_classes import record, RECOVERY_EXHAUSTED
                    self._set_status(iid, 'handed_off', status_reason=latest.rationale,
                        handoff={'summary': latest.rationale, 'handoff_classification': record(
                            'fresh_evidence_unavailable', {'fresh_evidence_unavailable': RECOVERY_EXHAUSTED},
                            attempts=[{'kind': 'evidence_collection'}, {'kind': 'fresh_health_recheck'}],
                            budget={'fresh_health_recheck': 1})})
                    return
            else:
                decision.features = latest.features
        from . import steering
        for _ in range(3):        # P15: an operator may move the analysis to another group mid-run (bounded)
            try:
                self._run_decision(iid, decision, bundle, incident_view, strategy, arm)
                return
            except steering.RerouteRequested as rr:
                self.cfg = base_cfg
                decision = R.Decision(rr.level, R.WORKFLOW[rr.level], decision.features,
                                      f"운영자 채팅으로 {rr.level} Group 재지정: {redact(rr.body)[:200]}", 1.0, "operator",
                                      llm=None, policy=R.score_models(rr.level, self.cfg))
                self._record_decision(iid, decision)
        self._set_status(iid, "handed_off", status_reason="운영자 Group 재지정이 반복되어 분석을 멈췄습니다.",
                         handoff={"summary": "Group 재지정이 3회를 넘었습니다.", "root_cause_candidates": [],
                                  "recommended_steps": ["분석 기록을 검토한 뒤 채팅으로 지시하세요."], "notes": ["reroute limit"]})

    def _try_endpoint_selector_authority(self, iid: int, bundle: Bundle, incident_view: dict) -> bool:
        from .evidence import _DeadlineReads
        from .k8s import parse_ts
        from .selector_exclusion import AUTHORITY, PROOF_KEY, SIGNALS, recheck

        proof = (bundle.service or {}).get(PROOF_KEY)
        signals = set(incident_view["signals"])
        if (not proof or not signals or signals - SIGNALS or safety.high_risk_may_execute()
                or proof.get("system") != incident_view.get("system")):
            return False
        observed = parse_ts(proof.get("observed_at"))
        if not observed or not 0 <= (datetime.now(timezone.utc) - observed).total_seconds() <= 120:
            return False
        try:
            features = R.extract_features(bundle, self.cfg.recent_rollout_minutes)
            if (features["protected_resource"] or features["waiting_reasons"] or features["recent_instability"]
                    or features["latency_signal"] or features["oom_killed"]
                    or set(features["evidence_errors"]) & R.CRITICAL_SOURCES):
                return False
            fresh = recheck(_DeadlineReads(self.kube, time.monotonic() + 10), bundle.namespace, bundle.workload, proof,
                            managed=self.cfg.safe_actions.managed_label)
        except Exception as exc:  # resume ordinary high-risk analysis if a proof read is unavailable
            log.info("Service selector proof unavailable for %s: %s", iid, type(exc).__name__)
            return False
        if not fresh:
            return False
        runlog.gate(iid, "Service 선택자 재확인")
        checked_at = parse_ts(fresh["observed_at"])
        if not checked_at or not observed < checked_at or (datetime.now(timezone.utc) - observed).total_seconds() > 120:
            return False
        from .handoff_classes import AUTHORITY_BOUNDARY, record
        from .models import CodeActionLink, OperatorCommand, OperatorMessage, RunControl
        summary = (f"{bundle.workload} Service의 app={proof['selector_app']} 선택자가 "
                   f"app={proof['pod_app']}인 준비 Pod {len(proof['ready_pods'])}개를 모두 제외합니다. "
                   "두 조회에서 준비 연결 대상 0개를 확인했습니다.")
        boundary = "서비스 연결을 변경하려면 승인된 배포 선언을 운영자가 확인해야 합니다."
        decision = R.Decision("HIGH_RISK", R.WORKFLOW["HIGH_RISK"], {
            **features, "reason_code": AUTHORITY, "signal_reasons": sorted(signals),
            PROOF_KEY: {"initial": proof, "recheck": fresh}}, summary, None, "rules_authority_boundary",
            policy={"handoff_only": True, "selected_reason": boundary, "verification_method": "kubernetes_reread",
                    "classifier_skipped": "deterministic_high_risk"})
        with db.session() as s:
            inc = s.scalar(select(Incident).where(Incident.id == iid).with_for_update())
            control = s.get(RunControl, iid)
            if inc:
                incident_view["signals"] = list(inc.signal_reasons)
            if (not inc or inc.status != "analyzing" or inc.system != proof["system"]
                    or not set(inc.signal_reasons) or set(inc.signal_reasons) - SIGNALS
                    or (control and control.state != "running") or safety.high_risk_may_execute()
                    or s.scalar(select(CodeActionLink.action_id).where(CodeActionLink.incident_id == iid)) is not None
                    or s.scalar(select(Action.id).where(Action.incident_id == iid).limit(1)) is not None
                    or s.scalar(select(OperatorCommand.id).where(OperatorCommand.incident_id == iid).limit(1)) is not None
                    or s.scalar(select(OperatorMessage.id).where(OperatorMessage.incident_id == iid,
                                                                 OperatorMessage.applied_at.is_(None)).limit(1)) is not None):
                return False
            decision.features["signal_reasons"] = sorted(set(inc.signal_reasons))
            s.add(Evidence(incident_id=iid, source="service", target=f"{bundle.namespace}/Service/{bundle.workload}",
                            payload=redact_obj({**bundle.service, "selector_recheck": fresh}),
                            collected_at=checked_at))
            self._persist_decision(s, inc, decision)
            self._persist_status(s, inc, "handed_off", {
                "summary": summary, "status_reason": boundary,
                "handoff": {"summary": summary, "summary_ko": summary,
                            "root_cause_candidates": [{"cause": summary, "evidence_refs": ["E2", "E3"]}],
                            "handoff_classification": record(AUTHORITY, {AUTHORITY: AUTHORITY_BOUNDARY},
                                authorization={"level": "HIGH_RISK"}, provenance={"source": "kubernetes_reread"}),
                            "recommended_steps": ["승인된 Service 선택자를 현재 Pod 라벨과 대조하고, 변경 후 연결 대상과 업무 요청을 확인하세요."]}})
        from . import policy
        policy.record(iid, "high_risk_level", profile=safety.active_profile(), level=decision.level,
                      workload=bundle.workload, proposed={"outcome": "handoff"}, rationale=summary,
                      impact="traffic-routing / cross-service blast radius", outcome="held_for_operator")
        runlog.emit(iid, "routing_decided", f"사건 수준 {decision.level} → {decision.workflow}",
                    {"level": decision.level, "workflow": decision.workflow, "decided_by": decision.decided_by,
                     "rationale": summary, "confidence": None})
        runlog.emit(iid, "health_recheck", "동일 Service의 선택자와 준비 Pod를 다시 확인했습니다.",
                    {"phase": "service_selector_recheck", "verified": True, "recovered": False})
        self._publish_status(iid, "handed_off", boundary)
        return True

    def fresh_evidence(self, iid: int | str, workload: str | None = None, *, phase: str = "planner_observation"):
        """Return a sealed collection by incident ID or a compact JSON view for the legacy target call."""
        from .reinvestigation import Collection, utcnow

        legacy = workload is not None
        if legacy:
            from .models import RemediationPlan

            ns = iid
            with db.session() as s:
                # A1 calls this while its plan is executing or verifying. An ambiguous
                # target must never attach evidence to an arbitrary incident.
                executing = select(RemediationPlan.id).where(RemediationPlan.incident_id == Incident.id,
                    RemediationPlan.status.in_(("executing", "verifying"))).exists()
                inc = s.scalars(select(Incident).where(Incident.namespace == ns, Incident.workload == workload,
                    Incident.hidden_at.is_(None), executing).limit(2)).one_or_none()
                target = self._fresh_workload_options(s, inc)
        else:
            with db.session() as s:
                inc = s.get(Incident, iid)
                if inc is None:
                    raise RuntimeError("observation_incident_missing")
                target = self._fresh_workload_options(s, inc)
            ns, workload = inc.namespace, inc.workload
        signals = list(inc.signal_reasons or []) if inc is not None else []
        started = utcnow()
        try:
            bundle = collect(self.kube, self.cfg, self.settings, ns, workload,
                             since=started - timedelta(minutes=5), **_recovery_metric_options(signals),
                             **self._analysis_evidence_options(ns, workload, RunScope.from_incident(inc)), **target)
        except Exception as exc:  # noqa: BLE001 - failed reads are represented as unobserved sources
            bundle = Bundle(ns, workload, workload_kind=target.get('target_kind', 'Deployment'))
            for source in sorted(R.critical_sources(bundle)):
                bundle.add(source, f"{ns}/{workload}", error=type(exc).__name__, collected_at=started)
        ref = self._save_observation(inc.id, bundle, phase, collected_at=started) if inc is not None else None
        collection = Collection(bundle, started, ref or f"{ns}/{workload}")
        if legacy:
            context = collection.context()
            return json.dumps({"bundle_ref": ref, "collected_at": context["collected_at"],
                               "collection_errors": compact_summary(bundle).get("collection_errors") or [],
                               **{item["ref"]: json.loads(item["content"]) for item in context["items"]}},
                              ensure_ascii=False)
        return collection

    def reinvestigate(self, iid: int, trigger: str, request_id: str) -> None:
        """Run a claimed round through analysis and the existing read-only recovery verifier."""
        from copy import copy
        from . import reinvestigation as RI, remediation_plans as plans
        from .lifecycle import deadline_passed
        from .models import RunControl
        from .runtime_budget import for_incident

        runner = copy(self)
        svc = plans.PlanService(runner.cfg, runner.provider, None, runner)
        with db.session() as s:
            inc = s.get(Incident, iid, with_for_update=True)
            if inc is None or inc.status != "analyzing" or inc.hidden_at is not None:
                return
            runs = RI.reinvestigation_runs(s, iid)
            run = next((r for r in runs if (r.snapshot or {}).get("request_id") == request_id
                        and (r.snapshot or {}).get("trigger") == trigger and r.status == "running"), None)
            if run is None or run.phase != "reinvestigation_claimed":
                return
            question = s.get(plans.OperatorQuestion, run.snapshot["question_id"], with_for_update=True)
            if question is None or question.status != "reinvestigating":
                return
            runner._workflow_run_id = run.id
            control = s.get(RunControl, iid)
            stopping = control is not None and control.state == "stopping"
            flags = plans.flags(s)
            start_refused = (stopping or deadline_passed(inc) or not flags["plans_enabled"]
                             or (trigger == "automatic" and not flags["self_loop_enabled"]))
            if start_refused:
                if trigger == "automatic":
                    RI.cancel_retry(question)
                runner._reopen_reinvestigation(s, inc, run, stopping=stopping)
            else:
                # The incident lock serializes this start with the API task and any worker scan.
                run.phase = "reinvestigation_collecting"
                run_id = run.id
                runner._reinvestigation_hint = run.snapshot.get("operator_hint")
                prior = s.scalar(select(RoutingDecision).where(RoutingDecision.incident_id == iid)
                                 .order_by(RoutingDecision.id.desc()).limit(1))
                evaluation = plans.evaluation(inc)
                budget_read_only = (run.snapshot.get("budget_read_only")
                                    and plans.fallback_budget_root(s, inc, question.plan_id) is not None)
                verify_receipt = budget_read_only and plans.budget_verification_plan(s, inc, question) is not None
                view = {"id": iid, "namespace": inc.namespace, "workload": inc.workload, "title": inc.title,
                        "signals": list(inc.signal_reasons or []), "created_at": inc.created_at.isoformat(),
                        "system": inc.system, "environment": runner.cfg.environment(inc.namespace)}
                level = run.snapshot.get("level") or (prior.level if prior else None)
                policy = prior.policy if prior is not None and prior.level == level else None
                if policy and not policy.get("selected_model"):
                    policy = None
        if start_refused:
            if stopping:
                runlog.finalize_stop(iid)
            else:
                RI.notify_update(iid, "awaiting_operator")
            return
        RI.notify_update(iid, "analyzing")
        collection, reason = None, None
        try:
            arm = None
            execution = None
            runner.model_snapshot = None
            if evaluation:
                from .evalrun import _driver, configure_engine_retrieval

                with db.session() as s:
                    driver = _driver(s, iid)
                    arm = driver.get("arm")
                    if arm is not None:
                        configure_engine_retrieval(runner, arm, driver.get("corpus_pin"))
                    original = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == iid,
                        WorkflowRun.snapshot["execution"]["config"].as_string().is_not(None))
                        .order_by(WorkflowRun.id).limit(1))
                    if original is not None:
                        execution = original.snapshot["execution"]
                        sealed = execution["config"]
                        llm = sealed["llm"]
                        # The sealed effective roles take precedence over the provider's defaults.
                        provider_roles = {**llm.get("provider_roles", {}), llm["provider"]: llm["roles"]}
                        runner.cfg = AppConfig.model_validate({**sealed, "llm": {**llm, "provider_roles": provider_roles}})
                        runner.model_snapshot = execution.get("model_snapshot")
                        svc.cfg = runner.cfg
            runlog.gate(iid, "재조사 근거 수집")
            if not verify_receipt:
                collection = runner.fresh_evidence(iid, phase="reinvestigation")
            if budget_read_only:
                runner._finish_reinvestigation(iid, run_id, svc)
                return
            if collection.failed:
                reason = "observation_failed"
            elif level not in R.WORKFLOW or (evaluation and (not arm or not execution)):
                reason = "analysis_incomplete"
            else:
                strategy = arm.get("strategy", "adaptive") if arm else "adaptive"
                if strategy == "single":
                    arm = {**arm, "role": RoleModel.model_validate(arm["roles"]["signal_analyst"])}
                limit = (2 if strategy == "single" else
                         4 if level in {"SIMPLE", "HIGH_RISK"} else 2 * runner.cfg.workflows.max_agent_calls[level])
                runner._incident_runtime = for_incident(runner.cfg, iid, run_id=run_id, max_attempts=limit)
                analysis_bundle = collection.observed_bundle()
                features = collection.router_features(runner.cfg.recent_rollout_minutes)
                features["signal_reasons"] = sorted(set(view["signals"]))
                decision = R.Decision(level, R.WORKFLOW[level], features, "새 관측으로 기록된 그룹을 다시 실행합니다.",
                                      None, "reinvestigation", policy=policy or R.score_models(level, runner.cfg))
                runner._record_decision(iid, decision)
                runner._reinvestigation_arm_locked = evaluation or bool(arm)
                runner._run_decision(iid, decision, analysis_bundle, view, strategy, arm or {}, analysis_only=True)
                if runner._reinvestigation_may_verify(collection, features, view):
                    try:
                        with RI.recovery_verification(iid, collection.collected_at):
                            recovered, _ = runner._observe_recovery(
                                iid, collection.bundle, view, phase="reinvestigation_verify")
                    except RI.RecoveryWriteConflict as exc:
                        reason = exc.code
                    else:
                        if recovered:
                            runner._finish_reinvestigation(iid, run_id, svc)
                            return
        except runlog.RunStopped:
            with db.session() as s:
                inc = s.get(Incident, iid, with_for_update=True)
                run = s.get(WorkflowRun, run_id, with_for_update=True)
                if inc.status == "analyzing" and run.status == "running":
                    runner._reopen_reinvestigation(s, inc, run, stopping=True)
            runlog.finalize_stop(iid)
            return
        except Exception as exc:  # noqa: BLE001 - a failed analysis round cannot authorize changes
            log.warning("incident %s reinvestigation failed (%s)", iid, type(exc).__name__)
            reason = "analysis_incomplete"
        runner._finish_reinvestigation(iid, run_id, svc, reason=reason,
                                       started=collection.collected_at if collection else None)

    @staticmethod
    def _reinvestigation_may_verify(collection, features, view):
        from .observed_recovery import SUPPORTED

        bundle = collection.bundle
        return (bool(view["signals"]) and set(view["signals"]) <= SUPPORTED
                and not set(collection.unobserved) & R.critical_sources(bundle)
                and bool(bundle.pods) and features["ready_pods"] == len(bundle.pods)
                and features["service_backend_state"] == "ready" and not features["waiting_reasons"]
                and not any((bundle.metrics.get("http_5xx_rate_per_s") or {}).values()))

    def _finish_reinvestigation(self, iid, run_id, service, *, reason=None, started=None):
        from . import reinvestigation as RI

        refresh_failed = False
        while True:
            outcome = self._settle_reinvestigation(iid, run_id, service, reason, refresh_failed, started)
            if outcome is not None:
                if outcome:
                    runlog.finalize_stop(iid)
                RI.notify_update(iid)
                return
            refresh_failed = service._collect_for_plan(iid) is None

    def _settle_reinvestigation(self, iid, run_id, service, reason, refresh_failed, started) -> bool | None:
        """Settle the claimed round or defer settlement until its evidence is refreshed."""
        from . import reinvestigation as RI, remediation_plans as plans
        from .models import RunControl
        from .unified import active_link

        with db.session() as s:
            candidate = s.get(Incident, iid)
            if candidate is None:
                return False
            blocked = active_link(s, candidate.namespace, candidate.workload)
            inc = s.get(Incident, iid, with_for_update=True, populate_existing=True)
            run = s.get(WorkflowRun, run_id, with_for_update=True)
            q = s.get(plans.OperatorQuestion, run.snapshot["question_id"], with_for_update=True)
            if q.status != "reinvestigating":
                return False
            control = s.get(RunControl, iid)
            stopping = control is not None and control.state == "stopping"
            active = inc.status == "analyzing" and run.status == "running"
            if active and (
                    blocked or not plans.flags(s)["plans_enabled"] or not RI.running_control(s, iid)):
                self._reopen_reinvestigation(s, inc, run, stopping=stopping)
            elif (active and (run.snapshot or {}).get("budget_read_only")
                  and plans.fallback_budget_root(s, inc, q.plan_id) is not None):
                plans.settle_spent_budget(s, inc, q)
                if q.retry_state == "claimed":
                    q.retry_state = "done"
            else:
                snapshot = run.snapshot or {}
                if active and (inc.handoff or {}).get("workflow_status") != "verified":
                    reason = reason or RI.retry_reason(snapshot)
                if active and started is not None:
                    try:
                        RI.check_write_history(s, iid, started)
                    except RI.RecoveryWriteConflict as exc:
                        reason = exc.code
                if active and reason:
                    collection, now = RI.question_collection(s, inc)
                    if collection is None and not refresh_failed:
                        return None
                    if (collection is None or collection.failed) and reason not in {
                            "reinvestigation_write_unsettled", "reinvestigation_write_changed"}:
                        reason = "observation_failed"
                q.status = "answered" if inc.status in {"analyzing", "resolved", "recovery_review"} else "withdrawn"
                if getattr(q, "retry_state", None) == "claimed":
                    q.retry_state = "done"
                if not active:
                    if run.status == "running":
                        run.status, run.phase = "interrupted", "reinvestigation_interrupted"
                else:
                    if reason:
                        service._ask_locked(s, inc, None, reason, collection=collection,
                                            known=RI.analysis_failure_facts(snapshot), round_snapshot=snapshot, now=now)
                    else:
                        transition(inc, "awaiting_operator")
                        inc.status_reason = "재조사 근거를 반영해 조치 계획을 작성합니다."
                        run.status, run.phase, run.reason = "succeeded", "reinvestigation_planning", inc.status_reason
                        successor = plans.request(s, inc, reason=inc.status_reason, origin="reinvestigate", parent_id=q.plan_id)
                        parent = s.get(plans.RemediationPlan, q.plan_id) if q.plan_id else None
                        if plans.policy_reprepare(q, parent):
                            successor.steps = {**(successor.steps or {}), "policy_reprepare": True}
        return stopping

    @staticmethod
    def _reopen_reinvestigation(s, inc, run, *, stopping=False):
        from . import reinvestigation as RI

        RI.interrupt_round_locked(s, inc, run, stopping=stopping)

    def _wait_for_plan_rollouts(self, targets) -> datetime | None:
        from kubernetes.client import ApiException
        from urllib3.exceptions import HTTPError

        deadline = time.monotonic() + self.cfg.rollout_verify_timeout_seconds
        kube = _DeadlineReads(self.kube, deadline)

        def poll():
            try:
                return all(_plan_rollout_complete(kube, *target) for target in targets)
            except (ApiException, HTTPError, OSError):
                # Kubernetes read failures consume the same budget as an incomplete rollout.
                return False

        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="plan-rollout")
        try:
            while (remaining := deadline - time.monotonic()) > 0 and not self._stop.is_set():
                if pool.submit(poll).result(timeout=remaining) and time.monotonic() <= deadline:
                    return datetime.now(timezone.utc)
                delay = min(PLAN_ROLLOUT_POLL_SECONDS, deadline - time.monotonic())
                if delay > 0:
                    self._sleep(delay)
        except TimeoutError:
            pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return None

    def verify_after_plan(self, iid: int, *, plan_id: int | None = None, owner: str | None = None) -> bool:
        """Verify recovery using fresh traffic after the plan and its workload rollouts."""
        from .models import OperatorCommand
        from .remediation_plans import plan_execution_source

        targets = {}
        with db.session() as s:
            inc = s.get(Incident, iid)
            namespace, workload, signals, system = inc.namespace, inc.workload, list(inc.signal_reasons or []), inc.system
            target_options_for_plan = self._fresh_workload_options(s, inc)
            plan = plan_execution_source(s, iid, plan_id)
            if plan_id is not None and plan is None:
                return False
            completed = datetime.now(timezone.utc) if plan is None else plan.updated_at
            if plan is not None and plan.command_id is not None:
                command = s.get(OperatorCommand, plan.command_id)
                if command is None or command.status != "succeeded":
                    return False
                completed = command.updated_at
                operations = (command.plan or {}).get("operations") or []
                for receipt in (command.result or {}).get("operations") or []:
                    operation = operations[receipt["op_index"]]
                    if (operation["kind"] in {"Deployment", "StatefulSet"}
                            and operation["op"] in {"apply", "patch", "scale", "restart"}):
                        key = (operation["namespace"], operation["kind"], operation["name"])
                        targets[key] = (receipt.get("after_identity") or {}).get("uid")
        changed_at = k8s.parse_ts(completed)
        if targets:
            kind = target_options_for_plan.get('target_kind', 'Deployment')
            if kind in {'Deployment', 'StatefulSet'}:
                targets.setdefault((namespace, kind, workload), None)
            rolled_out_at = self._wait_for_plan_rollouts([(*target, uid) for target, uid in targets.items()])
            if rolled_out_at is None:
                return False
            changed_at = max(changed_at, rolled_out_at)
        minimum = self.cfg.change_observation_seconds
        if not targets:
            minimum = max(minimum, PLAN_SETTLE_SECONDS)
        elapsed = (datetime.now(timezone.utc) - changed_at).total_seconds()
        if elapsed < 0:
            return False
        if not targets:
            # Closing-64: a Service selector or database access change has no rollout to wait for, and pooled clients
            # keep failing for a few seconds while they move. Verify only traffic after the settle period, and read it
            # once the 1-minute metric rate window lies wholly after that point, so transition errors do not veto a
            # working change. The recovery proof itself is unchanged.
            changed_at += timedelta(seconds=PLAN_SETTLE_SECONDS)
            elapsed -= PLAN_SETTLE_SECONDS
            minimum = max(self.cfg.change_observation_seconds, RECOVERY_RATE_WINDOW_SECONDS)
        if elapsed < minimum:
            self._sleep(minimum - elapsed)
        if self._stop.is_set():
            return False
        options = _recovery_metric_options(signals)
        options.update(self._analysis_evidence_options(namespace, workload, RunScope.from_incident(inc)))
        options.update(target_options_for_plan)
        first = collect(self.kube, self.cfg, self.settings, namespace, workload,
                        since=changed_at, strict_log_window=True, **options)
        self._save_observation(iid, first, "plan_executed_baseline", changed_at=changed_at)
        view = {"signals": signals, "system": system, "plan_id": plan_id, "plan_owner": owner,
                "changed_at": changed_at}
        recovered, _ = self._observe_recovery(iid, first, view, phase="plan_executed")
        return recovered

    def _observe_recovery(self, iid: int, first: Bundle, incident_view: dict, *, phase: str,
                          pending_action_id: int | None = None,
                          routing_on_recovery: R.Decision | None = None) -> tuple[bool, Bundle]:
        from .observed_recovery import LATENCY_SIGNALS, POOL_SIGNALS, has_current_log_errors, observed_at, recovery_proof
        if PROXY_LDS_REJECTED in incident_view.get('signals', ()):
            # A ready Pod or an unrelated successful request cannot verify the rejected listener.
            return False, first
        runlog.gate(iid, '읽기 전용 건강 재확인')
        start = observed_at(first)
        options = _recovery_metric_options(incident_view.get('signals', ()))
        if first.target_pod_name:
            options.update(target_kind='Pod', target_pod_uid=first.target_pod_uid)
        elif first.workload_kind != 'Deployment':
            options['target_kind'] = first.workload_kind
        with db.session() as s:
            run_scope = RunScope.from_incident(s.get(Incident, iid))
        if run_scope:
            options.update(self._analysis_evidence_options(first.namespace, first.workload, run_scope))
        changed_at = incident_view.get('changed_at') if phase == 'plan_executed' else None
        baseline_error = False
        if changed_at is not None:
            options['strict_log_window'] = True
            baseline_error = has_current_log_errors(first, changed_at) or bool(first.code_refs.get('exceptions'))
        check_routes = options.get('include_route_latency')
        check_http = options.get('include_business_http')
        if (phase == 'group_no_action' or start is None or (datetime.now(timezone.utc) - start).total_seconds() > 90
                or (check_routes and ROUTE_LATENCY_METRIC not in first.metrics)
                or (check_http and business_http.METRIC not in first.metrics)):
            # Recovery may have happened during the group: both confirmations must be post-group reads.
            first = collect(self.kube, self.cfg, self.settings, first.namespace, first.workload,
                            since=changed_at or datetime.now(timezone.utc) - timedelta(seconds=60), **options)
            self._save_observation(iid, first, phase + '_baseline', changed_at=changed_at)
            if changed_at is not None:
                baseline_error |= has_current_log_errors(first, changed_at) or bool(first.code_refs.get('exceptions'))
        interval = self.cfg.recovery.observation_interval_s
        # Two reads inside one scrape interval return the same latency sample and confirm nothing.
        new_sample = check_routes or bool(LATENCY_SIGNALS.intersection(incident_view.get('signals', ())))
        self._sleep(max(interval, RECORDING_INTERVAL_SECONDS) if new_sample else interval)
        runlog.gate(iid, '새 상태 수집')
        # Restrict log collection to this observation interval, not the original incident window.
        fresh = collect(self.kube, self.cfg, self.settings, first.namespace, first.workload,
                        since=observed_at(first) or datetime.now(timezone.utc), **options)
        self._save_observation(iid, fresh, phase)
        with db.session() as s:
            inc = s.get(Incident, iid)
            incident_view['signals'] = list(inc.signal_reasons)
            check_routes = ROUTE_LATENCY_ALERT in incident_view['signals']
            routes = observed_routes(s, iid) if check_routes else frozenset()
            check_http_routes = business_http.ALERT in incident_view['signals']
            http_routes = observed_routes(s, iid, business_http.ALERT) if check_http_routes else frozenset()
            after_execution = False
            if phase == 'plan_executed' and POOL_SIGNALS.intersection(incident_view['signals']):
                from .remediation_plans import plan_applied_change

                after_execution = plan_applied_change(s, iid, incident_view.get('plan_id'))
        routing_unchanged = (routing_on_recovery is None or
                             sorted(set(incident_view['signals'])) == routing_on_recovery.features['signal_reasons'])
        proof = None
        if routing_unchanged and not baseline_error:
            proof = recovery_proof(first, fresh, incident_view['signals'],
                                   min_interval=self.cfg.recovery.observation_interval_s, required_routes=routes,
                                   required_http_routes=http_routes, after_execution=after_execution)
        warning_lines = sum(
            1
            for bundle in (first, fresh)
            for lines in (bundle.logs, bundle.pod_logs)
            for line in lines
            if is_log_transport_diagnostic(line)
        )
        summary = '정상 상태 재확인' if proof else '추가 관측 후 진단 계속'
        detail = {'phase': phase, 'recovered': bool(proof), 'cause_confirmed': False, 'ai_remediation': False}
        if warning_lines:
            summary += ' · 로그 수집 저하'
            detail['collection_warnings'] = [
                {'code': 'kubelet_fsnotify_watcher_exhausted', 'lines': warning_lines},
            ]
        runlog.emit(iid, 'health_recheck', summary, detail)
        if proof:
            runlog.gate(iid, '관측 회복 기록')
            with db.session() as s:
                inc = s.scalar(select(Incident).where(Incident.id == iid).with_for_update())
                # A merged unknown signal, operator instruction or any action invalidates a read-only proof.
                from .models import OperatorCommand, OperatorMessage, RunControl
                other_actions = select(Action.id).where(Action.incident_id == iid)
                command_conflict = OperatorCommand.status.in_((
                    'planning', 'awaiting_confirmation', 'awaiting_secret', 'executing', 'rolling_back'))
                if phase == "plan_executed":
                    if pid := incident_view.get("plan_id"):
                        from .models import RemediationPlan
                        from .remediation_plans import PlanService
                        plan = s.get(RemediationPlan, pid)
                        if (plan is None or plan.status != "verifying" or
                                not PlanService._claim_valid(plan, incident_view["plan_owner"])):
                            return False, fresh
                    started = observed_at(first)
                    other_actions = other_actions.where(
                        Action.status.in_(("proposed", "pending_approval", "approved", "executing", "indeterminate"))
                        | (Action.updated_at >= started if started else Action.id.is_not(None)))
                    if started:
                        command_conflict = command_conflict | (OperatorCommand.updated_at >= started)
                pending = None
                if pending_action_id is not None:
                    pending = s.scalar(select(Action).where(Action.id == pending_action_id,
                        Action.incident_id == iid).with_for_update())
                    if not pending or pending.executed or pending.status not in ('approved', 'pending_approval'):
                        return False, fresh
                    other_actions = other_actions.where(Action.id != pending_action_id)
                expected_state = 'action_pending' if pending else 'analyzing'
                if (inc.status != expected_state or list(inc.signal_reasons) != incident_view['signals']
                        or (check_routes and observed_routes(s, iid) != routes)
                        or (check_http_routes and observed_routes(s, iid, business_http.ALERT) != http_routes)
                        or s.scalar(other_actions.limit(1)) is not None
                        or s.scalar(select(OperatorCommand.id).where(OperatorCommand.incident_id == iid,
                            command_conflict).limit(1)) is not None
                        or s.scalar(select(OperatorMessage.id).where(OperatorMessage.incident_id == iid,
                            OperatorMessage.applied_at.is_(None)).limit(1)) is not None
                        or (s.get(RunControl, iid) and s.get(RunControl, iid).state != 'running')):
                    return False, fresh
                if pending:
                    pending.status, pending.reason = "cancelled", "두 관측에서 원래 증상의 해소를 확인해 적용하지 않았습니다."
                    audit(s, "liveprobe", "action_cancelled_after_recovery", iid, action_id=pending.id)
                if routing_on_recovery is not None:
                    self._persist_decision(s, inc, routing_on_recovery)
                if phase == "plan_executed" and incident_view.get("plan_id") is not None:
                    proof = {**proof, "plan_id": incident_view["plan_id"]}
                from .accountability import AWAITING, WAITING_LABEL, append, investigate
                retained = {k: v for k, v in (inc.handoff or {}).items() if k != 'handoff_classification'}
                inc.handoff = {**retained, 'observed_recovery': proof}
                report = investigate(s, inc)
                if report['status'] == 'explained':
                    proof = {**proof, 'cause_confirmed': True}
                    inc.handoff = {**inc.handoff, 'observed_recovery': proof}
                status = 'resolved' if report['status'] == 'explained' else AWAITING
                transition(inc, status)
                inc.status_reason = '정상 · 복구 원인 확인' if status == 'resolved' else WAITING_LABEL
                inc.handoff = {**inc.handoff, 'summary': inc.status_reason, 'summary_ko': inc.status_reason}
                append(s, iid, report, 'liveprobe')
                update_run(s, iid, 'succeeded', status, inc.status_reason)
                audit(s, 'liveprobe', 'observed_recovery', iid, **proof)
            if routing_on_recovery is not None:
                runlog.emit(iid, 'routing_decided', f'사건 수준 {routing_on_recovery.level} → {routing_on_recovery.workflow}',
                            {'level': routing_on_recovery.level, 'workflow': routing_on_recovery.workflow,
                             'decided_by': routing_on_recovery.decided_by, 'rationale': routing_on_recovery.rationale,
                             'confidence': routing_on_recovery.confidence})
            self._request_readings(iid)
            broker.publish(iid, 'updated', status)
            runlog.emit(iid, 'completed', inc.status_reason, {'outcome': status, **proof})
            return True, fresh
        return False, fresh

    def _save_observation(self, iid: int, bundle: Bundle, phase: str, *, collected_at=None, changed_at=None) -> str:
        from .reinvestigation import utcnow

        frozen = freeze_collection(bundle)
        stamp = collected_at or min((item.collected_at for item in bundle.items), default=utcnow())
        with db.session() as s:
            inc = s.scalar(select(Incident).where(Incident.id == iid).with_for_update())
            if inc is None:
                raise RuntimeError("observation_incident_missing")
            for it in bundle.items:
                s.add(Evidence(incident_id=iid, source=it.source, target=it.target, payload=redact_obj(it.payload),
                               error=redact(it.error), collected_at=it.collected_at))
            run_id = getattr(self, '_workflow_run_id', None)
            if run_id is not None:
                row = s.scalar(select(WorkflowRun).where(WorkflowRun.id == run_id).with_for_update())
            else:
                row = s.scalar(select(WorkflowRun).where(WorkflowRun.incident_id == iid)
                               .order_by(WorkflowRun.id.desc()).limit(1).with_for_update())
            if row is None:
                row = WorkflowRun(incident_id=iid, status="succeeded", phase="observation", snapshot={})
                s.add(row)
                s.flush()
            snapshot = row.snapshot or {}
            observations = snapshot.get("observations") or []
            ref = f"run:{row.id}:observation:{len(observations)}"
            observation = {"phase": phase, "collection": frozen, "collected_at": stamp.isoformat(), "bundle_ref": ref}
            if changed_at is not None:
                observation["changed_at"] = changed_at.isoformat()
            row.snapshot = {**snapshot, "observations": [*observations, observation]}
        return ref

    def reassess_read_only(self, iid: int, run_id: int) -> None:
        """A separate, write-incapable lane: no Group, action, change request or authority replay."""
        from copy import copy
        from .handoff_classes import record, RECOVERY_EXHAUSTED
        runner = copy(self)
        runner._workflow_run_id, runner.model_snapshot = run_id, None
        try:
            with db.session() as s:
                inc = s.get(Incident, iid)
                view = {'id': iid, 'signals': list(inc.signal_reasons)}
                ns, workload = inc.namespace, inc.workload
                options = _recovery_metric_options(view['signals'])
                if run_scope := RunScope.from_incident(inc):
                    options["run_scope"] = run_scope
            first = runner._collect_or_reuse(ns, workload, datetime.now(timezone.utc) - timedelta(seconds=60),
                                             detection_incident_id=iid, **options)
            with db.session() as s:
                for b in runner._collection_attempts:
                    for it in b.items:
                        s.add(Evidence(incident_id=iid, source=it.source, target=it.target, payload=it.payload,
                                       error=it.error, collected_at=it.collected_at))
            decision = R.decide(first, runner.cfg.recent_rollout_minutes, cfg=runner.cfg, signal_reasons=view['signals'])
            runner._record_decision(iid, decision)
            if decision.level != 'HIGH_RISK':
                recovered, latest = runner._observe_recovery(iid, first, view, phase='reassessment')
                if recovered:
                    return
                decision = R.decide(latest, runner.cfg.recent_rollout_minutes, cfg=runner.cfg, signal_reasons=view['signals'])
                runner._record_decision(iid, decision)
            boundary = decision.level == 'HIGH_RISK' and decision.decided_by != 'router_failure'
            runner._set_status(iid, 'handed_off', status_reason='읽기 전용 재평가: 진단 완료, 정상 상태 미증명. 자동 변경 없음.',
                handoff={'reassessment': {'outcome': 'diagnosed', 'read_only': True, 'run_id': run_id},
                    'handoff_classification': record('rules_high_risk' if boundary else 'reassessment_health_unproven', {'reassessment_health_unproven': RECOVERY_EXHAUSTED},
                        attempts=[{'kind': 'read_only_reassessment', 'run_id': run_id}],
                        authorization={'level': decision.level, 'read_only': True})})
        except Exception as exc:
            with db.session() as s:
                inc = s.scalar(select(Incident).where(Incident.id == iid).with_for_update())
                if inc.status != 'analyzing':
                    # A concurrent stop may already have finalized the incident. Never reopen it.
                    audit(s, 'liveprobe', 'reassessment_interrupted', iid, run_id=run_id,
                          outcome=inc.status, error_kind=type(exc).__name__, read_only=True)
                    return
            runner._set_status(iid, 'handed_off', status_reason='읽기 전용 재평가 실패 · 자동 변경 없음',
                handoff={'reassessment': {'outcome': 'diagnosed', 'read_only': True, 'error': type(exc).__name__, 'run_id': run_id},
                    'handoff_classification': record('reassessment_failed', {'reassessment_failed': RECOVERY_EXHAUSTED},
                        attempts=[{'kind': 'read_only_reassessment', 'outcome': type(exc).__name__}])})

    def _record_decision(self, iid: int, decision: R.Decision) -> None:
        from .model_settings import apply_group
        self.cfg, decision.policy = apply_group(self.cfg, getattr(self, 'model_snapshot', None),
                                                decision.level, decision.policy)
        self._current_level = decision.level
        with db.session() as s:
            self._persist_decision(s, s.get(Incident, iid), decision)
        broker.publish(iid, "updated", "analyzing")
        self._request_readings(iid)
        runlog.emit(iid, "routing_decided", f"사건 수준 {decision.level} → {decision.workflow}",
                    {"level": decision.level, "workflow": decision.workflow, "decided_by": decision.decided_by,
                     "rationale": redact(decision.rationale)[:400], "confidence": decision.confidence})

    @staticmethod
    def _persist_decision(s, inc: Incident, decision: R.Decision) -> None:
        policy = decision.policy
        call_id = (decision.llm or {}).get("call_id")
        if call_id:
            policy = {**(policy or {}), "classifier_dispatch": {"call_id": call_id}}
        s.add(RoutingDecision(incident_id=inc.id, level=decision.level, workflow=decision.workflow,
                              features=redact_obj(decision.features), rationale=redact(decision.rationale),
                              policy=redact_obj(policy),
                              confidence=decision.confidence, decided_by=decision.decided_by))
        inc.severity_level = decision.level
        audit(s, "router", "routed", inc.id, level=decision.level, workflow=decision.workflow,
              decided_by=decision.decided_by)

    def _run_decision(self, iid: int, decision: R.Decision, bundle: Bundle, incident_view: dict, strategy: str,
                      arm: dict, *, analysis_only=False) -> None:
        workload = incident_view.get("workload")
        if strategy != "single" and decision.level in ("NORMAL", "COMPLEX"):
            if analysis_only:
                self._run_group(iid, decision, bundle, incident_view, analysis_only=True)
            else:
                self._run_group(iid, decision, bundle, incident_view)
            return

        # workflow -----------------------------------------------------------
        if self.evaluation_rag is None:
            hits = self._retrieve_general(iid, bundle, decision)
        else:
            hits, _, _, _ = self._retrieve_workflow_memory(iid, bundle, decision, incident_view)
        state = {
            "incident": incident_view, "features": decision.features, "evidence": compact_summary(bundle),
            "rag": hits, "has_previous_revision": decision.features.get("has_previous_revision", False),
            "min_confidence": max(self.cfg.min_confidence, self.cfg.workflows.min_agent_confidence or 0),
            "allowlist": list(self.cfg.allowlist),
            "bounds": bounds_text(self.cfg),
        }
        if strategy == "single":
            # Single arm (evaluation only): ONE model/effort performs the whole analysis, verification and safety review.
            rm = arm["role"]
            run_agent = lambda role, prompt: self._call(iid, "signal_analyst", prompt, AGENT_SCHEMA, AgentOutput, hits,  # noqa: E731
                                                        model_override=rm.model, effort_override=rm.effort, role_model=rm)
        else:
            run_agent = self._agent_runner(iid, hits, selected_model=(decision.policy or {})["selected_model"])
        from .workflows import _review_indexes_valid

        analyse = run_agent
        round_store = EvidenceStore(state["evidence"], hits)
        role_outputs = {}
        review_of = {"result_verifier": "signal_analyst", "safety_verifier": "evidence_curator"}

        def run_agent(role, prompt):
            if analysis_only:
                prompt += "\nThis round is read-only analysis. Do not propose a typed action."
            result = analyse(role, prompt)
            if result.ok:
                citations = check_citations(round_store, result.output or {})
                if not citations.clean or citations.ungrounded or (role in review_of and not citations.verified_quotes):
                    self._record_analysis_error("evidence_failure", agent_run_id=result.agent_run_id)
                if role in review_of and not _review_indexes_valid(role_outputs.get(review_of[role]), result.output):
                    self._record_analysis_error("invalid_output", agent_run_id=result.agent_run_id)
                role_outputs[role] = result.output
            return result

        if strategy == "single":
            out = build_single_graph(run_agent).invoke(state)
        else:
            graph = build_simple_graph(run_agent) if decision.level == "SIMPLE" else build_high_risk_graph(run_agent)
            if strategy == "fixed_group":
                with db.session() as s:
                    audit(s, "workflow", "wf_group_started", iid, group=f"{decision.level.lower()}_group")
            out = graph.invoke(state)

        final = out.get("verifier") or out.get("safety") or out.get("analyst") or out.get("curator") or {}
        summary = (final or {}).get("summary")
        selected_remediation = self._save_remediation(iid, bundle, final, verified=out.get('outcome') == 'propose_action'
                               or (out.get('handoff') or {}).get('workflow_status') == 'verified')
        if isinstance(out.get('handoff'), dict):
            # Keep deterministic provenance when the workflow's raw handoff is persisted.
            out['handoff']['remediation'] = selected_remediation
            if 'root_cause_candidates' in out['handoff']:
                out['handoff']['analysis_code_frames'] = round_store.sources['E8_code_refs'].get('frames') or []
                out['handoff']['investigations'] = []

        # KAN-53: every cited evidence/runbook ref must resolve to a source that was actually shown.
        # (SIMPLE/HIGH_RISK keep the MVP-0 message without verbatim quotes, so only ref resolution applies.)
        store = round_store
        if self.capture is not None:
            self.capture["store"] = store
        cite = {role: check_citations(store, out.get(role) or {}).as_dict()
                for role in ("analyst", "verifier", "curator", "safety") if out.get(role)}
        unknown = sorted({r for c in cite.values() for r in c["unknown_refs"]})
        audit_detail = {"level": decision.level, "roles_checked": sorted(cite), "unknown_refs": unknown}
        with db.session() as s:
            audit(s, "workflow", "wf_citation_check", iid, **audit_detail)
        if isinstance(out.get("handoff"), dict):
            out["handoff"]["citation_check"] = audit_detail
            if unknown and out.get("outcome") == "handoff":
                out["reason"] = "출처·원문 인용 검증 실패 · 수집되지 않은 근거 번호를 인용했습니다."
        if unknown and out.get("outcome") == "propose_action":
            claims = (out.get("handoff") or {}).get("claim_checks", out.get("claim_checks", []))
            out = {**out, "outcome": "handoff", "reason": f"cited evidence refs do not exist: {unknown[:5]}",
                   "handoff": {"summary": summary, "notes": ["citation check failed; automatic action withheld"],
                               "citation_check": audit_detail, "claim_checks": claims}}
        if analysis_only:
            handoff = {"claim_checks": out.get("claim_checks", []), **(out.get("handoff") or {
                "summary": summary, "notes": [out.get("reason")], "workflow_status": "unverified"})}
            self._remember_analysis(iid, summary, handoff)
            return
        if decision.level == "HIGH_RISK":
            from . import policy as _pol
            _pol.record(iid, "high_risk_level", profile=safety.active_profile(), level="HIGH_RISK", workload=workload,
                        proposed={"outcome": out.get("outcome")}, rationale=str(out.get("reason") or decision.rationale or ""),
                        impact="traffic-routing / cross-service blast radius",
                        outcome="held_for_operator" if not safety.high_risk_may_execute() else "proposed_for_approval")
        if decision.level == "HIGH_RISK" and not safety.high_risk_may_execute():
            # Assessment profile: record the suggestion (if any) as a denied action for auditability; never execute.
            with db.session() as s:
                inc = s.get(Incident, iid)
                inc.summary = summary
            self._set_status(iid, "handed_off", status_reason=out.get("reason") or "HIGH_RISK policy: handoff",
                             handoff=redact_obj(out.get("handoff")))
            return

        reanalysis = self.cfg.recovery.simple_reanalysis_level
        evidence_only = (out.get('handoff') or {}).get('workflow_status') == 'unverified'
        suggested_change = (final or {}).get('remediation') or {}
        if (decision.level == 'SIMPLE' and strategy == 'adaptive' and reanalysis and evidence_only
            and suggested_change.get('kind') in (None, 'none') and not out.get('action')):
            runlog.gate(iid, '추가 독립 분석')
            runlog.emit(iid, 'analysis_retry', '확정되지 않은 분석을 추가 역할이 다시 검증합니다.',
                        {'from': 'SIMPLE', 'to': reanalysis, 'attempt': 2})
            escalated = R.Decision(reanalysis, R.WORKFLOW[reanalysis], decision.features,
                                   '근거 검증 실패에 따른 1회 재분석', decision.confidence, 'bounded_reanalysis',
                                   llm=None, policy=R.score_models(reanalysis, self.cfg))
            self._record_decision(iid, escalated)
            return self._run_decision(iid, escalated, bundle, incident_view, strategy, arm)
        if out.get("outcome") != "propose_action":
            with db.session() as s:
                s.get(Incident, iid).summary = summary
            self._set_status(iid, "handed_off", status_reason=out.get("reason"),
                             denied_target=None if unknown else out.get("denied_target"),
                             handoff=redact_obj(out.get("handoff") or {"summary": summary, "notes": [out.get("reason")]}))
            return

        # safety -------------------------------------------------------------
        if out.get("handoff"):
            self._remember_analysis(iid, summary, out["handoff"])
        if bundle.workload_kind != "Deployment" or bundle.target_pod_name:
            self._set_status(iid, "handed_off", status_reason="Workload change requires a plan and approval.",
                             handoff=redact_obj(out.get("handoff") or {"summary": summary}))
            return
        if self._guard_new_change(iid, bundle, incident_view, decision.level):
            return
        if self._propose_and_run(iid, decision.level, out["action"], summary):
            return
        self._set_status(iid, "handed_off", status_reason="action was not executable; operator handoff",
                         handoff={"summary": summary, "notes": ["action was not executable; see audit"]})

    def _remember_analysis(self, iid: int, summary: str | None, detail: dict) -> None:
        with db.session() as s:
            inc = s.scalar(select(Incident).where(Incident.id == iid).with_for_update())
            if inc is None or inc.status != 'analyzing':
                return
            inc.summary = summary
            inc.handoff = {**(inc.handoff or {}), **redact_obj(detail)}

    def _save_remediation(self, iid: int, bundle: Bundle, output=None, *, verified=False):
        from .remediation import select_remediation
        remediation = select_remediation(bundle, output, verified=verified)
        with db.session() as s:
            inc = s.get(Incident, iid)
            latest = None
            if verified and remediation.get('source') == 'llm' and remediation.get('kind') in ('code_fix', 'both'):
                query = select(AgentRun).where(AgentRun.incident_id == iid,
                    AgentRun.role.in_(['result_verifier', 'group_verifier']))
                workflow_id = getattr(self, '_workflow_run_id', None)
                if workflow_id is not None:
                    workflow = s.get(WorkflowRun, workflow_id)
                    query = query.where(AgentRun.created_at >= workflow.created_at) if workflow else query.where(False)
                latest = s.scalar(query.order_by(AgentRun.id.desc()).limit(1))
            review = (latest.output or {}) if latest is not None else {}
            review_remediation = review.get('remediation') or {}
            code_verified = bool(verified and remediation.get('source') == 'llm'
                and remediation.get('kind') in ('code_fix', 'both') and latest is not None
                and latest.status == 'succeeded' and review.get('verdict') == 'supported'
                and not review.get('_acceptance_rejected')
                and review_remediation.get('kind') == remediation.get('kind')
                and review_remediation.get('code_refs') == remediation.get('code_refs'))
            marker = {'verified': code_verified,
                'verifier_run_id': latest.id if code_verified else None,
                'workflow_run_id': getattr(self, '_workflow_run_id', None),
                'basis': 'independent_workflow' if code_verified else 'unverified_or_not_code'}
            # This also invalidates a previous diagnosis before any new analysis.
            # It survives a successful K8s mitigation that returns before handoff assembly.
            inc.handoff = {**(inc.handoff or {}), 'remediation': remediation, 'code_cause_verification': marker}
            audit(s, "workflow", "remediation_decided", iid, **remediation)
        return remediation

    def _kube_for(self, aid: int):
        """rollout_undo goes through the rollback controller (observe client + signed grant); only the five typed
        actions use the separate write identity. Mixing them up fails (the executor client has no request_rollback)."""
        from . import actions as typed
        with db.session() as s:
            a = s.get(Action, aid)
            is_typed = bool(a) and a.type in typed.TYPED
        return (self.exec_kube or self.kube) if is_typed else self.kube

    def attach_executor(self, token_file: str) -> bool:
        """Wire the dedicated write identity. Without it typed actions are denied (fail closed). Shared by the API
        startup and the evaluation runner so both exercise the same execution path."""
        try:
            self.exec_kube = self.kube.executor(token_file, cfg=self.cfg)
        except Exception as e:  # noqa: BLE001 - never block startup
            log.warning("safe-action executor unavailable: %s", type(e).__name__)
            self.exec_kube = None
        return self.exec_kube is not None

    def _network_handoff(self, iid: int, aid: int | None = None) -> bool:
        """Recheck late network risk before proposal or execution; never replay an action."""
        reason = 'NetworkDrop: 트래픽 경로 이상 신호가 추가되어 자동 조치를 중단하고 운영자에게 인계합니다.'
        with db.session() as s:
            inc = s.get(Incident, iid)
            if inc is None or not safety.has_network_risk(inc) or inc.status not in ('open', 'analyzing', 'action_pending', 'acting'):
                return False
            if inc.severity_level != 'HIGH_RISK':
                inc.severity_level = 'HIGH_RISK'
                s.add(RoutingDecision(incident_id=iid, level='HIGH_RISK', workflow=R.WORKFLOW['HIGH_RISK'],
                                      features={'network_drop_signal': True, 'signal_reasons': inc.signal_reasons},
                                      rationale=reason, policy={**R.score_models('HIGH_RISK', self.cfg),
                                                                'late_network_drop': True},
                                      confidence=1.0, decided_by='rules'))
            if aid is not None:
                action = s.get(Action, aid)
                if action and action.status in ('proposed', 'pending_approval', 'approved'):
                    action.status, action.reason = 'denied', reason
                    audit(s, 'liveprobe', 'action_denied', iid, action_id=aid, reason=reason)
            audit(s, 'liveprobe', 'network_risk_rechecked', iid, action_id=aid, reason=reason)
        self._set_status(iid, 'handed_off', status_reason=reason,
                         handoff={'summary': reason, 'root_cause_candidates': [],
                                  'recommended_steps': ['네트워크 차단 경로와 정책을 확인하세요.'],
                                  'notes': ['late NetworkDrop; no automatic action']})
        return True

    def _guard_new_change(self, iid: int, bundle: Bundle, incident_view: dict, level: str, handoff=None) -> bool:
        """An incident can recover during an agent call. Re-read the target before creating a write."""
        if self.capture is not None:
            return False
        runlog.gate(iid, "조치 직전 서비스 상태 확인")
        options = _recovery_metric_options(incident_view.get('signals', ()))
        with db.session() as s:
            run_scope = RunScope.from_incident(s.get(Incident, iid))
        if run_scope:
            options.update(self._analysis_evidence_options(bundle.namespace, bundle.workload, run_scope))
        fresh = collect(self.kube, self.cfg, self.settings, bundle.namespace, bundle.workload,
                        since=datetime.now(timezone.utc) - timedelta(seconds=60),
                        **options)
        self._save_observation(iid, fresh, "before_action")
        latest = R.decide(fresh, self.cfg.recent_rollout_minutes, cfg=self.cfg,
                          signal_reasons=incident_view.get("signals"))
        if latest.level == "HIGH_RISK" and latest.decided_by != "router_failure" and level != "HIGH_RISK":
            from .handoff_classes import record
            self._record_decision(iid, latest)
            detail = {**(handoff or {}), "handoff_classification": record("rules_high_risk", {}, authorization={"level": latest.level})}
            self._set_status(iid, "handed_off", status_reason=latest.rationale, handoff=detail)
            return True
        # A previously terminated Pod can retain its old OOM reason. Let the two-snapshot
        # proof compare actual restart counters and symptom metrics, independently of that label.
        if fresh.service and (fresh.service.get("ready_endpoints") or 0) > 0 and fresh.pods and all(
                c.get("ready") is True for pod in fresh.pods for c in pod.get("containers") or []):
            recovered, _ = self._observe_recovery(iid, fresh, incident_view, phase="before_verified_action")
            return recovered
        return False

    def _propose_and_run(self, iid: int, level: str, action: dict, summary: str | None) -> bool:
        """One agent-proposed Kubernetes action through the validated executor. True when the incident was finished
        or moved to approval; False when the proposal was denied (caller hands off)."""
        from . import actions as typed
        if self._network_handoff(iid):
            return True
        from .unified import defer_mixed
        if defer_mixed(iid):
            self._set_status(iid, "handed_off", status_reason="복합 원인을 확인했습니다. 코드 수정의 dev 검증 뒤 인프라 조치를 확인합니다.")
            return True
        with db.session() as s:
            inc = s.get(Incident, iid)
            inc.summary = summary
            if action["type"] == "rollout_undo":
                act = safety.propose(s, self.cfg, inc, level, "rollout_undo", "Deployment", action["name"])
            else:
                act = typed.propose_typed(s, self.cfg, self.exec_kube or self.kube, inc, level, action["type"], action["kind"],
                                          action["name"], action["params"])
            aid, astatus, reason = act.id, act.status, act.reason
        broker.publish(iid, "action")
        runlog.emit(iid, "action_proposed", f"조치 제안: {action['type']} → {action['kind']}/{action['name']}",
                    {"action_id": aid, "type": action["type"], "params": action["params"], "status": astatus,
                     "why": action.get("why")})
        if astatus == "pending_approval":
            self._set_status(iid, "action_pending", status_reason="waiting for operator approval")
            return True
        if astatus != "proposed":
            runlog.emit(iid, "note", f"조치가 거부되었습니다: {reason}", {"action_id": aid})
            return self._typed_authority_handoff(act, astatus, reason)
        self.run_action(iid, aid, actor="liveprobe", level=level)
        return True

    def _typed_authority_handoff(self, action, status, reason):
        from .actions import TYPED

        if status != "denied" or action.executed or action.type not in TYPED:
            return False
        _, kind, name = action.target.split("/", 2)
        if not (reason in {
            "Deployment lacks required managed ownership labels",
            "Deployment lacks matching non-empty ownership system labels",
            "executor target not allowlisted",
        } or reason.startswith(f"{kind} {name!r} lacks required ownership labels ")
          or reason.startswith(f"action type {action.type!r} is not in the allowlist ")):
            return False
        self._set_status(action.incident_id, "handed_off", status_reason=reason, denied_target=(kind, name))
        return True

    def run_action(self, iid: int, aid: int, actor: str, level: str | None = None) -> safety.ExecResult:
        from .evalguard import quarantine_blocks_operations
        from .evalrun import evaluation_action_reserved
        from .handoff_classes import AUTHORITY_BOUNDARY, RECOVERY_EXHAUSTED, record
        from .lifecycle import write_block
        from .remediation_plans import safe_mode

        code = None
        with db.session() as s:
            inc, action = s.get(Incident, iid), s.get(Action, aid)
            if inc is None or action is None or action.incident_id != iid:
                return safety.ExecResult(aid, "denied", "action_not_found")
            if safe_mode():
                code = "safe_mode"
            elif quarantine_blocks_operations(s, inc, []):
                code = "evaluation_quarantined"
            elif action.type == "rollout_undo" and not evaluation_action_reserved(s, inc, action):
                # Closing-88: a rollback changes the container image only, so the reservation of that field covers it.
                # Lease, deadline and a paused run are checked later: a pause waits below and is no refusal.
                code = "evaluation_reservation_required"
            if code:
                if action.status in ("proposed", "pending_approval", "approved"):
                    action.status, action.reason = "denied", code
                    audit(s, actor, "action_denied", iid, action_id=aid, reason=code)
            else:
                blocked = write_block(s, inc)
                if blocked == "skipped_after_deadline":
                    if action.status in ("proposed", "pending_approval", "approved"):
                        action.status, action.reason = "denied", blocked
                        action.after_state = {"write_outcome": "not_sent", "skipped": blocked}
                    return safety.ExecResult(aid, "denied", blocked)
        if code:
            if inc.status in ("open", "analyzing", "action_pending", "acting"):
                self._set_status(iid, "handed_off", status_reason=code,
                                 handoff={"handoff_classification": record(code, {code: AUTHORITY_BOUNDARY})})
            return safety.ExecResult(aid, "denied", code)
        runlog.gate(iid, "조치 실행")        # last chance to pause/stop; once executing, the action runs to verification
        if self._network_handoff(iid, aid):
            return safety.ExecResult(aid, 'denied', 'NetworkDrop: operator handoff')
        # Human approval may arrive long after proposal. Only a not-yet-executed, pending
        # change can be withdrawn; an action that has started always reaches verification.
        from .observed_recovery import SUPPORTED
        with db.session() as s:
            inc, action = s.get(Incident, iid), s.get(Action, aid)
            signals = list(inc.signal_reasons or [])
            pending = (inc.status == 'action_pending' and action and not action.executed and
                       action.status in ('approved', 'pending_approval') and signals and set(signals) <= SUPPORTED)
            ns, workload = inc.namespace, inc.workload
        if pending:
            options = _recovery_metric_options(signals)
            if run_scope := RunScope.from_incident(inc):
                options.update(self._analysis_evidence_options(ns, workload, run_scope))
            snapshot = collect(self.kube, self.cfg, self.settings, ns, workload,
                               since=datetime.now(timezone.utc) - timedelta(seconds=60), **options)
            self._save_observation(iid, snapshot, "approval_recheck")
            if snapshot.service and (snapshot.service.get("ready_endpoints") or 0) > 0 and snapshot.pods:
                recovered, _ = self._observe_recovery(iid, snapshot, {"signals": signals},
                    phase="before_approved_action", pending_action_id=aid)
                if recovered:
                    return safety.ExecResult(aid, "cancelled", "서비스가 회복되어 대기 중인 조치를 취소했습니다.")
        runlog.emit(iid, "action_proposed", f"조치 #{aid} 실행 시작", {"action_id": aid, "actor": actor, "level": level})
        self._set_status(iid, "acting")
        res = safety.execute(db.session, self.cfg, self._kube_for(aid), aid, actor, level=level)
        runlog.emit(iid, "action_executed", f"조치 #{aid} 결과: {res.status}", {"action_id": aid, "status": res.status,
                                                                          "reason": redact(str(res.reason or ""))[:300]})
        runlog.emit(iid, "verification_result", "롤아웃 검증 " + ("통과" if res.status == "succeeded" else "미통과"),
                    {"action_id": aid, "ok": res.status == "succeeded"})
        if res.status == "succeeded":
            from .accountability import AWAITING, WAITING_LABEL, append, investigate
            from .accountability import action_explanation
            from .observed_recovery import SUPPORTED, recovery_proof

            def symptom(s, inc):
                """The signals of the incident now, with the routes that they name. New signals can join during the wait."""
                signals = list(inc.signal_reasons or [])
                return (signals, observed_routes(s, iid) if ROUTE_LATENCY_ALERT in signals else frozenset(),
                        observed_routes(s, iid, business_http.ALERT) if business_http.ALERT in signals else frozenset())

            with db.session() as s:
                inc, act = s.get(Incident, iid), s.get(Action, aid)
                current = symptom(s, inc)
                signals = current[0]
                ns, workload = inc.namespace, inc.workload
                direct_proof = None if ROUTE_LATENCY_ALERT in signals else action_explanation(inc, act)
            observed = None
            if not direct_proof and signals and set(signals) <= SUPPORTED:
                # Release the database connection while collecting original-symptom observations.
                scope = RunScope.from_incident(inc)

                def read():
                    options = _recovery_metric_options(current[0])
                    if scope:
                        options.update(self._analysis_evidence_options(ns, workload, scope))
                    b = collect(self.kube, self.cfg, self.settings, ns, workload, since=datetime.now(timezone.utc), **options)
                    self._save_observation(iid, b, "post_action")
                    return b

                # Every proof reads the 1-minute rates, and they still hold the failed requests of the replaced Pod. Wait for
                # one window as verify_after_plan does, then read on for a while: one early read proves nothing either way.
                self._sleep(RECOVERY_RATE_WINDOW_SECONDS)
                earlier = read()
                for _ in range(POST_ACTION_CHECKS):
                    if self._stop.is_set():
                        break
                    self._sleep(max(self.cfg.recovery.observation_interval_s, RECORDING_INTERVAL_SECONDS))
                    latest = read()
                    with db.session() as s:
                        current = symptom(s, s.get(Incident, iid))
                    observed = recovery_proof(earlier, latest, current[0], after_execution=True,
                                              min_interval=self.cfg.recovery.observation_interval_s,
                                              required_routes=current[1], required_http_routes=current[2])
                    if observed:
                        break
                    earlier = latest
            with db.session() as s:
                inc = s.scalar(select(Incident).where(Incident.id == iid).with_for_update())
                act = s.get(Action, aid)
                if observed and symptom(s, inc) == current:
                    inc.handoff = {**(inc.handoff or {}), "observed_recovery": {**observed, "ai_remediation": None, "applied_action_id": aid}}
                report = investigate(s, inc)
                append(s, iid, report, actor)
                if report["status"] == "explained":
                    status, explanation = "resolved", report["recovery_ko"]
                elif report["recovery_observed_at"]:
                    status, explanation = AWAITING, WAITING_LABEL
                else:
                    status, explanation = "handed_off", "조치는 적용했지만 원래 장애의 해소를 확인할 근거가 부족합니다."
                    inc.handoff = {**(inc.handoff or {}), "summary_ko": explanation,
                        "handoff_classification": record("post_action_observation_exhausted",
                            {"post_action_observation_exhausted": RECOVERY_EXHAUSTED},
                            attempts=[{"kind": "post_action_observation", "action_id": aid}])}
                self._persist_status(s, inc, status, {"status_reason": explanation})
            if status == "handed_off":
                self._publish_status(iid, status, explanation)
            else:
                self._request_readings(iid)
                broker.publish(iid, "updated", status)
                runlog.emit(iid, "completed", report["recovery_ko"], {"outcome": status, "action_id": aid})
        elif not self._typed_authority_handoff(action, res.status, res.reason):
            code = res.reason if res.reason in {"evaluation_reservation_required", "evaluation_quarantined"} else "typed_action_unrecovered"
            self._set_status(iid, "handed_off", status_reason=f"action {res.status}: {res.reason}",
                             handoff={"notes": [f"automatic action {res.status}: {res.reason}"],
                                      "handoff_classification": record(code, {code: RECOVERY_EXHAUSTED},
                                          unknown_write=res.status == "indeterminate")})
        return res

    # ------------------------------------------------------ NORMAL / COMPLEX (KAN-53)
    def _run_group(self, iid: int, decision: R.Decision, bundle: Bundle, incident_view: dict, *, analysis_only=False) -> None:
        """Run the NORMAL/COMPLEX group through the existing safety executor or bounded read-only follow-up."""
        hits, signature, signature_v2, match = self._retrieve_workflow_memory(iid, bundle, decision, incident_view)
        if match and match.get("inherited"):
            runlog.emit(iid, "note", f"앞 사건 #{match.get('from_incident')}의 선례 {match['ref']}를 이어받음 "
                        f"(유사도 {match['similarity']}, 그룹은 유지)", {"precedent": match, "signature": signature})
        from .resolution_memory import precedent_checks as _checks
        checks = _checks(match, hits)
        if checks:
            # Shown to every role through the incident block; a hypothesis to check, never an instruction.
            incident_view = {**incident_view, "precedent_checks": checks}
        if not analysis_only and match and decision.level == "COMPLEX" and match.get("verified") and not match.get("inherited"):
            # A verified precedent turns discovery into confirmation: the lighter group checks it against the
            # current evidence. It is cited like any reference and never authorizes a change by itself.
            from dataclasses import replace as _replace
            decision = _replace(decision, level="NORMAL", workflow=R.WORKFLOW["NORMAL"],
                                rationale=(f"{decision.rationale} · 검증된 선례 {match['ref']} 일치"
                                           f"(유사도 {match['similarity']}) → NORMAL 그룹으로 확인"),
                                policy={**R.score_models("NORMAL", self.cfg), "precedent": match})
            self._record_decision(iid, decision)
        if match and not match.get("inherited"):
            label = ("검증된 선례" if match.get("verified") else
                     "과거 분석" if match.get("source") == "past-analysis" else "관측된 선례")
            runlog.emit(iid, "note", f"{label} {match['ref']} 일치 (유사도 {match['similarity']})",
                        {"precedent": match, "signature": signature, "signature_v2": signature_v2})
        store = EvidenceStore(compact_summary(bundle), hits, view_chars=GROUP_EVIDENCE_CHARS,
                              rag_chars=GROUP_DOCUMENT_CHARS)
        if self.capture is not None:
            self.capture["store"] = store

        def call(role: str, prompt: str, rm: RoleModel) -> AgentCall:
            if analysis_only:
                prompt += "\nThis round is read-only analysis. Do not propose a typed action."
            result = self._call(iid, role, prompt, GROUP_SCHEMA, GroupMessage, hits, model_override=rm.model,
                                effort_override=rm.effort, role_model=rm)
            if result.ok:
                citations = check_citations(store, result.output or {})
                if not citations.clean or citations.ungrounded:
                    self._record_analysis_error("evidence_failure", agent_run_id=result.agent_run_id)
            return result

        def on_event(kind: str, ev: dict) -> None:
            if kind in {"escalated", "escalation_unavailable", "escalation_unresolved"} and not str(
                    ev.get("reason") or "").startswith("agent failed"):
                self._record_analysis_error("evidence_failure")
            with db.session() as s:
                audit(s, "workflow", f"wf_{kind}", iid, **redact_obj(ev))
            broker.publish(iid, "updated", "analyzing")
            ek = {"group_started": "group_composed", "escalated": "escalated"}.get(kind)
            if ek:
                runlog.emit(iid, ek, f"{kind}: " + ", ".join(f"{k}={v}" for k, v in list(ev.items())[:4])[:300],
                            {k: v for k, v in ev.items() if isinstance(v, (str, int, float, bool, list))})

        ctl = GroupController(decision.level, self.cfg, call, on_event,
                              primary_model=(decision.policy or {}).get("selected_model"))
        from .investigation import EvidenceInquiry
        inquiry = EvidenceInquiry(self, iid, bundle, incident_view, store, ctl)
        if self.capture is None and not analysis_only:
            ctl.inquire = inquiry
        try:
            res = run_group(decision.level, ctl, store, incident_view, decision.features)
        except StopGroup as e:  # configuration problems before the first node
            res = {"status": "stopped", "reason": f"{e.kind}: {e.detail}", "root_cause_candidates": [],
                   "recommended_steps": [], "notes": [f"{decision.level}: workflow could not start"],
                   "budget": ctl.budget(), "stop": [{"kind": e.kind}]}
        if res.get("stop"):
            self._record_analysis_error("group_stop")
        elif (res.get("reason") or "").startswith(f"{MULTIPLE_CANDIDATES_REASON} ("):
            self._record_analysis_error(MULTIPLE_CANDIDATES)
        self._save_remediation(iid, bundle, res, verified=res.get("status") == "verified")
        handoff = {"summary": res.get("summary"), "summary_ko": res.get("summary_ko"),
                   "root_cause_candidates": res.get("root_cause_candidates", [])[:3],
                   "analysis_code_frames": store.sources["E8_code_refs"].get("frames") or [],
                   "recommended_steps": res.get("recommended_steps", []), "notes": res.get("notes", []),
                   "group": res.get("group"), "workflow_status": res.get("status"),
                   "counter_evidence": res.get("counter_evidence", []), "verification": res.get("verification"),
                   "claim_checks": res.get("claim_checks", []),
                   "budget": res.get("budget"), "confidence": res.get("confidence"),
                   "investigations": inquiry.attempts, "signature": signature, "signature_v2": signature_v2,
                   "retrieval": getattr(self, "_retrieval_key", None),
                   **({"precedent": match} if match else {}), **({"precedent_checks": checks} if checks else {})}
        self._remember_analysis(iid, res.get("summary"), handoff)
        if analysis_only:
            return
        proposal = res.get("action") or {}
        if proposal.get("propose") and incident_view.get("workload"):
            if bundle.workload_kind == "Deployment" and not bundle.target_pod_name:
                if self._guard_new_change(iid, bundle, incident_view, decision.level, handoff):
                    return
                if self._propose_and_run(iid, decision.level, proposal, res.get("summary")):
                    return
                handoff["notes"] = [*handoff.get("notes", []), "proposed action was not executable"]
            else:
                handoff["notes"] = [*handoff.get("notes", []), "Workload change requires a plan and approval."]
        else:
            recovered, fresh = self._observe_recovery(iid, bundle, incident_view, phase='group_no_action')
            if recovered:
                return
            latest = R.decide(fresh, self.cfg.recent_rollout_minutes, cfg=self.cfg, signal_reasons=incident_view['signals'])
            if latest.level == 'HIGH_RISK' and latest.decided_by != 'router_failure':
                from .handoff_classes import record
                self._record_decision(iid, latest)
                handoff['handoff_classification'] = record('rules_high_risk', {}, authorization={'level': latest.level})
        if proposal.get('propose'):
            from .handoff_classes import record
            handoff['handoff_classification'] = record('operator_authority_required', {}, authorization={'level': decision.level})
        elif proposal.get("denied_target") and "handoff_classification" not in handoff:
            self._set_status(iid, "handed_off", status_reason=proposal["why"],
                             handoff=redact_obj(handoff), denied_target=proposal["denied_target"])
            return
        elif "handoff_classification" not in handoff and (' is not allowlisted' in str(proposal.get('why') or '')
              or str(proposal.get('why') or '').startswith('action targets ')):
            from .handoff_classes import record
            handoff['handoff_classification'] = record('proposal_authority_boundary', {},
                authorization={'level': decision.level, 'reason': proposal['why']})
        self._set_status(iid, "handed_off",
                         status_reason=f"{decision.level} group {res.get('status')}: {res.get('reason')}"[:500],
                         handoff=redact_obj(handoff))

    # ----------------------------------------------------------------- LLM
    def _classify(self, iid: int, prompt: str, bundle: Bundle | None = None) -> dict:
        r = self._call(iid, "router", prompt, ROUTER_SCHEMA, RouterOutput, hits=[], classifier_bundle=bundle)
        if not r.ok:
            raise R.ClassifierRecoveryExhausted(r.error or "router failed")
        return {**(r.output or {}), "call_id": r.call_id}

    def _agent_runner(self, iid: int, hits: list[dict], selected_model: str):
        def run(role: str, prompt: str) -> AgentCall:
            # Route the primary analysis/curation role; independent verifiers keep their
            # separately configured safety models and effort settings.
            model = selected_model if role in ("signal_analyst", "evidence_curator") else None
            return self._call(iid, role, prompt, AGENT_SCHEMA, AgentOutput, hits, model_override=model)
        return run

    def _record_analysis_error(self, kind, *, agent_run_id=None):
        run_id = getattr(self, "_workflow_run_id", None)
        if run_id is None:
            return
        with db.session() as s:
            row = s.scalar(select(WorkflowRun).where(WorkflowRun.id == run_id).with_for_update())
            if row is not None:
                snapshot = row.snapshot or {}
                roles = snapshot.get("role_attempts", [])
                if agent_run_id is not None:
                    roles = [{**role, "attempt_errors": [*role["attempt_errors"], {"kind": kind}]}
                             if role["agent_run_id"] == agent_run_id else role for role in roles]
                row.snapshot = {**snapshot, "analysis_errors": sorted(set(snapshot.get("analysis_errors", []) + [kind])),
                                "role_attempts": roles}

    def _call(self, iid: int, role: str, prompt: str, schema: dict, model_cls, hits: list[dict],
              model_override: str | None = None, effort_override: str | None = None,
              role_model: RoleModel | None = None, *, classifier_bundle: Bundle | None = None) -> AgentCall:
        from uuid import uuid4

        rm = role_model or self.cfg.llm.roles.get(role)
        if rm is None:
            if self._workflow_run_id is not None:
                with db.session() as s:
                    workflow = s.scalar(select(WorkflowRun).where(
                        WorkflowRun.id == self._workflow_run_id).with_for_update())
                    if workflow is not None:
                        snapshot = workflow.snapshot or {}
                        failure = {"role": role, "call_id": uuid4().hex, "agent_run_id": None,
                                   "required": role != "router", "final_kind": "config",
                                   "attempt_errors": [{"kind": "config", "validation_round": 0}]}
                        workflow.snapshot = {**snapshot, "role_attempts": [*snapshot.get("role_attempts", []), failure]}
            return AgentCall(False, None, None, f"no model mapping for role {role}", error_kind="config")
        model = model_override or rm.model
        effort = effort_override if role_model is not None else rm.effort
        from . import dispatch as D
        # C3: one call identity per logical call, created before chat is consumed so `operator_applied` names it.
        call_id = uuid4().hex
        delivered: list[int] = []
        instructions_at = None
        # node boundary: honour pause/stop, then apply pending operator chat (P15 steering). The router never
        # consumes chat: a reroute request waits for the first agent after routing.
        runlog.gate(iid, f"에이전트 {role}")
        # Every re-investigation keeps its recorded group. Fixed arms also keep their sealed prompts.
        arm_locked = getattr(self, "_reinvestigation_arm_locked", None)
        hint = getattr(self, "_reinvestigation_hint", None)
        if arm_locked and hint and role != "router":
            prompt = runlog.with_operator_instructions(prompt, [hint])
        if role != "router" and not arm_locked:
            from . import reinvestigation as RI, steering

            with RI.defer_steering(iid) if arm_locked is not None else nullcontext():
                st = steering.take(iid, role, getattr(self, "_current_level", None), call_id=call_id)
            if st.reroute is not None:
                raise st.reroute
            if st.texts:
                # Only instruction messages enter the prompt; escalate requests change the model, not the prompt.
                instructions_at = len(prompt)
                delivered = list(st.message_ids)
            prompt = runlog.with_operator_instructions(prompt, st.texts)
            if st.escalate:
                up = steering.escalate_model(self.cfg, model, effort)
                if up is None:
                    runlog.emit(iid, "steering_interpreted", f"{role}은(는) 이미 가장 높은 모델·추론 강도라 올릴 수 없습니다.",
                                {"intent": "escalate", "refused": True, "role": role})
                else:
                    runlog.emit(iid, "escalated", f"운영자 요청으로 {role}을(를) {up[0]}·{up[1]}로 올립니다.",
                                {"role": role, "by": "operator", "from_model": model, "from_effort": effort,
                                 "to_model": up[0], "to_effort": up[1]})
                    model, effort = up
        # dispatch/v1: public facts of THIS call, computed from the final prompt; the prompt itself is not stored.
        self._check_evaluation_past_analysis(iid)
        dispatch = D.build(role, prompt, hits, delivered, instructions_at=instructions_at)
        if role == "router":
            from .flowgraph import collection_key, router_dispatch_collection
            collection, dispatch["evidence_refs"] = router_dispatch_collection(classifier_bundle, prompt)
            if collection is not None and self._workflow_run_id is not None:
                key = collection_key([], collection)
                with db.session() as s:
                    workflow = s.scalar(select(WorkflowRun).where(WorkflowRun.id == self._workflow_run_id).with_for_update())
                    if workflow is not None:
                        snapshot = workflow.snapshot or {}
                        routing = snapshot.get("routing_collections") or {}
                        # Audit enrichment belongs to this call's provenance, independently of observation recency.
                        if collection != snapshot.get("collection") and key not in routing:
                            workflow.snapshot = {**snapshot, "routing_collections": {**routing, key: collection}}
                        dispatch["collection_key"] = key
        runlog.emit(iid, "agent_started", f"{role} 시작", {"role": role, "model": model, "effort": effort, "call_id": call_id,
                                                         "investigation_seq": getattr(self, "_investigation_seq", None),
                                                         "dispatch": dispatch})
        from .runtime_resume import fingerprint, source_fingerprint
        from .analysis_context import rag_usage
        input_sha = fingerprint({'role': role, 'prompt': prompt, 'schema': schema, 'model': model, 'effort': effort,
                                 'code': source_fingerprint(), 'settings': self.cfg.model_dump(mode='json')})
        if self._workflow_run_id is not None:
            with db.session() as s:
                workflow = s.get(WorkflowRun, self._workflow_run_id)
                cached = ((workflow.snapshot or {}).get('read_calls') or {}).get(input_sha) if workflow else None
                if cached:
                    model_cls.model_validate(cached['output'])
                    runlog.emit(iid, "agent_finished", "저장된 동일 입력의 분석 결과를 재사용했습니다.",
                                {"role": role, "call_id": call_id, "model": model, "status": "succeeded",
                                 "agent_run_id": cached['agent_run_id'], "cached": True})
                    return AgentCall(True, cached['output'], cached['agent_run_id'], model=model, effort=effort, call_id=call_id)
        attempts, err, result = 0, None, None
        provider_attempts = 0
        err_kind = None
        attempt_usages, attempt_errors = [], []
        dur = 0
        for attempt in (1, 2):  # invalid output -> one retry
            attempts = attempt
            try:
                from .runtime_budget import call_trace, record_attempt_error
                from .llm.progress import observe
                def progress(summary, detail):
                    runlog.emit(iid, "agent_progress", summary,
                                {**detail, "call_id": call_id, "validation_round": attempt})
                with call_trace(call_id, attempt, attempt_errors), observe(progress):
                    result = self._complete_waiting_for_quota(iid, role, prompt, schema, model, effort)
                provider_attempts += result.provider_attempts if result.provider_attempts is not None else 1
                attempt_usages.append(result.usage)
                dur += result.duration_ms
                model_cls.model_validate(result.data)
                err = err_kind = None
                break
            except LLMError as e:
                actual = e.provider_attempts if e.provider_attempts is not None else 1
                provider_attempts += actual
                if actual:
                    attempt_usages.append(e.usage)
                dur += e.duration_ms or 0
                err, err_kind = f"{e.kind}: {e.message}", e.kind
                record_attempt_error(attempt_errors, e.kind, attempt, reset_seconds=e.reset_seconds)
                result = None
                if e.kind != "invalid_output":
                    break
            except ValidationError as e:
                err, err_kind = f"invalid_output: schema validation failed ({e.error_count()} errors)", "invalid_output"
                record_attempt_error(attempt_errors, err_kind, attempt)
                result = None
        from .llm.base import Usage
        # A known retry cannot fill a gap in an earlier attempt. Keep each counter
        # independent; zero is observed usage, not a missing value.
        in_tok = (sum(u.input_tokens for u in attempt_usages)
                  if all(u.input_tokens is not None for u in attempt_usages) else None)
        out_tok = (sum(u.output_tokens for u in attempt_usages)
                   if all(u.output_tokens is not None for u in attempt_usages) else None)
        cost = estimate_cost(self.cfg, model, Usage(input_tokens=in_tok, output_tokens=out_tok))
        with db.session() as s:
            run = AgentRun(incident_id=iid, role=role, provider=self.provider.name, model=model,
                           reasoning_effort=effort, input_tokens=in_tok, output_tokens=out_tok,
                           estimated_cost_usd=cost, duration_ms=dur, status="succeeded" if err is None else "failed",
                           attempts=provider_attempts, output=redact_obj(result.data) if result else None,
                           error=redact(err)[:800] if err else None)
            s.add(run)
            s.flush()
            from .eval_retrieval import citation_docs
            output = result.data if result else {}
            rag_tracking = rag_usage(hits, prompt, output)
            if self.evaluation_rag == "on":
                cause_refs = {ref for candidate in output.get("root_cause_candidates") or []
                              for ref in candidate.get("evidence_refs") or []}
                rag_tracking["cited"] = sorted(set(rag_tracking["cited"]) | (cause_refs & set(rag_tracking["delivered"])))
            evaluation_rag_citations = citation_docs(hits, rag_tracking["cited"])
            for h in hits:
                if h['ref'] not in rag_tracking['cited']:
                    continue
                s.add(Citation(agent_run_id=run.id, chunk_id=h["chunk_id"], score=h["score"]))
            # Existing JSON audit payload carries observed subtotals without changing
            # AgentRun's nullable complete-total columns or model output schema.
            audit(s, role, "agent_run", iid, agent_run_id=run.id, status=run.status, model=model,
                  input_sha256=input_sha, rag_usage=rag_tracking, role_calls=1,
                  **({"evaluation_rag_citations": evaluation_rag_citations} if evaluation_rag_citations else {}),
                  provider_attempts=provider_attempts, validation_rounds=attempts, attempt_errors=attempt_errors,
                  usage_summary={
                      "known_input_tokens": sum(u.input_tokens for u in attempt_usages if u.input_tokens is not None),
                      "known_output_tokens": sum(u.output_tokens for u in attempt_usages if u.output_tokens is not None),
                      "missing_usage_attempts": sum(u.input_tokens is None or u.output_tokens is None
                                                    for u in attempt_usages)})
            rid = run.id
            if self._workflow_run_id is not None:
                workflow = s.scalar(select(WorkflowRun).where(WorkflowRun.id == self._workflow_run_id).with_for_update())
                if workflow:
                    snapshot = workflow.snapshot or {}
                    role_attempt = {"role": role, "call_id": call_id, "agent_run_id": rid, "required": role != "router",
                                    "final_kind": err_kind, "attempt_errors": attempt_errors}
                    snapshot = {**snapshot, "role_attempts": [*snapshot.get("role_attempts", []), role_attempt]}
                    if result is not None:
                        snapshot["read_calls"] = {**snapshot.get("read_calls", {}), input_sha: {
                            "output": redact_obj(result.data), "agent_run_id": rid}}
                    workflow.snapshot = snapshot
        broker.publish(iid, "agent_run")
        _out = result.data if result else {}
        runlog.emit(iid, "agent_finished",
                    (str(_out.get("summary") or "")[:400] if err is None else f"{role} 실패: {err}"[:400]) or f"{role} 완료",
                    {"role": role, "call_id": call_id, "model": model, "effort": effort, "status": "succeeded" if err is None else "failed",
                     "agent_run_id": rid, "input_tokens": in_tok, "output_tokens": out_tok, "duration_ms": dur,
                     "confidence": _out.get("confidence"),
                     "root_cause_candidates": [{"cause": c.get("cause"), "confidence": c.get("confidence"),
                                                "evidence_refs": c.get("evidence_refs")}
                                               for c in (_out.get("root_cause_candidates") or [])[:3]]})
        usage = dict(cost_usd=cost, model=model, effort=effort, input_tokens=in_tok, output_tokens=out_tok, call_id=call_id)
        self._request_readings(iid)
        if err is None:
            return AgentCall(True, result.data, rid, **usage)
        return AgentCall(False, None, rid, err, error_kind=err_kind, **usage)

    def _complete_waiting_for_quota(self, iid: int, role: str, prompt: str, schema: dict, model: str, effort: str | None):
        """Call the provider; while every Codex account is at its usage limit, save state, wait and retry.

        Never switches to another provider (no API key, no Claude). The wait honours pause/stop, so the operator can
        still hand the incident off. After `quota_wait_max_s` the original quota error is raised and the incident is
        handed off with the analysis so far."""
        waited, announced = 0.0, False
        from .runtime_budget import complete, aggregate_usage
        runtime = getattr(self, '_incident_runtime', None)
        prior_usage, prior_duration, actual_attempts = [], 0, 0
        capture = getattr(self.provider, "capture_events", None)
        while True:
            self._check_evaluation_past_analysis(iid)
            try:
                with capture() if capture else nullcontext([]) as events:
                    try:
                        res = complete(runtime, self.provider, role, prompt, schema, model, effort, self.cfg.llm.timeout_s)
                    finally:
                        if events:
                            self._relay_pool_events(iid, events)
                actual_attempts += res.provider_attempts or 0
                res.provider_attempts = actual_attempts
                res.usage = aggregate_usage([*prior_usage, res.usage]) if prior_usage else res.usage
                res.duration_ms += prior_duration
                if announced:
                    runlog.emit(iid, "resumed", "Codex 사용 한도가 풀려 분석을 이어갑니다.", {"after_s": round(waited)})
                return res
            except LLMError as e:
                actual_attempts += e.provider_attempts or 0
                if e.provider_attempts:
                    prior_usage.append(e.usage)
                prior_duration += e.duration_ms or 0
                e.usage, e.duration_ms, e.provider_attempts = aggregate_usage(prior_usage), prior_duration, actual_attempts
                if e.kind != "quota":
                    raise
                limit = self.settings.quota_wait_max_s
                if waited >= limit:
                    raise
                step = float(max(1, min(self.settings.quota_recheck_s, getattr(self.provider, "next_available_in", lambda: 60)() or 60)))
                if not announced:
                    runlog.emit(iid, "waiting_quota", "두 Codex 계정 모두 사용 한도입니다. 상태를 저장하고 대기합니다(API·Claude로 전환하지 않음).",
                                {"retry_in_s": round(step), "max_wait_s": limit,
                                 "pool": getattr(self.provider, "status", lambda: {})()})
                    announced = True
                runlog.gate(iid, f"에이전트 {role} 재시도")
                # 긴 quota backoff도 중단 확인 기한보다 짧게 나눈다. 중단 후에는
                # 공급자를 다시 호출하지 않고 다음 경계로 종료 신호를 전달한다.
                remaining = min(step, max(0, limit - waited))
                while remaining > 0:
                    chunk = min(1.0, remaining)
                    if runtime:
                        try:
                            runtime.wait(chunk, horizon=remaining + self.cfg.llm.timeout_s)
                        except LLMError as stop:
                            stop.reset_seconds = e.reset_seconds
                            stop.usage = aggregate_usage(prior_usage)
                            stop.duration_ms, stop.provider_attempts = prior_duration, actual_attempts
                            raise
                    self._sleep(chunk)
                    waited += chunk
                    remaining -= chunk
                    runlog.gate(iid, f"에이전트 {role} 재시도")

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self._stop.is_set():
            time.sleep(min(1.0, max(0.0, end - time.monotonic())))

    def _relay_pool_events(self, iid: int, events: list[tuple[str, dict]]) -> None:
        """Publish the account events captured by this specific incident call."""
        for kind, detail in events:
            if kind == "account_switched":
                runlog.emit(iid, "account_switched", f"Codex 계정을 {detail.get('from')} → {detail.get('to')}로 전환했습니다.", detail)
            elif kind == "account_limited":
                runlog.emit(iid, "note", f"Codex 계정 {detail.get('account')} 사용 한도 도달 (약 {detail.get('blocked_for_s')}초)", detail)
            elif kind == "account_auth_failed":
                runlog.emit(iid, "note", f"Codex 계정 {detail.get('account')} 인증 실패 — 재로그인이 필요합니다.", detail)

    # ----------------------------------------------------------------- RAG
    def _check_evaluation_past_analysis(self, iid):
        if getattr(self, "evaluation_rag", None) == "on":
            from .eval_retrieval import PastAnalysisUnavailable, past_analysis_blocked

            with db.session() as s:
                blocked = past_analysis_blocked(s, iid)
            if blocked:
                raise PastAnalysisUnavailable("evaluation past-analysis retrieval was disabled or changed")

    def _retrieve_general(self, iid, bundle, decision) -> list[dict]:
        from .eval_retrieval import retrieve

        self._check_evaluation_past_analysis(iid)
        hits = retrieve(iid, self.evaluation_rag, "general_documents",
                        lambda: self._rag(self._rag_query(bundle, decision)), [])
        self._check_evaluation_past_analysis(iid)
        if self.evaluation_rag == "on":
            for hit in hits:
                hit["evaluation_retrieval_points"] = ["general_documents"]
        return hits

    def _retrieve_workflow_memory(self, iid, bundle, decision, incident_view):
        from .eval_retrieval import retrieve
        from .resolution_memory import analysis_signature, precedent, signature as make_signature

        hits = self._retrieve_general(iid, bundle, decision)
        signature = make_signature(bundle.findings, bundle.dependencies, incident_view.get("signals"))
        signature_v2 = analysis_signature(signature, decision.features)

        def search_signature():
            refs = list(hits)
            self._memory_precedent(signature, refs, signature_v2=signature_v2, iid=iid,
                                   created_at=incident_view.get("created_at"))
            return refs[len(hits):]

        signature_hits = retrieve(iid, self.evaluation_rag, "signature_search", search_signature, [])
        self._check_evaluation_past_analysis(iid)
        if self.evaluation_rag == "on":
            for hit in signature_hits:
                hit["evaluation_retrieval_points"] = ["signature_search"]
        hits.extend(signature_hits)
        match = retrieve(iid, self.evaluation_rag, "precedent_reuse",
                         lambda: precedent(hits, signature, current_v2=signature_v2), None)
        point = "precedent_reuse"
        if match is None:
            point = "inherited_precedent"
            match = retrieve(iid, self.evaluation_rag, point, lambda: self._inherit_precedent(
                iid, incident_view, signature, hits, signature_v2=signature_v2), None)
        self._check_evaluation_past_analysis(iid)
        if self.evaluation_rag == "on" and match is not None:
            for hit in hits:
                if hit["doc"] == match["doc"]:
                    hit.setdefault("evaluation_retrieval_points", []).append(point)
        return hits, signature, signature_v2, match

    def _rag_query(self, b: Bundle, d: R.Decision) -> str:
        # Query construction is a node of the retrieval configuration that rag_tuning evaluates and applies.
        from .rag_query import build
        from .rag_tuning import active_config
        return build(active_config().query_mode, b.workload, d.features, b.findings, b.dependencies)

    def _rag_kinds_allowed(self) -> list[str]:
        from .rag_tuning import production_kinds
        return list(self.rag_kinds) if self.rag_kinds is not None else production_kinds(self.cfg)

    @staticmethod
    def _memory_reference(s, document, memory: dict, n: int, *, inherited: bool = False) -> list[dict]:
        """Give each citable span its own stored chunk ID and keep complete steps on the first hit."""
        from sqlalchemy.orm import defer
        from .models import RagChunk
        from .resolution_memory import memory_steps

        chunks = list(s.scalars(select(RagChunk).options(defer(RagChunk.embedding), defer(RagChunk.tsv))
                                .where(RagChunk.document_id == document.id, RagChunk.retired_at.is_(None))
                                .order_by(RagChunk.chunk_ix)))
        refs = []
        for index, chunk in enumerate(chunks):
            ref = {"ref": f"R{n + index}", "chunk_id": chunk.id, "doc": chunk.doc,
                   "source": document.source, "chunk_ix": chunk.chunk_ix, "score": 0.0, "hybrid_score": 0.0,
                   "source_uri": document.source_uri, "locator": chunk.locator, "section": chunk.section,
                   "license": document.license, "attribution": document.attribution, "content": chunk.content,
                   "channel": "memory"}
            if inherited:
                ref["inherited"] = True
            if index == 0:
                ref["memory"] = {**memory, "steps": memory_steps(chunks, document.source)}
            else:
                ref["memory_continuation"] = True
            refs.append(ref)
        return refs

    def _memory_precedent(self, signature: list[str], hits: list[dict], *, signature_v2: list[str] | None = None,
                          iid: int | None = None, created_at=None) -> None:
        """Append the best eligible memory using its signature and confirmation metadata."""
        from .resolution_memory import (MEMORY_KINDS, PAST_ANALYSIS, PRECEDENT_SOURCES, best_memory,
                                        live_memory_candidate, memory_candidates, past_analysis_enabled)

        allowed_kinds = self._rag_kinds_allowed()
        kinds = tuple(k for k in MEMORY_KINDS if k in allowed_kinds)
        has_signature = any(not t.startswith("signal:") for t in (*signature, *(signature_v2 or [])))
        if not kinds or (not has_signature and self.evaluation_rag != "on"):
            return
        try:
            created = datetime.fromisoformat(str(created_at))
        except ValueError:
            if self.evaluation_rag == "on":
                raise
            return
        try:
            self._check_evaluation_past_analysis(iid)
            with db.session() as s:
                allowed = PRECEDENT_SOURCES if self.memory_sources is None else self.memory_sources
                enabled = past_analysis_enabled(s)
                sources = tuple(source for source in PRECEDENT_SOURCES
                                if source in allowed and (source != PAST_ANALYSIS or enabled))
                if not sources:
                    return
                self._record_memory_search(iid, "signature")
                _, scope = self._memory_scope(s, kinds)
                docs = memory_candidates(s, kinds, sources, **scope)
                if not has_signature:
                    return
                checked = {}

                def check(candidate):
                    key = candidate["doc"]
                    if key not in checked:
                        checked[key] = live_memory_candidate(s, key, **scope)
                    return checked[key]

                def observed_is_current(candidate):
                    _, current = check(candidate)
                    return current == candidate

                scoring = {"current_v2": signature_v2, "sources": sources, "created_at": created,
                           "exclude_incident": iid, "observed_is_current": observed_is_current}
                while (best := best_memory(docs, signature, **scoring)) is not None:
                    if any(hit.get("doc") == best["doc"] for hit in hits):
                        return
                    document, current = check(best)
                    if current == best:
                        refs = self._memory_reference(s, document, current, len(hits) + 1)
                        if refs:
                            hits.extend(refs)
                            return
                    # A refresh can replace the text or policy metadata after the candidate scan.
                    docs = [d for d in docs if d["doc"] != best["doc"]]
                    if current and current != best and current["kind"] in kinds:
                        docs.append(current)
        except Exception as e:  # noqa: BLE001
            if self.evaluation_rag == "on":
                raise
            log.warning("memory precedent lookup failed: %s", type(e).__name__)

    def _inherit_precedent(self, iid: int, incident_view: dict, signature: list[str], hits: list[dict], *,
                           signature_v2: list[str]) -> dict | None:
        """Reuse a recent workload precedent only when its current document still qualifies."""
        from .resolution_memory import (CONTINUITY_MINUTES, MEMORY_KINDS, PAST_ANALYSIS, PRECEDENT_SOURCES,
                                        RESOLUTION_SOURCES, inherited_precedent, live_memory_candidate,
                                        memory_candidates, past_analysis_enabled)

        try:
            created = datetime.fromisoformat(str(incident_view.get("created_at")))
        except ValueError:
            if self.evaluation_rag == "on":
                raise
            return None
        kinds = [kind for kind in self._rag_kinds_allowed() if kind in MEMORY_KINDS]
        if not kinds:
            return None
        try:
            self._check_evaluation_past_analysis(iid)
            with db.session() as s:
                allowed = PRECEDENT_SOURCES if self.memory_sources is None else self.memory_sources
                enabled = past_analysis_enabled(s)
                sources = [source for source in PRECEDENT_SOURCES
                           if source in allowed and (source != PAST_ANALYSIS or enabled)]
                if not sources:
                    return None
                resolution_sources = [source for source in RESOLUTION_SOURCES if source in sources]
                epoch, scope = self._memory_scope(s, kinds)

                def observed_is_current(candidate):
                    _, current = live_memory_candidate(s, candidate["doc"], **scope)
                    return current == candidate

                self._record_memory_search(iid, "continuity")
                previous = self._inheritance_inputs(s, epoch, iid, incident_view, created, CONTINUITY_MINUTES)
                for previous_id, key in previous:
                    if not key:
                        continue
                    document, candidate = live_memory_candidate(s, key, **scope)
                    if candidate is None:
                        continue
                    resolutions = []
                    if (candidate["source"] == PAST_ANALYSIS and candidate["incident_id"] is not None
                            and resolution_sources):
                        resolutions = memory_candidates(s, kinds, resolution_sources, incident_id=candidate["incident_id"],
                                                        **scope)
                    match = inherited_precedent([{"incident_id": previous_id, "memory": candidate}], signature, kinds,
                                                current_v2=signature_v2, sources=sources, created_at=created,
                                                exclude_incident=iid, resolutions=resolutions,
                                                observed_is_current=observed_is_current)
                    if match is None:
                        continue
                    hit = next((h for h in hits if h.get("doc") == key and "memory" in h), None)
                    if hit is None:
                        refs = self._memory_reference(s, document, candidate, len(hits) + 1, inherited=True)
                        if not refs:
                            continue
                        hits.extend(refs)
                        hit = refs[0]
                    return {**match, "ref": hit["ref"]}
        except Exception as e:  # noqa: BLE001
            if self.evaluation_rag == "on":
                raise
            log.warning("inherited precedent lookup failed: %s", type(e).__name__)
        return None

    def _memory_scope(self, s, kinds):
        from .eval_corpus import document_ids, retrieval_epoch

        scope = {"incident_ids": self.memory_incident_ids}
        epoch = {}
        if self.audit_memory_searches and "eval_memory" in kinds:
            epoch = retrieval_epoch(s, rag_on=self.evaluation_rag == "on", pin=self.evaluation_corpus_pin)
            scope["document_ids"] = document_ids(s, epoch, memory_only=True, validated=self.evaluation_rag == "on")
        return epoch, scope

    @staticmethod
    def _inheritance_inputs(s, epoch, iid, view, created, minutes):
        from .eval_corpus import eligible_incident, unflagged_incident

        lower_bound = created - timedelta(minutes=minutes)
        ns, workload = view.get("namespace"), view.get("workload")
        manifest = epoch.get("manifest")
        if manifest is not None:
            return [(entry["incident_id"], entry["doc_key"]) for entry in manifest["inheritance"]
                    if entry["namespace"] == ns and entry["workload"] == workload and entry["incident_id"] < iid
                    and lower_bound <= datetime.fromisoformat(entry["created_at"]) < created][:5]
        query = select(Incident).where(
            Incident.namespace == ns, Incident.workload == workload, Incident.id < iid,
            Incident.created_at >= lower_bound, Incident.created_at < created, unflagged_incident())
        if epoch:
            query = query.where(eligible_incident(epoch))
        previous = s.scalars(query.order_by(Incident.id.desc()).limit(5))
        return [(inc.id, ((inc.handoff or {}).get("precedent") or {}).get("doc")) for inc in previous]

    def _record_memory_search(self, iid: int | None, channel: str) -> None:
        if iid is not None and self.audit_memory_searches:
            from .evalrun import MEMORY_SEARCH_EVENT

            # Commit the attempt independently so failed searches still appear in the receipt.
            with db.session() as s:
                audit(s, "evaluation", MEMORY_SEARCH_EVENT, iid, channel=channel)

    def _rag(self, query: str) -> list[dict]:
        from copy import deepcopy
        from .runtime_resume import fingerprint
        from .rag_tuning import active_config
        from .resolution_memory import MEMORY_KINDS
        retrieval = active_config()
        self._retrieval_key = retrieval.key()
        kinds = [kind for kind in self._rag_kinds_allowed() if kind not in MEMORY_KINDS]
        if not kinds or self.rag is None:
            if self.evaluation_rag == "on":
                raise RuntimeError("evaluation RAG search is unavailable")
            return []
        key = fingerprint({'query': query, 'kinds': kinds, 'references': self.cfg.use_reference_guide,
                           'retrieval': retrieval.key()})
        if self._workflow_run_id is not None and not self.audit_memory_searches:
            with db.session() as s:
                row = s.get(WorkflowRun, self._workflow_run_id)
                cached = ((row.snapshot or {}).get('rag_searches') or {}) if row else {}
                if key in cached:
                    return deepcopy(cached[key])
        try:
            with db.session() as s:
                options = retrieval.search_kwargs()
                if self.audit_memory_searches:
                    from .eval_corpus import document_ids, retrieval_epoch

                    epoch = retrieval_epoch(s, rag_on=self.evaluation_rag == "on", pin=self.evaluation_corpus_pin)
                    if epoch.get("manifest") is not None:
                        options["document_ids"] = document_ids(s, epoch, validated=self.evaluation_rag == "on")
                hits = self.rag.search(s, query, kinds=kinds, **options)
        except Exception as e:  # noqa: BLE001
            if self.evaluation_rag == "on":
                raise
            log.warning("RAG search failed: %s", type(e).__name__)
            return []
        result = [{"ref": f"R{i + 1}", "chunk_id": h.chunk_id, "doc": h.doc, "source": h.source,
                   "chunk_ix": h.chunk_ix, "score": h.score, "hybrid_score": h.hybrid_score,
                   "source_uri": h.source_uri, "locator": h.locator, "section": h.section,
                   "license": h.license, "attribution": h.attribution,
                   "content": h.content} for i, h in enumerate(hits)]
        if self._workflow_run_id is not None and not self.audit_memory_searches:
            with db.session() as s:
                row = s.scalar(select(WorkflowRun).where(WorkflowRun.id == self._workflow_run_id).with_for_update())
                if row is None:
                    raise RuntimeError('검색 결과를 저장할 실행 원장 없음')
                searches = dict((row.snapshot or {}).get('rag_searches') or {})
                searches.setdefault(key, redact_obj(result))
                row.snapshot = {**(row.snapshot or {}), 'rag_searches': searches}
                return deepcopy(searches[key])
        return result
