#!/usr/bin/env bash
# Install the pinned mergiraf binary onto PATH. Args: [dest-dir] (default
# /usr/local/bin, which is on PATH on every hosted runner).
#
# mergiraf backs the structural tier of template-sync-resolve.sh. That syntax-aware merge
# resolves the structural conflicts, so only semantic conflicts reach the paid model tier.
# It also backs every merge in this checkout, because it registers the driver that
# .gitattributes names. The version and the tarball SHA-256 live in .github/tool-versions.sh.
# That digest is the anchor, and the release's own checksum manifest is not. Anyone who can
# re-tag the release can also re-publish a manifest from the same tag.
set -euo pipefail

dest="${1:-/usr/local/bin}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

pins="${here}/../tool-versions.sh"
# Check the file BEFORE the source. Under `set -euo pipefail`, a source of a missing file
# aborts at once, and the consumer sees only "No such file or directory".
[[ -f "$pins" ]] || {
  echo "install-mergiraf: ${pins} does not exist, so no pinned version or digest" >&2
  echo "  can be read; refusing to install an unverified binary." >&2
  exit 1
}
# shellcheck source=/dev/null
source "$pins"

# An absent or empty pin fails closed. A supply-chain check must not pass because its input
# went missing.
[[ -n "${MERGIRAF_VERSION:-}" && -n "${MERGIRAF_SHA256_linux_amd64:-}" ]] || {
  echo "install-mergiraf: MERGIRAF_VERSION / MERGIRAF_SHA256_linux_amd64 unset or empty in" >&2
  echo "  .github/tool-versions.sh; refusing to install an unverified binary. Set the version" >&2
  echo "  and its digest there together, from the release tarball's own sha256sum." >&2
  exit 1
}

# Spelled once, so the skip below compares the WHOLE bound value with the bind at the end.
# A path-only match keeps an old argument string after a flag or timeout changes.
# --git overwrites the left revision in place. -t bounds a pathological parse, so the merge
# falls back to the git algorithm.
driver_args=" merge --git %O %A %B -s %S -x %X -y %Y -p %P -t 30000"

# Already done: the destination holds the PINNED version, bare `mergiraf` resolves to it,
# and this checkout binds the driver to it. The PATH condition is necessary, because the
# environment changes between runs. Without it, a skip certifies a foreign mergiraf.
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

# --fail makes a 5xx an error, and the retry flags retry it. Without --fail, curl saves the
# error page as the tarball. The private directory keeps other writers away from the bytes.
curl -fsSL --retry 6 --retry-all-errors --retry-delay 15 --connect-timeout 30 \
  -o "${workdir}/${tarball}" \
  "https://codeberg.org/mergiraf/mergiraf/releases/download/${MERGIRAF_VERSION}/${tarball}"

# This refusal blocks a swapped, re-tagged or corrupted asset. The digest is the reviewed
# one from tool-versions.sh, so a mismatch aborts the install.
sha256sum --check <<<"${MERGIRAF_SHA256_linux_amd64}  ${workdir}/${tarball}"
tar xzf "${workdir}/${tarball}" -C "$workdir" mergiraf

# sudo only when the destination is not writable: a hosted runner has a root-owned
# /usr/local/bin, and a local checkout can write to a user-owned dir.
mkdir -p "$dest" # bare-mkdir-ok: `install` below is the post-condition and fails loudly
if [[ -w "$dest" ]]; then
  install -m 0755 "${workdir}/mergiraf" "${dest}/mergiraf"
else
  sudo install -m 0755 "${workdir}/mergiraf" "${dest}/mergiraf"
fi

# The refusals below fire after the install. A driver bound by an earlier run would then
# send every merge to a rejected binary. Unbinding restores the git line merge.
unbind_driver() {
  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 0
  # --local on BOTH: this script binds only locally, and `--unset` writes to local scope.
  # An all-scope read could see a global binding, then unset nothing.
  git config --local --get merge.mergiraf.driver >/dev/null || return 0
  git config --local --unset merge.mergiraf.driver
}

# The guard checks the post-condition: bare `mergiraf` must be THIS binary.
# template-sync-resolve.sh calls the bare command. A destination off PATH leaves it with no
# binary, and another mergiraf earlier on PATH runs a version that no digest vetted.
dest_dir="$(cd "$dest" && pwd)"
mergiraf_bin="${dest_dir}/mergiraf"
resolved="$(command -v mergiraf)" || resolved=""
[[ -n "$resolved" && "$(cd "$(dirname "$resolved")" && pwd)" = "$dest_dir" ]] || {
  echo "install-mergiraf: installed ${mergiraf_bin}, but 'mergiraf' on PATH resolves to" >&2
  echo "  '${resolved:-nothing}'; refusing to certify a binary this run did not verify." >&2
  unbind_driver
  exit 1
}

# Prove the CLI contract that the resolver uses: `solve -p` prints the merge on stdout and
# exits 0 only when it resolved everything. Drift would send every conflict to the paid pass
# with no red. The probe takes one key from each side, so a build that strips markers fails.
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

# Register the merge driver that .gitattributes names, so every merge here is syntax-aware.
# The name binds only to a binary that passed the contract above. A checkout without
# mergiraf leaves it unbound, and git falls back to the text driver. The value names an
# ABSOLUTE path, because git config outlives the PATH of one shell. A failing driver is a
# conflict, not a fallback to the line merge.
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
  echo "install-mergiraf: not inside a git work tree, so the merge driver was not registered;"
  echo "  the binary is installed and usable. Re-run this from a checkout to bind the driver."
  exit 0
}
git config merge.mergiraf.name "mergiraf structured merge"
# @Q shell-quotes the path. git hands this value to a shell, so a space would split it.
git config merge.mergiraf.driver "${mergiraf_bin@Q}${driver_args}"
