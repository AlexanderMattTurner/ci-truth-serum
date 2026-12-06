"""Tests for ci_truth_serum/check_pin_comment_truth.py — the lint that keeps `# vX.Y`
comments on SHA-pinned `uses:` lines present, wellformed, and consistent for a
given `owner/repo@sha` across the whole repo.

Drives ``pin_records()`` for line parsing, ``check_files()`` for the cross-file
rules, ``fix_files()`` for the `--fix` rewrite, and ``main()`` for discovery and
the exit-code contract.
"""

import runpy
import sys

import pytest

from tests._helpers import (
    CHECKOUT_LS_REMOTE,
    CHECKOUT_URL,
    CHECKOUT_V603,
    CHECKOUT_V603_TAG_OBJECT,
    CHECKOUT_V700,
    CHECKOUT_V701,
    HOOKS_DIR,
    FakeLsRemote,
    load_hook,
)

mod = load_hook("check_pin_comment_truth.py", "check_pin_comment_truth")
config = load_hook("_cts_config.py", "pin_comment_truth_cts_config")

SHA = "9c091bb21b7c1c1d1991bb908d89e4e9dddfe3e0"
SHA2 = "aabbccddeeff00112233445566778899aabbccdd"


def _msgs(*texts: str) -> list[str]:
    return [
        m
        for _p, _l, m in mod.check_files(
            [(f"f{i}.yaml", t) for i, t in enumerate(texts)]
        )
    ]


# ── pin_records ──────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "line, version, opted",
    [
        (f"      - uses: actions/checkout@{SHA} # v6", "v6", False),
        (f"      - uses: actions/checkout@{SHA} # v6.0.2", "v6.0.2", False),
        (
            f"      - uses: actions/checkout@{SHA} # v6.0.2 # zizmor: ignore[x]",
            "v6.0.2",
            False,
        ),
        (f"      - uses: actions/checkout@{SHA}", None, False),
        (f"      - uses: actions/checkout@{SHA} # latest", None, False),
        (f"      - uses: actions/checkout@{SHA} # version 6", None, False),
        (f"      - uses: actions/checkout@{SHA} # pin-comment-ok", None, True),
        (f"      - uses: actions/checkout@{SHA} # v6 pin-comment-ok", "v6", True),
    ],
)
def test_pin_records_parsing(line: str, version: str | None, opted: bool) -> None:
    assert mod.pin_records(line + "\n") == [
        (1, f"actions/checkout@{SHA}", version, opted)
    ]


def test_a_hash_glued_to_the_sha_is_no_comment() -> None:
    """`@<sha>#v4` has no space before the `#`, so YAML reads the whole token as
    the `uses:` VALUE. Nothing there is a comment, so it claims no version and
    opts nothing out — the pin is still reported as undocumented."""
    sha = "a" * 40
    glued = mod.pin_records(f"      - uses: actions/checkout@{sha}#v4\n")
    assert glued == [(1, f"actions/checkout@{sha}", None, False)]
    opt = mod.pin_records(f"      - uses: actions/checkout@{sha}#pin-comment-ok\n")
    assert opt == [(1, f"actions/checkout@{sha}", None, False)]


def test_pin_records_subpath_action_keeps_full_ref() -> None:
    assert mod.pin_records(f"        uses: actions/cache/restore@{SHA} # v4\n") == [
        (1, f"actions/cache/restore@{SHA}", "v4", False)
    ]


@pytest.mark.parametrize(
    "line",
    [
        "      - uses: actions/checkout@v6",  # tag pin — zizmor's job, not ours
        f"      # uses: actions/checkout@{SHA}",  # commented out
        f"      - uses: actions/checkout@{SHA[:12]}",  # short SHA is not a 40-hex pin
        "      - run: echo uses actions/checkout",  # not a uses: key
    ],
)
def test_non_sha_or_commented_lines_yield_no_record(line: str) -> None:
    assert mod.pin_records(line + "\n") == []


# ── check_files rules ────────────────────────────────────────────────────
def test_missing_comment_is_flagged() -> None:
    msgs = _msgs(f"steps:\n  - uses: actions/checkout@{SHA}\n")
    assert len(msgs) == 1 and "no wellformed version comment" in msgs[0]


