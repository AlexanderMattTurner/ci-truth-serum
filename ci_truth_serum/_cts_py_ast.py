"""Python source as a tree, for lints whose question is about Python STRUCTURE.

``trees`` is the entry point. Its node line numbers index SOURCE's lines as
``lines`` splits them. Use ``lines``, never ``str.splitlines``, which also
breaks on ``\\v``, ``\\f`` and U+2028.
"""

import ast
import io
import re
import tokenize
import warnings
from functools import lru_cache

# Every line ending that Python's parser counts.
LINE_ENDING = re.compile(r"\r\n?")

# The body that completes a block header such as `if x:` in a per-line parse.
_BLOCK_BODY = "\n    pass"


def _parse(source: str) -> ast.Module:
    """SOURCE as a tree. ``SyntaxWarning`` stays off stderr, which holds findings."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source)


@lru_cache(maxsize=1)
def parse_whole(source: str) -> ast.Module:
    """``_parse``, memoized, for whole-file callers only.

    ``_line_trees`` shifts line numbers in place, so it must use ``_parse``.
    """
    return _parse(source)


@lru_cache(maxsize=1)
def walk(tree: ast.AST) -> tuple[ast.AST, ...]:
    """Every node of TREE, in ``ast.walk``'s order, computed once per tree."""
    return tuple(ast.walk(tree))


def _fragment(line: str) -> "ast.Module | None":
    """LINE parsed alone, or as a block header with a ``pass`` body, else None."""
    for candidate in (line, line + _BLOCK_BODY):
        try:
            return _parse(candidate)
        except (SyntaxError, ValueError):
            continue
    return None


def lines(source: str) -> list[str]:
    """SOURCE's lines, numbered as ``trees`` numbers its nodes."""
    return LINE_ENDING.sub("\n", source).split("\n")


def _line_trees(source: str) -> list[ast.Module]:
    """Each line of SOURCE that parses alone, shifted to its own line number."""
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
    """SOURCE as trees whose line numbers index SOURCE's own lines.

    SOURCE that does not parse falls back to one tree for each line that
    parses, so the check still reads a broken file.
    """
    normalized = LINE_ENDING.sub("\n", source)
    try:
        return [parse_whole(normalized)]
    except (SyntaxError, ValueError):
        return _line_trees(normalized)


# Token types that hold no code.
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
    """The 1-based lines whose last token opens a construct on the next line.

    `foo(` and `if x:` continue. A `,` or `;` opens nothing.
    """
    rows = source.split("\n")
    # A separator maps to None.
    last: dict[int, tuple[int, int] | None] = {}
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type in _LAYOUT:
            continue
        line, col = token.start
        # `ast` counts columns in UTF-8 bytes, and `tokenize` in characters.
        at = (line, len(rows[line - 1][:col].encode("utf-8")))
        last[line] = None if token.string in {",", ";"} else at
    # A (start, end) pair of (line, byte column) points.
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
    """The dotted name of NODE, such as ``sys.stdout``, else None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = name_of(node.value)
        return f"{prefix}.{node.attr}" if prefix else None
    return None


def re_bindings(tree: ast.AST) -> tuple[set[str], dict[str, str]]:
    """How TREE reaches ``re``, as (module_names, func_names).

    ``func_names`` maps a local name to its ``re`` function, so an alias cannot
    hide a call. Bare ``re`` is always a module name.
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
    """The ``re`` function in WANTED that FUNC calls, else None."""
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in module_names and func.attr in wanted:
            return func.attr
    elif isinstance(func, ast.Name):
        mapped = func_names.get(func.id)
        if mapped in wanted:
            return mapped
    return None
