"""Example tests for `trace_readers`, which finds the CI files and reads the steps of each job."""

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ci_truth_serum.trace_ci import trace_model, trace_readers

# ── discover ────────────────────────────────────────────────────────────


def test_discover_classifies_ci_files_by_path() -> None:
    found = trace_readers.discover(
        [
            ".circleci/config.yml",
            "nested/.circleci/config.yml",
            ".github/workflows/ci.yaml",
            ".github/workflows/sub/not-a-workflow.yml",
            ".gitlab-ci.yml",
            "Makefile",
            "mk/common.mk",
            "apps/x/Dockerfile",
            "Jenkinsfile",
            "README.md",
        ]
    )
    assert found == {
        "circleci": [".circleci/config.yml", "nested/.circleci/config.yml"],
        "github-actions": [".github/workflows/ci.yaml"],
        "gitlab-ci": [".gitlab-ci.yml"],
        "make": ["Makefile", "mk/common.mk"],
        "dockerfile": ["apps/x/Dockerfile"],
        "jenkins": ["Jenkinsfile"],
    }


# ── CI steps ────────────────────────────────────────────────────────────

CIRCLECI = """\
version: 2.1
jobs:
  test:
    docker:
    - image: cimg/python:3.12
    steps:
    - checkout
    - run:
        name: two lines
        command: |
          cd apps/x
          make check
    - run: echo plain
  other:
    shell: /bin/sh
    working_directory: ~/project/sub
    steps:
    - run: make lint
"""


def test_circleci_steps_keep_the_source_line_of_each_command_line() -> None:
    steps, images = trace_readers.circleci_steps(CIRCLECI, "c.yml", Path(), [])
    assert [(s.job, s.shell, s.lines, s.working_directory) for s in steps] == [
        ("test", trace_readers.CIRCLECI_DEFAULT_SHELL, (11, 12), ""),
        ("test", trace_readers.CIRCLECI_DEFAULT_SHELL, (13,), ""),
        ("other", "/bin/sh", (18,), "sub"),
    ]
    assert images == [trace_model.Image("c.yml", "test", "cimg/python:3.12", 5)]


def test_circleci_merge_keys_and_a_relative_step_directory() -> None:
    text = """\
defaults: &defaults
  working_directory: ~/project/app
  docker:
  - image: cimg/python:3.12
jobs:
  test:
    <<: *defaults
    steps:
    - run: make check
    - run:
        command: make lint
        working_directory: sub
"""
    steps, images = trace_readers.circleci_steps(text, "c.yml", Path(), [])
    assert [s.working_directory for s in steps] == ["app", "app/sub"]
    assert images == [trace_model.Image("c.yml", "test", "cimg/python:3.12", 4)]


@pytest.mark.parametrize(
    ("job", "dirs"),
    [
        pytest.param(
            "    working_directory: ~/repo\n    steps:\n    - checkout\n"
            "    - run: make\n    - run:\n        command: make\n"
            "        working_directory: ~/repo/sub\n",
            ["", "sub"],
            id="the checkout goes to the job's directory",
        ),
        pytest.param(
            "    working_directory: ~/w\n    steps:\n    - checkout:\n"
            "        path: code\n    - run:\n        command: make\n"
            "        working_directory: code/app\n",
            ["app"],
            id="a checkout path is read from the job's directory",
        ),
        pytest.param(
            "    steps:\n    - checkout\n    - run:\n        command: make\n"
            "        working_directory: /tmp/x\n    - run:\n        command: make\n"
            "        working_directory: $HOME/x\n    - run:\n        command: make\n"
            "        working_directory: ..\n",
            [None, None, None],
            id="a directory outside the checkout or with an expansion is unknown",
        ),
        pytest.param(
            "    working_directory: rel\n    steps:\n    - run: make\n",
            [None],
            id="a relative job directory is unknown",
        ),
    ],
)
def test_circleci_steps_find_the_step_directory_in_the_checkout(
    job: str, dirs: list
) -> None:
    steps, _ = trace_readers.circleci_steps(f"jobs:\n  j:\n{job}", "c.yml", Path(), [])
    assert [s.working_directory for s in steps] == dirs


def test_circleci_images_skip_a_name_that_ci_fills_in() -> None:
    text = (
        "jobs:\n  j:\n    docker:\n    - image: << parameters.image >>\n"
        "    - image: $IMAGE\n    - image: redis:7\n    steps: []\n"
    )
    _, images = trace_readers.circleci_steps(text, "c.yml", Path(), [])
    assert images == [trace_model.Image("c.yml", "j", "redis:7", 6)]


