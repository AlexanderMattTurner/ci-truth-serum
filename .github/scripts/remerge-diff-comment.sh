#!/usr/bin/env bash
# Post the remerge-diff report as a sticky PR comment: PATCH the marked comment
# if it exists, else POST one. An empty report (no hand-authored resolution
# deltas on the current head) PATCHes an earlier comment to say so. This keeps
# the record, and the comment does not claim a delta that is gone.
#
# The marker comes from the trusted renderer module, not the report body, so
# PR content cannot widen the match. Env: GH_TOKEN, REPO, PR_NUMBER, REPORT_FILE.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
marker="$(python3 -c 'import runpy; print(runpy.run_path("'"$here"'/remerge-diff-report.py")["MARKER"])')"

# A separate line keeps a list failure apart from "no comment", which would
# POST a duplicate.
comments=$(gh api --paginate "repos/$REPO/issues/$PR_NUMBER/comments" \
  --jq ".[] | select(.body | startswith(\"$marker\")) | .id")
existing=${comments%%$'\n'*}

if [[ ! -s "$REPORT_FILE" ]]; then
  [[ -n "$existing" ]] || exit 0
  printf '%s\n%s\n' "$marker" \
    "## Hand-authored merge-resolution deltas: none on the current head." \
    >"$REPORT_FILE"
fi

if [[ -n "$existing" ]]; then
  gh api -X PATCH "repos/$REPO/issues/comments/$existing" -F body=@"$REPORT_FILE" >/dev/null
else
  gh api -X POST "repos/$REPO/issues/$PR_NUMBER/comments" -F body=@"$REPORT_FILE" >/dev/null
fi
