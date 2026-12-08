#!/usr/bin/env python3
"""Forbid a static workflow-level concurrency lock on a required-check workflow.

GitHub keeps one running and one pending run per concurrency group. A newer run
cancels the pending one before any job starts. So an `always()` reporter never
runs, and the required check waits forever. The scalar `concurrency: <expr>`
is a group too.

The group key must hold a distinct value on each declared event. Off a pull
request, `github.head_ref` is empty. On an event with no ref of its own, such as
`workflow_run`, `github.ref` is the default branch. So
`${{ github.head_ref || github.ref }}` is static on `workflow_run`.

The check reads a workflow as a required check when it has a decide gate and an
`always()` reporter or a fail-closed twin. Put a needed lock on the expensive
job. Opt out with "# static-concurrency-ok" for a workflow that is never a
required check.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    concurrency_line,
    declared_events,
    group_is_per_ref,
    group_of,
    opted_out,
    required_check_shape,
    static_group_reason,
    workflow_files,
)
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    PathologicalInputError,
)
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "static-concurrency-ok"
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def check_file(path: Path) -> tuple[int | None, str] | None:
    """Return (line, message) if the workflow has a static workflow-level lock
    on a required-check shape. A file that PyYAML cannot parse is a finding at
    line ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = safe_load(text)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return None, (
            f"could not parse as YAML ({first_line}); cannot verify workflow-level "
            "concurrency safety — fix the syntax (or run actionlint) and re-check."
        )
    if not isinstance(doc, dict):
        return None
    group = group_of(doc.get("concurrency"))
    if group is None or group == "":
        return None
    group = str(group)
    if opted_out(text, OPT_OUT):
        return None

    events = declared_events(doc)
    if group_is_per_ref(group, events):
        return None  # per-ref / per-PR group — only superseded by its own ref

    jobs = doc.get("jobs", {})
    if not isinstance(jobs, dict):
        return None
    shape = required_check_shape(jobs, doc)
    if shape is None:
        return None  # not a required-check shape — a static lock is fine here

    line = concurrency_line(text)
    return line, (
        f"{static_group_reason(group, events)} This workflow backs a required "
        f"check ({shape}). A sibling ref's run can cancel "
        "this one's *pending* run wholesale — zero jobs start, so nothing this "
        "workflow declares ever reports and the required check hangs at "
        "'Expected — Waiting' forever. Key the group on something that holds a "
        "distinct value on EVERY event this workflow declares (github.run_id "
        "always does), move the concurrency: block onto the expensive job "
        "to serialize there while the run and its jobs always execute, or add "
        f"'# {OPT_OUT}' if this workflow is never a required check."
    )


def main() -> int:
    files = workflow_files(WORKFLOWS_DIR)
    total = 0
    for path in files:
        rel = path.relative_to(REPO_ROOT)
        try:
            found = check_file(path)
        except PathologicalInputError as err:
            print(f"::error file={rel}::{err}")
            total += 1
            continue
        if found is None:
            continue
        line, message = found
        loc = f"file={rel},line={line}" if line else f"file={rel}"
        print(f"::error {loc}::{message}")
        total += 1

    if total:
        print(f"\nERROR: {total} violation(s) found.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
