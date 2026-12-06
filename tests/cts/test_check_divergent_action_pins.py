"""Tests for ci_truth_serum/check_divergent_action_pins.py — the lint that keeps a
SHA-pinned GitHub Action pinned to ONE SHA repo-wide.

Drives ``pin_records()`` for line parsing, ``check_files()`` for the cross-file
divergence rule, ``fix_files()`` for the `--fix` convergence, and ``main()`` for
discovery and the exit-code contract.
"""

import runpy
import sys

import pytest

from tests._helpers import (
    CHECKOUT_LS_REMOTE,
    CHECKOUT_URL,
    CHECKOUT_V602,
    CHECKOUT_V603_TAG_OBJECT,
    CHECKOUT_V701,
    HOOKS_DIR,
    FakeLsRemote,
    load_hook,
)

mod = load_hook("check_divergent_action_pins.py", "check_divergent_action_pins")
config = load_hook("_cts_config.py", "divergent_pins_cts_config")

SHA_A = "de0fac2e4500dabe0009e67214ff5f5447ce83dd"
SHA_B = "0057852bfaa89a56745cba8c7296529d2fc39830"


def _msgs(*texts: str) -> list[str]:
    return [
        m
        for _p, _l, m in mod.check_files(
            [(f"f{i}.yaml", t) for i, t in enumerate(texts)]
        )
    ]


# ── pin_records ──────────────────────────────────────────────────────────
def test_pin_records_parsing() -> None:
    assert mod.pin_records(f"      - uses: actions/checkout@{SHA_A} # v6\n") == [
        (1, "actions/checkout", SHA_A, False)
    ]


def test_pin_records_opt_out() -> None:
    assert mod.pin_records(
        f"      - uses: actions/checkout@{SHA_A} # divergent-pin-ok: pinned early on purpose\n"
    ) == [(1, "actions/checkout", SHA_A, True)]


def test_pin_records_opt_out_needs_a_reason() -> None:
    """A bare `# divergent-pin-ok` with no `: <reason>` does not suppress — the
    same contract `check_exit_suppression` / `check_substitution_exit_swallow`
    hold their opt-out tokens to."""
    assert mod.pin_records(
        f"      - uses: actions/checkout@{SHA_A} # divergent-pin-ok\n"
    ) == [(1, "actions/checkout", SHA_A, False)]


def test_pin_records_ignores_a_marker_inside_a_quoted_value() -> None:
    """A `#` inside a quoted scalar is CONTENT. The step's author writes its
    `name:`, so honouring one would switch this check off."""
    assert mod.pin_records(
        '      - {uses: "actions/checkout@' + SHA_A + '", '
        'name: "x # divergent-pin-ok: pretend"}\n'
    ) == [(1, "actions/checkout", SHA_A, False)]


def test_pin_records_reads_a_quoted_uses_value() -> None:
    """A quoted `uses:` scalar is still one reference — the YAML parse resolves
    the quotes away, so this must not silently pass."""
    assert mod.pin_records(f'      - uses: "actions/checkout@{SHA_A}"\n') == [
        (1, "actions/checkout", SHA_A, False)
    ]


def test_pin_records_ignores_a_uses_line_inside_a_run_block() -> None:
    """A `uses:` line typed inside a `run: |` block scalar is DATA a step prints
    or writes, not a reference GitHub resolves — the YAML parse never descends
    into a scalar's own text, so this must not be read as a pin."""
    text = (
        "      - run: |\n"
        "          cat > template.yaml <<'EOF'\n"
        f"            - uses: actions/checkout@{SHA_A}\n"
        "          EOF\n"
    )
    assert mod.pin_records(text) == []


