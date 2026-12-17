#!/bin/bash
# One read-only evaluator runs at a time, using gpt-6.2-sol at xhigh effort
# without subagents (owner decision 2026-12-08).
#
#   review.sh --cd DIR --brief FILE --out FILE [--session NAME] [--log FILE] [--print-args]
#   review.sh --resume NAME --brief FILE --out FILE [--log FILE] [--print-args]
#   review.sh --close NAME [--print-args]
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
DIR= BRIEF= OUT= LOG= SESSION= RESUME= CLOSE=
print_args=false

fail() {
  printf '%s\n' "$1" >&2
  exit 2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --cd|--brief|--out|--log|--session|--resume|--close)
      if [ $# -lt 2 ] || [[ -z $2 || $2 == --* ]]; then
        fail "missing value for $1"
      fi
      case "$1" in
        --cd) DIR=$2;;
        --brief) BRIEF=$2;;
        --out) OUT=$2;;
        --log) LOG=$2;;
        --session) SESSION=$2;;
        --resume) RESUME=$2;;
        --close) CLOSE=$2;;
      esac
      shift 2
      ;;
    --model|--effort) fail "review.sh supplies --model gpt-6.2-sol --effort xhigh for every evaluator turn";;
    --print-args) print_args=true; shift;;
    *) fail "unknown argument: $1";;
  esac
done

if [ -n "$CLOSE" ]; then
  if [ -n "$DIR$BRIEF$OUT$LOG$SESSION$RESUME" ]; then
    fail "--close accepts only a session name and optional --print-args"
  fi
  export CODEX_REVIEW_SESSION=1
  args=(--close "$CLOSE")
  if "$print_args"; then args+=(--print-args); fi
  exec "$HERE/codex-agent.sh" "${args[@]}"
fi

[ -f "$BRIEF" ] && [ -n "$OUT" ] || fail "review requires --brief FILE and --out FILE"
if [ -n "$RESUME" ]; then
  [ -z "$DIR$SESSION" ] || fail "--resume cannot be combined with --cd or --session"
  export CODEX_REVIEW_SESSION=1
  args=(--resume "$RESUME")
else
  [ -n "$DIR" ] || fail "opening a review requires --cd DIR"
  args=(--role evaluator --cd "$DIR")
  if [ -n "$SESSION" ]; then
    args+=(--session "$SESSION")
  fi
fi

args+=(--model gpt-6.2-sol --effort xhigh)
if [ -n "$LOG" ]; then args+=(--log "$LOG"); fi
if "$print_args"; then args+=(--print-args); fi

PROMPT=$(mktemp)
trap 'rm -f "$PROMPT"' EXIT
{
  cat "$HERE/review-rubric.md"
  printf '\n\n## What to evaluate\n\n'
  cat < "$BRIEF"
} > "$PROMPT"
"$HERE/codex-agent.sh" "${args[@]}" --prompt "$PROMPT" --out "$OUT" --schema "$HERE/review-schema.json"
