#!/usr/bin/env bash
# Post-release verification: assert this repo's version markers agree.
#
# Runs `release-canary` on the default branch after tag-release.sh publishes.
# The `v*` tag and the top changelog heading agree only after the release.
# So this run finds a half-finished release, such as a 403 tag push.
#
# The release job checks out no tags, so fetch them. A failed fetch is an error,
# or the canary would blame the release for a `missing marker`.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/retry.bash disable=SC1091
source "$SCRIPT_DIR/lib/retry.bash"

if ! retry_cmd 4 2 timeout --kill-after=15 60 git fetch --tags --quiet origin; then
  echo "Error: failed to fetch tags after 4 attempts; the release canary cannot read the git-tag marker" >&2
  exit 1
fi

# `uv run` runs the entry point that the README tells consumers to install.
# A mismatch or a missing marker fails the job.
uv run --frozen release-canary "$@"
