"""Settle an evaluation reservation from the host while holding the evaluation host fence.

    python -m evaluation.harness.settle --reservation ID --evidence settlement.json [--context rancher-desktop]

Every live harness (`evaluation.harness` campaigns and the compound driver) holds the host fence for its whole run,
including fixture preparation. Holding it here means no harness of this checkout can still be writing for the
reservation while the API settles it, which the API cannot see for a reservation that never linked an incident.
Run it from the same checkout the harness runs from (the fence file is `evaluation/.run-fence` there), after the
read-only baseline and in-flight checks the evidence records. The evidence goes to the API on stdin and is not stored
on the host by this command.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

from .fence import host_fence

RESULT_PREFIX = "EVALRUN_RESULT "


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reservation", required=True, help="reservation ID from the fault journal")
    parser.add_argument("--evidence", required=True, type=Path, help="settlement evidence JSON file")
    parser.add_argument("--context", default="rancher-desktop", help="kube context of the LiveProbe API")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-f0-9]{32}", args.reservation):
        parser.error("invalid reservation ID")
    evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
    # upgrade=True: settlement takes the exclusive lock even while an upgrade marker is pending; it injects nothing.
    with host_fence(upgrade=True):
        result = subprocess.run(
            ["kubectl", "--context", args.context, "--request-timeout=60s", "-n", "liveprobe-system", "exec", "-i",
             "deploy/liveprobe-api", "-c", "api", "--", "python", "-m", "app.evalrun", "settle",
             "--case", args.reservation, "--evidence", "-", "--host-fenced"],
            input=json.dumps(evidence), text=True, capture_output=True, timeout=120)
    lines = [line for line in result.stdout.splitlines() if line.startswith(RESULT_PREFIX)]
    print(lines[-1] if lines else RESULT_PREFIX + json.dumps({"error": "no_result"}))
    return 0 if result.returncode == 0 and lines and '"settled": true' in lines[-1] else 1


if __name__ == "__main__":
    sys.exit(main())
