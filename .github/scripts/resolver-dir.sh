#!/usr/bin/env bash
# Emit `dir=` on $GITHUB_OUTPUT: the directory of the resolver scripts.
# The resolver's own repository reads its checkout in place, at the sha under test.
# A clone there would fetch the last release, so a PR that changes the resolver
# would run the previous release's copy against its own diff. Another repository
# clones the sha the caller's `uses:` pins, because its synced copy can drift.
#
# Env: GITHUB_OUTPUT, GITHUB_REPOSITORY, RUNNER_TEMP, RESOLVER_REPOSITORY, and:
#   RESOLVER_PATHS        the paths the caller's steps name; checked in every tree.
#                         The caller can be newer than the pin it is served.
#   RESOLVER_SPARSE_PATHS their import closure; checked only in a sparse checkout.
#                         A whole commit agrees with itself, so demanding its
#                         closure would refuse a working tree.
set -euo pipefail

: "${GITHUB_OUTPUT:?GITHUB_OUTPUT required}"
: "${GITHUB_REPOSITORY:?GITHUB_REPOSITORY required — it decides whether this checkout IS the resolver}"
: "${RUNNER_TEMP:?RUNNER_TEMP required}"
: "${RESOLVER_REPOSITORY:?RESOLVER_REPOSITORY required — the repository that ships the resolver}"
: "${RESOLVER_PATHS:?RESOLVER_PATHS required — name the resolver files this job reads}"

# Fail early on a missing file, not with a later "No such file".
require_paths() {
  local root="$1" label="$2" list="$3" rel
  local -a wanted
  read -ra wanted <<<"$list"
  [[ ${#wanted[@]} -gt 0 ]] || {
    echo "::error::${label} is blank — name the resolver files this job reads" >&2
    return 1
  }
  for rel in "${wanted[@]}"; do
    [[ -f "${root}/${rel}" ]] || {
      echo "::error::${root} carries no ${rel}, which this job reads" >&2
      return 1
    }
  done
}

# The list can name a file one commit ahead of the checkout. So fail only on a
# tracked file the disk lacks: the sparse-checkout list dropped it.
require_fetched() {
  local root="$1" list="$2" rel
  local -a wanted
  read -ra wanted <<<"$list"
  [[ ${#wanted[@]} -gt 0 ]] || {
    echo "::error::RESOLVER_SPARSE_PATHS is blank — a sparse checkout must name the import closure it fetches" >&2
    return 1
  }
  for rel in "${wanted[@]}"; do
    [[ -f "${root}/${rel}" ]] && continue
    if git ls-files --error-unmatch -- "${root}/${rel}" >/dev/null 2>&1; then
      echo "::error::${root} carries no ${rel}, which this job reads — the sparse-checkout list dropped a tracked file" >&2
      return 1
    fi
  done
}

# Repository names are case-insensitive.
if [[ "${GITHUB_REPOSITORY,,}" == "${RESOLVER_REPOSITORY,,}" ]]; then
  require_paths ".github/resolver" RESOLVER_PATHS "$RESOLVER_PATHS"
  # Ask git, not the caller, so a sparse checkout cannot skip the closure list.
  if [[ "$(git config --get --type=bool --default false core.sparseCheckout)" == "true" ]]; then
    : "${RESOLVER_SPARSE_PATHS:?RESOLVER_SPARSE_PATHS required — a sparse checkout must name the import closure it fetches}"
    require_fetched ".github/resolver" "$RESOLVER_SPARSE_PATHS"
  fi
  printf 'dir=%s\n' "${PWD}/.github/resolver" >>"$GITHUB_OUTPUT"
  exit 0
fi

ref="$(python3 .github/scripts/resolver-ref.py)"
dest="${RUNNER_TEMP}/resolver"
# 60 seconds each: the pair takes 120 of the tightest job's 300. A cancelled job reports
# nothing.
timeout --kill-after=30 60 git clone --no-tags --no-checkout --filter=blob:none \
  "https://github.com/${RESOLVER_REPOSITORY}.git" "$dest"
timeout --kill-after=30 60 git -C "$dest" fetch --depth 1 origin "$ref"
git -C "$dest" checkout --detach FETCH_HEAD

require_paths "${dest}/.github/resolver" RESOLVER_PATHS "$RESOLVER_PATHS"
printf 'dir=%s\n' "${dest}/.github/resolver" >>"$GITHUB_OUTPUT"
