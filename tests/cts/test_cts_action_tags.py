"""Tests for ci_truth_serum/_cts_action_tags.py — the module that asks
`git ls-remote --tags` which release tags point at a pinned commit, and edits a
pin's version comment in place for the `--fix` mode of the two pin checks."""

import subprocess

import pytest

from tests._helpers import (
    CHECKOUT_LS_REMOTE,
    CHECKOUT_V603,
    CHECKOUT_V603_TAG_OBJECT,
    CHECKOUT_V701,
    FakeLsRemote,
    commit_all,
    git_env,
    init_test_repo,
    load_hook,
)

tags = load_hook("_cts_action_tags.py", "cts_action_tags")
linecheck = load_hook("_cts_linecheck.py", "cts_action_tags_linecheck")


# ── parse_ls_remote ──────────────────────────────────────────────────────
def test_parse_reads_the_commit_of_an_annotated_tag_from_its_peeled_line() -> None:
    parsed = tags.parse_ls_remote(CHECKOUT_LS_REMOTE)
    assert parsed["v6.0.3"] == CHECKOUT_V603
    assert CHECKOUT_V603_TAG_OBJECT not in parsed.values()
    assert parsed["v7.0.1"] == parsed["v7"] == CHECKOUT_V701


def test_parse_takes_the_peeled_line_in_either_order() -> None:
    peeled_first = (
        f"{CHECKOUT_V603}\trefs/tags/v6.0.3^{{}}\n"
        f"{CHECKOUT_V603_TAG_OBJECT}\trefs/tags/v6.0.3\n"
    )
    assert tags.parse_ls_remote(peeled_first) == {"v6.0.3": CHECKOUT_V603}


def test_parse_of_no_output_is_no_tags() -> None:
    assert tags.parse_ls_remote("") == {}


@pytest.mark.parametrize(
    "line",
    [
        f"{CHECKOUT_V701} refs/tags/v7",  # a space, not a tab
        f"{CHECKOUT_V701[:12]}\trefs/tags/v7",  # a short SHA
        f"{CHECKOUT_V701}\trefs/heads/main",  # not a tag
        "fatal: repository not found",
    ],
)
def test_parse_refuses_a_line_git_does_not_write(line: str) -> None:
    with pytest.raises(ValueError, match="not a `git ls-remote --tags` line"):
        tags.parse_ls_remote(line + "\n")


def test_parse_reads_real_git_output(tmp_path) -> None:
    """The fixture text above is what this module was written against. Real
    git must agree with it: one lightweight tag, one annotated tag whose commit
    only its `^{}` line names, and the call raises when git fails."""
    repo = tmp_path / "upstream"
    init_test_repo(repo)
    first = commit_all(repo, "one")
    second = commit_all(repo, "two")
    env = git_env()
    subprocess.run(["git", "tag", "v1.0.0", first], cwd=repo, env=env, check=True)
    subprocess.run(
        ["git", "tag", "-a", "-m", "release", "v1.1.0", second],
        cwd=repo,
        env=env,
        check=True,
    )
    output = tags.git_ls_remote_tags(str(repo))
    assert "^{}" in output
    assert tags.parse_ls_remote(output) == {"v1.0.0": first, "v1.1.0": second}
    with pytest.raises(subprocess.CalledProcessError):
        tags.git_ls_remote_tags(str(tmp_path / "missing"))


# ── release_version / most_specific ──────────────────────────────────────
@pytest.mark.parametrize(
    "tag, version",
    [
        ("v7", "7"),
        ("v7.0", "7.0"),
        ("v7.0.1", "7.0.1"),
        ("7.0.1", None),  # a pin comment needs the `v`
        ("V7", None),
        ("v07", None),
        ("v6-beta", None),
        ("v7.0.1rc1", None),
        ("v1.2.3.4", None),  # more parts than a pin comment carries
        ("latest", None),
        ("node20", None),
    ],
)
def test_release_version(tag: str, version: str | None) -> None:
    got = tags.release_version(tag)
    assert (None if got is None else str(got)) == version


@pytest.mark.parametrize(
    "names, best",
    [
        (["v7", "v7.0.1", "v7.0"], "v7.0.1"),
        (["v7.0.1", "v7.0.2"], "v7.0.2"),
        (["v8", "v7.0.1"], "v7.0.1"),  # more parts wins over a higher major
        (["v6-beta", "latest"], None),
        ([], None),
    ],
)
def test_most_specific(names: list[str], best: str | None) -> None:
    assert tags.most_specific(names) == best


# ── TagIndex ─────────────────────────────────────────────────────────────
def test_tag_index_asks_each_repository_once() -> None:
    fake = FakeLsRemote({"https://github.com/actions/cache": CHECKOUT_LS_REMOTE})
    index = tags.TagIndex(["actions/cache", "actions/cache/restore"], fake)
    assert fake.urls == ["https://github.com/actions/cache"]
    assert index.tags_at("actions/cache/restore", CHECKOUT_V701) == ["v7", "v7.0.1"]
    assert index.tags_at("actions/cache", "0" * 40) == []


# ── version_comment_edit / apply_edits ───────────────────────────────────
@pytest.mark.parametrize(
    "line, fixed",
    [
        ("uses: a/b@X # v6\n", "uses: a/b@X # v7.0.1\n"),
        ("uses: a/b@X  #v6 # zizmor: x\n", "uses: a/b@X  #v7.0.1 # zizmor: x\n"),
        ("uses: a/b@X # latest\n", "uses: a/b@X # v7.0.1 # latest\n"),
        ("uses: a/b@X\n", "uses: a/b@X # v7.0.1\n"),
        ("uses: a/b@X  \r\n", "uses: a/b@X # v7.0.1  \r\n"),
        ("uses: a/b@X", "uses: a/b@X # v7.0.1"),
        # A `#` inside a quoted value is no comment, so the edit appends one.
        (
            '- {uses: "a/b@X", name: "n # v6"}\n',
            '- {uses: "a/b@X", name: "n # v6"} # v7.0.1\n',
        ),
    ],
)
def test_version_comment_edit(line: str, fixed: str) -> None:
    start = line.index("X") + 1
    edit = tags.version_comment_edit(
        line, linecheck.yaml_comment_text(line), start, "v7.0.1"
    )
    assert tags.apply_edits(line, [edit]) == fixed


def test_apply_edits_refuses_overlapping_edits() -> None:
    with pytest.raises(ValueError, match="overlapping edits"):
        tags.apply_edits("abcdef", [tags.Edit(0, 3, "x"), tags.Edit(2, 4, "y")])
