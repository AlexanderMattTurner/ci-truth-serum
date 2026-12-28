#!/usr/bin/env bash
# Collect open security alerts (Dependabot, code scanning, secret scanning,
# pnpm audit, Socket.dev) into one Markdown report at $REPORT_PATH. Export its
# first 50KB as SECURITY_REPORT to $GITHUB_ENV.
#
# Inputs (env):
#   GH_TOKEN       GitHub token. Dependabot and secret APIs need security_events scope.
#   REPO           owner/repo.
#   GITHUB_ENV     Path to GitHub Actions env file (optional outside CI).
#   REPORT_PATH    Output report file (default: /tmp/security-report.md).

# The --jq arguments are literal jq, so the shell must not expand them.
# shellcheck disable=SC2016

set -uo pipefail

: "${GH_TOKEN:?GH_TOKEN must be set}"
: "${REPO:?REPO must be set (owner/repo)}"
GITHUB_ENV="${GITHUB_ENV:-/dev/null}"
REPORT_PATH="${REPORT_PATH:-/tmp/security-report.md}"

# Append a heading and a `gh api` result to the report.
# echo-fallback-ok: one failed source must not stop the report. The fallback text
# names the failure, so the reader sees "no signal", not "no alerts".
gh_api_section() {
  local heading="$1" endpoint="$2" jq_expr="$3" fallback="$4"
  {
    echo ""
    echo "$heading"
  } >>"$REPORT_PATH"
  # echo-fallback-ok: best-effort section, as above.
  gh api "$endpoint" \
    | jq --arg repo "$REPO" -r "$jq_expr" \
    >>"$REPORT_PATH" 2>&1 || echo "$fallback" >>"$REPORT_PATH"
}

echo "## Dependabot Alerts" >"$REPORT_PATH"
# echo-fallback-ok: best-effort section, as in gh_api_section.
gh api "repos/${REPO}/dependabot/alerts?state=open&per_page=100" \
  | jq --arg repo "$REPO" -r \
    '.[] | "- **\(.security_advisory.severity | ascii_upcase)**: [\(.security_advisory.summary)](https://github.com/\($repo)/security/dependabot/\(.number)) in `\(.dependency.package.name)` (\(.dependency.package.ecosystem))"' \
  >>"$REPORT_PATH" 2>&1 || echo "_Could not fetch Dependabot alerts (check repo permissions)._" >>"$REPORT_PATH"

gh_api_section \
  "## Code Scanning Alerts" \
  "repos/${REPO}/code-scanning/alerts?state=open&per_page=100" \
  '.[] | "- **\(.rule.severity // .rule.security_severity_level | ascii_upcase)**: [\(.rule.description)](https://github.com/\($repo)/security/code-scanning/\(.number)) at `\(.most_recent_instance.location.path):\(.most_recent_instance.location.start_line)`"' \
  "_No code scanning alerts or code scanning not enabled._"

gh_api_section \
  "## Secret Scanning Alerts" \
  "repos/${REPO}/secret-scanning/alerts?state=open&per_page=100" \
  '.[] | "- **\(.state | ascii_upcase)**: \(.secret_type_display_name) — [Alert #\(.number)](https://github.com/\($repo)/security/secret-scanning/\(.number))"' \
  "_No secret scanning alerts or secret scanning not enabled._"

{
  echo ""
  echo "## pnpm audit"
} >>"$REPORT_PATH"
# Without a Node project, setup-base-env does not install pnpm.
if [[ -f package.json ]]; then
  # awk reads to EOF; `head -100` can SIGPIPE the writer (exit 141).
  pnpm_output=$(pnpm audit 2>&1)
  pnpm_rc=$?
  printf '%s\n' "$pnpm_output" | awk 'NR <= 100' >>"$REPORT_PATH" # stderr-merge-ok: copied verbatim into the report; never parsed
  # Exit 0 = clean, 1 = vulnerabilities, higher = error.
  # echo-fallback-ok: the report prose STATES the error, and no code parses it.
  [[ "${pnpm_rc:-0}" -le 1 ]] || echo "_pnpm audit encountered an error (exit code $pnpm_rc); output above may be incomplete._" >>"$REPORT_PATH"
else
  echo "_Skipped: no package.json (not a Node project)._" >>"$REPORT_PATH"
fi

{
  echo ""
  echo "## Socket.dev Alerts"
} >>"$REPORT_PATH"

# If Socket renames "socket-security[bot]", this finds nothing.
socket_found=false
socket_tmp=$(mktemp)
pr_list_tmp=$(mktemp)
pr_list_err=$(mktemp)
trap 'rm -f "$socket_tmp" "$pr_list_tmp" "$pr_list_err"' EXIT

# A failed PR-list fetch must say "could not fetch", not "no alerts found".
if gh api "repos/${REPO}/pulls?state=open&per_page=5" --jq '.[].number' \
  >"$pr_list_tmp" 2>"$pr_list_err"; then
  while IFS= read -r pr_num; do
    [[ -n "$pr_num" ]] || continue
    # A temp file keeps the trailing newlines that $(...) strips.
    if ! gh api "repos/${REPO}/issues/${pr_num}/comments?per_page=30" \
      --jq '.[] | select(.user.login == "socket-security[bot]") | .body' \
      >"$socket_tmp" 2>/dev/null; then
      # One failed PR fetch must not stop the report. Empty the file, so the
      # last PR's comments do not leak.
      : >"$socket_tmp"
    fi
    if [[ -s "$socket_tmp" ]]; then
      socket_found=true
      {
        echo "### PR #${pr_num}"
        cat "$socket_tmp"
        echo ""
      } >>"$REPORT_PATH"
    fi
  done <"$pr_list_tmp"
  if [[ "$socket_found" = "false" ]]; then
    echo "_No Socket.dev alerts found in recent open PRs._" >>"$REPORT_PATH"
  fi
else
  echo "_Could not fetch open PRs for Socket.dev scan (check repo permissions)._" >>"$REPORT_PATH"
fi

cat "$REPORT_PATH"

# A random sentinel blocks delimiter injection: report content (advisories, bot
# comments) can hold a static sentinel and inject env vars.
if [[ -r /proc/sys/kernel/random/uuid ]]; then
  report_sentinel="REPORT_EOF_$(cat /proc/sys/kernel/random/uuid)"
elif command -v uuidgen >/dev/null 2>&1; then
  report_sentinel="REPORT_EOF_$(uuidgen)"
else
  report_sentinel="REPORT_EOF_$$_${RANDOM}_${RANDOM}"
fi
report_size=$(wc -c <"$REPORT_PATH" | tr -d '[:space:]')
if [[ "$report_size" -gt 50000 ]]; then
  echo "::warning::Security report is ${report_size} bytes; truncating to 50 KB for \$GITHUB_ENV. Full report is at $REPORT_PATH on the runner."
fi
{
  echo "SECURITY_REPORT<<${report_sentinel}"
  head -c 50000 "$REPORT_PATH"
  echo ""
  echo "${report_sentinel}"
} >>"$GITHUB_ENV"
