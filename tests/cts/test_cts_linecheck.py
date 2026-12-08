"""Example tests for `_cts_linecheck`, which runs a line-oriented check over the paths on argv."""

from pathlib import Path

import pytest

from tests._helpers import load_hook

lc = load_hook("_cts_linecheck.py", "cts_linecheck")


# ── run_line_checks ──────────────────────────────────────────────────────
def _even_lines(text: str) -> list[int]:
    """Toy detector: flag every line whose number is even (exercises the loop
    without coupling the loop test to any real lint's rules)."""
    return [n for n, _ in enumerate(text.splitlines(), 1) if n % 2 == 0]


def test_run_line_checks_prints_each_hit_and_returns_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    f = tmp_path / "f.txt"
    f.write_text("a\nb\nc\nd\n", encoding="utf-8")  # lines 2 and 4 flagged
    status = lc.run_line_checks([str(f)], _even_lines, "bad thing")
    assert status == 1
    err = capsys.readouterr().err
    assert f"{f}:2: bad thing" in err
    assert f"{f}:4: bad thing" in err
    assert f"{f}:1:" not in err


def test_run_line_checks_returns_zero_when_no_hits(tmp_path: Path) -> None:
    f = tmp_path / "f.txt"
    f.write_text("only one line\n", encoding="utf-8")  # no even line -> no hit
    assert lc.run_line_checks([str(f)], _even_lines, "msg") == 0


def test_run_line_checks_skips_unreadable_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A missing path raises OSError inside the loop and is skipped, not crashed on;
    # a real hit in another path still fires and sets the exit code.
    bad = tmp_path / "hit.txt"
    bad.write_text("x\ny\n", encoding="utf-8")  # line 2 flagged
    missing = tmp_path / "nope.txt"  # never created -> OSError -> skipped
    status = lc.run_line_checks([str(missing), str(bad)], _even_lines, "msg")
    assert status == 1
    assert f"{bad}:2: msg" in capsys.readouterr().err


def test_run_line_checks_skips_undecodable_bytes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Non-UTF-8 bytes raise UnicodeDecodeError, which the loop swallows (the file
    # contributes nothing); the scan must not crash.
    f = tmp_path / "binary.txt"
    f.write_bytes(b"\xff\xfe\x00\x01")
    assert lc.run_line_checks([str(f)], _even_lines, "msg") == 0
    assert capsys.readouterr().err == ""


# ── run_file_cli ─────────────────────────────────────────────────────────
def test_run_file_cli_refuses_an_empty_file_list(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc.sys, "argv", ["/x/ci_truth_serum/check_thing.py"])
    called = []
    assert lc.run_file_cli(lambda argv: called.append(argv) or 0) == 2
    assert called == []  # the check never ran, so it cannot have reported a pass
    err = capsys.readouterr().err
    assert "check_thing: no files to scan" in err
    assert "git ls-files -z | xargs -0 python -m ci_truth_serum.check_thing" in err


def test_run_file_cli_passes_the_files_through_and_returns_the_check_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lc.sys, "argv", ["check_thing.py", "a.sh", "b.sh"])
    seen: list[list[str]] = []
    assert lc.run_file_cli(lambda argv: seen.append(argv) or 1) == 1
    assert seen == [["a.sh", "b.sh"]]


# ── comment_body ─────────────────────────────────────────────────────────
# `comment_body` is the no-grammar fallback behind `_cts_comments.text_comments`;
# its cases lived duplicated in the check_graceful_handwave and
# check_historical_comments suites, which consume the helper rather than own it.


@pytest.mark.parametrize(
    "line,expected",
    [
        ("# a full comment", "# a full comment"),
        ("   // indented line comment", "// indented line comment"),
        ("/* block opener", "/* block opener"),
        ("* a block continuation", "* a block continuation"),
        ("code()  # trailing", "# trailing"),
        ("code();  // trailing js", "// trailing js"),
        # `#`/`//` glued into code is not a comment delimiter.
        ("len=${#arr}", None),
        ("u = http://x", None),
        ("plain code line", None),
        ("", None),
    ],
)
def test_comment_body_extraction(line: str, expected: str | None) -> None:
    assert lc.comment_body(line) == expected


# ── run_message_checks: one pass, and each hit carries its own message ───────
def test_run_message_checks_prints_each_hit_with_its_own_message(
    tmp_path, capsys
) -> None:
    path = tmp_path / "s.sh"
    path.write_text("one\ntwo\n", encoding="utf-8")
    status = lc.run_message_checks(
        [str(path)], lambda _text, _path: [(1, "first kind"), (2, "second kind")]
    )
    err = capsys.readouterr().err
    assert status == 1
    assert f"{path}:1: first kind" in err
    assert f"{path}:2: second kind" in err


def test_run_message_checks_reports_an_unparseable_file_once(tmp_path, capsys) -> None:
    """One pass, so one refusal. A pass per message printed the same refusal
    once per message. The refusal also refuses to call the file clean."""
    path = tmp_path / "broken.sh"
    path.write_text("if then\n", encoding="utf-8")
    assert lc.unparseable_shell_reason(str(path), path.read_text(encoding="utf-8"))
    status = lc.run_message_checks([str(path)], lambda _text, _path: [])
    err = capsys.readouterr().err
    assert status == 1
    assert err.count(str(path)) == 1


def test_run_message_checks_clean_file_returns_0(tmp_path) -> None:
    path = tmp_path / "s.sh"
    path.write_text("true\n", encoding="utf-8")
    assert lc.run_message_checks([str(path)], lambda _text, _path: []) == 0
