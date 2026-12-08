# shellcheck shell=bash
# Contract: sourced into set -euo pipefail callers; do not re-set shell options.
#
# The one PR review-thread read. A `reviewThreads(first: 100)` query with no cursor drops
# every thread past page one.

# shellcheck source=.github/scripts/lib-ci-retry.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib-ci-retry.sh"
# shellcheck source=.github/scripts/lib/reviewer-identity.bash
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/reviewer-identity.bash"

# `--paginate` needs $endCursor and pageInfo to walk the pages. $comments defaults to 1:
# the root comment.
REVIEW_THREADS_QUERY=$(
  cat <<'GRAPHQL'
query($owner: String!, $name: String!, $pr: Int!, $comments: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $pr) {
      reviewThreads(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          path
          line
          comments(first: $comments) { nodes { author { login } body } }
        }
      }
    }
  }
}
GRAPHQL
)

# jq: the thread's root comment is the reviewer's.
# shellcheck disable=SC2034 # spliced into the sourcing scripts' projections
REVIEW_THREAD_ROOT_IS_REVIEWER='select(.comments.nodes[0] | is_reviewer)'

# fetch_review_threads <owner> <name> <pr> <jq> [comments-per-thread]: runs <jq> on each
# page's nodes array. Fold a per-page aggregate with `jq -s`.
# Non-zero only when the retries run out.
fetch_review_threads() {
  local owner="$1" name="$2" pr="$3" projection="$4" comments="${5:-1}"
  retry_stdout gh api graphql --paginate \
    -f query="$REVIEW_THREADS_QUERY" \
    -f owner="$owner" -f name="$name" -F pr="$pr" -F comments="$comments" \
    --jq "$REVIEWER_JQ .data.repository.pullRequest.reviewThreads.nodes | $projection"
}
