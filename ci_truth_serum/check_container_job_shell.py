#!/usr/bin/env python3
"""Make every `run:` step in a `container:` job name the shell that runs it.

GitHub runs a step with no `shell:` as `bash -e {0}` on the runner. In a
`container:` job, it runs the step as `sh -e {0}` in the image: dash on Debian,
BusyBox ash on Alpine. The lints still read bash, so a bash array passes them and
fails at runtime. Under dash, `if [[ … ]]` takes its `else` branch and exits 0.

Declare `shell: sh` or `shell: bash` on the step, the job's `defaults.run`, or
the workflow's `defaults.run`.

Opt a job out with `# shell-default-ok: <reason>` on its key line or in the
comment block directly above it. The reason is required. The check globs every
workflow and ignores the passed file list.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_fastyaml import compose  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import yaml_marker_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import node_value  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ALLOW = "shell-default-ok"

MESSAGE = (
    "this `run:` step is in a `container:` job and names no shell. GitHub runs it "
    "with `sh -e {0}` inside the image, but actionlint and shellcheck read it as "
    "bash. Bash syntax then passes every lint and fails or misbehaves on the "
    "runner. Declare the shell the job already uses: `defaults: {run: {shell: "
    f"sh}}}}` on the job changes no behaviour. Or annotate the job `# {ALLOW}: "
    "<reason>`."
)


def _set(node: yaml.Node | None) -> bool:
    """True when NODE holds a value. A `key:` with nothing after it is YAML null."""
    if node is None:
        return False
    return not (isinstance(node, yaml.ScalarNode) and node.tag.endswith(":null"))


def _declares_shell(scope: yaml.Node | None) -> bool:
    """True when SCOPE sets `defaults.run.shell`. Jobs and workflows share the shape."""
    return _set(node_value(node_value(node_value(scope, "defaults"), "run"), "shell"))


def _undeclared_run_lines(job: yaml.Node) -> list[int]:
    """The 1-based `run:` key lines of JOB's steps that name no shell of their own."""
    steps = node_value(job, "steps")
    if not isinstance(steps, yaml.SequenceNode):
        return []
    lines: list[int] = []
    for step in steps.value:
        if not isinstance(step, yaml.MappingNode) or _set(node_value(step, "shell")):
            continue
        for key_node, _ in step.value:
            if isinstance(key_node, yaml.ScalarNode) and key_node.value == "run":
                lines.append(key_node.start_mark.line + 1)
    return lines


def violations(text: str) -> list[tuple[int, str]]:
    """(1-based line, message) for each undeclared `run:` step in a container job.

    A file that PyYAML cannot parse is a finding.
    """
    try:
        root = compose(text)
    except yaml.YAMLError as err:
        first = str(err).partition("\n")[0]
        return [(1, f"could not parse as YAML ({first}); cannot check its shells.")]
    jobs = node_value(root, "jobs")
    if not isinstance(jobs, yaml.MappingNode) or _declares_shell(root):
        return []
    lines = source_lines(text)
    comments = yaml_marker_comments(text)
    found: list[int] = []
    for key_node, job in jobs.value:
        if not _set(node_value(job, "container")) or _declares_shell(job):
            continue
        key_line = key_node.start_mark.line + 1
        if annotated_near(lines, key_line, ALLOW, comments=comments):
            continue
        found.extend(_undeclared_run_lines(job))
    return [(line, MESSAGE) for line in sorted(found)]


def check_file(path: Path) -> list[tuple[int, str]]:
    """(line, message) for every violation in PATH."""
    return violations(path.read_text(encoding="utf-8"))


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR)


def main() -> None:
    total = 0
    for path in workflow_files():
        rel = path.relative_to(REPO_ROOT)
        for line, message in check_file(path):
            print(f"::error file={rel},line={line}::{message}")
            total += 1
    if total:
        print(f"\nERROR: {total} container-job step(s) name no shell.")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
