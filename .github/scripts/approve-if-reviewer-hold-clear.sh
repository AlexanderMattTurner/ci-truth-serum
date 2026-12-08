#!/usr/bin/env bash
# Approve the PR when the automated reviewer's hold is clear, whoever cleared it.
# It reads the current state, so it is idempotent. It runs on push and on a sweep.
#
# It approves only when the reviewer's latest review is CHANGES_REQUESTED or
# COMMENTED (an allowlist, stricter than "!= APPROVED" on purpose), and one signal holds:
#   1. THREAD: the reviewer opened threads, and all are resolved.
#   2. BODY: no thread, and BODY_VERDICT_FILE has .body.addressed == true.
#      Only the push-time resolver sets it.
#
# Env: GH_TOKEN, GH_REPO (owner/name), PR; REVIEWER_LOGIN, BODY_VERDICT_FILE optional.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/scripts/lib/review-threads.bash
source "$SCRIPT_DIR/lib/review-threads.bash"
# shellcheck source=.github/scripts/lib/pr-reviews.bash
source "$SCRIPT_DIR/lib/pr-reviews.bash"

: "${GH_REPO:?GH_REPO required}"
: "${PR:?PR number required}"

owner="${GH_REPO%%/*}"
name="${GH_REPO##*/}"

# Sum the reviewer's threads over all pages. Zero threads give no THREAD signal.
# shellcheck disable=SC2016 # jq program is literal, not shell ($p is a jq var)
counts="$(fetch_review_threads "$owner" "$name" "$PR" \
  "[.[] | $REVIEW_THREAD_ROOT_IS_REVIEWER]
   | {total: length, unresolved: (map(select(.isResolved == false)) | length)}" |
  jq -s 'reduce .[] as $p ({total: 0, unresolved: 0};
           {total: (.total + $p.total), unresolved: (.unresolved + $p.unresolved)})')"
unresolved="$(jq -r '.unresolved' <<<"$counts")"
total="$(jq -r '.total' <<<"$counts")"

if [[ "${unresolved:-0}" -ne 0 ]]; then
  echo "${unresolved} reviewer thread(s) still open; not approving" >&2
  exit 0
fi

body_hold_cleared=false
if [[ "${total:-0}" -eq 0 ]]; then
  body_addressed=false
  if [[ -n "${BODY_VERDICT_FILE:-}" && -f "$BODY_VERDICT_FILE" ]]; then
    # echo-fallback-ok: an unreadable verdict file reads as not-addressed
    body_addressed="$(jq -r '(.body.addressed == true)' "$BODY_VERDICT_FILE" 2>/dev/null || echo false)"
  fi
  if [[ "$body_addressed" != "true" ]]; then
    echo "reviewer opened no thread and no body-finding verdict cleared it; a thread-less hold is not auto-cleared (defer to re-review / human)" >&2
    exit 0
  fi
  body_hold_cleared=true
fi

# `is_reviewer` keeps a body-less COMMENTED review: it is the latest word.
latest_state="$(gh api graphql --paginate \
  -f query="$REVIEWS_QUERY" -f owner="$owner" -f name="$name" -F pr="$PR" \
  --jq "$REVIEWER_JQ"'.data.repository.pullRequest.reviews.nodes[]
        | select(is_reviewer)
        | {state, submittedAt}' |
  jq -rs 'if length == 0 then "" else (sort_by(.submittedAt) | last | .state) end')"

if [[ "$latest_state" != "CHANGES_REQUESTED" && "$latest_state" != "COMMENTED" ]]; then
  echo "reviewer's latest review is '${latest_state:-<none>}' — no live hold to clear; nothing to do" >&2
  exit 0
fi

if [[ "$body_hold_cleared" == "true" ]]; then
  cleared_by="the reviewer's body finding was assessed as addressed by a later commit"
else
  cleared_by="every review conversation from the automated reviewer has been resolved"
fi

# Dismiss the reviewer's own stale CHANGES_REQUESTED. GITHUB_TOKEN can dismiss. This runs
# only when the hold is already proven clear.
# The login filter keeps a human's hold out of scope.
dismiss_stale_hold() {
  local reason="$1" review_id dismiss_err now_state
  # A later COMMENTED review does not clear a CHANGES_REQUESTED.
  review_id="$(gh api graphql --paginate \
    -f query="$REVIEWS_QUERY" -f owner="$owner" -f name="$name" -F pr="$PR" \
    --jq "$REVIEWER_JQ"'.data.repository.pullRequest.reviews.nodes[]
          | select(is_reviewer)
          | select(.state == "CHANGES_REQUESTED")
          | {databaseId, submittedAt}' |
    jq -rs 'if length == 0 then "" else (sort_by(.submittedAt) | last | .databaseId) end')"

  if [[ -z "$review_id" ]]; then
    echo "no active CHANGES_REQUESTED from ${REVIEWER_LOGIN} to dismiss — its hold was a COMMENTED review, which does not block a merge." >&2
    return 0
  fi

  # The PUT also fails when another actor cleared the hold first. Re-read to tell.
  if ! dismiss_err="$(gh api --method PUT \
    "repos/${GH_REPO}/pulls/${PR}/reviews/${review_id}/dismissals" \
    -f message="$reason" -f event=DISMISS 2>&1)"; then
    if now_state="$(gh api "repos/${GH_REPO}/pulls/${PR}/reviews/${review_id}" \
      --jq '.state')" && [[ "$now_state" != "CHANGES_REQUESTED" ]]; then
      echo "review ${review_id} is now '${now_state}', so someone else cleared its hold while this run worked; nothing to dismiss." >&2
      return 0
    fi
    echo "failed to dismiss the reviewer's stale hold (review ${review_id}): ${dismiss_err}" >&2
    return 1
  fi
  echo "dismissed the reviewer's stale CHANGES_REQUESTED (review ${review_id}) — ${reason}" >&2
}
# GitHub always refuses an approval from an Actions token or the PR author.
# Dismiss the hold and exit 0 on those. Other errors fail.
approve_err=""
if ! approve_err="$(gh pr review "$PR" --repo "$GH_REPO" --approve --body \
  "Automated approval: ${cleared_by}, so this satisfies the review-required ruleset. Re-request review if a human should take a closer look." 2>&1)"; then
  if [[ "$approve_err" == *"not permitted to approve pull requests"* ]]; then
    echo "hold is clear, but this token cannot approve: GitHub blocks approvals from GitHub Actions." >&2
    dismiss_stale_hold "${cleared_by}, so this hold no longer reflects the pull request's state." || exit 1
    exit 0
  fi
  if [[ "$approve_err" == *"Can not approve your own pull request"* ]]; then
    echo "hold is clear, but this token's actor authored PR #${PR}, and GitHub refuses a self-approval." >&2
    dismiss_stale_hold "${cleared_by}, so this hold no longer reflects the pull request's state." || exit 1
    exit 0
  fi
  echo "failed to post the clearing approval: ${approve_err}" >&2
  exit 1
fi
echo "${cleared_by} and reviewer was holding (${latest_state}); approved to satisfy the review gate" >&2
