"""Tests for .github/scripts/comment-block-length.py, the prose-cap growth ratchet.

Each end-to-end case builds a throwaway git repository, commits a base, edits a
file, and runs the check with `CTS_DIFF_BASE` set to that base. The reader cases
parse one file each and assert which lines each comment block owns.
"""

import importlib.util
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests._helpers import REPO_ROOT

_SCRIPTS = REPO_ROOT / ".github" / "scripts"
_CHECK = _SCRIPTS / "comment-block-length.py"
sys.path.insert(0, str(_SCRIPTS))

import _comment_scan  # noqa: E402

_spec = importlib.util.spec_from_file_location("comment_block_length", _CHECK)
cbl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cbl)

LENGTH_EXIT_STATUS = cbl.LENGTH_EXIT_STATUS


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repository whose installed package is `pkg/`, with one base commit."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.setuptools]\npackages = ["pkg"]\n', encoding="utf-8"
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    _commit(tmp_path)
    return tmp_path


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "CTS_DIFF_BASE": _git(repo, "rev-parse", "HEAD")}
    return subprocess.run(
        [sys.executable, str(_CHECK), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _comment_lines(count: int) -> str:
    return "".join(f"# note line {n}\n" for n in range(count))


def _code_file(comment: str) -> str:
    return f"x = 1\n\n{comment}y = 2\n"


@pytest.mark.parametrize(("count", "status"), [(5, 0), (6, LENGTH_EXIT_STATUS)])
def test_a_new_block_past_the_note_cap_is_refused(
    repo: Path, count: int, status: int
) -> None:
    _write(repo, "tool.py", _code_file(_comment_lines(count)))
    result = _run(repo, "tool.py")
    assert result.returncode == status, result.stderr
    if status:
        assert "tool.py:3: 6 lines of prose in one block exceeds the 5-line cap" in (
            result.stderr
        )


def test_an_old_over_cap_block_passes_until_it_grows(repo: Path) -> None:
    _write(repo, "tool.py", _code_file(_comment_lines(8)))
    _commit(repo)
    _write(repo, "tool.py", _code_file(_comment_lines(8)) + "z = 3\n")
    assert _run(repo, "tool.py").returncode == 0
    _write(repo, "tool.py", _code_file(_comment_lines(9)))
    result = _run(repo, "tool.py")
    assert result.returncode == LENGTH_EXIT_STATUS
    assert "4 line(s) of prose past a comment block's cap, up from 3" in result.stderr


def test_a_shrinking_block_passes(repo: Path) -> None:
    _write(repo, "tool.py", _code_file(_comment_lines(9)))
    _commit(repo)
    _write(repo, "tool.py", _code_file(_comment_lines(7)))
    assert _run(repo, "tool.py").returncode == 0


def test_a_blank_line_does_not_split_a_block(repo: Path) -> None:
    _write(repo, "tool.py", _code_file(_comment_lines(3) + "\n" + _comment_lines(3)))
    assert _run(repo, "tool.py").returncode == LENGTH_EXIT_STATUS


def test_a_hatch_line_and_an_inventory_entry_cost_nothing(repo: Path) -> None:
    comment = (
        _comment_lines(4)
        + "# allow-something: a reason\n"
        + "# noqa: E501\n"
        + "# pkg/a.py: one reason\n"
        + "# pkg/b.py: another reason\n"
        + "#   that continues here\n"
    )
    _write(repo, "tool.py", _code_file(comment))
    assert _run(repo, "tool.py").returncode == 0


def test_a_long_line_pays_what_it_pays_wrapped(repo: Path) -> None:
    long_line = "# " + "word " * 50 + "\n"
    _write(repo, "tool.py", _code_file(_comment_lines(3) + long_line))
    assert _run(repo, "tool.py").returncode == LENGTH_EXIT_STATUS


def _function_with_docstring(lines: int) -> str:
    body = "".join(f"    line {n}.\n" for n in range(lines - 2))
    return (
        f'"""Module."""\n\n\ndef f():\n    """Head.\n{body}    End."""\n    return 1\n'
    )


@pytest.mark.parametrize(("lines", "status"), [(5, 0), (6, LENGTH_EXIT_STATUS)])
def test_a_function_docstring_answers_to_the_docstring_cap(
    repo: Path, lines: int, status: int
) -> None:
    _write(repo, "tool.py", _function_with_docstring(lines))
    assert _run(repo, "tool.py").returncode == status


@pytest.mark.parametrize(("lines", "status"), [(20, 0), (21, LENGTH_EXIT_STATUS)])
def test_a_module_docstring_answers_to_the_header_cap(
    repo: Path, lines: int, status: int
) -> None:
    body = "".join(f"Line {n}.\n" for n in range(lines - 2))
    code = "".join(f"x{n} = {n}\n" for n in range(60))
    _write(repo, "tool.py", f'"""Head.\n{body}End."""\n\n{code}')
    assert _run(repo, "tool.py").returncode == status


def _long_sentence_file() -> str:
    sentence = " ".join(["word"] * 30) + "."
    code = "".join(f"x{n} = {n}\n" for n in range(60))
    return f"# {sentence}\n{code}"


def test_a_long_sentence_refuses_in_a_shipped_file(repo: Path) -> None:
    _write(repo, "pkg/mod.py", _long_sentence_file())
    result = _run(repo, "pkg/mod.py")
    assert result.returncode == LENGTH_EXIT_STATUS
    assert "a 30-word sentence passes the 25-word cap" in result.stderr


def test_a_long_sentence_only_warns_in_an_unshipped_file(repo: Path) -> None:
    _write(repo, "tool.py", _long_sentence_file())
    result = _run(repo, "tool.py")
    assert result.returncode == 0
    assert "warning: comment-sentence-length, in a file no install contains" in (
        result.stderr
    )


def test_comment_words_past_the_budget_refuse_in_a_shipped_file(repo: Path) -> None:
    # Six blocks of five lines, each line five words, beside seven code lines:
    # 150 words against a budget of max(100, 2.5 * 7) = 100.
    block = "".join(f"# five words in note {n}\n" for n in range(5))
    text = "".join(f"{block}x{n} = {n}\n" for n in range(6)) + "y = 1\n"
    _write(repo, "pkg/mod.py", text)
    result = _run(repo, "pkg/mod.py")
    assert result.returncode == LENGTH_EXIT_STATUS
    assert "150 comment words against 7 code lines pass its 100-word budget" in (
        result.stderr
    )


def test_a_json_prose_field_past_its_word_cap_is_refused(repo: Path) -> None:
    prose = " ".join(["word"] * 61) + "."
    _write(repo, "data.json", f'{{"comment": "{prose}", "value": 1}}\n')
    result = _run(repo, "data.json")
    assert result.returncode == LENGTH_EXIT_STATUS
    assert "`comment` holds 61 words, past the 60-word cap" in result.stderr


def test_staged_mode_judges_the_index_not_the_worktree(repo: Path) -> None:
    _write(repo, "tool.py", _code_file(_comment_lines(6)))
    (repo / "tool.py").write_text(_code_file(_comment_lines(2)), encoding="utf-8")
    result = _run(repo, "--from-diff", "--staged", str(repo / "tool.py"))
    assert result.returncode == LENGTH_EXIT_STATUS


def test_from_diff_drops_a_path_it_does_not_judge(repo: Path) -> None:
    _write(repo, "notes.txt", _comment_lines(9))
    assert _run(repo, "--from-diff", "notes.txt").returncode == 0


def test_a_hand_typed_path_it_does_not_judge_is_refused(repo: Path) -> None:
    _write(repo, "notes.txt", _comment_lines(9))
    result = _run(repo, "notes.txt")
    assert result.returncode == 1
    assert "this check does not judge notes.txt" in result.stderr


@pytest.mark.parametrize("args", [["--bogus"], ["--from-diff"], ["--staged"]], ids=str)
def test_a_usage_error_is_refused(repo: Path, args: list[str]) -> None:
    result = _run(repo, *args)
    assert result.returncode == 1
    assert "usage" in result.stderr


def _blocks(rel: str, text: str) -> list[tuple[str, tuple[int, ...]]]:
    source = _comment_scan.parse(Path(rel), textwrap.dedent(text))
    return [(block.kind, block.owned) for block in source.blocks]


@pytest.mark.parametrize(
    ("rel", "text", "expected"),
    [
        (
            "a.py",
            '''\
            x = 1  # trailing
            # owned
            s = "# not a comment"
            def f():
                """Doc."""
            ''',
            [("comment", (2,)), ("docstring", (5,))],
        ),
        (
            "a.sh",
            """\
            #!/bin/bash
            # owned
            echo "# not a comment" # trailing
            cat <<'EOF'
            # heredoc body
            EOF
            """,
            [("comment", (2,))],
        ),
        (
            "a.mjs",
            """\
            /**
             * Doc.
             */
            const s = "// not a comment"; // trailing
            // owned
            """,
            [("docstring", (1, 2, 3)), ("comment", (5,))],
        ),
        (
            "a.yaml",
            """\
            # owned
            name: "# not a comment"  # trailing
            run: |
              # a shell comment inside a scalar
            """,
            [("comment", (1,))],
        ),
    ],
    ids=["python", "shell", "javascript", "yaml"],
)
def test_the_reader_owns_whole_comment_lines_only(
    rel: str, text: str, expected: list[tuple[str, tuple[int, ...]]]
) -> None:
    assert _blocks(rel, text) == expected


def test_a_shebang_picks_the_reader_and_is_not_prose() -> None:
    assert _blocks("tool", "#!/usr/bin/env python3\n# owned\nx = 1\n") == [
        ("comment", (2,))
    ]


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        ("a.sh", "if then fi (\n"),
        ("a.mjs", "const = ;\n"),
        ("a.yaml", "a: 'unterminated\n"),
    ],
)
def test_a_parse_error_raises(rel: str, text: str) -> None:
    with pytest.raises(_comment_scan.GrammarParseError):
        _comment_scan.parse(Path(rel), text)


@pytest.mark.parametrize(
    "rel", ["tests/x.py", "test_x.py", "x_test.py", "conftest.py", "a.test.mjs"]
)
def test_a_test_file_is_out_of_scope(rel: str) -> None:
    assert not _comment_scan.in_scope(rel, exists=lambda _path: True)


@pytest.mark.parametrize(
    ("line", "freed"),
    [
        ("# allow-history: a reason", True),
        ("# allow-history", False),
        ("# static-concurrency-ok", True),
        ("# sudo-ok because the command runs", False),
        ("# noqa: E501", True),
        ("# shellcheck disable=SC2086", True),
        ("# fmt: off", True),
        ("# coverage of this branch is 80%", False),
        ("# best-effort: retry later", False),
        ("# required-check: true", True),
    ],
)
def test_marker_frees_only_a_line_that_a_tool_reads(line: str, freed: bool) -> None:
    assert cbl._marker(line) is freed
