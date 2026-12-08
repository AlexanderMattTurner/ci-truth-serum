# shellcheck shell=bash
# kcov-exclude: library-only; sourced, with no entry point.
# Contract: sourced into set -euo pipefail callers; do not re-set shell options.
#
# One marker regex for every reader: a reader that finds no markers accepts a merge that
# another refuses.

# shellcheck source=.github/scripts/lib/shared-names.bash
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/shared-names.bash"

# shellcheck disable=SC2034  # read by the scripts that source this file, never here
CONFLICT_MARKER_RE="$_CONFLICT_MARKER_RE"

# protected_matches PATH…: paths in security-sensitive trees (ERE: AUTO_RESOLVE_PROTECTED_RE).
protected_matches() {
  local protected="${AUTO_RESOLVE_PROTECTED_RE:-^(\.github/|\.claude/|\.hooks/)}" f
  for f in "$@"; do
    [[ "$f" =~ $protected ]] && printf '%s\n' "$f"
  done
  return 0
}

# has_marker_triple: true when stdin holds all three kinds; `=======` alone is Markdown.
has_marker_triple() {
  local matches kinds rc=0
  matches="$(grep -oE "$CONFLICT_MARKER_RE")" || rc=$?
  # Exit 1: no marker.
  [[ "$rc" -le 1 ]] || return "$rc"
  kinds="$(cut -c1 <<<"$matches")"
  [[ "$kinds" == *'<'* ]] && [[ "$kinds" == *'='* ]] && [[ "$kinds" == *'>'* ]]
}

# committed_marker_paths BASE_REF [REF]: paths whose REF (default HEAD) copy holds the triple
# and whose BASE_REF copy does not. A failed scan returns git's status.
committed_marker_paths() {
  local base_ref="${1:?committed_marker_paths: BASE_REF required}" ref="${2:-HEAD}" listing f rc=0 rc_f=0
  listing="$(git grep -lE "$CONFLICT_MARKER_RE" "$ref" -- .)" || rc=$?
  [[ "$rc" -le 1 ]] || return "$rc"
  while IFS= read -r f; do
    f="${f#"${ref}:"}"
    [[ -n "$f" ]] || continue
    rc_f=0
    git cat-file blob "${ref}:${f}" | has_marker_triple || rc_f=$?
    [[ "$rc_f" -le 1 ]] || return "$rc_f"
    [[ "$rc_f" -eq 0 ]] || continue
    git cat-file blob "${base_ref}:${f}" 2>/dev/null | has_marker_triple && continue
    printf '%s\n' "$f"
  done <<<"$listing"
  return 0
}
