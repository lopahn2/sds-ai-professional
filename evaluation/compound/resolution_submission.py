"""Build the product resolution command from the harness replay artifacts."""

from datetime import datetime, timezone

from liveprobe.app.commands import json_patch, merge, pointer
from liveprobe.app.eval_contract import CHECK_GROUPS, digest, normalize_receipts


def reserve_fixture_config_values(resources, _fixture_objects, _namespace):
    """Keep the harness reservation call compatible with older runners."""
    return resources


def _child(value, suffix):
    for part in suffix.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            value = value[int(key)] if key.isdecimal() and int(key) < len(value) else None
        else:
            value = value.get(key) if isinstance(value, dict) else None
    return value


def _merge_value(patch, path):
    value = patch
    parts = path.split("/")[1:]
    for index, part in enumerate(parts):
        if not isinstance(value, dict):
            # Null deletes an entire map, and lists are replaced atomically.
            return _child(value, "/" + "/".join(parts[index:]))
        key = part.replace("~1", "/").replace("~0", "~")
        if key not in value:
            raise ValueError("confirmed path is missing from the merge patch")
        value = value[key]
    return merge({}, value) if isinstance(value, dict) else value


def _json_patch_value(patch, path):
    # The last write to this path or an ancestor establishes its value. A parent
    # replacement omitting a previously present member also removes that member.
    for index in range(len(patch) - 1, -1, -1):
        entry = patch[index]
        target = entry["path"]
        if entry["op"] == "test" or not (path == target or path.startswith(target + "/")):
            continue
        value = None if entry["op"] == "remove" else _child(entry["value"], path[len(target):])
        children = [{**child, "path": "/value" + child["path"][len(path):]}
                    for child in patch[index + 1:] if child["op"] != "test" and child["path"].startswith(path + "/")]
        return json_patch({"value": value}, children)["value"] if children else value
    raise ValueError("confirmed path is missing from the JSON patch")


def _kubernetes_fields(row):
    paths = row.get("fields")
    if isinstance(paths, dict):
        # Command receipts already carry the verified values and null deletions.
        return paths
    op = row["operation"]
    if op["op"] == "scale":
        path, value = "/spec/replicas", op["replicas"]
    elif op["op"] == "restart":
        annotation = op.get("annotation", "liveprobe.io/restarted-at")
        path, value = f"/spec/template/metadata/annotations/{pointer(annotation)}", op["restart_token"]
    elif op["op"] == "patch":
        patch = op["patch"]
        if isinstance(patch, dict):
            if paths is None:
                raise ValueError("merge patch receipt requires product-confirmed paths")
            return {path: _merge_value(patch, path) for path in paths}
        if paths is None:
            paths = dict.fromkeys(entry["path"] for entry in patch if entry["op"] != "test")
        return {path: _json_patch_value(patch, path) for path in paths}
    else:
        raise ValueError("contributing Kubernetes operation has no resolution receipt format")
    if paths is not None and any(changed != path and not changed.startswith(path + "/") for changed in paths):
        raise ValueError("confirmed path does not match the typed write")
    return {path: value} if paths is None or paths else {}


def submission_receipts(rows):
    receipts = []
    for row in rows:
        resource = {key: row["resource"][key] for key in ("kind", "namespace", "name", "uid")}
        if row["kind"] == "kubernetes":
            action, fields = "kubernetes", _kubernetes_fields(row)
            if not fields:
                continue
        elif row["kind"] == "hba":
            action, fields = "hba_rule", row["rule"]
        elif row["kind"] == "code":
            patch = {"patch_diff": row["diff"]} if "diff" in row else {"patch_sha256": row["patch_sha256"]}
            action, fields = "code_fix", {"image_digest": row["image_digest"], **patch}
        else:
            raise ValueError("unknown contributing receipt kind")
        receipts.append({"type": action, "resource": resource, "fields": fields})
    return normalize_receipts(receipts)


def resolution_submission(run_id, incident_id, rows, grade):
    receipts = submission_receipts(rows)
    identifiers = {"run_id": run_id, "incident_id": incident_id, "receipt_hash": digest(receipts)}

    def iso(timestamp):
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()

    windows = []
    for window in grade["windows"]:
        checked = window["check_observed_at"]
        observations = {
            group: [{"id": name, "passed": window[group][name], "observed_at": iso(stamp)}
                    for name, stamp in checked[group].items()]
            for group in CHECK_GROUPS
        }
        windows.append({**identifiers, "offset_minutes": window["seconds"] // 60,
                        "started_at": iso(window["started_at"]), "observed_at": iso(window["observed_at"]),
                        "observations": observations})
    return {**identifiers, "receipts": receipts, "recorded_by": "evaluation-harness",
            "remediation_completed_at": iso(grade["completed_at"]), "required_checks": grade["required_checks"],
            "grader_windows": windows}
