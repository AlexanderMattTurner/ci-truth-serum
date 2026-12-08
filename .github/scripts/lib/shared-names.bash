# shellcheck shell=bash
# Bash reader for shared-names.json, the names that bash and other consumers share.
# Sourcing it defines the variables below. A bad file fails the caller at once,
# because an empty status name would match nothing.

# Several libs source this file, so a repeat source returns at once.
[[ -n "${_SHARED_NAMES_SOURCED:-}" ]] && return 0
_SHARED_NAMES_SOURCED=1

_SHARED_NAMES_JSON="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/shared-names.json"

[[ -f "$_SHARED_NAMES_JSON" ]] || {
  echo "shared-names: ${_SHARED_NAMES_JSON} is missing; refusing to guess label and status names." >&2
  return 1
}

# `jq -e` makes a missing key an error, not the string "null".
_LABEL_MERGE_CONFLICT="$(jq -re '.pr_labels.merge_conflict' "$_SHARED_NAMES_JSON")"
_LABEL_AUTO_RESOLVE_BLOCKED="$(jq -re '.pr_labels.auto_resolve_blocked' "$_SHARED_NAMES_JSON")"
_COMMIT_STATUS_AUTO_RESOLVE_ATTEMPT="$(jq -re '.commit_status_marks.auto_resolve_attempt' "$_SHARED_NAMES_JSON")"
_COMMIT_STATUS_RELEASED_SUFFIX="$(jq -re '.commit_status_marks.released_suffix' "$_SHARED_NAMES_JSON")"
_CONFLICT_MARKER_RE="$(jq -re '.template_sync.conflict_marker_re' "$_SHARED_NAMES_JSON")"

export _LABEL_MERGE_CONFLICT _LABEL_AUTO_RESOLVE_BLOCKED
export _COMMIT_STATUS_AUTO_RESOLVE_ATTEMPT _COMMIT_STATUS_RELEASED_SUFFIX
export _CONFLICT_MARKER_RE