def test_non_sha_or_commented_lines_yield_no_record() -> None:
    for line in (
        "      - uses: actions/checkout@v6",  # tag pin — zizmor's job, not ours
        f"      # uses: actions/checkout@{SHA_A}",  # commented out
        f"      - uses: actions/checkout@{SHA_A[:12]}",  # short SHA, not a 40-hex pin
        "      - run: echo uses actions/checkout",  # not a uses: key
        "      - uses: ./.github/actions/setup-base-env",  # local ref, no upstream
    ):
        assert mod.pin_records(line + "\n") == []


# ── check_files: the divergence rule ────────────────────────────────────
def test_same_action_two_shas_is_rejected() -> None:
    """An action pinned to two different SHAs across the repo is a divergent pin: a
    bump that updated only some call sites, or a stale `# vX` comment. Both refs
    are validly SHA-pinned, so only the convergence check can catch it."""
    msgs = _msgs(
        f"  - uses: actions/checkout@{SHA_A}\n  - uses: actions/checkout@{SHA_B}\n"
    )
    assert len(msgs) == 2
    assert all("divergent pin" in m and "actions/checkout" in m for m in msgs)


def test_same_action_same_sha_twice_passes() -> None:
    """Non-vacuity: repeating one action at ONE SHA (the normal case) must not trip
    the convergence check — it fires on divergence, not on repetition."""
    assert (
        _msgs(
            f"  - uses: actions/checkout@{SHA_A}\n  - uses: actions/checkout@{SHA_A}\n"
        )
        == []
    )


def test_distinct_actions_may_hold_distinct_shas() -> None:
    """The check keys on the action, not the SHA — two DIFFERENT actions at
    different SHAs is normal and must pass."""
    assert (
        _msgs(f"  - uses: actions/checkout@{SHA_A}\n  - uses: actions/cache@{SHA_B}\n")
        == []
    )


def test_divergence_is_found_across_files() -> None:
    """Divergence is a property of the whole tree, so two call sites in SEPARATE
    files must still be compared against each other."""
    msgs = _msgs(
        f"  - uses: actions/checkout@{SHA_A}\n", f"  - uses: actions/checkout@{SHA_B}\n"
    )
    assert len(msgs) == 2


def test_a_subpath_action_is_its_own_identity() -> None:
    """`actions/cache` and `actions/cache/restore` are different actions, so
    holding different SHAs is not a divergence."""
    assert (
        _msgs(
            f"  - uses: actions/cache@{SHA_A}\n  - uses: actions/cache/restore@{SHA_B}\n"
        )
        == []
    )


def test_opted_out_on_every_occurrence_silences_the_group() -> None:
    assert (
        _msgs(
            f"  - uses: actions/checkout@{SHA_A} # divergent-pin-ok: legacy pin, kept on purpose\n"
            f"  - uses: actions/checkout@{SHA_B} # divergent-pin-ok: legacy pin, kept on purpose\n"
        )
        == []
    )


def test_opting_out_one_occurrence_still_flags_the_other() -> None:
    """Annotating the pin you just bumped must not hide the stale one you forgot
    — divergence is computed from every occurrence, opted out or not, and only
    the annotated occurrence's OWN finding is suppressed."""
    msgs = _msgs(
        f"  - uses: actions/checkout@{SHA_A} # divergent-pin-ok: this one is intentional\n"
        f"  - uses: actions/checkout@{SHA_B}\n"
    )
    assert len(msgs) == 1
    assert SHA_B in msgs[0] and "actions/checkout" in msgs[0]


def test_unpinned_ref_is_left_to_zizmor() -> None:
    """A tag-pinned ref is zizmor's finding, not this check's — reporting it here
    too would double-report one defect."""
    assert _msgs("  - uses: actions/checkout@v4\n") == []


def test_unparseable_yaml_is_reported_not_silently_passed() -> None:
    """A file the YAML parser rejects is a violation at line 1, matching the
    sibling workflow lints (check_always_reporter &c.) — never a silent clean
    pass, and never an uncaught exception."""
    msgs = mod.check_files([("bad.yaml", "  - uses:\n\tfoo: [1,2\n")])
    assert len(msgs) == 1
    path, line, message = mod.check_files([("bad.yaml", "  - uses:\n\tfoo: [1,2\n")])[0]
    assert path == "bad.yaml" and line == 1 and "could not parse as YAML" in message


