#!/usr/bin/env bash
# Post-merge tagging and release. After a push to the default branch, push the vX.Y.Z tag
# when package.json's version advanced and the tag is missing. Then publish the GitHub
# Release with that version's CHANGELOG section as its notes. It makes no commit and no
# force-push, so the merged version bump stays the visible head. release-prep.sh does the
# pre-merge bump. Both steps are idempotent, so a rerun after a partial failure backfills.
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

# Compare package.json's version with the latest release tag, not with HEAD~1.
# Rebase-and-merge replays the PR's commits, so HEAD~1 can already carry the new version.
# The version advanced when the vX.Y.Z tag is missing and X.Y.Z differs from the top tag.
# A shallow checkout does not fetch tags, so fetch them, and fail loud when that fails.
if ! retry_cmd 4 2 timeout --kill-after=15 60 git fetch --tags --quiet origin; then
  echo "Error: failed to fetch tags to detect a version advance" >&2
  exit 1
fi
LATEST_TAG=$(git tag --list 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname | head -n1)
LATEST_VERSION="${LATEST_TAG#v}"

if [[ "$NEW_VERSION" != "$LATEST_VERSION" ]]; then
  echo "Version advanced: ${LATEST_TAG:-<none>} -> v$NEW_VERSION."
fi

# The tag exists on a no-bump push, and on a rerun after a partial failure. The release
# backfill below still runs.
if git rev-parse -q --verify "refs/tags/v$NEW_VERSION" >/dev/null; then
  echo "Tag v$NEW_VERSION already exists."
else
  git config user.name "github-actions[bot]"
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
  git tag "v$NEW_VERSION"

  # Push the tag with retries. A failure fails the job, so no released commit lacks its tag.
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

# Publish the GitHub Release with the version's CHANGELOG section as its notes.
# release-prep.sh rolls the fragments into that section. changelog-notes.sh fails loud on a
# missing section, and a rerun retries only the release.
NOTES_FILE=$(mktemp)
trap 'rm -f "$NOTES_FILE"' EXIT
"$SCRIPT_DIR/changelog-notes.sh" "$NEW_VERSION" >"$NOTES_FILE"
if ! retry_cmd 4 2 gh release create "v$NEW_VERSION" --verify-tag \
  --title "v$NEW_VERSION" --notes-file "$NOTES_FILE"; then
  echo "Error: failed to create release v$NEW_VERSION after 4 attempts" >&2
  exit 1
fi
echo "Published release v$NEW_VERSION"
