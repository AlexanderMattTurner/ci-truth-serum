"""Example tests for `_cts_workflow`, the shared reader of GitHub Actions workflow shapes."""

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
