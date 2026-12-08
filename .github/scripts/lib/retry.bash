# shellcheck shell=bash
# retry.bash — shared exponential-backoff retry helper.
# Contract: sourced into strict-mode (set -euo pipefail) callers; do not re-set shell options.

# retry_cmd MAX INITIAL_DELAY COMMAND...
# Runs COMMAND up to MAX (>= 1) times; the delay starts at INITIAL_DELAY and doubles.
# Returns 0 on the first success, 1 if all fail; the caller writes the final error.
# Both numbers must be integers, or the `$(( ))` arithmetic aborts a set -e caller.
retry_cmd() {
  local max="$1" delay="$2" attempt=1
  [[ "$max" =~ ^[0-9]+$ ]] || {
    printf 'retry_cmd: MAX must be a non-negative integer, got %q\n' "$max" >&2
    return 2
  }
  # MAX=0 would return 1 and never run COMMAND.
  [[ "$max" =~ ^[1-9][0-9]*$ ]] || {
    printf 'retry_cmd: MAX must be at least 1, got %q\n' "$max" >&2
    return 2
  }
  [[ "$delay" =~ ^[0-9]+$ ]] || {
    printf 'retry_cmd: INITIAL_DELAY must be a non-negative integer, got %q\n' "$delay" >&2
    return 2
  }
  shift 2
  # retry-loop-ok: this IS the retry primitive the check steers callers toward, so it must implement the attempt-and-sleep loop it replaces everywhere else.
  while [[ "$attempt" -le "$max" ]]; do
    "$@" && return 0
    if [[ "$attempt" -lt "$max" ]]; then
      printf 'attempt %d/%d failed; retrying in %ds...\n' "$attempt" "$max" "$delay" >&2
      sleep "$delay"
      delay=$((delay * 2))
    fi
    attempt=$((attempt + 1))
  done
  return 1
}
