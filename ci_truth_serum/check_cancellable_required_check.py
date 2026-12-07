#!/usr/bin/env python3
"""
Forbid a static, cancellable workflow-level concurrency lock on a workflow that
declares a required status check.

`check-static-concurrency` flags a static workflow-level group only on one shape of
required check: a decide gate plus an `always()` reporter. A workflow can also
declare a required check with the `# required-check: true` marker alone, or through
a `check-success=<name>` condition in `.mergify.yml`. This check covers those too.

The defect needs both of these conditions:
  * The group is STATIC: it has no per-ref key, or its per-ref key has no distinct
    value on one of the events of the workflow.
  * The group is CANCELLABLE: `cancel-in-progress` is true.

A run of a different ref then takes the one static slot and cancels this run. The
block is at the workflow level, so the cancel stops every job, the `always()`
reporter too. No status gets to the head of this ref, so the required check shows
"Expected — Waiting for status to be reported" forever. A per-ref group, a
`concurrency:` block on the expensive job, or `cancel-in-progress: false` each
prevents this.

GitHub sets no `github.head_ref` outside a pull-request event. On an event with no
ref of its own, it sets `github.ref` to the default branch. So
`${{ github.workflow }}-${{ github.head_ref || github.ref }}` is per-PR on a
pull-request run and one fixed string on each `schedule` run. The message names the
event that makes the group static (`_cts_concurrency.group_collapse_event`).

Opt out with "# cancellable-required-check-ok" when a static cancellable group is
deliberate and safe.
"""

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_concurrency import declared_events, group_is_per_ref, static_group_reason  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_required_checks import gating_jobs, mergify_check_names  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import _job_blocks, report_workflow_findings  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import opted_out  # noqa: E402,I001  # pylint: disable=wrong-import-position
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
    """True only when the opt-out token appears inside an actual `#` comment, not
    anywhere in the byte stream — a `group: "<token>"` string value must not
    silently disable the lint (that would be a fail-open)."""
    return opted_out(text, OPT_OUT)


def _is_cancellable(value: object) -> bool:
    """True if a `cancel-in-progress` value can evaluate to cancel-on-supersede.

    PyYAML parses `true`/`false` as bools and an expression such as
    `${{ github.event_name == 'pull_request' }}` as a string. Absent (None) means
    the field defaults to false. Any non-`false` value — `true` or an expression
    that could be true at runtime — is treated as cancellable, so an expression is
    conservatively flagged rather than assumed safe."""
    if value is None or value is False:
        return False
    if value is True:
        return True
    return str(value).strip().lower() != "false"


def check_file(
    path: Path, names: frozenset[str] = frozenset()
) -> tuple[int | None, str] | None:
    """Return (line, message) if PATH declares a required check (a
    `# required-check: true` marker, or a Mergify check in NAMES) and carries a workflow-level concurrency
    group that is both static (no per-ref key) and cancellable.

    A file that cannot be parsed as YAML is itself reported as a violation
    (line ``None``) rather than silently passed as clean — matching the sibling
    workflow lints (check_static_concurrency &c.)."""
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
    return report_workflow_findings(
        files,
        REPO_ROOT,
        lambda path: filter(None, [check_file(path, names)]),
    )


if __name__ == "__main__":
    sys.exit(main())
