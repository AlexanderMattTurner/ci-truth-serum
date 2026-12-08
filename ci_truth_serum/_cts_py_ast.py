"""Python source as a tree, for the lints whose question is about Python STRUCTURE.

The shell lints ask ``_cts_bash_ast`` "is this a command or a string a command
prints?"; the Python lints ask the same shape of question — "is this name an
assignment TARGET, or a value on the right?", "where does this call's argument
list end?", "is this ``shutil.which`` executed, or spelled inside a ``reason=``
string?" — and the text answers are wrong in the same two directions. A regex
locating a plain ``=`` cannot see a multi-line assignment or an ``=`` inside a
string literal; a hand-written balanced-paren matcher with its own quote state is
the "character walk tracking whether you are inside ``'`` or ``\\"``" that
`.claude/rules/shell-lint-parsing.md` names as the tell. Python ships its own
grammar in the stdlib, so both of those are one ``ast.parse`` away.

``trees`` is the one entry point. It hands back parsed fragments whose node line
numbers already index the SOURCE's physical lines, so a caller walks nodes and
reports ``node.lineno`` with no offset bookkeeping of its own.

Line numbers count ``\\n`` — what ``ast`` itself reports. ``str.splitlines`` also
breaks on ``\\v``, ``\\f`` and U+2028, which the grammar does not, so a caller
enumerating with it would slide every later line number off by the difference.
"""

import ast
import io
import re
import tokenize
import warnings
from functools import lru_cache

# Every line ending Python's parser counts as one. `str.split("\n")` counts only
# the last of them, so a file written with CR or CRLF endings would have `ast`
# line numbers that index a DIFFERENT set of lines than a caller enumerating the
# raw text — which is how an opt-out annotation gets read off the wrong line, or a
# finding lands past the end of the file. `lines` below is the one enumeration
# that agrees with what `trees` reports.
LINE_ENDING = re.compile(r"\r\n?")

# A line that OPENS a block (`with redirect_stdout(buf):`, `if x:`) is not a
# statement on its own, so the per-line recovery below re-tries it with the
# smallest body that completes it. Only reached when the whole file already
# failed to parse.
_BLOCK_BODY = "\n    pass"


def _parse(source: str) -> ast.Module:
    """SOURCE as a tree, with ``ast``'s advisory warnings kept off stderr.

    A lint's stderr carries its findings — `path:line: message` lines a reader
    and CI parse — so a ``SyntaxWarning: invalid decimal literal`` emitted while
    merely INSPECTING a file would interleave a compiler diagnostic with them,
    for a file the caller is not compiling. The warning belongs to whatever runs
    the code; the syntax ERRORS this can raise are handled by the callers below.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source)


@lru_cache(maxsize=1)
def parse_whole(source: str) -> ast.Module:
    """``_parse``, memoized on SOURCE, for the WHOLE-FILE callers only.

    PROBLEM CLASS — one file was parsed once per check that read it. ``run_tier``
    hands the same file to every member of a tier, and each member parsed it
    again: the check that asks whether the file parses at all
    (``_cts_linecheck.unparseable_python_reason``) threw its tree away, and the
    detector behind it then parsed the same text a second time. On a consumer
    with 2516 Python files one pass costs 4.63 s, and the tier ran about thirty
    of them.

    ``maxsize=1`` is the whole cache, because the callers that share a parse ask
    for the same source one after the other. It mirrors ``_cts_bash_ast.parse``,
    where ``assert_parseable`` and the detector behind it already share one parse
    this way.

    The per-line recovery below must NOT come through here. ``_line_trees``
    calls ``ast.increment_lineno`` on what it gets back, so two identical lines
    in one file would hit this cache and be shifted twice. It calls the uncached
    ``_parse`` instead, and it runs only on a file that already failed to parse.
    """
    return _parse(source)


@lru_cache(maxsize=1)
def walk(tree: ast.AST) -> tuple[ast.AST, ...]:
    """Every node of TREE, in ``ast.walk``'s order, computed once per tree.

    For a whole-module tree only — the one ``parse_whole`` shares. ``run_tier``
    hands one file to every member of a tier in turn, and after the parse was
    shared each member still walked the whole tree again: measured over one
    consumer's per-file pass, ``ast.walk`` was over half of all the time. Keyed
    on the tree object itself, so a member that reaches the tree ``parse_whole``
    cached reads the walk the first member paid for. A tuple, so no caller can
    reorder what the next one reads.
    """
    return tuple(ast.walk(tree))


def _fragment(line: str) -> "ast.Module | None":
    """LINE parsed on its own — as a statement, or as a block header completed
    with a ``pass`` body — or None when it is not Python at all."""
    for candidate in (line, line + _BLOCK_BODY):
        try:
            return _parse(candidate)
        except (SyntaxError, ValueError):
            continue
    return None


def lines(source: str) -> list[str]:
    """SOURCE's physical lines, numbered the way ``trees`` numbers its nodes — so
    ``lines(source)[node.lineno - 1]`` is the line the node is on, whatever line
    endings the file was written with. Every caller that reads a line by number
    (an opt-out annotation, a range check) enumerates through here."""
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

    Normally one tree — the whole module. SOURCE that does not parse (a syntax
    error, a half-written edit, a snippet that is a fragment rather than a
    module) falls back to parsing each line in isolation rather than reporting
    nothing at all: "no findings" on an unparseable file is the false green this
    pack exists to catch, and the syntax error itself belongs to other tooling.

    A ``ValueError`` (source carrying a NUL byte, which ``ast`` refuses outright)
    is handled the same way as a syntax error — it says the same thing about the
    text, and the per-line pass still reaches every line that is real Python.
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

    The construct a token belongs to is the smallest node whose span holds it.
    `foo(` belongs to a call and `if x:` to its statement, and both continue.
    `a = 1` ends in a constant that ends on its own line. A `,` or `;`
    separates siblings, so it opens nothing. Raises what ``ast.parse`` and
    ``tokenize`` raise on SOURCE that is not Python.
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
    """The dotted spelling of NODE when it names something — ``sys.stdout`` for an
    attribute chain, ``which`` for a bare name — else None.

    An expression that is neither (a call's result, a subscript, a literal) has no
    stable spelling to match against, and answering None keeps a caller from
    guessing one out of the source text."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = name_of(node.value)
        return f"{prefix}.{node.attr}" if prefix else None
    return None


def re_bindings(tree: ast.AST) -> tuple[set[str], dict[str, str]]:
    """How TREE's module reaches ``re``, so an aliased import cannot hide a call.

    Returns (module_names, func_names). ``module_names`` are the local names bound
    to the module itself (``import re`` -> ``re``; ``import re as x`` -> ``x``).
    ``func_names`` maps a locally-bound name to the ``re`` function it names
    (``from re import compile`` -> ``compile: compile``; ``... import sub as s``
    -> ``s: sub``). Bare ``re`` is always a module name, so a file that calls
    ``re.sub`` with no visible ``import re`` is still inspected.

    Shared by every lint that matches ``re.*`` calls: one resolver means two lints
    cannot disagree about which spellings count.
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

    Both spellings: the attribute form (``re.sub``, or an alias ``x.sub`` where
    ``x`` is bound to the module) and the bare-name form (``sub`` imported with
    ``from re import sub``)."""
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in module_names and func.attr in wanted:
            return func.attr
    elif isinstance(func, ast.Name):
        mapped = func_names.get(func.id)
        if mapped in wanted:
            return mapped
    return None
