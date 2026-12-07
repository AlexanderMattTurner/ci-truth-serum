"""Example tests for `trace_make`, which runs `make --dry-run --trace` and reads its output.

These tests run the real GNU make. GNU make and git must be on PATH: a suite
that skipped without them would report a green it did not earn.
"""

import os
import shutil
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ci_truth_serum.trace_ci import trace_make, trace_model, trace_shell
from tests._helpers import TAB


def test_gnu_make_and_git_are_present() -> None:
    """The end-to-end cases below need both. Fail here rather than skip."""
    assert shutil.which("git"), "git is not on PATH"
    assert trace_make.gnu_make()


# ── make trace ──────────────────────────────────────────────────────────

TRACED_MAKEFILE = f"""\
.PHONY: check
check:
#% a help comment between the header and the recipe
{TAB}@echo one
{TAB}if true; then \\
{TAB}  echo two; \\
{TAB}fi
{TAB}-echo three
"""


def test_trace_reads_no_makefile_from_its_own_input(tmp_path: Path) -> None:
    """A dry run must not read the input of trace-ci."""
    read, write = os.pipe()
    os.write(write, b"check:\n\techo from-stdin\n")
    os.close(write)
    saved = os.dup(0)
    os.dup2(read, 0)
    try:
        result = trace_make.make_trace(
            trace_make.gnu_make(), tmp_path, ["-f", "-", "check"]
        )
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(read)
    assert result.returncode != 0
    assert result.commands == ()
    assert "No rule to make target 'check'" in result.stderr


def test_trace_names_the_first_recipe_line_and_maps_each_command(
    tmp_path: Path,
) -> None:
    (tmp_path / "Makefile").write_text(TRACED_MAKEFILE, encoding="utf-8")
    result = trace_make.make_trace(trace_make.gnu_make(), tmp_path, ["check"])
    assert result.returncode == 0
    assert [(c.first_line, c.index, c.text) for c in result.commands] == [
        (4, 0, "echo one"),
        (4, 1, "if true; then \\\n  echo two; \\\nfi"),
        (4, 2, "echo three"),
    ]
    recipe = trace_make.recipe_lines(TRACED_MAKEFILE, 4)
    assert recipe == [
        trace_model.RecipeLine(4, 1, "@"),
        trace_model.RecipeLine(5, 3, ""),
        trace_model.RecipeLine(8, 1, "-"),
    ]


def test_recipe_lines_name_the_lines_a_dry_run_runs() -> None:
    text = (
        f"check:\n{TAB}+touch x\n{TAB}$(MAKE) -C sub\n{TAB}echo ${{MAKE}}\n{TAB}echo\n"
    )
    assert [r.runs for r in trace_make.recipe_lines(text, 2)] == [
        True,
        True,
        True,
        False,
    ]


def test_recipe_lines_read_a_custom_recipe_prefix() -> None:
    text = "check:\n>@one\n>-two\n"
    assert trace_make.recipe_lines(text, 2, ">") == [
        trace_model.RecipeLine(2, 1, "@"),
        trace_model.RecipeLine(3, 1, "-"),
    ]


def test_parse_trace_skips_the_commands_of_a_builtin_rule(tmp_path: Path) -> None:
    output = (
        "Makefile:3: target 'all' does not exist\n"
        "echo one\n"
        "<builtin>: update target 'prog' due to: prog.c\n"
        "cc prog.c -o prog\n"
    )
    commands, hidden, follows, _ = trace_make.parse_trace(output, tmp_path)
    assert [(c.first_line, c.text) for c in commands] == [(3, "echo one")]
    assert not hidden
    assert follows == ()


def test_parse_trace_names_the_rule_each_make_runs_next(tmp_path: Path) -> None:
    output = (
        "Makefile:5: target 'lint' does not exist\n"
        "echo a\n"
        "make[1]: Entering directory '/sub'\n"
        "Makefile:2: target 'x' does not exist\n"
        "make[1]: Leaving directory '/sub'\n"
        "checking now\n"
        "Makefile:2: update target 'check' due to: lint\n"
    )
    follows = trace_make.parse_trace(output, tmp_path).follows
    assert follows == (trace_model.Follow(0, (tmp_path / "Makefile").resolve(), 2),)


