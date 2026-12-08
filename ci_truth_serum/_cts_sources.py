"""Tell which language or kind of file a check reads, find the tracked shell files, and list source lines."""

import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import lines as python_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position


def is_workflow_path(path: str) -> bool:
    """True when PATH names a workflow or a composite action under `.github/`.

    PROBLEM CLASS — which YAML files hold `run:` scripts GitHub executes. Seven
    modules held their own copy of this pattern; one definition, so a shell
    check and the tier runner agree on which files they read.
    """
    return bool(_WORKFLOW_PATH.search(path.replace("\\", "/")))


_WORKFLOW_PATH = re.compile(r"(?:^|/)\.github/(?:workflows|actions)/.*\.ya?ml$")


# A path that names a test file: a tests/ (or __tests__/, specs/) directory
# component, a `test_*` or `conftest` module, or a `test.*` / `spec.*` /
# `*.test.*` / `*.spec.*` suite. One definition, so a lint that scopes itself to
# (or away from) tests classifies a path the same way as every other.
#
# Each alternative must accept the SHORTEST member of its class, not just the
# long ones. The two hand-rolled peers this replaced both demanded a separator
# after `test`, so `test.py`, `x/test.py` and `conftest.py` were all False — and
# a `skipif` hiding in `conftest.py`, where collection-time skips most naturally
# live, escaped check_toolchain_skips entirely. A scope filter's recall bug is
# invisible: it yields a green vacuous pass, never an error. Hence the basename
# alternative takes `^` or any of `/._-` as its left boundary; that boundary
# stays mandatory, so `latest.py`, `protest.mjs` and `spectrum.ts` stay out.
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|specs?)/"
    r"|(?:^|/)test_[^/]*$"
    r"|(?:^|[/._-])(?:conftest|test|spec)s?\.[^./]+$"
)
# A tracked file whose NAME says it is shell. An extensionless file is shell only
# if its shebang says so, which needs a read — hence the two-step in
# `tracked_shell_files`.
_SHELL_SUFFIX = re.compile(r"\.(?:sh|bash)$")
_SHELL_SHEBANG = re.compile(r"^#!.*\b(?:bash|sh)\b")
_PYTHON_SUFFIX = re.compile(r"\.pyi?$")
_YAML_SUFFIX = re.compile(r"\.ya?ml$")


# Markdown and reStructuredText: a document whose every line is narration.
_PROSE_SUFFIX = re.compile(r"\.(?:md|markdown|mdx|rst)$", re.IGNORECASE)


def is_prose_path(path: str) -> bool:
    """True when PATH names a prose document (Markdown or reStructuredText).

    PROBLEM CLASS — two lints kept their own list of prose suffixes, and the
    lists disagreed on `.mdx`. One definition, so a document is prose to every
    lint or to none.
    """
    return bool(_PROSE_SUFFIX.search(path))


def source_lines(text: str, path: str = "") -> list[str]:
    """TEXT's physical lines, numbered the way the grammar of PATH numbers them.

    PROBLEM CLASS — two numberings of one file's lines. A finding's line comes
    from a grammar, and the window that looks for its opt-out indexes this list,
    so the two must count line breaks alike or a marker lands one line off.

      * Python counts `\\r\\n`, `\\r` and `\\n`, as `ast` does
        (``_cts_py_ast.lines`` owns that rule).
      * Every other language here counts `\\n` alone, as tree-sitter and the
        ``_cts_comments`` readers do. PATH may be empty for those.

    `str.splitlines` is neither: it also breaks on `\\r`, `\\v`, `\\f` and
    U+2028, so a window built from it slides off the comment map on a file that
    holds one.
    """
    return python_lines(text) if is_python_source(path) else text.split("\n")


def is_yaml_source(path: str) -> bool:
    """True when PATH names YAML: a `.yaml` / `.yml` suffix.

    One definition, so every lint that must pick a comment reader classifies a
    path alike. Getting this wrong is silent in the dangerous direction: a
    workflow misread as plain text falls back to a delimiter scan, which reads a
    `#` inside a quoted scalar as a comment and honours an opt-out written
    there.
    """
    return bool(_YAML_SUFFIX.search(path.replace("\\", "/")))


def is_shell_source(path: str, first_line: str) -> bool:
    """True when PATH names shell: a `.sh` / `.bash` suffix, or an EXTENSIONLESS
    file whose FIRST_LINE is a bash/sh shebang (git hooks under `.hooks/`, `bin/`
    scripts).

    One definition, so a lint choosing between the bash grammar and a text scan
    classifies a path the same way `tracked_shell_files` does. Getting this wrong
    is silent in the dangerous direction: a shell file misread as non-shell falls
    back to a text scan and quietly loses the grammar's heredoc/string precision.
    """
    path = path.replace("\\", "/")
    if _SHELL_SUFFIX.search(path):
        return True
    if "." in path.rsplit("/", 1)[-1]:
        return False
    return bool(_SHELL_SHEBANG.match(first_line))


def is_python_source(path: str) -> bool:
    """True when PATH names Python: a `.py` / `.pyi` suffix. Extensionless
    Python is not recognised — a lint choosing a grammar by path gets the text
    fallback there rather than feeding shell to `tokenize`."""
    return bool(_PYTHON_SUFFIX.search(path.replace("\\", "/")))


def is_test_path(path: str) -> bool:
    """True when PATH names a test file: a tests/ or spec/ directory component, a
    test_* or conftest module, or a test.* / spec.* / *.test.* / *.spec.* suite."""
    return bool(_TEST_PATH.search(path.replace("\\", "/")))


def tracked_shell_files() -> list[str]:
    """Every tracked `*.sh` / `*.bash` path, plus every tracked extensionless file
    whose shebang names bash/sh (git hooks under `.hooks/`, `bin/` scripts).

    Used by the shell lints that must reason about the WHOLE tracked surface
    rather than only the files pre-commit passes them. An unreadable path is
    skipped: `git ls-files` reports the index, so a path can be missing (a
    rename/delete race) or be binary despite a shell-ish name.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], capture_output=True, text=True, check=True
    ).stdout.split("\0")
    out: list[str] = []
    for path in tracked:
        if not path:
            continue
        if _SHELL_SUFFIX.search(path):
            out.append(path)
            continue
        if "." in path.rsplit("/", 1)[-1]:
            continue
        text = read_text_or_none(path)
        if text is None:
            continue
        first = text.split("\n", 1)[0]
        if is_shell_source(path, first):
            out.append(path)
    if not out:
        # Same reason as the empty result in `workflow_files`: a tree with no
        # tracked shell file gives the caller a clean pass it cannot tell from
        # a real one.
        print(
            "note: no tracked shell file in this repository — "
            "this check scanned nothing.",
            file=sys.stderr,
        )
    return out
