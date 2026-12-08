"""Find the comments of a file with the grammar of its own language.

Four checks read NARRATION, not code: `check_drift_guards`,
`check_graceful_handwave`, `check_historical_comments` and `check_workflow_refs`.
Each one needs to know which lines carry a comment, and what the comment says. That
is a question about the grammar. A scan for a delimiter gets it wrong in both
directions, and one direction gives no error. Each line below is a real line from
this repository, with the verdict of a delimiter scan:

    const m = "see // not a comment";   read as a comment — it is a value
    run(); /* narration */              read as code — no ` // ` on the line
    hint = 'add # allow-history: <r>'   read as an opt-out, which SUPPRESSES,
                                        so the check turns itself off

``comment_lines`` is the one entry point. Give it the text and the path, and it
uses the grammar that the path names: ``tokenize`` for Python, tree-sitter-bash for
shell, tree-sitter-{javascript,typescript} for JS/TS, and the PyYAML scanner plus
the bash grammar for YAML. Each check still judges the PROSE inside a comment with
its own regex, because English has no grammar here to parse.

Line numbers are 1-based physical lines, numbered as the grammar numbers them. A
caller counts lines with ``_cts_sources.source_lines(text, path)``. Python breaks
lines on ``\\n`` and ``\\r``, as ``ast`` does. Each other language here breaks
lines on ``\\n`` only. ``str.splitlines`` also breaks on ``\\v``, ``\\f`` and
U+2028, and no parser here does, so a count with it moves each later line number.
"""

import io
import sys
import tokenize
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import yaml
from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
# `iter_nodes` walks any tree-sitter tree, bash or not, so both grammars below
# share the one traversal rather than each growing a copy of it.
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    iter_nodes,
    opening_lines,
    parse as _parse_bash,
)
from _cts_js_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    is_js_source,
    parse as _parse_js,
)
from _cts_py_ast import opening_lines as python_opening_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import lines as python_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_annotations import CommentMap, annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import comment_body  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_python_source, is_shell_source, is_yaml_source, source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    workflow_opening_lines,
    yaml_comment_text,
    yaml_marker_comments,
    yaml_run_scalars,
    yaml_run_script,
    yaml_scannable,
)


def _merge(fragments: Iterable[tuple[int, str]]) -> dict[int, str]:
    """1-based line -> the comment text on it, joining the fragments of a line
    that carries more than one comment (``/*a*/ x /*b*/``) with a newline, so a
    phrase is matched within one comment rather than across two."""
    merged: dict[int, str] = {}
    for line, text in fragments:
        merged[line] = f"{merged[line]}\n{text}" if line in merged else text
    return merged


def _node_fragments(node: Node) -> list[tuple[int, str]]:
    """(1-based line, text on that line) for a comment NODE, one entry per line
    it spans — a JS block comment is a single node covering many lines, and every
    caller here is line-oriented."""
    text = node.text.decode("utf-8", "replace")
    first = node.start_point[0] + 1
    return [
        (first + offset, fragment.rstrip("\r"))
        for offset, fragment in enumerate(text.split("\n"))
    ]


def python_comments(source: str) -> dict[int, str]:
    """1-based line -> comment text, for every comment in Python SOURCE.

    Read from Python's OWN tokenizer rather than scanned out of the text. "Is
    this `#` a comment or a character inside a string literal?" is a question
    about the grammar, and the text answer gets it wrong in the direction that
    matters here: a lint fixture or an error message containing `# canonical
    rows, mirrored from X` is a value the program builds, not an author claiming
    anything about the tree — yet it reads as a comment to any `find(" # ")`.
    That false positive is not hypothetical; it is what these checks' own test
    fixtures produce.

    Raises ``tokenize.TokenError`` / ``SyntaxError`` on source that does not
    tokenize; ``comment_lines`` decides what a caller does about that.
    """
    return dict(_python_comment_items(source))


@lru_cache(maxsize=1)
def _python_comment_items(source: str) -> tuple[tuple[int, str], ...]:
    """``python_comments``, memoized on SOURCE and frozen so the cache can be
    shared. ``run_tier`` hands one file to every member of a tier in turn, and
    three of the comment readers each tokenized it again; ``tokenize`` is pure
    Python, so each pass cost as much as the lint's own work."""
    return tuple(
        {
            token.start[0]: token.string
            for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.COMMENT
        }.items()
    )


