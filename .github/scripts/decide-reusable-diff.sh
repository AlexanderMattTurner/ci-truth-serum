#!/usr/bin/env bash
# Decide whether a gate/track job runs: diff the PR for path matches and scan
# commit titles for the trigger keyword; emit the run output.
# Env: BASE_SHA, HEAD_SHA, PATHS_REGEX, PYTEST_TARGETS, SHELL_TARGETS, TRIGGER_KEYWORD,
#      KEYWORD_SCOPE, IGNORE_COMMENT_ONLY, BASE_REF, GH_TOKEN,
#      SKIP_ON_DRAFT, IS_DRAFT
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/scripts/lib-decide-range.sh
. "$HERE/lib-decide-range.sh"
# shellcheck source=lib-path-match.sh disable=SC1091
. "$HERE/lib-path-match.sh"
# Each input is defined, possibly empty, so `set -u` still catches a reference to an unset
# variable. An absent BASE_SHA or HEAD_SHA fails OPEN below and runs everything. Absent
# trigger variables are a misconfiguration, which the check after the range test refuses.
BASE_SHA="${BASE_SHA:-}"
HEAD_SHA="${HEAD_SHA:-}"
PATHS_REGEX="${PATHS_REGEX:-}"
PYTEST_TARGETS="${PYTEST_TARGETS:-}"
SHELL_TARGETS="${SHELL_TARGETS:-}"
TRIGGER_KEYWORD="${TRIGGER_KEYWORD:-}"
# PATHS_REGEX_FILE names a repo shell snippet that defines GATE_PATHS_REGEX. A local git hook
# (.hooks/pre-push) sources it too, so the regex has one source. It fails CLOSED: a missing file
# or variable is a red decide job, never an empty regex that skips every gated job.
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
# No diffable range: workflow_dispatch and schedule pass no SHAs, and a push's `before` can be
# all zeros or rewritten out of history. Such a range fails OPEN and runs everything, because a
# wasted run is safe and a skipped gate is not.
BASE_SHA="$(decide_diff_base "${BASE_SHA:-}")"
if ! decide_range_usable "$BASE_SHA" "$HEAD_SHA"; then
  echo "run=true" >>"$GITHUB_OUTPUT"
  exit 0
fi
# This is a real PR diff now. A gate with NO trigger can only emit run=false, and its always()
# reporter greens the skip forever. That is a misconfiguration, such as PATH_REGEX for
# PATHS_REGEX, so fail LOUD.
if [[ -z "$PATHS_REGEX" && -z "$PYTEST_TARGETS" && -z "$SHELL_TARGETS" && -z "$TRIGGER_KEYWORD" ]]; then
  echo "::error::decide-reusable-diff: no PATHS_REGEX, PYTEST_TARGETS, SHELL_TARGETS, or TRIGGER_KEYWORD is set — a gate with no trigger can only skip. Check for a mistyped env key." >&2
  exit 1
fi
# This refusal defers a skip-on-draft caller's expensive jobs until the PR is ready for review.
# The caller's `ready_for_review` trigger re-fires the workflow for the real run. It comes after
# the two misconfiguration checks, so those go red on a draft PR too.
if decide_draft_skip; then
  echo "draft PR — deferring until ready for review"
  echo "run=false" >>"$GITHUB_OUTPUT"
  exit 0
fi
# Re-anchor to the LIVE base branch tip. The webhook's base.sha is a snapshot that lags the
# base branch. When the PR head merges in newer base commits, `git diff base.sha...HEAD` counts
# their files as the PR's, and over-triggers every gate. The current base tip moves the
# merge-base above them. Only a PR passes BASE_REF. A failed fetch keeps base.sha: an over-run.
if [[ -n "${BASE_REF:-}" && -n "${GH_TOKEN:-}" ]]; then
  # Scope the header to github.com, never bare `http.extraheader`. An unscoped header goes to
  # EVERY host that this git process contacts, so a redirect or a submodule URL gets the token.
  auth="$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\n')"
  if timeout --kill-after=10 60 git -c "http.https://github.com/.extraheader=AUTHORIZATION: basic $auth" \
    fetch --no-tags --quiet origin "$BASE_REF" 2>/dev/null; then
    live_base="$(git rev-parse FETCH_HEAD 2>/dev/null || true)"
    # Move the base only FORWARD: the live tip must descend from base.sha. A force-pushed
    # base then cannot exclude the PR's own commits.
    if [[ -n "$live_base" ]] &&
      git merge-base --is-ancestor "$BASE_SHA" "$live_base" 2>/dev/null; then
      BASE_SHA="$live_base"
    fi
  fi
fi
# The range operators differ on purpose. `git diff A...B` is the PR's net change. `git log
# A...B` is the SYMMETRIC difference, with base commits merged after the fork, whose titles
# would fire the keyword gate. `git log A..B` lists exactly the PR's own commits.
changed="$(git diff --name-only "$BASE_SHA...$HEAD_SHA")"
# Keyword scope: 'head' scans only the head commit's title, so a keyword fires the gate once,
# not on later untagged pushes. 'range' (default) scans every commit in the PR. Capture, then
# grep: `git log | grep -q` can SIGPIPE, as tests/test_decide_reusable_diff.py shows.
if [[ "${KEYWORD_SCOPE:-range}" == head ]]; then
  subjects="$(git log -1 --format='%s' "$HEAD_SHA")"
else
  subjects="$(git log --format='%s' "$BASE_SHA..$HEAD_SHA")"
fi
# DERIVED watched paths: the files that the caller's entry points reach. pytest-targets gives a
# test's collection-time import closure; shell-targets gives what a shell entry point can run.
# A bad target fails RED, because an empty closure drops the paths the input must cover. A
# derivation with NO paths fails at path_gate_matching_members' empty-list arm.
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
# paths_trigger CHANGED prints the gate's verdict for one changed-file list, which the memo
# shadow below also asks: `true`, `comment-only`, or empty when nothing watched changed.
# With ignore-comment-only-changes, comment/blank churn in the matched files is `comment-only`.
# diff-comment-only.sh only misreads comment as substantive, so this is safe for a required
# TEST/BUILD check. A LINT/TYPE/security check must not opt in: a `# noqa` comment IS behavior.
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
  # A file can match both the regex and the derived closure; de-duplicate so
  # diff-comment-only.sh is not handed the same path twice.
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
  # A verdict this block has not been taught. Reading it as no-match would skip a
  # job the gate meant to run and green its required check, so stop instead.
  echo "::error::decide-reusable-diff: unknown path verdict '$verdict'" >&2
  exit 1
  ;;
esac
# MEMO SHADOW: what this gate WOULD decide from the last commit that its work job passed on.
# Logged only, so a live cycle compares the two before any gate depends on the memo.
# decide-memo-base.py prints nothing without a verified ancestor, and then the shadow is silent.
if [[ -n "${MEMO_ANCHOR_JOBS:-}" && -n "${BASE_REF:-}" ]]; then
  memo_base="$(HEAD_SHA="$HEAD_SHA" python3 "$HERE/decide-memo-base.py" || true)"
  if [[ -n "$memo_base" ]]; then
    memo_changed="$(git diff --name-only "$memo_base...$HEAD_SHA")"
    memo_run=false
    # BASE_SHA is overridden for this call alone, because diff-comment-only.sh reads the
    # range from the environment. The command substitution keeps it from the acting verdict.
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