def test_circleci_reads_a_reusable_command_at_each_call() -> None:
    text = """\
commands:
  lint:
    steps:
    - run: make lint
  unused:
    steps:
    - run: make never
jobs:
  test:
    working_directory: ~/project/app
    environment:
      MODE: ci
      TOKEN: $SECRET
    steps:
    - lint
    - when:
        condition: true
        steps:
        - lint:
            x: 1
    - run:
        command: make check
        environment:
          STEP: "1"
"""
    steps, _ = trace_readers.circleci_steps(text, "c.yml", Path(), [])
    assert [(s.command, s.working_directory) for s in steps] == [
        ("make lint", "app"),
        ("make lint", "app"),
        ("make check", "app"),
    ]
    assert dict(steps[0].env) == {"CI": "true", "CIRCLECI": "true", "MODE": "ci"}
    assert dict(steps[2].env)["STEP"] == "1"


WINDOWS_JOB = "jobs:\n  j:\n    executor: {executor}\n    steps:\n    - run: x\n"


@pytest.mark.parametrize(
    ("head", "executor", "shell"),
    [
        (
            "orbs:\n  windows: circleci/windows@5.0\n",
            "windows/server-2022",
            "powershell.exe",
        ),
        (
            "orbs:\n  win: circleci/node@5.0\n",
            "win/default",
            trace_readers.CIRCLECI_DEFAULT_SHELL,
        ),
        (
            "executors:\n  w:\n    resource_class: windows.medium\n",
            "w",
            "powershell.exe",
        ),
        (
            "executors:\n  w:\n    machine:\n      image: windows-server-2022-gui:current\n",
            "w",
            "powershell.exe",
        ),
    ],
)
def test_a_circleci_windows_job_runs_powershell(
    head: str, executor: str, shell: str
) -> None:
    text = head + WINDOWS_JOB.format(executor=executor)
    steps, _ = trace_readers.circleci_steps(text, "c.yml", Path(), [])
    assert [s.shell for s in steps] == [shell]


def test_a_circleci_command_that_calls_itself_is_refused() -> None:
    text = "commands:\n  a:\n    steps:\n    - a\njobs:\n  j:\n    steps:\n    - a\n"
    with pytest.raises(trace_model.TraceError, match="a -> a"):
        trace_readers.circleci_steps(text, "c.yml", Path(), [])


def test_a_circleci_run_step_without_a_command_is_refused() -> None:
    text = "jobs:\n  j:\n    steps:\n    - run:\n        name: x\n"
    with pytest.raises(trace_model.TraceError, match="c.yml:4"):
        trace_readers.circleci_steps(text, "c.yml", Path(), [])


def test_workflow_steps_read_the_environment() -> None:
    text = """\
on: push
env:
  A: top
  T: ${{ secrets.T }}
jobs:
  a:
    env:
      B: job
    steps:
    - run: make check
      env:
        A: step
"""
    (step,), _ = trace_readers.workflow_steps(text, "w.yml", Path(), [])
    assert dict(step.env) == {
        "CI": "true",
        "GITHUB_ACTIONS": "true",
        "A": "step",
        "B": "job",
    }


def test_workflow_steps_read_the_working_directory_defaults() -> None:
    text = """\
on: push
defaults:
  run:
    working-directory: top
jobs:
  a:
    runs-on: ubuntu-latest
    steps:
    - run: make check
    - run: make lint
      working-directory: step
    - run: make lint
      working-directory: ../other
    - run: make lint
      working-directory: ${{ matrix.dir }}
"""
    steps, _ = trace_readers.workflow_steps(text, "w.yml", Path(), [])
    assert [(s.working_directory, s.lint) for s in steps] == [
        ("top", False),
        ("step", False),
        (None, False),
        (None, False),
    ]


@pytest.mark.parametrize(
    ("job", "shell"),
    [
        ("    runs-on: ubuntu-latest\n", "bash -e {0}"),
        ("    runs-on: windows-latest\n", "pwsh"),
        ("    runs-on: [self-hosted, Windows]\n", "pwsh"),
        (
            "    defaults:\n      run:\n        shell: bash\n",
            "bash --noprofile --norc -eo pipefail {0}",
        ),
        (
            "    runs-on: windows-latest\n    defaults:\n      run:\n        shell: sh\n",
            "sh -e {0}",
        ),
        ("    runs-on: ${{ matrix.os }}\n", "bash -e {0}"),
    ],
)
def test_workflow_steps_read_the_shell(job: str, shell: str) -> None:
    text = f"jobs:\n  a:\n{job}    steps:\n    - run: make check\n    - run: x\n      shell: python\n"
    steps, _ = trace_readers.workflow_steps(text, "w.yml", Path(), [])
    assert [s.shell for s in steps] == [shell, "python"]


