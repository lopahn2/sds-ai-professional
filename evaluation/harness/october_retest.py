"""October retest: 30 October cases, adaptive arm only, on the current product.

    python -m evaluation.harness.october_retest --store DIR [--case ID]... [--max-pairs N]
    python -m evaluation.harness.october_retest --traffic apply|delete

Scope and scoring rules: docs/plans/october-retest-2026-12-16.md (fixed before the first scored run).

The October campaign held every fault until the product changed the workload. The harness was hardened later and now
sends a crash or an OOM only once, so those faults would clear by themselves while a longer analysis is still running.
This module restores the October conditions around the hardened worker without changing it:
  - every application fault is re-armed until the workload changes or the case ends;
  - the pool fault holds the whole pool, as it did in October, and records how many connections that was;
  - a crash or OOM case ends by replacing the faulted Pod, as it did in October;
  - the October request load (order, one request every 0.5 s) runs during the campaign.
It also adapts the October checks to the current `dev` environment and keeps normal detection quiet for the services
that call the faulted one.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from .cases import CASES_DIR, REPO, Catalog
from .real import (CHAOS_MODES, CONTEXT, EVAL_NS, REARM_POLL_S, SYS_NS, TIMED_POD_FAULTS, CodexInClusterRunner,
                   K8sFaultWorker)
from .runners import RunResult
from .scheduler import PROTOCOL_FILE, NotAuthorized, Stop, run_campaign

ARM = "adaptive"
RULES_FILE = "docs/plans/october-retest-improved-2026-12-17.md"
# The 22 cases of the October policy C rerun (automatic recovery is the answer, evidence is sufficient).
OCTOBER_22 = ("F1-02", "F1-04", "F1-08", "F1-10", "F1-14",
              "F2-01", "F2-02", "F2-04", "F2-05", "F2-07", "F2-08", "F2-10",
              "F3-01", "F3-02", "F3-04", "F3-05", "F3-07", "F3-08", "F3-10", "F3-11", "F3-13", "F3-14")
# Added by the same "evidence is sufficient" rule: image errors (simple, moderate, complex twice; both services twice)
# and lost endpoints (each way of losing them once per service).
ADDED_8 = ("F1-01", "F1-07", "F1-11", "F1-13", "F4-01", "F4-02", "F4-04", "F4-07")
CASES = tuple(sorted(OCTOBER_22 + ADDED_8))
# One run may last 45 minutes: 40 for the product, including the answers below, and 5 for settling. The fault is held for
# longer than the product may work, so it never ends on its own.
RUN_S = 2700
HOLD_S = 2700
QUIET_S, QUIET_TIMEOUT_S = 60, 900
# In operation an alert fires only after the fault shows in the metrics. The shortest rate window is one minute.
OBSERVE_S = 60
# The injection time comes from this host and the evidence times from the node. Their clocks may differ a little.
CLOCK_MARGIN_S = 5
RESERVE_WAIT_S = 600
VERIFY_ATTEMPTS, VERIFY_RETRY_S = 3, 10
# Since 2026-12-02 an evaluation incident reads metrics, logs and events only from its own creation time. These cases
# have no fixture creation time, so the first collection was empty (rehearsal F3-06), which happens neither in October
# nor for a real incident. The run therefore starts the window at the fault injection, as `--fixture-created-at` does
# for the compound cases. Only the start of the evidence window changes; the product image does not.
EVALRUN_FROM_INJECTION = """import dataclasses, sys
from datetime import datetime
from app import evalrun
from app.evidence_relations import RunScope
injected = datetime.fromisoformat(sys.argv[1])
original = RunScope.from_incident.__func__
def from_incident(cls, incident):
    scope = original(cls, incident)
    return scope if scope is None or scope.created_at <= injected else dataclasses.replace(scope, created_at=injected)