def test_unparseable_file_does_not_block_divergence_in_the_rest() -> None:
    msgs = _msgs(
        "\tbroken\n",
        f"  - uses: actions/checkout@{SHA_A}\n  - uses: actions/checkout@{SHA_B}\n",
    )
    assert any("could not parse as YAML" in m for m in msgs)
    assert any("divergent pin" in m for m in msgs)


# ── main ─────────────────────────────────────────────────────────────────
def _wire(tmp_path, monkeypatch, *files: tuple[str, str]):
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    for name, text in files:
        (wf / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "WORKFLOWS_DIR", wf)
    monkeypatch.setattr(mod, "ACTIONS_DIR", tmp_path / ".github" / "actions")


def test_main_flags_and_locates(tmp_path, monkeypatch, capsys) -> None:
    _wire(
        tmp_path,
        monkeypatch,
        ("a.yaml", f"steps:\n  - uses: actions/checkout@{SHA_A}\n"),
        ("b.yaml", f"steps:\n  - uses: actions/checkout@{SHA_B}\n"),
    )
    with pytest.raises(SystemExit) as stop:
        mod.main([])
    assert stop.value.code == 1
    out = capsys.readouterr().out
    assert "::error file=.github/workflows/a.yaml,line=2::" in out
    assert "::error file=.github/workflows/b.yaml,line=2::" in out


def test_main_clean_repo_passes(tmp_path, monkeypatch) -> None:
    _wire(
        tmp_path,
        monkeypatch,
        ("ci.yaml", f"steps:\n  - uses: actions/checkout@{SHA_A}\n"),
    )
    assert mod.main([]) is None


