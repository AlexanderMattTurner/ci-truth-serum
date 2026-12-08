#!/usr/bin/env python3
"""Fail when a type annotation uses a positional ``tuple[...]`` of many fixed elements.

A tuple such as ``tuple[str, int, bool]`` makes each call site remember what each
position means, and a swapped pair is a silent bug. Past ``--min-elements``
(default 3), use a ``typing.NamedTuple``, which still unpacks and indexes.
A variadic ``tuple[X, ...]`` is never flagged, and tests are out of scope.

Opt out with ``# big-tuple-ok: <reason>`` on the parameter, the assignment, or
the signature of a return annotation. The reason is required.
"""

import argparse
import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_test_path  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import lines as py_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import trees, walk  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import py_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "big-tuple-ok"
DEFAULT_MIN_ELEMENTS = 3

_TUPLE_NAMES = frozenset({"tuple", "Tuple"})


def _is_tuple_subscript(node: ast.Subscript) -> bool:
    value = node.value
    if isinstance(value, ast.Name):
        return value.id in _TUPLE_NAMES
    if isinstance(value, ast.Attribute):
        return value.attr in _TUPLE_NAMES
    return False


def _fixed_element_count(node: ast.Subscript) -> int:
    """The count of fixed positional elements, or 0 for a variadic or one-element tuple."""
    sl = node.slice
    if not isinstance(sl, ast.Tuple):
        return 0  # tuple[X] — a one-element (or unparametrized) tuple, not a record
    elts = sl.elts
    # PEP 484 spells a variadic tuple as exactly `tuple[X, ...]`. An Ellipsis
    # anywhere else, as in `tuple[str, int, bool, ...]`, is still a fixed record.
    if (
        len(elts) == 2
        and isinstance(elts[1], ast.Constant)
        and elts[1].value is Ellipsis
    ):
        return 0
    return len(elts)


def _suppression_span(node: ast.AST, parents: dict[int, ast.AST]) -> tuple[int, int]:
    """The line range the ``big-tuple-ok:`` marker may sit in to exempt NODE.

    A formatter can wrap a long annotation, so the range is the enclosing parameter,
    the assignment, or the function signature for a return annotation.
    """
    cur: ast.AST | None = node
    while cur is not None:
        if isinstance(cur, (ast.arg, ast.AnnAssign, ast.Assign)):
            return cur.lineno, cur.end_lineno or cur.lineno
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body_start = (
                cur.body[0].lineno if cur.body else (cur.end_lineno or cur.lineno)
            )
            return cur.lineno, body_start - 1
        cur = parents.get(id(cur))
    # The base `ast.AST` type declares no `lineno`, and a flagged Subscript has both.
    lineno = getattr(node, "lineno", 1)
    return lineno, getattr(node, "end_lineno", None) or lineno


def violations(
    text: str, min_elements: int = DEFAULT_MIN_ELEMENTS
) -> list[tuple[int, int]]:
    """(1-based line, element count) for every unexempted fixed tuple[...] of
    at least MIN_ELEMENTS elements.

    A file that does not parse as a whole still gets a scan per line, so it never
    reports a false green.
    """
    lines = py_lines(text)
    said = py_comments(text)
    hits: list[tuple[int, int]] = []
    for tree in trees(text):
        parents = {
            id(child): parent
            for parent in walk(tree)
            for child in ast.iter_child_nodes(parent)
        }
        for node in walk(tree):
            if not isinstance(node, ast.Subscript) or not _is_tuple_subscript(node):
                continue
            count = _fixed_element_count(node)
            if count < min_elements:
                continue
            start, end = _suppression_span(node, parents)
            if annotated_near(lines, start, OPT_OUT, span_end=end, comments=said):
                continue
            hits.append((node.lineno, count))
    return sorted(hits)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--min-elements",
        type=int,
        default=DEFAULT_MIN_ELEMENTS,
        help=f"minimum fixed-element count that triggers a finding (default {DEFAULT_MIN_ELEMENTS})",
    )
    parser.add_argument("paths", nargs="*", metavar="FILE")
    args = parser.parse_args(argv)

    rc = 0
    for arg in args.paths:
        if is_test_path(arg):
            continue
        path = Path(arg)
        source = read_text_or_none(path)
        if source is None:
            continue
        for lineno, count in violations(source, args.min_elements):
            print(
                f"{path}:{lineno}: positional tuple[...] of {count} elements — "
                "convert to a typing.NamedTuple so the fields have names "
                f"(or exempt with '# {OPT_OUT}: <reason>').",
                file=sys.stderr,
            )
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
