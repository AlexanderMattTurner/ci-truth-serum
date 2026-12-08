#!/usr/bin/env bash
# Enable auto-merge on a template-sync PR only when no change needs a human:
#
#   1. No conflict needed a model (not reproducible).
#   2. No adopter downgrade (it can drop local lines).
#   3. No template deletion (a decision).
#   4. Nothing on the supervision surface (AUTO_RESOLVE_PROTECTED_RE).
#   5. No kept-local file (MARKERLESS_FILES), which CHANGED_PATHS omits.
#
# A failed clause leaves the PR for a human and exits 0.
#
# Env: PR_NUMBER, GH_TOKEN, GH_REPO; HAS_CONFLICTS, HAS_DELETIONS,
# HAS_DOWNGRADES, ALL_DETERMINISTIC, CHANGED_PATHS, MARKERLESS_FILES.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/scripts/lib/merge-conflict.bash
source "$(cd "${SCRIPT_DIR}/lib" && pwd)/merge-conflict.bash"

: "${PR_NUMBER:?PR_NUMBER required}"

refuse() {
  echo "Not enabling auto-merge on PR #${PR_NUMBER}: $1"
  echo "The sync PR is open and waiting for a human, which is the safe outcome."
  exit 0
}

if [[ "${HAS_CONFLICTS:-false}" == "true" && "${ALL_DETERMINISTIC:-}" != "true" ]]; then
  refuse "at least one conflict needed a model, or is still unresolved."
fi

[[ -z "${MARKERLESS_FILES:-}" ]] ||
  refuse "the sync kept this repo's copy of a file and applied no template change; it needs a hand port."

[[ "${HAS_DOWNGRADES:-false}" != "true" ]] ||
  refuse "the sync dropped lines this repo had locally (adopter-ahead)."

[[ "${HAS_DELETIONS:-false}" != "true" ]] ||
  refuse "the template deleted files this repo still carries; that is a decision."

# Split into an array: one quoted path would match nothing and fail open.
read -ra changed <<<"${CHANGED_PATHS:-}"
protected=()
if [[ ${#changed[@]} -gt 0 ]]; then
  while IFS= read -r p; do
    [[ -n "$p" ]] && protected+=("$p")
  done < <(protected_matches "${changed[@]}")
fi
if [[ ${#protected[@]} -gt 0 ]]; then
  refuse "it changes the supervision surface (${protected[*]}), which a human reviews."
fi

echo "Every auto-merge condition holds; arming auto-merge on PR #${PR_NUMBER}."
gh pr merge "$PR_NUMBER" --squash --auto

# Read the state back: a rejected enable can still exit 0.
if [[ "$(gh pr view "$PR_NUMBER" --json autoMergeRequest --jq '.autoMergeRequest != null')" != "true" ]]; then
  echo "::error::auto-merge did not stick on PR #${PR_NUMBER}. Enable 'Allow auto-merge' in the repository settings, or set TEMPLATE_SYNC_AUTOMERGE=false."
  exit 1
fi
echo "Auto-merge armed. The required checks still gate the merge."
