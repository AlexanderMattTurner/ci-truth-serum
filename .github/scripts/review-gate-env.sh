#!/usr/bin/env bash
# Run one of agent-review's gate scripts with this repository's gate settings.
#
# agent-review's review-findings-gate.sh posts the `Review findings resolved`
# status and reads its settings from the environment. Four callers run it here: the
# post-review command, thread resolver, merge-queue job and hold sweep. It sets the
# settings in one place, so all four post one verdict.
# review-findings-gate.yaml passes them as `with:` inputs, because a reusable
# workflow's inputs cannot read a file.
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
# cannot tell "not reviewed" from "no gate". The hold sweep also posts `failure`.
UNREVIEWED_STATE=failure
export SEVERITY_CONFIG UNREVIEWED_STATE
exec "$@"