def py_comments(source: str) -> CommentMap:
    """``python_comments`` for Python SOURCE that may not tokenize.

    Lines are numbered the way the Python grammar numbers them, which is
    ``source_lines(source, path)`` for a Python PATH: a `\\r` is a line break
    too. So a comment's line is the line `ast` reports for the code beside it.
    A file that does not tokenize (a syntax error, a half-written edit) falls
    back to ``text_comments`` rather than reporting no comments at all: "no
    findings" on an unparseable file is the false green this pack exists to
    catch.
    """
    normalized = "\n".join(python_lines(source))
    try:
        found = python_comments(normalized)
    except (tokenize.TokenError, SyntaxError):
        return CommentMap(text_comments(normalized).items())
    return CommentMap(found.items(), lambda: _python_opens(normalized))


def _python_opens(normalized: str) -> frozenset[int]:
    """The opener lines of NORMALIZED Python, or none when it does not parse.

    Source can tokenize and still not parse: syntax newer than this interpreter,
    or a half-written edit. Its comments are still exact, and only the opener
    lines, which need the tree, are lost."""
    try:
        return python_opening_lines(normalized)
    except SyntaxError:
        return frozenset()


def shell_comments(script: str) -> CommentMap:
    """1-based line -> comment text, for every bash ``comment`` node in SCRIPT.

    Mandatory for the reason `.claude/rules/shell-lint-parsing.md` gives: "is
    this a comment, or data a command prints?" is a question about the grammar.
    Measured on this package's own two probes, the text heuristic reads a whole
    HEREDOC BODY as comments — the documented false-positive class, since a
    heredoc is data no shell executes and nobody authored as a claim about the
    tree.

    ``PathologicalInputError`` from ``parse`` propagates: a lint that degraded to
    "no findings" on the one input an adversary controls would be exactly the
    false green this pack exists to catch.
    """
    root = _parse_bash(script)
    return CommentMap(
        _merge(
            fragment
            for node in iter_nodes(root, "comment")
            for fragment in _node_fragments(node)
        ).items(),
        opening_lines(root),
    )


def js_comments(source: str, path: str) -> CommentMap:
    """1-based line -> comment text, for every JS/TS ``comment`` node in SOURCE.

    Both comment shapes come from the grammar, so a `//` inside a string or a
    template literal is not one, and every line of a `/* … */` block is — the two
    the text heuristic inverts. PATH picks the grammar (see ``_cts_js_ast``); it is
    never sniffed from the content, because a `.ts` file's type annotations parse
    as ERROR nodes under the JavaScript grammar and would drop the comments
    after them.
    """
    root = _parse_js(source, path)
    return CommentMap(
        _merge(
            fragment
            for node in iter_nodes(root, "comment")
            for fragment in _node_fragments(node)
        ).items(),
        opening_lines(root),
    )


def yaml_comments(text: str) -> CommentMap:
    """1-based line -> comment text, for a YAML document holding shell.

    A YAML parser drops comments before it returns a document, so there is no
    comment node to walk. PyYAML's SCANNER still reports where every scalar
    starts and ends, and `yaml_comment_view` inverts that into the bytes no
    scalar covers. A `#` inside a quoted scalar is a value the file's own author
    writes, so it is not a comment: `name: "# allow-workflow-ref: x"` says
    nothing about this tree. Reading it as one SUPPRESSED the lint, which is the
    fail-open direction.

    A workflow holds a second language. A `run:` value is a shell script, where
    a `#` does open a comment, and PyYAML reports that value as one scalar. So
    each `run:` scalar goes to ``shell_comments`` and the bash grammar answers
    the same question inside it. The KEY picks those scalars, never the block
    style `|`: a `run: 'git diff  # why'` is a script written on one line, and a
    `description: |` body is prose. ``yaml_run_script`` blanks the YAML that
    writes each scalar and keeps every offset, so a line number the bash grammar
    reports is the file's own.

    A text PyYAML cannot scan falls back to ``text_comments``, as the Python
    branch of ``comment_lines`` does for source that will not tokenize. The
    views above err the other way on such a text, and both directions are right
    for what they read: a lost marker leaves a finding standing, but an
    all-blank view reports a malformed workflow as having no comments at all,
    which is the false green. The cost of the fallback is that a `#` inside a
    quoted scalar reads as a comment again, so an opt-out written there
    suppresses — on a file that does not parse, and only until it does.
    """
    if not yaml_scannable(text):
        return CommentMap(text_comments(text).items())
    try:
        scalars = yaml_run_scalars(text)
    except yaml.YAMLError:
        # It scans, but will not compose: the same fallback.
        return CommentMap(text_comments(text).items())
    fragments = [
        (lineno, body)
        for lineno, line in enumerate(yaml_comment_text(text).split("\n"), 1)
        if (body := comment_body(line)) is not None
    ]
    for scalar in scalars:
        offset = text.count("\n", 0, scalar.start)
        script = shell_comments(yaml_run_script(text, scalar))
        fragments += [(offset + lineno, comment) for lineno, comment in script.items()]
    return CommentMap(
        _merge(sorted(fragments)).items(), workflow_opening_lines(text, scalars)
    )


