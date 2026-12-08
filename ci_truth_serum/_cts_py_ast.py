"""Python source as a tree, for the lints whose question is about Python STRUCTURE.

A lint asks questions such as "is this name an assignment TARGET?" or "where
does this call's argument list end?". A regex cannot see a multi-line
assignment or an ``=`` inside a string literal, and ``ast.parse`` can.

``trees`` is the entry point. Its node line numbers index SOURCE's physical
lines, so a caller reports ``node.lineno`` with no offset of its own.

Line numbers count ``\\n``, as ``ast`` does. Enumerate with ``lines``, never
``str.splitlines``, which also breaks on ``\\v``, ``\\f`` and U+2028.
"""

import ast
import io
import re
import tokenize
import warnings
from functools import lru_cache

# Every line ending that Python's parser counts. With CR endings, `str.split("\n")`
# reads an opt-out off the wrong line, so `lines` normalizes them first.
LINE_ENDING = re.compile(r"\r\n?")

# The per-line recovery completes a block header such as `if x:` with this body.
_BLOCK_BODY = "\n    pass"


def _parse(source: str) -> ast.Module:
    """SOURCE as a tree, with ``ast``'s ``SyntaxWarning`` kept off stderr.
    A lint's stderr carries its findings, and CI parses those lines."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source)


@lru_cache(maxsize=1)
def parse_whole(source: str) -> ast.Module:
    """``_parse``, memoized on SOURCE, for the WHOLE-FILE callers only.

    ``run_tier`` hands one file to each check in turn, so ``maxsize=1`` serves
    them all. ``_line_trees`` must call the uncached ``_parse``, because it
    shifts line numbers in place and two equal lines would shift twice.
    """
    return _parse(source)


@lru_cache(maxsize=1)
def walk(tree: ast.AST) -> tuple[ast.AST, ...]:
    """Every node of TREE, in ``ast.walk``'s order, computed once per tree.

    Use it for the whole-module tree that ``parse_whole`` shares, so each check
    in a tier reads one walk. The result is a tuple, so no caller can reorder it.
    """
    return tuple(ast.walk(tree))


def _fragment(line: str) -> "ast.Module | None":
    """LINE parsed on its own, as a statement or as a block header with a ``pass``
    body. The result is None when LINE is not Python."""
    for candidate in (line, line + _BLOCK_BODY):
        try:
            return _parse(candidate)
        except (SyntaxError, ValueError):
            continue
    return None


def lines(source: str) -> list[str]:
    """SOURCE's physical lines, numbered as ``trees`` numbers its nodes. So
    ``lines(source)[node.lineno - 1]`` is the node's line, whatever the line endings."""
    return LINE_ENDING.sub("\n", source).split("\n")


def _line_trees(source: str) -> list[ast.Module]:
    """Every line of SOURCE that parses in isolation, as its own tree, line
    numbers shifted to the line it came from."""
    out: list[ast.Module] = []
    for lineno, line in enumerate(lines(source), 1):
        stripped = line.strip()
        if not stripped:
            continue
        tree = _fragment(stripped)
        if tree is None:
            continue
        ast.increment_lineno(tree, lineno - 1)
        out.append(tree)
    return out


def trees(source: str) -> list[ast.Module]:
    """SOURCE as parsed trees whose line numbers index SOURCE's own lines.

    Normally this is one tree, the whole module. SOURCE that does not parse, or
    that holds a NUL byte, falls back to one tree per line that parses. "No
    findings" on such a file would be a false green.
    """
    normalized = LINE_ENDING.sub("\n", source)
    try:
        return [parse_whole(normalized)]
    except (SyntaxError, ValueError):
        return _line_trees(normalized)


# Token types that hold no code: a comment, or the layout tokenize reports.
_LAYOUT = frozenset(
    {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENDMARKER,
    }
)


def opening_lines(source: str) -> frozenset[int]:
    """The 1-based lines of SOURCE whose last token opens a construct that
    continues onto the next line (see ``_cts_annotations.CommentMap``).

    A token belongs to the smallest node whose span holds it, so `foo(` and
    `if x:` continue. A `,` or `;` opens nothing. SOURCE that is not Python
    raises what ``ast.parse`` and ``tokenize`` raise.
    """
    rows = source.split("\n")
    # A line whose last token is a separator maps to None.
    last: dict[int, tuple[int, int] | None] = {}
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type in _LAYOUT:
            continue
        line, col = token.start
        # `ast` counts columns in UTF-8 bytes, and `tokenize` in characters.
        at = (line, len(rows[line - 1][:col].encode("utf-8")))
        last[line] = None if token.string in {",", ";"} else at
    # Each span is a (start, end) pair of (line, byte column) points.
    holding: dict[int, list[tuple[tuple[int, int], tuple[int, int]]]] = {}
    for node in ast.walk(_parse(source)):
        end = getattr(node, "end_lineno", None)
        if end is None:
            continue
        span = ((node.lineno, node.col_offset), (end, node.end_col_offset))
        for line in range(node.lineno, end + 1):
            if line in last:
                holding.setdefault(line, []).append(span)
    opens = set()
    for line, at in last.items():
        if at is None:
            continue
        ends = [end[0] for start, end in holding.get(line, []) if start <= at < end]
        if ends and min(ends) > line:
            opens.add(line)
    return frozenset(opens)


def name_of(node: ast.AST) -> str | None:
    """The dotted spelling of NODE when it names something, such as ``sys.stdout``
    or ``which``. A call's result, a subscript or a literal gives None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = name_of(node.value)
        return f"{prefix}.{node.attr}" if prefix else None
    return None


def re_bindings(tree: ast.AST) -> tuple[set[str], dict[str, str]]:
    """How TREE's module reaches ``re``, so an aliased import cannot hide a call.

    Returns (module_names, func_names). ``module_names`` holds each local name of
    the module, such as ``x`` for ``import re as x``. ``func_names`` maps a local
    name to its ``re`` function, such as ``s: sub`` for ``from re import sub as s``.
    Bare ``re`` is always a module name, even with no visible ``import re``.
    """
    module_names = {"re"}
    func_names: dict[str, str] = {}
    for node in walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "re":
                    module_names.add(alias.asname or "re")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "re" and node.level == 0:
                for alias in node.names:
                    func_names[alias.asname or alias.name] = alias.name
    return module_names, func_names


def re_call_target(
    func: ast.expr,
    module_names: set[str],
    func_names: dict[str, str],
    wanted: frozenset[str],
) -> str | None:
    """The ``re`` function FUNC invokes, when it is one of WANTED, else None.
    FUNC can be ``re.sub``, an alias ``x.sub``, or a bare imported ``sub``."""
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in module_names and func.attr in wanted:
            return func.attr
    elif isinstance(func, ast.Name):
        mapped = func_names.get(func.id)
        if mapped in wanted:
            return mapped
    return None
