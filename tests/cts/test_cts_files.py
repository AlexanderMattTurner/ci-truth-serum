"""Example tests for `_cts_files`, which finds the repository root and reads scanned files."""

import subprocess
from pathlib import Path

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
