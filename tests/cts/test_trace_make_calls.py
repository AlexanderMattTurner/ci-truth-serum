"""Example tests for `trace_make_calls`, which finds each `make` that a CI step starts."""

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ci_truth_serum.trace_ci import trace_make_calls, trace_model


def _step(command: str, shell: str = "/bin/bash") -> "trace_model.CiStep":
    lines = tuple(range(1, len(command.splitlines()) + 1))
    return trace_model.CiStep("c.yml", "j", shell, command, lines, "", True)


def test_make_calls_follow_a_plain_cd(tmp_path: Path) -> None:
    calls, untraced = trace_make_calls.make_calls(
        _step("cd apps/x\nmake check lint"), tmp_path
    )
    assert [(c.cwd, c.args, c.line) for c in calls] == [
        ((tmp_path / "apps/x").resolve(), ("check", "lint"), 2)
    ]
    assert untraced == []


@pytest.mark.parametrize(
    "command",
    ["make $(TARGET)", 'cd "$DIR"\nmake check', "cd -\nmake check"],
)
def test_make_calls_name_a_call_they_cannot_resolve(
    command: str, tmp_path: Path
) -> None:
    calls, untraced = trace_make_calls.make_calls(_step(command), tmp_path)
    assert calls == []
    assert untraced == [len(command.splitlines())]


@pytest.mark.parametrize(
    "command",
    [
        "make ${{ matrix.target }}",
        "make test-${{ matrix.py }}",
        "make '${{ matrix.target }}'",
        "make << parameters.target >>",
        "bash -c 'cd sub && make check'",
        'if [ -n "$CI" ]; then cd sub; fi; make check',
        "f() { cd sub; }; make check",
        "docker run img make check",
        "cd .. && make check",
        "make -C /tmp check",
        "docker run img sh -c 'make check'",
        "ssh host 'cd x && make check'",
        "nix develop -c make check",
        "env --chdir=sub make check",
        "env -C sub make check",
        "sudo -u ci bash -c 'make check'",
        "uv run --directory sub make check",
        "poetry -C sub run make check",
        "sudo -D sub make check",
        "env -iC sub make check",
        # An option that the table does not list can take the next word.
        "uv run --frobnicate lint make check",
        "sudo -D sub timeout 60 make check",
        # A login shell starts in the home directory of the user.
        "sudo -iu ci make check",
        "sudo --login make check",
        # `env -S` splits its value into the command.
        "env -S 'make check'",
        "env -iS'make check'",
        "env --split-string='timeout 60 make' check",
        'bash -c "command make check"',
        # The makefile comes from the input of the step.
        "gen-makefile | make -f - check",
        "make --file=- check <<'EOF'\ncheck: ; @:\nEOF",
    ],
)
def test_make_calls_name_a_call_they_cannot_place(command: str, tmp_path: Path) -> None:
    assert trace_make_calls.make_calls(_step(command), tmp_path) == ([], [1])


@pytest.mark.parametrize(
    ("command", "dirs"),
    [
        ("(cd docs && make html)\nmake check", ["docs", "."]),
        ("cd docs && make html\nmake check", ["docs", "docs"]),
        ("pushd sub\nmake check\npopd\nmake lint", ["sub", "."]),
        ("cd sub | cat\nmake check", ["."]),
        ("make -C sub check\nmake --directory=sub/x lint", ["sub", "sub/x"]),
        ("if true; then cd sub; make check; fi", ["sub"]),
        # A background command runs in a subshell, so its `cd` moves nothing.
        ("cd sub &\nmake check", ["."]),
        # A `cd` in one branch does not run on the path of another branch.
        (
            'if [ -n "$FULL" ]; then cd sub; make check; else make quick; fi',
            ["sub", "."],
        ),
        ("case $X in a) cd sub; make a;; b) make b;; esac", ["sub", "."]),
        # Make reads grouped short options as getopt does.
        ("make -sC sub check\nmake check -Csub -C x", ["sub", "sub/x"]),
        # `command` and `builtin` run the word after them.
        ("command cd sub\nmake check", ["sub"]),
        ("builtin cd sub && command -p make check", ["sub"]),
        ("command pushd sub\nmake check\nbuiltin popd\nmake lint", ["sub", "."]),
        ("command -v cd sub\nmake check", ["."]),
        # A backslash quotes a character, and bash removes it.
        ("\\cd sub && \\make check", ["sub"]),
        ("\\command cd sub\nmake check", ["sub"]),
    ],
)
def test_make_calls_keep_a_directory_change_in_its_own_shell(
    command: str, dirs: list[str], tmp_path: Path
) -> None:
    calls, untraced = trace_make_calls.make_calls(_step(command), tmp_path)
    assert [c.cwd for c in calls] == [(tmp_path / d).resolve() for d in dirs]
    assert untraced == []