def test_malformed_comment_is_flagged_as_missing() -> None:
    msgs = _msgs(f"  - uses: actions/checkout@{SHA} # latest and greatest\n")
    assert len(msgs) == 1 and "no wellformed version comment" in msgs[0]


def test_conflicting_comments_flagged_at_every_occurrence() -> None:
    found = mod.check_files(
        [
            ("a.yaml", f"  - uses: actions/checkout@{SHA} # v6\n"),
            ("b.yaml", f"  - uses: actions/checkout@{SHA} # v7.0.0\n"),
        ]
    )
    assert len(found) == 2
    assert all("conflicting version comments" in m for _p, _l, m in found)
    assert all("'v6'" in m and "'v7.0.0'" in m for _p, _l, m in found)


def test_conflict_detected_within_one_file_too() -> None:
    text = (
        f"  - uses: actions/checkout@{SHA} # v6\n"
        f"  - uses: actions/checkout@{SHA} # v6.0.2\n"
    )
    assert len(_msgs(text)) == 2


# Legitimate corpus: consistent comments, distinct SHAs, trailing text, opt-outs.
def test_clean_corpus_yields_zero_findings() -> None:
    assert (
        _msgs(
            f"  - uses: actions/checkout@{SHA} # v6.0.2\n"
            f"  - uses: actions/checkout@{SHA} # v6.0.2 # zizmor: ignore[artipacked]\n"
            f"  - uses: astral-sh/setup-uv@{SHA2} # v8.3.2\n"
            "  - uses: actions/setup-node@v4\n",
            f"  - uses: actions/checkout@{SHA} # v6.0.2\n",
        )
        == []
    )


def test_same_owner_repo_different_shas_may_differ() -> None:
    assert (
        _msgs(
            f"  - uses: actions/setup-node@{SHA} # v6.4.0\n"
            f"  - uses: actions/setup-node@{SHA2} # v4\n"
        )
        == []
    )


def test_opted_out_line_is_neither_flagged_nor_a_conflict_source() -> None:
    assert (
        _msgs(
            f"  - uses: actions/checkout@{SHA} # v6\n"
            f"  - uses: actions/checkout@{SHA} # v9 pin-comment-ok\n"
            f"  - uses: x/y@{SHA2} # pin-comment-ok\n"
        )
        == []
    )


# ── main ─────────────────────────────────────────────────────────────────
def _wire(tmp_path, monkeypatch, text: str):
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "WORKFLOWS_DIR", wf)
    monkeypatch.setattr(mod, "ACTIONS_DIR", tmp_path / ".github" / "actions")


def test_main_flags_and_locates(tmp_path, monkeypatch, capsys) -> None:
    _wire(tmp_path, monkeypatch, f"steps:\n  - uses: actions/checkout@{SHA}\n")
    with pytest.raises(SystemExit) as stop:
        mod.main([])
    assert stop.value.code == 1
    assert "::error file=.github/workflows/ci.yaml,line=2::" in capsys.readouterr().out


def test_main_clean_repo_passes(tmp_path, monkeypatch) -> None:
    _wire(tmp_path, monkeypatch, f"steps:\n  - uses: actions/checkout@{SHA} # v6\n")
    assert mod.main([]) is None


def test_main_ignores_the_file_arguments_it_is_given(tmp_path, monkeypatch) -> None:
    """pre-commit or a tier aggregate may pass file names; the check reads every
    workflow anyway, so a name must not be refused as an unknown argument."""
    _wire(tmp_path, monkeypatch, f"steps:\n  - uses: actions/checkout@{SHA} # v6\n")
    assert mod.main(["somewhere.yaml"]) is None


# ── --fix ────────────────────────────────────────────────────────────────
_FAKE_TAGS = {
    CHECKOUT_URL: CHECKOUT_LS_REMOTE,
    "https://github.com/actions/cache": "",
}


def _fix(*texts: str) -> tuple[list[str], list[str], list[str]]:
    texts_in = [(f"f{i}.yaml", t) for i, t in enumerate(texts)]
    result = mod.fix_files(texts_in, FakeLsRemote(_FAKE_TAGS))
    assert [p for p, _t in result.texts] == [p for p, _t in texts_in]
    return [t for _p, t in result.texts], result.rewrites, result.unfixed


