#!/usr/bin/env bash
# Shared by every decide script: can this checkout diff BASE_SHA…HEAD_SHA, and must this run
# defer because the PR is a draft? Sourced, never executed. On a push, `github.event.before`
# is all zeros on branch creation and can name a commit that a force-push rewrote.

# True iff the range is diffable. A caller that gets false MUST fail OPEN and run everything,
# because an undiffable range can read as "nothing changed" and green every skipped gate.
# The locals carry an underscore, so shellcheck does not read a caller's BASE/HEAD as a typo
# (SC2153).
decide_range_usable() {
  local _base="$1" _head="$2"
  [[ -n "$_base" && -n "$_head" ]] || return 1
  [[ ! "$_base" =~ ^0+$ ]] || return 1
  git cat-file -e "${_base}^{commit}" 2>/dev/null || return 1
  git cat-file -e "${_head}^{commit}" 2>/dev/null || return 1
}

# Echo the base that this event must diff FROM. Under merge-queue batching, GitHub sets
# merge_group.base_sha to the PREVIOUS QUEUE ENTRY, so that range holds only the last PR's
# files. On merge_group the base is where the queue branch left the base branch, so the range
# covers EVERY entry. It needs refs/remotes/origin/<base_ref>, from fetch-depth: 0. With no
# ref, it warns and echoes NOTHING, so a decide_range_usable caller runs everything.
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

# True iff this run must defer: the caller opted in AND the PR is a draft. One definition,
# because decide-reusable.yaml's `skip-on-draft` cannot reach the bespoke decide scripts.
# IS_DRAFT is empty off the pull_request path, so other events never defer. Call this AFTER
# the range check, so an undiffable range still runs everything. A caller that defers MUST
# emit every output its downstream jobs read: an unwritten output reads as "", not `false`.
decide_draft_skip() {
  [[ "${SKIP_ON_DRAFT:-false}" == true ]] || return 1
  # Empty means this is not the pull_request path, so make no API call. A merge_group
  # build runs its gates whatever the PR's draft state is.
  [[ -n "${IS_DRAFT:-}" ]] || return 1
  if [[ "$IS_DRAFT" == true ]]; then
    return 0
  fi
  decide_pr_is_draft_now
}

# True iff the API says this pull request is a draft RIGHT NOW. IS_DRAFT is a snapshot from
# dispatch time, and the ready-PR cap converts a new PR to draft seconds after `opened`.
# Every doubt returns false, so the gate RUNS: a bad API minute must not green every check.
# The answer is cached per runner, for the several decide STEPS of one job.
decide_pr_is_draft_now() {
  local _token="${GH_TOKEN:-${GITHUB_TOKEN:-}}" _number _live _cache
  [[ -n "$_token" && -n "${GITHUB_REPOSITORY:-}" && -f "${GITHUB_EVENT_PATH:-}" ]] || {
    echo "::warning::decide: no token or event payload to re-read the live draft state; using the event's own flag"
    return 1
  }
  _number="$(jq -r '.pull_request.number // empty' "$GITHUB_EVENT_PATH")" || return 1
  [[ -n "$_number" ]] || return 1
  # Only a job-private scratch dir may cache this. A shared /tmp can already hold `true`
  # for this number, from another job, another repo or an attacker. A cached `true` greens
  # every expensive required check. No RUNNER_TEMP, no cache.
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
