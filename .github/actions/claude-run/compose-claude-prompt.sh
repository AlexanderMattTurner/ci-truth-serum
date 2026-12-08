#!/usr/bin/env bash
# Compose the prompt for claude-code-action. When the caller declares untrusted
# files, prepend the ONE shared untrusted-data guard and the file list, so no
# weaker wording becomes the trust boundary.
#
# Environment:
#   PROMPT           the caller's prompt. It may be empty (tag mode).
#   UNTRUSTED_FILES  one untrusted file per line. Empty passes PROMPT through.
#   PREAMBLE         the guard file. It must exist when UNTRUSTED_FILES is set.
#   GITHUB_OUTPUT    receives the `prompt` output.
set -euo pipefail

prompt="${PROMPT:-}"
untrusted="${UNTRUSTED_FILES:-}"

if [[ -z "${untrusted//[[:space:]]/}" ]]; then
  composed="$prompt"
else
  preamble="${PREAMBLE:-}"
  # Untrusted inputs never reach the model without the guard.
  if [[ -z "$preamble" || ! -s "$preamble" ]]; then
    echo "::error::compose-claude-prompt: untrusted files were declared but the canonical guard is missing or empty (PREAMBLE=${preamble:-unset}) — refusing to build an unguarded prompt." >&2
    exit 1
  fi

  listing=""
  while IFS= read -r entry; do
    entry="${entry#"${entry%%[![:space:]]*}"}" # strip leading whitespace
    entry="${entry%"${entry##*[![:space:]]}"}" # strip trailing whitespace
    [[ -n "$entry" ]] || continue
    # Entries may arrive already bulleted; don't double the marker.
    [[ "$entry" == -* ]] || entry="- $entry"
    listing+="${entry}"$'\n'
  done <<<"$untrusted"

  composed="$(cat "$preamble")"$'\n'"${listing}"$'\n'"${prompt}"
fi

# A prompt that held a fixed delimiter could inject outputs; a random one cannot.
delim="GHOUT_$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
{
  printf 'prompt<<%s\n' "$delim"
  printf '%s\n' "$composed"
  printf '%s\n' "$delim"
} >>"${GITHUB_OUTPUT:?GITHUB_OUTPUT must be set}"
