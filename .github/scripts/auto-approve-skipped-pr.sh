#!/usr/bin/env bash
# Approve a PR that the Claude reviewer skips, so a review-required ruleset can
# merge it. The approval has NO body: review-findings-gate.sh reads a bodied
# review as a reviewer read. A comment carries the note.
# Idempotent: a PR that holds this bot's approval or a deliberate dismissal exits 0 with
# no second post.
#
# Requires: GH_TOKEN, GH_REPO, PR.
set -euo pipefail

: "${PR:?PR number required}"
: "${GH_REPO:?GH_REPO required}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/scripts/lib/review-skip-set.bash
source "$SCRIPT_DIR/lib/review-skip-set.bash"
# shellcheck source=.github/scripts/lib/reviewer-identity.bash
source "$SCRIPT_DIR/lib/reviewer-identity.bash"

# Use the skip set that review-findings-gate.sh waives on, not the job `if:`.
if ! pr_review_is_skipped "${GH_REPO%%/*}" "${GH_REPO##*/}" "$PR"; then
  echo "auto-approve-skipped: the reviewer owes PR #${PR} a review; posting no stand-in approval." >&2
  exit 0
fi

NOTE_MARKER='<!-- auto-approve-skipped -->'

# Page the REST endpoint: `gh pr view --json reviews` stops at 100 reviews.
states="$(gh api --paginate "repos/${GH_REPO}/pulls/${PR}/reviews" \
  --jq "$REVIEWER_JQ"'.[] | select(is_reviewer) | .state')"
case $'\n'"$states"$'\n' in
*$'\n'APPROVED$'\n'* | *$'\n'DISMISSED$'\n'*)
  echo "auto-approve-skipped: PR #${PR} already carries an approval or a dismissal; nothing to post." >&2
  exit 0
  ;;
*) ;; # no approval and no dismissal on record — post one below
esac

# GitHub refuses an approval from an Actions token or the PR author: exit 0.
approve_err=""
if ! approve_err="$(gh pr review "$PR" --repo "$GH_REPO" --approve 2>&1)"; then
  if [[ "$approve_err" == *"not permitted to approve pull requests"* ]]; then
    echo "cannot approve PR #${PR}: GitHub blocks approvals from GitHub Actions." >&2
    echo "  Give this step a PAT (TEMPLATE_SYNC_TOKEN_ORG or TEMPLATE_SYNC_TOKEN)," >&2
    echo "  or turn on 'Allow GitHub Actions to create and approve pull requests'." >&2
    echo "  Until then a human must approve the pull requests the reviewer skips." >&2
    exit 0
  fi
  if [[ "$approve_err" == *"Can not approve your own pull request"* ]]; then
    echo "cannot approve PR #${PR}: this token's actor authored it, and GitHub refuses a self-approval." >&2
    echo "  A human must approve it, or the step needs a token for another account." >&2
    exit 0
  fi
  echo "failed to post the stand-in approval on PR #${PR}: ${approve_err}" >&2
  exit 1
fi
echo "approved PR #${PR} so the review-required ruleset does not strand it" >&2

# A hidden marker keeps the note to one copy.
notes="$(gh api --paginate "repos/${GH_REPO}/issues/${PR}/comments" \
  --jq '.[] | select(.body | contains("'"$NOTE_MARKER"'")) | .id')"
[[ -z "$notes" ]] || exit 0
gh pr comment "$PR" --repo "$GH_REPO" --body "${NOTE_MARKER}
Claude does not review this pull request type — it is bot-authored, or its title is a chore, style or release change. The approval above satisfies a review-required ruleset. Add the \`needs-auto-review\` label to have Claude read it anyway."
