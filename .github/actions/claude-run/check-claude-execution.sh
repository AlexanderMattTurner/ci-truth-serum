#!/usr/bin/env bash
# Fail the step when a claude-code-action log shows that Claude did not run well.
# A green action step does not prove that Claude ran.
#   CONTEXT        label for the messages (default "Claude run").
#   EXECUTION_FILE path to the execution log (required).
#   GITHUB_OUTPUT  optional. Gets `permission_denials=<n>`,
#                  `permission_denied_tools=<json array|null>` and
#                  `permission_denials_by_file=<json object|null>`.
set -euo pipefail

context="${CONTEXT:-Claude run}"

if [[ -z "${EXECUTION_FILE:-}" || ! -s "${EXECUTION_FILE:-}" ]]; then
  echo "::error::${context} produced no execution log — the action failed to run before invoking Claude (action config or credential plumbing)." >&2
  exit 1
fi

# The log is one result object, or an array whose LAST result event is the outcome.
result_jq='if type == "array" then (map(select(.type == "result")) | last) else . end'

if ! result="$(jq -c "$result_jq" "$EXECUTION_FILE")"; then
  echo "::error::${context} execution log is not parseable JSON — the action wrote a corrupt log; inspect it manually." >&2
  exit 1
fi
if [[ "$result" == "null" ]]; then
  echo "::error::${context} execution log carries no result event — the run crashed before reporting an outcome." >&2
  exit 1
fi

is_error="$(jq -r '.is_error // false' <<<"$result")"

if [[ "$is_error" == "true" ]]; then
  if ! jq -e 'has("total_cost_usd")' <<<"$result" >/dev/null; then
    echo "::error::${context} ended in error and its result carries no total_cost_usd field — cannot distinguish a credential failure from a run failure; read the execution log." >&2
    exit 1
  fi
  # Zero cost means that the model never ran, so credentials or config failed.
  if jq -e '.total_cost_usd == 0' <<<"$result" >/dev/null; then
    echo "::error::${context} errored with ZERO billed inference — the model was never reached: a proven credential/config failure. CLAUDE_CODE_OAUTH_TOKEN is missing/expired or not a Claude Code OAuth token (sk-ant-oat01- prefix), or the requested model is not accessible to it." >&2
    exit 1
  fi
  cost="$(jq -r '.total_cost_usd' <<<"$result")"
  turns="$(jq -r '.num_turns // 0' <<<"$result")"
  echo "::error::${context} ran the model (cost \$${cost}, ${turns} turn(s)) and still ended in error — a genuine run failure, NOT a credential problem; read the execution log for the cause." >&2
  exit 1
fi

# The raw CLI gives only the list of denials, so use its length when the count is absent.
denials="$(jq -r '.permission_denials_count // (.permission_denials // [] | length)' <<<"$result")"
# The denied tool names, or `null` for a count only. Only a denied edit tool blocks edits.
denied_tools="$(jq -c '
  if has("permission_denied_tools") then .permission_denied_tools
  # Apply `//` per denial. On the whole stream, zero denials give one "unnamed".
  elif has("permission_denials") then [.permission_denials[] | (.tool_name // "unnamed")]
  elif ((.permission_denials_count // 0) == 0) then []
  else null end' <<<"$result")"
# The denied tools per shard FILE, as `{file: [tool, …]}`. `null` when there are no
# `.shards` or a shard cannot name its tools: a partial map reads as a complete one.
denials_by_file="$(jq -c '
  if (.shards | type) == "array"
     and (.shards | length) > 0
     and all(.shards[]; (.file | type) == "string"
                        and (.permission_denied_tools | type) == "array")
  then [.shards[]
        | select((.permission_denied_tools | length) > 0)
        | {key: .file, value: .permission_denied_tools}]
       | from_entries
  else null end' <<<"$result")"
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  {
    echo "permission_denials=${denials}"
    echo "permission_denied_tools=${denied_tools}"
    echo "permission_denials_by_file=${denials_by_file}"
  } >>"$GITHUB_OUTPUT"
fi
if [[ "$denials" -gt 0 ]]; then
  denied_names="$(jq -r 'if . == null then "unnamed tool(s)" else (unique | join(", ")) end' <<<"$denied_tools")"
  echo "::warning::${context} hit ${denials} permission denial(s) on ${denied_names} — an edit tool among them means edits were blocked; anything else left the run free to edit." >&2
fi