def test_parse_trace_records_the_directories_that_sub_makes_read(
    tmp_path: Path,
) -> None:
    mark = trace_make.LEVEL_MARK

    def sub_make(name: str) -> str:
        entered = tmp_path / name
        return (
            f"make[1]: Entering directory '{entered}'\n"
            f"{mark}1\n"
            f"make[1]: Leaving directory '{entered}'\n"
        )

    output = (
        f"{mark}0\n"
        "Makefile:2: target 'check' does not exist\n"
        "make -C a -f ../x.mk check; make -C b check\n"
        + sub_make("a")
        + sub_make("b")
        + "env -C c make check\n"
        + sub_make("c")
    )
    dirs = trace_make.parse_trace(output, tmp_path).sub_make_dirs
    assert {d.resolve() for d in dirs} == {
        tmp_path.resolve(),
        (tmp_path / "b").resolve(),
    }


@pytest.mark.parametrize(
    ("text", "entered", "expected"),
    [
        pytest.param(
            "env FOO=1 make -C pkg -f ../mk/x.mk check",
            "pkg",
            {"mk"},
            id="a wrapper hides no make word",
        ),
        pytest.param(
            "make -C a -C b check",
            "a/b",
            {"a/b"},
            id="each -C moves on from the one before",
        ),
        pytest.param(
            "make -C sub -f ../m/Makefile check && make -C b check",
            "sub",
            {"m"},
            id="a make word that starts in another directory is not the one",
        ),
        pytest.param(
            "make -C sub -f ../m1/Makefile check || make -C sub check",
            "sub",
            set(),
            id="two make words in the directory count only what both read",
        ),
        pytest.param(
            "make -C sub --version >/dev/null; make -C sub -f ../m/Makefile check",
            "sub",
            set(),
            id="a make word that starts no sub-make still can be the one",
        ),
        pytest.param(
            "env -C a make check; make -C b check",
            "b",
            set(),
            id="a make word that trace-ci cannot follow can be the one",
        ),
        pytest.param(
            "make -C $d check", "d", set(), id="a -C that is not plain leads nowhere"
        ),
        pytest.param(
            "cd pkg && make check",
            "pkg",
            set(),
            id="a cd before the make word is not followed",
        ),
        pytest.param(
            "(cd sub && make -f ../m/Makefile check) || make -C sub check",
            "sub",
            set(),
            id="a make word after a cd can be the one",
        ),
        pytest.param(
            "(command cd sub && make -f ../m/Makefile check) || make -C sub check",
            "sub",
            set(),
            id="a make word after a command cd can be the one",
        ),
        pytest.param(
            "builtin exec make -C sub check",
            "sub",
            set(),
            id="a make word after builtin can fail in the recipe shell",
        ),
        pytest.param(
            "make -C $d -f ../m/Makefile check || make -C sub check",
            "sub",
            set(),
            id="a make word whose -C is not plain can be the one",
        ),
        pytest.param(
            "make -C sub -f - check",
            "sub",
            set(),
            id="a makefile from standard input is in no directory",
        ),
        pytest.param(
            "make -C sub -f a.mk -f - check",
            "sub",
            {"sub"},
            id="standard input takes away no other -f",
        ),
        pytest.param(
            'make -C sub -f "$MK" check',
            "sub",
            set(),
            id="a -f that is not plain names no directory",
        ),
    ],
)
def test_sub_make_dirs(
    text: str, entered: str, expected: set[str], tmp_path: Path
) -> None:
    dirs = trace_make._sub_make_dirs(text, tmp_path, tmp_path / entered)
    assert {d.resolve() for d in dirs} == {(tmp_path / e).resolve() for e in expected}


WRAPPED = "env FOO=1 make -C pkg -f ../x.mk check && make lint"


