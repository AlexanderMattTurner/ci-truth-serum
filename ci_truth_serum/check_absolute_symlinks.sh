#!/usr/bin/env bash
# Reject a tracked symlink that a fresh clone cannot follow:
#   * an ABSOLUTE target, which exists only on the author's machine;
#   * a target that git IGNORES (`node_modules/x`), which a clone never has.
# Git's own ignore rules judge the second case.

set -euo pipefail

# Write the index to a file: a process substitution hides a git failure.
index_file=$(mktemp "${TMPDIR:-/tmp}/cts-absolute-symlinks.XXXXXX")
trap 'rm -f "${index_file}"' EXIT
git ls-files -s -z >"${index_file}"

violations=""
# Split each `-z` entry with parameter expansion: a fork per field costs a
# minute on a large index. The path is the text after the first tab, byte-exact.
while IFS= read -r -d '' entry; do
  meta="${entry%%$'\t'*}"
  path="${entry#*$'\t'}"
  mode="${meta%% *}"
  [[ "${mode}" = "120000" ]] || continue
  hash="${meta#* }"
  hash="${hash%% *}"
  # The `x` keeps trailing newlines. The `&&` keeps cat-file's status for `set -e`.
  target=$(git cat-file blob "${hash}" && printf x)
  target="${target%x}"
  case "${target}" in
  /*)
    violations="${violations}${path} -> ${target} (absolute path)"$'\n'
    continue
    ;;
  *) : ;; # relative targets are portable — judged against .gitignore below
  esac

  # Join the target to the LINK's directory lexically. BSD `realpath` has no
  # `-m`, and `realpath` follows symlinks that a fresh clone does not have.
  # Each split keeps a newline in a name.
  case "${path}" in
  */*) dir="${path%/*}" ;;
  *) dir="." ;;
  esac
  resolved=""
  IFS='/' read -r -d '' -a segments < <(printf '%s\0' "${dir}/${target}")
  for segment in "${segments[@]}"; do
    case "${segment}" in
    "" | .) : ;;
    ..)
      case "${resolved}" in
      "" | .. | ../*) resolved="${resolved:+${resolved}/}.." ;;
      */*) resolved="${resolved%/*}" ;;
      *) resolved="" ;;
      esac
      ;;
    *) resolved="${resolved:+${resolved}/}${segment}" ;;
    esac
  done
  # A target outside the repository has no .gitignore verdict.
  case "${resolved}" in
  "" | ../* | /*) continue ;;
  *) : ;;
  esac

  # Ask git about each prefix, shortest first: `git check-ignore` refuses a path
  # beyond a symlink. An exit other than 0 or 1 is a git fault.
  ignored=""
  prefix=""
  IFS='/' read -r -d '' -a parts < <(printf '%s\0' "${resolved}")
  for part in "${parts[@]}"; do
    prefix="${prefix:+${prefix}/}${part}"
    rc=0
    git check-ignore -q -- "${prefix}" || rc=$?
    case "${rc}" in
    0)
      ignored="${prefix}"
      break
      ;;
    1) : ;; # no rule covers this prefix; try the next one
    *)
      echo "check-absolute-symlinks: git check-ignore failed (${rc}) on ${prefix}" >&2
      exit "${rc}"
      ;;
    esac
    # Git refuses each deeper prefix past a symlink. An `if` survives `set -e`.
    if [[ -L "${prefix}" ]]; then
      break
    fi
  done
  if [[ "${ignored}" != "" ]]; then
    violations="${violations}${path} -> ${target} (git ignores ${ignored})"$'\n'
  fi
done <"${index_file}"

if [[ "${violations}" != "" ]]; then
  echo "::error::Tracked symlinks resolve to paths a fresh clone does not have:"
  printf '%s' "${violations}"
  exit 1
fi
