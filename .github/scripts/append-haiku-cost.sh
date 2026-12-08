#!/usr/bin/env bash
# Fold the cost of this Haiku thread-resolution run into the cost footnote of
# the reviewer, on each Haiku pass. The script finds the costed review of
# REVIEWER_LOGIN (with the hidden "review-cost" marker), rewrites its body with
# compute-haiku-cost-footer.mjs, and PUTs it back. No costed review: exit 0.
#
# Env: GH_TOKEN, GH_REPO (owner/name), PR, EXECUTION_FILE; REVIEWER_LOGIN optional.
set -euo pipefail

: "${GH_REPO:?GH_REPO required}"
: "${PR:?PR number required}"

# REVIEWER_JQ makes `is_reviewer` match both API spellings of the login.
# shellcheck source=.github/scripts/lib/reviewer-identity.bash
source "$(dirname "${BASH_SOURCE[0]}")/lib/reviewer-identity.bash"

# Paginate so that a PR with >100 reviews finds the newest match. The API
# returns reviews oldest-first, so the slurp keeps the last one.
target="$(gh api --paginate "repos/${GH_REPO}/pulls/${PR}/reviews" \
  --jq "$REVIEWER_JQ"'.[] | select(is_reviewer and ((.body // "") | test("<!-- review-cost usd="))) | {id, body}' |
  jq -s 'last // empty')"

if [[ -z "$target" ]]; then
  echo "no costed reviewer review to annotate; skipping" >&2
  exit 0
fi

review_id="$(jq -r '.id' <<<"$target")"
old_body="$(jq -r '.body' <<<"$target")"

new_body="$(printf '%s' "$old_body" |
  EXECUTION_FILE="${EXECUTION_FILE:-}" node .github/scripts/compute-haiku-cost-footer.mjs)"

gh api -X PUT "repos/${GH_REPO}/pulls/${PR}/reviews/${review_id}" -f body="$new_body" >/dev/null
echo "folded Haiku cost into review ${review_id}'s footnote" >&2
