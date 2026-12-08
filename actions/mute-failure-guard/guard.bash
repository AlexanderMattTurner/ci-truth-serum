# shellcheck shell=bash
# mute-failure-guard: bash sources this via BASH_ENV before each non-interactive script.
# It logs hidden failures to a ledger:
#   * ERR — a failed command, also in a function or substitution.
#   * subshell exit — a non-zero `$(…)`, `<(…)` or `( … )`, also inside a condition.
#   * suppressed — a failure that `|| true` discarded.
#   * status saved — a failure that `|| rc=$?` saved.
# No `set -x`: CI logs are public. Defaults survive `set -u`.
# Without an `active` marker beside it, it does nothing. macOS bash 3.2 puts the trap's text in
# BASH_COMMAND and records no `<(…)` exit.
_cts_mute_dir=${BASH_SOURCE[0]%/*}
[[ -f "$_cts_mute_dir/active" ]] || return 0

set -E -T
_cts_rc=0 _cts_src=0 _cts_drc=0 _cts_dline=0 _cts_cmd='' _cts_us='' _cts_var='' _cts_psrc='?' _cts_pline=0

# _cts_mute_row STATUS FILE LINE COMMAND — append a row; never fail under errexit.
# BASH_SOURCE, not a variable a launcher can unset, finds the ledger.
_cts_mute_row() {
  local cmd=$4 fds=0 dir=${BASH_SOURCE[0]%/*} _
  cmd=${cmd//$'\n'/ }
  cmd=${cmd//$'\t'/ }
  for _ in /dev/fd/*; do fds=$((fds + 1)); done
  if ! printf '%s\t%s\t%s:%s\t%s\t%s\t%s\n' "${GITHUB_ACTION:-}" "${BASHPID:-$$}" "$2" "$3" "$1" "$fds" "${cmd:0:300}" >>"$dir/ledger" 2>/dev/null; then
    return 0
  fi
}

# _cts_mute_cmd TEXT — keep the first word; the rest can hold a secret.
_cts_mute_cmd() {
  local word
  if [[ -n "${BASH_EXECUTION_STRING:-}" ]]; then
    _cts_cmd='<bash -c>'
    return 0
  fi
  if [[ $1 == _cts_* ]]; then
    _cts_cmd='?'
    return 0
  fi
  word=${1%%[[:space:]]*}
  if [[ $word == *=* && ${word%%=*} != *[!A-Za-z0-9_]* ]]; then word="${word%%=*}="; fi
  _cts_cmd=${word:0:64}
}

# `: "$_cts_us"` restores `$_`.
trap '_cts_rc=$? _cts_us=$_; _cts_mute_cmd "$BASH_COMMAND"; _cts_mute_row "$_cts_rc" "${BASH_SOURCE[0]:-?}" "$LINENO" "$_cts_cmd"; : "$_cts_us"' ERR

_cts_sub_level=$BASH_SUBSHELL
_cts_mute_enter() {
  local where cmd
  _cts_sub_level=$BASH_SUBSHELL
  _cts_mute_cmd "$3"
  printf -v where '%q %q' "$1" "$2"
  printf -v cmd '%q' "subshell exit, first command: $_cts_cmd"
  # shellcheck disable=SC2064 # expand now: fix the location at the subshell's first command
  trap "_cts_src=\$?; ((_cts_src == 0)) || _cts_mute_row \"\$_cts_src\" $where $cmd" EXIT
}

_cts_prev=
_cts_saved_status() {
  local t=$1
  case $t in
  local\ * | declare\ * | typeset\ * | export\ * | readonly\ *) t=${t#* } ;;
  *) ;;
  esac
  while [[ $t == -*' '* ]]; do t=${t#* }; done
  # shellcheck disable=SC2016 # literal spellings
  case ${t#*=} in '$?' | '"$?"' | '${?}' | '"${?}"') ;; *) return 1 ;; esac
  _cts_var=${t%%=*}
  [[ -n $_cts_var && $_cts_var != *[!A-Za-z0-9_]* ]]
}
# `case`, not `=~`, which would clobber the caller's BASH_REMATCH.
# It misses a wrapper (`add_trap cleanup RETURN`).
_cts_sets_return_trap() {
  case "$1 " in
  trap[[:space:]]*[[:space:]]RETURN[[:space:]]* | trap[[:space:]]*[[:space:]]\'RETURN\'[[:space:]]* | trap[[:space:]]*[[:space:]]\"RETURN\"[[:space:]]*) return 0 ;;
  *) return 1 ;;
  esac
}
# Read $LINENO first. Drop -T before a RETURN trap, or it runs often.
trap '_cts_drc=$? _cts_dline=$LINENO _cts_us=$_
((BASH_SUBSHELL > ${_cts_sub_level:-0})) && _cts_mute_enter "${BASH_SOURCE[0]:-?}" "$_cts_dline" "$BASH_COMMAND"
((_cts_drc != 0)) && [[ $BASH_COMMAND == true || $BASH_COMMAND == : ]] && _cts_mute_cmd "${_cts_prev:-}" && _cts_mute_row "$_cts_drc" "${BASH_SOURCE[0]:-?}" "$_cts_dline" "suppressed by || true: $_cts_cmd"
((_cts_drc != 0)) && _cts_saved_status "$BASH_COMMAND" && _cts_mute_cmd "${_cts_prev:-}" && _cts_mute_row "$_cts_drc" "${_cts_psrc:-?}" "${_cts_pline:-0}" "status saved by ${_cts_var:-?}=\$?: $_cts_cmd"
[[ $BASH_COMMAND == trap[[:space:]]* ]] && _cts_sets_return_trap "$BASH_COMMAND" && set +T
_cts_prev=$BASH_COMMAND _cts_psrc=${BASH_SOURCE[0]:-?} _cts_pline=$_cts_dline
: "$_cts_us"' DEBUG

# An atomic mkdir picks the step shell; a launcher can clear an exported flag.
if [[ -n "${GITHUB_ACTION:-}" ]] && mkdir "$_cts_mute_dir/step-$GITHUB_ACTION.claimed" 2>/dev/null; then
  _cts_mute_out="$_cts_mute_dir/step-$GITHUB_ACTION.out"
  # `> >(tee …)` would hang a bare `wait`.
  mkfifo "$_cts_mute_dir/$$.o" "$_cts_mute_dir/$$.e"
  tee -a "$_cts_mute_out" <"$_cts_mute_dir/$$.o" &
  disown
  tee -a "$_cts_mute_out" <"$_cts_mute_dir/$$.e" >&2 &
  disown
  exec >"$_cts_mute_dir/$$.o" 2>"$_cts_mute_dir/$$.e"
  rm -f "$_cts_mute_dir/$$.o" "$_cts_mute_dir/$$.e"
  printf -v _cts_steps '%q' "$_cts_mute_dir/steps"
  # shellcheck disable=SC2064 # expand now, so a later `unset` cannot move the record
  trap "printf '%s\\t%s\\n' \"\$GITHUB_ACTION\" \"\$?\" >>$_cts_steps" EXIT
fi