@pytest.mark.parametrize(
    "before, after",
    [
        # A user hand-fixed this one: `# v6` on the commit that is v7.0.1.
        (
            f"  - uses: actions/checkout@{CHECKOUT_V701} # v6\n",
            f"  - uses: actions/checkout@{CHECKOUT_V701} # v7.0.1\n",
        ),
        (
            f"  - uses: actions/checkout@{CHECKOUT_V701} # v6 # zizmor: ignore[artipacked]\n",
            f"  - uses: actions/checkout@{CHECKOUT_V701} # v7.0.1 # zizmor: ignore[artipacked]\n",
        ),
        (
            f"  - uses: actions/checkout@{CHECKOUT_V701}\n",
            f"  - uses: actions/checkout@{CHECKOUT_V701} # v7.0.1\n",
        ),
        (
            f"  - uses: actions/checkout@{CHECKOUT_V701} # latest\n",
            f"  - uses: actions/checkout@{CHECKOUT_V701} # v7.0.1 # latest\n",
        ),
        # The commit of an annotated tag comes from its `^{}` line.
        (
            f"  - uses: actions/checkout@{CHECKOUT_V603} # v6.0.0\n",
            f"  - uses: actions/checkout@{CHECKOUT_V603} # v6.0.3\n",
        ),
        # Line ends and the lines around the pin keep every byte.
        (
            f"steps:\r\n  - uses: actions/checkout@{CHECKOUT_V700} # v6\r\n# end\r\n",
            f"steps:\r\n  - uses: actions/checkout@{CHECKOUT_V700} # v7.0.0\r\n# end\r\n",
        ),
    ],
)
def test_fix_rewrites_a_missing_or_false_comment(before: str, after: str) -> None:
    fixed, rewrites, unfixed = _fix(before)
    assert fixed == [after]
    assert len(rewrites) == 1 and unfixed == []
    assert mod.check_files([("f0.yaml", after)]) == []


@pytest.mark.parametrize(
    "text",
    [
        # `v7` is a tag at this commit, so the comment is true.
        f"  - uses: actions/checkout@{CHECKOUT_V701} # v7\n",
        f"  - uses: actions/checkout@{CHECKOUT_V701} # v7.0.1\n",
        f"  - uses: actions/checkout@{CHECKOUT_V701} # v6 pin-comment-ok\n",
        "  - uses: actions/checkout@v6\n",
    ],
)
def test_fix_leaves_a_true_or_opted_out_comment(text: str) -> None:
    assert _fix(text) == ([text], [], [])


def test_fix_settles_a_conflict_on_the_most_specific_tag() -> None:
    """`v7` and `v7.0.1` are both tags of this commit, but two comments for one
    SHA are a conflict. The fix writes the most specific one on both lines."""
    fixed, rewrites, unfixed = _fix(
        f"  - uses: actions/checkout@{CHECKOUT_V701} # v7\n",
        f"  - uses: actions/checkout@{CHECKOUT_V701} # v7.0.1\n",
    )
    assert fixed == [f"  - uses: actions/checkout@{CHECKOUT_V701} # v7.0.1\n"] * 2
    assert rewrites == ["f0.yaml:1: rewrote `# v7` -> `# v7.0.1`"]
    assert unfixed == []


@pytest.mark.parametrize(
    "pin",
    [
        # The tag OBJECT of v6.0.3 is not a commit any tag points at.
        f"actions/checkout@{CHECKOUT_V603_TAG_OBJECT}",
        f"actions/cache/restore@{SHA}",
    ],
)
def test_fix_never_invents_a_tag(pin: str) -> None:
    text = f"  - uses: {pin} # v6\n"
    fixed, rewrites, unfixed = _fix(text)
    assert fixed == [text] and rewrites == []
    assert unfixed == [
        f"f0.yaml:1: cannot fix `{pin}`: no release tag points at this SHA "
        "(tags there: none). Pin a tagged release."
    ]


@pytest.mark.parametrize(
    "text",
    [
        # PyYAML cannot read this file, so the check sees no comment in it.
        f"\tbroken: [\n  - uses: actions/checkout@{CHECKOUT_V701} # v6\n",
        # The line is text inside a `run: |` string, where a `#` is no comment.
        f"run: |\n  - uses: actions/checkout@{CHECKOUT_V701}\n",
    ],
)
def test_fix_leaves_a_line_where_the_check_reads_no_comment(text: str) -> None:
    """A rewrite the check cannot read back would add one more comment on
    every run, so the fix keeps the line and reports it."""
    fixed, rewrites, unfixed = _fix(text)
    assert fixed == [text] and rewrites == []
    assert unfixed == [
        "f0.yaml:2: cannot fix: the check reads no comment on this line (a "
        "multi-line string, or a file that does not parse as YAML)."
    ]


