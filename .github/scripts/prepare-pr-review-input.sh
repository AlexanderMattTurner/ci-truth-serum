#!/usr/bin/env bash
# Sanitize the untrusted PR diff and metadata (sanitize-pr-input.mjs). The review
# agent reads only the sanitized files.
#
# A diff above MAX_DIFF_LINES lines skips the review with oversized=true, and the
# caller asks for a manual review.
#
# Requires: gh authenticated (GH_TOKEN/GH_REPO), node + `pnpm install` done.
# Emits to GITHUB_OUTPUT:
#   - oversized=true|false
#   - diff_lines=<n> (only when oversized)
# Writes into $PR_INPUT_DIR:
#   - diff.txt, meta.txt: sanitized diff and PR metadata (not oversized)
#   - sanitizer-report.txt: what was neutralized, never empty (not oversized)
#   - oversized-notice.txt: the manual-review notice (oversized)
set -euo pipefail

# shellcheck source=.github/scripts/lib-ci-retry.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib-ci-retry.sh"

: "${PR:?PR number required}"
: "${PR_INPUT_DIR:?PR_INPUT_DIR required}"

MAX_DIFF_LINES="${MAX_DIFF_LINES:-20000}"

mkdir -p "$PR_INPUT_DIR"
[[ -d "$PR_INPUT_DIR" ]] || {
  echo "::error::could not create ${PR_INPUT_DIR}." >&2
  exit 1
}

emit_output() {
  if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    printf '%s\n' "$1" >>"$GITHUB_OUTPUT"
  fi
}

# Keep the raw diff outside PR_INPUT_DIR, which the agent can read (--add-dir).
raw_diff="$(mktemp)"
trap 'rm -f "$raw_diff"' EXIT
# A plain `retry … >"$raw_diff"` keeps a failed attempt's error body.
raw_diff_content="$(retry_stdout gh pr diff "$PR")"
printf '%s\n' "$raw_diff_content" >"$raw_diff"

diff_lines="$(wc -l <"$raw_diff" | tr -d '[:space:]')"
if ((diff_lines > MAX_DIFF_LINES)); then
  emit_output "oversized=true"
  emit_output "diff_lines=$diff_lines"
  printf '%s\n' \
    "Automated Opus review skipped: this PR's diff is ${diff_lines} lines, over the ${MAX_DIFF_LINES}-line limit for automated review. A change this large should get a human review — please review it manually." \
    >"${PR_INPUT_DIR}/oversized-notice.txt"
  echo "diff ${diff_lines} lines exceeds MAX_DIFF_LINES=${MAX_DIFF_LINES}; skipping review" >&2
  exit 0
fi
emit_output "oversized=false"

sanitize() { node .github/scripts/sanitize-pr-input.mjs; }

sanitize <"$raw_diff" >"${PR_INPUT_DIR}/diff.txt" 2>"${PR_INPUT_DIR}/diff.report.txt"
# Capture first: a retry inside the pipe can send partial JSON.
# gh caps `files` at 100, and diff.txt has the list.
meta_json="$(retry_stdout gh pr view "$PR" --json title,body,author)"
printf '%s' "$meta_json" |
  sanitize >"${PR_INPUT_DIR}/meta.txt" 2>"${PR_INPUT_DIR}/meta.report.txt"

report="${PR_INPUT_DIR}/sanitizer-report.txt"
{
  if [[ -s "${PR_INPUT_DIR}/diff.report.txt" ]]; then
    echo "## Diff"
    cat "${PR_INPUT_DIR}/diff.report.txt"
  fi
  if [[ -s "${PR_INPUT_DIR}/meta.report.txt" ]]; then
    echo "## Metadata"
    cat "${PR_INPUT_DIR}/meta.report.txt"
  fi
} >"$report"

if [[ -s "$report" ]]; then
  echo "sanitizer neutralized injection-shaped content; see ${report}" >&2
else
  echo "(sanitizer found no injection-shaped content in the diff or metadata)" >"$report"
fi
