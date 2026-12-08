#!/usr/bin/env bash
# Clone AlexanderMattTurner/agent-review at the commit this repository pins.
# Emit `dir=<clone root>` on $GITHUB_OUTPUT.
#
# The `review` job of claude-review.yaml names the commit on its `uses:` line.
# Jobs that run agent-review scripts outside a reusable call read the pin here,
# so they run the same commit as the reviewer. A clone with no ref takes the
# remote's HEAD, which this repository never accepted.
#
# Run it from a checkout of the default branch.
# Env: GITHUB_OUTPUT, RUNNER_TEMP.
set -euo pipefail

: "${GITHUB_OUTPUT:?GITHUB_OUTPUT required}"
: "${RUNNER_TEMP:?RUNNER_TEMP required}"

caller=.github/workflows/claude-review.yaml
uses="$(python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["jobs"]["review"]["uses"])' "$caller")"
target="${uses%%@*}"
ref="${uses#*@}"
# A leading `-` would reach `git fetch` as an option rather than a ref.
if [[ "$uses" != *@* || -z "$ref" || "$ref" == -* ]]; then
  echo "::error::${caller}'s review job names no usable @ref: ${uses}" >&2
  exit 1
fi
IFS=/ read -r owner repo _ <<<"$target"

dest="${RUNNER_TEMP}/agent-review"
# 60 seconds each: a stalled network fails the step before the job timeout.
timeout --kill-after=30 60 git clone --no-tags --no-checkout --filter=blob:none \
  "https://github.com/${owner}/${repo}.git" "$dest"
timeout --kill-after=30 60 git -C "$dest" fetch --depth 1 origin "$ref"
git -C "$dest" checkout --detach FETCH_HEAD
printf 'dir=%s\n' "$dest" >>"$GITHUB_OUTPUT"
