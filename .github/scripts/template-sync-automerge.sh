#!/usr/bin/env bash
# Enable auto-merge on a template-sync PR ONLY when nothing in it needed a judgement call.
# Auto-merge still waits for the required checks; this decides whether the PR may land with
# no human reading it. A bad template change would spread to every downstream repo at once,
# so every clause must hold:
#
#   1. NO CONFLICT NEEDED A MODEL. Anyone can reproduce a structural (mergiraf) resolution
#      from the same inputs; nobody can reproduce a model's.
#   2. NO ADOPTER DOWNGRADE. A stale .template-version base can make a "clean" merge drop
#      local lines, and an unattended merge would lose them with no diff anybody read.
#   3. NO TEMPLATE DELETION to act on. A file that the template removed is a decision.
#   4. NOTHING ON THE SUPERVISION SURFACE. An unattended merge of hooks, rules or workflows
#      is the supervision stack approving changes to itself. AUTO_RESOLVE_PROTECTED_RE
#      is the one definition of "a human should look at this".
#   5. NO KEPT-LOCAL CONFLICT. The sync keeps this repo's copy of a file it cannot mark and
#      asks for a hand port. The branch does not change that file, so CHANGED_PATHS
#      never names it.
#
# A failed clause leaves the PR for a human, and is not an error. The repository variable
# TEMPLATE_SYNC_AUTOMERGE=false disables this step.
#
# Env: PR_NUMBER, GH_TOKEN, GH_REPO; HAS_CONFLICTS, HAS_DELETIONS,
# HAS_DOWNGRADES, ALL_DETERMINISTIC, CHANGED_PATHS, MARKERLESS_FILES from the sync + resolve steps.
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

# A run with conflicts must have RESOLVED them all deterministically. A run with no
# conflicts skips the resolve step, so its empty ALL_DETERMINISTIC is not a refusal.
if [[ "${HAS_CONFLICTS:-false}" == "true" && "${ALL_DETERMINISTIC:-}" != "true" ]]; then
  refuse "at least one conflict needed a model, or is still unresolved."
fi

[[ -z "${MARKERLESS_FILES:-}" ]] ||
  refuse "the sync kept this repo's copy of a file and applied no template change; it needs a hand port."

[[ "${HAS_DOWNGRADES:-false}" != "true" ]] ||
  refuse "the sync dropped lines this repo had locally (adopter-ahead)."

[[ "${HAS_DELETIONS:-false}" != "true" ]] ||
  refuse "the template deleted files this repo still carries; that is a decision."

# Split CHANGED_PATHS into an array. shellharden re-quotes an unquoted expansion into one
# path that matches nothing, which fails open on the supervision check.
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

# Read back rather than trust the exit status. The enable can be rejected and still report
# success, and then nobody waits on the PR and nobody merges it.
if [[ "$(gh pr view "$PR_NUMBER" --json autoMergeRequest --jq '.autoMergeRequest != null')" != "true" ]]; then
  echo "::error::auto-merge did not stick on PR #${PR_NUMBER}. Enable 'Allow auto-merge' in the repository settings, or set TEMPLATE_SYNC_AUTOMERGE=false."
  exit 1
fi
echo "Auto-merge armed. The required checks still gate the merge."