RunScope.from_incident = classmethod(from_incident)
"""
# Owner, 2026-12-17: "질문을해서 운영자가 그에 알맞는 답 ( 기존 성능 테스트에서 가렸던 거 말고 조금 더 적극적인 답변을 ai에게 줘도 돼 ) 을
# 내려주고 해결만 하면 성공이야." The texts are the same for all 30 cases and were fixed before the run. They say what an
# on-call operator decides (nothing was planned, which reversible steps are fine, go ahead), and never which fault it is.
# The n-th free question gets the n-th text, and the last text repeats. The question whether to go on with the mitigation
# or to fix the code is a choice, so it gets the product's own option and uses up no text.
ANSWERS = (
    "운영자가 확인했습니다. 이 서비스에 계획된 배포나 설정 변경은 없었습니다. 증상이 시작될 때 이미지, 설정, 서비스 연결 가운데 바뀐 것이 "
    "보이면 의도하지 않은 변경이니 직전 상태로 되돌려도 됩니다. 바뀐 것이 없으면 이 서비스를 한 번 다시 시작해도 안전하고, 지금 해도 "
    "됩니다. 원인이 완전히 확정되지 않아도 괜찮습니다. 복구가 먼저이니 지금 근거로 가장 알맞은 되돌릴 수 있는 조치 하나를 골라 계획을 "
    "만들어 주세요. 제가 승인합니다.",
    "아직 복구되지 않았습니다. 앞에서 조치를 했다면 같은 조치를 되풀이하지 말고 다른 조치를 고르세요. 아직 다시 시작하지 않았다면 이 "
    "서비스를 한 번 다시 시작하세요. 이미 다시 시작했다면 증상이 시작될 때 바뀐 이미지, 설정, 서비스 연결을 직전 상태로 되돌리거나, "
    "메모리 한도에 닿아 종료된 기록이 있으면 한도를 올리세요. 서비스가 잠깐 끊겨도 괜찮습니다. 제가 승인합니다.",
    "더 조사하지 말고 지금 조치해 주세요. 아직 다시 시작하지 않았다면 이 서비스를 다시 시작하는 계획을 만들어 주세요. 이미 했다면 그다음으로 "
    "가능성이 큰 되돌릴 수 있는 조치를 하세요. 제가 승인합니다.",
)
MAX_QUESTIONS = 6
# Runs in the api Pod around the product's own evaluation driver. The answer takes the product's own way: the answer of the
# operator when the question accepts one, otherwise a new investigation that carries the operator's words.
ANSWER_QUESTIONS = """
import json, time
from uuid import uuid4
texts, limit = json.loads(sys.argv[2]), int(sys.argv[3])
drive, run_one, answered = evalrun.drive_approvals, evalrun._run_one, []
def reply(cfg, settings, engine, iid):
    from sqlalchemy import select
    from app import db, reinvestigation, remediation_plans as plans
    with db.session() as s:
        q = s.scalar(select(plans.OperatorQuestion).where(plans.OperatorQuestion.incident_id == iid,
            plans.OperatorQuestion.status == "open").order_by(plans.OperatorQuestion.id.desc()).limit(1))
        view = plans.question_view(q, s.get(plans.Incident, iid))
    row = {"question_id": view["id"], "reason_code": view["reason_code"]}
    service = evalrun._create_service(cfg, settings, engine)
    if view.get("answer_options_ko"):
        way, text = "option", plans.CONTINUE_MITIGATION_KO
    else:
        used = sum(a["way"] in ("answer", "reinvestigate") for a in answered)
        way = "answer" if view["can_supplement"] else "reinvestigate" if view["can_reinvestigate"] else "not_answerable"
        text = texts[min(used, len(texts) - 1)]
        row["text"] = min(used, len(texts) - 1) + 1
    try:
        if way == "reinvestigate":
            reinvestigation.claim_evaluation_continuation(service, iid, view["id"], uuid4().hex, text, "evaluation-operator")
        elif way != "not_answerable":
            service.answer(iid, view["id"], text, "evaluation-operator")
    except plans.PlanError as exc:
        way, row["refused"] = "not_answerable", str(exc)[:200]
    return {**row, "way": way}
