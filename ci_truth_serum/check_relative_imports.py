#!/usr/bin/env python3
"""Ban a relative import specifier that names no file, where Node's ESM rules apply.

Node's ESM resolver adds no file extension and reads no directory index, so
``import "./lib-io"`` for ``lib-io.mjs`` fails with ``ERR_MODULE_NOT_FOUND``
when the script starts. The check reads each static relative specifier from the
JS/TS grammar (``_cts_js_ast``), and the specifier must name an existing FILE.
The check applies this rule to a file only when both conditions are true:

  * No ``tsconfig.json`` governs the file, or the nearest one has
    ``moduleResolution`` ``node16`` or ``nodenext`` after ``extends``. It governs
    JavaScript only with ``allowJs``. Then ``./x.js`` also names ``x.ts``.
  * The file is an ES module: ``.mjs``, ``.mts``, or ``"type": "module"`` in the
    nearest ``package.json``. With no ``"type"`` and no governing tsconfig, Node 22
    runs a ``.js`` or ``.ts`` file with a static ``import`` or ``export`` as ESM.

Both searches stop at the current directory. A config that the check cannot
read stops the run with ``ResolverConfigError``. The check skips a bare or ``#``
specifier, a computed ``import()``, and a string escape. To keep a specifier,
put ``// allow-dangling-import: <reason>`` on its line or above it.
"""

import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

import json5

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import iter_nodes  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_js_ast import is_js_source, parse  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import annotated_near, run_file_cli, run_source_checks, source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import marker_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-dangling-import"

MESSAGE = (
    "relative import specifier resolves to no file; Node ESM guesses no "
    "extension and falls back to no directory index, so this is an "
    "ERR_MODULE_NOT_FOUND the moment the script runs — name the file, or "
    f"annotate `// {OPT_OUT}: <reason>`"
)

# The two declaration shapes that carry a `source` field: `import … from "x"` /
# `import "x"`, and `export … from "x"` / `export * from "x"`.
_FROM_STATEMENTS = frozenset({"import_statement", "export_statement"})


def _literal_text(node) -> str | None:
    """The specifier NODE spells, when a reader can resolve it without running
    the language's own string lexer.

    A ``string`` and a no-substitution ``template_string`` both qualify —
    TypeScript's own resolver reads the latter as a specifier too — but only
    while every child is a plain ``string_fragment``. An ``escape_sequence``
    or a ``template_substitution`` means the text is not what the runtime
    resolves, so this returns None and the caller skips the specifier rather
    than decoding or guessing at it.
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

    The runtime erases such a statement before it resolves anything, so the
    module it names is never loaded. Two shapes carry the `type` keyword:
    the statement itself (`import type { X } from "m"`, `export type … from
    "m"`), and every specifier in a named list (`import { type X } from "m"`).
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

    Exported so a test drives the extraction on its own: this is the half
    that decides what counts as an import, and a miss here is a silent clean
    pass over the very files it should have flagged. This check reads the
    relative ones through `relative_specifiers`;
    `check_secondary_checkout_imports` reads the bare ones.
    """
    return _static_specifiers(source, path, runtime_only=False)


def runtime_specifiers(source: str, path: str) -> list[tuple[int, str]]:
    """The `specifiers` of SOURCE that the runtime resolves.

    A TypeScript type-only statement is erased before the module loads, so it
    can never be a resolution failure. A checker that asks whether a package
    must be installed reads this; a checker that asks what the source declares
    reads `specifiers`.
    """
    return _static_specifiers(source, path, runtime_only=True)


def require_specifiers(source: str, path: str) -> list[tuple[int, str]]:
    """Every static `require("x")` argument in SOURCE, as (1-based line,
    specifier). CommonJS resolves the argument when the call runs, so a `.cjs`
    entrypoint needs the package the same way an `import` does."""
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


class ResolverConfigError(ValueError):
    """A ``tsconfig.json`` or ``package.json`` that this check cannot read. A
    guess about its resolver is wrong for a whole tree, so the run stops."""


