#!/usr/bin/env python3
"""Flag a test-side shell function that SHADOWS a production PURE PREDICATE.

A test may stub a function that has a side effect, such as `as_root`. A pure predicate has no side effect, so a test that redefines one tests
its own copy. A `valid_host_port` stub with `^[0-9]+$` accepts the ports that
the shipped `^[1-9][0-9]{0,4}$` rejects. Source the real definition instead.

- A TEST shell file is a tracked shell file that `is_test_path` accepts. Any
  other tracked shell file is PRODUCTION.
- A PURE PREDICATE body holds only `[[ … ]]`, `[ … ]`, `(( … ))` and bare
  `return [n]`, `true` or `false`, joined by `&&`, `||` and `!`. It holds no
  assignment, redirect or substitution.
- A VIOLATION is a test-side function whose name a production file defines as
  a pure predicate.

The production side is always the whole tracked tree. A passed production file
widens the test side to the whole tree. Opt out on the redefinition line with
`# predicate-shadow-ok: <reason>`.
"""

import sys
from pathlib import Path
from typing import NamedTuple

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import iter_nodes, parse  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    annotated_near,
    is_test_path,
    run_file_cli,
    tracked_shell_files,
    refuse_unparseable,
    source_lines,
)
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "predicate-shadow-ok"

# Commands a predicate may run. `:` is absent, so `f() { :; }` is no predicate.
_PURE_COMMANDS = frozenset({"return", "true", "false"})
# Node types that make a body impure WHEREVER they appear, as in `[[ $(id -u) ]]`.
_IMPURE_NODES = frozenset(
    {
        "command_substitution",
        "process_substitution",
        "file_redirect",
        "heredoc_redirect",
        "variable_assignment",
        "declaration_command",
        "ERROR",
    }
)
# Operator tokens that MUTATE inside `(( … ))`. In `[[ … ]]`, `=` compares.
_ARITHMETIC_MUTATORS = frozenset(
    {"=", "++", "--", "+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "^=", "|="}
)


def _is_arithmetic(node: Node) -> bool:
    """True for a `(( … ))` evaluation, a `compound_statement` that opens with `((`."""
    return (
        node.type == "compound_statement"
        and bool(node.children)
        and node.children[0].type == "(("
    )


def _pure_statement(node: Node) -> bool:
    """True when NODE is one of the statement shapes a pure predicate may contain."""
    if node.type == "test_command":
        return True
    if _is_arithmetic(node):
        return next(iter_nodes(node, *_ARITHMETIC_MUTATORS), None) is None
    if node.type == "command":
        if not node.named_children:
            return False
        name, *parts = node.named_children
        return (
            # A leading `VAR=x` is an assignment, not the command name.
            name.type == "command_name"
            and name.text.decode() in _PURE_COMMANDS
            and all(part.type in ("number", "word") for part in parts)
        )
    # The named children of `a && b` and `! a` are the operands.
    if node.type in ("list", "negated_command"):
        return all(_pure_statement(child) for child in node.named_children)
    return False


def is_pure_predicate(body: Node) -> bool:
    """True when BODY (a function's `compound_statement`) only tests and returns.
    An empty body is NOT pure."""
    statements = [child for child in body.named_children if child.type != "comment"]
    if not statements:
        return False
    if any(True for _ in iter_nodes(body, *_IMPURE_NODES)):
        return False
    return all(_pure_statement(statement) for statement in statements)


def function_definitions(text: str) -> list[tuple[str, int]]:
    """(name, 1-based line) for every shell function TEXT defines."""
    defs: list[tuple[str, int]] = []
    for node in iter_nodes(parse(text), "function_definition"):
        name = next((c for c in node.children if c.type == "word"), None)
        if name is not None:
            defs.append((name.text.decode(), node.start_point[0] + 1))
    return defs


def pure_predicates(text: str) -> dict[str, int]:
    """{name: 1-based line} for every function TEXT defines as a pure predicate.
    The FIRST pure definition of a name wins."""
    found: dict[str, int] = {}
    for node in iter_nodes(parse(text), "function_definition"):
        name = next((c for c in node.children if c.type == "word"), None)
        body = next((c for c in node.children if c.type == "compound_statement"), None)
        if name is None or body is None:
            continue
        key = name.text.decode()
        if key not in found and is_pure_predicate(body):
            found[key] = node.start_point[0] + 1
    return found


class Shadow(NamedTuple):
    """A test-side redefinition of a production pure predicate. ``source`` is
    the production file."""

    path: str
    lineno: int
    name: str
    source: str


def _read(path: str) -> str | None:
    """PATH's text, or None."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def production_predicates(paths: list[str]) -> dict[str, str]:
    """{function name: defining file} over every pure predicate PATHS ship. The
    first file in path order wins."""
    predicates: dict[str, str] = {}
    for path in sorted(paths):
        text = _read(path)
        if text is None:
            continue
        for name in pure_predicates(text):
            predicates.setdefault(name, path)
    return predicates


def find_shadowed(test_paths: list[str], predicates: dict[str, str]) -> list[Shadow]:
    """Every redefinition of a PREDICATES name in TEST_PATHS, sorted."""
    hits: list[Shadow] = []
    for path in sorted(test_paths):
        text = _read(path)
        if text is None:
            continue
        lines = source_lines(text)
        said = shell_comments(text)
        for name, lineno in function_definitions(text):
            if name not in predicates or annotated_near(
                lines, lineno, OPT_OUT, comments=said
            ):
                continue
            hits.append(Shadow(path, lineno, name, predicates[name]))
    return sorted(hits)


def scan_targets(argv: list[str]) -> tuple[list[str], list[str]]:
    """(test paths to scan, production paths to read predicates from) for ARGV.
    A changed production file can make a pair with an old test, so it widens
    the test side. With none, only a test-side definition can be new.
    """
    passed = [arg for arg in argv if not arg.startswith("--")]
    tracked = tracked_shell_files()
    production = [path for path in tracked if not is_test_path(path)]
    every_test = [path for path in tracked if is_test_path(path)]
    if "--all" in argv or any(not is_test_path(path) for path in passed):
        return every_test, production
    return [path for path in passed if is_test_path(path)], production


def main(argv: list[str]) -> int:
    test_paths, production = scan_targets(argv)
    if not test_paths:
        return 0  # nothing test-side in view can violate
    refused = refuse_unparseable([*test_paths, *production])
    predicates = production_predicates([p for p in production if p not in refused])
    test_paths = [path for path in test_paths if path not in refused]
    status = 1 if refused else 0
    for path, lineno, name, source in find_shadowed(test_paths, predicates):
        print(
            f"{path}:{lineno}: {name}() redefines the pure predicate shipped at "
            f"{source} — this test asserts against its own copy of the logic, so a "
            f"regression in the real one cannot fail it. Source {source} instead, "
            f"or annotate the line with `# {OPT_OUT}: <reason>`.",
            file=sys.stderr,
        )
        status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
