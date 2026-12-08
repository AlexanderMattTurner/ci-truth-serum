#!/usr/bin/env bash
# After a push to the default branch, push the vX.Y.Z tag from package.json if it is
# missing. Then publish the GitHub Release with that CHANGELOG section as its notes.
# It makes no commit. Both steps are idempotent, so a rerun backfills a partial failure.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/retry.bash disable=SC1091
source "$SCRIPT_DIR/lib/retry.bash"

read_version() { node -e 'process.stdout.write(JSON.parse(require("fs").readFileSync(0, "utf8")).version)'; }

NEW_VERSION=$(read_version <package.json)
if ! [[ "$NEW_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "Error: package.json version is not strict X.Y.Z: $NEW_VERSION" >&2
  exit 1
fi

# Compare with the latest tag, not HEAD~1: rebase-and-merge can put the new version in
# HEAD~1 too. A shallow checkout has no tags, so fetch them.
if ! retry_cmd 4 2 timeout --kill-after=15 60 git fetch --tags --quiet origin; then
  echo "Error: failed to fetch tags to detect a version advance" >&2
  exit 1
fi
LATEST_TAG=$(git tag --list 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname | head -n1)
LATEST_VERSION="${LATEST_TAG#v}"

if [[ "$NEW_VERSION" != "$LATEST_VERSION" ]]; then
  echo "Version advanced: ${LATEST_TAG:-<none>} -> v$NEW_VERSION."
fi

# The tag exists on a no-bump push and on a rerun. The release backfill still runs.
if git rev-parse -q --verify "refs/tags/v$NEW_VERSION" >/dev/null; then
  echo "Tag v$NEW_VERSION already exists."
else
  git config user.name "github-actions[bot]"
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
  git tag "v$NEW_VERSION"

  # A failure fails the job, so no released commit lacks its tag.
  if ! retry_cmd 4 2 timeout --kill-after=15 60 git push origin "v$NEW_VERSION"; then
    echo "Error: failed to push tag v$NEW_VERSION after 4 attempts" >&2
    exit 1
  fi
  echo "Tagged v$NEW_VERSION"
fi

if gh release view "v$NEW_VERSION" >/dev/null 2>&1; then
  echo "Release v$NEW_VERSION already exists. Nothing to do."
  exit 0
fi

# changelog-notes.sh fails on a missing section.
NOTES_FILE=$(mktemp)
trap 'rm -f "$NOTES_FILE"' EXIT
"$SCRIPT_DIR/changelog-notes.sh" "$NEW_VERSION" >"$NOTES_FILE"
if ! retry_cmd 4 2 gh release create "v$NEW_VERSION" --verify-tag \
  --title "v$NEW_VERSION" --notes-file "$NOTES_FILE"; then
  echo "Error: failed to create release v$NEW_VERSION after 4 attempts" >&2
  exit 1
fi
echo "Published release v$NEW_VERSION"
