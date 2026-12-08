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
# `iter_nodes` walks any tree-sitter tree, so the JS grammar uses it too.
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
    """1-based line -> the comment text on it. A newline joins two comments on one
    line (``/*a*/ x /*b*/``), so no phrase matches across the two."""
    merged: dict[int, str] = {}
    for line, text in fragments:
        merged[line] = f"{merged[line]}\n{text}" if line in merged else text
    return merged


def _node_fragments(node: Node) -> list[tuple[int, str]]:
    """(1-based line, text on that line) for each line that a comment NODE spans.
    A JS block comment is one node over many lines."""
    text = node.text.decode("utf-8", "replace")
    first = node.start_point[0] + 1
    return [
        (first + offset, fragment.rstrip("\r"))
        for offset, fragment in enumerate(text.split("\n"))
    ]


def python_comments(source: str) -> dict[int, str]:
    """1-based line -> comment text, for every comment in Python SOURCE.

    Python's own tokenizer reads them, so a `#` inside a string literal is no
    comment. Raises ``tokenize.TokenError`` or ``SyntaxError`` on source that does
    not tokenize.
    """
    return dict(_python_comment_items(source))


@lru_cache(maxsize=1)
def _python_comment_items(source: str) -> tuple[tuple[int, str], ...]:
    """``python_comments``, memoized on SOURCE and frozen so readers can share it.
    ``tokenize`` is pure Python, so a second pass costs as much as a lint."""
    return tuple(
        {
            token.start[0]: token.string
            for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.COMMENT
        }.items()
    )


def py_comments(source: str) -> CommentMap:
    """``python_comments`` for Python SOURCE that may not tokenize.

    A `\\r` breaks a line too, so a comment's line is the line `ast` reports. A
    file that does not tokenize falls back to ``text_comments``. "No comments"
    on such a file would be a false green.
    """
    normalized = "\n".join(python_lines(source))
    try:
        found = python_comments(normalized)
    except (tokenize.TokenError, SyntaxError):
        return CommentMap(text_comments(normalized).items())
    return CommentMap(found.items(), lambda: _python_opens(normalized))


def _python_opens(normalized: str) -> frozenset[int]:
    """The opener lines of NORMALIZED Python, or none when it does not parse.
    Source can tokenize and still not parse, and then only the opener lines are lost."""
    try:
        return python_opening_lines(normalized)
    except SyntaxError:
        return frozenset()


def shell_comments(script: str) -> CommentMap:
    """1-based line -> comment text, for every bash ``comment`` node in SCRIPT.

    The grammar keeps a heredoc body out, because that body is data. A
    ``PathologicalInputError`` from ``parse`` propagates, so no lint passes the
    input that an adversary controls.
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

    A `//` inside a string is no comment, and every line of a `/* … */` is one.
    PATH picks the grammar. Under the JavaScript grammar, a `.ts` file's type
    annotations become ERROR nodes and drop the comments after them.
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

    The bytes outside every scalar that PyYAML's scanner reports are the comments,
    so a `#` inside a quoted value is no comment. The KEY `run:`, never the `|`
    style, picks the values that go to ``shell_comments``. A text that PyYAML
    cannot scan falls back to ``text_comments``, so a malformed file is no false green.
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

    Use it only for a language with no parser here, such as Markdown, or as the
    fallback for a file that does not parse.
    """
    return {
        lineno: body
        for lineno, line in enumerate(text.split("\n"), 1)
        if (body := comment_body(line)) is not None
    }


def marker_comments(text: str, path: str, *, prose: bool = False) -> CommentMap:
    """1-based line -> where an opt-out marker may sit on that line of PATH.

    * A workflow takes ``yaml_marker_comments``. A `#` in a quoted value or a
      `pwsh` script is no marker.
    * A PROSE document takes the whole line, because ``comment_body`` reads no `<!-- -->`.
    * Every other language takes ``comment_lines``.
    """
    if prose:
        return CommentMap(enumerate(text.split("\n"), 1))
    if is_yaml_source(path):
        return yaml_marker_comments(text)
    return comment_lines(text, path)


def comment_lines(text: str, path: str) -> CommentMap:
    """1-based line -> the comment text on that line, from the grammar of PATH's
    language, or from ``text_comments`` when the language has none here."""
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
