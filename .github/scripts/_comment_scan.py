"""Which lines of a source file are comment prose, and which block owns each line.

`comment-block-length.py` asks this module how far one block of prose runs. Each
language answers from its own grammar. Python uses `tokenize` and `ast`. Shell uses
tree-sitter-bash and JavaScript and TypeScript use tree-sitter, both through the
`ci_truth_serum` package. YAML uses PyYAML's scanner. A parse error raises, because
the comments after the error are invisible and the file reads as leaner than it is.

This is the reader that agent-glovebox's `_comment_scan.py` defines, cut to the
languages that this tree holds.
"""

import ast
import io
import token
import tokenize
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

from ci_truth_serum import _cts_bash_ast, _cts_js_ast
from ci_truth_serum._cts_yaml_views import yaml_comment_view

DOCSTRING = "docstring"
COMMENT = "comment"

PYTHON = "python"
SHELL = "shell"
JAVASCRIPT = "javascript"
YAML = "yaml"

_SUFFIXES = {
    ".py": PYTHON,
    ".bash": SHELL,
    ".sh": SHELL,
    ".mjs": JAVASCRIPT,
    ".js": JAVASCRIPT,
    ".cjs": JAVASCRIPT,
    ".ts": JAVASCRIPT,
    ".yaml": YAML,
    ".yml": YAML,
}
_INTERPRETERS = {"python": PYTHON, "python3": PYTHON, "bash": SHELL, "sh": SHELL}

SUFFIXES = frozenset(_SUFFIXES)


class GrammarParseError(RuntimeError):
    """A grammar could not read a file, so the comments after the error are invisible."""


@dataclass(frozen=True, slots=True)
class Block:
    """One run of adjacent comment lines, and the lines it owns alone.

    `kind` is DOCSTRING when a line of the run came from a Python docstring or a
    JSDoc `/**` block. `owned` holds the 1-based lines whose whole content is the
    comment. A line that a comment shares with code belongs to the code.
    """

    kind: str
    owned: tuple[int, ...]

    @property
    def start(self) -> int:
        """The first line that the block owns."""
        return self.owned[0]

    @property
    def end(self) -> int:
        """The last line that the block owns."""
        return self.owned[-1]


@dataclass(frozen=True)
class Source:
    """A parsed source file: its text, its lines, its language and its comment blocks."""

    path: Path
    text: str
    lines: list[str]
    blocks: list[Block]
    language: str


def _by_shebang(first_line: str) -> str | None:
    """The language that a `#!` line names, through `env` when the line uses it."""
    if not first_line.startswith("#!"):
        return None
    words = first_line[2:].split()
    if not words:
        return None
    command = PurePosixPath(words[0]).name
    if command == "env":
        rest = [
            word for word in words[1:] if not word.startswith("-") and "=" not in word
        ]
        command = PurePosixPath(rest[0]).name if rest else ""
    return _INTERPRETERS.get(command) or _INTERPRETERS.get(
        command.rstrip("0123456789.")
    )


def language_of(path: Path, text: str) -> str | None:
    """PATH's language from its suffix, or from TEXT's `#!` line when PATH has none."""
    if path.suffix:
        return _SUFFIXES.get(path.suffix)
    return _by_shebang(text.split("\n", 1)[0])


def is_test(path: Path) -> bool:
    """The test-file convention: under a `tests/` directory, or a test file's name."""
    if "tests" in path.parts or path.name == "conftest.py":
        return True
    name = path.name
    if path.suffix == ".py" and (name.startswith("test_") or name.endswith("_test.py")):
        return True
    parts = name.split(".")
    return len(parts) >= 3 and parts[-2] == "test"


def in_scope(
    rel: str,
    *,
    exists: Callable[[Path], bool] = Path.is_file,
    read_text: Callable[[Path], str] | None = None,
) -> bool:
    """Whether a tracked path is a source file that this reader judges.

    `exists` and `read_text` let the commit gate judge the index, where a path
    can exist that the worktree deleted.
    """
    path = Path(rel)
    if not exists(path) or is_test(path):
        return False
    if path.suffix:
        return path.suffix in _SUFFIXES
    if read_text is not None:
        first = read_text(path).split("\n", 1)[0]
    else:
        with path.open(encoding="utf-8", errors="replace") as handle:
            first = handle.readline()
    return _by_shebang(first) is not None


def _own_lines(prefix: str, row: int, end_row: int, suffix: str = "") -> set[int]:
    """The 1-based lines that a comment OWNS, from its 0-based start and end rows.

    PREFIX and SUFFIX are the text outside the comment on those two rows.
    """
    first = row + 1 if not prefix.strip() else row + 2
    last = end_row + 1 if not suffix.strip() else end_row
    return set(range(first, last + 1))


def _docstring_owners(tree: ast.Module) -> list[ast.Constant]:
    """The leading string of every module, class and function in TREE."""
    found = []
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if not isinstance(node, owners) or not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            found.append(first.value)
    return found


