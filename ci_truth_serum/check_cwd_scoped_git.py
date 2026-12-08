#!/usr/bin/env python3
"""Fail when a Python module builds a ``git`` command line that names no repository.

Such an argv acts on whatever directory the process is in. A helper that ran
``subprocess.run(["git", *args])`` with ``["merge", "--abort"]`` aborted a
developer's own merge from inside a test.

A git call names its repository with ``-C`` as the argv's first option, or with
the call's own ``cwd=``. The check exempts a call whose every possible subcommand
only reads. An unknown or unreadable subcommand, as in ``["git", *args]``, counts
as a writer. The check finds the argv with ``ast``, so a ``git`` string in a log
message is data. It misses an argv built before the call (``cmd = [...]``).

Opt out with ``# cwd-git-ok: <reason>`` on the call's line or the line above.
``--read-only-subcommand NAME`` (repeatable) adds a read-only verb that this
repository trusts.
"""

import argparse
import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import lines, parse_whole, walk  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import py_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "cwd-git-ok"

# Subcommands that only READ. Any other subcommand must name its repository.
# ``--read-only-subcommand`` adds to this set and never replaces it.
READ_ONLY = frozenset(
    {
        "cat-file",
        "check-attr",
        "check-ignore",
        "config",
        "diff",
        "diff-tree",
        "for-each-ref",
        "grep",
        "hash-object",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge-base",
        "name-rev",
        "rev-list",
        "rev-parse",
        "show",
        "show-ref",
        "status",
        "symbolic-ref",
        "var",
        "version",
    }
)

# Git's own global options that take their value as the NEXT argv element. That
# value, as in `git -c k=<f-string> ls-remote`, is not the subcommand.
_VALUE_TAKING_GLOBALS = frozenset({"-c", "--config-env"})

# A subcommand slot that the check cannot read, such as a splat. It matches no
# verb, so it fails closed. ``None`` means no subcommand, as in ``["git"]``.
_UNRESOLVED = "\0unresolved"


def _argv_node(node: ast.Call) -> ast.expr | None:
    """The first positional argument of a call, also when spelled ``args=``."""
    if node.args:
        return node.args[0]
    for keyword in node.keywords:
        if keyword.arg == "args":
            return keyword.value
    return None


def _git_argv(node: ast.Call) -> ast.List | ast.Tuple | None:
    """The argv sequence literal of a subprocess call whose program is ``git``."""
    argv = _argv_node(node)
    if not isinstance(argv, (ast.List, ast.Tuple)) or not argv.elts:
        return None
    first = argv.elts[0]
    if isinstance(first, ast.Constant) and first.value == "git":
        return argv
    return None


def _names_a_repo(node: ast.Call, argv: ast.List | ast.Tuple) -> bool:
    """Whether the call names the repository it acts on.

    Only a ``-C`` as the first option counts, because a later one follows the
    subcommand.
    """
    if any(keyword.arg == "cwd" for keyword in node.keywords):
        return True
    if len(argv.elts) < 2:
        return False
    second = argv.elts[1]
    return isinstance(second, ast.Constant) and second.value == "-C"


def _subcommand(argv: ast.List | ast.Tuple) -> str | None:
    """The git subcommand this argv runs, :data:`_UNRESOLVED`, or ``None`` for
    none at all.
    """
    skip = False
    for element in argv.elts[1:]:
        if skip:
            skip = False
            continue
        if not isinstance(element, ast.Constant) or not isinstance(element.value, str):
            return _UNRESOLVED
        word = element.value
        if word in _VALUE_TAKING_GLOBALS:
            skip = True
            continue
        if word.startswith("-"):
            continue
        return word
    return None


def _creates_its_own_repo(argv: ast.List | ast.Tuple) -> bool:
    """Whether this argv CREATES a repository outside the process directory.

    ``git clone`` always writes a new directory. ``git init`` counts only when
    the argv ends in a built path, because ``git init -b main`` ends in a literal.
    """
    subcommand = _subcommand(argv)
    if subcommand == "clone":
        return True
    if subcommand == "init":
        return not isinstance(argv.elts[-1], ast.Constant)
    return False


def _writes(argv: ast.List | ast.Tuple, read_only: frozenset[str]) -> bool:
    """Whether this argv needs a repository, i.e. can run something that writes."""
    subcommand = _subcommand(argv)
    return subcommand is not None and subcommand not in read_only


def _suppressed(node: ast.Call, physical: list[str], said: dict[int, str]) -> bool:
    end = getattr(node, "end_lineno", node.lineno)
    return annotated_near(physical, node.lineno, OPT_OUT, span_end=end, comments=said)


def violations(text: str, read_only: frozenset[str] = READ_ONLY) -> list[int]:
    """1-based line numbers of git calls in TEXT that name no repository."""
    try:
        tree = parse_whole(text)
    except SyntaxError:
        return []
    physical = lines(text)
    said = py_comments(text)
    hits = []
    for node in walk(tree):
        if not isinstance(node, ast.Call):
            continue
        argv = _git_argv(node)
        if argv is None or _names_a_repo(node, argv) or _creates_its_own_repo(argv):
            continue
        if not _writes(argv, read_only) or _suppressed(node, physical, said):
            continue
        hits.append(node.lineno)
    return sorted(hits)


MESSAGE = (
    "git argv names no repository — it acts on whatever directory the process "
    "is in, so an in-process run reaches the caller's own checkout. Put "
    "`-C <repo>` first in the argv, pass the call's own `cwd=`, or annotate "
    f"`# {OPT_OUT}: <reason>`."
)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--read-only-subcommand",
        action="append",
        default=[],
        metavar="NAME",
        dest="extra_read_only",
        help="an additional git subcommand that only reads (repeatable); "
        "extends the built-in read-only set rather than replacing it",
    )
    parser.add_argument("files", nargs="*")
    args = parser.parse_args(argv)
    if not args.files:
        print(
            "check_cwd_scoped_git: no files to scan. This check reads only "
            "the paths you give it, so an empty run would report a clean "
            "pass over nothing.",
            file=sys.stderr,
        )
        return 2
    read_only = READ_ONLY | frozenset(args.extra_read_only)
    return run_line_checks(
        args.files, lambda text: violations(text, read_only), MESSAGE
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
