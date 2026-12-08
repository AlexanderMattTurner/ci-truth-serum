#!/usr/bin/env bash
# Required-check reporter verdict: decide whether the reporting job passes.
#
# Exit 0 (green) when the gated work job was skipped (decide=false) or succeeded, else
# exit 1 (red). A `cancelled` decide or work result is benign ONLY when a newer push
# superseded this run's commit. Branch protection then judges the new head. On the current
# head, or when supersession is unknown, a cancelled result stays RED.
#
# Env (injected from the composite action's inputs + the github context):
#   RUN, RESULT, DECIDE_RESULT, SKIP_MESSAGE, TREAT_SKIPPED_AS_SUCCESS — inputs.
#   EVENT_NAME, COMMIT_SHA, REF_NAME, REPOSITORY, PR_HEAD_SHA, PR_HEAD_REF,
#   PR_HEAD_REPO, GH_TOKEN — the run's commit/branch and a contents:read token.
set -euo pipefail

# The commit this run verified, and the branch whose tip to compare. For a pull_request this
# is the PR head commit, because github.sha is the ephemeral merge commit. For other events it
# is github.sha on github.ref_name.
case "${EVENT_NAME:-}" in
pull_request | pull_request_target)
  run_sha="${PR_HEAD_SHA:-}"
  tip_branch="${PR_HEAD_REF:-}"
  tip_repo="${PR_HEAD_REPO:-}"
  ;;
*)
  run_sha="${COMMIT_SHA:-}"
  tip_branch="${REF_NAME:-}"
  tip_repo="${REPOSITORY:-}"
  ;;
esac

# Print the tip commit SHA of the branch under test. Return non-zero on ANY failure, so the
# caller fails closed and never reads a lookup failure as supersession.
fetch_tip_sha() {
  [[ -n "$tip_repo" && -n "$tip_branch" && -n "${GH_TOKEN:-}" ]] || return 1
  local api_url body
  api_url="${GITHUB_API_URL:-https://api.github.com}"
  body="$(curl -fsS \
    -H "Authorization: Bearer ${GH_TOKEN}" \
    -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    "${api_url}/repos/${tip_repo}/commits/heads/${tip_branch}")" || return 1
  printf '%s' "$body" | jq -er '.sha'
}

# Judge a `cancelled` result: exit 0 when a newer commit superseded this run's commit, else
# exit 1. A still-current head, or an unknown tip, fails closed.
resolve_cancelled() {
  local what="$1" tip
  if [[ -z "$run_sha" ]]; then
    echo "${what} was cancelled but this run's commit is unknown — cannot prove supersession; failing the required check" >&2
    exit 1
  fi
  tip="$(fetch_tip_sha)" || {
    echo "${what} was cancelled but the ${tip_branch:-<branch>} tip could not be determined (token/network/permission) — failing the required check" >&2
    exit 1
  }
  if [[ "$tip" != "$run_sha" ]]; then
    echo "${what} was cancelled on superseded commit ${run_sha} (branch tip is now ${tip}) — benign; the head SHA re-runs and is what branch protection evaluates"
    exit 0
  fi
  echo "${what} was cancelled on the current head ${run_sha} — verification did not complete; failing the required check" >&2
  exit 1
}

# A crashed or cancelled decide job leaves `run` empty, and the skip branch below would read
# that as GREEN. So judge a cancelled decide for supersession first. Only a clean 'success'
# or 'skipped' decide goes on, and any other result is RED. An empty value means the caller
# did not wire needs.<decide>.result.
if [[ "${DECIDE_RESULT:-}" == "cancelled" ]]; then
  resolve_cancelled "decide gate"
elif [[ "${DECIDE_RESULT:-}" != "success" && "${DECIDE_RESULT:-}" != "skipped" ]]; then
  echo "decide gate did not resolve cleanly (decide-result: '${DECIDE_RESULT:-}') — cannot honestly report skipped-and-green; failing the required check" >&2
  exit 1
fi

if [[ "${RUN:-}" != "true" ]]; then
  echo "${SKIP_MESSAGE:-Skipped: no relevant changes}"
  exit 0
fi

if [[ "${RESULT:-}" == "skipped" && "${TREAT_SKIPPED_AS_SUCCESS:-}" == "true" ]]; then
  echo "Skipped: not applicable (fork PR or gate not triggered)"
  exit 0
fi

if [[ "${RESULT:-}" == "success" ]]; then
  exit 0
fi

if [[ "${RESULT:-}" == "cancelled" ]]; then
  resolve_cancelled "work job"
fi

echo "job result: ${RESULT:-}"
exit 1
