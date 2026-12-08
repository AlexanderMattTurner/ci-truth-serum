#!/usr/bin/env python3
"""Ban an environment-sourced variable inside bash `$(( ))` arithmetic.

`$((SECONDS + ${TIMEOUT:-90}))` trusts TIMEOUT to be an integer. A typo makes
the expansion a syntax error that aborts a `set -e` caller. Some garbage values
become 0, which disables the limit. Validate the value into a variable first, as
in `[[ "$v" =~ ^[0-9]+$ ]] || v=<default>`, and use that variable.

An ALL-CAPS name counts as environment-sourced when the script binds it on no
earlier line. Bash's own integer builtins, such as `SECONDS` and `RANDOM`, are
exempt. Opt out with `# env-arith-ok: <reason>` on any line of the expansion.

Known misses:
  - a bare `(( … ))` command is not scanned;
  - `mapfile -t NAME` reads `NAME` as the value of `-t`;
  - a function that reads a name the script binds further down still flags;
  - `(( NAME = value ))` does not bind `NAME`.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_name,
    command_words,
    iter_nodes,
    node_text,
    parse,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "env-arith-ok"

# Bash's own builtins that always hold an integer.
_BUILTINS = frozenset({"SECONDS", "RANDOM", "LINENO", "BASHPID", "PPID", "UID", "EUID"})

# An ALL-CAPS identifier of at least two characters.
_ALLCAPS_RE = re.compile(r"^[A-Z][A-Z0-9_]+$")

# The commands whose plain-word arguments are the names they bind.
_READ_LIKE = frozenset({"read", "mapfile", "readarray"})
_READ_VALUE_OPTS = frozenset({"-d", "-i", "-n", "-N", "-p", "-t", "-u", "-c", "-C"})
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

MESSAGE = (
    "an ALL-CAPS variable this script never assigns, inside `$(( ))` — a "
    "non-integer value is an arithmetic syntax error that aborts a `set -e` "
    "caller, and garbage coerced to 0 silently disables the limit. Validate "
    f"the value into a variable first, or annotate `# {OPT_OUT}: <reason>`."
)


def _read_targets(words: list[str]) -> list[str]:
    """The variable names that a `read`/`mapfile`/`readarray` argument list binds."""
    names: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
            continue
        if word.startswith("-"):
            skip = word in _READ_VALUE_OPTS
            continue
        if _NAME_RE.match(word):
            names.append(word)
    return names


def _assigned_lines(root) -> dict[str, int]:
    """{name: first 1-based line the script binds it on}, over every binding form."""
    first: dict[str, int] = {}

    def note(name: str, line: int) -> None:
        if name not in first or line < first[name]:
            first[name] = line

    for node in iter_nodes(
        root, "variable_assignment", "for_statement", "declaration_command", "command"
    ):
        lineno = node.start_point[0] + 1
        if node.type == "variable_assignment":
            name_child = next(
                (c for c in node.children if c.type == "variable_name"), None
            )
            if name_child is not None:
                note(node_text(name_child), lineno)
        elif node.type == "for_statement":
            name_child = next(
                (c for c in node.children if c.type == "variable_name"), None
            )
            if name_child is not None:
                note(node_text(name_child), lineno)
        elif node.type == "declaration_command":
            for child in node.children:
                if child.type == "variable_name":
                    note(node_text(child), lineno)
        elif node.type == "command":
            name = command_name(node)
            words = [unquote(w) for w in command_words(node)]
            if name in _READ_LIKE:
                for target in _read_targets(words[1:]):
                    note(target, lineno)
            elif name == "printf" and "-v" in words:
                idx = words.index("-v")
                if idx + 1 < len(words) and _NAME_RE.match(words[idx + 1]):
                    note(words[idx + 1], lineno)
    return first


def violations(text: str) -> list[int]:
    """1-based line numbers where an unbound ALL-CAPS name sits inside `$(( ))`."""
    root = parse(text)
    assigned = _assigned_lines(root)
    physical = source_lines(text)
    said = shell_comments(text)
    hits: set[int] = set()
    for arith in iter_nodes(root, "arithmetic_expansion"):
        lineno = arith.start_point[0] + 1
        end_line = arith.end_point[0] + 1
        external = any(
            _ALLCAPS_RE.match(name := node_text(var)) is not None
            and name not in _BUILTINS
            and assigned.get(name, lineno) >= lineno
            for var in iter_nodes(arith, "variable_name")
        )
        if external and not annotated_near(
            physical, lineno, OPT_OUT, span_end=end_line, comments=said
        ):
            hits.add(lineno)
    return sorted(hits)


def main(argv: list[str]) -> int:
    """Run the detector over ARGV."""
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