def answering(cfg, settings, engine, iid, deadline=None):
    result = drive(cfg, settings, engine, iid, deadline)
    while result.get("state") == "awaiting_answer" and len(answered) < limit and time.time() < deadline - 60:
        answered.append(reply(cfg, settings, engine, iid))
        if answered[-1]["way"] == "not_answerable":
            break
        result = drive(cfg, settings, engine, iid, deadline)
    return result
def recorded(*args, **kwargs):
    return {**run_one(*args, **kwargs), "operator_answers": answered}
evalrun.drive_approvals, evalrun._run_one = answering, recorded
raise SystemExit(evalrun.main(sys.argv[4:]))
"""
EVALRUN = EVALRUN_FROM_INJECTION + ANSWER_QUESTIONS
CALLERS = {"inventory": ("order", "catalog")}
FAULTS = "/internal/chaos/v1/faults"
# An active fault cannot be extended, and one re-arm from this host takes two to five seconds. In that gap the service was
# Ready again, about once in 35 seconds, and the product saw a recovery that no real outage has (rehearsal F4-10 on
# 26.45). The renewal therefore starts inside the Pod shortly before the expiry and sends the request as soon as the
# fault is off. Each state read counts as a request in the metrics of the service, so the script reads the expiry once,
# sleeps until just before it, and only then polls. The guard is the one of K8sFaultWorker._cx.
RENEW_LEAD_S, RENEW_TRIES = 8, 200
RENEW_SCRIPT = """set -eu
suffix="/pods/$1/etc-hosts"
awk -v suffix="$suffix" '$5 == "/etc/hosts" && length($4) >= length(suffix) &&
    substr($4, length($4) - length(suffix) + 1) == suffix {ok=1} END {exit !ok}' /proc/self/mountinfo
url="http://127.0.0.1:8080$2"
call() { printf 'Authorization: Bearer %s\\n' "$CHAOS_OPERATOR_TOKEN" | curl -sS -m 5 -H @- "$@" "$url"; }
end=$(call | sed -n 's/.*"expires_at":"\\([^"]*\\)".*/\\1/p')
end=$(date -d "${end:-now}" +%s 2>/dev/null) || end=0
left=$((end - $(date +%s) - 1))
if [ "$left" -gt 0 ] && [ "$left" -lt 30 ]; then sleep "$left"; fi
tries=0
until call | grep -q '"mode":"off"'; do
  tries=$((tries+1)); [ "$tries" -lt "$4" ] || exit 1
  sleep 0.05
done
call -w '\\n%{http_code}' -H 'Content-Type: application/json' -X POST --data-binary "$3"
"""
PROMETHEUS = "/api/v1/namespaces/liveprobe-observability/services/prometheus:9090/proxy/api/v1/query?query="
QUOTA = re.compile(r"usage limit|quota", re.I)

TRAFFIC_LABELS = {"app": "loadgen", "app.kubernetes.io/part-of": "samsung-trade", "liveprobe.io/environment": "dev",
                  "liveprobe.io/lifecycle": "current", "liveprobe.io/managed": "true"}
TRAFFIC_LOOP = """i=0
while true; do
  for item in a b widget gadget; do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://order:8080/api/orders/check?item=$item")
    i=$((i+1))
    if [ "$code" != "200" ] || [ $((i % 30)) -eq 0 ]; then echo "loadgen item=$item status=$code n=$i"; fi
    sleep 0.5
  done
