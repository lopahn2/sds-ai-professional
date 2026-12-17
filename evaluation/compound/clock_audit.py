"""Record an operator's clock decision against the exact bytes of a finished run."""
import argparse
import json
import math
import os
import re
import time
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from .artifacts import publish_json


def _key(root, target):
    relative = target.resolve(strict=True).relative_to(root.resolve(strict=True)).as_posix()
    # Closing-54: B2 receipts of every column (C2 and C3 opt in to the same audit as C1). C4 (2026-12-15): every
    # receipt of the C4 driver's pilot and ten slots (evaluation.compound.c4). WF (2026-12-16): every receipt of the
    # workflow-selection driver's four forced-level slots (evaluation.compound.wfsel).
    if not re.fullmatch(r"copy-test-C1/attempt-[1-9][0-9]*/C1d-[0-9]{3}/results\.json|"
                        r"B2-C[123]d-[12]-attempt-[1-9][0-9]*/liveprobe\.json|"
                        r"C4-(?:pilot-C2c-on|C(?:1|2c|2d)-o(?:ff|n)-[12])-attempt-[1-9][0-9]*/liveprobe\.json|"
                        r"WF-C(?:2d-(?:normal|simple)|1-(?:simple|complex))-attempt-[1-9][0-9]*/liveprobe\.json",
                        relative):
        raise ValueError("expected a numbered C1 trial, B2, C4 or WF receipt")
    raw = target.read_bytes()
    digest = sha256(raw).hexdigest()
    path = root / "clock-audit" / (relative.replace("/", "_") + "." + digest + ".json")
    identity = {"target": relative, "target_sha256": digest}
    run_id = json.loads(raw).get("run_id")
    if run_id is not None:
        identity["run_id"] = run_id
    return identity, path


def _reviewed(evidence, identity):
    return isinstance(evidence, dict) and all(evidence.get(k) == v for k, v in identity.items())


def lookup(root, target, hashes=None):
    identity, path = _key(root, target)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    record = json.loads(raw)
    if (any(record.get(k) != identity[k] for k in ("target", "target_sha256"))
            or not _reviewed(record.get("evidence"), identity)):
        return None
    if (record.get("decision") not in ("valid", "invalid") or not record.get("reason")
            or "evidence" not in record or not math.isfinite(record["recorded_at"])):
        raise ValueError("malformed clock audit")
    if hashes is not None:
        hashes[str(path.relative_to(root))] = sha256(raw).hexdigest()
    return record["decision"]


def record(root, target, decision, reason, evidence):
    identity, path = _key(root, target)
    if decision not in ("valid", "invalid") or not reason.strip():
        raise ValueError("clock audit needs a decision and reason")
    if not _reviewed(evidence, identity):
        raise ValueError("reviewed evidence does not match the target receipt")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / "record.json"
        publish_json(temporary, {"target": identity["target"], "target_sha256": identity["target_sha256"], "decision": decision,
                                 "reason": reason, "evidence": evidence, "recorded_at": time.time()})
        os.link(temporary, path)  # Atomic create-only publication, including concurrent recorders.
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(dest="command", required=True).add_parser("record")
    command.add_argument("--out", required=True, type=Path)
    command.add_argument("--target", required=True, type=Path, help="absolute or relative to --out")
    command.add_argument("--decision", required=True, choices=("valid", "invalid"))
    command.add_argument("--reason", required=True)
    command.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args()
    try:
        print(record(args.out, args.out / args.target, args.decision, args.reason,
                     json.loads(args.evidence.read_bytes())))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
