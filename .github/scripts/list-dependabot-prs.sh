#!/usr/bin/env bash
# Emit a multi-line GITHUB_ENV variable (DEPENDABOT_PRS) describing open
# dependabot PRs so a downstream "triage" step can subsume them.
#
# Inputs (env):
#   GH_TOKEN       GitHub token for `gh`
#   GITHUB_ENV     Path to GitHub Actions env file (optional outside CI)

set -euo pipefail

: "${GH_TOKEN:?GH_TOKEN must be set}"
GITHUB_ENV="${GITHUB_ENV:-/dev/null}"

if [[ -r /proc/sys/kernel/random/uuid ]]; then
  sentinel="PR_EOF_$(cat /proc/sys/kernel/random/uuid)"
elif command -v uuidgen >/dev/null 2>&1; then
  sentinel="PR_EOF_$(uuidgen)"
else
  sentinel="PR_EOF_$$_${RANDOM}_${RANDOM}"
fi
# A swallowed failure gives Claude an empty list, and the "subsume" step then
# closes zero PRs and reports success. So a failure here stops the script.
listing=$(gh pr list \
  --state open \
  --search "author:app/dependabot" \
  --json number,title,headRefName,headRefOid,url \
  --jq '.[] | "- #\(.number) [\(.headRefName)@\(.headRefOid[0:7])] \(.title) — \(.url)"')

{
  echo "DEPENDABOT_PRS<<${sentinel}"
  printf '%s\n' "${listing}"
  echo "${sentinel}"
} >>"$GITHUB_ENV"
