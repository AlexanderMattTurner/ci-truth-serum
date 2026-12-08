#!/usr/bin/env python3
"""Forbid a static, cancellable workflow-level concurrency lock on a required check.

`check-static-concurrency` covers a decide gate plus an `always()` reporter. This
check also covers a `# required-check: true` marker alone, and a
`check-success=<name>` condition in `.mergify.yml`.

The defect needs both:
  * STATIC: the group has no per-ref key, or the key is constant on one event.
  * CANCELLABLE: `cancel-in-progress` is true.

A run of another ref then cancels every job of this run, the reporter too. The
required check then shows "Expected — Waiting for status to be reported" forever.

Outside a pull-request event, `github.head_ref` is empty. On an event with no ref
of its own, `github.ref` is the default branch. So `github.head_ref || github.ref`
is constant on a `schedule` run, and the message names that event.

Opt out with "# cancellable-required-check-ok" for a deliberate, safe group.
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
    """The 1-based line of the top-level `concurrency:` key."""
    for num, line in enumerate(text.splitlines(), 1):
        if re.match(r"^concurrency\s*:", line):
            return num
    return 1


def _opted_out(text: str) -> bool:
    """True when a real `#` comment holds the opt-out token."""
    return opted_out(text, OPT_OUT)


def _is_cancellable(value: object) -> bool:
    """True if a `cancel-in-progress` value can be true.

    None (absent) means false. An expression can be true at runtime, so it counts."""
    if value is None or value is False:
        return False
    if value is True:
        return True
    return str(value).strip().lower() != "false"


def check_file(
    path: Path, names: frozenset[str] = frozenset()
) -> tuple[int | None, str] | None:
    """(line, message) when PATH is a required check with a static, cancellable
    workflow-level group. NAMES holds the Mergify check names.

    Invalid YAML is a violation at line ``None``."""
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
        return None  # only its own ref can supersede it
    if not _is_cancellable(conc.get("cancel-in-progress")):
        return None  # nothing cancels the reporter

    # Only a required-check workflow can be stranded.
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
