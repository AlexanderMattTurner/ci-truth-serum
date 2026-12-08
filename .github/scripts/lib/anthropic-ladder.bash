# shellcheck shell=bash
# anthropic-ladder.bash: one /v1/messages call, walked across an ordered credential ladder.
#
# A GitHub expression `${{ secrets.A || secrets.B }}` is not a ladder. `||` picks the first
# NON-EMPTY value, so it never falls back from an expired, revoked or over-cap credential.
# That one credential then takes down every direct-API caller.
#
# Here the API's own answer decides the fallback. A rung is abandoned when the verdict is
# about the CREDENTIAL: an HTTP 401/403, or a 429 that outlasts the rung's own retries.
# 408, 5xx and transport failures retry on the SAME credential. Any other 4xx fails the
# run at once, because every rung would reject the same request. An exhausted ladder fails
# loud. So the walk changes only WHO answers, never WHAT the answer is.
#
# Contract: sourced into strict-mode (set -euo pipefail) callers; do not re-set shell
# options. Source .github/scripts/lib/retry.bash first.

# The ladder, in attempt order: the subscription tokens of the Claude workflows, and nothing
# else. Each draws on a flat-rate plan, so no call here bills per-token credits. An
# exhausted ladder fails loud, because a metered charge is not an acceptable fallback.
# shellcheck source=.github/scripts/lib/claude-oauth-ladder.bash
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/claude-oauth-ladder.bash"

# anthropic_auth_headers CRED: the header set for ONE credential, into AUTH_HEADERS.
# AUTH_MODE names the scheme for the log, and AUTH_METERED says whether it bills per token.
# A subscription OAuth token (sk-ant-oat…) uses Bearer and the oauth beta header; anything
# else is an API key (x-api-key), and metered. Callers read AUTH_METERED, not the prefix.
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

# Log the reason for a non-200: the auth mode, plus the API's error message or the raw
# body. The credential never appears in the response.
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

# One POST on the current credential. _ANTHROPIC_CRED_REJECTED=true tells the caller to
# step to the next rung.
# invoked via retry_cmd's "$@" dispatch
_anthropic_post() {
  # A rejected rung is not attempted again: 401/403 is deterministic for a credential.
  # retry_cmd owns the attempt loop, so this guard is how a rejection leaves it early.
  [[ "$_ANTHROPIC_CRED_REJECTED" == "true" ]] && return 1
  local code
  # pin-exempt: Anthropic API JSON response, parsed by jq — never executed/extracted; curl-retry-ok: the caller's ladder owns the retry budget for this POST. --retry-all-errors would widen curl's own set past what that ladder accounts for; echo-fallback-ok: "000" is the case analysis's own transport-failure code — the `*)` arm below retries it on this rung, exactly as a 5xx
  code=$(curl -s -o "$_ANTHROPIC_RESPONSE_FILE" -w "%{http_code}" \
    --max-time 30 --retry 3 --retry-delay 2 https://api.anthropic.com/v1/messages \
    -H "Content-Type: application/json" \
    "${AUTH_HEADERS[@]}" \
    -d "$_ANTHROPIC_REQUEST_BODY" || echo "000")
  [[ "$code" == "200" ]] && return 0
  _anthropic_report_failure "$code"
  _ANTHROPIC_HTTP_CODE="$code"
  # Reset on each attempt, so the caller reads the LAST attempt's verdict: a 429 and then
  # a 5xx is not a rung over quota.
  _ANTHROPIC_RATE_LIMITED=false
  case "$code" in
  # The credential's own verdict: a bad, revoked or over-cap token. The next rung may
  # answer, so this failure must NOT end the run.
  401 | 403)
    _ANTHROPIC_CRED_REJECTED=true
    ;;
  # A rate limit is transient FIRST and credential-scoped SECOND. This rung's backoff can
  # outlast a short burst. A rung that spends its whole budget on 429 is a token over its
  # quota, so the caller walks past it to the remaining credentials.
  429) _ANTHROPIC_RATE_LIMITED=true ;;
  # A timeout is transient and says nothing about the credential: retry here,
  # and do not step a rung on it.
  408) ;;
  # Any other client error is about the REQUEST, such as a malformed body or an unknown
  # model, and every rung would reject it. retry_cmd runs in the caller's shell, so exit
  # ends the run.
  4??)
    echo "Error: Claude API rejected the request (HTTP $code); not retrying — see the reason above." >&2
    exit 1
    ;;
  # 5xx and a transport failure (curl's own 000) are transient by definition:
  # retry on this rung.
  *) ;;
  esac
  return 1
}

# anthropic_messages REQUEST_BODY RESPONSE_FILE: POST one /v1/messages request, walking the
# ladder until a credential answers, with the body in RESPONSE_FILE. Returns 0 on HTTP 200;
# every other outcome exits the run loudly.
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
    # Every rung is a subscription slot, so this warning fires only for a metered API key
    # set under one of those names. Nothing else in the log would tie a bill to this run.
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
