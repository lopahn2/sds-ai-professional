"""Match current fixture endpoints only when the flow postdates creation by at least the clock-skew allowance."""
from __future__ import annotations

from .k8s import parse_ts

# Must equal log_detection.RUN_LABEL
RUN_LABEL = "evaluation.liveprobe.io/run-id"
CLOCK_SKEW_S = 5.0
FixturePods = dict[str, tuple[str, frozenset[str], float]]


def listed_fixture_pods(namespace: str, pods: list[dict]) -> FixturePods:
    fixtures = {}
    for pod in pods:
        md = pod.get("metadata") or {}
        run = (md.get("labels") or {}).get(RUN_LABEL)
        if not run or not md.get("name"):
            continue
        created = parse_ts(md.get("creationTimestamp"))
        if created is None or created.tzinfo is None:
            continue
        status = pod.get("status") or {}
        ips = {entry["ip"] for entry in status.get("podIPs") or [] if entry.get("ip")}
        if primary := status.get("podIP"):
            ips.add(primary)
        fixtures[f"{namespace}/pod/{md['name']}"] = (run, frozenset(ips), created.timestamp())
    return fixtures


def is_fixture_endpoint(fixtures: FixturePods, key: str, ip: str | None, ts: float) -> bool:
    """Require the listed Pod's name and IP and a timestamp at least five seconds after creation."""
    pod = fixtures.get(key)
    if pod is None or not ip:
        return False
    _, ips, created = pod
    # A previous Pod may have used this same name and IP within the clock-skew window.
    return ip in ips and ts >= created + CLOCK_SKEW_S
