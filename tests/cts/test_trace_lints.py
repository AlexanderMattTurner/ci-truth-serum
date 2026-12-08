"""Example tests for `trace_lints`, which runs the content lints over what CI runs.

Each test builds a small repository in a temporary directory, runs the real
GNU make against it, and reads the findings that `main` prints.
"""

import json
from pathlib import Path

import pytest

from ci_truth_serum.trace_ci import trace_cli
from tests._helpers import MAKE_CHECK_CONFIG, VACUOUS_MAKEFILE, write_test_repo


def test_the_annotation_accepts_a_finding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    makefile = VACUOUS_MAKEFILE.replace(
        "FILES := $(shell git ls-files '*.txt')",
        "# trace-ci-ok: an empty list is a real empty list here\n"
        "FILES := $(shell git ls-files '*.txt')",
    )
    repo = write_test_repo(
        tmp_path,
        {
            ".circleci/config.yml": MAKE_CHECK_CONFIG,
            "Makefile": makefile,
            "a.txt": "x\n",
        },
    )
    trace_cli.main(["--repo", str(repo), "--format", "json", "--no-fault-injection"])
    without_injection = {f["kind"] for f in json.loads(capsys.readouterr().out)}
    trace_cli.main(["--repo", str(repo), "--format", "json"])
    with_injection = {f["kind"] for f in json.loads(capsys.readouterr().out)}
    assert "vacuous-on-failure" not in with_injection
    assert with_injection == without_injection


def test_a_selection_with_no_content_lint_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = write_test_repo(
        tmp_path, {".circleci/config.yml": MAKE_CHECK_CONFIG, "Makefile": "check:\n"}
    )
    assert (
        trace_cli.main(["--repo", str(repo), "--select", "check:check-job-timeout"])
        == 2
    )
    assert "matches no lint" in capsys.readouterr().err
