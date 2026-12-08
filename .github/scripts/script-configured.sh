#!/usr/bin/env bash
# Predicate: is package.json script $1 configured (present and not the
# template's "ERROR: Configure" placeholder)?
#
# Exit codes. Callers MUST tell 1 from >=2; script-configured-output.sh is the
# fail-closed wrapper that CI uses.
#   0  - configured
#   1  - not configured (script missing/placeholder, or no package.json)
#   2+ - could NOT determine (malformed package.json, jq failure), on stderr.
#        Read as "not configured", it passes a required check that ran nothing.

set -euo pipefail

: "${1:?script name required}"

# allow-silent-exit: exit 1 is this predicate's documented "not configured" answer
[[ -f package.json ]] || exit 1

# --arg keeps the name out of the jq expression. jq -e exits 1 on a missing key;
# any other failure is an error that must surface.
rc=0
val=$(jq -re --arg name "$1" '.scripts[$name]' package.json 2>&1) || rc=$?
if [[ "$rc" -ge 2 ]]; then
  echo "ERROR: script-configured.sh: cannot read package.json (jq exit $rc): $val" >&2
  exit "$rc"
elif [[ "$rc" -ne 0 ]]; then
  exit 1
fi
! grep -q 'ERROR: Configure' <<<"$val"
