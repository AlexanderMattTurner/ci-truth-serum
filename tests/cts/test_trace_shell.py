"""Example tests for `trace_shell`, which reads shell options and finds each lost status."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ci_truth_serum.trace_ci import trace_shell


@pytest.mark.parametrize(
    ("shell", "flags", "expected"),
    [
        ("/bin/sh", "-c", ("/bin/sh", [], False, False)),
        ("/bin/bash -eo pipefail", "", ("/bin/bash", ["-eo", "pipefail"], True, True)),
        ("/bin/sh", "-ec", ("/bin/sh", ["-e"], True, False)),
        # dash has no pipefail, so the option is not believed there.
        ("/bin/sh", "-o pipefail -c", ("/bin/sh", ["-o", "pipefail"], False, False)),
        ("bash -e {0}", "", ("bash", ["-e"], True, False)),
        (
            "/usr/bin/env bash",
            "-eu -o pipefail -c",
            ("bash", ["-eu", "-o", "pipefail"], True, True),
        ),
    ],
)
def test_shell_options(shell: str, flags: str, expected: tuple) -> None:
    assert trace_shell.shell_options(shell, flags) == expected


@pytest.mark.parametrize(
    ("command", "errexit", "pipefail", "kinds"),
    [
        ("a; b", False, False, ["sequence"]),
        ("a; b", True, False, []),
        ("a | b", True, False, ["pipe"]),
        ("a | b", True, True, []),
        ("a; test $? -eq 2", False, False, []),
        ("echo x | b", False, True, []),
        ("if a | grep -q x; then echo y; fi", True, False, ["pipe"]),
        # The two probes: the banned idiom in a printed message and in a heredoc.
        ('echo "a; b | c"', False, False, []),
        ("cat <<EOF\na | b\nEOF", True, False, []),
    ],
)
def test_dropped_statuses(
    command: str, errexit: bool, pipefail: bool, kinds: list[str]
) -> None:
    assert [
        k for _, k, _ in trace_shell.dropped_statuses(command, errexit, pipefail)
    ] == kinds


@pytest.mark.parametrize(
    ("command", "interpreter", "kinds"),
    [
        ("set -e; a; b", "bash", []),
        ("a; set -e; b; c", "bash", ["sequence"]),
        ("set -o pipefail; a | b", "bash", []),
        # dash has no pipefail, so `set -o pipefail` does not help there.
        ("set -o pipefail; a | b", "/bin/sh", ["pipe"]),
        ("export X=1; cmd", "bash", []),
        ("X=1; cmd", "bash", []),
        ("a; rc=$?", "bash", []),
        ("a; [ $? -eq 0 ] || exit 1", "bash", []),
        ("a; (( $? == 0 )) || exit 1", "bash", []),
        ('a; echo "done $?"', "bash", ["sequence"]),
        # The assignment takes the status of the substitution, so it can fail.
        ("X=$(git ls-files); pre-commit run", "bash", ["sequence"]),
        ("set -e; set +e; a; b", "bash", ["sequence"]),
        # Each body is a sequence too, and a loop reports only its last pass.
        ("for f in a b; do lint $f; report; done", "bash", ["sequence", "loop"]),
        ("if x; then a; b; fi", "bash", ["sequence"]),
        ("if x; then a; fi; b", "bash", ["sequence"]),
        ("case z in a) p; q;; esac", "bash", ["sequence"]),
        ("{ a; b; } > f", "bash", ["sequence"]),
        # A `||` handles the failure on its left.
        ("rc=0; a || rc=1; b || rc=1; exit $rc", "bash", []),
        ("for d in a b; do make -C $d || rc=1; done; exit $rc", "bash", []),
        ("cd x || exit 1; make", "bash", []),
        ("if ! a; then exit 1; fi; b", "bash", []),
    ],
)
def test_dropped_statuses_read_set_and_assignments(
    command: str, interpreter: str, kinds: list[str]
) -> None:
    found = trace_shell.dropped_statuses(command, False, False, interpreter)
    assert [k for _, k, _ in found] == kinds


SHELL_WORDS = [
    "a",
    "b",
    " ",
    ";",
    "|",
    "&&",
    "||",
    "\n",
    "$?",
    "rc=1",
    "echo x",
    "for f in x; do",
    "done",
    "if a; then",
    "fi",
    "{",
    "}",
    "set -e",
]


@given(
    st.lists(st.sampled_from(SHELL_WORDS), min_size=1, max_size=12).map(" ".join),
    st.booleans(),
    st.booleans(),
)
def test_dropped_statuses_point_into_the_command(
    command: str, errexit: bool, pipefail: bool
) -> None:
    """Each lost status names a kind, a row of COMMAND and text from COMMAND."""
    for row, kind, text in trace_shell.dropped_statuses(command, errexit, pipefail):
        assert kind in ("sequence", "pipe", "loop")
        assert 0 <= row <= command.count("\n")
        assert text in command
