#!/usr/bin/env python3
"""Ban a relative import specifier that names no file, where Node's ESM rules apply.

PROBLEM CLASS — Node's ESM resolver adds no file extension and reads no
directory index. ``import "./lib-hook-io"`` for ``lib-hook-io.mjs`` fails with
``ERR_MODULE_NOT_FOUND``, and ``import "./lib"`` for a directory fails with
``ERR_UNSUPPORTED_DIR_IMPORT``. Neither is a syntax error, so a linter and a
type checker accept both. The script fails only when a runner or a hook starts
it. One worked case: a hook script moved one directory deeper and kept its old
``import "../lib-io.mjs"``. No test ran the hook, so the suite stayed green, and
the hook failed on the next real commit.

A bundler adds extensions, so an extensionless import is correct there. The
check applies Node's rule to a file only when both conditions are true:

  * Node's resolver governs the file. The nearest ``tsconfig.json`` decides:
    its effective ``moduleResolution``, after ``extends``, must be ``node16``
    or ``nodenext``. A file with no ``tsconfig.json`` above it gets Node's rule.
  * The file is an ES module. ``.mjs`` and ``.mts`` always are, ``.cjs`` and
    ``.cts`` never are, and any other file is one when its nearest
    ``package.json`` has ``"type": "module"``.

A ``tsconfig.json`` governs TypeScript files. It governs JavaScript files only
when it sets ``allowJs``, because ``tsc`` reads no JavaScript file otherwise and
Node runs that file directly. The check does not read ``include``, ``exclude``
or ``files``: a reader for those globs would copy ``tsc``. Under a governing
``tsconfig.json``, TypeScript's extension substitution applies, so ``./x.js``
also names ``x.ts``. The search for both files stops at the current directory,
which is the repository root under pre-commit. A config that the check cannot
read, or an ``extends`` that it cannot find, stops the run with
``ResolverConfigError``. A guess there can hide every finding in the tree.

The rule. The check joins each STATIC relative specifier to the directory of
the importing file, and the result must name an existing FILE. The specifier
comes from the ECMAScript/TypeScript grammar (``_cts_js_ast``), so a path in a
comment, a message or a template literal is not an import. Checked forms:
``import … from "./x"``, ``import "./x"``, ``export … from "./x"``,
``export * from "./x"``, and ``import("./x")`` with a plain string or a
template that has no substitution. The check loads and runs nothing.

Blind spots, each deliberate:

  * A bare specifier (``node:fs``, a package name) needs package resolution.
  * A ``#subpath`` specifier resolves through ``package.json`` imports.
  * A dynamic ``import(name)`` with a computed argument has no static target.
  * The check skips a specifier with a string escape (``"./x\\u002ey"``),
    because a decoder here would copy the lexer.
  * The check removes a query or fragment (``./x.mjs?v=2``) before the stat,
    as Node does.
  * The format of the FILE decides, not the form of the import. A dynamic
    ``import()`` in a CommonJS file also uses the ESM resolver, and the check
    does not examine it.
  * The check does not read the ``exports`` map of an ``extends`` package. A
    config that only that map names stops the run with ``ResolverConfigError``.

Scope is the file list on argv. A specifier whose target a later build step
writes opts out with a same-line or preceding-line
``// allow-dangling-import: <reason>`` comment.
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
    """A ``tsconfig.json`` or ``package.json`` this check cannot read.

    Without it the check cannot tell which resolver governs a file, and a
    guess in either direction is wrong for a whole tree.
    """


# The `moduleResolution` values TypeScript accepts (TSConfig reference,
# https://www.typescriptlang.org/tsconfig/#moduleResolution). Only the first
# set applies Node's ESM rule to a relative specifier.
_NODE_ESM_RESOLUTIONS = frozenset({"node16", "nodenext"})
_OTHER_RESOLUTIONS = frozenset({"bundler", "node", "node10", "classic"})

# The `moduleResolution` an unset value takes from `module`, for each `module`
# that implies a Node ESM resolver (same reference). For every other `module`,
# and an unset one, the reference gives `node10`, `classic` or `bundler`. None
# of those applies Node's ESM rule, so this check does not read `target`.
_IMPLIED_RESOLUTION = {
    "node16": "node16",
    "node18": "node16",
    "node20": "node16",
    "nodenext": "nodenext",
}

_TS_SUFFIXES = frozenset({".ts", ".tsx", ".mts", ".cts"})
_ESM_SUFFIXES = frozenset({".mjs", ".mts"})
_CJS_SUFFIXES = frozenset({".cjs", ".cts"})

# TypeScript's file extension substitution: the files `tsc` also tries for a
# runtime file name (Modules reference, "File extension substitution",
# https://www.typescriptlang.org/docs/handbook/modules/reference.html).
_TS_SUBSTITUTES = {
    ".js": (".ts", ".tsx", ".d.ts", ".jsx"),
    ".mjs": (".mts", ".d.mts"),
    ".cjs": (".cts", ".d.cts"),
}


@lru_cache(maxsize=None)
def _document(path: str) -> dict[str, Any]:
    """The JSON object in PATH. JSON5 is a superset of the JSONC that
    ``tsconfig.json`` allows, so one parser reads both files."""
    text = Path(path).read_text(encoding="utf-8-sig")
    try:
        document = json5.loads(text)
    except ValueError as err:
        # The parser's message names no file, and the user must know which one.
        raise ResolverConfigError(f"{path}: not valid JSON/JSONC: {err}") from err
    if not isinstance(document, dict):
        raise ResolverConfigError(f"{path}: the top level is not a JSON object")
    return document


@lru_cache(maxsize=None)
def _nearest(directory: str, name: str, boundary: str) -> str | None:
    """The file NAME in DIRECTORY or in its nearest ancestor that has one.

    The walk stops after BOUNDARY, or at the filesystem root for a directory
    outside BOUNDARY. The cache key is one directory, so a run examines each
    directory once, however many files it holds.
    """
    candidate = os.path.join(directory, name)
    if os.path.isfile(candidate):
        return candidate
    parent = os.path.dirname(directory)
    if directory == boundary or parent == directory:
        return None
    return _nearest(parent, name, boundary)


def _package_config(package_dir: str) -> str:
    """The config that an ``extends`` of a whole package names: the
    ``tsconfig`` field of its ``package.json``, else its ``tsconfig.json``."""
    manifest = os.path.join(package_dir, "package.json")
    field = _document(manifest).get("tsconfig") if os.path.isfile(manifest) else None
    return os.path.join(
        package_dir, field if isinstance(field, str) else "tsconfig.json"
    )


def _ancestors(directory: str) -> list[str]:
    """DIRECTORY, then each parent up to the filesystem root."""
    found = [directory]
    while os.path.dirname(found[-1]) != found[-1]:
        found.append(os.path.dirname(found[-1]))
    return found


def _extends_target(specifier: str, config: str) -> str:
    """The file that ``extends: SPECIFIER`` in CONFIG names.

    A relative or absolute path is joined to the directory of CONFIG. Any
    other specifier is a package, searched in each ``node_modules`` from that
    directory up. Each candidate gets ``.json`` added when it names no file,
    and only a package can name a directory.
    """
    base = os.path.dirname(config)
    is_path = specifier.startswith(("./", "../")) or os.path.isabs(specifier)
    if is_path:
        roots = [os.path.join(base, specifier)]
    else:
        roots = [os.path.join(d, "node_modules", specifier) for d in _ancestors(base)]
    for root in roots:
        candidates = [root, f"{root}.json"]
        if not is_path and os.path.isdir(root):
            candidates.append(_package_config(root))
        for candidate in candidates:
            if os.path.isfile(candidate):
                return os.path.normpath(candidate)
    raise ResolverConfigError(
        f"{config}: cannot find the file that `extends: {specifier!r}` names. "
        "Install the package (for example with `pnpm install`) or fix the path."
    )


def _merged_options(config: str, chain: tuple[str, ...]) -> dict[str, Any]:
    """The ``compilerOptions`` of CONFIG after its ``extends`` chain.

    Each base loads first, in array order, and each later file overrides it.
    CHAIN holds the files that extend CONFIG, so a cycle stops the run.
    """
    if config in chain:
        cycle = " -> ".join((*chain, config))
        raise ResolverConfigError(f"{config}: `extends` makes a cycle: {cycle}")
    document = _document(config)
    bases = document.get("extends", [])
    bases = [bases] if isinstance(bases, str) else bases
    own = document.get("compilerOptions", {})
    if not isinstance(bases, list) or not all(isinstance(b, str) for b in bases):
        raise ResolverConfigError(
            f"{config}: `extends` is not a string or a string list"
        )
    if not isinstance(own, dict):
        raise ResolverConfigError(f"{config}: `compilerOptions` is not an object")
    options: dict[str, Any] = {}
    for base in bases:
        options.update(_merged_options(_extends_target(base, config), (*chain, config)))
    options.update(own)
    return options


def _lower_option(options: dict[str, Any], key: str, config: str) -> str:
    """OPTIONS[KEY] in lower case, or "" when unset. TypeScript reads these
    values in any case."""
    value = options.get(key, "")
    if not isinstance(value, str):
        raise ResolverConfigError(f"{config}: `{key}` is not a string: {value!r}")
    return value.lower()


@lru_cache(maxsize=None)
def _tsconfig_rule(config: str) -> tuple[bool, bool]:
    """(Node's ESM resolution applies, ``allowJs`` is set) for CONFIG."""
    options = _merged_options(config, ())
    explicit = _lower_option(options, "moduleResolution", config)
    if explicit and explicit not in _NODE_ESM_RESOLUTIONS | _OTHER_RESOLUTIONS:
        raise ResolverConfigError(f"{config}: unknown `moduleResolution`: {explicit!r}")
    module = _lower_option(options, "module", config)
    resolution = explicit or _IMPLIED_RESOLUTION.get(module, "")
    return resolution in _NODE_ESM_RESOLUTIONS, options.get("allowJs") is True


def _is_esm(path: str, directory: str, boundary: str) -> bool:
    """True when Node and ``tsc`` read the file at PATH as an ES module."""
    suffix = os.path.splitext(path)[1]
    if suffix in _ESM_SUFFIXES | _CJS_SUFFIXES:
        return suffix in _ESM_SUFFIXES
    manifest = _nearest(directory, "package.json", boundary)
    return manifest is not None and _document(manifest).get("type") == "module"


def node_esm_rule(path: str) -> tuple[bool, bool]:
    """(Node's ESM rule applies to PATH, TypeScript's substitution applies).

    Exported so a test reads the decision directly. ``violations`` reads it
    first, because a file that the rule does not reach has no findings.
    """
    directory = os.path.dirname(os.path.abspath(path))
    boundary = os.getcwd()
    config = _nearest(directory, "tsconfig.json", boundary)
    if config is not None:
        node_esm, allow_js = _tsconfig_rule(config)
        if allow_js or os.path.splitext(path)[1] in _TS_SUFFIXES:
            return node_esm and _is_esm(path, directory, boundary), True
    return _is_esm(path, directory, boundary), False


def _resolves(specifier: str, path: str, substitute: bool) -> bool:
    """True when SPECIFIER, read from the file at PATH, names an existing FILE.

    The query and fragment come off first: Node lets a file specifier carry a
    cache-busting ``?v=2`` and resolves only the part before it, so a stat of
    the raw specifier would report a working import as broken. SUBSTITUTE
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

    A path with no JavaScript/TypeScript grammar has no specifiers to read,
    and a path outside Node's ESM rule (``node_esm_rule``) has no findings.
    """
    if not is_js_source(path):
        return []
    applies, substitute = node_esm_rule(path)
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
