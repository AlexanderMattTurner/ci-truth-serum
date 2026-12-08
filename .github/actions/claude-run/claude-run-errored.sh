#!/usr/bin/env bash
# Decide whether a claude-code-action attempt must retry on the fallback credential.
# The action exits 0 on an is_error run, so the execution log is the only signal.
# errored=true: the log is missing or empty (a crash), or is_error is true.
# zero_cost=true: the run billed nothing, so the caller may retry free on the SAME credential.
# A missing log counts as zero cost. A run that failed on the work itself has a cost.
# This script never fails the step; check-claude-execution.sh is the gate.
set -euo pipefail

errored=true
zero_cost=true
if [[ -n "${EXECUTION_FILE:-}" && -s "$EXECUTION_FILE" ]]; then
  result_jq='if type == "array" then (map(select(.type == "result")) | last) else . end'
  if ! jq -e "${result_jq} | .is_error == true" "$EXECUTION_FILE" >/dev/null; then
    errored=false
  fi
  if ! jq -e "${result_jq} | .total_cost_usd == 0" "$EXECUTION_FILE" >/dev/null; then
    zero_cost=false
  fi
fi
echo "errored=${errored}" >>"$GITHUB_OUTPUT"
echo "zero_cost=${zero_cost}" >>"$GITHUB_OUTPUT"
