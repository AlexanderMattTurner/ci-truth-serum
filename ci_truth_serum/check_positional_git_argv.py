#!/usr/bin/env python3
"""Ban a test that models git's argv POSITIONALLY.

A wrapper can put a variable number of global options between ``git`` and its
subcommand (``--no-pager``, config overrides). An assertion on ``argv[0]`` then
goes red. A shell git stub keyed on ``"$1"`` goes silent: it stops intercepting,
and its test passes and asserts nothing. The check flags two shapes in a test file:

* a comparison or ``startswith`` that anchors a command line at ``git <subcommand>``.
* a shell fragment in a string literal that tests ``$1`` against a git-only name
  (``[ "$1" = ls-remote ]``, a ``case "$1" in rev-parse)`` arm).

To fix a finding, search the recorded argv for the subcommand token.
``_cts_comments`` tokenizes the file, so a docstring or ``#`` note is not a
finding. Each fragment is one line of shell, so the check reads the decoded
literal line by line instead of a bash tree. Only test paths are scanned
(``_cts_sources.is_test_path``).

Known gaps: a stub keyed on a name that other CLIs share (``fetch``, ``log``)
passes, and the ``{…}`` segment of an f-string is not read.

Opt out with ``# allow-positional-git-argv: <reason>`` on the line or the line
above. Each ``--subcommand NAME`` adds a name to the git-only set.
"""

import argparse
import io
import re
import sys
import tokenize
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import comment_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_test_path, source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-positional-git-argv"

# Subcommand names unique to git, so a `"$1"` match on one is a git stub for sure.
_GIT_ONLY_SUBCOMMANDS = frozenset(
    {
        "rev-parse",
        "rev-list",
        "ls-remote",
        "ls-files",
        "ls-tree",
        "for-each-ref",
        "symbolic-ref",
        "show-ref",
        "update-ref",
        "merge-base",
        "hash-object",
        "write-tree",
        "commit-tree",
        "cat-file",
        "check-ignore",
        "diff-index",
        "diff-tree",
        "diff-files",
        "format-patch",
        "range-diff",
        "whatchanged",
        "cherry-pick",
        "reflog",
        "worktree",
    }
)


def _subcommand_alt(subcommands: frozenset[str]) -> str:
    return "|".join(re.escape(s) for s in sorted(subcommands))


# `ln.startswith("git fetch …")` / `line == "git rev-parse …"`. `(?!-)` keeps
# `startswith("git --no-pager")`-style global-option checks out of scope.
_ANCHORED_COMMAND_LINE = re.compile(
    r"""(?:\.startswith\(|[=!]=\s*)\s*(?:[a-zA-Z]{0,2})?(?:['"])git\s+(?!-)"""
)


def _positional_test_re(subcommands: frozenset[str]) -> "re.Pattern[str]":
    """`[ "$1" = ls-remote ]`, `[[ "$2" == "rev-parse" ]]`, `case "$1" in
    rev-parse)`."""
    return re.compile(
        rf""""\$[1-9]"\s*(?:==?|in)\s*['"]?(?:{_subcommand_alt(subcommands)})\b"""
    )


def _case_arm_re(subcommands: frozenset[str]) -> "re.Pattern[str]":
    return re.compile(
        rf"""^\s*(?:{_subcommand_alt(subcommands)})(?:\s*\|[\w|\s-]*)?\)"""
    )


# A `case "$1" in` whose arms sit on later lines, closed by `esac`.
_CASE_ON_POSITIONAL = re.compile(r"""case\s+"\$[1-9]"\s+in""")
# The WORD `esac`, so a longer identifier does not close the window early.
_CASE_END = re.compile(r"\besac\b")

# The prefix and opening quote(s) of a string literal, at the tokenizer's start column.
_QUOTE_OPENER = re.compile(r"^[a-zA-Z]{0,2}(?:'''|\"\"\"|'|\")")


def _string_starts(text: str) -> dict[int, int]:
    """1-based physical line -> the column where a STRING token BEGINS on that
    line. Empty when the tokenizer cannot read the source, so every line is
    then plain text.
    """
    starts: dict[int, int] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.STRING:
                starts.setdefault(tok.start[0], tok.start[1])
    except (tokenize.TokenError, SyntaxError):
        return {}
    return starts


def _shell_text(line: str, start_col: int | None) -> str:
    """LINE without its string literal's prefix and opening quote, or LINE
    stripped when no string token starts on it."""
    if start_col is None:
        return line.strip()
    opener = _QUOTE_OPENER.match(line[start_col:])
    content_start = start_col + (opener.end() if opener else 0)
    return line[content_start:].rstrip()


def _code_view(physical: list[str], comments: dict[int, str]) -> list[str]:
    """PHYSICAL with each line's trailing comment cut off."""
    return [
        line[: len(line) - len(comments[i])] if i in comments else line
        for i, line in enumerate(physical, 1)
    ]


def violations(
    text: str,
    path: str = "test.py",
    subcommands: frozenset[str] = _GIT_ONLY_SUBCOMMANDS,
) -> list[int]:
    """1-based line numbers that index into git's argv positionally, unannotated."""
    comments = comment_lines(text, path)
    physical = source_lines(text, path)
    code = _code_view(physical, comments)
    starts = _string_starts(text)
    positional_test = _positional_test_re(subcommands)
    case_arm = _case_arm_re(subcommands)
    hits: list[int] = []
    in_case = False
    for lineno, line in enumerate(code, 1):
        if _CASE_ON_POSITIONAL.search(line):
            in_case = True
        # A whole `case … esac` on one line leaves no window open below it.
        if _CASE_END.search(line):
            in_case = False
        if annotated_near(physical, lineno, OPT_OUT, comments=comments):
            continue
        if _ANCHORED_COMMAND_LINE.search(line) or positional_test.search(line):
            hits.append(lineno)
            continue
        if in_case and case_arm.match(_shell_text(line, starts.get(lineno))):
            hits.append(lineno)
    return hits


MESSAGE = (
    "this models git's argv positionally, but a wrapper can insert a variable "
    "number of global options before the subcommand — an assertion anchored "
    "this way goes red and a `$1`-keyed git stub goes SILENTLY vacuous. Locate "
    "the subcommand instead of indexing to it, or annotate "
    f"`# {OPT_OUT}: <reason>`."
)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--subcommand",
        action="append",
        default=[],
        metavar="NAME",
        dest="extra_subcommands",
        help="an additional git-only subcommand name (repeatable); extends "
        "the built-in set rather than replacing it",
    )
    parser.add_argument("files", nargs="*")
    args = parser.parse_args(argv)
    if not args.files:
        print(
            "check_positional_git_argv: no files to scan. This check reads "
            "only the paths you give it, so an empty run would report a "
            "clean pass over nothing.",
            file=sys.stderr,
        )
        return 2
    subcommands = _GIT_ONLY_SUBCOMMANDS | frozenset(args.extra_subcommands)
    status = 0
    for path in args.files:
        if not is_test_path(path):
            continue
        text = read_text_or_none(path)
        if text is None:
            continue  # a deleted/renamed path pre-commit may still list
        for lineno in violations(text, path, subcommands):
            print(f"{path}:{lineno}: {MESSAGE}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
