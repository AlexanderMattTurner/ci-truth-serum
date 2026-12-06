"""Property tests for the `--fix` mode of the two pin checks and the
`git ls-remote` reader under it (`_cts_action_tags`).

The load-bearing property is that a fix is a fixed point: a second `--fix` over
the first one's output changes nothing. A rewrite the check cannot read back
would fail that, and pre-commit would refuse every commit with a new comment.
"""

from hypothesis import given
from hypothesis import strategies as st

from tests._helpers import (
    CHECKOUT_LS_REMOTE,
    CHECKOUT_V602,
    CHECKOUT_V603,
    CHECKOUT_V603_TAG_OBJECT,
    CHECKOUT_V700,
    CHECKOUT_V701,
    load_hook,
)

action_tags = load_hook("_cts_action_tags.py", "fuzz_cts_action_tags")
pin_comment = load_hook("check_pin_comment_truth.py", "fuzz_pin_fix_comment_truth")
divergent = load_hook("check_divergent_action_pins.py", "fuzz_pin_fix_divergent")


def _every_repo_is_checkout(url: str) -> str:
    return CHECKOUT_LS_REMOTE


_SHAS = [
    CHECKOUT_V602,
    CHECKOUT_V603,
    CHECKOUT_V603_TAG_OBJECT,
    CHECKOUT_V700,
    CHECKOUT_V701,
]
_TAIL = ["", " # v6", " # v7.0.1", " # latest", "#v6", " # v6 # zizmor: x"]
_TAIL += [" # pin-comment-ok", " # divergent-pin-ok: why", "  "]
_PIN_LINE = st.builds(
    lambda indent, action, sha, quote, tail: (
        f"{indent}uses: {quote}{action}@{sha}{quote}{tail}"
    ),
    st.sampled_from(["", "  ", "  - ", "    - ", "- "]),
    st.sampled_from(["actions/checkout", "actions/cache/restore"]),
    st.sampled_from(_SHAS),
    st.sampled_from(["", '"']),
    st.sampled_from(_TAIL),
)
_OTHER = ["steps:", "jobs:", "  - run: |", "      make", "\tbroken: [", "# c", ""]
_workflow = st.lists(
    st.one_of(_PIN_LINE, st.sampled_from(_OTHER), st.text(max_size=8)), max_size=12
).flatmap(
    lambda lines: st.sampled_from(["\n", "\r\n"]).map(lambda end: end.join(lines) + end)
)

_LS_LINE = st.one_of(
    st.sampled_from(CHECKOUT_LS_REMOTE.splitlines()),
    st.builds(
        lambda sha, name: f"{sha}\trefs/tags/{name}",
        st.sampled_from(_SHAS),
        st.text(max_size=10),
    ),
    st.text(max_size=20),
)


@given(st.lists(_LS_LINE, max_size=10).map("\n".join))
def test_parse_ls_remote_maps_tags_to_commits_or_refuses(output: str) -> None:
    try:
        parsed = action_tags.parse_ls_remote(output)
    except ValueError as exc:
        assert "not a `git ls-remote --tags` line" in str(exc)
        return
    for name, sha in parsed.items():
        assert not name.endswith("^{}")
        assert sha in _SHAS or sha in CHECKOUT_LS_REMOTE


@given(_workflow, _workflow)
def test_pin_comment_fix_is_a_fixed_point(t1: str, t2: str) -> None:
    once = pin_comment.fix_files(
        [("a.yaml", t1), ("b.yaml", t2)], _every_repo_is_checkout
    )
    twice = pin_comment.fix_files(once.texts, _every_repo_is_checkout)
    assert twice.texts == once.texts
    assert twice.rewrites == []
    for (_path, before), (_p, after) in zip([("a", t1), ("b", t2)], once.texts):
        assert after.count("\n") == before.count("\n")


@given(_workflow, _workflow)
def test_divergent_fix_is_a_fixed_point(t1: str, t2: str) -> None:
    once = divergent.fix_files(
        [("a.yaml", t1), ("b.yaml", t2)], _every_repo_is_checkout
    )
    twice = divergent.fix_files(once.texts, _every_repo_is_checkout)
    assert twice.texts == once.texts
    assert twice.rewrites == []
