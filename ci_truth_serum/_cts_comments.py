"""Find the comments of a file with the grammar of its own language.

The checks that read narration need to know which lines carry a comment. A
delimiter scan reads both of these lines wrong:

    const m = "see // not a comment";   a value, not a comment
    hint = 'add # allow-history: <r>'   a string, not an opt-out

``comment_lines`` picks the grammar from the path. Line numbers are the 1-based
physical lines of that grammar, so count them with ``_cts_sources.source_lines``.
``str.splitlines`` also breaks on ``\\v`` and ``\\f`` and moves later lines.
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
# `iter_nodes` walks any tree-sitter tree, JS included.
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
    """1-based line -> comment text. A newline joins two comments on one line,
    so no phrase matches across them."""
    merged: dict[int, str] = {}
    for line, text in fragments:
        merged[line] = f"{merged[line]}\n{text}" if line in merged else text
    return merged


def _node_fragments(node: Node) -> list[tuple[int, str]]:
    """(1-based line, text) for each line that a comment NODE spans."""
    text = node.text.decode("utf-8", "replace")
    first = node.start_point[0] + 1
    return [
        (first + offset, fragment.rstrip("\r"))
        for offset, fragment in enumerate(text.split("\n"))
    ]


def python_comments(source: str) -> dict[int, str]:
    """1-based line -> comment text in Python SOURCE, read by ``tokenize``.
    Raises on source that does not tokenize."""
    return dict(_python_comment_items(source))


@lru_cache(maxsize=1)
def _python_comment_items(source: str) -> tuple[tuple[int, str], ...]:
    """``python_comments``, memoized, because ``tokenize`` is slow."""
    return tuple(
        {
            token.start[0]: token.string
            for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.COMMENT
        }.items()
    )


def py_comments(source: str) -> CommentMap:
    """``python_comments`` on lines as `ast` counts them. Source that does not
    tokenize falls back to ``text_comments``, so it is no false green."""
    normalized = "\n".join(python_lines(source))
    try:
        found = python_comments(normalized)
    except (tokenize.TokenError, SyntaxError):
        return CommentMap(text_comments(normalized).items())
    return CommentMap(found.items(), lambda: _python_opens(normalized))


def _python_opens(normalized: str) -> frozenset[int]:
    """The opener lines of NORMALIZED, or none when it tokenizes but does not parse."""
    try:
        return python_opening_lines(normalized)
    except SyntaxError:
        return frozenset()


def shell_comments(script: str) -> CommentMap:
    """1-based line -> text of each bash ``comment`` node; a heredoc body is data.
    ``PathologicalInputError`` propagates, so hostile input passes no lint."""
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
    """1-based line -> text of each JS/TS ``comment`` node. PATH picks the grammar,
    because the JS grammar drops the comments after a `.ts` type annotation."""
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
    """1-based line -> comment text in YAML. The comments are the bytes outside
    PyYAML's scalars, plus ``shell_comments`` of each `run:` value. Text that does
    not scan falls back to ``text_comments``, so it is no false green."""
    if not yaml_scannable(text):
        return CommentMap(text_comments(text).items())
    try:
        scalars = yaml_run_scalars(text)
    except yaml.YAMLError:
        # It scans but does not compose: the same fallback.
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
    """1-based line -> comment text, by delimiter. Use it only with no parser."""
    return {
        lineno: body
        for lineno, line in enumerate(text.split("\n"), 1)
        if (body := comment_body(line)) is not None
    }


def marker_comments(text: str, path: str, *, prose: bool = False) -> CommentMap:
    """1-based line -> where an opt-out marker may sit in PATH: a workflow's
    ``yaml_marker_comments``, a PROSE line whole (``comment_body`` reads no `<!--`),
    or else ``comment_lines``."""
    if prose:
        return CommentMap(enumerate(text.split("\n"), 1))
    if is_yaml_source(path):
        return yaml_marker_comments(text)
    return comment_lines(text, path)


def comment_lines(text: str, path: str) -> CommentMap:
    """1-based line -> comment text, by the grammar of PATH's language."""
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
    """The lines a check finds in one source file."""

    def __call__(self, text: str, path: str, /) -> list[int]: ...


class PythonHits(Protocol):
    """The lines a check finds in one Python source."""

    def __call__(self, text: str, /) -> list[int]: ...


def unannotated_source_hits(
    text: str, path: str, js_hits: SourceHits, py_hits: PythonHits, opt_out: str
) -> list[int]:
    """The lines of JS_HITS or PY_HITS in TEXT with no OPT_OUT annotation.
    ``source_lines`` breaks lines as the grammar does, so the lookup is exact."""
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
