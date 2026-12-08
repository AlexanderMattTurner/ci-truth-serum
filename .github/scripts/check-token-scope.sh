#!/usr/bin/env bash
# Check that the template-sync GitHub token has the 'workflow' scope. Only a
# classic PAT shows its scopes in a response header. A fine-grained PAT and
# GITHUB_TOKEN show none, so the script gives a warning for them.
#
# Inputs (env):
#   TOKEN  GitHub token to inspect

set -euo pipefail

: "${TOKEN:?TOKEN must be set}"

# Fail on a network error: empty headers would read as a fine-grained PAT.
if ! HEADERS=$(curl --proto '=https' -sSf -I -H "Authorization: token $TOKEN" \
  https://api.github.com/user 2>&1); then
  echo "::error::Could not query GitHub to validate TEMPLATE_SYNC_TOKEN scopes:" >&2
  echo "$HEADERS" >&2
  exit 1
fi

if grep -qi '^x-oauth-scopes:' <<<"$HEADERS"; then
  SCOPES=$(echo "$HEADERS" | grep -i '^x-oauth-scopes:' | sed 's/^[^:]*: //' | tr -d '\r\n')
  scope_list="$(tr ',' '\n' <<<"$SCOPES" | sed 's/^ *//')"
  if grep -qx 'workflow' <<<"$scope_list"; then
    echo "Classic PAT has 'workflow' scope."
  else
    echo "::error::Classic TEMPLATE_SYNC_TOKEN lacks the 'workflow' scope, which GitHub requires to push changes to .github/workflows/ files. Add the 'workflow' scope to your PAT at https://github.com/settings/tokens and update the TEMPLATE_SYNC_TOKEN repository secret."
    exit 1
  fi
else
  echo "::warning::Token does not expose OAuth scopes (fine-grained PAT or GITHUB_TOKEN); skipping scope check. Manually verify that 'Workflows: Read and write' is granted on this token."
fi
