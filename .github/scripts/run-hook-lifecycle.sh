#!/usr/bin/env bash
# Smoke-test the Claude hook lifecycle on a clean checkout, in session order.
# It finds a broken hook before the hook blocks a session.

set -euo pipefail

repo_root="$(git rev-parse --show-toplevel)"
cd "$repo_root"

# lint-staged stashes the tree, which needs a committer identity.
git config user.email "ci@example.com"
git config user.name "CI"

# 1. Session setup. Source its env file, as the harness does.
CLAUDE_ENV_FILE=$(mktemp "${RUNNER_TEMP:-/tmp}/claude_env_XXXXXX")
export CLAUDE_ENV_FILE
setup_log=$(mktemp "${RUNNER_TEMP:-/tmp}/session-setup_XXXXXX.log")
trap 'rm -f "$CLAUDE_ENV_FILE" "$setup_log"' EXIT

echo "::group::session-setup.sh"
.claude/hooks/session-setup.sh 2>&1 | tee "$setup_log"
echo "::endgroup::"
# shellcheck disable=SC1090
source "$CLAUDE_ENV_FILE"

# session-setup only warns on a hook syntax error. This job fails on it.
if grep -q "syntax error" "$setup_log"; then
  echo "session-setup reported a hook with a syntax error — see log above" >&2
  exit 1
fi

# 1b. Setup only warns on a failed mergiraf install. This probe fails on it.
echo "::group::merge-driver-probe.sh"
.github/scripts/merge-driver-probe.sh
echo "::endgroup::"

# 2. Pre-commit hook: prove that the hook runs.
git add -A
echo "::group::pre-commit"
.hooks/pre-commit
echo "::endgroup::"

# 3. Pre-push checks.
export CLAUDE_PROJECT_DIR="$repo_root"
echo "::group::pre-push-check.sh"
.claude/hooks/pre-push-check.sh
echo "::endgroup::"

# 4. Git pre-push hook, with an empty ref list.
echo "::group::pre-push"
.hooks/pre-push origin "$(git remote get-url origin)" </dev/null
echo "::endgroup::"

echo "Hook lifecycle completed successfully."
