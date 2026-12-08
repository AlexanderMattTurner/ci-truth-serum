#!/usr/bin/env bash
# Cancel the in-flight Actions runs on the head SHA of a closed PR.
# Env: REPO, HEAD_REF, HEAD_SHA, CLOSED_AT, GH_TOKEN, GITHUB_RUN_ID, and
# RUN_SWEEP_LIMIT (default 100).
set -euo pipefail

# shellcheck source=.github/scripts/lib-ci-retry.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib-ci-retry.sh"

: "${REPO:?}" "${HEAD_REF:?}" "${HEAD_SHA:?}" "${CLOSED_AT:?}" "${GH_TOKEN:?}"

# --branch is a literal filter. A reused branch can hold runs of other heads.
RUN_SWEEP_LIMIT="${RUN_SWEEP_LIMIT:-100}"
runs_json="$(retry_stdout gh run list --repo "$REPO" --branch "$HEAD_REF" --limit "$RUN_SWEEP_LIMIT" \
  --json databaseId,status,headSha,createdAt)"
# gh lists runs newest-first, so a full page can omit older in-flight runs.
if [[ "$(jq 'length' <<<"$runs_json")" -eq "$RUN_SWEEP_LIMIT" ]]; then
  echo "::warning::run sweep for ${HEAD_REF} listed only the ${RUN_SWEEP_LIMIT} newest runs on the branch; any in-flight run on ${HEAD_SHA:0:8} older than those was not cancelled."
fi

# INVARIANT: `.createdAt < $closed` skips the runs that the close event started
# (phone-home files an issue). ISO-8601 UTC sorts in time order.
ids=()
while IFS= read -r id; do
  [[ -n "$id" ]] && ids+=("$id")
done < <(printf '%s' "$runs_json" | jq -r --arg sha "$HEAD_SHA" --arg closed "$CLOSED_AT" --arg self "${GITHUB_RUN_ID:-}" \
  '.[] | select(.headSha == $sha
      and (.status == "in_progress" or .status == "queued")
      and .createdAt < $closed
      and (.databaseId | tostring) != $self) | .databaseId')

if [[ "${#ids[@]}" -eq 0 ]]; then
  echo "No in-flight runs on ${HEAD_SHA:0:8} to cancel."
  exit 0
fi

echo "Cancelling ${#ids[@]} in-flight run(s) on ${HEAD_SHA:0:8}:"
# A cancel fails if the run finished first, so the loop warns with the gh stderr.
err="$(mktemp)"
trap 'rm -f "$err"' EXIT
for id in "${ids[@]}"; do
  if gh run cancel "$id" --repo "$REPO" 2>"$err"; then
    rc=0
  else
    rc=$?
  fi
  if ((rc == 0)); then
    echo "  cancelled ${id}"
  else
    echo "::warning::could not cancel run ${id} (exit ${rc}): $(tr '\n' ' ' <"$err")"
  fi
done
