#!/usr/bin/env bash
# On a push, `github.event.before` can be all zeros or lost.

# True iff the range is diffable. On false, the caller MUST run everything.
# The underscore locals avoid SC2153.
decide_range_usable() {
  local _base="$1" _head="$2"
  [[ -n "$_base" && -n "$_head" ]] || return 1
  [[ ! "$_base" =~ ^0+$ ]] || return 1
  git cat-file -e "${_base}^{commit}" 2>/dev/null || return 1
  git cat-file -e "${_head}^{commit}" 2>/dev/null || return 1
}

# Echo the base to diff FROM. merge_group.base_sha is the PREVIOUS QUEUE ENTRY, so use the
# merge base with origin/<base_ref> (fetch-depth: 0). With no ref, echo NOTHING.
decide_diff_base() {
  local _payload_base="$1" _ref _branch
  [[ "${GITHUB_EVENT_NAME:-}" == merge_group ]] || {
    printf '%s\n' "$_payload_base"
    return 0
  }
  _ref="$(jq -r '.merge_group.base_ref // empty' "${GITHUB_EVENT_PATH:-/dev/null}" 2>/dev/null)" || _ref=""
  _branch="${_ref#refs/heads/}"
  [[ -n "$_branch" ]] || {
    echo "::warning::decide: the merge_group payload named no base_ref — the batch range is left unresolved" >&2
    return 0
  }
  git merge-base "refs/remotes/origin/${_branch}" HEAD 2>/dev/null || {
    echo "::warning::decide: no merge base against refs/remotes/origin/${_branch} in this checkout — the batch range is left unresolved" >&2
    return 0
  }
}

# True iff the caller opted in AND the PR is a draft. Call this AFTER decide_range_usable,
# so an undiffable range runs everything. A caller that defers MUST emit each output a later
# job reads: an unwritten output reads as "", not `false`.
decide_draft_skip() {
  [[ "${SKIP_ON_DRAFT:-false}" == true ]] || return 1
  # Empty off the pull_request path, so merge_group never defers.
  [[ -n "${IS_DRAFT:-}" ]] || return 1
  if [[ "$IS_DRAFT" == true ]]; then
    return 0
  fi
  decide_pr_is_draft_now
}

# True iff the API says the PR is a draft NOW (the ready-PR cap converts it late).
# Each doubt returns false, so the gate RUNS.
decide_pr_is_draft_now() {
  local _token="${GH_TOKEN:-${GITHUB_TOKEN:-}}" _number _live _cache
  [[ -n "$_token" && -n "${GITHUB_REPOSITORY:-}" && -f "${GITHUB_EVENT_PATH:-}" ]] || {
    echo "::warning::decide: no token or event payload to re-read the live draft state; using the event's own flag"
    return 1
  }
  _number="$(jq -r '.pull_request.number // empty' "$GITHUB_EVENT_PATH")" || return 1
  [[ -n "$_number" ]] || return 1
  # Cache only in job-private RUNNER_TEMP: a planted `true` in /tmp skips the gates.
  _cache="${RUNNER_TEMP:-}/decide-draft-state-${_number}"
  if [[ -n "${RUNNER_TEMP:-}" && -r "$_cache" ]]; then
    [[ "$(cat "$_cache")" == true ]]
    return
  fi
  if ! _live="$(GH_TOKEN="$_token" gh api "repos/${GITHUB_REPOSITORY}/pulls/${_number}" --jq '.draft' 2>/dev/null)"; then
    echo "::warning::decide: could not read the live draft state of PR #${_number}; using the event's own flag"
    return 1
  fi
  if [[ -n "${RUNNER_TEMP:-}" ]]; then
    printf '%s\n' "$_live" >"$_cache"
  fi
  [[ "$_live" == true ]]
}