@pytest.mark.parametrize(
    ("command", "args", "env"),
    [
        ("timeout 600 make check", ("check",), {}),
        ("env CI=1 make check", ("check",), {"CI": "1"}),
        ("MODE=ci make check", ("check",), {"MODE": "ci"}),
        ("uv run make -k check", ("-k", "check"), {}),
        ("make -j 4 check", ("--jobs=4", "check"), {}),
        ("timeout --signal=KILL 600 make check", ("check",), {}),
        ("timeout -s KILL 600 make check", ("check",), {}),
        ("sudo -u ci make check", ("check",), {}),
        ("uv run --with ruff make check", ("check",), {}),
        ("sudo timeout 60 env V=1 make check", ("check",), {"V": "1"}),
        ("sudo -Eu ci make check", ("check",), {}),
        # A `--` ends the options, so the word after it is the command.
        ("sudo -- make check", ("check",), {}),
        ("exec make check", ("check",), {}),
        ("uv run --only-group lint make check", ("check",), {}),
        ("uv run --index-url https://x/simple make check", ("check",), {}),
        ("uv run -C k=v --no-group dev make check", ("check",), {}),
        ("env - make check", ("check",), {}),
    ],
)
def test_make_calls_read_a_wrapper_and_the_variables_before_make(
    command: str, args: tuple, env: dict, tmp_path: Path
) -> None:
    calls, untraced = trace_make_calls.make_calls(_step(command), tmp_path)
    assert [(c.args, dict(c.env)) for c in calls] == [(args, env)]
    assert untraced == []


@pytest.mark.parametrize(
    "command",
    [
        "sudo apt-get install -y make",
        "sudo -E apt-get -y install make",
        "sudo -H yum -y install make",
        "uv pip install make",
        "sudo -D /tmp apt-get install make",
        # An option that the table lists as a flag takes no value, so the word
        # after it is the command, and that command is not make.
        "xvfb-run -a cargo make test",
        "/usr/bin/time -v cargo make ci",
        "sudo -E yarn make",
        "uv run --frozen cargo make ci",
        "sudo -- cargo make ci",
        "env -S 'cargo make ci'",
    ],
)
def test_a_make_package_name_is_not_a_call(command: str, tmp_path: Path) -> None:
    assert trace_make_calls.make_calls(_step(command), tmp_path) == ([], [])


@pytest.mark.parametrize(
    ("shell", "command", "dirs", "untraced"),
    [
        # `sh` can be dash, which has no `builtin`, `pushd` or `popd`.
        ("sh -e {0}", "builtin cd sub\nmake check", [], [2]),
        ("sh -e {0}", "pushd sub\nmake check", [], [2]),
        ("sh -e {0}", "cd sub\npushd x\npopd\nmake check", [], [4]),
        ("sh -e {0}", "builtin exec make check", [], [1]),
        ("sh -e {0}", "(builtin cd x)\nmake check", ["."], []),
        # `command` is POSIX.
        ("sh -e {0}", "command cd sub\nmake check", ["sub"], []),
        ("zsh {0}", "pushd sub\nmake check", ["sub"], []),
        ("/usr/bin/env bash -e {0}", "builtin cd sub\nmake check", ["sub"], []),
    ],
)
def test_make_calls_follow_a_bash_command_only_in_bash(
    shell: str, command: str, dirs: list[str], untraced: list[int], tmp_path: Path
) -> None:
    calls, lines = trace_make_calls.make_calls(_step(command, shell), tmp_path)
    assert ([c.cwd for c in calls], lines) == (
        [(tmp_path / d).resolve() for d in dirs],
        untraced,
    )


@pytest.mark.parametrize(
    "command",
    [
        "timeout 5 command make check",
        "env command make check",
        "sudo command make check",
        "exec command make check",
    ],
)
def test_a_wrapper_runs_no_shell_builtin(command: str, tmp_path: Path) -> None:
    """A wrapper runs a program named `command`, and a runner has none, so the
    make after it never runs."""
    assert trace_make_calls.make_calls(_step(command), tmp_path) == ([], [])


def test_a_make_word_inside_a_printed_message_is_not_a_call(tmp_path: Path) -> None:
    calls, untraced = trace_make_calls.make_calls(
        _step('echo "run make check"'), tmp_path
    )
    assert (calls, untraced) == ([], [])


CALL_WORDS = [
    "make",
    "check",
    "-C",
    "sub",
    "cd",
    "..",
    "x",
    "&&",
    ";",
    "|",
    "\n",
    "env",
    "V=1",
    "$DIR",
    "if a; then",
    "fi",
    "pushd",
    "popd",
]


@given(st.lists(st.sampled_from(CALL_WORDS), min_size=1, max_size=12).map(" ".join))
def test_make_calls_name_lines_of_the_step(command: str) -> None:
    """Each call, traced or not, is on a line of the step, and a traced call
    runs inside the checkout."""
    step = _step(command)
    repo = Path("/checkout")
    calls, untraced = trace_make_calls.make_calls(step, repo)
    assert {call.line for call in calls} | set(untraced) <= set(step.lines)
    assert all(call.cwd.is_relative_to(repo) for call in calls)
