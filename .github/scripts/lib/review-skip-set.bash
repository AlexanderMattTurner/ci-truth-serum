# shellcheck shell=bash
# Contract: sourced into set -euo pipefail callers; never re-set shell options.
#
# PROBLEM CLASS — a gate waits forever for a review of a skipped PR.
# This is the one skip set. review-findings-gate.yaml repeats it: a `with:` cannot read a file.

# shellcheck source=.github/scripts/lib-ci-retry.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib-ci-retry.sh"

# A `!` or `(scope)` keeps the type. agent-review's gate reads both exports by name:
# a rename breaks that repo silently.
# shellcheck disable=SC2089  # a JSON string for jq, never split into shell words
REVIEW_SKIP_TYPES='["chore", "style", "release"]'
REVIEW_SKIP_BOT_AUTHORS=true
# shellcheck disable=SC2090  # the same JSON string
export REVIEW_SKIP_TYPES REVIEW_SKIP_BOT_AUTHORS

# pr_review_is_skipped <owner> <name> <pr>: exit 0 when the reviewer skips this PR.
pr_review_is_skipped() {
  local owner="$1" name="$2" pr="$3" verdict program
  # `gh api` takes no jq variables: the shell splices values in.
  # shellcheck disable=SC2016
  program='(.title | ascii_downcase) as $title
    | if any(.labels[]?; .name == "needs-auto-review") then "reviewed"
      elif .user.type == "Bot" and '"$REVIEW_SKIP_BOT_AUTHORS"' then "skipped"
      elif any('"$REVIEW_SKIP_TYPES"'[]; . as $t | $title | test("^" + $t + "(\\(.*\\))?!?:")) then "skipped"
      else "reviewed"
      end'
  verdict="$(retry_stdout gh api "repos/${owner}/${name}/pulls/${pr}" --jq "$program")"
  [[ "$verdict" == "skipped" ]]
}
