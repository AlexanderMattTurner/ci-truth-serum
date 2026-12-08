#!/usr/bin/env python3
"""Ban a fixed `sleep` used to synchronise with an event before an assertion.

`time.sleep(N)` before an assertion bets that the event arrives within N
seconds. Poll the condition with a deadline instead. The check flags a `sleep`
statement with a literal or module-level numeric interval. A later statement in
the same block must assert (`assert`, `pytest.raises`, `assert_*`).

It skips a sleep in a loop body, which is the poll itself, and a computed
interval. It reads one module at a time, so an assertion in a helper is not
seen. Opt out with `# allow-sleep: <reason>` on the sleep's lines or the line
above it.
"""

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import lines as py_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import parse_whole, walk  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import py_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-sleep"

MESSAGE = (
    "a fixed sleep is synchronising this assertion — the scheduler settles "
    "the bet, so it flakes under load and passes silently when the event "
    "never arrives. Poll the condition with a deadline instead: a "
    '`wait_until(cond, ...)`-shaped helper for "X must happen", an '
    '`assert_stays(cond, ...)`-shaped one for "X must NOT happen". A test '
    "whose subject IS the timeout takes "
    f"`# {OPT_OUT}: <reason>` on the sleep's own line or the line above it."
)

# Fields that hold a statement list.
_BLOCK_FIELDS = ("body", "orelse", "finalbody")


def _numeric_constants(tree: ast.Module) -> set[str]:
    """Module-level names bound to a number, so `sleep(_SETTLE)` is fixed."""
    names = set()
    for statement in tree.body:
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
            continue
        target = statement.targets[0]
        if isinstance(target, ast.Name) and _is_number(statement.value):
            names.add(target.id)
    return names


def _is_number(node: ast.expr) -> bool:
    """True when NODE is a numeric literal."""
    return isinstance(node, ast.Constant) and isinstance(node.value, (int, float))


def _is_sleep_call(node: ast.expr, constants: set[str]) -> bool:
    """True when NODE is a `sleep(...)` call with a FIXED number of seconds."""
    if not isinstance(node, ast.Call) or not node.args:
        return False
    callee = node.func
    name = (
        callee.attr
        if isinstance(callee, ast.Attribute)
        else (callee.id if isinstance(callee, ast.Name) else None)
    )
    if name != "sleep":
        return False
    seconds = node.args[0]
    if isinstance(seconds, ast.Name):
        return seconds.id in constants
    return _is_number(seconds)


def _asserts(statements: list[ast.stmt]) -> bool:
    """True when any of STATEMENTS contains an assertion, `raises` or `assert_*`."""
    for statement in statements:
        for node in ast.walk(statement):
            if isinstance(node, ast.Assert):
                return True
            if isinstance(node, (ast.Name, ast.Attribute)):
                label = node.id if isinstance(node, ast.Name) else node.attr
                if label == "raises" or label.startswith("assert"):
                    return True
    return False


def _sleep_hits_in_block(
    statements: list[ast.stmt], constants: set[str]
) -> list[tuple[int, int]]:
    """(start, end) 1-based lines of every sleep statement in this block that an
    assertion follows."""
    hits = []
    for index, statement in enumerate(statements):
        if (
            isinstance(statement, ast.Expr)
            and _is_sleep_call(statement.value, constants)
            and _asserts(statements[index + 1 :])
        ):
            hits.append((statement.lineno, statement.end_lineno or statement.lineno))
    return hits


def violations(text: str) -> list[int]:
    """1-based lines of every unexempted sleep-before-assertion in one module."""
    tree = parse_whole(text)
    physical = py_lines(text)
    said = py_comments(text)
    constants = _numeric_constants(tree)
    hits: dict[int, int] = {}

    for node in walk(tree):
        # A loop body is the poll. Only the loop's own blocks are skipped.
        if isinstance(node, (ast.While, ast.For, ast.AsyncFor)):
            continue
        for field in _BLOCK_FIELDS:
            block = getattr(node, field, None)
            if isinstance(block, list):
                for start, end in _sleep_hits_in_block(block, constants):
                    hits[start] = end

    return sorted(
        start
        for start, end in hits.items()
        if not annotated_near(physical, start, OPT_OUT, span_end=end, comments=said)
    )


def main(argv: list[str]) -> int:
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
