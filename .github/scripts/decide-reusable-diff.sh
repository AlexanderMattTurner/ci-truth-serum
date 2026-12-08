#!/usr/bin/env bash
# Decide whether a gate or track job runs. Match the PR diff against the watched paths, and
# scan commit titles for the trigger keyword. Emit `run` on $GITHUB_OUTPUT.
# Env: BASE_SHA, HEAD_SHA, PATHS_REGEX, PYTEST_TARGETS, SHELL_TARGETS, TRIGGER_KEYWORD,
#      KEYWORD_SCOPE, IGNORE_COMMENT_ONLY, BASE_REF, GH_TOKEN,
#      SKIP_ON_DRAFT, IS_DRAFT
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/scripts/lib-decide-range.sh
. "$HERE/lib-decide-range.sh"
# shellcheck source=lib-path-match.sh disable=SC1091
. "$HERE/lib-path-match.sh"
BASE_SHA="${BASE_SHA:-}"
HEAD_SHA="${HEAD_SHA:-}"
PATHS_REGEX="${PATHS_REGEX:-}"
PYTEST_TARGETS="${PYTEST_TARGETS:-}"
SHELL_TARGETS="${SHELL_TARGETS:-}"
TRIGGER_KEYWORD="${TRIGGER_KEYWORD:-}"
# PATHS_REGEX_FILE defines GATE_PATHS_REGEX; .hooks/pre-push sources it too. A missing file
# or variable fails, because an empty regex skips every gated job.
if [[ -n "${PATHS_REGEX_FILE:-}" ]]; then
  if [[ -n "$PATHS_REGEX" ]]; then
    echo "decide: set paths-regex OR paths-regex-file, not both" >&2
    exit 1
  fi
  if [[ ! -f "$PATHS_REGEX_FILE" ]]; then
    echo "decide: paths-regex-file '$PATHS_REGEX_FILE' not found in the checkout" >&2
    exit 1
  fi
  # shellcheck disable=SC1090  # the file path is a workflow input, not static
  source "$PATHS_REGEX_FILE"
  if [[ -z "${GATE_PATHS_REGEX:-}" ]]; then
    echo "decide: '$PATHS_REGEX_FILE' did not define GATE_PATHS_REGEX" >&2
    exit 1
  fi
  PATHS_REGEX="$GATE_PATHS_REGEX"
fi
# With no usable range, run everything: a wasted run is safe, and a skipped gate is not.
BASE_SHA="$(decide_diff_base "${BASE_SHA:-}")"
if ! decide_range_usable "$BASE_SHA" "$HEAD_SHA"; then
  echo "run=true" >>"$GITHUB_OUTPUT"
  exit 0
fi
# A gate with no trigger can only skip, and its reporter then stays green. Fail instead.
if [[ -z "$PATHS_REGEX" && -z "$PYTEST_TARGETS" && -z "$SHELL_TARGETS" && -z "$TRIGGER_KEYWORD" ]]; then
  echo "::error::decide-reusable-diff: no PATHS_REGEX, PYTEST_TARGETS, SHELL_TARGETS, or TRIGGER_KEYWORD is set — a gate with no trigger can only skip. Check for a mistyped env key." >&2
  exit 1
fi
# A draft defers to the caller's `ready_for_review` trigger. The checks above still fail a draft.
if decide_draft_skip; then
  echo "draft PR — deferring until ready for review"
  echo "run=false" >>"$GITHUB_OUTPUT"
  exit 0
fi
# Use the live base tip: base.sha lags, so base commits merged into the PR count as its files.
if [[ -n "${BASE_REF:-}" && -n "${GH_TOKEN:-}" ]]; then
  # Scope the header to github.com: an unscoped header sends the token to every host.
  auth="$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\n')"
  if timeout --kill-after=10 60 git -c "http.https://github.com/.extraheader=AUTHORIZATION: basic $auth" \
    fetch --no-tags --quiet origin "$BASE_REF" 2>/dev/null; then
    live_base="$(git rev-parse FETCH_HEAD 2>/dev/null || true)"
    # Move only forward, so a force-pushed base cannot hide the PR's own commits.
    if [[ -n "$live_base" ]] &&
      git merge-base --is-ancestor "$BASE_SHA" "$live_base" 2>/dev/null; then
      BASE_SHA="$live_base"
    fi
  fi