def text_comments(text: str) -> dict[int, str]:
    """1-based line -> comment text, scanned out of TEXT by delimiter.

    Correct only where no grammar can answer, which is now Markdown, rst, and
    whatever else a comment-reading lint is pointed at. Everything above
    replaces this for the language it owns, so reaching for it is a statement
    that the language has no parser here — never a default.

    YAML used to land here, and that was the last fail-open of its class: the
    scan read a `#` inside a quoted scalar as a comment, so an opt-out token
    written in a `name:` value SUPPRESSED the lint. ``yaml_comments`` owns YAML
    now.
    """
    return {
        lineno: body
        for lineno, line in enumerate(text.split("\n"), 1)
        if (body := comment_body(line)) is not None
    }


def marker_comments(text: str, path: str, *, prose: bool = False) -> CommentMap:
    """1-based line -> where an opt-out marker may sit on that line of PATH.

    PROBLEM CLASS — which text may carry an opt-out. The answer differs from
    ``comment_lines`` in two places, and a lint that took the wrong one either
    honoured a marker a command prints or lost one an author wrote:

      * a workflow takes ``yaml_marker_comments``: a real YAML comment, or a
        real comment in a script GitHub hands to bash. A `#` inside a quoted
        value, or inside a `pwsh` script, is not a marker;
      * a PROSE document (Markdown, rst) takes the whole line. It has no
        comment grammar here, and the `<!-- … -->` form an author writes is no
        comment to ``comment_body``.

    Every other language takes ``comment_lines``.
    """
    if prose:
        return CommentMap(enumerate(text.split("\n"), 1))
    if is_yaml_source(path):
        return yaml_marker_comments(text)
    return comment_lines(text, path)


def comment_lines(text: str, path: str) -> CommentMap:
    """1-based line -> the comment text on that line, using the grammar PATH's
    language provides and falling back to ``text_comments`` when it has none.

    A Python file that does not tokenize (a syntax error, a half-written edit)
    falls back too rather than reporting no comments at all: "no findings" on an
    unparseable file is the false green this pack exists to catch, and other
    tooling owns the syntax error itself.
    """
    if is_python_source(path):
        return py_comments(text)
    if is_shell_source(path, text.split("\n", 1)[0]):
        return shell_comments(text)
    if is_js_source(path):
        return js_comments(text, path)
    if is_yaml_source(path):
        return yaml_comments(text)
    return CommentMap(text_comments(text).items())


class SourceHits(Protocol):
    """The 1-based lines in one source file that a check finds."""

    def __call__(self, text: str, path: str, /) -> list[int]: ...


class PythonHits(Protocol):
    """The 1-based lines in one Python source that a check finds."""

    def __call__(self, text: str, /) -> list[int]: ...


def unannotated_source_hits(
    text: str, path: str, js_hits: SourceHits, py_hits: PythonHits, opt_out: str
) -> list[int]:
    """The lines of JS_HITS or PY_HITS in TEXT that carry no OPT_OUT annotation.

    PATH picks the grammar, and a path of neither language has no hits. Each
    grammar counts lines its own way: ``trees`` normalizes CR and CRLF, and
    tree-sitter breaks on ``\\n`` alone. ``source_lines`` uses the same rule
    as the grammar, so the annotation lookup reads the right line.
    """
    if is_js_source(path):
        hits = js_hits(text, path)
    elif is_python_source(path):
        hits = py_hits(text)
    else:
        return []
    physical = source_lines(text, path)
    said = marker_comments(text, path)
    return sorted(
        lineno
        for lineno in set(hits)
        if lineno <= len(physical)
        and not annotated_near(physical, lineno, opt_out, comments=said)
    )
