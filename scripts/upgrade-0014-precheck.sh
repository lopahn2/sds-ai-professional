#!/usr/bin/env bash
# Upgrade the API while holding the evaluation fence through rollout and database verification.
# Use --check-only for a read-only audit. Pass --output-root DIR for custom harness and compound outputs.
# Use --from-image OLD --image NEW for a guarded image patch, or -- COMMAND for a multi-resource deploy.
set -euo pipefail
cd "$(dirname "$0")/.."
python=python3
if [[ -x liveprobe/.venv/bin/python ]]; then
    python=liveprobe/.venv/bin/python
fi
exec "${PYTHON:-$python}" -B -m evaluation.harness.precheck "$@"
