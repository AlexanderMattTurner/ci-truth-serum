#!/usr/bin/env python3
"""Require an explicit status on a `return` or `exit` that a `&&` or `||` guards.

A bare `return` gives back the last command's status. `A && return` always
returns 0, and `[[ … ]] || return` always returns 1, so the check flags both.
After `||` and any other command, a bare `return` forwards a real code, such as
127. The check skips that case, and a nested list of tests.

Opt out with `# allow-bare-return: <reason>` on the guard line or the line above.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_name,
    command_words,
    iter_nodes,
    parse,
)
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    annotated_near,
    run_file_cli,
    run_line_checks,
    source_lines,
)
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-bare-return"

# The builtins that hand a status back to a caller.
_STATUS_BUILTINS = frozenset({"return", "exit"})

# The commands that ARE a test.
_TEST_BUILTINS = frozenset({"test", "["})

# Node types that can only fail with status 1: `[[ … ]]`, `[ … ]`, and `! cmd`.
_CONSTANT_FAILURE_TYPES = frozenset({"test_command", "negated_command"})

MESSAGE = (
    "this bare `return`/`exit` always hands back the same status: 0 after `&&`, "
    "or 1 after a `||` whose left side is a test. The operator decides the value, "
    "not the code, so a guard written in the other polarity returns the opposite "
    "status by accident. Write the status you mean (`return 0` or `return 1`), or "
    f"annotate `# {OPT_OUT}: <reason>` when the forwarded status is the one you want."
)


def _is_arithmetic_command(node) -> bool:
    """True for an arithmetic `(( … ))` command.

    The grammar gives `(( … ))` and `{ …; }` one node type, so the opening token decides.
    """
    return (
        node.type == "compound_statement"
        and bool(node.children)
        and node.children[0].type == "(("
    )


def _fails_with_constant_status(node) -> bool:
    """True when NODE can only fail with status 1."""
    if node.type in _CONSTANT_FAILURE_TYPES:
        return True
    if _is_arithmetic_command(node):
        return True
    return node.type == "command" and command_name(node) in _TEST_BUILTINS


def _is_bare_status_builtin(node) -> bool:
    """True for a `return` or `exit` that carries no status argument.

    `command_arguments` would also count the name's children as arguments.
    """
    if node.type != "command":
        return False
    words = command_words(node)
    return len(words) == 1 and words[0] in _STATUS_BUILTINS


def _operands(list_node) -> tuple:
    """The left and right operands of a `&&`/`||` list, ignoring comments."""
    parts = [child for child in list_node.named_children if child.type != "comment"]
    return (parts[0], parts[-1]) if len(parts) >= 2 else (None, None)


def _operator(list_node) -> str | None:
    """The `&&` or `||` token that joins the list's operands."""
    found = [child.type for child in list_node.children if child.type in ("&&", "||")]
    return found[-1] if found else None


def violations(text: str) -> list[int]:
    """1-based lines of `&&`/`||` guards whose bare `return`/`exit` forwards a constant."""
    physical = source_lines(text)
    said = shell_comments(text)
    hits: list[int] = []
    for list_node in iter_nodes(parse(text), "list"):
        left, right = _operands(list_node)
        if right is None or not _is_bare_status_builtin(right):
            continue
        operator = _operator(list_node)
        if operator is None:
            continue
        if operator == "||" and not _fails_with_constant_status(left):
            continue
        lineno = list_node.start_point[0] + 1
        # A list can span lines, so the annotation window covers the whole list.
        if annotated_near(
            physical,
            lineno,
            OPT_OUT,
            span_end=list_node.end_point[0] + 1,
            comments=said,
        ):
            continue
        hits.append(lineno)
    return sorted(hits)


def main(argv: list[str]) -> int:
    """Run the detector over ARGV."""
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
