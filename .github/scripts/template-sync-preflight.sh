#!/usr/bin/env bash
# Decide whether this sync would import the repository into itself.
#
# A sync from a fork of itself (a mis-set TEMPLATE_SYNC_ORG) rewrites the
# original from a drifted copy.
#
# Inputs (env):
#   TEMPLATE_REPO      owner/repo to copy from
#   GITHUB_REPOSITORY  owner/repo of this run
#   GH_TOKEN           token for the fork-parent lookup
# Output: self_sync=true|false on $GITHUB_OUTPUT

set -euo pipefail

: "${TEMPLATE_REPO:?TEMPLATE_REPO must be set}"
: "${GITHUB_REPOSITORY:?GITHUB_REPOSITORY must be set}"
: "${GITHUB_OUTPUT:?GITHUB_OUTPUT must be set}"

emit() {
  echo "self_sync=$1" >>"$GITHUB_OUTPUT"
}

# GitHub slugs are case-insensitive.
if [[ "${TEMPLATE_REPO,,}" == "${GITHUB_REPOSITORY,,}" ]]; then
  # Expected: the template also runs the workflow it ships.
  echo "::notice::$GITHUB_REPOSITORY is the template itself; nothing to sync from. Skipping."
  emit true
  exit 0
fi

if ! parent=$(gh repo view "$TEMPLATE_REPO" --json parent \
  --jq '.parent.nameWithOwner // ""' 2>&1); then
  # A private template with no PAT lands here. A refusal would stop every such repo.
  echo "::warning::Could not read $TEMPLATE_REPO's fork parent, so a fork-of-self sync cannot be ruled out: $parent"
  emit false
  exit 0
fi

if [[ "${parent,,}" == "${GITHUB_REPOSITORY,,}" ]]; then
  # Fail loudly: a silent skip looks the same as a healthy weekly run.
  echo "::error::TEMPLATE_REPO ($TEMPLATE_REPO) is a fork of this repository, so this sync would import $GITHUB_REPOSITORY from a copy of itself. Unset or correct the TEMPLATE_SYNC_ORG repository variable." >&2
  emit true
  exit 1
fi

echo "Syncing $GITHUB_REPOSITORY from $TEMPLATE_REPO."
emit false
