"""Example tests for `trace_make_args`, which parses the arguments of a `make` call."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ci_truth_serum.trace_ci import trace_make_args


@pytest.mark.parametrize(
    ("args", "parsed"),
    [
        (("check", "lint"), ((), (), (), ("check", "lint"))),
        (
            ("-f", "ci.mk", "check", "V=1"),
            ((), ("ci.mk",), ("--file=ci.mk", "V=1"), ("check",)),
        ),
        (
            ("--file", "x.mk", "-k", "all"),
            ((), ("x.mk",), ("--file=x.mk", "-k"), ("all",)),
        ),
        (("-sC", "sub", "check"), (("sub",), (), ("-s",), ("check",))),
        (("-kfci.mk",), ((), ("ci.mk",), ("-k", "--file=ci.mk"), ())),
        (("check", "-Csub", "--dir=x"), (("sub", "x"), (), (), ("check",))),
        (("-j", "4", "check"), ((), (), ("--jobs=4",), ("check",))),
        (("-j", "check"), ((), (), ("--jobs",), ("check",))),
        (
            ("-l", ".5", "-Oline"),
            ((), (), ("--load-average=.5", "--output-sync=line"), ()),
        ),
        (("-O", "check"), ((), (), ("--output-sync",), ("check",))),
        (("--makefile=a.mk",), ((), ("a.mk",), ("--file=a.mk",), ())),
        # An unknown or ambiguous option is kept, so make itself rejects it.
        (("--no-such", "--ma", "x"), ((), (), ("--no-such", "--ma"), ("x",))),
        (("--", "-odd", "V=1"), ((), (), ("V=1",), ("-odd",))),
    ],
)
def test_parse_make_args(args: tuple, parsed: tuple) -> None:
    assert trace_make_args.parse_make_args(args) == parsed


def test_make_args_mark_a_goal_that_looks_like_an_option() -> None:
    assert trace_make_args.parse_make_args(["--", "-odd", "V=1"]).args == (
        "V=1",
        "--",
        "-odd",
    )
    assert trace_make_args.parse_make_args(["-sC", "x", "all"]).args == ("-s", "all")


@given(
    st.lists(
        st.sampled_from(
            [
                "-C",
                "-f",
                "-j",
                "-sC",
                "-kfx.mk",
                "--",
                "--file",
                "--jobs=4",
                "--ma",
                "-O",
                "-l",
                ".5",
                "4",
                "x",
                "V=1",
                "-odd",
                "check",
                "",
                "-",
            ]
        ),
        max_size=8,
    )
)
def test_parse_make_args_keeps_each_goal_as_written(args: list[str]) -> None:
    """Each goal is a word the caller wrote, in the order the caller wrote it."""
    goals = iter(args)
    assert all(
        any(word == goal for word in goals)
        for goal in trace_make_args.parse_make_args(args).goals
    )
