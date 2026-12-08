#!/usr/bin/env bash
# Path-gate matching that cannot read a tool failure as "nothing matched".
# Sourced, never executed.
#
# grep exits 2 on its own failure, and `if grep -q` reads that as no match. Both
# helpers fail OPEN on every status except 1, and never abort: one decide job
# feeds many gates.

# path_gate_matching_lines REGEX TEXT — print the matching lines of TEXT, or all of
# TEXT when grep failed. Always returns 0.
path_gate_matching_lines() {
  local rc=0 out=""
  out=$(grep -E "$1" <<<"$2") || rc=$?
  if ((rc > 1)); then
    out="$2"
  fi
  if [[ -n "$out" ]]; then
    printf '%s\n' "$out"
  fi
  return 0
}

# path_gate_matching_members LIST TEXT — print the lines of TEXT in LIST, or all of
# TEXT when grep failed or LIST is empty (a failed derivation). Always returns 0.
path_gate_matching_members() {
  local rc=0 out=""
  if [[ -z "${1//[[:space:]]/}" ]]; then
    printf '%s\n' "$2"
    return 0
  fi
  out=$(grep -xFf <(printf '%s\n' "$1") <<<"$2") || rc=$?
  if ((rc > 1)); then
    out="$2"
  fi
  if [[ -n "$out" ]]; then
    printf '%s\n' "$out"
  fi
  return 0
}
