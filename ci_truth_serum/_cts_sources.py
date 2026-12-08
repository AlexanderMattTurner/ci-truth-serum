"""File kinds, tracked shell files and source lines."""

import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_files import read_text_or_none  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_py_ast import lines as python_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position


def is_workflow_path(path: str) -> bool:
    """True when PATH names a workflow or a composite action under `.github/`.

    PROBLEM CLASS — which YAML files hold executed `run:` scripts.
    """
    return bool(_WORKFLOW_PATH.search(path.replace("\\", "/")))


_WORKFLOW_PATH = re.compile(r"(?:^|/)\.github/(?:workflows|actions)/.*\.ya?ml$")


# Each alternative matches its shortest member (`test.py`, `conftest.py`): a missed
# test path passes a scoped lint vacuously. The boundary keeps `latest.py` out.
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|specs?)/"
    r"|(?:^|/)test_[^/]*$"
    r"|(?:^|[/._-])(?:conftest|test|spec)s?\.[^./]+$"
)
_SHELL_SUFFIX = re.compile(r"\.(?:sh|bash)$")
_SHELL_SHEBANG = re.compile(r"^#!.*\b(?:bash|sh)\b")
_PYTHON_SUFFIX = re.compile(r"\.pyi?$")
_YAML_SUFFIX = re.compile(r"\.ya?ml$")


_PROSE_SUFFIX = re.compile(r"\.(?:md|markdown|mdx|rst)$", re.IGNORECASE)


def is_prose_path(path: str) -> bool:
    """True when PATH names a Markdown or reStructuredText document.

    PROBLEM CLASS — which files are prose?
    """
    return bool(_PROSE_SUFFIX.search(path))


def source_lines(text: str, path: str = "") -> list[str]:
    """TEXT's lines, split as PATH's grammar splits them (not `str.splitlines`).

    PROBLEM CLASS — two line numberings put an opt-out off its line.
    """
    return python_lines(text) if is_python_source(path) else text.split("\n")


def is_yaml_source(path: str) -> bool:
    """True when PATH has a `.yaml` or `.yml` suffix."""
    return bool(_YAML_SUFFIX.search(path.replace("\\", "/")))


def is_shell_source(path: str, first_line: str) -> bool:
    """True for a `.sh` or `.bash` PATH, or an extensionless one with a bash/sh
    shebang as FIRST_LINE."""
    path = path.replace("\\", "/")
    if _SHELL_SUFFIX.search(path):
        return True
    if "." in path.rsplit("/", 1)[-1]:
        return False
    return bool(_SHELL_SHEBANG.match(first_line))


def is_python_source(path: str) -> bool:
    """True when PATH has a `.py` or `.pyi` suffix."""
    return bool(_PYTHON_SUFFIX.search(path.replace("\\", "/")))


def is_test_path(path: str) -> bool:
    """True when PATH names a test file, by directory or by file name."""
    return bool(_TEST_PATH.search(path.replace("\\", "/")))


def tracked_shell_files() -> list[str]:
    """Every tracked shell file. An unreadable path (missing or binary) is skipped."""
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
        # So an empty scan differs from a clean one.
        print(
            "note: no tracked shell file in this repository — "
            "this check scanned nothing.",
            file=sys.stderr,
        )
    return out
