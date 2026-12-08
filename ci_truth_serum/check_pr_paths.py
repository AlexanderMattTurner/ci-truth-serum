#!/usr/bin/env python3
"""Enforce no path/branch filter under pull_request(_target): triggers in workflows.

When a PR does not match a workflow-level filter, the workflow never fires. A
required check then shows "Expected — Waiting" forever. Two filter families do
this:

  - paths / paths-ignore. Move the path filter into a "decide" job that gates
    the expensive jobs, so the workflow always reports.
  - branches / branches-ignore. A STACKED PR on a feature branch skips the
    workflow. GitHub does NOT fire it again when the base retargets to main, so
    the required checks hang. Drop the filter.

Opt out with "# not-required-check" on the pull_request(_target): trigger line
when the workflow is never a required status check.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import PR_TRIGGERS, locate_trigger, report_workflow_findings  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "not-required-check"
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
PATH_FILTERS = ("paths", "paths-ignore")
BRANCH_FILTERS = ("branches", "branches-ignore")
TRIGGER_FILTERS = PATH_FILTERS + BRANCH_FILTERS


def remediation(filter_key: str, trigger: str) -> str:
    """The tailored message for a filter family that strands a required check."""
    if filter_key in PATH_FILTERS:
        cause_fix = (
            "prevents the workflow from reporting when paths don't match. "
            "Path-gate inside a job (a decide job) instead"
        )
    else:
        cause_fix = (
            "prevents the workflow from firing for a PR whose base branch isn't "
            "listed — a stacked PR on a non-main base is stranded, and GitHub "
            "does not re-fire the workflow when the base retargets to main on the "
            "parent's merge. A required check must fire for every PR regardless "
            "of base, so drop the branch filter"
        )
    return (
        f"{filter_key}: under {trigger}: {cause_fix} — a required check hangs at "
        f"'Expected — Waiting'. Add '# {OPT_OUT}' if this workflow is never a "
        "required check."
    )


def check_file(path: Path) -> tuple[int | None, str] | None:
    """Return (line, message) if the workflow filters paths/branches on a
    pull_request trigger. A file that PyYAML cannot parse is a finding at line
    ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = safe_load(text)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return None, (
            f"could not parse as YAML ({first_line}); cannot verify path/branch "
            "filters on the pull_request trigger — fix the syntax (or run "
            "actionlint) and re-check."
        )
    if not isinstance(doc, dict):
        return None
    # PyYAML parses the bareword key `on:` as the boolean True (YAML 1.1).
    triggers = doc.get("on", doc.get(True))
    if not isinstance(triggers, dict):
        return None

    for trigger in PR_TRIGGERS:
        cfg = triggers.get(trigger)
        if not isinstance(cfg, dict):
            continue
        filter_key = next((key for key in TRIGGER_FILTERS if key in cfg), None)
        if filter_key is None:
            continue
        line, opted_out = locate_trigger(text, trigger, OPT_OUT)
        if opted_out:
            continue
        return line, remediation(filter_key, trigger)
    return None


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    return report_workflow_findings(
        workflow_files(),
        REPO_ROOT,
        lambda path: filter(None, [check_file(path)]),
        footer="A paths/branches filter on a pull_request trigger strands a "
        "required check at 'Expected — Waiting'.",
    )


if __name__ == "__main__":
    sys.exit(main())
