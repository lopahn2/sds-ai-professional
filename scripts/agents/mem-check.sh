#!/bin/bash
# Report macOS host memory and disk headroom before launching a new agent.
# Exit 0 for ok or unknown, 1 for warn, and 2 for critical. Unknown metrics are -1.
# Threshold overrides are nonnegative integers in the units named below.
set -euo pipefail
export LC_ALL=C

unknown() {
  printf 'free_pct=-1 swap_used_pct=-1 swap_free_mib=-1 disk_free_gib=-1 state=unknown\n'
  printf 'memory warning: %s\n' "$1" >&2
  exit 0
}

threshold() {
  local name=$1 default=$2 value
  value=${!name:-$default}
  if [[ $value =~ ^[0-9]{1,9}$ ]]; then
    printf '%d\n' "$((10#$value))"
  else
    printf 'memory warning: invalid %s, using %s.\n' "$name" "$default" >&2
    printf '%s\n' "$default"
  fi
}

memory=$(memory_pressure -Q 2>/dev/null) || unknown 'could not run memory_pressure -Q.'
free_pattern='System-wide memory free percentage:[[:blank:]]+([0-9]{1,3})%([[:space:]]|$)'
[[ $memory =~ $free_pattern ]] || unknown 'could not read the host memory free percentage.'
free_pct=$((10#${BASH_REMATCH[1]}))
((free_pct <= 100)) || unknown 'host memory free percentage is out of range.'

swap=$(sysctl vm.swapusage 2>/dev/null) || unknown 'could not read sysctl vm.swapusage.'
swap_fields=$(awk '
  function to_mib(value, unit) {
    if (value !~ /^[0-9]+(\.[0-9]+)?[BKMGT]$/) return -1
    unit = substr(value, length(value))
    return (value + 0) * (1024 ^ (index("BKMGT", unit) - 3))
  }
  BEGIN { total = used = free = -1 }
  {
    gsub(/[[:blank:]]*=[[:blank:]]*/, "=")
    for (i = 1; i <= NF; i++) {
      if ($i ~ /^total=/) total = to_mib(substr($i, 7))
      if ($i ~ /^used=/) used = to_mib(substr($i, 6))
      if ($i ~ /^free=/) free = to_mib(substr($i, 6))
    }
  }
  END {
    if (total < 0 || used < 0 || free < 0 || used > total || free > total) exit 1
    printf "%.0f %.0f\n", (total ? int(100 * used / total) : 0), int(free)
  }
' 2>/dev/null <<< "$swap") || unknown 'could not parse sysctl vm.swapusage.'
read -r swap_used_pct swap_free_mib <<< "$swap_fields"

disk=$(df -Pk / 2>/dev/null) || unknown 'could not read free space on the system disk.'
disk_free_gib=$(awk '
  NR == 2 && $4 ~ /^[0-9]+$/ { printf "%.0f\n", int($4 / 1048576); found = 1 }
  END { if (!found) exit 1 }
' 2>/dev/null <<< "$disk") || unknown 'could not parse free space on the system disk.'

warn_free_pct=$(threshold MEM_CHECK_WARN_FREE_PCT 25)
critical_free_pct=$(threshold MEM_CHECK_CRITICAL_FREE_PCT 15)
warn_swap_free_mib=$(threshold MEM_CHECK_WARN_SWAP_FREE_MIB 1024)
critical_swap_free_mib=$(threshold MEM_CHECK_CRITICAL_SWAP_FREE_MIB 512)
warn_disk_free_gib=$(threshold MEM_CHECK_WARN_DISK_FREE_GIB 15)

# macOS can keep swap allocated after memory pressure drops.
state=ok status=0
if ((free_pct < critical_free_pct ||
     (swap_free_mib < critical_swap_free_mib && free_pct < warn_free_pct))); then
  state=critical status=2
elif ((free_pct < warn_free_pct || swap_free_mib < warn_swap_free_mib ||
       disk_free_gib < warn_disk_free_gib)); then
  state=warn status=1
fi

printf 'free_pct=%s swap_used_pct=%s swap_free_mib=%s disk_free_gib=%s state=%s\n' \
  "$free_pct" "$swap_used_pct" "$swap_free_mib" "$disk_free_gib" "$state"
exit "$status"
