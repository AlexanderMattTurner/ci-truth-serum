# shellcheck shell=bash
# Contract: sourced into strict-mode (set -euo pipefail) callers; do not re-set shell options.
#
# The paginated GraphQL read of the automated reviewer's reviews on a PR, for the merge
# gate. Each consumer runs REVIEWS_QUERY with its own jq to find the latest review state.

# A consumer gets REVIEWER_JQ from this file alone. A second source is safe.
# shellcheck source=.github/scripts/lib/reviewer-identity.bash
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/reviewer-identity.bash"

# `--paginate` needs $endCursor and pageInfo. Without them gh returns only page one, which
# holds the OLDEST reviews, so a long-lived PR reports a superseded review as current.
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
