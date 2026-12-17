"""업무 시스템의 표시 이름과 현재 관제 대상. 자원의 소속은 언제나 수집한 라벨을 따른다."""
from __future__ import annotations

LIFECYCLE_LABEL = "liveprobe.io/lifecycle"


def system_ko(system: str | None) -> str:
    """업무 시스템의 표시 이름. 워크로드의 app.kubernetes.io/part-of 라벨 값을 그대로 쓴다."""
    return system or ""


def current_inventory(inventory: dict, historical_namespaces=()) -> tuple[dict, set[str]]:
    """활성 관제에서 이력 전용 환경과 명시적으로 은퇴한 리소스를 제외한다."""
    retired: set[str] = set()
    historical = set(historical_namespaces)
    deployments = {(d.get("metadata", {}).get("namespace"), d.get("metadata", {}).get("name"))
                   for d in inventory.get("deployments", [])
                   if (d.get("metadata", {}).get("labels") or {}).get(LIFECYCLE_LABEL) == "retired"}
    result = dict(inventory)
    result["namespaces"] = [ns for ns in inventory.get("namespaces", [])
                            if (ns.get("metadata") or {}).get("name") not in historical]
    kinds = {"deployments": "Deployment", "pods": "pod", "services": "Service", "endpoints": "Endpoints", "ingresses": "Ingress"}
    for key, kind in kinds.items():
        kept = []
        for obj in inventory.get(key, []):
            md = obj.get("metadata") or {}
            ns, name = md.get("namespace"), md.get("name")
            excluded = ns in historical or (md.get("labels") or {}).get(LIFECYCLE_LABEL) == "retired"
            if key == "pods":
                for owner in md.get("ownerReferences") or []:
                    if owner.get("kind") == "ReplicaSet":
                        excluded |= (ns, owner.get("name", "").rsplit("-", 1)[0]) in deployments
            if excluded:
                retired.add(f"{ns}/{kind}/{name}")
                ip = (obj.get("status") or {}).get("podIP") or (obj.get("spec") or {}).get("clusterIP")
                if ip and ip != "None":
                    retired.add(f"ip/{ip}")
            else:
                kept.append(obj)
        result[key] = kept
    return result, retired
