#!/usr/bin/env python3
"""Flag a module-level name assigned more than once at the top level of one file.

The second binding wins, so an edit to the first is lost. Only statements
directly in the module body count. A bare annotation, an `x += …`, an attribute
target, and a rebinding that reads the name (``x = x + 1``) never count.

Opt out with ``# allow-duplicate-constant: <reason>`` on a line of the second
statement itself. The line above usually holds the first binding.
"""

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import trees  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import py_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-duplicate-constant"


def _target_names(target: ast.expr) -> list[str]:
    """The plain ``Name`` ids that a single target binds, through unpacking and ``Starred``."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_target_names(elt))
        return names
    return []


def _bound_names(stmt: ast.stmt) -> list[str]:
    """The module-level names that a top-level statement BINDS with a value."""
    if isinstance(stmt, ast.Assign):
        names: list[str] = []
        for target in stmt.targets:
            names.extend(_target_names(target))
        return names
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        return _target_names(stmt.target)
    return []


def _value_reads_name(stmt: ast.stmt, name: str) -> bool:
    """True when the statement's value reads NAME, as in ``x = x + 1``."""
    value = getattr(stmt, "value", None)
    if value is None:
        return False
    return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(value))


def _suppressed(stmt: ast.stmt, said: dict[int, str]) -> bool:
    """True when OPT_OUT annotates a real comment on a line that STATEMENT spans."""
    end = stmt.end_lineno or stmt.lineno
    return any(annotated(said.get(n, ""), OPT_OUT) for n in range(stmt.lineno, end + 1))


def violations(text: str) -> list[int]:
    """1-based line numbers of module-level rebindings that shadow an earlier binding.

    A file that does not parse as a whole still gets a scan per line.
    """
    said = py_comments(text)
    seen: set[str] = set()
    hits: set[int] = set()
    for tree in trees(text):
        for stmt in tree.body:  # module-level statements ONLY — no nested branches
            for name in _bound_names(stmt):
                if name not in seen:
                    seen.add(name)
                    continue
                if _value_reads_name(stmt, name) or _suppressed(stmt, said):
                    continue
                hits.add(stmt.lineno)
    return sorted(hits)


def main(argv: list[str]) -> int:
    return run_line_checks(
        argv,
        violations,
        "module-level name re-assigned at top level — the second binding "
        "silently SHADOWS the first, so an edit to the first copy is "
        "discarded. Delete the duplicate (or rename it if the two are meant "
        "to differ), or annotate a deliberate re-binding "
        f"`# {OPT_OUT}: <reason>`.",
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
