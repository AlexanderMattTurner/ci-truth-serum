#!/usr/bin/env bash
# Decide whether a required-check reporter job passes.
#
# Exit 0 when the work job was skipped (decide=false) or succeeded, else exit 1.
# A `cancelled` result passes ONLY when a newer push superseded this run's commit.
#
# Env (from the composite action's inputs and the github context):
#   RUN, RESULT, DECIDE_RESULT, SKIP_MESSAGE, TREAT_SKIPPED_AS_SUCCESS — inputs.
#   EVENT_NAME, COMMIT_SHA, REF_NAME, REPOSITORY, PR_HEAD_SHA, PR_HEAD_REF,
#   PR_HEAD_REPO, GH_TOKEN — the run's commit/branch and a contents:read token.
set -euo pipefail

# For a pull_request, use the PR head, because github.sha is a temporary merge commit.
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

# Print the branch tip SHA. Return non-zero on ANY failure, so the caller fails closed.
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

# A failed decide job leaves `run` empty, which the skip branch reads as GREEN. So only a
# 'success' or 'skipped' decide continues. An empty value means needs.<decide>.result is unset.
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
