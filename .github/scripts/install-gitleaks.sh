#!/usr/bin/env bash
# Download the pinned gitleaks release, and verify its SHA-256 before extraction.
# The digest check stops a tampered release or mirror from changing what runs.
#
# The pinned version and its digest live only here. Run `bash install-gitleaks.sh`.
#
# Env:
#   GITLEAKS_VERSION  optional — override the pinned release version (no leading v).
#   GITLEAKS_DEST     optional — dir to extract `gitleaks` into (default: cwd).
set -euo pipefail

GITLEAKS_VERSION="${GITLEAKS_VERSION:-8.30.1}"
DEST="${GITLEAKS_DEST:-.}"

# SHA-256 of the linux_x64 tarball, from checksums.txt. Refresh it on a version bump:
#   curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_checksums.txt" \
#     | grep "linux_x64.tar.gz"
declare -A GITLEAKS_SHA256=(
  ["8.30.1"]="551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
)

sha256="${GITLEAKS_SHA256[$GITLEAKS_VERSION]:-}"
if [[ -z "$sha256" ]]; then
  echo "Error: no pinned SHA-256 for gitleaks $GITLEAKS_VERSION." >&2
  echo "Add it to GITLEAKS_SHA256 in $0 from the release checksums file." >&2
  exit 1
fi

tarball="gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz"
url="https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/${tarball}"

curl --proto '=https' -fsSL --retry 6 --retry-all-errors --retry-delay 15 \
  --connect-timeout 30 -o "$tarball" "$url"

echo "${sha256}  ${tarball}" | sha256sum -c -

tar xzf "$tarball" -C "$DEST" gitleaks
