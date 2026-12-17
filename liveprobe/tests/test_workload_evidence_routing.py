"""Offline workload identity, routing and prompt regressions for log incidents."""
from copy import deepcopy

import pytest

from app import evidence, router
from app.agent_groups import EvidenceStore, GroupController, run_group
from app.config import AppConfig, Settings
from conftest import FakeKube, mk_dep, mk_rs
from test_agent_groups import Fake, good, verifier

NS = "dev"
POD = "worker-0"
POD_UID = "worker-pod-uid"
OWNER_UID = "worker-owner-uid"
LOG = "ValueError: invoice unavailable"


def ref(kind, name, uid):
    return {"kind": kind, "name": name, "uid": uid, "controller": True}


def owner(kind, name, uid, parent=None):
    return {"apiVersion": "batch/v1" if kind in ("Job", "CronJob") else "apps/v1",
            "kind": kind,
            "metadata": {"namespace": NS, "name": name, "uid": uid,
                         "ownerReferences": [parent] if parent else []},
            "spec": {"selector": {"matchLabels": {"app": "misleading"}},
                     "template": {"metadata": {"labels": {"app": "misleading"}},
                                  "spec": {"containers": [{"name": "main", "image": "example:v1"}]}}},
            "status": {"replicas": 1, "readyReplicas": 0, "active": 1,
                       "desiredNumberScheduled": 1, "numberReady": 0,
                       "lastScheduleTime": "2026-12-03T10:00:00Z"}}


class WorkloadKube(FakeKube):
    def __init__(self, kind, *, cron_parent=False):
        super().__init__()
        self.calls = []
        self.fail_kind = None
        self.objects = {}
        target = POD if kind == "Pod" else "worker"
        parent = None
        if kind == "Deployment":
            parent = ref("ReplicaSet", "worker-rs", "rs-uid")
            rs = mk_rs("worker-rs", "worker", 1, "example:v1")
            rs["metadata"].update(namespace=NS, uid="rs-uid", ownerReferences=[ref("Deployment", "worker", OWNER_UID)])
            self.replicasets = [rs]
        elif kind != "Pod":
            parent = ref(kind, target, OWNER_UID)
            cron = ref("CronJob", "nightly", "cron-uid") if cron_parent else None
            self.objects[(kind, target)] = owner(kind, target, OWNER_UID, cron)
            if cron:
                self.objects[("CronJob", "nightly")] = owner("CronJob", "nightly", "cron-uid")
        pod = {"metadata": {"namespace": NS, "name": POD, "uid": POD_UID,
                            "labels": {"app": target}, "ownerReferences": [parent] if parent else []},
               "spec": {"nodeName": "node-1", "containers": [{"name": "main", "image": "example:v1",
                         "env": [{"name": "PASSWORD", "value": "should-not-leak"}]}]},
               "status": {"phase": "Running", "containerStatuses": [{"name": "main", "ready": False,
                           "restartCount": 0, "state": {"running": {}}}]}}
        self.pods = [pod]
        if kind != "Deployment":
            decoy = deepcopy(pod)
            decoy["metadata"].update(name="unrelated-pod", uid="unrelated-uid",
                                     ownerReferences=[ref("Job", "unrelated", "unrelated-owner-uid")])
            self.pods.append(decoy)
        deployment = mk_dep(target, 1, "example:v1")
        deployment["metadata"].update(namespace=NS, uid=OWNER_UID if kind == "Deployment" else "decoy-uid")
        # A plausible same-name Deployment must never override a non-Deployment identity.
        self.deployments[target] = deployment

    def get_deployment(self, ns, name, **kwargs):
        self.calls.append(("Deployment", name))
        return super().get_deployment(ns, name)

    def get_replicaset(self, ns, name, **kwargs):
        self.calls.append(("ReplicaSet", name))
        return super().get_replicaset(ns, name)

    def read_owner(self, kind, ns, name):
        self.calls.append((kind, name))
        if self.fail_kind == kind:
            raise RuntimeError("apiserver unavailable")
        return deepcopy(self.objects.get((kind, name)))

    def get_statefulset(self, ns, name, **kwargs):
        return self.read_owner("StatefulSet", ns, name)

    def get_daemonset(self, ns, name, **kwargs):
        return self.read_owner("DaemonSet", ns, name)

    def get_job(self, ns, name, **kwargs):
        return self.read_owner("Job", ns, name)

    def get_cronjob(self, ns, name, **kwargs):
        return self.read_owner("CronJob", ns, name)


def isolated_collection(monkeypatch, kube, workload, **options):
    def empty(*args, **kwargs):
        return evidence.Bundle(NS, workload)

    def logs(*args, **kwargs):
        bundle = empty()
        bundle.logs = [LOG]
        return bundle

    for name in ("_collect_prom", "_collect_code_refs", "_collect_depth"):
        monkeypatch.setattr(evidence, name, empty)
    monkeypatch.setattr(evidence, "_collect_loki", logs)
    observation = {"signal": {"detail": {"evidence": {"source": "related_logs", "row": {
        "namespace": NS, "pod": POD, "pod_uid": POD_UID, "line": LOG}}}}}
    return evidence.collect(kube, AppConfig(), Settings(_env_file=None), NS, workload,
                            detection_observations=[observation], **options)


