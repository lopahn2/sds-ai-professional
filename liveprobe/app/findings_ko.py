"""What the collected evidence says now, for the 근거 수집 card (2026-11-28).

The evidence card used to show counts. Operators need the situation the evidence describes. This module turns the
deterministic findings (`evidence_depth.findings`, the `E10_findings` block every analyst reads) and the router's
evidence verdict into Korean checklist rows, each linked to the evidence refs that support it. Fixed phrases with
values from the findings only: no model text, no log lines.
"""
from __future__ import annotations

from typing import Any

VERDICT_KO = {"fault_observed": "장애 관측 중", "currently_healthy": "현재 정상", "insufficient": "근거 부족"}
VERDICT_DETAIL_KO = {
    "fault_observed": "수집한 상태·지표·로그에 실패가 직접 보입니다.",
    "currently_healthy": "Deployment·Pod·Service가 모두 준비 상태이고 직접적인 실패가 보이지 않습니다.",
    "insufficient": "핵심 근거가 비었거나 수집에 실패해 상황을 판단하기 어렵습니다.",
}


def _num(v: Any, nd: int = 2) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return "미관측"
    return f"{v:.{nd}f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def _pct(v: Any) -> str:
    return f"{round(v * 100)}%" if isinstance(v, (int, float)) and not isinstance(v, bool) else "미관측"


def finding_ko(f: dict) -> dict | None:
    """One checklist row: {kind, label_ko, detail_ko, refs, severity}. Unknown kinds are skipped."""
    kind = f.get("kind")
    if kind in ("cpu_limit_binding", "cpu_limit_from_admission"):
        binding = kind == "cpu_limit_binding"
        detail = (f"Pod {f.get('pod') or '?'} CPU 한도 {_num(f.get('cpu_limit_cores'), 3)}코어 · 사용 "
                  f"{_num(f.get('cpu_usage_cores'), 3)}코어(한도의 {_pct(f.get('utilization_of_limit'))}) · 스로틀 비율 "
                  f"{_pct(f.get('throttled_period_ratio'))}")
        if f.get("workload_peak_cpu_cores_20m") is not None:
            detail += f" · 최근 20분 최대 {_num(f.get('workload_peak_cpu_cores_20m'), 3)}코어"
        source = "배포 템플릿" if f.get("limit_in_deployment_template") else "네임스페이스 기본값(LimitRange)"
        return {"kind": kind, "label_ko": ("CPU 한도에 걸려 처리가 지연됩니다" if binding
                                           else "CPU 한도가 배포가 아닌 네임스페이스 기본값에서 왔습니다"),
                "detail_ko": f"{detail} · 한도 출처: {source}", "refs": ["E2_pods", "E6_metrics", "E10_findings"],
                "severity": "warn" if binding else "info"}
    if kind == "namespace_default_limits":
        return {"kind": kind, "label_ko": "네임스페이스 기본 자원 한도가 적용됩니다",
                "detail_ko": f"LimitRange {len(f.get('limit_ranges') or [])}개", "refs": ["E10_findings"], "severity": "info"}
    if kind == "recent_restart":
        liveness = f.get("liveness_failures") or 0
        detail = (f"Pod {f.get('pod') or '?'}/{f.get('container') or '?'} 재시작 {f.get('restart_count')}회 · 마지막 종료 "
                  f"{f.get('last_terminated_reason') or '미관측'}(코드 {f.get('last_exit_code') if f.get('last_exit_code') is not None else '미관측'})")
        if liveness:
            detail += f" · liveness 실패 {liveness}회"
        return {"kind": kind, "label_ko": ("liveness 실패로 컨테이너가 재시작됐습니다" if liveness
                                           else "컨테이너가 최근 재시작됐습니다"),
                "detail_ko": detail, "refs": ["E2_pods", "E5_recent_events"], "severity": "warn"}
    if kind == "db_pool_state":
        trend = f.get("active_trend") or {}
        saturated = isinstance(f.get("active"), (int, float)) and isinstance(f.get("max"), (int, float)) \
            and f["max"] and f["active"] >= f["max"]
        detail = f"사용 중 {_num(f.get('active'))}/{_num(f.get('max'))} · 대기 스레드 {_num(f.get('pending'))}"
        if trend.get("never_released"):
            detail += " · 관측 구간 내내 반환되지 않음"
        if trend.get("resets_to_minimum"):
            detail += f" · 최소값으로 {trend['resets_to_minimum']}회 초기화(재시작 추정)"
        label = ("DB 커넥션 풀이 가득 찼습니다" if saturated else
                 "DB 커넥션 풀 사용이 반환 없이 늘어납니다" if trend.get("never_released") else "DB 커넥션 풀 사용이 늘어납니다")
        return {"kind": kind, "label_ko": label, "detail_ko": detail, "refs": ["E6_metrics", "E10_findings"],
                "severity": "danger" if saturated else "warn"}
    if kind == "caller_retry_amplification":
        return {"kind": kind, "label_ko": "호출 서비스의 재시도가 요청을 부풀립니다",
                "detail_ko": (f"{f.get('workload') or '?'} 유입 {_num(f.get('workload_requests_per_s'))} req/s · 호출측 "
                              f"{_num(f.get('caller_requests_per_s'))} req/s · 호출 1건당 {_num(f.get('requests_per_caller_request'))}건"),
                "refs": ["E4_callers", "E6_metrics"], "severity": "warn"}
    if kind == "latency_above_usual":
        return {"kind": kind, "label_ko": "응답이 평소보다 크게 느립니다",
                "detail_ko": (f"{f.get('workload') or '?'} 평균 응답 {_num(f.get('mean_latency_ms_1m'))}ms · 평소 "
                              f"{_num(f.get('usual_latency_ms_24h'))}ms · 평소의 {_num(f.get('times_usual'))}배"),
                "refs": ["E6_metrics", "E10_findings"], "severity": "warn"}
    if kind == "dependency_without_ready_endpoints":
        settings = ", ".join(f.get("named_by_workload_settings") or []) or "?"
        return {"kind": kind, "label_ko": "호출하는 서비스에 준비된 Pod가 없습니다",
                "detail_ko": f"{f.get('workload') or '?'} → {f.get('dependency') or '?'} · 준비된 엔드포인트 0개 · 호출 설정: {settings}",
                "refs": ["E11_dependencies", "E10_findings"], "severity": "danger"}
    if kind == "source_connection_leak":
        return {"kind": kind, "label_ko": "소스 코드에 커넥션을 닫지 않는 경로가 있습니다",
                "detail_ko": f"{f.get('file') or '?'}:{f.get('line') or '?'} {f.get('method') or ''}".strip(),
                "refs": ["E12_source"], "severity": "warn"}
    if kind == "caller_retry_without_backoff":
        return {"kind": kind, "label_ko": "호출 서비스가 대기 없이 재시도하도록 설정돼 있습니다",
                "detail_ko": f"{f.get('caller') or '?'} · {f.get('setting') or '?'} · 재시도 {f.get('retries')}회 · backoff {f.get('backoff')}",
                "refs": ["E12_source"], "severity": "info"}
    if kind == "dependency_access_config":
        return {"kind": kind, "label_ko": "의존 서비스의 접근 설정을 확인해야 합니다",
                "detail_ko": f"{f.get('service') or '?'} · ConfigMap {f.get('configmap') or '?'} · 설정 {len(f.get('lines') or [])}줄",
                "refs": ["E11_dependencies", "E12_source"], "severity": "info"}
    return None


