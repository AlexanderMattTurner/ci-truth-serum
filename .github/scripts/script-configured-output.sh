#!/usr/bin/env bash
# Resolve whether package.json configures the $1 script and write
# `configured=true|false` to $GITHUB_OUTPUT for a downstream `if:` gate.
#
# This script is the one map from script-configured.sh's exit codes to a
# decision. A malformed package.json fails the step, so the check stays red.
#
#   script-configured.sh exit 0  -> configured=true
#   script-configured.sh exit 1  -> configured=false (absent/placeholder)
#   script-configured.sh exit >=2 -> propagate the failure (malformed JSON)

set -uo pipefail

name="${1:?script name required}"
out_var="${2:-configured}" # allow a caller to name the output key
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

bash "$here/script-configured.sh" "$name"
rc=$?

sink="${GITHUB_OUTPUT:-/dev/stdout}"
if [[ "$rc" -eq 0 ]]; then
  echo "${out_var}=true" >>"$sink"
elif [[ "$rc" -eq 1 ]]; then
  echo "${out_var}=false" >>"$sink"
  echo "::notice::${name} script not configured, skipping"
else
  echo "::error::package.json is malformed — cannot determine whether the '${name}' script is configured" >&2
  exit "$rc"
fi