def assert_owner(bundle, kind, name, uid):
    item = next(part for part in bundle.items if part.source == kind.lower())
    assert item.error is None
    assert (item.payload["kind"], item.payload["name"], item.payload["uid"]) == (kind, name, uid)
    assert item.payload["status"]
    assert item.payload in evidence.compact_summary(bundle)["E32_workload_owners"]


@pytest.mark.parametrize("kind,cron_parent", [
    ("Pod", False), ("StatefulSet", False), ("Job", False),
    ("DaemonSet", False), ("Job", True), ("Deployment", False),
])
@pytest.mark.parametrize("explicit", [False, True], ids=["inferred", "explicit"])
def test_collect_route_and_dispatch_uses_real_workload_identity(monkeypatch, kind, cron_parent, explicit):
    kube = WorkloadKube(kind, cron_parent=cron_parent)
    workload = POD if kind == "Pod" else "worker"
    options = {"target_kind": kind, "target_pod_name": POD, "target_pod_uid": POD_UID} if explicit else {}
    bundle = isolated_collection(monkeypatch, kube, workload, **options)
    summary = evidence.compact_summary(bundle)

    assert bundle.workload_kind == kind
    assert [row["uid"] for row in summary["E2_pods"]] == [POD_UID]
    assert summary["E13_related_logs"][0]["line"] == LOG
    if kind == "Pod":
        assert summary["E2_pods"][0]["spec"]
        assert "should-not-leak" not in str(summary["E2_pods"][0]["spec"])
    elif kind == "Deployment":
        assert bundle.deployment["name"] == "worker"
        assert ("Deployment", "worker") in kube.calls
        assert_owner(bundle, "ReplicaSet", "worker-rs", "rs-uid")
    else:
        assert_owner(bundle, kind, "worker", OWNER_UID)
        assert not any(kind_read == "Deployment" for kind_read, _ in kube.calls)
    if cron_parent:
        assert_owner(bundle, "CronJob", "nightly", "cron-uid")

    classifier_prompts = []
    def classifier(prompt):
        classifier_prompts.append(prompt)
        return {"level": "NORMAL", "rationale": "application error", "confidence": 0.9}

    decision = router.decide(bundle, 15, classifier, signal_reasons=["ApplicationException"])
    assert decision.decided_by != "router_failure"
    assert not (decision.policy or {}).get("handoff_only")
    assert classifier_prompts and "E2_pods" in classifier_prompts[0]

    message = good(evidence=[{"ref": "E2_pods", "quote": f'"uid": "{POD_UID}"', "supports": "application error"}],
                   root_cause_candidates=[{"cause": "application error", "confidence": 0.9,
                                           "evidence_refs": ["E2_pods"]}])
    cfg = AppConfig()
    for level in ("NORMAL", "COMPLEX"):
        fake = Fake({"k8s_analyst": message, "log_summarizer": message, "coordinator": message,
                     "k8s_log_analyst": message, "cause_reasoner": message, "recovery_planner": message,
                     "group_verifier": {**verifier(), "evidence": message["evidence"]}})
        ctl = GroupController(level, cfg, fake)
        run_group(level, ctl, EvidenceStore(summary), {"namespace": NS, "workload": workload}, decision.features)
        assert fake.prompts and any("E13_related_logs\n" in prompt and LOG in prompt for prompt in fake.prompts)
        if kind != "Pod":
            expected_kind = "ReplicaSet" if kind == "Deployment" else kind
            assert any("E32_workload_owners\n" in prompt and f'"kind": "{expected_kind}"' in prompt
                       for prompt in fake.prompts)



@pytest.mark.parametrize("failure", ["controller_missing", "controller_read_error", "pod_missing", "pod_replaced"])
def test_required_identity_failure_hands_off_before_any_classifier(monkeypatch, failure):
    kube = WorkloadKube("StatefulSet")
    if failure == "controller_missing":
        kube.objects.clear()
    elif failure == "controller_read_error":
        kube.fail_kind = "StatefulSet"
    else:
        sibling = deepcopy(kube.pods[0])
        sibling["metadata"].update(name="worker-1", uid="sibling-uid")
        kube.pods.append(sibling)
        if failure == "pod_missing":
            kube.pods.pop(0)
        else:
            kube.pods[0]["metadata"]["uid"] = "replacement-uid"
    bundle = isolated_collection(monkeypatch, kube, "worker", target_kind="StatefulSet",
                                 target_pod_name=POD, target_pod_uid=POD_UID)
    calls = []
    decision = router.decide(bundle, 15, lambda prompt: calls.append(prompt), signal_reasons=["ApplicationException"])
    assert decision.decided_by == "router_failure"
    assert decision.policy["handoff_only"] is True
    assert not calls
    assert not any(kind == "Deployment" for kind, _ in kube.calls)


