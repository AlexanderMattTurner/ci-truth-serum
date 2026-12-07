"""Tests for ci_truth_serum/_cts_action_tags.py, the `--fix` core of both pin
checks, and the property that a `--fix` is a fixed point."""

import subprocess

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from tests._helpers import (
    CHECKOUT_LS_REMOTE,
    CHECKOUT_URL,
    CHECKOUT_V603,
    CHECKOUT_V701,
    FakeLsRemote,
    commit_all,
    git_env,
    init_test_repo,
    load_hook,
)

tags = load_hook("_cts_action_tags.py", "cts_action_tags")
linecheck = load_hook("_cts_linecheck.py", "cts_action_tags_linecheck")
pin_comment = load_hook("check_pin_comment_truth.py", "action_tags_pin_comment")
divergent = load_hook("check_divergent_action_pins.py", "action_tags_divergent")


def test_parse_takes_an_annotated_tag_from_its_peeled_line_in_any_order() -> None:
    parsed = tags.parse_ls_remote(CHECKOUT_LS_REMOTE)
    assert (parsed["v6.0.3"], parsed["v7.0.1"]) == (CHECKOUT_V603, CHECKOUT_V701)
    lines = CHECKOUT_LS_REMOTE.splitlines(keepends=True)
    assert tags.parse_ls_remote("".join(reversed(lines))) == parsed


@pytest.mark.parametrize(
    "line", [f"{CHECKOUT_V701} refs/tags/v7", f"{CHECKOUT_V701}\trefs/heads/main"]
)
def test_parse_refuses_a_line_git_does_not_write(line: str) -> None:
    with pytest.raises(ValueError, match="not a `git ls-remote --tags` line"):
        tags.parse_ls_remote(line)


def test_parse_reads_real_git_output(tmp_path) -> None:
    repo = tmp_path / "upstream"
    init_test_repo(repo)
    first, second = commit_all(repo, "one"), commit_all(repo, "two")
    for argv in (["v1.0.0", first], ["-a", "-m", "release", "v1.1.0", second]):
        subprocess.run(["git", "tag", *argv], cwd=repo, env=git_env(), check=True)
    output = tags.git_ls_remote_tags(str(repo))
    assert "^{}" in output
    assert tags.parse_ls_remote(output) == {"v1.0.0": first, "v1.1.0": second}
    with pytest.raises(subprocess.CalledProcessError):
        tags.git_ls_remote_tags(str(tmp_path / "missing"))


@pytest.mark.parametrize(
    "names, best",
    [
        (["v7", "v7.0.1", "v7.0"], "v7.0.1"),
        (["v8", "v7.0.1", "v7.0.2"], "v7.0.2"),  # more parts beat a higher major
        (["7.0.1", "V7", "v07", "v6-beta", "v7.0.1rc1", "v1.2.3.4", "latest"], None),
    ],
)
def test_most_specific(names: list[str], best: str | None) -> None:
    assert tags.most_specific(names) == best


def test_tag_index_asks_each_github_repository_once() -> None:
    fake = FakeLsRemote({CHECKOUT_URL: CHECKOUT_LS_REMOTE})
    index = tags.TagIndex(["actions/checkout", "actions/checkout/sub"], fake)
    assert fake.urls == [CHECKOUT_URL]
    assert index.tags_at("actions/checkout/sub", CHECKOUT_V701) == ["v7", "v7.0.1"]
    with pytest.raises(ValueError, match="names no https://github.com/ repository"):
        tags.TagIndex(["../checkout"], fake)


@pytest.mark.parametrize(
    "line, fixed",
    [
        ("uses: a/b@X  #v6 # zizmor: x\n", "uses: a/b@X  #v7.0.1 # zizmor: x\n"),
        ("uses: a/b@X # latest\n", "uses: a/b@X # v7.0.1 # latest\n"),
        ("uses: a/b@X  \r\n", "uses: a/b@X # v7.0.1  \r\n"),
        ('- {uses: "a/b@X", n: "# v6"}', '- {uses: "a/b@X", n: "# v6"} # v7.0.1'),
    ],
)
def test_version_comment_edit(line: str, fixed: str) -> None:
    comments = linecheck.yaml_comment_text(line)
    edit = tags.version_comment_edit(line, comments, line.index("X") + 1, "v7.0.1")
    assert tags.apply_edits(line, [edit]) == fixed
    with pytest.raises(ValueError, match="overlapping edits at offset 1"):
        tags.apply_edits(line, [tags.Edit(0, 3, "x"), tags.Edit(1, 4, "y")])


_SHAS = CHECKOUT_LS_REMOTE.split()[::2]
_TAIL = ["", " # v6", " # v7", " # v7.0.1", " # latest", "#v6", " # v6 # z: x", "  "]
_TAIL += [" # pin-comment-ok", " # divergent-pin-ok: why"]
_PIN = st.builds(
    lambda indent, quote, action, sha, tail: (
        f"{indent}uses: {quote}{action}@{sha}{quote}{tail}"
    ),
    st.sampled_from(["", "  ", "  - ", "- "]),
    st.sampled_from(["", '"']),
    st.sampled_from(["actions/checkout", "actions/cache/restore"]),
    st.sampled_from(_SHAS),
    st.sampled_from(_TAIL),
)
_OTHER = st.sampled_from(["jobs:", "  - run: |", "      make", "\tbroken: [", ""])
_WORKFLOW = st.lists(st.one_of(_PIN, _OTHER, st.text(max_size=8)), max_size=12)
_BROKEN = f"uses: actions/checkout@{_SHAS[1]}"


@given(st.lists(st.one_of(st.text(), st.sampled_from(CHECKOUT_LS_REMOTE.split("\n")))))
def test_parse_ls_remote_maps_tags_to_commits_or_refuses(lines: list[str]) -> None:
    try:
        parsed = tags.parse_ls_remote("\n".join(lines))
    except ValueError as exc:
        assert "not a `git ls-remote --tags` line" in str(exc)
        return
    assert set(parsed.values()) <= set(_SHAS)


@given(_WORKFLOW, _WORKFLOW, st.sampled_from(["\n", "\r\n"]))
# The fix makes this broken file parse, which shows the `# v6` on its line 3.
@example([], [_BROKEN, _BROKEN, f"  {_BROKEN} # v6"], "\n")
def test_a_fix_is_a_fixed_point(lines1: list[str], lines2: list[str], end: str):
    """A second `--fix` must change nothing, or pre-commit blocks every commit."""
    texts = [("a.yaml", end.join(lines1) + end), ("b.yaml", end.join(lines2) + end)]
    for check in (pin_comment, divergent):
        once = check.fix_files(texts, lambda url: CHECKOUT_LS_REMOTE)
        twice = check.fix_files(once.texts, lambda url: CHECKOUT_LS_REMOTE)
        assert (twice.texts, twice.rewrites) == (once.texts, [])
        assert [t.count("\n") for _p, t in once.texts] == [
            t.count("\n") for _p, t in texts
        ]