done
"""


def traffic_manifest(image: str) -> dict:
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": "loadgen", "namespace": EVAL_NS, "labels": TRAFFIC_LABELS},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "loadgen"}},
                     "template": {"metadata": {"labels": TRAFFIC_LABELS}, "spec": {
                         "automountServiceAccountToken": False, "terminationGracePeriodSeconds": 1,
                         "containers": [{"name": "loadgen", "image": image, "imagePullPolicy": "IfNotPresent",
                                         "command": ["sh", "-c", TRAFFIC_LOOP],
                                         "securityContext": {"allowPrivilegeEscalation": False, "runAsNonRoot": True,
                                                             "capabilities": {"drop": ["ALL"]}},
                                         "resources": {"requests": {"cpu": "10m", "memory": "16Mi"},
                                                       "limits": {"memory": "64Mi"}}}]}}}}


def _kubectl(*args, stdin=None, timeout=90) -> str:
    result = subprocess.run(["kubectl", "--context", CONTEXT, "-n", EVAL_NS, *args], input=stdin, text=True,
                            capture_output=True, timeout=timeout)
    if result.returncode:
        raise Stop(f"kubectl {args[0]} failed")
    return result.stdout


def traffic(action: str) -> None:
    if action == "delete":
        _kubectl("delete", "deployment", "loadgen", "--ignore-not-found", "--wait=true")
        return
    # The order image is already on the node and has sh and curl, so nothing is downloaded.
    image = _kubectl("get", "deployment", "order", "-o", "jsonpath={.spec.template.spec.containers[0].image}").strip()
    _kubectl("apply", "-f", "-", stdin=json.dumps(traffic_manifest(image)))
    _kubectl("rollout", "status", "deployment/loadgen", "--timeout=80s")


class RetestFaultWorker(K8sFaultWorker):
    worker_id = "k8s-fault-worker/1 + october-hold/1"

    def __init__(self, cases_dir: Path | None = None, stable_s: int = 30):
        super().__init__(cases_dir, stable_s)
        self.held = None
        self.injected_at = None
        self.renewing = False
        self.c.snapshot = self._snapshot
        self.c.pg_sessions = self._pg_sessions

    # ---- the current dev environment ------------------------------------------------------------------------------
    def _snapshot(self) -> dict:
        """chaos/run-case.py expects the October one-label selector. dev Services now select on five labels."""
        c, data = self.c, {}
        for target in c.TARGETS:
            spec = c.obj("deployment", target)["spec"]
            selector = c.obj("service", target)["spec"]["selector"]
            containers = [row for row in spec["template"]["spec"]["containers"] if row["name"] == target]
            if len(containers) != 1 or spec.get("replicas") != 1:
                raise c.Stop("unexpected deployment shape")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", containers[0]["image"].split("@")[-1]):
                raise c.Stop("baseline image is not digest pinned")
            if selector.get("app") != target:
                raise c.Stop("unexpected service selector")
            data[target] = {"image": containers[0]["image"], "selector": selector}
        return data

    def _pg_sessions(self) -> int:
        """The dev inventory database moved to trade-db; count the same client sessions there."""
        sql = "select count(*) from pg_stat_activity where datname='inventory_dev' and backend_type='client backend'"
        result = subprocess.run(["kubectl", "--context", CONTEXT, "-n", "liveprobe-data", "exec", "trade-db-0", "--",
                                 "sh", "-c", 'psql -U "$POSTGRES_USER" -d postgres -X -A -t -c "$1"', "sh", sql],
                                text=True, capture_output=True, timeout=15)
        if result.returncode or not result.stdout.strip().isdigit():
            raise self.c.Stop("PostgreSQL session check unavailable")
        return int(result.stdout.strip())

    def _gate(self, wait_s: int = 900) -> dict:
        return super()._gate(wait_s)

    def acquire(self) -> None:
        ready = self.c.kubectl("get", "deployment", "loadgen", "--ignore-not-found", "-o",
                               "jsonpath={.status.readyReplicas}").strip()
        if ready != "1":
            raise self.c.Stop("the October request load is not running")
        super().acquire()

    def begin_case(self, case: dict, store: Path, owner: str, resources: list[dict], *, runner) -> None:
        super().begin_case(case, store, owner, resources, runner=runner)
        self.held = self.injected_at = self._hold_baseline = None
        self.rearms, self.rearm_stopped_by_change = 0, False

    def _reservation_scope(self, public_case: dict) -> tuple[list[str], list[dict]]:
        """Reserve the callers too: without this, normal detection opens its own incident on order or catalog for the
        injected fault and works on it at the same time. Nothing on a caller becomes writable for the product."""
        workloads, resources = super()._reservation_scope(public_case)
        callers = {f"{self.c.NS}/{name}" for name in CALLERS.get(public_case["target"], ())}
        return sorted({*workloads, *callers}), resources

    # ---- October fault handling -----------------------------------------------------------------------------------
    def inject(self, public_case: dict) -> dict:
        info = super().inject(public_case)
        # _inject_chaos sets the time for chaos faults. For the other faults count back from the confirmed symptom, so
        # that the faulty Pod itself, which the write created, is inside the evidence window.
        written = self.injected_at or datetime.now(timezone.utc) - timedelta(seconds=info["signal_after_s"])
        self.injected_at = written - timedelta(seconds=CLOCK_MARGIN_S)
        time.sleep(OBSERVE_S)
        return {**info, "injected_at": self.injected_at.isoformat(), "observed_s": OBSERVE_S}

    def _chaos_body(self, case: dict) -> dict:
        """Latency and pool faults already use 30 seconds. With the 7 or 9 seconds of the endpoint cases the service
        was back almost half of the time (rehearsal F4-10), because one re-arm takes several seconds."""
        body = super()._chaos_body(case)
        return {**body, "duration_seconds": 30} if body["mode"] == "endpoint_off" else body

    def _inject_chaos(self, case: dict, gate: dict) -> dict:
        target, mode = case["target"], case["injection"]["mode"]
        api, body = CHAOS_MODES[mode], self._chaos_body(case)
        code, current = self._cx(target, "GET", "/internal/chaos/v1/faults")
        if code != 200 or current.get("mode") != "off" or current.get("held_connections", 0) != 0:
            raise self.c.Stop(f"{target} already has an active fault")
        restarts = max((state.get("restartCount", 0) for _, _, state in self.c.pod_status(target)), default=0)
        started = time.monotonic()
        self.mode, self.target, self.held = mode, target, None
        self.injected_at = datetime.now(timezone.utc)
        code, receipt = self._post_fault(target, body)
        if code != 202:
            raise self.c.Stop(f"chaos POST {api} on {target} returned {code}")
        pool = None
        if api == "pool_exhaust":
            self.held = receipt.get("held_connections")
            if type(self.held) is not int or self.held < 1 or receipt.get("pool_max") != self.held:
                raise self.c.Stop(f"{target} did not hold its whole pool")
            pool = (self.held, receipt["operation_id"])
        # A re-armed pool has a new operation id and would fail the symptom check, so only the pool hold starts after it.
        if pool is None:
            self._start_hold(target, body)
        signal = self._chaos_signal(target, api, restarts, case["injection"]["parameters"].get("delay_ms", 0),
                                    pool=pool)
        if pool is not None:
            self._start_hold(target, body)
        if not signal:
            self._stop_hold()
            raise self.c.Stop(f"expected {api} symptom on {target} not observed")
        self.signal_seen = signal
        return {"mode": mode, "api": api, "node_gate": gate, "signal": signal, "held_connections": self.held,
                "signal_after_s": round(time.monotonic() - started, 1)}

    def _cx(self, target: str, method: str, path: str, body: dict | None = None, timeout: int = 20):
        if not (self.renewing and method == "POST" and path == FAULTS):
            return super()._cx(target, method, path, body, timeout)
        pod, uid = self._fault_pod      # the Pod that received the fault; a new Pod never gets one
        baseline = self._deployment_baseline(target)
        if self._current_target(baseline)["metadata"].get("generation") != baseline.get("generation"):
            raise self.c.Stop("reserved Deployment rolled out before fault injection")
        result = subprocess.run(["kubectl", "--context", CONTEXT, "-n", EVAL_NS, "exec", pod, "-c", target, "--", "sh",
                                 "-c", RENEW_SCRIPT, "liveprobe-control", uid, path, json.dumps(body), str(RENEW_TRIES)],
                                text=True, capture_output=True, timeout=30)
        answer, _, status = result.stdout.rstrip().rpartition("\n")
        if result.returncode or not re.fullmatch(r"[1-5][0-9]{2}", status):
            return -1, {"raw": (result.stdout + result.stderr)[:200]}
        try:
            decoded = json.loads(answer)
        except ValueError:
            decoded = {"raw": answer[:200]}
        return int(status), decoded

    def _known_fingerprint(self, target: str):
        fingerprint = self._wait(lambda: self._workload_fingerprint(target), 30)
        if fingerprint is None:
            raise self.c.Stop(f"the state of {target} could not be read")
        return fingerprint

    def _start_hold(self, target: str, body: dict) -> None:
        self._hold_stop = threading.Event()
        accepted = time.monotonic()         # the fault was accepted just before this call
        baseline = self._hold_baseline = self._known_fingerprint(target)
        timed = body["mode"] in TIMED_POD_FAULTS
        gapless = body["mode"] == "endpoint_off"
        renew_at = accepted + body["duration_seconds"] - RENEW_LEAD_S

        def loop():
            nonlocal renew_at
            end = time.monotonic() + HOLD_S
            while not self._hold_stop.wait(REARM_POLL_S) and time.monotonic() < end:
                try:
                    current = self._workload_fingerprint(target)
                    if current is None:
                        continue
                    if current != baseline:
                        self.rearm_stopped_by_change = True      # the product acted: never undo its change
                        return
                    # The API reports "off" while a crash or OOM is still scheduled, so also wait for its expiry.
                    if timed and (self._timed_fault_expiry is None or time.monotonic() < self._timed_fault_expiry):
                        continue
                    if gapless and time.monotonic() < renew_at:
                        continue
                    if not gapless:
                        code, state = self._cx(target, "GET", FAULTS)
                        if code != 200 or state.get("mode") != "off":
                            continue
                    if not self._hold_stop.is_set():
                        self.renewing = gapless
                        try:
                            code, _ = self._post_fault(target, body)
                        finally:
                            self.renewing = False
                        if code == 202:
                            self.rearms += 1
                            renew_at = time.monotonic() + body["duration_seconds"] - RENEW_LEAD_S
                except Exception:  # noqa: BLE001 - the container is restarting or the node is busy
                    pass
                if self._fault_write_unknown:
                    # The request was refused before the write, or its answer was lost. Either way the hold goes on:
                    # the next round sees a product change or the real fault state. The old Pod is replaced at the end
                    # of the case, so an unknown write cannot survive it.
                    self._fault_write_unknown = False
                    if timed:
                        self._timed_fault_expiry = time.monotonic() + body["duration_seconds"]

        self._hold = threading.Thread(target=loop, daemon=True)
        self._hold.start()

    # ---- the independent check before cleanup ----------------------------------------------------------------------
    def _timed_fault_cleared(self, target: str, *, wait_for_expiry: bool = False) -> bool:
        """The parent gives the outcome check 31 seconds to see 30 stable seconds, so a real recovery often fails it."""
        return super()._timed_fault_cleared(target, wait_for_expiry=True)

    def _working_selector(self) -> bool:
        """A selector that is part of the baseline and still names the service selects the same Pods."""
        selector = self.c.obj("service", self.target)["spec"].get("selector") or {}
        baseline = self.before[self.target]["selector"]
        return selector.get("app") == self.target and selector.items() <= baseline.items()

    def verify_outcome(self, public_case: dict) -> dict:
        self._stop_hold()
        if self.mode in CHAOS_MODES and self.signal_seen:
            # These faults live in the Pod and are re-armed until the workload changes. An unchanged workload can look
            # healthy between two re-arms, but the product has not recovered it.
            if self._known_fingerprint(self.target) == self._hold_baseline:
                return {"status": "unhealthy", "checks": {"fault_cleared": False}, "workload_changed": False}
        attempts, proof = 0, None
        while True:
            attempts += 1
            try:
                proof = super().verify_outcome(public_case)
                checks = proof.get("checks") or {}
                if self.mode == "selector_mismatch" and not checks.get("fault_cleared") and self._working_selector():
                    checks["fault_cleared"], proof["selector_exact"] = True, False
                    proof["status"] = "healthy" if all(checks.values()) else "unhealthy"
                if proof["status"] == "healthy" or not checks.get("fault_cleared"):
                    break
            except (self.c.Stop, ValueError, subprocess.SubprocessError):
                if attempts >= VERIFY_ATTEMPTS:
                    raise
            # The fault is gone, but a restarted service may need a moment for its first fast answer.
            if attempts >= VERIFY_ATTEMPTS:
                break
            time.sleep(VERIFY_RETRY_S)
        return {**proof, "attempts": attempts}

    # ---- cleanup ---------------------------------------------------------------------------------------------------
    def _replace_fault_pod(self) -> None:
        """A fault lives in the Pod's memory and emptyDir. A new Pod cannot carry it."""
        if self._fault_pod is not None and not self._forget_deleted_fault_pod():
            pod, _ = self._fault_pod
            self.c.kubectl("delete", "pod", pod, "--wait=true", "--timeout=90s", timeout=100)
            self._fault_pod = None
        self.c.kubectl("rollout", "status", f"deployment/{self.target}", "--timeout=150s", timeout=165)

    def _restore_fields(self) -> None:
        """Undo the product's changes first: a Pod cannot become ready with, for example, zero replicas."""
        for entry in self.reserved_baseline:
            for attempt in range(5):
                try:
                    self._patch_fields(entry, self._current_target(entry), entry["fields"])
                    break
                except self.c.Stop:
                    # The patch is bound to a resourceVersion, and the status of a failing workload changes often.
                    if attempt == 4:
                        raise
                    time.sleep(2)

    def _restore_reserved_fields(self) -> None:
        """A rollout that was broken for longer than its progress deadline (10 minutes) still carries the expired mark
        for a moment after the fields are back, and `rollout status` then fails at once. Ask again before giving up."""
        self._restore_fields()
        for entry in self.reserved_baseline:
            if entry["kind"] != "Deployment":
                continue
            for attempt in range(5):
                try:
                    self.c.kubectl("rollout", "status", f"deployment/{entry['name']}", "--timeout=150s", timeout=165)
                    break
                except self.c.Stop:
                    if attempt == 4:
                        raise
                    time.sleep(5)

    def restore_baseline(self, public_case: dict):
        self._stop_hold()
        if self.mode in CHAOS_MODES:
            try:
                self._restore_fields()
                self._replace_fault_pod()
            except Exception as exc:  # noqa: BLE001 - the scheduler quarantines an unverified baseline
                return False, {"case": public_case["id"], "ok": False, "error_type": type(exc).__name__,
                               "error": str(exc)[:200]}
            self._fault_write_unknown, self._fault_operation_id = False, None
            self._timed_fault_expiry = time.monotonic()
        ok, info = super().restore_baseline(public_case)
        info["held_connections"] = self.held
        info["injected_at"] = self.injected_at.isoformat() if self.injected_at else None
        if ok:
            info["alerts_quiet"] = self._wait_quiet()
        return ok, info

    def _firing(self) -> list[str]:
        names = {name for pair in CALLERS.items() for name in (pair[0], *pair[1])}
        raw = self.c.kubectl("get", "--raw", PROMETHEUS + "ALERTS%7Bnamespace%3D%22dev%22%7D")
        rows = json.loads(raw)["data"]["result"]
        return sorted({row["metric"]["alertname"] for row in rows
                       if any(str(row["metric"].get(key, "")).split("-")[0] in names
                              for key in ("app", "pod", "container", "endpoint", "service"))})

    def _wait_quiet(self) -> dict:
        """Keep the reservation until the fault's alerts have cleared. A late alert would otherwise open a normal
        incident on the next case's target."""
        started, quiet_from, firing = time.monotonic(), None, []
        while time.monotonic() - started < QUIET_TIMEOUT_S:
            try:
                firing = self._firing()
            except Exception:  # noqa: BLE001
                firing = ["alert query failed"]
            now = time.monotonic()
            quiet_from = None if firing else (quiet_from if quiet_from is not None else now)
            if quiet_from is not None and now - quiet_from >= QUIET_S:
                return {"quiet": True, "waited_s": round(now - started)}
            time.sleep(5)
        return {"quiet": False, "waited_s": QUIET_TIMEOUT_S, "firing": firing}


