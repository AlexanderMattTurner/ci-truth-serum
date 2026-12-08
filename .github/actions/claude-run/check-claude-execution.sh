#!/usr/bin/env bash
# Gate on a claude-code-action execution log. A green action step does not prove that Claude
# ran. This gate turns a zero-cost is_error auth failure, a crash before the result, or a
# corrupt log into a red step.
#
# Pure jq, with no repo-specific dependencies. Parameterized by environment:
#   CONTEXT        label for the messages (default "Claude run").
#   EXECUTION_FILE path to the claude-code-action execution log (required).
#   GITHUB_OUTPUT  optional. When set, the script appends `permission_denials=<n>`,
#                  `permission_denied_tools=<json array|null>` and
#                  `permission_denials_by_file=<json object|null>`.
set -euo pipefail

context="${CONTEXT:-Claude run}"

if [[ -z "${EXECUTION_FILE:-}" || ! -s "${EXECUTION_FILE:-}" ]]; then
  echo "::error::${context} produced no execution log — the action failed to run before invoking Claude (action config or credential plumbing)." >&2
  exit 1
fi

# The log is either a single result object or an array of events whose LAST
# result event is the run's outcome.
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
  # The classification needs total_cost_usd. With no such field, the log proves nothing.
  if ! jq -e 'has("total_cost_usd")' <<<"$result" >/dev/null; then
    echo "::error::${context} ended in error and its result carries no total_cost_usd field — cannot distinguish a credential failure from a run failure; read the execution log." >&2
    exit 1
  fi
  # total_cost_usd == 0 means zero billed inference. The model never ran, so the failure
  # is in credentials or config.
  if jq -e '.total_cost_usd == 0' <<<"$result" >/dev/null; then
    echo "::error::${context} errored with ZERO billed inference — the model was never reached: a proven credential/config failure. CLAUDE_CODE_OAUTH_TOKEN is missing/expired or not a Claude Code OAuth token (sk-ant-oat01- prefix), or the requested model is not accessible to it." >&2
    exit 1
  fi
  cost="$(jq -r '.total_cost_usd' <<<"$result")"
  turns="$(jq -r '.num_turns // 0' <<<"$result")"
  echo "::error::${context} ran the model (cost \$${cost}, ${turns} turn(s)) and still ended in error — a genuine run failure, NOT a credential problem; read the execution log for the cause." >&2
  exit 1
fi

# claude-code-action reports a count, and the raw CLI reports only the denials. So fall
# back to their length, and never read a list of denials as zero.
denials="$(jq -r '.permission_denials_count // (.permission_denials // [] | length)' <<<"$result")"
# The tool names behind those denials, as a one-line JSON array, or `null` for a count only.
# A denied Edit/Write closes the write path, and a denied Bash probe does not. So the names
# travel with the count.
denied_tools="$(jq -c '
  if has("permission_denied_tools") then .permission_denied_tools
  # `[ .[] | (.tool_name // …) ]`, never `[ .[].tool_name // … ]`: the alternative
  # operator fires on an EMPTY stream, turning zero denials into one "unnamed".
  elif has("permission_denials") then [.permission_denials[] | (.tool_name // "unnamed")]
  elif ((.permission_denials_count // 0) == 0) then []
  else null end' <<<"$result")"
# Which FILE's shard each denial belongs to, as a `{file: [tool, …]}` object. The array above
# covers the whole run, so it cannot name the denied shard of a fan-out. The consumer joins
# this map with the files that still carry markers, and keeps the edit-tool vocabulary.
# `null` when the log has no `.shards` (a single run), or a shard cannot name its denied
# tools. A partial map would read downstream as a complete one.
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
