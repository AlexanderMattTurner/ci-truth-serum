#!/usr/bin/env bash
# manage-release-failure-issue.sh <open|resolve> — keep ONE tracking issue open while
# the automated release run fails, so a broken release pipeline stays visible.
#
#   open     the run failed: open the tracking issue, or comment on the open one.
#   resolve  the run succeeded: close any open tracking issue.
#
# A hidden body marker keeps one issue at most. Needs GH_TOKEN with issues:write.
# It does nothing outside CI or without a repo slug or token.
set -euo pipefail

mode="${1:?usage: manage-release-failure-issue.sh <open|resolve>}"

[[ -n "${CI:-}" ]] || exit 0
repo="${GITHUB_REPOSITORY:-}"
[[ -n "$repo" ]] || exit 0
[[ -n "${GH_TOKEN:-}" ]] || exit 0

# The marker is in the body, so a renamed issue does not cause a duplicate.
MARKER="<!-- release-readiness-failure-tracker -->"
TITLE="Automated release run is failing"
RUN_URL="${GITHUB_SERVER_URL:-https://github.com}/$repo/actions/runs/${GITHUB_RUN_ID:-0}"

# The number of the one open tracking issue, or empty if none is open.
find_open_issue() {
  gh issue list --state open --search "$MARKER in:body" --json number --jq '.[0].number // empty'
}

# The last error lines of the run log in RELEASE_LOG name the real cause.
failure_reason() {
  local log="${RELEASE_LOG:-}" pat='^(Error:|API error:|Claude API call failed)'
  [[ -n "$log" && -r "$log" ]] || return 0
  # A log with no match (a git push 403 prints only remote:/fatal: lines) gives an
  # empty reason. A bare grep exits 1 there, and set -e aborts before the issue exists.
  grep -qE "$pat" "$log" && grep -E "$pat" "$log" | tail -5
  return 0
}

case "$mode" in
open)
  existing=$(find_open_issue)
  if [[ -n "$existing" ]]; then
    gh issue comment "$existing" --body "The automated release run failed again: $RUN_URL"
    echo "Commented on existing release-failure tracking issue #$existing."
  else
    reason=$(failure_reason)
    reason_block=""
    [[ -n "$reason" ]] && reason_block="
Reported failure reason (from the run log):
\`\`\`
$reason
\`\`\`
"
    gh issue create --title "$TITLE" --body "$MARKER

The scheduled release-readiness run failed and could not cut a release.

- Failed run: $RUN_URL
- Commit: \`${GITHUB_SHA:-unknown}\`
$reason_block
Read the reason above (or the run log) for the specific cause. Two causes are common. Every Claude credential rung was rejected, because a key is revoked or its usage cap is spent; the run then cuts no release, because nothing judged it. Or the branch rules refused the release push; \`TEMPLATE_SYNC_TOKEN_ORG\` needs contents:write and permission to bypass the pull-request rule on the default branch. This issue closes automatically once a release-readiness run succeeds."
    echo "Opened a release-failure tracking issue."
  fi
  ;;
resolve)
  existing=$(find_open_issue)
  if [[ -n "$existing" ]]; then
    gh issue close "$existing" --comment "A release-readiness run has succeeded ($RUN_URL); the pipeline is healthy again."
    echo "Closed release-failure tracking issue #$existing."
  else
    echo "No open release-failure tracking issue; nothing to resolve."
  fi
  ;;
*)
  echo "Error: unknown mode '$mode' (expected 'open' or 'resolve')." >&2
  exit 1
  ;;
esac
