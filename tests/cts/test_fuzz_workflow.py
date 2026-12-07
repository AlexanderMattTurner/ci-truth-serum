"""Property/fuzz tests for `_cts_workflow`: any text or `on:` value gives an answer and never raises."""

from hypothesis import given
from hypothesis import strategies as st

from tests._helpers import load_hook

wf = load_hook("_cts_workflow.py", "fuzz_workflow")

_PIECES = st.sampled_from(
    [
        "on:",
        "\n",
        "  ",
        "pull_request",
        ":",
        "#",
        " not-required-check",
        '"',
        "'",
        "[",
        "]",
        "|",
        "x",
    ]
)
_ON_VALUES = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=20)),
    lambda inner: st.one_of(
        st.lists(inner, max_size=5),
        st.dictionaries(
            st.one_of(st.text(max_size=20), st.integers()), inner, max_size=5
        ),
    ),
    max_leaves=10,
)


@given(st.one_of(st.text(), st.lists(_PIECES, max_size=30).map("".join)))
def test_locate_trigger_gives_a_line_inside_the_text(text: str) -> None:
    line, opted_out = wf.locate_trigger(text, "pull_request", "not-required-check")
    assert 1 <= line <= max(1, len(text.splitlines()))
    assert isinstance(opted_out, bool)


@given(_ON_VALUES)
def test_trigger_names_are_strings_and_agree_with_is_pr_triggered(
    value: object,
) -> None:
    names = wf.trigger_names(value)
    assert all(isinstance(name, str) for name in names)
    assert wf.is_pr_triggered(value) == bool(names & set(wf.PR_TRIGGERS))
