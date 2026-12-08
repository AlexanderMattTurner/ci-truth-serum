#!/usr/bin/env bash
# Resolve the reviewer threads that Haiku judged addressed. A separate step,
# approve-if-reviewer-hold-clear.sh, clears the hold whoever resolved the last thread.
#
# GH_RESOLVE_TOKEN (a PAT with pull-request write) resolves, because the Actions
# GITHUB_TOKEN cannot. GH_TOKEN posts the reply as github-actions[bot], the identity
# that the reviewer machinery keys on.
# Env: GH_TOKEN, GH_RESOLVE_TOKEN, PR_INPUT_DIR (threads.json, verdicts.json).
set -euo pipefail

: "${PR_INPUT_DIR:?PR_INPUT_DIR required}"
: "${GH_RESOLVE_TOKEN:?GH_RESOLVE_TOKEN required — the Actions GITHUB_TOKEN cannot resolve review threads (only reply); set a PAT (TEMPLATE_SYNC_TOKEN) with pull-request write}"

die() {
  echo "$*" >&2
  exit 1
}

count="$(node .github/scripts/select-resolvable-threads.mjs)"
if [[ "$count" -eq 0 ]]; then
  echo "no threads judged addressed; nothing to resolve" >&2
  exit 0
fi

# SC2016: `$id` and `$body` are GraphQL variables.
# shellcheck disable=SC2016
reply_mutation='mutation($id: ID!, $body: String!) {
  addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $id, body: $body}) { comment { id } }
}'
# shellcheck disable=SC2016
resolve_mutation='mutation($id: ID!) {
  resolveReviewThread(input: {threadId: $id}) { thread { id isResolved } }
}'

resolved=0
while IFS= read -r line; do
  [[ -n "$line" ]] || continue
  id="$(jq -r '.id' <<<"$line")"
  where="$(jq -r 'if .path then .path + (if .line then ":" + (.line|tostring) else "" end) else "(general)" end' <<<"$line")"
  reason="$(jq -r '.reason // ""' <<<"$line")"

  # Resolve FIRST and assert isResolved, so a 200 that did not resolve fails. The reply
  # comes after, so a failed resolve never leaves a false "Auto-resolved" comment.
  resp="$(GH_TOKEN="$GH_RESOLVE_TOKEN" gh api graphql -f query="$resolve_mutation" -f id="$id")" ||
    die "resolveReviewThread failed for ${where} (thread ${id}); the Actions GITHUB_TOKEN cannot resolve threads — set TEMPLATE_SYNC_TOKEN to a PAT with pull-request write"
  jq -e '.data.resolveReviewThread.thread.isResolved == true' <<<"$resp" >/dev/null ||
    die "resolveReviewThread returned without resolving ${where} (thread ${id}); response: ${resp}"

  body="✅ Auto-resolved: a later commit appears to address this. ${reason}

<sub>Resolved by the automated review-thread resolver (Claude Haiku judged \`${where}\` addressed). Re-open the thread if this is wrong.</sub>"
  gh api graphql -f query="$reply_mutation" -f id="$id" -f body="$body" >/dev/null

  resolved=$((resolved + 1))
  echo "resolved thread for ${where}" >&2
done <"${PR_INPUT_DIR}/resolve-list.jsonl"

echo "resolved ${resolved} thread(s)" >&2
