"""Closing-67 (owner, 2026-12-14): C3 A and B1 grade the stock CPU limit against 1 core instead of 2.

Owner: "채점 조건을 좀 낮추거나 해봐 로그로 2개를 못올리는거아니야?" (decision "CPU 기준만 1코어").
The C3 and C3c business check `stock_cpu_restored` (builtin_cases, a control module) requires every shop-stock Pod's
stock CPU limit to be at least 2 cores. The evidence LiveProbe can observe shows an unthrottled peak of about 0.9 core,
so a limit sized from observation (1 core) could never pass. This module replaces only that check, in the loaded
registry, with the same parsing and a 1-core floor. The control module is unchanged. Every other check stays as written
(platform limits kept, caller retries damped, orders, database writes, errors). C3d (B2) is graded by its own sealed
checks and is not touched.
"""

from base64 import b64decode
from decimal import Decimal
from io import BytesIO
import re
from zipfile import ZipFile

from . import builtin_cases

CPU_FLOOR_RULE = "closing-67-c3-cpu-floor"
CPU_FLOOR_CORES = Decimal(1)
SCENARIOS = ("C3", "C3c")
CHECK = "stock_cpu_restored"
OWNER_DECISION = "CPU 기준만 1코어"


def stock_cpu_at_least_floor(context, window):
    """builtin_cases.stock_cpu_restored with a floor of CPU_FLOOR_CORES instead of 2."""
    pods = builtin_cases.app_pods(context, "shop-stock")
    for pod in pods:
        stock = next(container for container in pod["spec"]["containers"] if container["name"] == "stock")
        cpu = stock.get("resources", {}).get("limits", {}).get("cpu", "")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?m?", cpu):
            return False
        cores = Decimal(cpu.removesuffix("m")) / (1000 if cpu.endswith("m") else 1)
        if cores < CPU_FLOOR_CORES:
            return False
    return bool(pods)


# Whether the last `load` put the floor on each C3 scenario; series.json records it with the rule (closing-67).
LAST_APPLIED = {}


def load(loader):
    """Load the registry with the C3/C3c CPU check at the 1-core floor and record, per scenario, whether it applies.

    The builtin check is swapped in the builtin_cases module only while `loader` runs (registration reads the
    module-level name), and restored afterwards. A registry built before the swap still holds the builtin check,
    which is replaced in place. A scenario holding any other check (a scenario module's own, or a test double) keeps
    it, and LAST_APPLIED says so; the planner verifies `applied` in series.json before relying on the floor."""
    original = builtin_cases.stock_cpu_restored
    original_retry = builtin_cases.caller_retry_damped
    builtin_cases.stock_cpu_restored = stock_cpu_at_least_floor
    builtin_cases.caller_retry_damped = caller_retry_zero_or_damped  # Closing-70.
    try:
        registry = loader()
    finally:
        builtin_cases.stock_cpu_restored = original
        builtin_cases.caller_retry_damped = original_retry
    LAST_APPLIED.clear()
    LAST_APPLIED_RETRY.clear()
    names = set(registry)
    for name in SCENARIOS:
        if name not in names:
            continue
        business = registry[name].business
        if business.get(CHECK) is original:
            business[CHECK] = stock_cpu_at_least_floor
        LAST_APPLIED[name] = business.get(CHECK) is stock_cpu_at_least_floor
        if business.get(RETRY_CHECK) is original_retry:
            business[RETRY_CHECK] = caller_retry_zero_or_damped
        LAST_APPLIED_RETRY[name] = business.get(RETRY_CHECK) is caller_retry_zero_or_damped
    return registry


# Closing-70 (owner, 2026-12-14 about 22:05 KST): "0회도 인정, 다음 정지 때 적용". The builtin `caller_retry_damped`
# passes only when every shop-order Pod's effective stock-call settings are exactly one retry with a backoff of at least
# 300 ms. In C3 A-1 on 26.37 LiveProbe removed the retries altogether (retries 0), which also ends the retry storm. The
# relaxed check accepts zero retries (any backoff) as well as one retry with a backoff of at least 300 ms; any other
# value still fails. It reads the settings exactly as the builtin check does (env first, then the active profile file).
RETRY_RULE = "closing-70-c3-zero-retries"
RETRY_CHECK = "caller_retry_damped"
RETRY_OWNER_DECISION = "0회도 인정, 다음 정지 때 적용"
LAST_APPLIED_RETRY = {}


def _order_settings(context, pod):
    response = context.kube("-n", context.namespace, "exec", pod["metadata"]["name"], "-c", "order", "--",
                            "sh", "-c", builtin_cases.ORDER_RETRY_SETTINGS, "order-retry-settings",
                            builtin_cases.ORDER_PROFILE)
    lines = response.split("\n", 3)
    if len(lines) != 4:
        return None
    retries, backoff, encoding, properties = lines
    if encoding == "archive":
        with ZipFile(BytesIO(b64decode(properties))) as jar:
            properties = jar.read(builtin_cases.ORDER_PROFILE).decode()
    elif encoding != "properties":
        return None
    profile = dict(re.findall(r"(?m)^[ \t]*shopfront\.order\.stock\.(retries|backoff-ms)[ \t]*[=:][ \t]*([^\s]*)",
                              properties))
    return retries or profile.get("retries", ""), backoff or profile.get("backoff-ms", "")


def caller_retry_zero_or_damped(context, window):
    """builtin_cases.caller_retry_damped that also accepts zero retries."""
    pods = builtin_cases.app_pods(context, "shop-order")
    for pod in pods:
        settings = _order_settings(context, pod)
        if settings is None:
            return False
        retries, backoff = settings
        if retries == "0":
            continue
        if not (retries == "1" and re.fullmatch(r"[0-9]+", backoff) and int(backoff) >= 300):
            return False
    return bool(pods)


def retry_rule_record():
    """As recorded in series.json (columns.C3.retry_grading_rule); attempts are appended before dispatch."""
    return {"rule": RETRY_RULE, "scenarios": list(SCENARIOS), "check": RETRY_CHECK,
            "accepts": ["retries 0 (any backoff)", "retries 1 with backoff >= 300 ms"],
            "was": "retries 1 with backoff >= 300 ms", "owner_decision": RETRY_OWNER_DECISION,
            "applied": dict(LAST_APPLIED_RETRY), "attempts": []}


def rule_record():
    """As recorded in series.json (columns.C3.grading_rule); attempts are appended before dispatch."""
    return {"rule": CPU_FLOOR_RULE, "scenarios": list(SCENARIOS), "check": CHECK,
            "floor_cores": str(CPU_FLOOR_CORES), "was_cores": "2", "owner_decision": OWNER_DECISION,
            "applied": dict(LAST_APPLIED), "attempts": []}
