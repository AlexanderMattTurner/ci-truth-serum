#!/usr/bin/env python3
"""Ban a runner variable in a step whose shell GitHub does not set up.

`GITHUB_OUTPUT`, `GITHUB_ENV`, `GITHUB_PATH` and `GITHUB_STEP_SUMMARY` name files
that the runner reads after the step. A foreign `shell:` can run the script
elsewhere (`docker run … {0}`). The write then reaches no such file, the output
is empty, and a later `if:` skips a job that GitHub counts as satisfied.

Opt out with `# allow-runner-var-foreign-shell: <reason>` in a YAML comment above
or inside the step. A marker inside the script never counts.

The script may be in any language, so the check scans its text. It skips a
`${{ }}` shell and script files, and ignores the passed file list.
"""

import re
import sys
from pathlib import Path
from typing import NamedTuple

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    LINE_KEY,
    LineLoader,
    _job_blocks,
    container_block_end,
    default_run_shell,
    step_mappings,
    step_span_ends,
)
from _cts_yaml_views import shell_program, yaml_marker_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

ALLOW = "allow-runner-var-foreign-shell"

# The shells GitHub sets up. A template (`bash -e {0}`) is judged by its first
# word, so `python3` is here for the template form.
NATIVE_SHELLS = frozenset(
    {"bash", "sh", "pwsh", "powershell", "python", "python3", "cmd"}
)

# The four files the runner writes for a step and reads back after it.
RUNNER_VARS = ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STEP_SUMMARY")
# Matched without regard to case, as a Windows runner looks the variables up.
_RUNNER_VAR_RE = re.compile(rf"\b(?:{'|'.join(RUNNER_VARS)})\b", re.IGNORECASE)


def is_foreign_shell(shell: str | None) -> bool:
    """True when GitHub does not set this shell up. A `${{ }}` is unknown."""
    if shell is None:
        return False
    program = shell_program(shell)
    return program is not None and program not in NATIVE_SHELLS


def runner_vars(script: str) -> list[str]:
    """Every runner variable SCRIPT names, once each, in capitals."""
    seen: list[str] = []
    for match in _RUNNER_VAR_RE.finditer(script):
        name = match.group().upper()
        if name not in seen:
            seen.append(name)
    return seen


class Container(NamedTuple):
    """One block that holds steps: a job, or a composite action's `runs:` block.
    NAME is the `_job_blocks` key that bounds a step's opt-out window."""

    name: str
    label: str
    mapping: object


def _containers(doc: dict) -> list[Container]:
    """Every block of DOC that holds steps, in source order."""
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        return [Container(str(n), f"job {n}", job) for n, job in jobs.items()]
    runs = doc.get("runs")
    return (
        [Container("runs", "composite action", runs)] if isinstance(runs, dict) else []
    )


def _message(location: str, shell: str, names: list[str]) -> str:
    """The finding this check reports for one step."""
    return (
        f"{location} runs under `{shell}`, which GitHub does not set up. Its script "
        f"reads {', '.join(f'`${name}`' for name in names)}. Each of those "
        "variables holds the path of a file on the RUNNER. The runner reads that "
        "file after the step ends. A shell GitHub does not set up can run the "
        "script in another filesystem, such as a container or a remote host. The "
        "path is absent there, so the write reaches no file the runner reads. The "
        "step still exits 0, and its result stays empty. Write the runner variable "
        f"from a step that uses a shell GitHub sets up, or annotate `# {ALLOW}: "
        "<reason>`."
    )


def analyze(doc: object, text: str) -> list[tuple[int, str]]:
    """Every violation in one parsed document, as (step's 1-based line, message)."""
    if not isinstance(doc, dict):
        return []
    lines = source_lines(text)
    said = yaml_marker_comments(text)
    last_line = max(len(lines), 1)
    blocks = _job_blocks(text)

    found: list[tuple[int, str]] = []
    for name, label, container in _containers(doc):
        steps = step_mappings(container)
        if not steps:
            continue
        # Bound each step's opt-out window by its OWN job's block.
        ends = step_span_ends(steps, container_block_end(blocks, name, last_line))
        for step in steps:
            script = step.get("run")
            if not isinstance(script, str):
                continue
            shell = step.get("shell")
            if shell is None:
                shell = default_run_shell(container, doc)
            if shell is not None and not isinstance(shell, str):
                continue
            if not is_foreign_shell(shell):
                continue
            names = runner_vars(script)
            if not names:
                continue
            step_line = step.get(LINE_KEY)
            if not isinstance(step_line, int):
                step_line = 1
            if annotated_near(
                lines, step_line, ALLOW, span_end=ends.get(step_line), comments=said
            ):
                continue
            found.append((step_line, _message(label, shell.strip(), names)))
    return sorted(found)


def violations(text: str) -> list[tuple[int, str]]:
    """(1-based line, message) for every violation in one workflow's TEXT. A
    file that PyYAML cannot parse is a finding."""
    try:
        doc = yaml.load(text, Loader=LineLoader)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                1,
                f"could not parse as YAML ({first_line}); cannot verify that no "
                "step in a foreign shell reads a runner variable — fix the syntax "
                "(or run actionlint) and re-check.",
            )
        ]
    return analyze(doc, text)


def check_file(path: Path) -> list[tuple[int, str]]:
    """(line, message) for every violation in PATH."""
    return violations(path.read_text(encoding="utf-8"))


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    total = 0
    for path in workflow_files():
        rel = path.relative_to(REPO_ROOT)
        for line, message in check_file(path):
            print(f"::error file={rel},line={line}::{message}")
            total += 1
    if total:
        print(f"\nERROR: {total} runner-variable-in-a-foreign-shell violation(s).")
        print(
            "A runner variable holds a path on the runner. A shell GitHub does not "
            "set up can run elsewhere, so the write reaches no file the runner "
            "reads, and the step reports success with an empty result."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