@pytest.mark.parametrize("kind", ["Pod", "StatefulSet", "Job", "DaemonSet"])
def test_engine_does_not_recollect_complete_non_deployment(monkeypatch, kind):
    from app import engine as engine_module

    kube = WorkloadKube(kind)
    workload = POD if kind == "Pod" else "worker"
    bundle = isolated_collection(monkeypatch, kube, workload, target_kind=kind,
                                 target_pod_name=POD, target_pod_uid=POD_UID)
    calls = []
    def collect(*args, **kwargs):
        calls.append((args, kwargs))
        return bundle

    monkeypatch.setattr(engine_module, "collect", collect)
    runner = engine_module.Engine(AppConfig(recovery={"evidence_recollect": True}),
                                  Settings(_env_file=None), kube, None, None)
    assert runner._collect_or_reuse(NS, workload, None) is bundle
    assert len(calls) == 1
    assert runner._collection_attempts == [bundle]


@pytest.mark.parametrize("kind", ["StatefulSet", "Job", "DaemonSet"])
def test_engine_recollects_missing_required_controller(monkeypatch, kind):
    from app import engine as engine_module

    kube = WorkloadKube(kind)
    kube.objects.clear()
    bundle = isolated_collection(monkeypatch, kube, "worker", target_kind=kind,
                                 target_pod_name=POD, target_pod_uid=POD_UID)
    assert any(part.source == kind.lower() and part.error for part in bundle.items)
    attempts = []
    def collect(*args, **kwargs):
        attempt = deepcopy(bundle)
        attempts.append(attempt)
        return attempt

    monkeypatch.setattr(engine_module, "collect", collect)
    runner = engine_module.Engine(AppConfig(recovery={"evidence_recollect": True}),
                                  Settings(_env_file=None), kube, None, None)
    assert runner._collect_or_reuse(NS, "worker", None) is attempts[-1]
    assert len(attempts) == 2
    assert runner._collection_attempts == attempts


@pytest.mark.parametrize("owner_kind", ["StatefulSet", "Job", "DaemonSet", "Deployment"])
def test_explicit_pod_target_retains_live_owner_chain(monkeypatch, owner_kind):
    kube = WorkloadKube(owner_kind)
    kube.deployments[POD] = mk_dep(POD, 1, "same-name-decoy:v1")
    bundle = isolated_collection(monkeypatch, kube, POD, target_kind="Pod",
                                 target_pod_name=POD, target_pod_uid=POD_UID)
    assert bundle.workload_kind == owner_kind
    assert bundle.target_pod_name == POD and bundle.target_pod_uid == POD_UID
    assert [pod["uid"] for pod in bundle.pods] == [POD_UID]
    expected_kind = "ReplicaSet" if owner_kind == "Deployment" else owner_kind
    expected_name = "worker-rs" if owner_kind == "Deployment" else "worker"
    expected_uid = "rs-uid" if owner_kind == "Deployment" else OWNER_UID
    assert_owner(bundle, expected_kind, expected_name, expected_uid)
    assert ("Deployment", POD) not in kube.calls
    assert router.decide(bundle, 15, signal_reasons=["ApplicationException"]).decided_by != "router_failure"


@pytest.mark.parametrize("kind, pod_target", [("Pod", False), ("StatefulSet", False), ("Job", False),
                                                ("DaemonSet", False), ("Deployment", True)])
def test_relation_discovery_uses_target_without_deployment_probe(monkeypatch, kind, pod_target):
    from app import evidence_logs

    def no_http(*args, **kwargs):
        raise AssertionError("unexpected network access")

    monkeypatch.setattr(evidence.httpx, "get", no_http)
    for name in ("related_logs", "retained_events", "previous_logs", "infrastructure_logs", "alert_history",
                 "hubble_flows", "database_activity"):
        monkeypatch.setattr(evidence_logs, name, lambda *args, **kwargs: ({"rows": []}, None))
    kube = WorkloadKube(kind)
    monkeypatch.setattr(kube, "list_scheduled", lambda *args, **kwargs: [], raising=False)
    workload = POD if kind == "Pod" or pod_target else "worker"
    target_kind = "Pod" if pod_target else kind
    bundle = isolated_collection(monkeypatch, kube, workload, target_kind=target_kind,
                                 target_pod_name=POD, target_pod_uid=POD_UID,
                                 flow_snapshot=lambda: ([], True))
    relations = next(item for item in bundle.items if item.source == "workload_relations")
    assert not relations.error
    assert relations.payload["rows"][0]["pods"] == [POD]
    if pod_target:
        assert ("Deployment", "worker") in kube.calls
        assert ("Deployment", POD) not in kube.calls
    else:
        assert not any(kind_read == "Deployment" for kind_read, _ in kube.calls)
