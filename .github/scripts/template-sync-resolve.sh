#!/usr/bin/env bash
# Resolve the conflict markers that template-sync.sh wrote, in two tiers:
#   1. STRUCTURAL: mergiraf, which is free and reproducible.
#   2. MODEL: the resolver's auto-resolve/fanout.py, per file.
# Auto-merge accepts only deterministic resolutions, so the output names each tier.
#
# Env:
#   - CONFLICT_FILES: marker-bearing paths (required)
#   - PR_NUMBER: the sync PR (required)
#   - CLAUDE_CODE_OAUTH_TOKEN: when unset, tier 2 files stay unresolved
#   - MERGIRAF_BIN: test override for the structural tier
#   - GITHUB_OUTPUT: appended with:
#     - deterministic=<paths mergiraf solved>
#     - by_model=<paths the model resolved>
#     - unresolved=<paths still carrying markers>
#     - all_deterministic=true|false
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/scripts/lib/merge-conflict.bash
source "$(cd "${SCRIPT_DIR}/lib" && pwd)/merge-conflict.bash"

# Required: an empty default skips tier 2 and hides the missing checkout.
: "${RESOLVER_DIR:?RESOLVER_DIR required — clone the resolver repository and point this at its .github/resolver}"

: "${PR_NUMBER:?PR_NUMBER required}"
out="${GITHUB_OUTPUT:?GITHUB_OUTPUT required}"

read -ra conflicts <<<"${CONFLICT_FILES:?CONFLICT_FILES required}"

deterministic=()
remaining=()

# Tier 1. A missing binary falls back to tier 2, which cannot auto-merge.
mergiraf_bin="${MERGIRAF_BIN:-mergiraf}"
if command -v "$mergiraf_bin" >/dev/null; then
  scratch="$(mktemp -d)"
  trap 'rm -rf "$scratch"' EXIT
  for f in "${conflicts[@]}"; do
    # mergiraf exits 0 with no output when it finds no solution.
    if timeout --kill-after=5 60 "$mergiraf_bin" solve -p "./${f}" >"$scratch/solved" 2>"$scratch/log" &&
      [[ -s "$scratch/solved" ]] &&
      ! grep -qE "$CONFLICT_MARKER_RE" "$scratch/solved"; then
      cat "$scratch/solved" >"$f"
      deterministic+=("$f")
    else
      remaining+=("$f")
    fi
  done
else
  echo "template-sync-resolve: no mergiraf on PATH — every conflict goes to the model tier."
  remaining=("${conflicts[@]}")
fi

if [[ ${#deterministic[@]} -gt 0 ]]; then
  echo "Structurally resolved ${#deterministic[@]} file(s): ${deterministic[*]}"
fi

# Tier 2.
by_model=()
if [[ ${#remaining[@]} -gt 0 ]]; then
  if [[ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]]; then
    echo "template-sync-resolve: no CLAUDE_CODE_OAUTH_TOKEN — leaving ${#remaining[@]} conflict(s) for a human."
  else
    echo "Handing ${#remaining[@]} conflict(s) to the model: ${remaining[*]}"
    # echo-fallback-ok: the marker sweep below is the real verdict, not this exit status
    CONFLICT_LIST="${remaining[*]}" \
      MODIFY_DELETE_PATHS="" \
      PR_NUMBER="$PR_NUMBER" \
      python3 "${RESOLVER_DIR}/auto-resolve/fanout.py" ||
      echo "template-sync-resolve: the model tier exited non-zero; the marker sweep below decides." >&2
    by_model=("${remaining[@]}")
  fi
fi

# The file decides: a tier can exit 0 and leave a marker.
unresolved=()
still_deterministic=()
for f in "${deterministic[@]}"; do
  if grep -qE "$CONFLICT_MARKER_RE" "$f" 2>/dev/null; then
    unresolved+=("$f")
  else
    still_deterministic+=("$f")
  fi
done
resolved_by_model=()
for f in "${by_model[@]}"; do
  if grep -qE "$CONFLICT_MARKER_RE" "$f" 2>/dev/null; then
    unresolved+=("$f")
  else
    resolved_by_model+=("$f")
  fi
done
if [[ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" && ${#remaining[@]} -gt 0 ]]; then
  unresolved+=("${remaining[@]}")
fi

# An empty, model, or partial run gives false.
all_deterministic=false
if [[ ${#unresolved[@]} -eq 0 && ${#resolved_by_model[@]} -eq 0 && ${#still_deterministic[@]} -gt 0 ]]; then
  all_deterministic=true
fi

{
  echo "deterministic=${still_deterministic[*]:-}"
  echo "by_model=${resolved_by_model[*]:-}"
  echo "unresolved=${unresolved[*]:-}"
  echo "all_deterministic=${all_deterministic}"
} >>"$out"

if [[ ${#unresolved[@]} -gt 0 ]]; then
  echo "::warning::template-sync-resolve: ${#unresolved[@]} file(s) still carry conflict markers: ${unresolved[*]}"
fi
