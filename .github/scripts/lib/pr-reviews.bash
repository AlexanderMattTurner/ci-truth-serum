# shellcheck shell=bash
# Contract: sourced into strict-mode (set -euo pipefail) callers; do not re-set shell options.
#
# The GraphQL review read behind the merge gate: the document plus the reviewer
# filter that answer "what has the automated reviewer posted on this PR?". Kept in
# a lib rather than inline so the pagination cannot be dropped — a
# `reviews(first: 100)` with no cursor returns the OLDEST 100 reviews and reports
# a stale state as the live one.
#
# Consumers: approve-if-reviewer-hold-clear.sh and detect-reviewer-body-hold.sh
# run REVIEWS_QUERY with their own jq: each needs the reviewer's latest review
# state, including a body-less one.

# The reviewer predicate: sourced here rather than assumed, so a consumer gets
# REVIEWER_JQ by sourcing this file alone. It is idempotent under a second source.
# shellcheck source=.github/scripts/lib/reviewer-identity.bash
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/reviewer-identity.bash"

# $endCursor + pageInfo are what make `gh api graphql --paginate` able to walk:
# gh feeds the previous page's endCursor back in and stops on hasNextPage=false.
# Drop either and gh has no cursor to advance, so it returns page one forever —
# and page one of `reviews` is the OLDEST page, so an unpaginated query on a
# long-lived PR reports a superseded review as the current state.
# shellcheck disable=SC2034 # read by the scripts that source this file, never here
REVIEWS_QUERY=$(
  cat <<'GRAPHQL'
query($owner: String!, $name: String!, $pr: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $pr) {
      reviews(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { databaseId author { login } state body submittedAt }
      }
    }
  }
}
GRAPHQL
)