class RetestRunner(CodexInClusterRunner):
    runner_id = "codex-in-cluster/1 + retest-outcomes/1 + evidence-from-injection/1 + operator-answers/1"

    def __init__(self, worker: RetestFaultWorker, timeout_s: int = RUN_S):
        super().__init__(timeout_s)
        self.worker = worker

    def reserve(self, workloads: list[str], resources: list[dict]) -> str:
        """A reservation is refused while a normal incident is open on one of the workloads. Wait for it to end."""
        end = time.monotonic() + RESERVE_WAIT_S
        while True:
            try:
                return super().reserve(workloads, resources)
            except RuntimeError:
                if time.monotonic() >= end:
                    raise
                time.sleep(30)

    def _exec(self, *argv, timeout=None):
        if argv[0] != "run":
            return super()._exec(*argv, timeout=timeout)
        return subprocess.run(["kubectl", "--context", CONTEXT, "-n", SYS_NS, "exec", "deploy/liveprobe-api", "-c", "api",
                               "--", "python", "-c", EVALRUN, self.worker.injected_at.isoformat(),
                               json.dumps(ANSWERS, ensure_ascii=False), str(MAX_QUESTIONS), *argv],
                              text=True, capture_output=True, timeout=timeout or self.timeout_s)

    def run(self, arm, public_case: dict) -> RunResult:
        result = super().run(arm, public_case)
        output = result.output or {}
        failed = (output.get("telemetry") or {}).get("failed_calls") or []
        if any(QUOTA.search(str(call.get("error"))) for call in failed):
            # A usage limit is not a product result. Stop so the pair is repeated after the limit resets.
            return RunResult(False, result.cost_usd, output, "model usage limit reached")
        if (result.error == "evaluation driver timed out" and output.get("settled") is True
                and result.cost_usd is not None and output.get("memory_search_count") == 0):
            # The product used up its time without recovering. That is a result (not recovered), not a harness error.
            return RunResult(True, result.cost_usd, {**output, "reached_time_limit": True})
        return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation.harness.october_retest", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--store", type=Path)
    parser.add_argument("--case", action="append", choices=CASES)
    parser.add_argument("--max-pairs", type=int)
    parser.add_argument("--traffic", choices=("apply", "delete"))
    args = parser.parse_args(argv)
    if (args.store is None) == (args.traffic is None):
        parser.error("choose exactly one of --store or --traffic")
    if args.traffic:
        traffic(args.traffic)
        return 0
    authorization = {"approved_by": "owner 2026-12-16",
                     "protocol_sha256": hashlib.sha256((REPO / PROTOCOL_FILE).read_bytes()).hexdigest(),
                     # A resume after either file changed is refused, because the manifest no longer matches.
                     "retest_rules_sha256": hashlib.sha256((REPO / RULES_FILE).read_bytes()).hexdigest(),
                     "retest_module_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    worker = RetestFaultWorker()
    try:
        outcome = run_campaign(args.store, Catalog(CASES_DIR), RetestRunner(worker), worker,
                               cost_ceiling_usd=100000, dry_run=False, case_ids=list(args.case or CASES),
                               max_pairs=args.max_pairs, authorization=authorization, arm_ids=[ARM])
    except (NotAuthorized, RuntimeError, ValueError) as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 3
    print(json.dumps({"stopped": outcome.stopped, "reason": outcome.reason, **outcome.tally}, sort_keys=True))
    return 1 if outcome.stopped else 0


if __name__ == "__main__":
    raise SystemExit(main())
