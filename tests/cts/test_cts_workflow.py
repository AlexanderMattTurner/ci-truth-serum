"""Example tests for `_cts_workflow`, the shared reader of GitHub Actions workflow shapes."""

import textwrap
from pathlib import Path

import pytest
import yaml

from tests._helpers import load_hook

wf = load_hook("_cts_workflow.py", "cts_workflow")


@pytest.mark.parametrize(
    ("value", "names"),
    [
        ("pull_request", {"pull_request"}),
        (["pull_request", "push", 3], {"pull_request", "push"}),
        ({"pull_request_target": None, "push": {}}, {"pull_request_target", "push"}),
        (None, set()),
        (7, set()),
    ],
)
def test_trigger_names_reads_every_on_spelling(value, names) -> None:
    assert wf.trigger_names(value) == names


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("pull_request_target", True),
        (["push", "pull_request"], True),
        ({"push": None}, False),
        ("push", False),
        (None, False),
    ],
)
def test_is_pr_triggered(value, expected) -> None:
    assert wf.is_pr_triggered(value) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("on:\n  push:\n  pull_request:\n", (3, False)),
        ("on:\n  pull_request: # skip-me\n", (2, True)),
        ('on:\n  pull_request:\n    branches: ["# skip-me"]\n', (2, False)),
        ("on:\n  push:\n", (1, False)),
    ],
)
def test_locate_trigger(text, expected) -> None:
    assert wf.locate_trigger(text, "pull_request", "skip-me") == expected


@pytest.mark.parametrize(
    ("container", "expected"),
    [
        (
            {"steps": [{"run": "a"}, "junk", {"uses": "b"}]},
            [{"run": "a"}, {"uses": "b"}],
        ),
        ({"steps": "not a list"}, []),
        ({}, []),
        ("not a mapping", []),
    ],
)
def test_step_mappings_keeps_only_mapping_steps(container, expected) -> None:
    assert wf.step_mappings(container) == expected


def test_drop_line_key() -> None:
    assert wf.drop_line_key({"a": 1, wf.LINE_KEY: 4}) == {"a": 1}
    assert wf.drop_line_key(["a"]) == {}


@pytest.mark.parametrize(
    ("job", "expected"),
    [
        ({"uses": "./.github/workflows/build.yaml"}, ".github/workflows/build.yaml"),
        ({"uses": " ./.github/workflows/build.yml "}, ".github/workflows/build.yml"),
        ({"uses": "org/repo/.github/workflows/x.yaml@v1"}, None),
        ({"uses": "./.github/actions/setup"}, None),
        ({"runs-on": "ubuntu-latest"}, None),
        ("not a job", None),
    ],
)
def test_local_callee(job, expected) -> None:
    assert wf.local_callee(job) == expected


@pytest.mark.parametrize("name", ["action.yaml", "action.yml"])
def test_action_path_finds_either_definition_name(tmp_path: Path, name: str) -> None:
    action = tmp_path / ".github" / "actions" / "setup"
    action.mkdir(parents=True)
    (action / name).write_text(
        "runs: {using: composite, steps: []}\n", encoding="utf-8"
    )
    assert wf.action_path("./.github/actions/setup/", tmp_path) == action / name


def test_action_path_without_a_definition_is_none(tmp_path: Path) -> None:
    assert wf.action_path("./.github/actions/missing", tmp_path) is None


def test_node_value() -> None:
    root = yaml.compose("jobs:\n  build:\n    runs-on: x\n")
    jobs = wf.node_value(root, "jobs")
    assert isinstance(jobs, yaml.MappingNode)
    assert wf.node_value(jobs, "absent") is None
    assert wf.node_value(yaml.compose("- a\n"), "jobs") is None


class DeepInputError(ValueError):
    pass


def _findings(path: Path):
    if path.name == "deep.yaml":
        raise DeepInputError("too deep")
    return [(3, "bad"), (0, "whole file")] if path.name == "bad.yaml" else []


