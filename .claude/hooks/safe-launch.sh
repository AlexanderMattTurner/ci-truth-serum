#!/bin/bash
# Launcher for PreToolUse hooks, so a hook that fails to parse cannot lock the session.
#
# Usage:  safe-launch.sh <hook-script> [args...]
#
<<<<<<< local
#   * The hook parses: exec it with the stdin payload.
#   * The hook fails to parse: an edit under .claude/hooks/ or .hooks/ is
#     allowed, so the session can repair the hook. Every other call gets "ask".
||||||| base
# Wrap any PreToolUse hook with this script in settings.json so that a syntax
# error in the underlying hook (e.g. an unresolved merge conflict marker)
# can never lock the session.
#
# Behavior:
#   * Fast path — if <hook-script> parses cleanly, exec it. The PreToolUse
#     stdin payload is forwarded transparently.
#   * Degraded path — if <hook-script> fails `bash -n`, fall back to a
#     fail-safe policy instead of exiting non-zero (which Claude Code would
#     treat as a tool block):
#       - Edit/Write/MultiEdit/NotebookEdit targeting .claude/hooks/ or
#         .hooks/ are allowed so the broken hook can be repaired in-session.
#       - Everything else returns permissionDecision="ask", forcing a
#         conscious user override on a tool-by-tool basis.
#
# This mirrors the launcher shim from
# alexander-turner/secure-claude-code-defaults#109.
=======
# Wrap any PreToolUse hook with this script in settings.json so that a syntax
# error in the underlying hook (e.g. an unresolved merge conflict marker)
# can never lock the session.
#
# Behavior:
#   * Fast path — if <hook-script> parses cleanly, exec it. The PreToolUse
#     stdin payload is forwarded transparently.
#   * Degraded path — if <hook-script> fails its syntax check, fall back to a
#     fail-safe policy instead of letting the broken hook's exit decide (a bash
#     syntax error exits 2, which blocks every call; a node one exits 1, which
#     lets every call through unchecked):
#       - Edit/Write/MultiEdit/NotebookEdit targeting .claude/hooks/ or
#         .hooks/ are allowed so the broken hook can be repaired in-session.
#       - Everything else returns permissionDecision="ask", forcing a
#         conscious user override on a tool-by-tool basis.
#
# This mirrors the launcher shim from
# alexander-turner/secure-claude-code-defaults#109.
>>>>>>> template

set -uo pipefail

target="${1:-}"
[[ $# -gt 0 ]] && shift

<<<<<<< local
# Print an "ask" verdict; the caller exits 0. A non-zero exit or empty stdout does not
# block, so the tool would run UNGUARDED. Escape the reason so the JSON stays valid.
||||||| base
# Emit a fail-closed PreToolUse "ask" verdict and print nothing else. A non-zero
# exit OR empty stdout is NON-blocking in Claude Code, so a missing/corrupt hook
# must still PRINT a verdict and exit 0 or the guarded tool sails through
# UNGUARDED (fail OPEN) — the whole reason this shim exists. The reason is
# JSON-escaped so a future non-literal reason can't break the JSON into a
# fail-open.
=======
# Emit a fail-closed PreToolUse "ask" verdict and print nothing else. An exit 1
# OR empty stdout is NON-blocking in Claude Code, so a missing/corrupt hook must
# still PRINT a verdict and exit 0 or the guarded tool runs UNGUARDED (fail OPEN).
# The bash sibling of lib-hook-io.mjs's hookSpecificOutput: this path runs when a
# hook file may be broken, so it cannot load one. The reason is JSON-escaped.
>>>>>>> template
emit_ask() {
  local esc="${1//\\/\\\\}"
  esc="${esc//\"/\\\"}"
  printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"%s"}}\n' "$esc"
}

if [[ -z "$target" ]] || [[ ! -f "$target" ]]; then
<<<<<<< local
||||||| base
  # Misconfigured hook path: no verdict source at all. Fail closed with an "ask"
  # instead of the non-blocking `exit 1` that would let the guarded tool run
  # unchecked (fail OPEN).
=======
  # Misconfigured hook path: no verdict source at all. Fail closed with an "ask"
  # rather than an exit, which would let the guarded tool run unchecked.
>>>>>>> template
  echo "safe-launch: missing target hook: $target" >&2
  emit_ask "safe-launch: hook is missing; verdict unavailable — failing closed."
  exit 0
fi

# Exec through the interpreter: a lost +x bit gives exit 126, which does not block.
case "$target" in
*.mjs | *.cjs | *.js)
  syntax_check=(node --check "$target")
  interp=node
  ;;
*)
  syntax_check=(bash -n "$target")
  interp=bash
  ;;
esac

if "${syntax_check[@]}" 2>/dev/null; then
  exec "$interp" "$target" "$@"
fi

parse_error=$("${syntax_check[@]}" 2>&1)
echo "safe-launch: target hook failed to parse — degrading closed: $target" >&2
[[ -n "$parse_error" ]] && echo "$parse_error" >&2

# Cap the read at 10 MiB. Claude Code buffers stdin first, so no timeout is necessary.
payload=$(head -c 10485760)
project_dir="${CLAUDE_PROJECT_DIR:-$(pwd)}"

tool_name=""
tool_path=""
parser="$(dirname "$0")/safe-launch-parse.py"
if command -v python3 &>/dev/null && [[ -f "$parser" ]]; then
  parsed=$(printf '%s' "$payload" | python3 "$parser" "$project_dir" 2>/dev/null)
  tool_name=$(printf '%s\n' "$parsed" | sed -n '1p')
  tool_path=$(printf '%s\n' "$parsed" | sed -n '2p')
fi

# Containment check that resolves symlinks. Any error returns 1, so the caller asks.
is_under() {
  local candidate="$1" parent="$2" parent_dir resolved
  [[ -n "$candidate" ]] && [[ -n "$parent" ]] || return 1
  # case-default-ok: no-match is the intended no-op, not a missed case.
  case "$candidate" in *..*) return 1 ;; esac
  parent_dir=$(cd "$(dirname "$candidate")" 2>/dev/null && pwd -P) || return 1
  [[ -n "$parent_dir" ]] || return 1
  resolved="$parent_dir/$(basename "$candidate")"
  # A final-component symlink can point outside the parent, so fail closed.
  [[ -L "$resolved" ]] && return 1
  case "$resolved" in
  "$parent"/*) return 0 ;;
  *) return 1 ;;
  esac
}

# case-default-ok: no-match is the intended fall-through, not a missed case.
case "$tool_name" in
Edit | Write | MultiEdit | NotebookEdit)
  for safe in "$project_dir/.claude/hooks" "$project_dir/.hooks"; do
    [[ -d "$safe" ]] || continue
    safe_resolved=$(cd "$safe" && pwd -P)
    if is_under "$tool_path" "$safe_resolved"; then
      echo "safe-launch: allowing self-repair edit under ${safe#"$project_dir/"}" >&2
      exit 0
    fi
  done
  ;;
esac

emit_ask "safe-launch: PreToolUse hook failed to parse; manual override required."
exit 0
