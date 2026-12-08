# shellcheck shell=bash
# kcov-exclude: library-only; sourced, with no entry point.
# Contract: sourced into set -euo pipefail callers; do not re-set shell options.
#
# The one builder of the github.com git auth header. It goes in the env, because a token in
# a remote URL persists in .git/config.

# Return early when a second caller sources this file.
[[ -n "${_LIB_GIT_AUTH_SOURCED:-}" ]] && return 0
_LIB_GIT_AUTH_SOURCED=1

# Scoped to github.com: an unscoped key sends the token to any host.
_GIT_AUTH_HEADER_KEY='http.https://github.com/.extraheader'

# `x-access-token` is GitHub's fixed Basic-auth user for a token.
_git_auth_header_value() {
  printf 'AUTHORIZATION: basic %s' "$(printf 'x-access-token:%s' "$1" | base64 | tr -d '\n')"
}

# git_auth_header TOKEN: authenticate every later github.com git call. It RESETS
# GIT_CONFIG_*: an appended header sends two tokens, and an inherited one can reroute.
git_auth_header() {
  export GIT_CONFIG_COUNT=1
  export GIT_CONFIG_KEY_0="$_GIT_AUTH_HEADER_KEY"
  GIT_CONFIG_VALUE_0="$(_git_auth_header_value "$1")"
  export GIT_CONFIG_VALUE_0
}
