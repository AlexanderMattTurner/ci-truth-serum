# shellcheck shell=bash
# claude-oauth-ladder.bash — the ordered Claude Code OAuth credentials. Source it.
# Every caller that walks credentials reads this list. A copy can drop the one
# credential an adopter set.

# CLAUDE_CODE_OAUTH_TOKEN is LAST: it is the operator's own plan, so CI spends
# every dedicated token first. A rung with an empty token is skipped.
CLAUDE_OAUTH_LADDER_VARS=(
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK_2
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK_3
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK_4
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK_5
  CLAUDE_CODE_OAUTH_TOKEN_FALLBACK_6
  CLAUDE_CODE_OAUTH_TOKEN
)

# claude_oauth_ladder — print the set credentials, one per line, in attempt order.
# It drops empty rungs and duplicates. Empty output means none is set.
claude_oauth_ladder() {
  local -A seen=()
  local var cred
  for var in "${CLAUDE_OAUTH_LADDER_VARS[@]}"; do
    cred="${!var:-}"
    [[ -n "$cred" && -z "${seen["$cred"]:-}" ]] || continue
    seen["$cred"]=1
    printf '%s\n' "$cred"
  done
}
