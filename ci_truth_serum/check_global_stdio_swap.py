#!/usr/bin/env python3
"""Ban swapping the process-global standard streams in source Python.

The standard streams are process-global. When two threads swap ``sys.stdout`` at
the same time, the output of one thread lands in the buffer of the other. Pass
the I/O in and out as values instead.

The check flags an assignment target that is ``sys.stdin``, ``sys.stdout`` or
``sys.stderr``, a ``setattr`` that names one, and each use of ``redirect_stdout``
or ``redirect_stderr``. It reads the Python grammar, so a read such as
``saved = sys.stdout`` passes. A test harness opts out with
``# allow-stdio-swap: <reason>`` on the reported line. Scope the hook to the
source directories that run concurrently.
"""

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import lines, name_of, trees, walk  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import py_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-stdio-swap"

MESSAGE = (
    "swaps a process-global stdio stream (not thread-safe); "
    "parameterize the I/O or bind it per-thread, or annotate "
    f"`# {OPT_OUT}: <reason>`"
)

_STREAMS = frozenset({"stdin", "stdout", "stderr"})
# The context managers that swap a stream for one block.
_REDIRECTS = frozenset({"redirect_stdout", "redirect_stderr"})


def _is_stream(node: ast.AST) -> bool:
    """True when NODE names a global stream, such as ``mon.sys.stdin``."""
    parts = (name_of(node) or "").split(".")
    return len(parts) >= 2 and parts[-2] == "sys" and parts[-1] in _STREAMS


def _targets(node: ast.AST) -> list[ast.AST]:
    """Every expression that NODE binds a value to, listed per statement kind."""
    if isinstance(node, ast.Assign):
        bound = list(node.targets)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
        bound = [node.target]
    elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
        bound = [node.target]
    elif isinstance(node, ast.withitem):
        bound = [node.optional_vars] if node.optional_vars is not None else []
    else:
        return []
    # A target can nest. `Store` separates a bound name from a read in a subscript.
    return [
        inner
        for target in bound
        for inner in ast.walk(target)
        if isinstance(inner, (ast.Name, ast.Attribute))
        and isinstance(inner.ctx, ast.Store)
    ]


def _is_setattr_swap(node: ast.AST) -> bool:
    """True when NODE is ``setattr(sys, "stdout", …)``."""
    if not isinstance(node, ast.Call) or name_of(node.func) != "setattr":
        return False
    if len(node.args) < 2:
        return False
    target = (name_of(node.args[0]) or "").split(".")[-1]
    attribute = node.args[1]
    return (
        target == "sys"
        and isinstance(attribute, ast.Constant)
        and attribute.value in _STREAMS
    )


def _swap_lines(tree: ast.Module) -> list[int]:
    """Every line in TREE that swaps a global stream."""
    hits: list[int] = []
    for node in walk(tree):
        hits += [t.lineno for t in _targets(node) if _is_stream(t)]
        if _is_setattr_swap(node):
            hits.append(node.lineno)
        elif isinstance(node, (ast.Name, ast.Attribute)) and (
            (name_of(node) or "").split(".")[-1] in _REDIRECTS
        ):
            hits.append(node.lineno)
        elif isinstance(node, ast.alias) and node.name in _REDIRECTS:
            hits.append(node.lineno)  # `from contextlib import redirect_stdout`
    return hits


def violations(text: str) -> list[int]:
    """1-based line numbers in TEXT that swap a global stream without an opt-out."""
    physical = lines(text)
    said = py_comments(text)
    hits = {line for tree in trees(text) for line in _swap_lines(tree)}
    return sorted(
        lineno
        for lineno in hits
        if lineno <= len(physical)
        and not annotated_near(physical, lineno, OPT_OUT, comments=said)
    )


def main(argv: list[str]) -> int:
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
