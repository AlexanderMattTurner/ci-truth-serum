#!/usr/bin/env bash
# Send a phone alert through ntfy when a build or publish workflow fails.
# The notify-ntfy composite action calls this script.
#
# An unset topic or a failed delivery exits 0: the workflow already failed,
# and the notifier must not add a second red. Each of these paths writes a
# `::warning::` annotation, so the run summary shows that nobody got the alert.
set -euo pipefail

topic="${NTFY_TOPIC:-}"
if [[ -z "$topic" ]]; then
  echo "::warning title=ntfy is not configured::GH_NTFY_SUBJECT is unset, so this failure notified nobody."
  exit 0
fi

base_url="${NTFY_BASE_URL:-}"
[[ -z "$base_url" ]] && base_url="https://ntfy.sh"
base_url="${base_url%/}"

message="${NTFY_MESSAGE:-A build or publish workflow failed.}"

# ntfy reads metadata from HTTP headers, which hold one line each. Replace the
# newlines, so a title or tag cannot break the request or add a header.
sanitize_header() {
  printf '%s' "$1" | tr '\n\r' '  '
}

curl_args=(
  --silent --show-error --fail
  --max-time 20
  --retry 3 --retry-delay 2 --retry-connrefused
  -H "Title: $(sanitize_header "${NTFY_TITLE:-Workflow failed}")"
  -H "Priority: ${NTFY_PRIORITY:-5}"
  -H "Tags: $(sanitize_header "${NTFY_TAGS:-rotating_light}")"
)
click="${NTFY_CLICK:-}"
[[ -n "$click" ]] && curl_args+=(-H "Click: $(sanitize_header "$click")")
curl_args+=(-d "$message" "${base_url}/${topic}")

# The topic is a secret, so the log lines never print it.
if curl "${curl_args[@]}"; then
  echo "notify-ntfy: notification sent to ${base_url}/<topic>."
else
  rc=$?
  echo "::warning title=ntfy delivery failed::curl exited ${rc} for ${base_url}/<topic>, so this failure notified nobody."
fi
exit 0
