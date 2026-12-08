#!/usr/bin/env bash
# Exponential-backoff retry for CI network steps. Source it, then call
# `retry <cmd> [args…]` or `retry_stdout <cmd> [args…]`. Env per call site:
#   RETRY_MAX         attempts (default 5)
#   RETRY_BASE_DELAY  first delay in seconds, doubled each time (default 2)
# It sets no shell options. An `&&` list keeps a failed attempt from tripping `-e`.

[[ -n "${_LIB_CI_RETRY_SOURCED:-}" ]] && return 0
_LIB_CI_RETRY_SOURCED=1

# retry: return 0 on success, 1 when all attempts fail. In a command substitution use
# retry_stdout: a failed attempt can print an HTTP error body (no-captured-plain-retry).
retry() {
  _ci_retry_loop stream "$@"
}

# retry_stdout: print only the successful attempt's stdout. It buffers the output.
retry_stdout() {
  _ci_retry_loop capture "$@"
}

_ci_retry_loop() {
  local mode="$1" out
  shift
  local -i attempt=1 max="${RETRY_MAX:-5}" delay="${RETRY_BASE_DELAY:-2}"
  while true; do
    if [[ "$mode" == capture ]]; then
      out="$("$@")" && break
    else
      "$@" && break
    fi
    if ((attempt >= max)); then
      echo "ci-retry: '$*' still failing after ${max} attempts — giving up" >&2
      return 1
    fi
    echo "ci-retry: '$*' failed (attempt ${attempt}/${max}); retrying in ${delay}s" >&2
    sleep "$delay"
    attempt+=1
    delay=$((delay * 2))
  done
  if [[ "$mode" == capture ]]; then
    printf '%s\n' "$out"
  fi
}
