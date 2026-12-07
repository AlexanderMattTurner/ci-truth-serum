"""Tests for ci_truth_serum/check_pin_comment_truth.py — the lint that keeps `# vX.Y`
comments on SHA-pinned `uses:` lines present, wellformed, and consistent for a
given `owner/repo@sha` across the whole repo.

Drives ``pin_records()`` for line parsing, ``check_files()`` for the cross-file
rules, and ``main()`` for discovery and the exit-code contract.
"""

import pytest

from tests._helpers import (
    CHECKOUT_LS_REMOTE,
    CHECKOUT_URL,
    CHECKOUT_V603_TAG_OBJECT,
    CHECKOUT_V701,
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
    with pytest.raises(SystemExit, match="1"):
        mod.main([])
    assert "::error file=.github/workflows/ci.yaml,line=2::" in capsys.readouterr().out


def test_main_clean_repo_passes(tmp_path, monkeypatch) -> None:
    _wire(tmp_path, monkeypatch, f"steps:\n  - uses: actions/checkout@{SHA} # v6\n")
    assert mod.main(["somewhere.yaml"]) is None


# ── --fix ────────────────────────────────────────────────────────────────
P701 = f"  - uses: actions/checkout@{CHECKOUT_V701}"


def _fake() -> FakeLsRemote:
    return FakeLsRemote({CHECKOUT_URL: CHECKOUT_LS_REMOTE})


def _fix(*texts: str) -> tuple[list[str], list[str], list[str], list[str]]:
    """The fixed texts, the rewrites, the unfixed pins, and the URLs asked."""
    fake = _fake()
    result = mod.fix_files([(f"f{i}.yaml", t) for i, t in enumerate(texts)], fake)
    return [t for _p, t in result.texts], result.rewrites, result.unfixed, fake.urls


@pytest.mark.parametrize("text", [f"{P701} # v6\n", f"{P701} # pin-comment-ok\n"])
def test_fix_asks_nothing_about_a_pin_with_no_finding(text: str) -> None:
    """`# v6` is false here, but the check flags no lone well-formed comment."""
    assert _fix(text) == ([text], [], [], [])


def test_fix_queries_only_the_repository_of_a_flagged_pin() -> None:
    clean = f"  - uses: actions/cache/restore@{SHA2} # v6\n"
    assert _fix(clean, f"{P701}\n") == (
        [clean, f"{P701} # v7.0.1\n"],
        ["f1.yaml:1: rewrote `no version comment` -> `# v7.0.1`"],
        [],
        [CHECKOUT_URL],
    )


def test_fix_sets_every_line_of_a_flagged_pin_to_its_most_specific_tag() -> None:
    text = f"on:\r\n{P701} # v7 # zizmor: x\r\n{P701} # v6\r\n{P701}\r\n"
    assert _fix(text)[:3] == (
        [f"on:\r\n{P701} # v7.0.1 # zizmor: x\r\n" + f"{P701} # v7.0.1\r\n" * 2],
        [
            "f0.yaml:2: rewrote `# v7` -> `# v7.0.1`",
            "f0.yaml:3: rewrote `# v6` -> `# v7.0.1`",
            "f0.yaml:4: rewrote `no version comment` -> `# v7.0.1`",
        ],
        [],
    )


_NO_TAG = "no release tag points at this SHA (tags there: none). Pin a tagged release."
_BLIND = (
    "the check reads no comment on this line (a multi-line string, or a file "
    "that does not parse as YAML)."
)


@pytest.mark.parametrize(
    "text, unfixed",
    [
        (
            f"  - uses: actions/checkout@{CHECKOUT_V603_TAG_OBJECT}\n",
            f"f0.yaml:1: cannot fix `actions/checkout@{CHECKOUT_V603_TAG_OBJECT}`: "
            + _NO_TAG,
        ),
        # A pin in a `run: |` string, or in a file that does not parse, holds no
        # comment, so a rewrite there would come back on every run.
        (f"- run: |\n  {P701}\n{P701}\n", f"f0.yaml:2: cannot fix: {_BLIND}"),
        (f"\tbroken: [\n{P701}", f"f0.yaml:2: cannot fix: {_BLIND}"),
    ],
)
def test_fix_never_writes_a_tag_it_cannot_prove(text: str, unfixed: str) -> None:
    fixed = text.replace(f"\n{P701}\n", f"\n{P701} # v7.0.1\n")
    assert _fix(text)[0::2] == ([fixed], [unfixed])


def test_main_fix_takes_the_flag_from_the_config_file(tmp_path, monkeypatch, capsys):
    """A tier hands a check the `args` of its `.ci-truth-serum.toml` table."""
    (tmp_path / ".ci-truth-serum.toml").write_text(
        '[checks.check-pin-comment-truth]\nargs = ["--fix"]\n', encoding="utf-8"
    )
    module = "check_pin_comment_truth"
    argv = list(config.check_configs([module], tmp_path)[module].args)
    assert argv == ["--fix"]
    _wire(tmp_path, monkeypatch, f"steps:\n{P701}\n")
    # The workflow is a symlink: the fix writes the file it names, with its mode.
    workflow = tmp_path / ".github" / "workflows" / "ci.yaml"
    real = tmp_path / "shared.yaml"
    workflow.rename(real)
    real.chmod(0o640)
    workflow.symlink_to(real)
    with pytest.raises(SystemExit, match="1"):
        mod.main(argv, ls_remote=_fake())
    assert real.read_text(encoding="utf-8") == f"steps:\n{P701} # v7.0.1\n"
    assert workflow.is_symlink() and real.stat().st_mode & 0o777 == 0o640
    out = capsys.readouterr().out
    assert "ci.yaml:2: rewrote `no version comment` -> `# v7.0.1`" in out
    assert "::error" not in out
    assert mod.main(argv, ls_remote=_fake()) is None
    # A pin with no release tag at its SHA keeps the run red.
    real.write_text(f"steps:\n  - uses: actions/cache@{SHA2}\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="1"):
        mod.main(argv, ls_remote=FakeLsRemote({"https://github.com/actions/cache": ""}))
    out = capsys.readouterr().out
    assert (
        "ci.yaml:2: cannot fix" in out
        and "::error file=.github/workflows/ci.yaml,line=2::" in out
    )
