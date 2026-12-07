"""Example tests for `trace_findings`, which reports the defects of each step and recipe.

Each test builds a small repository in a temporary directory, runs the real
GNU make against it, and reads the findings that `main` prints.
"""

import json
from pathlib import Path

import pytest

from ci_truth_serum.trace_ci import trace_cli
from tests._helpers import TAB, circleci_config, write_test_repo


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {"Makefile": f".ONESHELL:\ncheck:\n{TAB}false\n{TAB}echo ok\n"},
            [("Makefile", 3, "lost-status-sequence")],
            id="one shell runs a .ONESHELL recipe",
        ),
        pytest.param(
            {"Makefile": f".ONESHELL:\ncheck:\n{TAB}! {{ false; }}\n{TAB}echo ok\n"},
            [],
            id="a negated group, like a negated command, loses no status",
        ),
        pytest.param(
            {"Makefile": ".RECIPEPREFIX := >\ncheck:\n>-false\n"},
            [("Makefile", 3, "ignored-error")],
            id="a custom recipe prefix",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}@echo 'x; y | z'; $(MAKE) -C sub lint\n{TAB}a | b\n",
                "sub/Makefile": f"lint:\n{TAB}@true\n",
            },
            [("Makefile", 2, "untraced")],
            id="the output of a $(MAKE) line is not read as commands",
        ),
        pytest.param(
            {"Makefile": f"check:\n{TAB}@echo '# trace-ci-ok: x'\n{TAB}-false\n"},
            [("Makefile", 3, "ignored-error")],
            id="a marker in a string accepts nothing",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config(
                    'make "$T"\n    - run:\n        name: "# trace-ci-ok: no"\n        command: make $T'
                ),
                "Makefile": f"check:\n{TAB}@true\n",
            },
            [
                (".circleci/config.yml", 8, "untraced"),
                (".circleci/config.yml", 11, "untraced"),
                # No call that trace-ci can trace reaches the root makefile.
                ("Makefile", 1, "uncovered"),
            ],
            id="a marker in a YAML value accepts nothing",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config(
                    "make $T  # trace-ci-ok: CI sets the target"
                ),
                "Makefile": f"check:\n{TAB}@true\n",
            },
            [("Makefile", 1, "uncovered")],
            id="a marker in a YAML comment accepts the finding",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) -C sub check\n",
                "sub/Makefile": f"check:\n{TAB}-false\n",
                "other/Makefile": f"build:\n{TAB}@true\n",
                "other/check/x": "",
            },
            [("sub/Makefile", 2, "ignored-error")],
            id="a sub-make reaches its directory, and a directory is no goal",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config("make -f sub/Makefile check"),
                "Makefile": f"check:\n{TAB}@true\n",
                "sub/Makefile": f"check:\n{TAB}@true\n",
            },
            [("Makefile", 1, "uncovered")],
            id="make -f reaches the makefile's directory and not its own",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) -C pkg check\n",
                "pkg/Makefile": "include ../mk/common.mk\n",
                "mk/common.mk": f"check:\n{TAB}@true\n",
            },
            [],
            id="a sub-make whose recipes come from an included file reaches its directory",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) -C pkg -f ../other/Makefile check\n",
                "pkg/Makefile": f"check:\n{TAB}@true\n",
                "other/Makefile": "include ../mk/common.mk\n",
                "mk/common.mk": f"check:\n{TAB}@true\n",
            },
            [("pkg/Makefile", 1, "uncovered")],
            id="a sub-make reads its -f in its -C directory and not its own makefile",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}env FOO=1 $(MAKE) -C pkg -f ../mk/common.mk check\n",
                "pkg/Makefile": f"check:\n{TAB}@true\n",
                "mk/common.mk": f"check:\n{TAB}@true\n",
            },
            [("pkg/Makefile", 1, "uncovered")],
            id="a sub-make behind a wrapper reads its -f and not its own makefile",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) -C pkg check\n",
                "pkg/Makefile": "check:\n",
            },
            [],
            id="a sub-make that prints no command reaches its directory",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}env -C a $(MAKE) -f ../mk/x.mk check && $(MAKE) -C b check\n",
                "a/Makefile": f"check:\n{TAB}@true\n",
                "b/Makefile": f"check:\n{TAB}@true\n",
                "mk/x.mk": f"check:\n{TAB}@true\n",
            },
            [("a/Makefile", 1, "uncovered")],
            id="a sub-make whose make command is not found takes no other make's -f",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) --version >/dev/null && $(MAKE) -C sub -f ../x.mk check\n",
                "sub/Makefile": "check:\n",
                "x.mk": "check:\n",
            },
            [("sub/Makefile", 1, "uncovered")],
            id="a make that starts no sub-make gives its options to no sub-make",
        ),
        # trace-ci cannot tell which branch ran, so it credits neither.
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}if false; then $(MAKE) -C sub -f ../m/Makefile check; else $(MAKE) -C sub check; fi\n",
                "sub/Makefile": "check:\n",
                "m/Makefile": "check:\n",
            },
            [("m/Makefile", 1, "uncovered"), ("sub/Makefile", 1, "uncovered")],
            id="a make word that a branch skips is not credited",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}(cd sub && $(MAKE) -f ../m/Makefile check) || $(MAKE) -C sub check\n",
                "sub/Makefile": "check:\n",
                "m/Makefile": "check:\n",
            },
            [("m/Makefile", 1, "uncovered"), ("sub/Makefile", 1, "uncovered")],
            id="a make word after a cd is not credited, nor the make words with it",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config(
                    "make check", "    environment:\n      MODE: ci\n"
                ),
                "Makefile": f"ifeq ($(MODE),ci)\ncheck:\n{TAB}a | b\nelse\ncheck:\n{TAB}@true\nendif\n",
            },
            [("Makefile", 3, "lost-status-pipe")],
            id="the job environment reaches make",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config("MODE=ci make check"),
                "Makefile": f"ifeq ($(MODE),ci)\ncheck:\n{TAB}a | b\nendif\n",
            },
            [("Makefile", 3, "lost-status-pipe")],
            id="a variable before make reaches make",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config("make -s check"),
                "Makefile": f"check:\n{TAB}cd sub && $(MAKE) lint\n",
                "sub/Makefile": f"lint:\n{TAB}-false\n",
            },
            [("sub/Makefile", 2, "ignored-error")],
            id="make -s still shows the sub-make directories",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config("make -sC sub check"),
                "sub/Makefile": f"check:\n{TAB}-false\n",
            },
            [("sub/Makefile", 2, "ignored-error")],
            id="grouped short options",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config("make -j4 check"),
                # In parallel, sb enters before sa prints, and sa leaves first.
                "Makefile": f"check: a b\na:\n{TAB}$(MAKE) -C sa check\nb:\n{TAB}sleep 0.1 && $(MAKE) -C sb check\n",
                "sa/Makefile": f"$(shell sleep 0.3)\ncheck:\n{TAB}false; true\n",
                "sb/Makefile": f"$(shell sleep 0.6)\ncheck:\n{TAB}a | b\n",
            },
            [
                ("sa/Makefile", 3, "lost-status-sequence"),
                ("sb/Makefile", 3, "lost-status-pipe"),
            ],
            id="parallel sub-makes are traced one at a time",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) -j4 inner\ninner: a b\na:\n{TAB}$(MAKE) -C sa check\nb:\n{TAB}sleep 0.1 && $(MAKE) -C sb check\n",
                "sa/Makefile": f"$(shell sleep 0.3)\ncheck:\n{TAB}false; true\n",
                "sb/Makefile": f"$(shell sleep 0.6)\ncheck:\n{TAB}a | b\n",
            },
            [
                ("sa/Makefile", 3, "lost-status-sequence"),
                ("sb/Makefile", 3, "lost-status-pipe"),
            ],
            id="a recipe's own -j runs one job at a time too",
        ),
        pytest.param(
            {
                "Makefile": f"define CHECKS\na | b\nfalse; true\nendef\ncheck: lint\n{TAB}@true\nlint:\n{TAB}$(CHECKS)\n"
            },
            [
                ("Makefile", 8, "lost-status-pipe"),
                ("Makefile", 8, "lost-status-sequence"),
            ],
            id="a canned recipe that another rule follows is checked",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config("make -j4 -O check"),
                "Makefile": f"check: a b\na:\n{TAB}echo a\nb:\n{TAB}$(MAKE) -C sub check\n{TAB}false; true\n",
                "sub/Makefile": f"check: x\n{TAB}a | b\nx:\n{TAB}-echo x\n",
            },
            [
                ("Makefile", 6, "lost-status-sequence"),
                ("sub/Makefile", 2, "lost-status-pipe"),
                ("sub/Makefile", 4, "ignored-error"),
            ],
            id="output sync from the command line",
        ),
        pytest.param(
            {
                "Makefile": f"MAKEFLAGS += -j4 --output-sync=target\ncheck: a b\na:\n{TAB}false; true\nb:\n{TAB}$(MAKE) -C sub check\n",
                "sub/Makefile": f"MAKEFLAGS += -Otarget\ncheck: x\n{TAB}a | b\nx:\n{TAB}-echo x\n",
            },
            [
                ("Makefile", 4, "lost-status-sequence"),
                ("sub/Makefile", 3, "lost-status-pipe"),
                ("sub/Makefile", 5, "ignored-error"),
            ],
            id="output sync from the makefiles",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config("make -j4 -O check"),
                "Makefile": f"check:\n{TAB}$(MAKE) -C sub check\n",
                "sub/Makefile": f"check:\n{TAB}$(MAKE) -C deep check\n{TAB}false; true\n",
                "sub/deep/Makefile": f"check:\n{TAB}@true\n",
            },
            [("sub/Makefile", 3, "lost-status-sequence")],
            id="output sync from the command line, through a sub-make's $(MAKE)",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config("make -j8 check"),
                "Makefile": f"MAKEFLAGS += -Otarget\ncheck:\n{TAB}$(MAKE) -C sub check\n{TAB}$(MAKE) -C sub check\n{TAB}false; true\n",
                "sub/Makefile": f"check:\n{TAB}a | b\n",
            },
            [
                ("Makefile", 5, "lost-status-sequence"),
                ("sub/Makefile", 2, "lost-status-pipe"),
            ],
            id="output sync with one job, and two sub-makes in one directory",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config("make -j4 -O check"),
                "Makefile": f"check:\n{TAB}$(MAKE) -C sub -f ci.mk V=1 lint && $(MAKE) -C one lint\n",
                "one/Makefile": f"lint:\n{TAB}@true\n",
                "sub/ci.mk": "ifneq ($(MAKECMDGOALS),lint)\n$(error run lint)\nendif\n"
                f"SHELL := /bin/bash\n.SHELLFLAGS := -eo pipefail -c\nlint:\n{TAB}a | b\n",
            },
            [],
            id="output sync, and the first of two sub-makes on a line",
        ),
        pytest.param(
            {
                "Makefile": f"MAKEFLAGS += -Otarget\ncheck:\n{TAB}$(MAKE) -C sub check\n",
                "sub/Makefile": f"MAKEFLAGS += -j4\ncheck:\n{TAB}$(MAKE) -C deep check\n{TAB}false; true\n",
                "sub/deep/Makefile": f"check:\n{TAB}@true\n",
            },
            [
                (".circleci/config.yml", 8, "untraced"),
                ("sub/Makefile", 1, "uncovered"),
                ("sub/deep/Makefile", 1, "uncovered"),
            ],
            id="a sub-make that syncs its jobs and prints a $(MAKE) line between them",
        ),
        pytest.param(
            {"Makefile": f"check:\n{TAB}make --version\n{TAB}make -v\n{TAB}gmake -h\n"},
            [],
            id="a recipe that asks make for its version",
        ),
        pytest.param(
            {
                "Makefile": f"check: lint\n{TAB}$(info === a | b ===)\n{TAB}echo check\nlint:\n{TAB}$(EMPTY)\n{TAB}echo lint\n"
            },
            [("Makefile", 5, "untraced")],
            id="the $(info) text of the next rule, with counts that match",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}make -C sub check\n{TAB}cd sub && make check\n",
                "sub/Makefile": f"check:\n{TAB}false; true\n",
            },
            [
                ("Makefile", 2, "untraced"),
                ("Makefile", 3, "untraced"),
                ("sub/Makefile", 1, "uncovered"),
            ],
            id="a recipe that runs make by name",
        ),
        pytest.param(
            {
                "Makefile": f"MK = $(MAKE)\ncheck:\n{TAB}$(MK) -C sub check\n",
                "sub/Makefile": f"check:\n{TAB}-false\n",
            },
            [("Makefile", 3, "untraced"), ("sub/Makefile", 1, "uncovered")],
            id="a dry run does not run a make that a variable names",
        ),
        pytest.param(
            {
                "Makefile": f"check: lint\n{TAB}$(info checking now)\n{TAB}echo check\nlint:\n{TAB}echo a\n{TAB}curl x | sh; true\n",
            },
            [("Makefile", 5, "untraced")],
            id="the $(info) text of the next rule",
        ),
        pytest.param(
            {
                "Makefile": f"check: lint\n{TAB}echo $$(info x) a\n{TAB}echo check\nlint:\n{TAB}echo a\n{TAB}curl x | sh; true\n",
            },
            [
                ("Makefile", 6, "lint"),
                ("Makefile", 6, "lost-status-pipe"),
                ("Makefile", 6, "lost-status-sequence"),
            ],
            id="a $$(info) is shell text, so the next rule is checked",
        ),
        # A known limit: trace-ci finds only a literal `$(info`, so the text of
        # an indirect call comes out as one more command of the next rule.
        pytest.param(
            {
                "Makefile": f"say = $(info $1)\ncheck: lint\n{TAB}$(call say,checking now)\n{TAB}echo check\nlint:\n{TAB}echo a\n{TAB}curl x | sh; true\n",
            },
            [
                ("Makefile", 6, "lint"),
                ("Makefile", 6, "lost-status-pipe"),
                ("Makefile", 6, "lost-status-sequence"),
            ],
            id="an indirect $(info) call is read as a command of the next rule",
        ),
        pytest.param(
            {"Makefile": f"check:\n{TAB}echo a\n{TAB}\n{TAB}false; true\n"},
            [("Makefile", 4, "lost-status-sequence")],
            id="a recipe line with only a tab",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config(
                    '|\n        echo "# trace-ci-ok: a string"\n        false; true',
                    "    shell: /bin/sh\n",
                ),
            },
            [(".circleci/config.yml", 11, "lost-status-sequence")],
            id="a marker in a run string accepts nothing",
        ),
        pytest.param(
            {
                ".circleci/config.yml": circleci_config(
                    "a | b", "    shell: powershell.exe -ExecutionPolicy Bypass\n"
                ),
            },
            [],
            id="a PowerShell step is not read as POSIX shell",
        ),
    ],
)
def test_end_to_end_cases(
    files: dict[str, str],
    expected: list[tuple],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = write_test_repo(
        tmp_path, {".circleci/config.yml": circleci_config("make check"), **files}
    )
    trace_cli.main(["--repo", str(repo), "--format", "json", "--no-fault-injection"])
    found = [
        (f["path"], f["line"], f["kind"]) for f in json.loads(capsys.readouterr().out)
    ]
    assert found == expected


@pytest.mark.parametrize(
    ("command", "says"),
    [
        ("make check", "no CI step runs make in this directory"),
        (
            "make check; docker run img make check",
            "and 1 `untraced` finding shows make work",
        ),
        (
            "|\n        make check\n        docker run img make check\n        ssh host make check",
            "and 2 `untraced` findings show make work",
        ),
        # The user accepted the untraced call, so it does not count.
        (
            "make check; docker run img make check  # trace-ci-ok: runs elsewhere",
            "no CI step runs make in this directory",
        ),
    ],
)
def test_an_uncovered_makefile_names_the_calls_that_were_not_traced(
    command: str, says: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = write_test_repo(
        tmp_path,
        {
            ".circleci/config.yml": circleci_config(command),
            "Makefile": f"check:\n{TAB}@true\n",
            "sub/Makefile": f"check:\n{TAB}@true\n",
        },
    )
    trace_cli.main(["--repo", str(repo), "--format", "json", "--no-fault-injection"])
    [uncovered] = [
        f for f in json.loads(capsys.readouterr().out) if f["kind"] == "uncovered"
    ]
    assert says in uncovered["message"]
