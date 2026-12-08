"""Example tests for `_cts_files`, which finds the repository root and reads scanned files."""

import subprocess
from pathlib import Path

import pytest

from tests._helpers import load_hook

files = load_hook("_cts_files.py", "cts_files")


def test_git_toplevel_is_the_root_from_a_subdirectory(
    tmp_path: Path, monkeypatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert files.git_toplevel() == tmp_path.resolve()


def test_read_text_or_none(tmp_path: Path) -> None:
    text = tmp_path / "ok.sh"
    text.write_text("echo hi\n", encoding="utf-8")
    binary = tmp_path / "bin.sh"
    binary.write_bytes(b"\xff\xfe\x00")
    assert files.read_text_or_none(text) == "echo hi\n"
    assert files.read_text_or_none(str(text)) == "echo hi\n"
    assert files.read_text_or_none(binary) is None
    assert files.read_text_or_none(tmp_path / "missing.sh") is None


# ── workflow_files ───────────────────────────────────────────────────────
def _write(dirpath: Path, name: str, body: str) -> Path:
    dirpath.mkdir(parents=True, exist_ok=True)
    path = dirpath / name
    path.write_text(body, encoding="utf-8")
    return path


def test_workflow_files_collects_workflows_and_actions(tmp_path: Path) -> None:
    wf = tmp_path / "workflows"
    actions = tmp_path / "actions"
    _write(wf, "a.yaml", "on: push\n")
    _write(wf, "b.yml", "on: push\n")
    _write(actions / "setup", "action.yaml", "name: s\n")
    _write(actions / "other", "action.yml", "name: o\n")
    found = files.workflow_files(wf, actions)
    assert found == sorted(found)  # path-sorted
    assert sorted(p.name for p in found) == [
        "a.yaml",
        "action.yaml",
        "action.yml",
        "b.yml",
    ]


def test_workflow_files_skips_absent_actions_dir(tmp_path: Path) -> None:
    wf = tmp_path / "workflows"
    _write(wf, "a.yaml", "on: push\n")
    assert [p.name for p in files.workflow_files(wf, tmp_path / "nonexistent")] == [
        "a.yaml"
    ]


def test_workflow_files_says_so_when_it_discovers_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert files.workflow_files(tmp_path / "workflows", tmp_path / "actions") == []
    err = capsys.readouterr().err
    assert "this check scanned nothing" in err


def test_workflow_files_is_silent_when_it_discovers_something(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wf = tmp_path / "workflows"
    _write(wf, "a.yaml", "on: push\n")
    assert len(files.workflow_files(wf, tmp_path / "actions")) == 1
    assert capsys.readouterr().err == ""
