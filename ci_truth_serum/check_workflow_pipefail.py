#!/usr/bin/env python3
"""Ban exit-code-masking pipes in GitHub Actions steps whose shell lacks pipefail.

A pipeline exits with its LAST command's status, so `cmd | tee log` hides a
failed `cmd`. GitHub runs the default `run:` shell with `-eo pipefail`, so the
check flags a pipe only where that wrapper is absent:

  - a `runCmd:` (devcontainers/ci), which runs inside the container;
  - a `run:` under a shell without pipefail (`shell: sh`, `bash -e {0}`), set on
    the step, the job's `defaults.run` or the workflow's.

A script that runs `set -o pipefail` is safe. The bash grammar finds the real
pipelines, and a non-shell step is skipped. Opt out with
`# allow-no-pipefail: <reason>` in a comment in the script. The check ignores
the passed file list.
"""

import re
import sys
from pathlib import Path
from typing import NamedTuple

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import iter_nodes, parse  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import annotation_re  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import default_run_shell  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import shell_program  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import LineLoader as _LineLoader  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position

# pre-commit runs the hook from the consumer repo root. Tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
ALLOW = "allow-no-pipefail"

# A `set -o pipefail` command with any `-` flag bundle that holds `o`. `set +o`
# turns pipefail off.
_SET_PIPEFAIL = re.compile(r"\bset\s+-\w*o\w*\s+pipefail\b")
_SHELL_BASENAMES = {"bash", "sh", "dash", "zsh", "ksh"}


def _is_posix_shell(shell: str | None) -> bool:
    """True when the step's shell runs POSIX pipelines. An unset shell is bash."""
    if shell is None or not shell.strip():
        return True
    return shell_program(shell) in _SHELL_BASENAMES


def _shell_has_pipefail(shell: str | None) -> bool:
    """True when the effective shell enables pipefail: the default, a bare
    `shell: bash`, or a template that spells pipefail."""
    if shell is None:
        return True
    s = shell.strip()
    return s == "bash" or "pipefail" in s


def _allow_optout(script: str) -> bool:
    """True if the `allow-no-pipefail` marker appears in a real shell `#` comment."""
    marker = annotation_re(ALLOW)
    return any(
        marker.search(node.text.decode())
        for node in iter_nodes(parse(script), "comment")
    )


def _sets_pipefail(script: str) -> bool:
    """True if SCRIPT runs `set -o pipefail` as an actual command."""
    return any(
        _SET_PIPEFAIL.search(node.text.decode())
        for node in iter_nodes(parse(script), "command")
    )


def _pipelines(script: str) -> list[str]:
    """The stripped first source line of every real `pipeline` node in SCRIPT,
    in source order. A nested pipeline in `$(…)` counts."""
    lines = script.split("\n")
    nodes = sorted(iter_nodes(parse(script), "pipeline"), key=lambda n: n.start_byte)
    return [lines[node.start_point[0]].strip() for node in nodes]


def _check_script(script: str, shell: str | None, location: str) -> list[str]:
    """Return a one-element message list when SCRIPT pipes under a shell that lacks
    pipefail and neither opts out nor sets pipefail itself; else empty."""
    if not isinstance(script, str) or not _is_posix_shell(shell):
        return []
    if _shell_has_pipefail(shell) or _allow_optout(script):
        return []
    if _sets_pipefail(script):
        return []
    pipes = _pipelines(script)
    if not pipes:
        return []
    shown = pipes[0]
    return [
        f"{location}: pipes (`{shown}`) under a shell without pipefail, so a failure "
        "on the left of the pipe is masked by the last stage's exit status. Add "
        f"`set -o pipefail` to the script, use the default `run:` shell, or annotate "
        f"`# {ALLOW}: <reason>`."
    ]


class StepScript(NamedTuple):
    """One run/runCmd step: its source line, script, effective shell, and
    kind (``"run"`` or ``"runCmd"``)."""

    line: "int | None"
    script: str
    shell: "str | None"
    kind: str


def _iter_steps(steps: object, workflow: dict, job: object) -> list[StepScript]:
    """Yield (line, script, effective_shell, kind) for every run/runCmd step in
    STEPS. LINE is None without line tags."""
    out: list[StepScript] = []
    if not isinstance(steps, list):
        return out
    for step in steps:
        if not isinstance(step, dict):
            continue
        line = step.get("__line__")
        with_ = step.get("with")
        if isinstance(with_, dict) and isinstance(with_.get("runCmd"), str):
            # runCmd bypasses GitHub's pipefail-enabled shell entirely.
            out.append(StepScript(line, with_["runCmd"], "sh", "runCmd"))
        if isinstance(step.get("run"), str):
            shell = step.get("shell")
            if shell is None:
                shell = default_run_shell(job, workflow)
            out.append(StepScript(line, step["run"], shell, "run"))
    return out


def analyze(doc: object) -> list[tuple[int | None, str]]:
    """Every pipefail violation in a parsed workflow / composite-action document,
    as (line, message). LINE is the offending step's source line, or None."""
    if not isinstance(doc, dict):
        return []
    found: list[tuple[int | None, str]] = []
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            for line, script, shell, kind in _iter_steps(job.get("steps"), doc, job):
                found += [
                    (line, msg)
                    for msg in _check_script(script, shell, f"job {job_id} ({kind})")
                ]
    runs = doc.get("runs")
    if isinstance(runs, dict):
        for line, script, shell, kind in _iter_steps(runs.get("steps"), doc, runs):
            found += [
                (line, msg)
                for msg in _check_script(script, shell, f"composite action ({kind})")
            ]
    return found


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """(line, message) for every violation in PATH. A file that PyYAML cannot
    parse is a finding at line ``None``."""
    try:
        doc = yaml.load(path.read_text(encoding="utf-8"), Loader=_LineLoader)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify pipefail "
                "safety — fix the syntax (or run actionlint) and re-check.",
            )
        ]
    return analyze(doc)


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    total = 0
    for path in workflow_files():
        rel = path.relative_to(REPO_ROOT)
        for line, message in check_file(path):
            loc = f"file={rel},line={line}" if line else f"file={rel}"
            print(f"::error {loc}::{message}")
            total += 1
    if total:
        print(f"\nERROR: {total} pipefail violation(s) found.")
        print(
            "A pipe in a non-pipefail shell masks a failing left-hand command. Add "
            "`set -o pipefail` to the script body (or use the default `run:` shell)."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
