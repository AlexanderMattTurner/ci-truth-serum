#!/usr/bin/env python3
"""Flag a text-mode filesystem call that does not name its encoding.

The platform default encoding is not UTF-8 on every host. The check flags these
calls with no ``encoding`` argument:

- ``<anything>.read_text(...)`` (arg 0) or ``.write_text(...)`` (arg 1);
- builtin ``open(...)`` in text mode (arg 3);
- ``tempfile.{NamedTemporaryFile,TemporaryFile,SpooledTemporaryFile}(...)`` in
  text mode (arg 2), as these default to BINARY.

``encoding=None`` is no encoding. The check skips a non-constant mode, a splat,
and ``<obj>.open(...)``. Opt out with ``# allow-unspecified-encoding: <reason>``
on the call's method-name line or on the line where its arguments close.
"""

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import trees, walk  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import py_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-unspecified-encoding"

_TEXT_METHODS = {"read_text": 0, "write_text": 1}  # method -> `encoding` arg index

# factory -> (`mode` index, `encoding` index). SpooledTemporaryFile takes `max_size` first.
_TEMPFILE_FACTORIES = {
    "NamedTemporaryFile": (0, 2),
    "TemporaryFile": (0, 2),
    "SpooledTemporaryFile": (1, 3),
}

_OPEN_MODE_INDEX = 1  # builtin open(file, mode, buffering, encoding, ...)
_OPEN_ENCODING_INDEX = 3

_TEXT, _BINARY, _UNKNOWN = "text", "binary", "unknown"


def _has_splat(call: ast.Call) -> bool:
    """True if a `*args`/`**kwargs` splat could be carrying the encoding."""
    return any(isinstance(a, ast.Starred) for a in call.args) or any(
        kw.arg is None for kw in call.keywords
    )


def _is_none(node: ast.expr) -> bool:
    """True if NODE is the literal `None`."""
    return isinstance(node, ast.Constant) and node.value is None


def _supplies(call: ast.Call, name: str, index: int) -> bool:
    """True if CALL passes a non-`None` encoding as NAME or at INDEX."""
    for kw in call.keywords:
        if kw.arg == name:
            return not _is_none(kw.value)
    return len(call.args) > index and not _is_none(call.args[index])


def _mode_kind(call: ast.Call, index: int, default: str) -> str:
    """Whether CALL opens in text or binary mode, from its `mode` keyword or its
    positional INDEX, else DEFAULT. A mode the AST cannot read is `_UNKNOWN`.
    """
    for kw in call.keywords:
        if kw.arg == "mode":
            value = kw.value
            break
    else:
        if len(call.args) <= index:
            return default
        value = call.args[index]
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return _BINARY if "b" in value.value else _TEXT
    return _UNKNOWN


def _offends(call: ast.Call) -> bool:
    """Whether CALL is a text-mode filesystem call with no encoding."""
    if _has_splat(call):
        return False

    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in _TEXT_METHODS:
        return not _supplies(call, "encoding", _TEXT_METHODS[func.attr])

    # Builtin `open` only: an ast.Name, so same-named attribute calls are excluded.
    if isinstance(func, ast.Name) and func.id == "open":
        return _mode_kind(call, _OPEN_MODE_INDEX, _TEXT) == _TEXT and not _supplies(
            call, "encoding", _OPEN_ENCODING_INDEX
        )

    name = (
        func.attr
        if isinstance(func, ast.Attribute)
        else (func.id if isinstance(func, ast.Name) else None)
    )
    if name in _TEMPFILE_FACTORIES:
        mode_index, encoding_index = _TEMPFILE_FACTORIES[name]
        return _mode_kind(call, mode_index, _BINARY) == _TEXT and not _supplies(
            call, "encoding", encoding_index
        )

    return False


def violations(text: str) -> list[int]:
    """1-based lines of every unexempted text-mode call that names no encoding,
    at the callee's end line. A file that does not parse gets a per-line scan.
    """
    said = py_comments(text)

    def exempt(call: ast.Call) -> bool:
        # Only the two lines the call owns. Other lines can hold a nested call's
        # marker.
        anchors = {call.func.end_lineno or call.lineno, call.end_lineno or call.lineno}
        return any(annotated(said.get(n, ""), OPT_OUT) for n in anchors)

    return sorted(
        node.func.end_lineno or node.lineno
        for tree in trees(text)
        for node in walk(tree)
        if isinstance(node, ast.Call) and _offends(node) and not exempt(node)
    )


def main(argv: list[str]) -> int:
    return run_line_checks(
        argv,
        violations,
        "text-mode file call with no encoding= — decodes with the platform default, "
        'which is not UTF-8 on every host. Pass encoding="utf-8" explicitly, or '
        f"annotate a justified case with `# {OPT_OUT}: <reason>`.",
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
