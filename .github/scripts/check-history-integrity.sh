#!/usr/bin/env bash
# Fail a PR push that rewrote history and dropped a commit of the previous push.
# Usage: check-history-integrity.sh <before-sha> <after-sha>
#
# `git range-diff` pairs the old and new commits. A `<` row is an old commit with
# no pair: a drop, which fails. An amended or reordered commit (`=`, `!`) and a new
# commit (`>`) pass. A before tip that git cannot find fails as "could NOT verify".
set -euo pipefail

before="${1:?usage: check-history-integrity.sh <before-sha> <after-sha>}"
after="${2:?usage: check-history-integrity.sh <before-sha> <after-sha>}"

zero="0000000000000000000000000000000000000000"
if [[ "$before" == "$zero" || "$after" == "$zero" ]]; then
  echo "branch create/delete — no prior published commit to drop."
  exit 0
fi

# Fetch a missing commit: checkout fetches refs, not an orphaned before tip.
_have() { git cat-file -e "${1}^{commit}" 2>/dev/null; }
for sha in "$before" "$after"; do
  _have "$sha" || timeout --kill-after=15 60 git fetch --quiet origin "$sha" 2>/dev/null || true
  _have "$sha" || {
    echo "::error::cannot resolve $sha — history-integrity could NOT verify this push."
    echo "Re-run with full history (checkout fetch-depth: 0); a genuinely unreachable pre-push tip means an orphaned force-push worth a human look."
    exit 1
  }
done

if git merge-base --is-ancestor "$before" "$after"; then
  echo "fast-forward push — no history rewritten."
  exit 0
fi

base="$(git merge-base "$before" "$after")"

# --creation-factor=999 pairs an autofix amend as `!`. Limit: a drop plus a new
# commit in the same push can also pair as `!` and pass.
rd="$(git range-diff --no-color --creation-factor=999 "$base..$before" "$base..$after")"

dropped="$(printf '%s\n' "$rd" | grep -E '^[[:space:]]*[0-9]+:[[:space:]]+[0-9a-f]+[[:space:]]+<[[:space:]]' || true)"

if [[ -n "$dropped" ]]; then
  echo "::error::this push REWROTE history and DROPPED commit(s) the previous push contained:"
  printf '%s\n' "$dropped"
  echo
  echo "Full range-diff (old ${base:0:9}..${before:0:9} -> new ${base:0:9}..${after:0:9}):"
  printf '%s\n' "$rd"
  exit 1
fi

echo "history was rewritten, but every commit present before still has a counterpart after (amend/reorder is fine)."
printf '%s\n' "$rd"
