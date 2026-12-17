"""Hard limits on AI-written remediation plans, and the approval envelope a follow-up plan must stay inside.

Owner decision (2026-11-28): after one approval the AI executes its plan, but never touches the control plane or node
OS, RBAC and permissions, Secret plaintext, or LiveProbe's own namespaces. `commands.validate_operation` already
refuses RBAC/admission kinds, Secret reads, privileged or token-bearing pod fields and LiveProbe objects; these limits
add the Kubernetes scope an AI plan may reach: the incident's namespace and registered LiveProbe-owned dependency
namespaces, excluding HBA-only registrations.
"""
from __future__ import annotations

CONTROL_PLANE_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease"})
# LiveProbe's own namespaces (the same set commands.validate_operation protects). liveprobe-data holds the demo
# business databases, not LiveProbe itself, and is reachable only as a registered dependency namespace.
SELF_NAMESPACES = frozenset({"liveprobe-system", "liveprobe-observability"})
OWNED_DEPENDENCY_NAMESPACES = frozenset({"liveprobe-data"})
LIMIT_KO = {
    "secret_values_needed": "Secret 값 입력이 필요한 변경은 AI가 실행하지 않습니다.",
    "node_operation_forbidden": "노드는 cordon/uncordon만 할 수 있습니다.",
    "cluster_scoped_forbidden": "클러스터 범위 자원은 바꾸지 않습니다.",
    "control_plane_or_self": "컨트롤 플레인·LiveProbe 자체 namespace는 바꾸지 않습니다.",
    "namespace_out_of_scope": "사건 namespace와 등록된 의존 서비스 namespace 밖은 바꾸지 않습니다.",
    "dependency_unregistered": "등록되지 않은 의존 서비스는 바꾸지 않습니다.",
    "dependency_operation_forbidden": "등록된 의존 서비스에 허용되지 않은 작업입니다.",
    "no_operations": "실행할 단계가 없습니다.",
}


def allowed_namespaces(incident_namespace: str, cfg) -> set[str]:
    services = cfg.autonomy.dependency_services if cfg is not None else ()
    return {incident_namespace} | OWNED_DEPENDENCY_NAMESPACES.intersection(
        service.namespace for service in services if set(service.operations) != {"hba_rule"}
    )


def violations(operations: list[dict], dependency_steps: list[dict], *, incident_namespace: str, cfg) -> list[str]:
    """Codes of every limit the plan breaks (empty list = inside the limits)."""
    found: list[str] = []
    allowed = allowed_namespaces(incident_namespace, cfg)
    for op in operations or []:
        ns, kind = op.get("namespace"), op.get("kind")
        if op.get("op") == "secret_update":
            found.append("secret_values_needed")
        elif kind == "Node":
            if op.get("op") not in ("cordon", "uncordon"):
                found.append("node_operation_forbidden")
        elif ns is None:
            found.append("cluster_scoped_forbidden")
        elif ns in CONTROL_PLANE_NAMESPACES or ns in SELF_NAMESPACES:
            found.append("control_plane_or_self")
        elif ns not in allowed:
            found.append("namespace_out_of_scope")
    services = {d.name: d for d in (cfg.autonomy.dependency_services if cfg is not None else [])}
    for step in dependency_steps or []:
        service = services.get(step.get("service"))
        if service is None:
            found.append("dependency_unregistered")
        elif service.namespace in CONTROL_PLANE_NAMESPACES | SELF_NAMESPACES:
            found.append("control_plane_or_self")
        elif step.get("type") not in service.operations:
            found.append("dependency_operation_forbidden")
    if not (operations or dependency_steps):
        found.append("no_operations")
    return list(dict.fromkeys(found))


def envelope(operations: list[dict], dependency_steps: list[dict], side_effects: dict | None) -> dict:
    """What an approval covers: targets, namespaces, operation classes, dependency operations, irreversibility."""
    ops = operations or []
    deps = dependency_steps or []
    irreversible = (side_effects or {}).get("reversible") is False or any(s.get("irreversible") for s in deps)
    return {"targets": sorted({f"{o.get('namespace') or '_cluster'}/{o.get('kind')}/{o.get('name')}" for o in ops}),
            "namespaces": sorted({o.get("namespace") or "_cluster" for o in ops}),
            "operations": sorted({str(o.get("op")) for o in ops}),
            "target_operations": sorted({
                f"{o.get('namespace') or '_cluster'}/{o.get('kind')}/{o.get('name')}:{o.get('op')}" for o in ops
            }),
            "dependencies": sorted({
                f"{s.get('service')}:{s.get('type')}:{s.get('registration_sha256', '')}:{s.get('target_sha256', '')}"
                for s in deps
            }),
            "irreversible": bool(irreversible)}


def within(candidate: dict, approved: dict | None) -> tuple[bool, list[str]]:
    """A loop plan may run without a new approval only inside the approved envelope and with no irreversible step."""
    if not approved:
        return False, ["no_approved_envelope"]
    outside = [key for key in ("targets", "namespaces", "operations", "dependencies")
               if not set(candidate.get(key) or []) <= set(approved.get(key) or [])]
    if not {"targets", "operations"}.intersection(outside) and candidate.get("targets") and (
            not candidate.get("target_operations")
            or not set(candidate["target_operations"]) <= set(approved.get("target_operations") or [])):
        outside.append("target_operations")
    if candidate.get("irreversible"):
        outside.append("irreversible")
    return not outside, outside
