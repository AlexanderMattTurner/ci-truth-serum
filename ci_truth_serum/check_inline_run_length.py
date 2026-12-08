#!/usr/bin/env python3
"""Flag oversized inline `run:` blocks in GitHub Actions workflows and composite actions.

The shell linters read only standalone `.sh` files, so a long inline script ships
unchecked. Move it to `.github/scripts/<name>.sh` and run it from the step, which
also makes it testable. The check fails a `run:` block with more than MAX_LINES
lines of code. Blank lines and comments do not count. A block that must stay inline
opts out with `# allow-long-run: <reason>` in its body. The check reads every
workflow and composite action, and ignores argv.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import LineLoader as _LineLoader  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import annotation_re  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import report_workflow_findings  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
ALLOW = "allow-long-run"
_ALLOW_RE = annotation_re(ALLOW)
MAX_LINES = 15


def _significant_lines(script: str) -> int:
    """Count the lines that are not blank and not only a `#` comment."""
    return sum(
        1
        for line in script.splitlines()
        if line.strip() and not line.strip().startswith("#")
    )


def _check_script(script: str, location: str) -> list[str]:
    """One message when SCRIPT is over the limit without an opt-out, else none."""
    if not isinstance(script, str) or _ALLOW_RE.search(script):
        return []
    count = _significant_lines(script)
    if count <= MAX_LINES:
        return []
    return [
        f"{location}: inline run: block is {count} significant lines (limit "
        f"{MAX_LINES}). Extract it to .github/scripts/<name>.sh and call it with "
        "`run: bash .github/scripts/<name>.sh` so shellcheck/shfmt/shellharden lint "
        f"it. To keep it inline, annotate the body with `# {ALLOW}: <reason>`."
    ]


def _iter_run_steps(steps: object) -> list[tuple[int | None, str]]:
    """Every (line, `run:` script) in STEPS. LINE is None without line tags."""
    if not isinstance(steps, list):
        return []
    return [
        (s.get("__line__"), s["run"])
        for s in steps
        if isinstance(s, dict) and isinstance(s.get("run"), str)
    ]


def analyze(doc: object) -> list[tuple[int | None, str]]:
    """Every oversized-inline-run violation as (line, message). LINE is the
    offending step's source line, or None."""
    if not isinstance(doc, dict):
        return []
    found: list[tuple[int | None, str]] = []
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            for i, (line, script) in enumerate(_iter_run_steps(job.get("steps"))):
                found += [
                    (line, msg)
                    for msg in _check_script(script, f"job {job_id} (run step {i})")
                ]
    runs = doc.get("runs")
    if isinstance(runs, dict):
        for i, (line, script) in enumerate(_iter_run_steps(runs.get("steps"))):
            found += [
                (line, msg)
                for msg in _check_script(script, f"composite action (run step {i})")
            ]
    return found


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """(line, message) for every violation in PATH.

    A file that PyYAML cannot load is itself a violation, with line ``None``."""
    try:
        doc = yaml.load(path.read_text(encoding="utf-8"), Loader=_LineLoader)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify inline "
                "run-block length — fix the syntax (or run actionlint) and re-check.",
            )
        ]
    return analyze(doc)


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    return report_workflow_findings(
        workflow_files(),
        REPO_ROOT,
        check_file,
        summary="oversized inline run: block(s) found",
        footer="Substantial inline shell is invisible to shellcheck/shfmt/shellharden. "
        "Extract it to .github/scripts/<name>.sh.",
    )


if __name__ == "__main__":
    sys.exit(main())
