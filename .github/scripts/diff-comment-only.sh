#!/usr/bin/env bash
# Exit 0 iff every added/removed line in `git diff BASE_SHA...HEAD_SHA -- <files>` is blank
# or a comment for that file's language. Exit 1 at the first substantive line, or when a
# file with no comment syntax changed at all. An ADVISORY decide-gated workflow
# (decide-reusable-diff.sh) uses it to skip its expensive sampling on comment churn.
#
# SAFE DIRECTION, load-bearing: a real code line never begins with a comment marker, so a
# substantive change never reads as comment-only. The only misread is comment→substantive,
# which only over-runs the advisory workflow. An inline comment (`code  # note`) counts as
# substantive. A shebang opens with a comment marker, so a changed `#!` line is substantive.
# This one-way safety is why a caller can trust a marker table instead of a parser.
#
# Env: BASE_SHA, HEAD_SHA (the PR's merge-base range endpoints).
# Args: the files to inspect (already filtered to the workflow's paths-regex).
set -eo pipefail

# ERE for a whitespace-trimmed comment-opening line, or empty when the language has no
# comments, so ANY change is substantive. The C-style set matches `//`, `/*`, and JSDoc
# lines: `* `, a lone `*`, or `*/`. A `*` glued to an identifier (`*gen() {`) is code.
comment_re_for() {
  case "$1" in
  *.py | *.py.tmpl | *.sh | *.bash | *.yaml | *.yml | *.txt | *.toml | *.cfg | *.ini | *.conf | *.env | Dockerfile | */Dockerfile | *.dockerfile)
    echo '^#'
    ;;
  *.mjs | *.cjs | *.js | *.mts | *.cts | *.ts | *.json5)
    echo '^(//|/\*|\* |\*/|\*$)'
    ;;
  *)
    # Extensionless shell entry points (.hooks/pre-push) name their language in the shebang.
    _shebang_comment_re "$1"
    ;;
  esac
}

# `^#` when the first line of FILE is a shebang for an interpreter with `#` comments, else
# empty. Only those interpreters keep the one-way safety above. The file is read at
# HEAD_SHA, because a caller may judge a range in a bare or detached checkout.
_shebang_comment_re() {
  local first interp w
  local -a words=()
  # allow-exit-suppress: a missing file or an unterminated first line leaves `first` unset.
  # The fallback below reads that as "no recognized shebang", the safe all-substantive verdict.
  IFS= read -r first < <(git show "$HEAD_SHA:$1" 2>/dev/null) || true
  if [[ "$first" != '#!'* ]]; then
    echo ''
    return
  fi
  # Match the interpreter word alone. `env` names the interpreter in its first non-option
  # word (`#!/usr/bin/env -S python3 -u`). `env VAR=1 python3` yields `VAR=1`, which
  # matches nothing and keeps the safe all-substantive verdict.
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
  # No comment syntax: any content change is substantive.
  if [[ -z "$re" ]]; then
    git diff --quiet "$BASE_SHA...$HEAD_SHA" -- "$file" || exit 1
    continue
  fi
  # Walk the diff hunk-aware: the changed lines are the +/- lines after an `@@` header.
  # A header filter would also drop a content line such as `---extra-index-url` (a removed
  # `--extra-index-url`), and misread a real removal as comment-only.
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
    # A changed shebang changes what the file executes as. This refusal stops an
    # interpreter swap on a trust-boundary script from reading as comment churn.
    [[ "$trimmed" == '#!'* ]] && exit 1
    grep -qE "$re" <<<"$trimmed" && continue # comment line
    exit 1                                   # a substantive line — run the workflow
  done < <(git diff "$BASE_SHA...$HEAD_SHA" -- "$file")
  if [[ "$saw_body" -eq 0 ]]; then
    # No hunk body lines but the file still differs: a mode-only or binary change,
    # which is substantive. The caller passes only changed files.
    git diff --quiet "$BASE_SHA...$HEAD_SHA" -- "$file" || exit 1
  fi
done
exit 0