def module_docstring_lines(text: str, name: str) -> frozenset[int]:
    """The 1-based lines that a Python module's docstring spans."""
    body = ast.parse(text, filename=name).body
    if not body or not isinstance(body[0], ast.Expr):
        return frozenset()
    value = body[0].value
    if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
        return frozenset()
    return frozenset(range(value.lineno, (value.end_lineno or value.lineno) + 1))


def _byte_prefix(line: str, column: int) -> str:
    return line.encode()[:column].decode(errors="replace")


def _byte_suffix(line: str, column: int) -> str:
    return line.encode()[column:].decode(errors="replace")


def _kinds_py(text: str, lines: list[str], name: str) -> dict[int, str]:
    """The kind of each prose line in a Python file. `ast` counts a column in
    bytes and `tokenize` counts it in characters, so each one slices its own way."""
    kinds: dict[int, str] = {}
    for doc in _docstring_owners(ast.parse(text, filename=name)):
        row, end_row = doc.lineno - 1, (doc.end_lineno or doc.lineno) - 1
        owned = _own_lines(
            _byte_prefix(lines[row], doc.col_offset),
            row,
            end_row,
            _byte_suffix(lines[end_row], doc.end_col_offset or 0),
        )
        kinds.update(dict.fromkeys(owned, DOCSTRING))
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type != token.COMMENT:
            continue
        row = tok.start[0] - 1
        owned = _own_lines(
            lines[row][: tok.start[1]], row, row, lines[row][tok.end[1] :]
        )
        kinds.update(dict.fromkeys(owned, COMMENT))
    return kinds


def _kinds_sh(text: str, lines: list[str], name: str) -> dict[int, str]:
    """The kind of each comment line in a shell file, from tree-sitter-bash."""
    if _cts_bash_ast.parse(text).has_error:
        raise GrammarParseError(f"{name}: tree-sitter-bash could not parse it")
    kinds: dict[int, str] = {}
    for start, _ in _cts_bash_ast.comment_spans(text):
        row = text.count("\n", 0, start)
        column = start - (text.rfind("\n", 0, start) + 1)
        kinds.update(dict.fromkeys(_own_lines(lines[row][:column], row, row), COMMENT))
    return kinds


def _kinds_js(text: str, lines: list[str], name: str) -> dict[int, str]:
    """The kind of each comment line in a JavaScript or TypeScript file. A `/**`
    opener marks a JSDoc block, which answers to the docstring cap."""
    root = _cts_js_ast.parse(text, name)
    if root.has_error:
        raise GrammarParseError(f"{name}: tree-sitter could not parse it")
    source = text.encode()
    kinds: dict[int, str] = {}
    for node in _cts_bash_ast.iter_nodes(root, "comment"):
        (row, column), (end_row, end_column) = node.start_point, node.end_point
        owned = _own_lines(
            _byte_prefix(lines[row], column),
            row,
            end_row,
            _byte_suffix(lines[end_row], end_column),
        )
        opener = source[node.start_byte : node.start_byte + 3]
        kinds.update(dict.fromkeys(owned, DOCSTRING if opener == b"/**" else COMMENT))
    return kinds


def _kinds_yaml(text: str, lines: list[str], name: str) -> dict[int, str]:
    """The kind of each comment line in a YAML file, from PyYAML's scanner.

    The comment view keeps each comment at its own column and blanks the rest.
    A line is a comment line when its view and its text open at one column.
    """
    try:
        for _ in yaml.scan(text, Loader=yaml.SafeLoader):
            pass
    except yaml.YAMLError as err:
        raise GrammarParseError(f"{name}: PyYAML could not scan it: {err}") from err
    kinds: dict[int, str] = {}
    for number, (view, line) in enumerate(zip(yaml_comment_view(text), lines), start=1):
        if (
            view.strip()
            and view.lstrip().startswith("#")
            and not line[: len(view) - len(view.lstrip())].strip()
        ):
            kinds[number] = COMMENT
    return kinds


_READERS = {
    PYTHON: _kinds_py,
    SHELL: _kinds_sh,
    JAVASCRIPT: _kinds_js,
    YAML: _kinds_yaml,
}


def _blocks(kinds: dict[int, str]) -> list[Block]:
    """Group prose lines into maximal runs of adjacent lines. A run is a DOCSTRING
    when any of its lines is one."""
    blocks: list[Block] = []
    run: list[int] = []
    for line in sorted(kinds):
        if run and line != run[-1] + 1:
            blocks.append(_block(run, kinds))
            run = []
        run.append(line)
    if run:
        blocks.append(_block(run, kinds))
    return blocks


def _block(run: list[int], kinds: dict[int, str]) -> Block:
    kind = DOCSTRING if any(kinds[n] == DOCSTRING for n in run) else COMMENT
    return Block(kind=kind, owned=tuple(run))


def parse(path: Path, text: str) -> Source:
    """Parse TEXT as PATH's language. PATH chooses the reader and names the file."""
    language = language_of(path, text)
    if language is None:
        raise ValueError(f"{path}: no reader answers for it")
    lines = text.split("\n")
    kinds = _READERS[language](text, lines, str(path))
    if lines and lines[0].startswith("#!"):
        kinds.pop(1, None)
    return Source(
        path=path, text=text, lines=lines, blocks=_blocks(kinds), language=language
    )
