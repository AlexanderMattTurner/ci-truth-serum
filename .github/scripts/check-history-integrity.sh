#!/usr/bin/env bash
# Fail a PR push that REWROTE history and DROPPED a commit that the previous push contained.
# Causes are a bad rebase, an over-eager squash, or a force-push over real work. It runs on every PR
# `synchronize` and compares the branch head before and after the push. The test suite cannot
# catch this: a dropped commit that no test covers passes green.
#
# `git range-diff` PAIRS the commits of the two histories and marks each pair. A `<` row is an
# old commit with no counterpart, which is a DROP and fails. A reordered or AMENDED commit pairs
# as `=` or `!`, and a new commit is `>`. Both pass.
#
# Fail-loud, never skip. An orphaned force-push can leave a pre-push tip that gc removed.
# Then the check says that it COULD NOT verify, and exits non-zero.
set -euo pipefail

before="${1:?usage: check-history-integrity.sh <before-sha> <after-sha>}"
after="${2:?usage: check-history-integrity.sh <before-sha> <after-sha>}"

zero="0000000000000000000000000000000000000000"
if [[ "$before" == "$zero" || "$after" == "$zero" ]]; then
  echo "branch create/delete — no prior published commit to drop."
  exit 0
fi

# The force-push can orphan the before tip, and checkout fetches refs, not orphaned SHAs.
# So fetch each commit that is not present locally.
_have() { git cat-file -e "${1}^{commit}" 2>/dev/null; }
for sha in "$before" "$after"; do
  _have "$sha" || timeout --kill-after=15 60 git fetch --quiet origin "$sha" 2>/dev/null || true
  _have "$sha" || {
    echo "::error::cannot resolve $sha — history-integrity could NOT verify this push."
    echo "Re-run with full history (checkout fetch-depth: 0); a genuinely unreachable pre-push tip means an orphaned force-push worth a human look."
    exit 1
  }
done

# A fast-forward (before is an ancestor of after) rewrites nothing, so nothing was dropped.
if git merge-base --is-ancestor "$before" "$after"; then
  echo "fast-forward push — no history rewritten."
  exit 0
fi

base="$(git merge-base "$before" "$after")"

# --creation-factor=999 prefers PAIRING to a drop+add split, so an autofix bot's amend pairs
# as `!`. LIMIT: a drop that REDUCES the commit count always leaves an old commit unpaired.
# A drop plus an unrelated new commit in the SAME push can pair as `!` and pass. That is the
# cost of tolerating the autofix amend; no git-structural check separates the two cases.
rd="$(git range-diff --no-color --creation-factor=999 "$base..$before" "$base..$after")"

# The op sits between the two "N:  <sha>" columns.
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
