#!/usr/bin/env bash
# Apply the risk:* label and write the review advisory to the JOB SUMMARY: a PR comment
# would wake each subscribed agent session. The workflow_run token can label a fork PR.
#
# TRUST BOUNDARY: the artifact came from fork code, so it is untrusted DATA. The trusted
# pr-review-advisory.mjs renders the body, and its charset gate keeps fork paths inert.
# Env: GH_TOKEN, REPO, HEAD_SHA, HEAD_REPO, IN_DIR, GITHUB_STEP_SUMMARY.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
body="$(mktemp)"
pr_body="$(mktemp)"
tier_file="$(mktemp)"

# Use the trusted HEAD_SHA, pinned to this run's head repo: a fork can reuse a victim's SHA.
pr="$(gh api "repos/$REPO/commits/$HEAD_SHA/pulls" \
  --jq ".[] | select(.head.repo.full_name == env.HEAD_REPO) | .number")"
pr=${pr%%$'\n'*}
if [[ ! "$pr" =~ ^[0-9]+$ ]]; then
  echo "::warning::no PR resolves to head $HEAD_SHA; skipping the review-advisory comment."
  exit 0
fi

# The untrusted PR body feeds ONLY the renderer's strict Risk-tier regex.
gh api "repos/$REPO/pulls/$pr" --jq '.body // ""' >"$pr_body"

IN_DIR="$IN_DIR" PR_BODY_FILE="$pr_body" TIER_FILE="$tier_file" \
  node "$here/pr-review-advisory.mjs" >"$body"
tier="$(<"$tier_file")"

# Enum gate: this check stops hostile input from steering the label API calls.
if [[ ! "$tier" =~ ^(high|medium|low)$ ]]; then
  echo "::error::renderer produced a non-enum tier '$tier'" >&2
  exit 1
fi
want="risk:$tier"

case "$tier" in
high) color="b60205" ;;
medium) color="d93f0b" ;;
*) color="0e8a16" ;;
esac
if ! gh api "repos/$REPO/labels/$want" >/dev/null 2>&1; then
  gh api -X POST "repos/$REPO/labels" -f name="$want" -f color="$color" \
    -f description="Review-advisory risk tier (max of declared and path heuristic)" >/dev/null
fi

current="$(gh api "repos/$REPO/issues/$pr/labels" --jq '.[].name')"
for cand in risk:high risk:medium risk:low; do
  [[ "$cand" != "$want" ]] || continue
  if grep -qxF "$cand" <<<"$current"; then
    gh api -X DELETE "repos/$REPO/issues/$pr/labels/$cand" >/dev/null
  fi
done
if ! grep -qxF "$want" <<<"$current"; then
  gh api -X POST "repos/$REPO/issues/$pr/labels" -f "labels[]=$want" >/dev/null
fi

cat "$body" >>"${GITHUB_STEP_SUMMARY:?GITHUB_STEP_SUMMARY required}"
