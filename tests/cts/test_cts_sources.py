"""Example tests for `_cts_sources`, which tells which language a path holds."""

import subprocess
from pathlib import Path

import pytest

from tests._helpers import HOOKS_DIR, load_hook

sources = load_hook("_cts_sources.py", "cts_sources")


@pytest.mark.parametrize(
    "path, is_yaml",
    [
        (".github/workflows/ci.yaml", True),
        ("action.yml", True),
        ("a.py", False),
        ("a.sh", False),
        ("notes.yaml.md", False),
    ],
)
def test_is_yaml_source(path: str, is_yaml: bool) -> None:
    assert sources.is_yaml_source(path) is is_yaml


# ── is_test_path ─────────────────────────────────────────────────────────
# check_drift_guards and check_toolchain_skips use it as a scope filter. A member it
# misses gives a green vacuous pass, so each member has a case here.


@pytest.mark.parametrize(
    "path,is_test",
    [
        # The shortest members of each class.
        ("test.py", True),
        ("x/test.py", True),
        ("conftest.py", True),
        ("spec.rb", True),
        ("x/spec.js", True),
        ("test/x.py", True),
        ("specs/thing.sh", True),
        ("tests/x.py", True),
        ("x_test.py", True),
        ("x.test.js", True),
        ("tests/cts/test_x.sh", True),
        ("src/__tests__/bar.mjs", True),
        ("scripts/widget.spec.ts", True),
        # A word that only ENDS in the stem is not a test file.
        ("latest.py", False),
        ("src/protest.mjs", False),
        ("greatest.sh", False),
        ("spectrum.ts", False),
        ("testing.py", False),
        ("scripts/release.sh", False),
        # Windows separators normalize before matching.
        ("x\\tests\\y.py", True),
    ],
)
def test_is_test_path_covers_the_shortest_member_of_every_class(
    path: str, is_test: bool
) -> None:
    assert sources.is_test_path(path) is is_test


def test_exactly_one_definition_of_the_predicate_exists() -> None:
    """The consumers must IMPORT the predicate, not define their own.

    The test counts occurrences, because a git merge can leave two definitions in
    ONE module, and the second then wins silently at import time."""
    definitions = {
        path.name: path.read_text(encoding="utf-8").count("def is_test_path(")
        for path in sorted(HOOKS_DIR.glob("*.py"))
    }
    assert {k: v for k, v in definitions.items() if v} == {"_cts_sources.py": 1}, (
        f"is_test_path must be defined exactly once, in _cts_sources: {definitions}"
    )


@pytest.mark.parametrize(
    "path,is_python",
    [
        ("a.py", True),
        ("pkg/mod.py", True),
        ("stubs/mod.pyi", True),
        ("x\\y.py", True),
        ("a.pyx", False),
        ("a.py.bak", False),
        ("a.sh", False),
        ("a.mjs", False),
        # No suffix to read, so the text fallback owns it.
        ("hooks/pre-commit", False),
    ],
)
def test_is_python_source(path: str, is_python: bool) -> None:
    assert sources.is_python_source(path) is is_python


# ── tracked_shell_files ──────────────────────────────────────────────────
def _git_repo(tmp_path: Path, *files: str) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name in files:
        (tmp_path / name).write_text("#!/usr/bin/env bash\ntrue\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


def test_tracked_shell_files_says_so_when_the_tree_has_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(_git_repo(tmp_path, "notes.md"))
    assert sources.tracked_shell_files() == []
    assert "this check scanned nothing" in capsys.readouterr().err


def test_tracked_shell_files_is_silent_when_the_tree_has_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(_git_repo(tmp_path, "run.sh"))
    assert sources.tracked_shell_files() == ["run.sh"]
    assert capsys.readouterr().err == ""