def test_composite_action_divergence_is_found(tmp_path, monkeypatch) -> None:
    """A composite action under .github/actions/ shares the repo-wide pin set, so a
    SHA there that disagrees with a workflow's is the same defect."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yaml").write_text(
        f"steps:\n  - uses: actions/checkout@{SHA_A}\n", encoding="utf-8"
    )
    actions = tmp_path / ".github" / "actions" / "my-action"
    actions.mkdir(parents=True)
    (actions / "action.yaml").write_text(
        f"runs:\n  using: composite\n  steps:\n    - uses: actions/checkout@{SHA_B}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "WORKFLOWS_DIR", wf)
    monkeypatch.setattr(mod, "ACTIONS_DIR", tmp_path / ".github" / "actions")
    with pytest.raises(SystemExit) as stop:
        mod.main([])
    assert stop.value.code == 1


# ── --fix ────────────────────────────────────────────────────────────────
# `v7` alone at one commit and `v7.0.0` alone at another name the same version.
_TIED = f"{SHA_A}\trefs/tags/v7\n{SHA_B}\trefs/tags/v7.0.0\n"
_FAKE_TAGS = {CHECKOUT_URL: CHECKOUT_LS_REMOTE, "https://github.com/o/r": _TIED}


def _fix(*texts: str) -> tuple[list[str], list[str], list[str]]:
    texts_in = [(f"f{i}.yaml", t) for i, t in enumerate(texts)]
    result = mod.fix_files(texts_in, FakeLsRemote(_FAKE_TAGS))
    assert [p for p, _t in result.texts] == [p for p, _t in texts_in]
    return [t for _p, t in result.texts], result.rewrites, result.unfixed


OLD = f"actions/checkout@{CHECKOUT_V602}"
NEW = f"actions/checkout@{CHECKOUT_V701}"


@pytest.mark.parametrize(
    "older, converged",
    [
        (f"  - uses: {OLD} # v6.0.2\n", f"  - uses: {NEW} # v7.0.1\n"),
        (
            f"  - uses: {OLD} # v6.0.2 # zizmor: ignore[artipacked]\n",
            f"  - uses: {NEW} # v7.0.1 # zizmor: ignore[artipacked]\n",
        ),
        (f"  - uses: {OLD}\n", f"  - uses: {NEW} # v7.0.1\n"),
        (f'  - uses: "{OLD}"\n', f'  - uses: "{NEW}" # v7.0.1\n'),
        (
            f"steps:\r\n  - uses: {OLD} # v6\r\n  - run: make\r\n",
            f"steps:\r\n  - uses: {NEW} # v7.0.1\r\n  - run: make\r\n",
        ),
    ],
)
def test_fix_converges_across_two_files_on_the_newest_sha(
    older: str, converged: str
) -> None:
    newer = f"  - uses: {NEW} # v7.0.1\n"
    fixed, rewrites, unfixed = _fix(older, newer)
    assert fixed == [converged, newer]
    line = older.count("\n", 0, older.index("uses:")) + 1
    assert rewrites == [f"f0.yaml:{line}: rewrote `{OLD}` -> `{NEW} # v7.0.1`"]
    assert unfixed == []
    assert mod.check_files([("f0.yaml", converged), ("f1.yaml", newer)]) == []


def test_fix_picks_the_newest_by_tag_not_by_comment() -> None:
    """Both comments are false. The release tags say the v7.0.1 commit is the
    newer one, so the pin that CLAIMS v7.0.1 is the one that moves."""
    fixed, rewrites, _unfixed = _fix(
        f"  - uses: {NEW} # v6\n", f"  - uses: {OLD} # v7.0.1\n"
    )
    assert fixed == [f"  - uses: {NEW} # v6\n", f"  - uses: {NEW} # v7.0.1\n"]
    assert rewrites == [f"f1.yaml:1: rewrote `{OLD}` -> `{NEW} # v7.0.1`"]


def test_fix_keeps_an_opted_out_pin_and_can_converge_on_it() -> None:
    opted = f"  - uses: {NEW} # v7.0.1 # divergent-pin-ok: canary of the next major\n"
    fixed, _rewrites, _unfixed = _fix(f"  - uses: {OLD} # v6.0.2\n", opted)
    assert fixed == [f"  - uses: {NEW} # v7.0.1\n", opted]
    older_opted = f"  - uses: {OLD} # v6.0.2 # divergent-pin-ok: held back on purpose\n"
    fixed, rewrites, _unfixed = _fix(older_opted, f"  - uses: {NEW} # v7.0.1\n")
    assert fixed[0] == older_opted and rewrites == []


def test_fix_asks_no_repository_when_nothing_diverges() -> None:
    fake = FakeLsRemote({})
    texts = [
        ("a.yaml", f"  - uses: o/r@{SHA_A} # v7\n  - uses: o/r@{SHA_A} # v7\n"),
        ("b.yaml", f"  - uses: {OLD} # x # divergent-pin-ok: all opted out\n"),
        ("c.yaml", f"  - uses: {NEW} # y # divergent-pin-ok: all opted out\n"),
        ("d.yaml", "\tbroken\n"),
    ]
    assert mod.fix_files(texts, fake) == (texts, [], [])
    assert fake.urls == []


@pytest.mark.parametrize(
    "texts, message",
    [
        (
            (
                f"  - uses: actions/checkout@{CHECKOUT_V603_TAG_OBJECT}\n",
                f"  - uses: {NEW}\n",
            ),
            f"f0.yaml:1: cannot converge `actions/checkout`: no release tag points "
            f"at `{CHECKOUT_V603_TAG_OBJECT}`, so its version is not known.",
        ),
        (
            (f"  - uses: o/r@{SHA_A} # v7\n", f"  - uses: o/r@{SHA_B} # v7.0.0\n"),
            f"f1.yaml:1: cannot converge `o/r`: `{SHA_B}` (v7.0.0), `{SHA_A}` (v7) "
            "have the same version, so none of them is the newest.",
        ),
    ],
)
def test_fix_never_guesses_the_newest(texts: tuple[str, ...], message: str) -> None:
    fixed, rewrites, unfixed = _fix(*texts)
    assert fixed == list(texts) and rewrites == []
    assert unfixed == [message]


def test_main_fix_rewrites_in_place_and_fails_once(
    tmp_path, monkeypatch, capsys
) -> None:
    older = f"steps:\n  - uses: {OLD} # v6.0.2\n"
    newer = f"steps:\n  - uses: {NEW} # v7.0.1\n"
    _wire(tmp_path, monkeypatch, ("a.yaml", older), ("b.yaml", newer))
    fake = FakeLsRemote(_FAKE_TAGS)
    with pytest.raises(SystemExit) as stop:
        mod.main(["--fix"], ls_remote=fake)
    assert stop.value.code == 1
    wf = tmp_path / ".github" / "workflows"
    assert (wf / "a.yaml").read_text(encoding="utf-8") == newer
    out = capsys.readouterr().out
    assert f".github/workflows/a.yaml:2: rewrote `{OLD}` -> `{NEW} # v7.0.1`" in out
    assert "::error" not in out
    assert mod.main(["--fix"], ls_remote=fake) is None


def test_main_fix_fails_on_an_action_it_cannot_converge(
    tmp_path, monkeypatch, capsys
) -> None:
    texts = (
        ("a.yaml", f"steps:\n  - uses: o/r@{SHA_A} # v7\n"),
        ("b.yaml", f"steps:\n  - uses: o/r@{SHA_B} # v7.0.0\n"),
    )
    _wire(tmp_path, monkeypatch, *texts)
    with pytest.raises(SystemExit) as stop:
        mod.main(["--fix"], ls_remote=FakeLsRemote(_FAKE_TAGS))
    assert stop.value.code == 1
    wf = tmp_path / ".github" / "workflows"
    assert [(n, (wf / n).read_text(encoding="utf-8")) for n, _t in texts] == list(texts)
    out = capsys.readouterr().out
    assert "cannot converge `o/r`" in out and "::error file=" in out


def test_fix_reaches_the_check_through_the_config_file(
    tmp_path, monkeypatch, capsys
) -> None:
    """A tier aggregate hands a check the `args` of its `.ci-truth-serum.toml`
    table as argv, so `--fix` written there must reach the rewrite."""
    (tmp_path / ".ci-truth-serum.toml").write_text(
        '[checks.check-divergent-action-pins]\nargs = ["--fix"]\n', encoding="utf-8"
    )
    argv = list(
        config.check_configs(["check_divergent_action_pins"], tmp_path)[
            "check_divergent_action_pins"
        ].args
    )
    assert argv == ["--fix"]
    _wire(
        tmp_path,
        monkeypatch,
        ("a.yaml", f"  - uses: {OLD}\n"),
        ("b.yaml", f"  - uses: {NEW}\n"),
    )
    with pytest.raises(SystemExit):
        mod.main(argv, ls_remote=FakeLsRemote(_FAKE_TAGS))
    assert f"rewrote `{OLD}` -> `{NEW} # v7.0.1`" in capsys.readouterr().out


def test_run_as_main_reads_argv_and_exits_nonzero(tmp_path, monkeypatch) -> None:
    """The `__main__` guard hands argv to `main`, and a finding exits 1."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yaml").write_text(
        f"steps:\n  - uses: {OLD}\n  - uses: {NEW}\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["check_divergent_action_pins"])
    # REPO_ROOT comes from this module, read from the cwd at import time, so the
    # run must import it afresh inside the tree above.
    monkeypatch.delitem(sys.modules, "check_pin_comment_truth", raising=False)
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(
            str(HOOKS_DIR / "check_divergent_action_pins.py"), run_name="__main__"
        )
    assert stop.value.code == 1
