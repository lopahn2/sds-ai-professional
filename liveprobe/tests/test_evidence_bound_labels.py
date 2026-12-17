"""Evidence items sent to the models keep selector-relevant labels and mark cut keys (2026-11-30, incident #1807)."""
import json

from app import reinvestigation as RI


def pod_status():
    # The live #1807 shape: one Running order Pod whose labels satisfy the Service selector, plus long runtime fields.
    return [{"uid": "9f1bb0aa-0f63-450d-b9a8-a89fbfb13587", "name": "order-64dcfcc558-wmd7w", "node": "lima-rancher-desktop",
             "phase": "Running",
             "labels": {"app": "order", "pod-template-hash": "64dcfcc558", "liveprobe.io/managed": "true",
                        "liveprobe.io/lifecycle": "current", "liveprobe.io/environment": "dev",
                        "app.kubernetes.io/part-of": "samsung-trade"},
             "replicaset": "order-64dcfcc558", "terminating": False,
             "containers": [{"name": "order", "spec_image": "liveprobe/order@sha256:" + "1" * 64,
                             "image": "liveprobe/order@sha256:" + "1" * 64,
                             "image_id": "docker-pullable://liveprobe/order@sha256:" + "1" * 64,
                             "image_provenance": "digest_matches_spec", "ready": True, "restart_count": 0}],
             "resources": {"order": {"limits": {"cpu": "500m", "memory": "512Mi"}, "requests": {"cpu": "50m", "memory": "256Mi"}}}}]


def test_selector_labels_survive_the_item_budget():
    text = RI.evidence_text(pod_status())
    labels = json.loads(text)[0]["labels"]
    assert labels["liveprobe.io/lifecycle"] == "current" and labels["liveprobe.io/managed"] == "true"
    assert labels["app"] == "order" and RI.OMITTED_KEYS not in labels


def test_cut_keys_are_counted_not_silently_dropped():
    wide = {"name": "x", **{f"field_{i:02d}": "v" * 60 for i in range(40)}}
    bounded = json.loads(RI.evidence_text(wide))
    kept = [key for key in bounded if key.startswith("field_")]
    assert len(kept) < 40 and bounded[RI.OMITTED_KEYS] == 40 - len(kept)
    huge_labels = {"labels": {f"k{i:03d}": "v" * 20 for i in range(60)}}
    labels = json.loads(RI.evidence_text(huge_labels))["labels"]
    assert labels[RI.OMITTED_KEYS] == 60 - (len(labels) - 1)


def test_small_items_are_unchanged():
    small = {"name": "order", "labels": {"app": "order"}, "phase": "Running"}
    assert json.loads(RI.evidence_text(small)) == small


def test_labels_survive_in_a_pod_list_and_are_never_cut_mid_value():
    pods = pod_status()
    pods[0]["labels"].update({"helm.sh/chart": "order-1.2.3", "app.kubernetes.io/managed-by": "Helm",
                              "app.kubernetes.io/instance": "order", "app.kubernetes.io/version": "2026.11.30"})
    pods = pods * 3  # a list that cannot fit, as in a multi-replica Deployment
    first = json.loads(RI.evidence_text(pods))[0]["labels"]
    assert first == pods[0]["labels"]
    selector = {f"example.io/key-{i:02d}": "v" * 63 for i in range(6)}
    bounded = json.loads(RI.evidence_text({"selector": selector}))["selector"]
    marker = [k for k in bounded if k.startswith(RI.OMITTED_KEYS)]
    kept = {k: v for k, v in bounded.items() if k not in marker}
    assert all(selector[k] == v for k, v in kept.items())  # whole pairs only, no "…" values
    assert bounded[marker[0]] == len(selector) - len(kept) > 0


def test_short_values_are_kept_and_the_marker_never_collides():
    pod = pod_status()[0]
    pod["labels"]["empty"] = ""
    assert json.loads(RI.evidence_text([pod]))[0]["labels"]["empty"] == ""
    exact = {"name": "x" * 780, "z": 0}
    assert json.loads(RI.evidence_text(exact)) == exact
    wide = {RI.OMITTED_KEYS: 999, **{f"field_{i:02d}": "v" * 60 for i in range(40)}}
    bounded = json.loads(RI.evidence_text(wide))
    marker = RI.OMITTED_KEYS + "_"
    if RI.OMITTED_KEYS in bounded:
        assert bounded[RI.OMITTED_KEYS] == 999
    kept = [k for k in bounded if k.startswith("field_")]
    assert bounded[marker] == (40 - len(kept)) + (0 if RI.OMITTED_KEYS in bounded else 1)


def test_later_pods_keep_their_place_and_label_maps_stay_bounded():
    import time
    pods = []
    for i in range(3):
        pod = pod_status()[0]
        pod["name"] = f"order-{i}"
        pod["labels"] = {**pod["labels"], "helm.sh/chart": "order-1.2.3", "app.kubernetes.io/instance": f"order-{i}"}
        pods.append(pod)
    bounded = json.loads(RI.evidence_text(pods))
    assert [p["name"] for p in bounded] == ["order-0", "order-1", "order-2"]
    assert all(p["labels"] == pods[i]["labels"] for i, p in enumerate(bounded))
    started = time.monotonic()
    huge = {f"keep-{i}": "v" * 60 for i in range(5)} | {f"z{i:05d}": "x" for i in range(10_000)}
    labels = json.loads(RI.evidence_text({"labels": huge}))["labels"]
    assert time.monotonic() - started < 2
    assert len(json.dumps(labels, ensure_ascii=False)) <= RI.LABEL_MAP_CHARS
    marker = [k for k in labels if k.startswith(RI.OMITTED_KEYS)][0]
    assert all(huge[k] == v for k, v in labels.items() if k != marker)
    assert labels[marker] == len(huge) - (len(labels) - 1)
    many = [{"name": f"p{i}", "labels": {f"k{j}": "v" * 30 for j in range(10)}} for i in range(30)]
    text = RI.evidence_text(many)
    assert len(text) <= RI.EVIDENCE_ITEM_CHARS + RI.LABEL_ITEM_CHARS + 64  # the item's overrun stays bounded
