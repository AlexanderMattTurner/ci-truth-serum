# shellcheck shell=bash
# One /v1/messages call, tried on each credential in order.
#
# `secrets.A || secrets.B` never falls back from a dead credential. Here a 401/403, or a 429
# that outlasts the retries, moves to the next credential. A 408, a 5xx or a transport
# failure retries the same credential. Any other 4xx exits at once, because every
# credential would reject the same request.
#
# Contract: sourced into set -euo pipefail callers; do not re-set shell options. Source
# lib/retry.bash first.

# Subscription tokens only: no metered fallback.
# shellcheck source=.github/scripts/lib/claude-oauth-ladder.bash
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/claude-oauth-ladder.bash"

# anthropic_auth_headers CRED: set AUTH_HEADERS, AUTH_MODE and AUTH_METERED. An sk-ant-oat
# token is OAuth (Bearer, not metered); anything else is a metered API key.
anthropic_auth_headers() {
  local cred="$1"
  AUTH_MODE="x-api-key (sk-ant-api)"
  AUTH_METERED=true
  AUTH_HEADERS=(-H "x-api-key: $cred" -H "anthropic-version: 2023-06-01")
  if [[ "$cred" == sk-ant-oat* ]]; then
    AUTH_MODE="Bearer + oauth beta (sk-ant-oat)"
    AUTH_METERED=false
    AUTH_HEADERS=(
      -H "authorization: Bearer $cred"
      -H "anthropic-beta: oauth-2025-04-20"
      -H "anthropic-version: 2023-06-01"
    )
  fi
}

_anthropic_report_failure() {
  local code="$1" msg
  echo "Claude API call failed (HTTP $code) using auth mode: $AUTH_MODE" >&2
  msg=$(jq -r '.error.message // empty' "$_ANTHROPIC_RESPONSE_FILE" 2>/dev/null || true) # allow-exit-suppress: a non-Anthropic-shaped body fails to parse, and the caller already falls back to the raw body below
  if [[ -n "$msg" ]]; then
    echo "API error: $msg" >&2
  else
    echo "API response body:" >&2
    head -c 2000 "$_ANTHROPIC_RESPONSE_FILE" >&2
    echo >&2
  fi
}

# One POST; _ANTHROPIC_CRED_REJECTED=true moves to the next credential.
# invoked via retry_cmd's "$@" dispatch
_anthropic_post() {
  # A rejected credential leaves retry_cmd's loop here.
  [[ "$_ANTHROPIC_CRED_REJECTED" == "true" ]] && return 1
  local code
  # pin-exempt: Anthropic API JSON response, parsed by jq — never executed/extracted; curl-retry-ok: the caller's ladder owns the retry budget for this POST. --retry-all-errors would widen curl's set past that budget; echo-fallback-ok: "000" is the transport-failure code, which the `*)` arm below retries on this rung
  code=$(curl -s -o "$_ANTHROPIC_RESPONSE_FILE" -w "%{http_code}" \
    --max-time 30 --retry 3 --retry-delay 2 https://api.anthropic.com/v1/messages \
    -H "Content-Type: application/json" \
    "${AUTH_HEADERS[@]}" \
    -d "$_ANTHROPIC_REQUEST_BODY" || echo "000")
  [[ "$code" == "200" ]] && return 0
  _anthropic_report_failure "$code"
  _ANTHROPIC_HTTP_CODE="$code"
  # Reset per attempt: a 429 then a 5xx is not over quota.
  _ANTHROPIC_RATE_LIMITED=false
  case "$code" in
  401 | 403)
    _ANTHROPIC_CRED_REJECTED=true
    ;;
  429) _ANTHROPIC_RATE_LIMITED=true ;;
  408) ;;
  4??)
    echo "Error: Claude API rejected the request (HTTP $code); not retrying — see the reason above." >&2
    exit 1
    ;;
  *) ;;
  esac
  return 1
}

# anthropic_messages BODY RESPONSE_FILE: 0 on HTTP 200, else exit.
anthropic_messages() {
  _ANTHROPIC_REQUEST_BODY="$1"
  _ANTHROPIC_RESPONSE_FILE="$2"
  local -a ladder
  mapfile -t ladder < <(claude_oauth_ladder)
  [[ ${#ladder[@]} -gt 0 ]] || {
    echo "Error: no Anthropic credential is configured. Set one of: ${CLAUDE_OAUTH_LADDER_VARS[*]}." >&2
    exit 1
  }
  local cred rung=0
  for cred in "${ladder[@]}"; do
    rung=$((rung + 1))
    anthropic_auth_headers "$cred"
    # Nothing else in the log ties a bill to this run.
    if [[ "$AUTH_METERED" == "true" ]]; then
      echo "::warning::Credential ${rung}/${#ladder[@]} is a metered Anthropic API key, not a subscription token; this run bills real credits." >&2
    fi
    _ANTHROPIC_CRED_REJECTED=false
    _ANTHROPIC_RATE_LIMITED=false
    _ANTHROPIC_HTTP_CODE=""
    retry_cmd 3 2 _anthropic_post && return 0
    if [[ "$_ANTHROPIC_CRED_REJECTED" == "true" ]]; then
      echo "Credential ${rung}/${#ladder[@]} was rejected (HTTP ${_ANTHROPIC_HTTP_CODE}); trying the next one." >&2
      continue
    fi
    if [[ "$_ANTHROPIC_RATE_LIMITED" == "true" ]]; then
      echo "Credential ${rung}/${#ladder[@]} is still rate-limited after 3 attempts; trying the next one." >&2
      continue
    fi
    echo "Error: Claude API unreachable after 3 transient-failure attempts; see the reasons above." >&2
    exit 1
  done
  echo "Error: every configured Anthropic credential (${#ladder[@]}) was rejected or rate-limited; see the reasons above." >&2
  exit 1
}
