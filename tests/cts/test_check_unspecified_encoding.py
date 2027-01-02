"""Tests for ci_truth_serum/check_unspecified_encoding.py, which requires an explicit
`encoding=` on every text-mode filesystem call.

The lint prefers a false negative over a false positive, so an undecidable shape
must stay clean.
"""

import pytest

from tests._helpers import load_hook

mod = load_hook("check_unspecified_encoding.py", "check_unspecified_encoding")


@pytest.mark.parametrize(
    "text",
    [
        # the receiver is irrelevant; ruff's PLW1514 cannot see this slice
        "tmp_path.read_text()\n",
        "args.coverage.read_text()\n",
        "_MODULE_CONST.write_text(body)\n",
        'Path("x").read_text()\n',
        # builtin open defaults to text mode
        "open(p)\n",
        'open(p, "w")\n',
        'open(p, mode="a")\n',
        # SpooledTemporaryFile takes `max_size` first, so its mode is one slot later
        'tempfile.NamedTemporaryFile("w")\n',
        'tempfile.TemporaryFile(mode="w+")\n',
        'SpooledTemporaryFile(4096, "w")\n',
        # an explicit None is the platform default under another name
        "p.read_text(encoding=None)\n",
        'open(p, "w", encoding=None)\n',
        "p.write_text(body, None)\n",
        # a positional argument that is NOT the encoding slot
        'p.write_text("body")\n',
        'open(p, "w", 1)\n',
    ],
)
def test_fires_on_unencoded_text_call(text: str) -> None:
    assert mod.violations(text) == [1]


@pytest.mark.parametrize(
    "text",
    [
        'p.read_text(encoding="utf-8")\n',
        'p.write_text(body, encoding="utf-8")\n',
        'open(p, "w", encoding="utf-8")\n',
        'tempfile.NamedTemporaryFile("w", encoding="utf-8")\n',
        # positional encoding, at each call's own index
        'p.read_text("utf-8")\n',
        'p.write_text(body, "utf-8")\n',
        'open(p, "w", -1, "utf-8")\n',
        'tempfile.NamedTemporaryFile("w", -1, "utf-8")\n',
        'SpooledTemporaryFile(0, "w", -1, "utf-8")\n',
        'SpooledTemporaryFile(0, "w", encoding="utf-8")\n',
        'open(p, "rb")\n',
        "p.read_bytes()\n",
        # tempfile factories default to BINARY
        "tempfile.NamedTemporaryFile()\n",
        "tempfile.TemporaryFile(delete=False)\n",
        # a mode the AST cannot read is unknown, not text
        "open(p, mode)\n",
        'open(p, f"{m}b")\n',
        # a splat could be carrying the encoding
        "open(p, *rest)\n",
        "p.read_text(**kwargs)\n",
        # Path.open, tarfile.open, gzip.open and OpenerDirector.open share this name
        'path.open("w")\n',
        'tarfile.open(p, "w:gz")\n',
        "os.open(p, os.O_RDONLY)\n",
        "p.read_text()  # allow-unspecified-encoding: reads a file we wrote\n",
    ],
)
def test_clean_calls_do_not_fire(text: str) -> None:
    assert mod.violations(text) == []


def test_annotation_needs_a_reason() -> None:
    # A bare marker gives no reason, so it does not exempt.
    assert mod.violations("p.read_text()  # allow-unspecified-encoding:\n") == [1]


def test_annotation_on_the_closing_line_of_a_multi_line_call() -> None:
    ok = "p.write_text(\n    body,\n)  # allow-unspecified-encoding: ascii by construction\n"
    assert mod.violations(ok) == []
    stale = "# allow-unspecified-encoding: some other site\nq = 1\np.read_text()\n"
    assert mod.violations(stale) == [3]


def test_an_annotation_on_a_nested_call_does_not_exempt_the_enclosing_one() -> None:
    # The marker belongs to the inner call, so the outer `write_text` still fires.
    text = "p.write_text(\n    q.read_text(),  # allow-unspecified-encoding: q is ascii\n)\n"
    assert mod.violations(text) == [1]


def test_report_anchors_on_the_method_name_not_the_receiver() -> None:
    # A Call node starts at its RECEIVER, and that line can hold nothing to fix.
    text = "(\n    some_object\n    .config\n).read_text()\n"
    assert mod.violations(text) == [4]


def test_two_calls_on_one_line_report_that_line_twice() -> None:
    # Each call site on the line is its own fix.
    assert mod.violations("a.read_text(), b.read_text()\n") == [1, 1]


def test_unparseable_file_falls_back_to_a_best_effort_scan() -> None:
    # `_cts_py_ast.trees` scans an unparseable file line by line. This line is not
    # valid Python on its own, so the scan finds nothing.
    assert mod.violations("def (:\n") == []


def test_unparseable_file_still_finds_a_decidable_line() -> None:
    assert mod.violations("def (:\np.read_text()\n") == [2]


# ── main: argv/exit-code contract ─────────────────────────────────────────
def test_main_flags_an_offending_file_and_names_both_remedies(tmp_path, capsys) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text("p.read_text()\n", encoding="utf-8")
    assert mod.main([str(bad)]) == 1
    err = capsys.readouterr().err
    assert "bad.py:1:" in err
    assert 'encoding="utf-8"' in err
    assert "allow-unspecified-encoding" in err


def test_main_clean_file_exits_zero(tmp_path) -> None:
    ok = tmp_path / "ok.py"
    ok.write_text(
        'p.read_text(encoding="utf-8")\nopen(p, encoding="utf-8")\n', encoding="utf-8"
    )
    assert mod.main([str(ok)]) == 0


def test_main_skips_unreadable_path(tmp_path) -> None:
    missing = tmp_path / "does-not-exist.py"
    assert mod.main([str(missing)]) == 0


def test_empty_argv_exits_2_via_cli_contract() -> None:
    # run_file_cli(main) refuses an empty argv, because a pass over nothing proves nothing.
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, mod.__file__], capture_output=True, check=False
    )
    assert result.returncode == 2