def test_fix_keeps_the_rewrites_it_can_read_back() -> None:
    """One blind line in a file does not stop the rewrite of the others."""
    text = (
        f"- uses: actions/checkout@{CHECKOUT_V701} # v6\n"
        f"- run: |\n    - uses: actions/checkout@{CHECKOUT_V701}\n"
    )
    fixed, rewrites, unfixed = _fix(text)
    assert fixed == [text.replace("# v6", "# v7.0.1", 1)]
    assert rewrites == ["f0.yaml:1: rewrote `# v6` -> `# v7.0.1`"]
    assert [m.partition(": ")[0] for m in unfixed] == ["f0.yaml:3"]


def test_main_fix_rewrites_in_place_and_fails_once(
    tmp_path, monkeypatch, capsys
) -> None:
    before = f"steps:\n  - uses: actions/checkout@{CHECKOUT_V701} # v6\n"
    _wire(tmp_path, monkeypatch, before)
    # The workflow is a symlink: the fix writes the file it names, with its mode.
    workflow = tmp_path / ".github" / "workflows" / "ci.yaml"
    real = tmp_path / "shared.yaml"
    workflow.rename(real)
    real.chmod(0o640)
    workflow.symlink_to(real)
    fake = FakeLsRemote(_FAKE_TAGS)
    with pytest.raises(SystemExit) as stop:
        mod.main(["--fix"], ls_remote=fake)
    assert stop.value.code == 1
    assert real.read_text(encoding="utf-8") == before.replace("# v6", "# v7.0.1")
    assert workflow.is_symlink() and real.stat().st_mode & 0o777 == 0o640
    out = capsys.readouterr().out
    assert ".github/workflows/ci.yaml:2: rewrote `# v6` -> `# v7.0.1`" in out
    assert "::error" not in out
    # The second run finds nothing to change, so the commit can go ahead.
    assert mod.main(["--fix"], ls_remote=fake) is None


def test_main_fix_fails_on_a_pin_it_cannot_fix(tmp_path, monkeypatch, capsys) -> None:
    before = f"steps:\n  - uses: actions/cache/restore@{SHA}\n"
    _wire(tmp_path, monkeypatch, before)
    with pytest.raises(SystemExit) as stop:
        mod.main(["--fix"], ls_remote=FakeLsRemote(_FAKE_TAGS))
    assert stop.value.code == 1
    workflow = tmp_path / ".github" / "workflows" / "ci.yaml"
    assert workflow.read_text(encoding="utf-8") == before
    out = capsys.readouterr().out
    assert (
        "cannot fix" in out and "::error file=.github/workflows/ci.yaml,line=2::" in out
    )


def test_fix_reaches_the_check_through_the_config_file(
    tmp_path, monkeypatch, capsys
) -> None:
    """A tier aggregate hands a check the `args` of its `.ci-truth-serum.toml`
    table as argv, so `--fix` written there must reach the rewrite."""
    (tmp_path / ".ci-truth-serum.toml").write_text(
        '[checks.check-pin-comment-truth]\nargs = ["--fix"]\n', encoding="utf-8"
    )
    argv = list(
        config.check_configs(["check_pin_comment_truth"], tmp_path)[
            "check_pin_comment_truth"
        ].args
    )
    assert argv == ["--fix"]
    _wire(tmp_path, monkeypatch, f"  - uses: actions/checkout@{CHECKOUT_V701}\n")
    with pytest.raises(SystemExit):
        mod.main(argv, ls_remote=FakeLsRemote(_FAKE_TAGS))
    assert "rewrote `no version comment` -> `# v7.0.1`" in capsys.readouterr().out


def test_run_as_main_reads_argv_and_exits_nonzero(tmp_path, monkeypatch) -> None:
    """The `__main__` guard hands argv to `main`, and a finding exits 1."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yaml").write_text(
        f"steps:\n  - uses: actions/checkout@{SHA}\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["check_pin_comment_truth"])
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(
            str(HOOKS_DIR / "check_pin_comment_truth.py"), run_name="__main__"
        )
    assert stop.value.code == 1