fi
# `git log A..B` lists only the PR's own commits; `A...B` adds base commits.
changed="$(git diff --name-only "$BASE_SHA...$HEAD_SHA")"
# KEYWORD_SCOPE 'head' scans the head title only; 'range' scans every PR commit. Capture, then
# grep: `git log | grep -q` can SIGPIPE.
if [[ "${KEYWORD_SCOPE:-range}" == head ]]; then
  subjects="$(git log -1 --format='%s' "$HEAD_SHA")"
else
  subjects="$(git log --format='%s' "$BASE_SHA..$HEAD_SHA")"
fi
# Derive watched paths from the targets: the pytest import closure and the shell run closure.
# A bad target fails, because an empty closure would watch nothing.
DERIVED_CLOSURE=""
derive() {
  local _script="$1" _targets="$2" _what="$3" _out
  local -a _argv=()
  [[ -n "$_targets" ]] || return 0
  read -ra _argv <<<"$_targets"
  if ! _out="$(python3 "$HERE/$_script" "${_argv[@]}")"; then
    echo "::error::decide-reusable-diff: could not derive the $_what for '$_targets'" >&2
    exit 1
  fi
  DERIVED_CLOSURE+="${_out}"$'\n'
}
derive pytest-import-closure.py "$PYTEST_TARGETS" "pytest import closure"
derive shell-run-closure.py "$SHELL_TARGETS" "shell run closure"
# paths_trigger CHANGED prints `true`, `comment-only`, or empty for no watched change.
# Only a TEST/BUILD check may ignore comment-only changes; to a lint, a `# noqa` is behavior.
paths_trigger() {
  local _changed="$1"
  local -a _matched=()
  if [[ -n "$PATHS_REGEX" ]]; then
    mapfile -t _matched < <(path_gate_matching_lines "$PATHS_REGEX" "$_changed")
  fi
  if [[ -n "$DERIVED_CLOSURE" ]]; then
    mapfile -t -O "${#_matched[@]}" _matched < <(
      path_gate_matching_members "$DERIVED_CLOSURE" "$_changed"
    )
  fi
  ((${#_matched[@]} > 0)) || return 0
  mapfile -t _matched < <(printf '%s\n' "${_matched[@]}" | sort -u)
  if [[ "${IGNORE_COMMENT_ONLY:-false}" == true ]] &&
    "$HERE/diff-comment-only.sh" "${_matched[@]}"; then
    echo comment-only
    return 0
  fi
  echo true
}
run=false
verdict="$(paths_trigger "$changed")"
case "$verdict" in
true)
  run=true
  echo "trigger: paths changed"
  ;;
comment-only)
  echo "trigger: paths changed, but the diff is comment/blank-only — skipping"
  ;;
"") ;;
*)
  # An unknown verdict read as no-match would skip a needed job, so stop.
  echo "::error::decide-reusable-diff: unknown path verdict '$verdict'" >&2
  exit 1
  ;;
esac
# MEMO SHADOW: log the verdict from the last commit that the work job passed on. Log only.
if [[ -n "${MEMO_ANCHOR_JOBS:-}" && -n "${BASE_REF:-}" ]]; then
  memo_base="$(HEAD_SHA="$HEAD_SHA" python3 "$HERE/decide-memo-base.py" || true)"
  if [[ -n "$memo_base" ]]; then
    memo_changed="$(git diff --name-only "$memo_base...$HEAD_SHA")"
    memo_run=false
    # diff-comment-only.sh reads BASE_SHA from the environment, so set it for this call only.
    if [[ "$(BASE_SHA="$memo_base" paths_trigger "$memo_changed")" == true ]]; then
      memo_run=true
    fi
    echo "memo-shadow: anchor=${memo_base:0:12} would_run=$memo_run acting_run=$run"
  fi
fi
if [[ -n "$TRIGGER_KEYWORD" ]] && grep -qiF "$TRIGGER_KEYWORD" <<<"$subjects"; then
  run=true
  echo "trigger: $TRIGGER_KEYWORD in a commit title"
fi
echo "run=$run" >>"$GITHUB_OUTPUT"