@pytest.mark.parametrize(
    ("text", "n", "expected"),
    [
        pytest.param(
            WRAPPED, 0, (("V=1", "--file=../x.mk"), ("check",)), id="the first"
        ),
        pytest.param(
            WRAPPED, 5, (("V=1",), ("lint",)), id="N past the last reads the last"
        ),
        pytest.param(
            "env -C pkg make check",
            0,
            (("V=1",), ()),
            id="a make word that trace-ci cannot follow gives no options",
        ),
    ],
)
def test_sub_make_args(
    text: str, n: int, expected: tuple[tuple[str, ...], tuple[str, ...]]
) -> None:
    assert trace_make._sub_make_args(text, n, ("-k", "V=1")) == expected


def test_recipe_lines_skip_a_line_that_prints_nothing() -> None:
    text = f"check:\n{TAB}echo a\n{TAB}\n{TAB}@ \n{TAB}false; true\n"
    assert trace_make.recipe_lines(text, 2) == [
        trace_model.RecipeLine(2, 1, ""),
        trace_model.RecipeLine(5, 1, ""),
    ]


def test_recipe_lines_step_over_a_conditional() -> None:
    text = f"check:\n{TAB}one\nifdef CI\n{TAB}two\nelse\n{TAB}-three\nendif\nother:\n{TAB}x\n"
    assert trace_make.recipe_lines(text, 2) == [
        trace_model.RecipeLine(2, 1, ""),
        trace_model.RecipeLine(4, 1, ""),
        trace_model.RecipeLine(6, 1, "-"),
    ]


def test_make_shell_reads_the_values_the_makefile_sets(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text(
        "SHELL := /bin/bash\n.SHELLFLAGS := -eo pipefail -c\nall:\n\t@true\n",
        encoding="utf-8",
    )
    shell = trace_make.make_shell(trace_make.gnu_make(), tmp_path)
    assert shell == trace_make.MakeShell("/bin/bash", "-eo pipefail -c", False)
    assert trace_shell.shell_options(shell.shell, shell.flags) == (
        "/bin/bash",
        ["-eo", "pipefail"],
        True,
        True,
    )


def test_make_shell_expands_a_deferred_value_and_reads_the_named_makefile(
    tmp_path: Path,
) -> None:
    (tmp_path / "Makefile").write_text(
        "BASH_PATH := /bin/bash\nSHELL = $(BASH_PATH)\nall:\n\t@true\n",
        encoding="utf-8",
    )
    (tmp_path / "ci.mk").write_text(
        "SHELL := /bin/bash\n.SHELLFLAGS := -eo pipefail -c\n.ONESHELL:\ncheck:\n\t@true\n",
        encoding="utf-8",
    )
    make = trace_make.gnu_make()
    assert trace_make.make_shell(make, tmp_path) == trace_make.MakeShell(
        "/bin/bash", "-c", False
    )
    assert trace_make.make_shell(
        make, tmp_path, ["-f", "ci.mk"]
    ) == trace_make.MakeShell("/bin/bash", "-eo pipefail -c", True)


def test_make_shell_sets_the_goals_a_makefile_tests(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text(
        "ifneq ($(MAKECMDGOALS),check)\n$(error run make check)\nendif\n"
        "SHELL := /bin/bash\ncheck:\n\t@true\n",
        encoding="utf-8",
    )
    make = trace_make.gnu_make()
    assert trace_make.make_shell(make, tmp_path, (), ("check",)).shell == "/bin/bash"
    with pytest.raises(trace_model.TraceError, match="run make check"):
        trace_make.make_shell(make, tmp_path)


RECIPE_WORDS = [
    "\t",
    "a",
    "@",
    "-",
    "+",
    "\\",
    "\n",
    "#",
    "ifdef X",
    "endif",
    " ",
    "x:",
    "$(MAKE)",
]


@given(
    st.lists(st.sampled_from(RECIPE_WORDS), max_size=20).map("".join),
    st.integers(min_value=1, max_value=4),
)
def test_recipe_lines_stay_inside_the_makefile(text: str, first_line: int) -> None:
    """Each recipe line starts at or after FIRST_LINE, ends inside TEXT, and
    comes after the line before it."""
    end = 0
    for line in trace_make.recipe_lines(text, first_line):
        assert line.start >= max(first_line, end + 1)
        end = line.start + line.count - 1
        assert end <= len(text.splitlines())
        assert set(line.prefix) <= set("@+-")
