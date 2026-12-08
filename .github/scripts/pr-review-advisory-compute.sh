#!/usr/bin/env bash
# Write the PR diff data (numstat and unified-0 patch) to $OUT_DIR for the
# workflow_run comment consumer. On a fork PR, an attacker controls this output.
# So it holds only raw git output. The privileged consumer analyzes it with the
# trusted renderer, and a fork can change only the file lists (charset-gated).
# Env: BASE_SHA, HEAD_SHA, OUT_DIR.
set -euo pipefail

mkdir -p "$OUT_DIR"
[[ -d "$OUT_DIR" ]] || {
  echo "::error::could not create ${OUT_DIR}." >&2
  exit 1
}

# `BASE...HEAD` diffs from the merge-base, so only the PR's own commits count.
# -M finds renames. --unified=0 keeps only the changed lines that the tangle
# heuristic reads.
git diff --numstat -M "${BASE_SHA}...${HEAD_SHA}" >"$OUT_DIR/numstat.tsv"
git diff -M --unified=0 "${BASE_SHA}...${HEAD_SHA}" >"$OUT_DIR/diff.patch"
