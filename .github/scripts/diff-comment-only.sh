#!/usr/bin/env bash
# Exit 0 iff each changed line in `git diff BASE_SHA...HEAD_SHA -- <files>` is blank or a
# comment, else exit 1. A code line never opens with a comment marker, so the only misread
# over-runs an advisory workflow. An inline comment or a changed `#!` line is substantive.
# Env: BASE_SHA, HEAD_SHA. Args: the files to inspect.
set -eo pipefail

# ERE for a comment line; empty means no comments. `*gen() {` is code.
comment_re_for() {
  case "$1" in
  *.py | *.py.tmpl | *.sh | *.bash | *.yaml | *.yml | *.txt | *.toml | *.cfg | *.ini | *.conf | *.env | Dockerfile | */Dockerfile | *.dockerfile)
    echo '^#'
    ;;
  *.mjs | *.cjs | *.js | *.mts | *.cts | *.ts | *.json5)
    echo '^(//|/\*|\* |\*/|\*$)'
    ;;
  *)
    _shebang_comment_re "$1"
    ;;
  esac
}

# `^#` for a shebang whose interpreter has `#` comments. Read at HEAD_SHA: no worktree.
_shebang_comment_re() {
  local first interp w
  local -a words=()
  # allow-exit-suppress: an unset `first` reads as no shebang, the safe verdict.
  IFS= read -r first < <(git show "$HEAD_SHA:$1" 2>/dev/null) || true
  if [[ "$first" != '#!'* ]]; then
    echo ''
    return
  fi
  # After `env`, take the first non-option word; `VAR=1` matches nothing, which is safe.
  read -r -a words <<<"${first#'#!'}" # default IFS: splits on spaces and tabs
  interp="${words[0]##*/}"
  if [[ "$interp" == env ]]; then
    for w in "${words[@]:1}"; do
      [[ "$w" == -* ]] && continue
      interp="${w##*/}"
      break
    done
  fi
  case "$interp" in
  *sh | python | python[0-9]*)
    echo '^#'
    ;;
  *) echo '' ;;
  esac
}

for file in "$@"; do
  [[ -z "$file" ]] && continue
  re="$(comment_re_for "$file")"
  if [[ -z "$re" ]]; then
    git diff --quiet "$BASE_SHA...$HEAD_SHA" -- "$file" || exit 1
    continue
  fi
  # Only +/- lines after `@@` count; a removed `--x` line shows as `---x`.
  saw_body=0
  in_hunk=0
  while IFS= read -r line; do
    if [[ "$line" == @@* ]]; then
      in_hunk=1
      continue
    fi
    [[ "$in_hunk" -eq 1 ]] || continue # pre-first-hunk file headers / metadata
    case "$line" in
    [+-]*) ;;      # an added/removed content line
    *) continue ;; # context (' ' prefix) or "\ No newline at end of file"
    esac
    saw_body=1
    body="${line:1}"                           # drop the +/- column
    trimmed="${body#"${body%%[![:space:]]*}"}" # strip leading whitespace
    [[ -z "$trimmed" ]] && continue            # blank line
    # An interpreter swap is not comment churn.
    [[ "$trimmed" == '#!'* ]] && exit 1
    grep -qE "$re" <<<"$trimmed" && continue # comment line
    exit 1                                   # a substantive line — run the workflow
  done < <(git diff "$BASE_SHA...$HEAD_SHA" -- "$file")
  if [[ "$saw_body" -eq 0 ]]; then
    # A mode or binary change is substantive.
    git diff --quiet "$BASE_SHA...$HEAD_SHA" -- "$file" || exit 1
  fi
done
exit 0
