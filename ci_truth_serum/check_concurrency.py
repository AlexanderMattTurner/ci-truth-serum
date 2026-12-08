#!/usr/bin/env python3
"""
Enforce explicit cancel-in-progress on every GitHub Actions concurrency group.

A `concurrency:` block without `cancel-in-progress:` defaults to false, so queued
runs pile up and a new push does not cancel an old run. The YAML does not show
that choice. Set the key to `true`, `false`, or an expression to fix it.

A reusable workflow or composite action without a `concurrency:` block is exempt,
because it inherits cancellation from its caller. This lint is opinionated
(Tier 2): it asks for an explicit value and does not choose one.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _job_blocks,
    concurrency_line,
    job_concurrency_line,
    opted_out,
    workflow_files,
)
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "cancel-in-progress-not-required"
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

_MESSAGE = (
    "concurrency: block is missing cancel-in-progress — it silently defaults "
    "to false, queuing runs instead of cancelling on new pushes. Set it "
    "explicitly to true, false, or an expression such as "
    "'${{ github.event_name == \"pull_request\" }}'."
)


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """Return (line, message) for every workflow or job concurrency block that
    omits cancel-in-progress.

    A file that is not valid YAML is a violation with line ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = safe_load(text)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify "
                "cancel-in-progress on concurrency blocks — fix the syntax (or run "
                "actionlint) and re-check.",
            )
        ]
    if not isinstance(doc, dict) or opted_out(text, OPT_OUT):
        return []

    violations: list[tuple[int | None, str]] = []
    conc = doc.get("concurrency")
    if isinstance(conc, dict) and "cancel-in-progress" not in conc:
        violations.append((concurrency_line(text), _MESSAGE))

    blocks = _job_blocks(text)
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for name, cfg in jobs.items():
            if not isinstance(cfg, dict):
                continue
            job_conc = cfg.get("concurrency")
            if isinstance(job_conc, dict) and "cancel-in-progress" not in job_conc:
                block = blocks.get(str(name))
                fallback = block[0] if block else concurrency_line(text)
                line = job_concurrency_line(block, fallback)
                violations.append((line, f"job '{name}': {_MESSAGE}"))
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
