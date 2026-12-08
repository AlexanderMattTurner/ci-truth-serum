#!/usr/bin/env python3
"""
Forbid a per-ref job concurrency group that collapses on an event the job runs on.

GitHub leaves `github.head_ref` and the pull-request number empty off a
pull-request event. It sets `github.ref` to the default branch on `schedule`,
`workflow_run`, or `pull_request_target`. On such an event a per-ref group is one
fixed string. Take `group: labeler-${{ github.event.pull_request.number }}` with
`cancel-in-progress: true`. Each scheduled run gets `labeler-`, so the second
scheduled run cancels the first.

The check reports when the group collapses on a declared event and the job's
`if:` still admits that event. An `if:` term that the check cannot classify,
such as a `needs.<gate>.outputs` value, admits every event. A group with no
per-ref key is out of scope, because the fix for a static workflow group moves it
onto the job. Fix it with a key that varies on that event, such as
`github.run_id`, a narrower `if:`, or no group.

Opt out with "# collapsing-group-ok: <reason>" on the job's key line or in its
body. The reason is required. This lint is opinionated (Tier 2).
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _job_blocks,
    annotated,
    declared_events,
    group_collapse_events,
    group_has_per_ref_key,
    group_of,
    job_admitted_events,
    workflow_files,
    yaml_comment_view,
)
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position

ALLOW = "collapsing-group-ok"
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

_MESSAGE = (
    "job '{name}' keys its concurrency group on the ref. That key is empty or "
    "fixed on {events}. Every {first} run of this workflow then shares the one "
    "slot '{group}'. The job's `if:` still lets the job run there, so a sibling "
    "{first} run cancels this one or queues behind it. The cancelled run tested "
    "an unrelated commit, and its whole check battery is paid for and thrown "
    "away. Add a key that varies on {first}; github.run_id always does. Or "
    "narrow the `if:` to the events the group keys on. Or add '# "
    + ALLOW
    + ": <reason>' when the job serializes every "
    "{first} run on purpose."
)


def _block_opted_out(comment_lines: list[str], block: tuple[int, str]) -> bool:
    """True if a reason-bearing ALLOW marker sits in a real YAML comment in BLOCK.

    COMMENT_LINES blanks every character outside a comment, so a quoted scalar
    cannot opt out. Read per line, a bare marker cannot take the next line as its reason."""
    start = block[0] - 1
    window = comment_lines[start : start + len(block[1].splitlines())]
    return any(annotated(line, ALLOW) for line in window)


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """Return (line, message) for every job whose per-ref group collapses on an
    event the job's `if:` still admits.

    A file that is not valid YAML is a violation with line ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = safe_load(text)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify job "
                "concurrency groups — fix the syntax (or run actionlint) and "
                "re-check.",
            )
        ]
    if not isinstance(doc, dict):
        return []
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return []

    events = declared_events(doc)
    blocks = _job_blocks(text)
    comment_lines = yaml_comment_view(text)
    violations: list[tuple[int | None, str]] = []
    for name, cfg in jobs.items():
        if not isinstance(cfg, dict):
            continue
        group = group_of(cfg.get("concurrency"))
        if not isinstance(group, str) or not group:
            continue
        if not group_has_per_ref_key(group):
            continue  # a fully static group is the blessed serialization remedy
        collapsed = set(group_collapse_events(group, events))
        hits = sorted(collapsed & job_admitted_events(cfg.get("if"), events))
        if not hits:
            continue
        block = blocks.get(str(name))
        if block and _block_opted_out(comment_lines, block):
            continue
        violations.append(
            (
                block[0] if block else 1,
                _MESSAGE.format(
                    name=name,
                    events=" and ".join(f"a '{event}' run" for event in hits),
                    first=f"'{hits[0]}'",
                    group=group,
                ),
            )
        )
    return violations


def main() -> int:
    files = workflow_files(WORKFLOWS_DIR)
    total = 0
    for path in files:
        rel = path.relative_to(REPO_ROOT)
        for line, message in check_file(path):
            loc = f"file={rel},line={line}" if line else f"file={rel}"
            print(f"::error {loc}::{message}")
            total += 1

    if total:
        print(f"\nERROR: {total} violation(s) found.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