def test_report_workflow_findings_prints_annotations_and_fails(
    tmp_path, capsys
) -> None:
    files = [tmp_path / "bad.yaml", tmp_path / "ok.yaml"]
    status = wf.report_workflow_findings(
        files, tmp_path, _findings, summary="thing(s) found", footer="why"
    )
    assert status == 1
    assert capsys.readouterr().out == (
        "::error file=bad.yaml,line=3::bad\n"
        "::error file=bad.yaml::whole file\n"
        "\nERROR: 2 thing(s) found.\n"
        "why\n"
    )


def test_report_workflow_findings_reports_unparseable_input_loudly(
    tmp_path, capsys
) -> None:
    status = wf.report_workflow_findings(
        [tmp_path / "deep.yaml"], tmp_path, _findings, unparseable=(DeepInputError,)
    )
    assert status == 1
    assert capsys.readouterr().out == (
        "::error file=deep.yaml::too deep\n\nERROR: 1 violation(s) found.\n"
    )


def test_report_workflow_findings_passes_clean_files(tmp_path, capsys) -> None:
    assert wf.report_workflow_findings([tmp_path / "ok.yaml"], tmp_path, _findings) == 0
    assert capsys.readouterr().out == ""


def test_report_workflow_findings_lets_an_unnamed_error_propagate(tmp_path) -> None:
    with pytest.raises(DeepInputError):
        wf.report_workflow_findings([tmp_path / "deep.yaml"], tmp_path, _findings)


def _wf(body: str) -> str:
    return textwrap.dedent(body)


@pytest.mark.parametrize(
    "cfg, step, workflow, expected",
    [
        ({}, {"run": "exit 1"}, {}, "bash"),
        ({}, {"run": "x", "shell": "python"}, {}, "python"),
        ({"defaults": {"run": {"shell": "pwsh"}}}, {"run": "x"}, {}, "pwsh"),
        # The step's own key wins over the job default.
        (
            {"defaults": {"run": {"shell": "pwsh"}}},
            {"run": "x", "shell": "sh"},
            {},
            "sh",
        ),
        # A job that sets none inherits the WORKFLOW default, which is the scope
        # a job-only read would miss.
        ({}, {"run": "x"}, {"defaults": {"run": {"shell": "python"}}}, "python"),
        (
            {"defaults": {"run": {"shell": "pwsh"}}},
            {"run": "x"},
            {"defaults": {"run": {"shell": "python"}}},
            "pwsh",
        ),
        # A custom template runs the program its leading word names, and a path
        # spells that word out — both are plain bash.
        (
            {},
            {"run": "x", "shell": "bash --noprofile --norc -eo pipefail {0}"},
            {},
            "bash",
        ),
        ({}, {"run": "x", "shell": "/usr/bin/bash {0}"}, {}, "bash"),
        # An expression in the first word hides the program, which is unknown
        # rather than bash.
        ({}, {"run": "x", "shell": "${{ matrix.shell }}"}, {}, None),
    ],
)
def test_step_shell(
    cfg: dict, step: dict, workflow: dict, expected: str | None
) -> None:
    assert wf.step_shell(cfg, step, workflow) == expected


@pytest.mark.parametrize(
    ("uses", "expected"),
    [
        ("actions/checkout@v4", True),
        ("actions/checkout@0123456789abcdef0123456789abcdef01234567", True),
        ("actions/checkout", True),
        ("./.github/actions/checkout-cache", False),
        ("actions/checkout-cache@v1", False),
        ("my/actions/checkout@v1", False),
        (None, False),
    ],
)
def test_is_checkout_uses(uses: object, expected: bool) -> None:
    assert wf.is_checkout_uses(uses) is expected
    assert wf.is_checkout_step({"uses": uses}) is expected


# ── default_run_shell ────────────────────────────────────────────────────────
# GitHub's `defaults.run.shell` precedence, shared by check_workflow_pipefail and
# check_runner_var_foreign_shell — two lints that must read one rule the same way.