# The `moduleResolution` values TypeScript accepts, and the `module` values that
# imply node16/nodenext when `moduleResolution` is unset (TSConfig reference,
# https://www.typescriptlang.org/tsconfig/#moduleResolution).
_NODE_ESM_RESOLUTIONS = frozenset({"node16", "nodenext"})
_OTHER_RESOLUTIONS = frozenset({"bundler", "node", "node10", "classic"})
_NODE_ESM_MODULES = frozenset({"node16", "node18", "node20", "nodenext"})

_TS_SUFFIXES = frozenset({".ts", ".tsx", ".mts", ".cts"})
_ESM_SUFFIXES = frozenset({".mjs", ".mts"})
_CJS_SUFFIXES = frozenset({".cjs", ".cts"})
# The suffixes whose format Node 22 detects from the syntax when "type" is unset.
_DETECTED_SUFFIXES = frozenset({".js", ".ts"})

# TypeScript's file extension substitution (Modules reference,
# https://www.typescriptlang.org/docs/handbook/modules/reference.html).
_TS_SUBSTITUTES = {
    ".js": (".ts", ".tsx", ".d.ts", ".jsx"),
    ".mjs": (".mts", ".d.mts"),
    ".cjs": (".cts", ".d.cts"),
}


@lru_cache(maxsize=None)
def _document(path: str) -> dict[str, Any]:
    """The JSON object in PATH. JSON5 is a superset of the JSONC in a tsconfig."""
    try:
        document = json5.loads(Path(path).read_text(encoding="utf-8-sig"))
    except ValueError as err:
        raise ResolverConfigError(f"{path}: not valid JSON/JSONC: {err}") from err
    if not isinstance(document, dict):
        raise ResolverConfigError(f"{path}: the top level is not a JSON object")
    return document


def _ancestors(directory: str, boundary: str | None = None):
    """DIRECTORY, then each parent up to BOUNDARY or the filesystem root."""
    while True:
        yield directory
        parent = os.path.dirname(directory)
        if directory == boundary or parent == directory:
            return
        directory = parent


@lru_cache(maxsize=None)
def _nearest(directory: str, name: str, boundary: str) -> str | None:
    """The file NAME in DIRECTORY or its nearest ancestor up to BOUNDARY."""
    found = (os.path.join(d, name) for d in _ancestors(directory, boundary))
    return next((f for f in found if os.path.isfile(f)), None)


def _extends_target(specifier: str, config: str) -> str:
    """The file that ``extends: SPECIFIER`` in CONFIG names.

    A path is relative to CONFIG. Any other specifier is a package in the
    nearest ``node_modules`` that holds it. A package directory names the file
    in the ``tsconfig`` field of its ``package.json``, else ``tsconfig.json``.
    """
    base = os.path.dirname(config)
    is_path = specifier.startswith(("./", "../")) or os.path.isabs(specifier)
    modules = [os.path.join(d, "node_modules") for d in _ancestors(base)]
    for root in (os.path.join(d, specifier) for d in ([base] if is_path else modules)):
        manifest = os.path.join(root, "package.json")
        package = not is_path and os.path.isfile(manifest)
        field = _document(manifest).get("tsconfig") if package else None
        named = os.path.join(root, field if isinstance(field, str) else "tsconfig.json")
        for candidate in (root, f"{root}.json") + (() if is_path else (named,)):
            if os.path.isfile(candidate):
                return os.path.normpath(candidate)
    raise ResolverConfigError(
        f"{config}: cannot find the file that `extends: {specifier!r}` names. "
        "Install the package (for example with `pnpm install`) or fix the path."
    )


