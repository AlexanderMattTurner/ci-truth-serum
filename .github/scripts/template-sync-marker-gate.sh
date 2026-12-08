#!/usr/bin/env bash
# PROBLEM CLASS — diff3 markers committed as if they were a resolution.
# create-pull-request commits BEFORE the resolver tiers run, so an unsettled file reaches
# the branch with its markers. This gate restores each marked path to its pre-sync content,
# pushes, and exits 1.
#
# Env: BASE_SHA (the commit the sync branched from), GITHUB_TOKEN.
set -euo pipefail

# Before the sources: a missing `jq` must not hide a missing variable.
: "${BASE_SHA:?BASE_SHA required}"
: "${GITHUB_TOKEN:?GITHUB_TOKEN required}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="$(cd "${SCRIPT_DIR}/lib" && pwd)"
# shellcheck source=.github/scripts/lib/merge-conflict.bash
source "${LIB_DIR}/merge-conflict.bash"
# shellcheck source=.github/scripts/lib/git-auth.bash
source "${LIB_DIR}/git-auth.bash"

BRANCH="template-sync"

# A path that BASE_SHA lacks is DELETED below, so a bad base would delete every path.
git rev-parse --verify --quiet "${BASE_SHA}^{commit}" >/dev/null || {
  echo "::error::template-sync-marker-gate: BASE_SHA ${BASE_SHA} is not a commit in this checkout."
  exit 1
}

git_auth_header "$GITHUB_TOKEN"
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

# Repair the branch that consumers check out; `-f` drops unpushed edits.
timeout --kill-after=30 300 git fetch --no-tags origin "+refs/heads/${BRANCH}:refs/remotes/origin/${BRANCH}"
git checkout -q -f -B "$BRANCH" "origin/${BRANCH}"

# Command substitution, not `< <(…)`: the loop cannot see a process substitution's exit status.
scan_rc=0
scan="$(committed_marker_paths "$BASE_SHA")" || scan_rc=$?
[[ "$scan_rc" -eq 0 ]] || {
  echo "::error::template-sync-marker-gate: the marker scan failed (exit ${scan_rc}); ${BRANCH} is NOT known to be clean."
  exit 1
}

marked=()
while IFS= read -r path; do
  [[ -n "$path" ]] && marked+=("$path")
done <<<"$scan"

if [[ ${#marked[@]} -eq 0 ]]; then
  echo "template-sync-marker-gate: no conflict markers on ${BRANCH}."
  exit 0
fi

echo "Conflict markers committed on ${BRANCH}:"
git grep -nE "$CONFLICT_MARKER_RE" -- "${marked[@]}"

# A path that the base lacks came from a resolver tier and has no earlier content.
for path in "${marked[@]}"; do
  if git cat-file -e "${BASE_SHA}:${path}" 2>/dev/null; then
    git checkout "$BASE_SHA" -- "$path"
  else
    git rm -q -f -- "$path"
  fi
done

git commit -q -m "chore: withhold ${#marked[@]} unresolved template-sync file(s)

The resolver left conflict markers in these files, so the sync keeps this
repository's own copy of each. Apply the template's change by hand from the
conflict report in the pull request body.

${marked[*]}"
timeout --kill-after=30 300 git push origin "HEAD:${BRANCH}"

echo "::error::template-sync-marker-gate: ${#marked[@]} file(s) reached ${BRANCH} carrying conflict markers: ${marked[*]}. Each is back to this repository's pre-sync copy; resolve them by hand from the conflict report in the PR body."
exit 1
