#!/usr/bin/env bash
# Install the pinned mergiraf onto PATH and bind the .gitattributes merge driver.
# Args: [dest-dir] (default /usr/local/bin). The anchor is the digest in tool-versions.sh,
# not the release manifest, which a re-tagger can re-publish.
set -euo pipefail

dest="${1:-/usr/local/bin}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

pins="${here}/../tool-versions.sh"
# Check first: a failed source aborts with no context.
[[ -f "$pins" ]] || {
  echo "install-mergiraf: ${pins} does not exist, so no pinned version or digest" >&2
  echo "  can be read; refusing to install an unverified binary." >&2
  exit 1
}
# shellcheck source=/dev/null
source "$pins"

# An absent or empty pin fails closed.
[[ -n "${MERGIRAF_VERSION:-}" && -n "${MERGIRAF_SHA256_linux_amd64:-}" ]] || {
  echo "install-mergiraf: MERGIRAF_VERSION / MERGIRAF_SHA256_linux_amd64 unset or empty in" >&2
  echo "  .github/tool-versions.sh; refusing to install an unverified binary. Set the version" >&2
  echo "  and its digest there together, from the release tarball's own sha256sum." >&2
  exit 1
}

# The skip compares the whole value, so a flag change rebinds. -t bounds a pathological
# parse, so the merge falls back to the git algorithm.
driver_args=" merge --git %O %A %B -s %S -x %X -y %Y -p %P -t 30000"

# Skip only when dest holds the pin, PATH resolves to it, and the driver binds it.
bound_driver="$(git config --local --get merge.mergiraf.driver 2>/dev/null)" || bound_driver=""
resolved_dir=""
if resolved="$(command -v mergiraf)"; then resolved_dir="$(cd "$(dirname "$resolved")" && pwd)"; fi
if [[ "$("${dest}/mergiraf" --version 2>/dev/null)" == "mergiraf ${MERGIRAF_VERSION#v}" ]]; then
  installed_dir="$(cd "$dest" && pwd)"
  want="${installed_dir}/mergiraf"
  if [[ "$resolved_dir" = "$installed_dir" && "$bound_driver" = "${want@Q}${driver_args}" ]]; then
    exit 0
  fi
fi

tarball="mergiraf_x86_64-unknown-linux-gnu.tar.gz"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

# --fail stops curl from saving an error page as the tarball.
curl -fsSL --retry 6 --retry-all-errors --retry-delay 15 --connect-timeout 30 \
  -o "${workdir}/${tarball}" \
  "https://codeberg.org/mergiraf/mergiraf/releases/download/${MERGIRAF_VERSION}/${tarball}"

# This refusal blocks a swapped, re-tagged or corrupted asset.
sha256sum --check <<<"${MERGIRAF_SHA256_linux_amd64}  ${workdir}/${tarball}"
tar xzf "${workdir}/${tarball}" -C "$workdir" mergiraf

# sudo only for a root-owned dest.
mkdir -p "$dest" # bare-mkdir-ok: `install` below is the post-condition and fails loudly
if [[ -w "$dest" ]]; then
  install -m 0755 "${workdir}/mergiraf" "${dest}/mergiraf"
else
  sudo install -m 0755 "${workdir}/mergiraf" "${dest}/mergiraf"
fi

# A refusal after the install unbinds, so no merge runs a rejected binary.
unbind_driver() {
  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 0
  # --local on both, so the read sees what `--unset` removes.
  git config --local --get merge.mergiraf.driver >/dev/null || return 0
  git config --local --unset merge.mergiraf.driver
}

# Bare `mergiraf`, which the resolver calls, must be THIS vetted binary.
dest_dir="$(cd "$dest" && pwd)"
mergiraf_bin="${dest_dir}/mergiraf"
resolved="$(command -v mergiraf)" || resolved=""
[[ -n "$resolved" && "$(cd "$(dirname "$resolved")" && pwd)" = "$dest_dir" ]] || {
  echo "install-mergiraf: installed ${mergiraf_bin}, but 'mergiraf' on PATH resolves to" >&2
  echo "  '${resolved:-nothing}'; refusing to certify a binary this run did not verify." >&2
  unbind_driver
  exit 1
}

# Prove the contract: `solve -p` prints the merge and exits 0 only when it resolved all.
probe="${workdir}/contract.json"
printf '%s\n' '{' '<<<<<<< ours' '  "a": 1,' '||||||| base' '=======' '  "b": 2,' '>>>>>>> theirs' '  "c": 3' '}' >"$probe"
solved="$("$mergiraf_bin" solve -p "$probe")" || {
  echo "install-mergiraf: 'mergiraf solve -p' exited non-zero on a conflict it must resolve —" >&2
  echo "  the ${MERGIRAF_VERSION} CLI contract template-sync-resolve.sh depends on has changed." >&2
  unbind_driver
  exit 1
}
[[ "$solved" != *'<<<<<<<'* && "$solved" == *'"a": 1'* && "$solved" == *'"b": 2'* ]] || {
  echo "install-mergiraf: 'mergiraf solve -p' reported success without merging both sides of the" >&2
  echo "  probe conflict; refusing to install a binary the structural pre-pass cannot trust. Got:" >&2
  printf '%s\n' "$solved" >&2
  unbind_driver
  exit 1
}
"$mergiraf_bin" --version

# Bind an absolute path: git config outlives one shell's PATH. A failing driver is a
# conflict, not a fallback to the line merge.
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
  echo "install-mergiraf: not inside a git work tree, so the merge driver was not registered;"
  echo "  the binary is installed and usable. Re-run this from a checkout to bind the driver."
  exit 0
}
git config merge.mergiraf.name "mergiraf structured merge"
# @Q quotes the path for git's shell.
git config merge.mergiraf.driver "${mergiraf_bin@Q}${driver_args}"
