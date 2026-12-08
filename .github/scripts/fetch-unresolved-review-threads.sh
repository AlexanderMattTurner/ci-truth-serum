#!/usr/bin/env bash
# Fetch the unresolved threads that the Claude reviewer opened on this PR, so a
# Haiku pass can judge whether later commits addressed each one. A thread is the
# reviewer's when the reviewer wrote its root comment; human threads stay out.
#
# Writes $PR_INPUT_DIR/threads.json, an array of {index, id, path, line, body}.
# The model echoes the 1-based `index`, not the `PRRT_…` id, and
# select-resolvable-threads.mjs maps it back. Emits has_threads=true|false.
#
# Env: GH_TOKEN, GH_REPO (owner/name), PR, PR_INPUT_DIR; REVIEWER_LOGIN optional.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/scripts/lib/review-threads.bash
source "$SCRIPT_DIR/lib/review-threads.bash"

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

# One NDJSON object per thread, from all pages. Only the successful attempt's
# output reaches the file, never an HTTP error body.
ndjson="${PR_INPUT_DIR}/threads.ndjson"
threads_ndjson="$(fetch_review_threads "$owner" "$name" "$PR" \
  ".[] | select(.isResolved == false)
       | $REVIEW_THREAD_ROOT_IS_REVIEWER
       | {id, path, line, body: .comments.nodes[0].body}")"
printf '%s\n' "$threads_ndjson" >"$ndjson"

jq -s 'to_entries | map(.value + {index: (.key + 1)})' "$ndjson" >"${PR_INPUT_DIR}/threads.json"

count="$(jq 'length' "${PR_INPUT_DIR}/threads.json")"
if [[ "$count" -gt 0 ]]; then
  echo "has_threads=true" >>"$GITHUB_OUTPUT"
  echo "found $count unresolved reviewer thread(s)" >&2
else
  echo "has_threads=false" >>"$GITHUB_OUTPUT"
  echo "no unresolved reviewer threads; nothing for Haiku to check" >&2
fi
