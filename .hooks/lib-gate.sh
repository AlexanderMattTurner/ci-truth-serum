#!/bin/bash
# Shared fail-closed helper for the git hooks in .hooks/.
#
# A gate that cannot run its tool must FAIL the git operation. A silent exit 0
# lets unchecked work reach the branch with no signal. The hooks source this
# file, so gate_die_missing_tool exits the calling hook.

# gate_die_missing_tool <hook-name> <tool> <install-hint>: loud stderr + exit 1.
gate_die_missing_tool() {
  local hook=$1 tool=$2 hint=$3
  echo "$hook: required tool '$tool' not found — REFUSING to continue rather than skip its checks." >&2
  echo "$hook: $hint" >&2
  exit 1
}