def test_default_run_shell_finds_job_then_workflow() -> None:
    job = {"defaults": {"run": {"shell": "sh"}}}
    workflow = {"defaults": {"run": {"shell": "bash"}}}
    assert wf.default_run_shell(job, workflow) == "sh"
    assert wf.default_run_shell({}, workflow) == "bash"


def test_default_run_shell_skips_non_dict_scope_and_keeps_scanning() -> None:
    # The `continue` past a non-dict scope must NOT be a `break`: a malformed first
    # scope cannot abort the walk before a valid later scope sets the shell.
    assert (
        wf.default_run_shell("notadict", {"defaults": {"run": {"shell": "sh"}}}) == "sh"
    )


def test_default_run_shell_none_when_unset_or_malformed() -> None:
    assert wf.default_run_shell({}, {}) is None
    assert wf.default_run_shell(None, "notadict") is None
    assert wf.default_run_shell({"defaults": None}) is None
    assert wf.default_run_shell({"defaults": {"run": None}}) is None
    assert wf.default_run_shell({"defaults": {"run": {"shell": ["x"]}}}) is None


# ── step_span_ends / container_block_end ─────────────────────────────────────
# Where an opt-out may be written for a step. The bound is the step's OWN
# container, so an opt-out cannot reach across a job boundary.


def test_step_span_ends_ends_each_step_before_the_next() -> None:
    steps = [{"__line__": 8}, {"__line__": 14}, {"__line__": 20}]
    assert wf.step_span_ends(steps, 30) == {8: 13, 14: 19, 20: 30}


def test_step_span_ends_ignores_a_step_with_no_line() -> None:
    assert wf.step_span_ends([{"__line__": 5}, {"name": "x"}], 9) == {5: 9}


def test_step_span_ends_of_no_steps_is_empty() -> None:
    assert wf.step_span_ends([], 9) == {}


def test_container_block_end_is_the_jobs_last_line() -> None:
    text = "jobs:\n  a:\n    steps:\n      - run: x\n  b:\n    steps:\n      - run: y\n"
    blocks = wf._job_blocks(text)
    assert wf.container_block_end(blocks, "a", 7) == 4
    assert wf.container_block_end(blocks, "b", 7) == 7


def test_container_block_end_falls_back_for_a_block_that_is_not_a_job() -> None:
    """A composite action's `runs:` has no job block, so the file bounds it."""
    assert wf.container_block_end({}, "runs", 12) == 12


# ── _job_blocks / _classification_text ───────────────────────────────────────
# The comment-scope carver, shared by the required-check lint and the apply step.


def test_job_blocks_no_jobs_key_yields_no_blocks() -> None:
    assert wf._job_blocks("on:\n  push:\n") == {}


def test_job_blocks_jobs_key_but_no_job_lines_yields_no_blocks() -> None:
    # `jobs:` followed only by a comment → job_indent never determined.
    assert wf._job_blocks("jobs:\n  # nothing here\n") == {}


def test_job_blocks_stops_at_dedented_sibling_and_excludes_trailer() -> None:
    text = _wf(
        """\
        jobs:
          a:
            name: A  # required-check: true
            steps: []
          b:
            name: B
        # trailing top-level comment
        """
    )
    blocks = wf._job_blocks(text)
    assert set(blocks) == {"a", "b"}
    assert blocks["a"][0] == 2  # `a:` key line
    assert "required-check: true" in blocks["a"][1]
    assert "# trailing top-level comment" not in blocks["b"][1]


def test_job_blocks_stops_at_top_level_key_after_jobs() -> None:
    text = _wf(
        """\
        jobs:
          a:
            name: A  # required-check: true
        defaults:
          run:
            shell: bash
        """
    )
    blocks = wf._job_blocks(text)
    assert set(blocks) == {"a"}
    assert "defaults" not in blocks["a"][1]
