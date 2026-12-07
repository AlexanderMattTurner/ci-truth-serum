"""End-to-end tests for `trace_cli`, the `trace-ci` command.

Each test builds a small repository in a temporary directory, runs the real
GNU make against it, and reads the findings that `main` prints.
"""

import json
from pathlib import Path

import pytest

from ci_truth_serum.trace_ci import trace_cli
from tests._helpers import (
    MAKE_CHECK_CONFIG,
    TAB,
    VACUOUS_MAKEFILE,
    circleci_config,
    write_test_repo,
)


def test_end_to_end_reports_each_defect_at_its_source_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = write_test_repo(
        tmp_path,
        {
            ".circleci/config.yml": MAKE_CHECK_CONFIG,
            "Makefile": VACUOUS_MAKEFILE,
            "a.txt": "x\n",
            "other/Makefile": f"check:\n{TAB}@true\n",
            "accepted/Makefile": f"# trace-ci-ok: run by hand before a release\ncheck:\n{TAB}@true\n",
            "nogoal/Makefile": f"build:\n{TAB}@true\n",
        },
    )
    rc = trace_cli.main(["--repo", str(repo), "--format", "json"])
    out = capsys.readouterr()
    findings = [(f["path"], f["line"], f["kind"]) for f in json.loads(out.out)]
    assert rc == 1
    assert findings == [
        (".circleci/config.yml", 9, "lint"),
        ("Makefile", 1, "vacuous-on-failure"),
        ("Makefile", 4, "ignored-error"),
        ("Makefile", 5, "lost-status-pipe"),
        ("other/Makefile", 1, "uncovered"),
    ]
    message = {f["kind"]: f["message"] for f in json.loads(out.out)}
    assert "install command names no version" in message["lint"]
    assert "1 fewer arguments" in message["vacuous-on-failure"]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) -C sub lint\n{TAB}-echo after\n",
                "sub/Makefile": f"lint:\n{TAB}echo one\n{TAB}echo two\n",
            },
            [("Makefile", 3, "ignored-error")],
            id="a sub-make does not take the parent's later lines",
        ),
        pytest.param(
            {
                "Makefile": f"EMPTY :=\ncheck:\n{TAB}$(EMPTY)\n{TAB}producer | consumer\n{TAB}-false\n"
            },
            [("Makefile", 3, "lost-status-pipe"), ("Makefile", 5, "ignored-error")],
            id="an empty line moves the findings to the first recipe line",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) -C sub -f ci.mk V=1 lint\n",
                "sub/ci.mk": "ifneq ($(MAKECMDGOALS),lint)\n$(error run lint)\nendif\n"
                f"SHELL := /bin/bash\n.SHELLFLAGS := -eo pipefail -c\nlint:\n{TAB}a | b\n",
            },
            [],
            id="a sub-make's shell is read with its own options and goals",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) -C one lint && $(MAKE) -C sub -f ci.mk V=1 lint\n",
                "one/Makefile": f"lint:\n{TAB}@true\n",
                "sub/ci.mk": "ifneq ($(MAKECMDGOALS),lint)\n$(error run lint)\nendif\n"
                f"SHELL := /bin/bash\n.SHELLFLAGS := -eo pipefail -c\nlint:\n{TAB}a | b\n",
            },
            [],
            id="the second sub-make of a line is read with its own options",
        ),
        pytest.param(
            {
                "Makefile": f"check:\n{TAB}$(MAKE) --no-print-directory -C sub lint\n",
                "sub/Makefile": f"lint:\n{TAB}-a | b\n",
            },
            [(".circleci/config.yml", 10, "untraced")],
            id="a sub-make that hides its directory is not traced",
        ),
    ],
)
def test_end_to_end_maps_recipe_lines_that_make_does_not_print_one_to_one(
    files: dict[str, str],
    expected: list[tuple],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = MAKE_CHECK_CONFIG.replace("pip install uv", "pip install uv==0.9.0")
    repo = write_test_repo(tmp_path, {".circleci/config.yml": config, **files})
    trace_cli.main(["--repo", str(repo), "--format", "json", "--goal", ""])
    found = [
        (f["path"], f["line"], f["kind"]) for f in json.loads(capsys.readouterr().out)
    ]
    assert found == expected


EXECUTOR_CONFIG = """\
version: 2.1
executors:
  py:
    docker:
      - image: python:3.12
    shell: /bin/sh
    environment:
      MODE: ci
jobs:
  test:
    executor: py
    steps:
      - checkout
      - run: |
          a | b
          make check
"""


def test_a_circleci_job_reads_its_executor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = write_test_repo(
        tmp_path,
        {
            ".circleci/config.yml": EXECUTOR_CONFIG,
            "Makefile": f"ifeq ($(MODE),ci)\ncheck:\n{TAB}false; true\nendif\n",
        },
    )
    trace_cli.main(["--repo", str(repo), "--format", "json", "--no-fault-injection"])
    found = [
        (f["path"], f["line"], f["kind"]) for f in json.loads(capsys.readouterr().out)
    ]
    assert found == [
        (".circleci/config.yml", 5, "lint"),
        (".circleci/config.yml", 15, "lost-status-pipe"),
        (".circleci/config.yml", 15, "lost-status-sequence"),
        ("Makefile", 3, "lost-status-sequence"),
    ]


WINDOWS_CONFIG = """\
version: 2.1
orbs:
  win: circleci/windows@5.0
jobs:
  test:
    executor: win/default
    steps:
      - checkout
      - run: $env:Path += ";C:\\tools"
"""


def test_a_windows_orb_job_runs_powershell_and_names_its_executor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = write_test_repo(tmp_path, {".circleci/config.yml": WINDOWS_CONFIG})
    trace_cli.main(["--repo", str(repo), "--format", "json", "--no-fault-injection"])
    out, err = capsys.readouterr()
    assert json.loads(out) == []
    assert "job 'test' runs on the executor 'win/default'" in err
    assert "do not read the steps that run in powershell.exe" in err


GITHUB_WORKFLOW = """\
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    container: python:3.12
    steps:
    - uses: actions/checkout@v4
    - uses: ./.github/actions/check
    - run: Write-Output ok
      shell: pwsh
"""


def test_a_workflow_runs_make_through_a_composite_action(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = write_test_repo(
        tmp_path,
        {
            ".circleci/config.yml": circleci_config("true"),
            ".github/workflows/ci.yml": GITHUB_WORKFLOW,
            ".github/actions/check/action.yml": "runs:\n  using: composite\n"
            "  steps:\n  - run: make check\n    shell: bash\n",
            "Makefile": f"check:\n{TAB}-false\n",
        },
    )
    trace_cli.main(["--repo", str(repo), "--format", "json", "--no-fault-injection"])
    out, err = capsys.readouterr()
    assert [(f["path"], f["line"], f["kind"]) for f in json.loads(out)] == [
        (".github/workflows/ci.yml", 5, "lint"),
        ("Makefile", 2, "ignored-error"),
    ]
    assert "do not read the steps that run in pwsh" in err


def test_a_repo_with_no_followed_ci_file_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = write_test_repo(
        tmp_path,
        {".gitlab-ci.yml": "test:\n  script: make check\n", "Makefile": "check:\n"},
    )
    assert trace_cli.main(["--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "gitlab-ci (.gitlab-ci.yml)" in err
    assert "nothing to trace" in err
