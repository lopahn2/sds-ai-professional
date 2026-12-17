#!/usr/bin/env python3
"""closing-88: 지금 정상으로 떠 있는 이미지를 되돌리기 승인 목록에 더한다.

되돌리기 제어기는 ROLLBACK_APPROVED_IMAGES에 적힌 다이제스트로만 되돌린다. 서비스 이미지를 새로 배포한 뒤 목록을 갱신하지
않으면 모든 되돌리기가 거부된다. 이 도구는 목록에 이미 있는 대상만 다루고, 준비된 복제본이 모두 정상이며 다이제스트로 고정되고
저장소 이름이 기존 승인 이미지와 같은 이미지만 더한다. 기본은 출력만 하고, --apply를 주면 적용한다. 정책 ConfigMap은 수정할 수
없으므로 새로 만들어 제어기가 새 것을 보게 한다. 옛 ConfigMap은 남으며, 제어기를 되돌리면(rollout undo) 다시 쓰인다.
"""
import argparse
import json
import re
import subprocess
import tempfile
import time

PINNED = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9._/-]*)@sha256:[0-9a-f]{64}")
CONTROLLER = ("-n", "liveprobe-system")


def repointed(env, old, new):
    """JSON patch that moves every reference of the controller from the old policy ConfigMap to the new one."""
    patch = []
    for index, entry in enumerate(env):
        if ((entry.get("valueFrom") or {}).get("configMapKeyRef") or {}).get("name") == old:
            path = f"/spec/template/spec/containers/0/env/{index}/valueFrom/configMapKeyRef/name"
            patch += [{"op": "test", "path": path, "value": old}, {"op": "replace", "path": path, "value": new}]
    return patch


def kubectl(*args):
    return subprocess.run(["kubectl", *args], check=True, capture_output=True, text=True).stdout


def healthy(deployment):
    spec, status = deployment["spec"], deployment.get("status") or {}
    wanted = spec.get("replicas", 1)
    return (wanted > 0 and status.get("observedGeneration", 0) >= deployment["metadata"]["generation"]
            and all(status.get(key) == wanted for key in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")))


def refreshed(approved, deployments):
    """Return (new list, notes). Only known targets, only healthy Deployments, only the same repository."""
    result, notes = {}, []
    for key, images in approved.items():
        result[key] = list(images)
        deployment = deployments.get(key)
        if deployment is None:
            notes.append(f"{key}: 배포 없음, 그대로 둠")
            continue
        image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
        match = PINNED.fullmatch(image)
        if image in images:
            notes.append(f"{key}: 이미 승인됨")
        elif not match or match.group(1) not in {i.split("@")[0] for i in images}:
            notes.append(f"{key}: 다이제스트로 고정되지 않았거나 저장소가 달라 더하지 않음")
        elif not healthy(deployment):
            notes.append(f"{key}: 지금 정상이 아니어서 더하지 않음")
        else:
            result[key].append(image)
            notes.append(f"{key}: {image[-12:]} 추가")
    return result, notes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    controller = json.loads(kubectl(*CONTROLLER, "get", "deploy", "rollback-controller", "-o", "json"))
    env = controller["spec"]["template"]["spec"]["containers"][0]["env"]
    ref = next(e["valueFrom"]["configMapKeyRef"] for e in env if e["name"] == "ROLLBACK_APPROVED_IMAGES")
    policy = json.loads(kubectl(*CONTROLLER, "get", "cm", ref["name"], "-o", "json"))
    approved = json.loads(policy["data"][ref["key"]])
    deployments = {}
    for namespace in sorted({key.split("/")[0] for key in approved}):
        for item in json.loads(kubectl("-n", namespace, "get", "deploy", "-o", "json"))["items"]:
            deployments[f"{namespace}/{item['metadata']['name']}"] = item
    result, notes = refreshed(approved, deployments)
    print("\n".join(notes))
    if args.apply and result != approved:
        name = "rollback-approved-images-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        created = {"apiVersion": "v1", "kind": "ConfigMap", "immutable": True, "metadata": {
            "name": name, "namespace": "liveprobe-system", "labels": policy["metadata"].get("labels") or {}},
            "data": {**policy["data"], ref["key"]: json.dumps(result, separators=(",", ":"), sort_keys=True)}}
        with tempfile.NamedTemporaryFile("w", suffix=".json") as manifest:
            json.dump(created, manifest)
            manifest.flush()
            kubectl("create", "-f", manifest.name)
        kubectl(*CONTROLLER, "patch", "deploy", "rollback-controller", "--type=json", "-p",
                json.dumps(repointed(env, ref["name"], name)))
        print(f"정책 ConfigMap: {ref['name']} -> {name}")
        print(kubectl(*CONTROLLER, "rollout", "status", "deploy/rollback-controller", "--timeout=120s").strip())


if __name__ == "__main__":
    main()
