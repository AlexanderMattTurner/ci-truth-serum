# shellcheck shell=bash
# Shared Anthropic-call code for release-readiness.sh and release-prep.sh.
# Sourced under set -euo pipefail: it sets no shell options.
#
# A LADDER of credentials: one at its usage cap must not stop every release.

ANTHROPIC_MAX_ATTEMPTS="${ANTHROPIC_MAX_ATTEMPTS:-3}"
ANTHROPIC_RETRY_DELAY="${ANTHROPIC_RETRY_DELAY:-2}"
ANTHROPIC_API_URL="${ANTHROPIC_API_URL:-https://api.anthropic.com/v1/messages}"

# Subscription tokens first; the metered key bills.
# shellcheck source=../../.github/scripts/lib/claude-oauth-ladder.bash
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../../.github/scripts/lib/claude-oauth-ladder.bash"
RELEASE_CREDENTIAL_ORDER=("${CLAUDE_OAUTH_LADDER_VARS[@]}" ANTHROPIC_API_KEY)

# release_credential_ladder — print each set credential NAME, in ladder order.
release_credential_ladder() {
  local name
  for name in "${RELEASE_CREDENTIAL_ORDER[@]}"; do
    [[ -n "${!name:-}" ]] && printf '%s\n' "$name"
  done
  return 0
}

# auth_headers_for CREDENTIAL — set AUTH_HEADERS. An array keeps the secret one curl argument.
auth_headers_for() {
  local credential="$1"
  if [[ "$credential" == sk-ant-oat* ]]; then
    AUTH_HEADERS=(
      -H "authorization: Bearer $credential"
      -H "anthropic-beta: oauth-2025-04-20"
      -H "anthropic-version: 2023-06-01"
    )
    return 0
  fi
  AUTH_HEADERS=(
    -H "x-api-key: $credential"
    -H "anthropic-version: 2023-06-01"
  )
}

# _anthropic_status REQUEST_BODY RESPONSE_FILE — one POST; print the HTTP status.
_anthropic_status() {
  # Truncate first, or a transport failure logs the previous rung's error body.
  : >"$2"
  # pin-exempt: Anthropic API JSON response, parsed by jq — never executed/extracted
  # curl-retry-ok: the caller's ladder owns the retry budget for this POST. --retry-all-errors would widen curl's own set past what that ladder accounts for
  curl -s -o "$2" -w "%{http_code}" \
    --max-time 30 --retry 3 --retry-delay 2 "$ANTHROPIC_API_URL" \
    -H "Content-Type: application/json" \
    "${AUTH_HEADERS[@]}" \
    -d "$1" || echo "000" # echo-fallback-ok: a curl transport error maps to the sentinel 000, which is reported and retried/laddered — never a value fed to a decision
}

# _is_terminal_status CODE — true when a retry cannot help.
_is_terminal_status() {
  [[ "$1" == "400" || "$1" == "401" || "$1" == "403" ]]
}

# anthropic_call REQUEST_BODY RESPONSE_FILE — 0 with the 200 body in RESPONSE_FILE;
# 1 when every rung fails.
anthropic_call() {
  local request_body="$1" response_file="$2"
  local name credential code attempt rungs=0
  while IFS= read -r name; do
    rungs=$((rungs + 1))
    credential="${!name:-}"
    auth_headers_for "$credential"
    # retry-loop-ok: the loop exits early on a terminal status (400/401/403). retry_cmd cannot exit early, so it would sleep on a credential that cannot succeed.
    for ((attempt = 1; attempt <= ANTHROPIC_MAX_ATTEMPTS; attempt++)); do
      code=$(_anthropic_status "$request_body" "$response_file")
      if [[ "$code" == "200" ]]; then
        echo "Model call succeeded on credential $name." >&2
        return 0
      fi
      _report_rung_failure "$name" "$code" "$response_file"
      if _is_terminal_status "$code"; then
        echo "Credential $name is terminally rejected; moving to the next rung." >&2
        break
      fi
      if ((attempt < ANTHROPIC_MAX_ATTEMPTS)); then
        echo "Retrying credential $name (attempt $((attempt + 1)) of $ANTHROPIC_MAX_ATTEMPTS)." >&2
        sleep "$ANTHROPIC_RETRY_DELAY"
      fi
    done
  done < <(release_credential_ladder)
  if ((rungs == 0)); then
    echo "No release credential is set; every ladder rung (${RELEASE_CREDENTIAL_ORDER[*]}) is empty." >&2
  else
    echo "Every one of the $rungs configured credential rungs was rejected; see the per-rung reasons above." >&2
  fi
  return 1
}

# _report_rung_failure NAME CODE RESPONSE_FILE — log the name and status, never the value.
_report_rung_failure() {
  local name="$1" code="$2" response_file="$3" msg
  msg=$(jq -r '.error.message // empty' "$response_file" 2>/dev/null || true) # allow-double-swallow: best-effort parse of an API error body; a non-JSON body falls through to the generic line below # allow-exit-suppress: same reason — a non-JSON body fails to parse, and the caller already falls back to the generic line below
  if [[ -n "$msg" ]]; then
    echo "Credential $name rejected (HTTP $code): $msg" >&2
  else
    echo "Credential $name failed (HTTP $code); response body was not Anthropic-shaped." >&2
  fi
}
