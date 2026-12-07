# shellcheck shell=bash
# Contract: sourced into strict-mode (set -euo pipefail) callers; do not re-set shell options.
#
# PROBLEM CLASS — the automated reviewer never reads some pull requests, so no
# review of them ever lands, and a gate that waits for one waits forever. This
# file is the ONE definition of the set the gate waives, so the waiver and the
# stand-in approval cannot name different pull requests.
#
# The set: a bot-authored pull request, or a title whose Conventional-Commit
# type is chore, style or release. The `needs-auto-review` label takes a pull
# request back OUT of the set. A draft is never in it: the reviewer reads it on
# `ready_for_review`, and a draft cannot merge.
#
# claude-review.yaml's two job `if:` expressions only decide whether a runner
# boots, so a drift there costs one skipped job and never a wrong verdict.
# agent-review's gate reads the two exported variables below by these names.
# review-findings-gate.yaml repeats both, because a `with:` cannot read a file.
#
# Consumers: auto-approve-skipped-pr.sh, review-gate-env.sh.

# shellcheck source=.github/scripts/lib-ci-retry.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib-ci-retry.sh"

# The Conventional-Commit types the reviewer skips by title. A `!` breaking
# marker and a `(scope)` do not change the type, so both forms match.
# shellcheck disable=SC2089  # a JSON string for jq, never split into shell words
REVIEW_SKIP_TYPES='["chore", "style", "release"]'
# The reviewer skips every bot-authored pull request.
REVIEW_SKIP_BOT_AUTHORS=true
# shellcheck disable=SC2090  # the same JSON string, read by agent-review's gate
export REVIEW_SKIP_TYPES REVIEW_SKIP_BOT_AUTHORS

# pr_review_is_skipped <owner> <name> <pr>
#
# Exit 0 when the reviewer owes this pull request no review. Reads the pull
# request itself rather than a webhook payload, so a later event (a push, a
# label) gets the same answer as the first one.
pr_review_is_skipped() {
  local owner="$1" name="$2" pr="$3" verdict program
  # `gh api` passes no jq variables, so the type list and the bot flag are
  # spliced into the program. The flag is spliced BARE, as a jq boolean. $title
  # and $t belong to jq, not the shell.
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
