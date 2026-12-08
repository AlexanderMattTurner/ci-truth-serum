#!/usr/bin/env python3
"""Ban a relative import specifier that names no file on disk.

Node's ESM resolver guesses no extension and has no directory-index fallback, so
``import "./lib"`` fails when a hook runs, though a linter passes it. Each
STATIC relative specifier, joined to the importing file's directory, must name
an existing FILE. The check reads ``import``, ``export … from`` and
``import("./x")`` from the grammar, and strips a ``?v=2`` query first. It skips
a computed ``import(name)`` and a specifier with a string escape.

Opt out with ``// allow-dangling-import: <reason>`` on the line or the line above.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import iter_nodes  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_js_ast import is_js_source, parse  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_source_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import marker_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-dangling-import"

MESSAGE = (
    "relative import specifier resolves to no file; Node ESM guesses no "
    "extension and falls back to no directory index, so this is an "
    "ERR_MODULE_NOT_FOUND the moment the script runs — name the file, or "
    f"annotate `// {OPT_OUT}: <reason>`"
)

# The two declaration shapes that carry a `source` field.
_FROM_STATEMENTS = frozenset({"import_statement", "export_statement"})


def _literal_text(node) -> str | None:
    """The specifier NODE spells, or None when a child of the ``string`` or
    ``template_string`` is not a plain ``string_fragment``.
    """
    if node.type not in ("string", "template_string"):
        return None
    parts = []
    for child in node.named_children:
        if child.type != "string_fragment":
            return None
        parts.append(child.text.decode("utf-8", "replace"))
    return "".join(parts)


def _literal_entry(node) -> tuple[int, str] | None:
    """NODE as a (1-based line, specifier) pair, when it spells a literal."""
    text = _literal_text(node)
    return None if text is None else (node.start_point[0] + 1, text)


def _type_only(statement) -> bool:
    """True when STATEMENT declares TypeScript types alone.

    The runtime erases it. The `type` keyword marks the statement
    (`import type { X } from "m"`) or every named specifier (`import { type X }`).
    """
    if any(child.type == "type" for child in statement.children):
        return True
    marked = list(iter_nodes(statement, "import_specifier", "export_specifier"))
    return bool(marked) and all(
        any(child.type == "type" for child in node.children) for node in marked
    )


def _static_specifiers(source: str, path: str, runtime_only: bool):
    """Every static specifier in SOURCE. RUNTIME_ONLY drops the type-only ones."""
    root = parse(source, path)
    found: list[tuple[int, str]] = []

    for statement in iter_nodes(root, *_FROM_STATEMENTS):
        node = statement.child_by_field_name("source")
        if node is None or (runtime_only and _type_only(statement)):
            continue
        entry = _literal_entry(node)
        if entry is not None:
            found.append(entry)

    for call in iter_nodes(root, "call_expression"):
        function = call.child_by_field_name("function")
        arguments = call.child_by_field_name("arguments")
        if function is None or function.type != "import" or arguments is None:
            continue
        args = [arg for arg in arguments.named_children if arg.type != "comment"]
        entry = _literal_entry(args[0]) if args else None
        if entry is not None:
            found.append(entry)

    return found


def specifiers(source: str, path: str) -> list[tuple[int, str]]:
    """Every static specifier in SOURCE, as (1-based line, specifier).

    `check_secondary_checkout_imports` reads the bare ones.
    """
    return _static_specifiers(source, path, runtime_only=False)


def runtime_specifiers(source: str, path: str) -> list[tuple[int, str]]:
    """The `specifiers` of SOURCE that the runtime resolves.

    A TypeScript type-only statement is erased before the module loads.
    """
    return _static_specifiers(source, path, runtime_only=True)


def require_specifiers(source: str, path: str) -> list[tuple[int, str]]:
    """Every static `require("x")` argument in SOURCE, as (1-based line, specifier)."""
    found: list[tuple[int, str]] = []
    for call in iter_nodes(parse(source, path), "call_expression"):
        function = call.child_by_field_name("function")
        arguments = call.child_by_field_name("arguments")
        if function is None or arguments is None or function.type != "identifier":
            continue
        if function.text.decode("utf-8", "replace") != "require":
            continue
        args = [arg for arg in arguments.named_children if arg.type != "comment"]
        entry = _literal_entry(args[0]) if args else None
        if entry is not None:
            found.append(entry)
    return found


def relative_specifiers(source: str, path: str) -> list[tuple[int, str]]:
    """The `specifiers` of SOURCE that name a path relative to the file."""
    return [
        (line, spec) for line, spec in specifiers(source, path) if spec.startswith(".")
    ]


def _resolves(specifier: str, path: str) -> bool:
    """True when SPECIFIER, read from the file at PATH, names an existing FILE."""
    bare = specifier.split("?", 1)[0].split("#", 1)[0]
    target = os.path.normpath(os.path.join(os.path.dirname(path), bare))
    return Path(target).is_file()


def violations(text: str, path: str) -> list[int]:
    """1-based lines in TEXT whose relative specifier resolves to no file."""
    if not is_js_source(path):
        return []
    physical = source_lines(text, path)
    said = marker_comments(text, path)
    hits = {
        lineno
        for lineno, specifier in relative_specifiers(text, path)
        if not _resolves(specifier, path)
    }
    return sorted(
        lineno
        for lineno in hits
        if lineno <= len(physical)
        and not annotated_near(physical, lineno, OPT_OUT, comments=said)
    )


def main(argv: list[str]) -> int:
    return run_source_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
