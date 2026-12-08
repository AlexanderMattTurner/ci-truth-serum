#!/usr/bin/env python3
"""
Forbid a static *cancellable* workflow-level concurrency lock on a workflow that
declares a required status check.

A workflow declares a required check with a `# required-check: true` job marker,
or when `.mergify.yml` names the check in `check-success=<name>`. A static group
has no per-ref key. With `cancel-in-progress` on, a sibling ref's run cancels this
run. A run-level cancel stops every job, and `always()` does not survive it. So no
status posts, and the required check waits forever. Each of these avoids it:
- a per-ref or per-PR group;
- the `concurrency:` block on the expensive job;
- `cancel-in-progress: false`.

A group is also static when its per-ref key is empty on one of the workflow's
events. GitHub leaves `github.head_ref` empty off a pull-request event. So
`${{ github.workflow }}-${{ github.head_ref || github.ref }}` is one fixed string
on every `schedule` run.

Opt out with "# cancellable-required-check-ok" when the group is deliberate.
"""

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    declared_events,
    group_is_per_ref,
    _job_blocks,
    gating_jobs,
    mergify_check_names,
    opted_out,
    static_group_reason,
    workflow_files,
)
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "cancellable-required-check-ok"
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def _concurrency_line(text: str) -> int:
    """Return the 1-based line number of the top-level `concurrency:` key."""
    for num, line in enumerate(text.splitlines(), 1):
        if re.match(r"^concurrency\s*:", line):
            return num
    return 1


def _opted_out(text: str) -> bool:
    """True only when the opt-out token sits in a real `#` comment, not a string value."""
    return opted_out(text, OPT_OUT)


def _is_cancellable(value: object) -> bool:
    """True if a `cancel-in-progress` value can evaluate to cancel-on-supersede.

    An absent field (None) defaults to false. An expression string can be true at
    runtime, so it counts as cancellable."""
    if value is None or value is False:
        return False
    if value is True:
        return True
    return str(value).strip().lower() != "false"


def check_file(
    path: Path, names: frozenset[str] = frozenset()
) -> tuple[int | None, str] | None:
    """Return (line, message) if PATH declares a required check and has a static,
    cancellable workflow-level group. NAMES holds the Mergify check names.

    A file that is not valid YAML is a violation with line ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = safe_load(text)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return None, (
            f"could not parse as YAML ({first_line}); cannot verify workflow-level "
            "concurrency safety on a required-check workflow — fix the syntax (or "
            "run actionlint) and re-check."
        )
    if not isinstance(doc, dict):
        return None

    conc = doc.get("concurrency")
    if not isinstance(conc, dict) or "group" not in conc:
        return None
    if _opted_out(text):
        return None

    group = str(conc.get("group", ""))
    events = declared_events(doc)
    if group_is_per_ref(group, events):
        return None  # per-ref / per-PR group — only superseded by its own ref
    if not _is_cancellable(conc.get("cancel-in-progress")):
        return None  # not cancel-on-supersede — nothing tears down the reporter

    # Only a workflow that actually declares a required check can be stranded.
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict) or not gating_jobs(_job_blocks(text), jobs, names):
        return None

    line = _concurrency_line(text)
    return line, (
        f"{static_group_reason(group, events)} The group is also cancellable "
        "(cancel-in-progress truthy), and this workflow declares a required "
        "check ('# required-check: true' or Mergify). A "
        "sibling ref's run shares the one static slot and cancels this run "
        "wholesale — the workflow-level cancel tears down the always() reporter "
        "too, no status posts for this ref's head, and the required check hangs "
        "at 'Expected — Waiting' forever. Key the group on something that holds "
        "a distinct value on EVERY event this workflow declares (github.run_id "
        "always does; github.head_ref and pull_request.number hold one only on a "
        "pull-request event), move the "
        "concurrency: block onto the expensive job so the run + reporter always "
        f"execute, or set cancel-in-progress: false. Add '# {OPT_OUT}' if this "
        "static cancellable group is deliberate and known-safe."
    )


def main() -> int:
    files = workflow_files(WORKFLOWS_DIR)
    names = mergify_check_names(REPO_ROOT)
    total = 0
    for path in files:
        found = check_file(path, names)
        if found is None:
            continue
        line, message = found
        rel = path.relative_to(REPO_ROOT)
        loc = f"file={rel},line={line}" if line else f"file={rel}"
        print(f"::error {loc}::{message}")
        total += 1

    if total:
        print(f"\nERROR: {total} violation(s) found.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