def findings_ko(findings: list[dict] | None) -> list[dict]:
    """Checklist rows, most severe first, duplicates (same label and detail) once."""
    rows, seen = [], set()
    for f in findings or []:
        if not isinstance(f, dict):
            continue
        row = finding_ko(f)
        if row is None or (row["label_ko"], row["detail_ko"]) in seen:
            continue
        seen.add((row["label_ko"], row["detail_ko"]))
        rows.append(row)
    order = {"danger": 0, "warn": 1, "info": 2}
    return sorted(rows, key=lambda r: order.get(r["severity"], 3))


def verdict_ko(state: str | None) -> dict | None:
    if state not in VERDICT_KO:
        return None
    return {"state": state, "label_ko": VERDICT_KO[state], "detail_ko": VERDICT_DETAIL_KO[state]}


def collection_verdict(collection: dict) -> str | None:
    """Apply the router's observation rules to the frozen bundle without using historical alerts."""
    from dataclasses import fields
    from .evidence import Bundle, EvidenceItem
    from .router import decide, latency_above_usual
    from .k8s import parse_ts
    items = [EvidenceItem(source=it["source"], target=it["target"], payload=it.get("payload"), error=it.get("error"),
                          collected_at=parse_ts(it.get("collected_at")), supporting=it.get("supporting", False))
             for it in collection.get("items") or []]
    data = {field.name: collection[field.name] for field in fields(Bundle)
            if field.name in collection and field.name != "items"}
    if "namespace" not in data or "workload" not in data:
        return None
    bundle = Bundle(**data, items=items)
    state = decide(bundle, recent_minutes=15, allow_authority_shortcut=False).features.get("evidence_state")
    if state == "currently_healthy" and latency_above_usual(bundle.metrics, bundle.workload):
        return "fault_observed"      # the checklist below it names the slow response
    return state