def test_workflow_steps_find_the_step_directory_in_the_checkout() -> None:
    text = """\
jobs:
  a:
    steps:
    - uses: actions/checkout@v4
      with:
        repository: other/tools
        path: tools
    - uses: actions/checkout@v4
      with:
        path: code
    - run: make
    - run: make
      working-directory: code/app
    - run: make
      working-directory: tools
"""
    steps, _ = trace_readers.workflow_steps(text, "w.yml", Path(), [])
    # The default directory is the workspace, which is above the checkout.
    assert [s.working_directory for s in steps] == [None, "app", None]


def test_workflow_steps_read_the_job_images() -> None:
    text = """\
jobs:
  a:
    container: node:22
    services:
      db:
        image: postgres:16
      cache: redis:7
      dyn:
        image: ${{ matrix.image }}
  b:
    container:
      image: python:3.12
"""
    _, images = trace_readers.workflow_steps(text, "w.yml", Path(), [])
    assert images == [
        trace_model.Image("w.yml", "a", "node:22", 3),
        trace_model.Image("w.yml", "a", "postgres:16", 6),
        trace_model.Image("w.yml", "a", "redis:7", 7),
        trace_model.Image("w.yml", "b", "python:3.12", 12),
    ]


COMPOSITE = """\
runs:
  using: composite
  steps:
  - run: make lint
    shell: bash
    working-directory: app
  - uses: {inner}
"""


def _action(repo: Path, name: str, text: str) -> None:
    path = repo / ".github/actions" / name / "action.yml"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")


def test_workflow_steps_read_a_local_composite_action_at_each_call(
    tmp_path: Path,
) -> None:
    _action(tmp_path, "lint", COMPOSITE.format(inner="actions/setup-node@v4"))
    _action(tmp_path, "node", "runs:\n  using: node20\n  main: index.js\n")
    text = """\
jobs:
  a:
    env:
      MODE: ci
    steps:
    - uses: ./.github/actions/lint
    - uses: ./.github/actions/node
    - uses: ./.github/actions/lint
"""
    notes: list[str] = []
    steps, _ = trace_readers.workflow_steps(text, "w.yml", tmp_path, notes)
    source = ".github/actions/lint/action.yml"
    assert [(s.source, s.lines, s.shell, s.working_directory) for s in steps] == [
        (source, (4,), "bash --noprofile --norc -eo pipefail {0}", "app")
    ] * 2
    assert dict(steps[0].env)["MODE"] == "ci"
    assert notes == [
        "w.yml:7: the local action './.github/actions/node' runs with "
        "`using: node20`, so trace-ci does not read what it runs"
    ]


def test_a_composite_action_that_calls_itself_is_refused(tmp_path: Path) -> None:
    _action(tmp_path, "a", COMPOSITE.format(inner="./.github/actions/a"))
    text = "jobs:\n  j:\n    steps:\n    - uses: ./.github/actions/a\n"
    with pytest.raises(trace_model.TraceError, match="action.yml -> .github"):
        trace_readers.workflow_steps(text, "w.yml", tmp_path, [])


@pytest.mark.parametrize("uses", ["./.github/actions/gone", "./../outside"])
def test_a_local_action_without_a_definition_is_refused(
    uses: str, tmp_path: Path
) -> None:
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/action.yml").write_text("runs: {}\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    text = f"jobs:\n  j:\n    steps:\n    - uses: {uses}\n"
    with pytest.raises(trace_model.TraceError, match="w.yml:4: the local action"):
        trace_readers.workflow_steps(text, "w.yml", repo, [])


def test_a_heredoc_that_appends_to_a_file_is_no_ci_expression() -> None:
    assert (
        trace_readers.ci_shell_text("cat <<EOF >> out\nx\nEOF")
        == "cat <<EOF >> out\nx\nEOF"
    )


@given(
    st.lists(
        st.sampled_from(
            [
                ".circleci/config.yml",
                ".github/workflows/ci.yml",
                "Makefile",
                "Dockerfile",
                "Jenkinsfile",
                ".gitlab-ci.yml",
                "a/Makefile",
                "README.md",
                ".github/workflows/sub/x.yml",
                "x.mk",
            ]
        ),
        unique=True,
    )
)
def test_discover_keeps_each_path_in_its_input_order(files: list[str]) -> None:
    """Each kind lists paths from FILES, in the order FILES gives them."""
    for found in trace_readers.discover(files).values():
        assert found == [path for path in files if path in found]
