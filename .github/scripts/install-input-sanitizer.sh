#!/usr/bin/env bash
# Install the agent-input-sanitizer package the PR-review scripts import
# (sanitize-pr-input.mjs, select-resolvable-threads.mjs).
# It installs into .github/scripts/node_modules, where ESM resolution from those
# scripts finds it. The repository's own package.json and lockfile stay as they are,
# so repos synced from this template need no sanitizer dependency of their own.
# This script is the single source of the pinned version.
set -euo pipefail

SANITIZER_VERSION="1.38.0"

npm install --prefix .github/scripts --no-save --no-package-lock \
  --ignore-scripts --no-audit --no-fund \
  "agent-input-sanitizer@${SANITIZER_VERSION}"
