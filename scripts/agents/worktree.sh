#!/bin/bash
# An isolated git worktree for one implementer agent: scripts/agents/worktree.sh <name> [base-ref]
# Creates ../agent-worktrees/<name> on a new branch agent/<name>. Claude reviews and merges the result.
set -euo pipefail
name=$1; base=${2:-HEAD}
[[ "$name" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || { echo "name must be lowercase letters, digits and dashes" >&2; exit 2; }
root=$(git rev-parse --show-toplevel)
dest="$(dirname "$root")/agent-worktrees/$name"
[ -e "$dest" ] && { echo "worktree already exists: $dest" >&2; exit 1; }
git -C "$root" worktree add -q -b "agent/$name" "$dest" "$base"
echo "$dest"
