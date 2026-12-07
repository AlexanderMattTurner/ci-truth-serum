#!/usr/bin/env bash
# Run one of agent-review's gate scripts with this repository's gate settings.
#
# agent-review's review-findings-gate.sh posts the `Review findings resolved`
# commit status. It reads its settings from the environment. Four callers here
# run it: the reviewer's post-review command, the thread resolver, the
# merge-queue job and the hold sweep. This script sets those settings in one
# place, so the four callers cannot post different verdicts for one head.
#
# The pull-request leg (review-findings-gate.yaml) passes the same settings as
# `with:` inputs, because a reusable workflow's inputs cannot read a file.
#
# Usage: review-gate-env.sh <command> [args...]
#   review-gate-env.sh bash "${REVIEWER_DIR}/review-findings-gate.sh"
set -euo pipefail

[[ $# -gt 0 ]] || {
  echo "usage: review-gate-env.sh <command> [args...]" >&2
  exit 2
}

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Exports REVIEW_SKIP_TYPES and REVIEW_SKIP_BOT_AUTHORS.
# shellcheck source=.github/scripts/lib/review-skip-set.bash
source "$here/lib/review-skip-set.bash"
SEVERITY_CONFIG="$(cd "$here/../.." && pwd)/config/review-severities.json"
# `failure`, not `pending`: `gh pr checks` lists no pending status, so a reader
# cannot tell "nobody reviewed this yet" from "no gate here". agent-review's hold
# sweep posts `failure` too, so the two never flip one head between states.
UNREVIEWED_STATE=failure
export SEVERITY_CONFIG UNREVIEWED_STATE
exec "$@"
