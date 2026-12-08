"""Example and property tests for `trace_faults`, which makes each `$(shell …)` call fail.

The end-to-end tests build a small repository in a temporary directory, run
the real GNU make against it, and read the findings that `main` prints.
"""

import json
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ci_truth_serum.trace_ci import trace_cli, trace_faults, trace_model
from tests._helpers import MAKE_CHECK_CONFIG, TAB, circleci_config, write_test_repo

# ── $(shell …) ──────────────────────────────────────────────────────────


def test_shell_calls_find_each_call_and_its_line() -> None:
    text = (
        "A := $(shell git ls-files '*.txt')\n"
        "# B := $(shell in a comment)\n"
        "C := ${shell echo $(X) }\n"
        "D := $(patsubst %,x/%,$(shell find . -name '*.sh'))\n"
        "E := $(shell never closes\n"
    )
    assert trace_faults.shell_calls(text) == [
        trace_model.ShellCall(1, "git ls-files '*.txt'"),
        trace_model.ShellCall(3, "echo $(X) "),
        trace_model.ShellCall(4, "find . -name '*.sh'"),
    ]


@pytest.mark.parametrize(
    ("body", "target"),
    [
        (
            "git -C $(REPO_ROOT) ls-files -z",
            ("git", ("-C", "ls-files", "-z")),
        ),
        (
            "find $(DIR) -name '*.json' 2>/dev/null | grep -v x",
            ("find", ("-name", "*.json")),
        ),
        ("grep '^v' f | awk '{print $$2}'", ("grep", ("^v", "f"))),
        ("$(TOOL) --list", None),
        ("cd $(DIR) && git ls-files", ("git", ("ls-files",))),
    ],
)
def test_fault_target(body: str, target: tuple | None) -> None:
    assert trace_faults.fault_target(body) == target


@given(st.text())
def test_shell_calls_never_crash_and_return_substrings(text: str) -> None:
    for call in trace_faults.shell_calls(text):
        assert call.body in text
        assert 1 <= call.line <= text.count("\n") + 1


@given(st.text(max_size=200))
def test_fault_target_never_crashes(body: str) -> None:
    target = trace_faults.fault_target(body)
    assert target is None or isinstance(target[0], str)


def test_two_calls_of_one_command_fail_together_and_are_reported_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    makefile = f"""\
UNUSED = $(shell git ls-files '*.txt')
FILES := $(shell git ls-files '*.txt')
check:
{TAB}@echo linting $(FILES)
"""
    repo = write_test_repo(
        tmp_path,
        {
            ".circleci/config.yml": circleci_config("make check"),
            "Makefile": makefile,
            "a.txt": "x\n",
        },
    )
    trace_cli.main(["--repo", str(repo), "--format", "json"])
    found = json.loads(capsys.readouterr().out)
    assert [(f["path"], f["line"], f["kind"]) for f in found] == [
        ("Makefile", 1, "vacuous-on-failure")
    ]
    assert "fail at Makefile:2 too" in found[0]["message"]


def test_a_shell_call_whose_failure_stops_make_is_not_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    makefile = f"""\
FILES := $(shell git ls-files '*.txt')
$(if $(FILES),,$(error no files to lint))
check:
{TAB}@echo linting $(FILES)
"""
    repo = write_test_repo(
        tmp_path,
        {
            ".circleci/config.yml": MAKE_CHECK_CONFIG.replace(
                "pip install uv", "pip install uv==0.9.0"
            ),
            "Makefile": makefile,
            "a.txt": "x\n",
        },
    )
    rc = trace_cli.main(["--repo", str(repo)])
    out = capsys.readouterr()
    assert (rc, out.out) == (0, "")
    assert "0 finding(s)" in out.err