def _merged_options(config: str, chain: tuple[str, ...] = ()) -> dict[str, Any]:
    """The ``compilerOptions`` of CONFIG after its ``extends`` chain. A later
    base overrides an earlier one, and CONFIG overrides them all."""
    if config in chain:
        cycle = " -> ".join((*chain, config))
        raise ResolverConfigError(f"{config}: `extends` makes a cycle: {cycle}")
    document = _document(config)
    bases = document.get("extends", [])
    bases = [bases] if isinstance(bases, str) else bases
    own = document.get("compilerOptions", {})
    if not isinstance(bases, list) or not all(isinstance(b, str) for b in bases):
        raise ResolverConfigError(f"{config}: `extends` is not a string list")
    if not isinstance(own, dict):
        raise ResolverConfigError(f"{config}: `compilerOptions` is not an object")
    options: dict[str, Any] = {}
    for base in bases:
        options.update(_merged_options(_extends_target(base, config), (*chain, config)))
    return options | own


def _lower_option(options: dict[str, Any], key: str, config: str) -> str:
    """OPTIONS[KEY] in lower case, or "" when unset. TypeScript ignores case."""
    value = options.get(key, "")
    if not isinstance(value, str):
        raise ResolverConfigError(f"{config}: `{key}` is not a string: {value!r}")
    return value.lower()


@lru_cache(maxsize=None)
def _tsconfig_rule(config: str) -> tuple[bool, bool]:
    """(Node's ESM resolution applies, ``allowJs`` is set) for CONFIG."""
    options = _merged_options(config)
    explicit = _lower_option(options, "moduleResolution", config)
    module = _lower_option(options, "module", config)
    if explicit and explicit not in _NODE_ESM_RESOLUTIONS | _OTHER_RESOLUTIONS:
        raise ResolverConfigError(f"{config}: unknown `moduleResolution`: {explicit!r}")
    node_esm = (
        explicit in _NODE_ESM_RESOLUTIONS if explicit else module in _NODE_ESM_MODULES
    )
    return node_esm, options.get("allowJs") is True


def _node_esm_rule(text: str, path: str) -> tuple[bool, bool]:
    """(Node's ESM rule applies to PATH, TypeScript's substitution applies)."""
    directory, boundary = os.path.dirname(os.path.abspath(path)), os.getcwd()
    suffix = os.path.splitext(path)[1]
    config = _nearest(directory, "tsconfig.json", boundary)
    node_esm, allow_js = _tsconfig_rule(config) if config else (True, False)
    governed = config is not None and (allow_js or suffix in _TS_SUFFIXES)
    if governed and not node_esm:
        return False, True
    if suffix in _ESM_SUFFIXES | _CJS_SUFFIXES:
        return suffix in _ESM_SUFFIXES, governed
    manifest = _nearest(directory, "package.json", boundary)
    kind = _document(manifest).get("type") if manifest else None
    if kind is None and not governed and suffix in _DETECTED_SUFFIXES:
        top = parse(text, path).children
        return any(node.type in _FROM_STATEMENTS for node in top), False
    return kind == "module", governed


def _resolves(specifier: str, path: str, substitute: bool) -> bool:
    """True when SPECIFIER, read from the file at PATH, names an existing FILE.

    The query and fragment come off first: Node lets a file specifier carry a
    cache-busting ``?v=2`` and resolves only the part before it. SUBSTITUTE
    adds the TypeScript files that ``tsc`` tries for a runtime file name.
    """
    bare = specifier.split("?", 1)[0].split("#", 1)[0]
    target = os.path.normpath(os.path.join(os.path.dirname(path), bare))
    stem, suffix = os.path.splitext(target)
    alternatives = _TS_SUBSTITUTES.get(suffix, ()) if substitute else ()
    return any(
        Path(name).is_file() for name in (target, *(stem + a for a in alternatives))
    )


def violations(text: str, path: str) -> list[int]:
    """1-based lines in TEXT whose relative specifier resolves to no file.

    A path with no JavaScript/TypeScript grammar, or outside Node's ESM rule,
    has no findings.
    """
    if not is_js_source(path):
        return []
    applies, substitute = _node_esm_rule(text, path)
    if not applies:
        return []
    physical = source_lines(text, path)
    said = marker_comments(text, path)
    hits = {
        lineno
        for lineno, specifier in relative_specifiers(text, path)
        if not _resolves(specifier, path, substitute)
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
