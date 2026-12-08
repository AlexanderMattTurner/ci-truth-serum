#!/usr/bin/env bash
# Arm a pull request's merge as the merge-bot GitHub App, so the App authors the
# merge commit.
# PROBLEM CLASS — GitHub stamps a merge commit with the arming person's timezone.
# An App's merges carry +0000 and start the push workflows.
#
# Events (see merge-bot.yaml):
#   auto_merge_enabled  a person armed auto-merge; take the arming over.
#   labeled             a person added the `merge-bot` label; arm or take over.
#
# Env: GH_TOKEN (the App's token), GH_REPO, PR_NUMBER, BOT_LOGIN (`<slug>[bot]`),
# EVENT_ACTION, SENDER (who fired the event).
set -euo pipefail

: "${GH_REPO:?GH_REPO required}"
: "${PR_NUMBER:?PR_NUMBER required}"
: "${BOT_LOGIN:?BOT_LOGIN required}"
: "${EVENT_ACTION:?EVENT_ACTION required}"

read_pr() { gh api "repos/${GH_REPO}/pulls/${PR_NUMBER}"; }

pr="$(read_pr)"
if [[ "$(jq -r '.state' <<<"$pr")" != "open" ]]; then
  echo "PR #${PR_NUMBER} is not open; nothing to arm."
  exit 0
fi

armed_by="$(jq -r '.auto_merge.enabled_by.login // ""' <<<"$pr")"
if [[ "$armed_by" == "$BOT_LOGIN" ]]; then
  echo "PR #${PR_NUMBER} is already armed by ${BOT_LOGIN}."
  exit 0
fi

merge_args=(--auto)
if [[ -n "$armed_by" ]]; then
  # Keep the person's choices. REST spells the method as the flag does.
  merge_args+=("--$(jq -r '.auto_merge.merge_method' <<<"$pr")")
  # null means "GitHub's default"; an empty string is a body the person cleared.
  if jq -e '.auto_merge.commit_title != null' <<<"$pr" >/dev/null; then
    merge_args+=(--subject "$(jq -r '.auto_merge.commit_title' <<<"$pr")")
  fi
  if jq -e '.auto_merge.commit_message != null' <<<"$pr" >/dev/null; then
    merge_args+=(--body "$(jq -r '.auto_merge.commit_message' <<<"$pr")")
  fi
  gh pr merge "$PR_NUMBER" --disable-auto
elif [[ "$EVENT_ACTION" == "labeled" ]]; then
  # A triage-role user can add a label but may not merge, so check the sender.
  : "${SENDER:?SENDER required}"
  permission="$(gh api "repos/${GH_REPO}/collaborators/${SENDER}/permission" | jq -r '.permission')"
  if [[ "$permission" != "admin" && "$permission" != "write" ]]; then
    echo "::error::${SENDER} has '${permission}' access to ${GH_REPO}, which cannot merge; not arming PR #${PR_NUMBER}."
    exit 1
  fi
  merge_args+=("--$(gh repo view "$GH_REPO" --json mergeCommitAllowed,squashMergeAllowed,rebaseMergeAllowed | jq -r '
    if .mergeCommitAllowed then "merge" elif .squashMergeAllowed then "squash"
    elif .rebaseMergeAllowed then "rebase" else error("the repository allows no merge method") end')")
else
  echo "Auto-merge on PR #${PR_NUMBER} is off, so there is no arming to take over."
  exit 0
fi

# The read-back below is the verdict, so a refusal here is reported, not fatal.
arm_ok=""
if gh pr merge "$PR_NUMBER" "${merge_args[@]}"; then
  arm_ok=1
else
  echo "::warning::gh pr merge exited non-zero on PR #${PR_NUMBER}; reading the PR back." >&2
fi

pr="$(read_pr)"
if [[ "$(jq -r '.merged' <<<"$pr")" == "true" ]]; then
  echo "PR #${PR_NUMBER} merged."
  exit 0
fi
if [[ "$(jq -r '.auto_merge.enabled_by.login // ""' <<<"$pr")" == "$BOT_LOGIN" ]]; then
  echo "PR #${PR_NUMBER} is armed by ${BOT_LOGIN}. The required checks still gate the merge."
  exit 0
fi
# A merge queue clears auto_merge, so a PR the App queued reads as unarmed.
# After a refused arm, a queue entry is the person's, so it does not count.
if [[ -n "$arm_ok" && "$(gh pr view "$PR_NUMBER" --json isInMergeQueue --jq '.isInMergeQueue')" == "true" ]]; then
  echo "PR #${PR_NUMBER} is in the merge queue. The queue's checks still gate the merge."
  exit 0
fi
now_off=""
[[ -z "$armed_by" ]] || now_off=" ${armed_by} had armed its auto-merge, which is now OFF: arm it again by hand."
echo "::error::PR #${PR_NUMBER} is not armed by ${BOT_LOGIN}.${now_off} Read the gh error above. The usual causes: 'Allow auto-merge' is off in the settings of ${GH_REPO}, or the App lacks contents, pull requests or workflows write access there."
exit 1
