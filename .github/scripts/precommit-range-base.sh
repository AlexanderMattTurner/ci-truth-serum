#!/usr/bin/env bash
# Print `base=<sha>`: the merge-base of the PR's base branch and its head.
# Callers diff base..HEAD to check only the PR's own changed files, so an
# existing issue elsewhere does not fail every unrelated PR.
#
# The GitHub compare API (GH_TOKEN) finds the base, so no git fetch is needed.
# A fetch-depth: 0 checkout already has this ancestor of HEAD.
#
# The head is `git rev-parse HEAD`, not the event's pull_request.head.sha. After a
# force-push, the event head is stale, and its old merge-base adds base commits.
set -euo pipefail

# shellcheck source=.github/scripts/lib-ci-retry.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib-ci-retry.sh"

: "${GITHUB_REPOSITORY:?}" "${GITHUB_BASE_REF:?}" "${GH_TOKEN:?}"

head="$(git rev-parse HEAD)"
# An idempotent GET, so a retry is safe.
base="$(retry_stdout gh api "repos/${GITHUB_REPOSITORY}/compare/${GITHUB_BASE_REF}...${head}" \
  --jq '.merge_base_commit.sha')"
[[ -n "$base" ]] || {
  echo "could not resolve the merge-base for ${GITHUB_BASE_REF}...${head}" >&2
  exit 1
}
git cat-file -e "${base}^{commit}" 2>/dev/null || {
  echo "merge-base ${base} is not present in the checkout (need fetch-depth: 0)" >&2
  exit 1
}
printf 'base=%s\n' "$base"
