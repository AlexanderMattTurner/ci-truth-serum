#!/usr/bin/env python3
"""Lint: no depth-based repo-root derivation in test files.

Flags an expression rooted at ``Path(__file__)`` that walks up more than one
level: a ``.parents[...]`` subscript, or two or more chained ``.parent``. The
depth goes stale when a test file moves. Import ``REPO_ROOT`` from
``tests/_helpers.py`` instead; it asks ``git rev-parse --show-toplevel``. A
single ``.parent`` (the file's own directory) is not flagged. The check parses
with ``ast``, so strings and comments cause no false positives.

Usage: check-test-repo-root.py <file.py> [<file.py>...]   (exit 1 on hits)
"""

import ast
import sys


def _is_path_file_call(node: ast.AST) -> bool:
    """True for a ``Path(__file__)`` call."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Path"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "__file__"
    )


def _rooted_at_path_file(node: ast.AST, parent_hops: int) -> bool:
    """True when a ``.parent``/``.parents[...]`` chain from ``Path(__file__)``
    walks up 2+ levels."""
    if isinstance(node, ast.Subscript):
        value = node.value
        if isinstance(value, ast.Attribute) and value.attr == "parents":
            # parents[N] jumps an arbitrary depth: always a violation.
            return _base_is_path_file(value.value)
        return False
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        parent_hops += 1
        if parent_hops >= 2 and _base_is_path_file(node.value):
            return True
        return _rooted_at_path_file(node.value, parent_hops)
    return False


def _base_is_path_file(node: ast.AST) -> bool:
    """True if the chain's base, past method calls and ``.parent`` hops, is
    ``Path(__file__)``."""
    while True:
        if _is_path_file_call(node):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            node = node.func.value
        elif isinstance(node, ast.Attribute) and node.attr in ("parent", "parents"):
            node = node.value
        else:
            return False


def violations(source: str) -> list[int]:
    """Line numbers of depth-based repo-root walks in *source*."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if _rooted_at_path_file(node, 0)
    )


def main() -> None:
    failed = False
    for path in sys.argv[1:]:
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for lineno in violations(source):
            failed = True
            print(
                f"{path}:{lineno}: depth-based repo-root walk from Path(__file__) — "
                "import REPO_ROOT from tests._helpers (git rev-parse) instead",
                file=sys.stderr,
            )
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
