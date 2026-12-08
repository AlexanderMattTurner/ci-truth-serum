# shellcheck shell=bash
# release-model-call.bash — shared Anthropic-call plumbing for the two release
# scripts (release-readiness.sh and release-prep.sh).
# Contract: sourced into strict-mode (set -euo pipefail) callers; do not re-set
# shell options.
#
# Both scripts ask a model one small question: "does this merit a release", or "is this
# bump minor or patch". One credential would be a single point of failure: at its usage
# cap, no release is cut. So anthropic_call walks a LADDER of credentials. Both callers
# push a release commit, so each fails loud with the per-rung reasons when every rung is dead.
#
# This file is sourced, not executed: it defines functions and sets no state.

# Per-rung retry budget. A rung gets ANTHROPIC_MAX_ATTEMPTS tries for a retryable status
# (transport error, 408/429/5xx), ANTHROPIC_RETRY_DELAY apart. A terminal status goes
# straight to the next rung. A test overrides both to skip the sleeps.
ANTHROPIC_MAX_ATTEMPTS="${ANTHROPIC_MAX_ATTEMPTS:-3}"
ANTHROPIC_RETRY_DELAY="${ANTHROPIC_RETRY_DELAY:-2}"
ANTHROPIC_API_URL="${ANTHROPIC_API_URL:-https://api.anthropic.com/v1/messages}"

# The credential env vars to try, in order: the subscription tokens, then the metered key,
# which bills. The ladder skips an unset or empty rung.
# shellcheck source=../../.github/scripts/lib/claude-oauth-ladder.bash
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../../.github/scripts/lib/claude-oauth-ladder.bash"
RELEASE_CREDENTIAL_ORDER=("${CLAUDE_OAUTH_LADDER_VARS[@]}" ANTHROPIC_API_KEY)

# release_credential_ladder — print the NAME of every non-empty credential env
# var, one per line, in ladder order. Names only: a value never leaves this file.
release_credential_ladder() {
  local name
  for name in "${RELEASE_CREDENTIAL_ORDER[@]}"; do
    [[ -n "${!name:-}" ]] && printf '%s\n' "$name"
  done
  return 0
}

# auth_headers_for CREDENTIAL — set the AUTH_HEADERS array to the curl arguments for that
# credential. API keys (sk-ant-api…) use x-api-key. OAuth tokens (sk-ant-oat…) use Bearer
# plus the oauth beta header. An array keeps a credential of arbitrary bytes as one curl
# argument, where a delimited round-trip could split it and send a truncated secret.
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

# _anthropic_status REQUEST_BODY RESPONSE_FILE — one POST; prints the HTTP status.
# A curl transport error maps to the sentinel 000, a retryable status like any 5xx.
_anthropic_status() {
  # Truncate first. On a transport failure curl writes nothing, so the PREVIOUS rung's error
  # body would appear under this credential's name in the log.
  : >"$2"
  # pin-exempt: Anthropic API JSON response, parsed by jq — never executed/extracted
  # curl-retry-ok: the caller's ladder owns the retry budget for this POST. --retry-all-errors would widen curl's own set past what that ladder accounts for
  curl -s -o "$2" -w "%{http_code}" \
    --max-time 30 --retry 3 --retry-delay 2 "$ANTHROPIC_API_URL" \
    -H "Content-Type: application/json" \
    "${AUTH_HEADERS[@]}" \
    -d "$1" || echo "000" # echo-fallback-ok: a curl transport error maps to the sentinel 000, which is reported and retried/laddered — never a value fed to a decision
}

# _is_terminal_status CODE — true when retrying this credential is pointless.
#
# A 400/401/403 fails the same way on every retry: a malformed request, a bad key, or an
# account over its usage cap. Every other non-200 (000, 408, 429, 5xx) can succeed on retry.
_is_terminal_status() {
  [[ "$1" == "400" || "$1" == "401" || "$1" == "403" ]]
}

# anthropic_call REQUEST_BODY RESPONSE_FILE — POST to the Messages API, walking
# the credential ladder. Returns 0 with the 200 body in RESPONSE_FILE, or 1 when
# every rung is exhausted. Both callers then fail, because each pushes a release
# commit that nobody reviews.
anthropic_call() {
  local request_body="$1" response_file="$2"
  local name credential code attempt rungs=0
  while IFS= read -r name; do
    rungs=$((rungs + 1))
    credential="${!name:-}"
    auth_headers_for "$credential"
    # retry-loop-ok: early-exits on a terminal status (400/401/403) before the attempt budget is spent; retry_cmd has no early-exit hook and would burn sleeps on a credential that cannot succeed on retry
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

# _report_rung_failure NAME CODE RESPONSE_FILE — log why one rung failed.
#
# The credential NAME is safe to log, and its VALUE never is. So only the name, the status
# and the quoted API error message appear, and an exhausted cap reads as one.
_report_rung_failure() {
  local name="$1" code="$2" response_file="$3" msg
  msg=$(jq -r '.error.message // empty' "$response_file" 2>/dev/null || true) # allow-double-swallow: best-effort parse of an API error body; a non-JSON body falls through to the generic line below # allow-exit-suppress: same reason — a non-JSON body fails to parse, and the caller already falls back to the generic line below
  if [[ -n "$msg" ]]; then
    echo "Credential $name rejected (HTTP $code): $msg" >&2
  else
    echo "Credential $name failed (HTTP $code); response body was not Anthropic-shaped." >&2
  fi
}
