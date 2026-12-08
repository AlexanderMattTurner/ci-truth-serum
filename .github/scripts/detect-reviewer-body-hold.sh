#!/usr/bin/env bash
# Detect a THREAD-LESS reviewer hold: the reviewer requested changes or commented in the
# review BODY only, with ZERO inline threads. The resolver has no thread to close, so
# approve-if-reviewer-hold-clear.sh never clears such a hold. On a hold, this script
# writes $PR_INPUT_DIR/body-hold.json = {state, body} for the Haiku judge.
# Output: has_body_hold=true|false to GITHUB_OUTPUT.
#
# Env: GH_TOKEN, GH_REPO (owner/name), PR, PR_INPUT_DIR; REVIEWER_LOGIN optional.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/scripts/lib/review-threads.bash
source "$SCRIPT_DIR/lib/review-threads.bash"
# shellcheck source=.github/scripts/lib/pr-reviews.bash
source "$SCRIPT_DIR/lib/pr-reviews.bash"

: "${GH_REPO:?GH_REPO required}"
: "${PR:?PR number required}"
: "${PR_INPUT_DIR:?PR_INPUT_DIR required}"

mkdir -p "$PR_INPUT_DIR"
[[ -d "$PR_INPUT_DIR" ]] || {
  echo "::error::could not create ${PR_INPUT_DIR}." >&2
  exit 1
}
owner="${GH_REPO%%/*}"
name="${GH_REPO##*/}"

emit() { printf '%s\n' "$1" >>"$GITHUB_OUTPUT"; }
no_hold() {
  echo "$1" >&2
  emit "has_body_hold=false"
  exit 0
}

# Any reviewer thread, resolved or not, means the thread resolver owns the hold.
reviewer_threads="$(fetch_review_threads "$owner" "$name" "$PR" \
  "[.[] | $REVIEW_THREAD_ROOT_IS_REVIEWER] | length" | jq -s 'add // 0')"

if [[ "${reviewer_threads:-0}" -ne 0 ]]; then
  no_hold "reviewer opened ${reviewer_threads} thread(s); the thread resolver owns this hold — not a body-only hold"
fi

# `is_reviewer`, not `is_reviewer_review`: a body-less COMMENTED reply is the reviewer's
# latest word, so an older hold must not pass.
latest="$(gh api graphql --paginate \
  -f query="$REVIEWS_QUERY" -f owner="$owner" -f name="$name" -F pr="$PR" \
  --jq "$REVIEWER_JQ"'.data.repository.pullRequest.reviews.nodes[]
        | select(is_reviewer)
        | {state, body, submittedAt}' |
  jq -rs 'if length == 0 then empty else (sort_by(.submittedAt) | last) end')"

[[ -n "$latest" ]] || no_hold "reviewer never reviewed this PR; no body hold"

state="$(jq -r '.state // ""' <<<"$latest")"
if [[ "$state" != "CHANGES_REQUESTED" && "$state" != "COMMENTED" ]]; then
  no_hold "reviewer's latest review is '${state:-<none>}' — no live hold to assess"
fi
# An empty body holds no finding to clear.
body="$(jq -r '.body // ""' <<<"$latest")"
[[ -n "${body//[[:space:]]/}" ]] || no_hold "reviewer's ${state} hold has an empty body; nothing to assess"

jq -n --arg state "$state" --arg body "$body" '{state: $state, body: $body}' >"${PR_INPUT_DIR}/body-hold.json"
emit "has_body_hold=true"
echo "thread-less reviewer ${state} hold detected; body finding queued for assessment" >&2
