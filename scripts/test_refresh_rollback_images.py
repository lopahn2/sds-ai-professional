"""closing-88: which images may join the rollback allowlist."""
import runpy
from pathlib import Path

import pytest

refreshed = runpy.run_path(str(Path(__file__).with_name("refresh-rollback-images.py")))["refreshed"]
OLD, NEW = ("liveprobe/order@sha256:" + c * 64 for c in "ab")


def deployment(image, ready=1, observed=2):
    return {"metadata": {"generation": 2}, "spec": {"replicas": 1, "template": {"spec": {"containers": [{"image": image}]}}},
            "status": {"observedGeneration": observed, "replicas": 1, "updatedReplicas": 1, "readyReplicas": ready,
                       "availableReplicas": ready}}


def test_healthy_current_image_is_added_once():
    assert refreshed({"dev/order": [OLD]}, {"dev/order": deployment(NEW)})[0] == {"dev/order": [OLD, NEW]}
    assert refreshed({"dev/order": [OLD, NEW]}, {"dev/order": deployment(NEW)})[0] == {"dev/order": [OLD, NEW]}


@pytest.mark.parametrize("current", [
    deployment(NEW, ready=0), deployment(NEW, observed=1), deployment("liveprobe/order:latest"),
    deployment(NEW.replace("liveprobe/order", "elsewhere/order"))])
def test_unhealthy_unpinned_or_foreign_images_stay_out(current):
    assert refreshed({"dev/order": [OLD]}, {"dev/order": current})[0] == {"dev/order": [OLD]}


def test_new_targets_are_never_added():
    assert refreshed({"dev/order": [OLD]}, {"dev/payment": deployment(NEW)})[0] == {"dev/order": [OLD]}


def test_every_reference_to_the_old_policy_moves():
    repointed = runpy.run_path(str(Path(__file__).with_name("refresh-rollback-images.py")))["repointed"]
    env = [{"name": "A", "valueFrom": {"configMapKeyRef": {"name": "other", "key": "a"}}},
           {"name": "B", "valueFrom": {"configMapKeyRef": {"name": "old", "key": "b"}}}, {"name": "C", "value": "x"}]
    assert repointed(env, "old", "new") == [
        {"op": "test", "path": "/spec/template/spec/containers/0/env/1/valueFrom/configMapKeyRef/name", "value": "old"},
        {"op": "replace", "path": "/spec/template/spec/containers/0/env/1/valueFrom/configMapKeyRef/name", "value": "new"}]
