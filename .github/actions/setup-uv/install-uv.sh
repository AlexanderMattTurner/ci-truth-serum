#!/usr/bin/env bash
# Install the pinned uv release, verified against a committed SHA-256, and leave
# `uv`/`uvx` in DEST. This file is the one home of the uv pin and its digests.
#
# Why not astral-sh/setup-uv: it fetches a manifest on every job, with a 5-second
# timeout and no retry (v8.3.2). A ~90-leg matrix then often goes red. This script
# derives the URL from the pin, retries, and tries two hosts.
#
# Env:
#   UV_VERSION  optional — override the pinned release (no leading v).
#   UV_DEST     optional — dir to install `uv`/`uvx` into (default: cwd).
set -euo pipefail

UV_VERSION="${UV_VERSION:-0.11.31}"
DEST="${UV_DEST:-.}"

# SHA-256 of uv-<target>.tar.gz by "<version>|<target>". Refresh all on a bump:
#   for t in x86_64-unknown-linux-gnu aarch64-unknown-linux-gnu; do
#     curl -fsSL "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${t}.tar.gz.sha256"
#   done
declare -A UV_SHA256=(
  ["0.11.31|x86_64-unknown-linux-gnu"]="8cc1cd82d434ec565376f98bd938d4b715b5791a80ff2d3aa78821cf85091b4b"
  ["0.11.31|aarch64-unknown-linux-gnu"]="d74f23949fd07be4970f293d06ca99d87cd2a78a341c3d7b7fc0df7bc2d8a145"
)

machine="$(uname -m)"
case "$machine" in
x86_64 | amd64) target="x86_64-unknown-linux-gnu" ;;
aarch64 | arm64) target="aarch64-unknown-linux-gnu" ;;
*)
  echo "Error: no pinned uv artifact for machine '${machine}'." >&2
  echo "Add its target to UV_SHA256 in $0, or run this job on x86_64/aarch64 Linux." >&2
  exit 1
  ;;
esac

sha256="${UV_SHA256["${UV_VERSION}|${target}"]:-}"
if [[ -z "$sha256" ]]; then
  echo "Error: no pinned SHA-256 for uv ${UV_VERSION} (${target})." >&2
  echo "Add it to UV_SHA256 in $0 from the release's .sha256 file." >&2
  exit 1
fi

# Stage outside the checkout, so a failure leaves no stray file.
staging="$(mktemp -d)"
trap 'rm -rf "${staging}"' EXIT

tarball="${staging}/uv-${target}.tar.gz"
# Both hosts publish the same bytes, so one digest covers either.
hosts=(
  "https://releases.astral.sh/github/uv/releases/download/${UV_VERSION}"
  "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}"
)

source_host=""
for host in "${hosts[@]}"; do
  if curl --proto '=https' -fsSL --retry 6 --retry-all-errors --retry-delay 5 \
    --connect-timeout 30 -o "$tarball" "${host}/uv-${target}.tar.gz"; then
    source_host="$host"
    break
  fi
  echo "Warning: uv ${UV_VERSION} download from ${host} failed; trying the next host." >&2
done

if [[ -z "$source_host" ]]; then
  echo "Error: uv ${UV_VERSION} (${target}) could not be downloaded from any published host." >&2
  exit 1
fi

echo "${sha256}  ${tarball}" | sha256sum -c -

mkdir -p "$DEST"
[[ -d "$DEST" ]] || {
  echo "Error: could not create ${DEST}." >&2
  exit 1
}
# Strip the uv-<target>/ directory, so DEST goes on PATH as-is.
tar xzf "$tarball" -C "$DEST" --strip-components=1 \
  "uv-${target}/uv" "uv-${target}/uvx"

# Fail here, not later as "uv: command not found" elsewhere.
for binary in uv uvx; do
  if [[ ! -x "${DEST}/${binary}" ]]; then
    echo "Error: ${DEST}/${binary} is missing or not executable after extracting the uv ${UV_VERSION} archive." >&2
    exit 1
  fi
done

echo "Installed uv ${UV_VERSION} (${target}) from ${source_host} into ${DEST}"
