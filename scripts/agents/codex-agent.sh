#!/bin/bash
# Run one turn, optionally keeping the session open for a work bundle.
#
#   codex-agent.sh --model gpt-6.2-astra --effort high --cd DIR --prompt P --out O
#       [--role ROLE | --sandbox MODE] [--add-dir DIR]... [--max-threads 1..16]
#       [--session NAME | --ephemeral] [--ack-host-access] [--schema S] [--log L] [--print-args]
#   codex-agent.sh --resume NAME --prompt P --out O [--ack-host-access] [--schema S] [--log L] [--print-args]
#   codex-agent.sh --close NAME [--print-args]
#
# --session reserves a permanent name matching [a-z0-9][a-z0-9-]{0,62} in the CODEX_HOME registry.
# --resume restores its opening profile. --close permanently ends the bundle.
# --print-args previews the operation. No role may spawn subagents.
# --max-threads defaults to 8 (1 for evaluator) and is retained for compatibility.
# implementer uses workspace-write, evaluator is read-only, ops adds network and scoped writable
# paths, and ops-host requires --ack-host-access on every model turn for danger-full-access.
# Legacy --sandbox accepts read-only (the default) and workspace-write.
set -euo pipefail

# Pass executable paths as arguments. Version probes and login status must wait
# until the launcher has validated the requested or registered model and effort.
if [[ -n ${CODEX_BIN:-} ]]; then
  candidates=("$CODEX_BIN")
else
  candidates=()
  while IFS= read -r candidate; do
    candidates+=("$candidate")
  done < <(which -a codex 2>/dev/null | awk '!seen[$0]++')
  if [[ -z ${candidates[0]+set} ]]; then candidates=(codex); fi
fi

exec python3 -IB "$(dirname "${BASH_SOURCE[0]}")/codex_launcher.py" "${#candidates[@]}" "${candidates[@]}" "$@"
