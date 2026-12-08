#!/usr/bin/env python3
"""Fail a multi-cron workflow whose jobs cannot tell one cron from another.

Every cron a workflow declares starts EVERY job in that file that is eligible for
the schedule event. So a job gated `github.event_name == 'schedule'` runs on all
of them, and a second cron silently multiplies what the first one runs. A file
with one distinct cron is exempt. A file with two or more has three obligations:

  1. A schedule-gated job names its cron (`github.event.schedule == '13 5 * * 1'`).
     The bare event-name test fails only when the `if:` names no declared cron.
     A comparison to a cron the file does NOT declare is a finding too.
  2. Some job answers every declared cron: a gated job names it, or a job runs
     on every fire.
  3. A job that runs on every fire carries `# multi-cron-ok: <reason>` on its
     key line or a direct-child line. A placeholder reason such as "n/a" fails.
     Such a job has no `if:` (or `always()` / `true`) and no `needs:`. A job
     gated only by `needs:` inherits the gates of its dependencies.

A job names a cron when the cron is a quoted literal in its `if:` outside a `!=`
comparison. The check ignores the passed file list and reads every workflow.
"""

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import is_placeholder_reason  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_required_checks import _classification_text  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    LINE_KEY,
    LineLoader,
    _job_blocks,
    unwrap_expression,
    workflow_triggers,
)

# pre-commit runs the hook from the consumer repo root. Tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

MARKER = "multi-cron-ok"

# The bare event-name test, as an `==` in either operand order and quote style.
_BARE_SCHEDULE = re.compile(
    r"github\.event_name\s*==\s*['\"]schedule['\"]"
    r"|['\"]schedule['\"]\s*==\s*github\.event_name"
)

# A `github.event.schedule == '<literal>'` comparison, either operand order.
_SCHEDULE_EQ = re.compile(
    r"github\.event\.schedule\s*==\s*(?P<q>['\"])(?P<lit>[^'\"]*)(?P=q)"
    r"|(?P<q2>['\"])(?P<lit2>[^'\"]*)(?P=q2)\s*==\s*github\.event\.schedule"
)

# Reads the marker's reason, so a placeholder can fail. As in
# `_cts_annotations.annotation_re`, a longer slug (`# not-multi-cron-ok:`) does not match.
_MARKER_READER = re.compile(
    rf"#(?:[^\r\n]*[^\w\r\n-])?{MARKER}\s*:\s*(?P<reason>[^\r\n]*)$"
)


def _names(expr: str, cron: str) -> bool:
    """True when the `if:` expression EXPR holds CRON as a quoted literal outside
    a `!=` comparison, so `contains(fromJSON(...))` counts."""
    for quote in ("'", '"'):
        literal = f"{quote}{cron}{quote}"
        start = 0
        while (idx := expr.find(literal, start)) != -1:
            start = idx + 1
            before = expr[:idx].rstrip()
            after = expr[idx + len(literal) :].lstrip()
            if before.endswith("!=") or after.startswith("!="):
                continue
            return True
    return False


def _phantom_literals(expr: str, declared: set[str]) -> list[str]:
    """The literals that EXPR compares `github.event.schedule` to, and that
    DECLARED does not hold. Each one is a gate that never fires."""
    literals = []
    for match in _SCHEDULE_EQ.finditer(expr):
        lit = match.group("lit")
        if lit is None:
            lit = match.group("lit2")
        if lit not in declared and lit not in literals:
            literals.append(lit)
    return literals


def _marker_state(scoped_lines: str) -> tuple[bool, str | None]:
    """(marker present, error detail) for a job's classification lines. The
    detail is set when the reason is a placeholder such as "n/a"."""
    details = []
    for line in scoped_lines.splitlines():
        match = _MARKER_READER.search(line)
        if not match:
            continue
        reason = match.group("reason").strip().lstrip("#").strip()
        if not is_placeholder_reason(reason):
            return True, None
        details.append(f"states only {reason!r}" if reason else "carries no reason")
    if details:
        return True, details[0]
    return False, None


def violations(text: str) -> list[tuple[int, str]]:
    """(1-based line, message) for every multi-cron-gating violation in one workflow."""
    try:
        doc = yaml.load(text, Loader=LineLoader)
    except yaml.YAMLError as err:
        return [
            (
                1,
                "could not parse as YAML "
                f"({str(err).partition(chr(10))[0]}); cannot verify that this "
                "workflow's jobs can tell one cron from another — fix the "
                "syntax (or run actionlint) and re-check.",
            )
        ]
    if not isinstance(doc, dict):
        return []
    triggers = workflow_triggers(doc)
    if not isinstance(triggers, dict):
        return []
    schedule = triggers.get("schedule")
    if not isinstance(schedule, list):
        return []
    crons = [
        (str(entry["cron"]), entry.get(LINE_KEY, 1))
        for entry in schedule
        if isinstance(entry, dict) and "cron" in entry
    ]
    declared = {cron for cron, _ in crons}
    if len(declared) < 2:
        return []
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return []

    blocks = _job_blocks(text)
    example = crons[0][0]
    answered: set[str] = set()
    found: list[tuple[int, str]] = []
    for name, cfg in jobs.items():
        if name == LINE_KEY or not isinstance(cfg, dict):
            continue
        block = blocks.get(str(name))
        line = block[0] if block else 1
        expr = None if cfg.get("if") is None else unwrap_expression(cfg["if"])
        # `always()` and `true` gate nothing, so the job is judged as ungated.
        if expr is not None and expr.lower() not in ("always()", "true"):
            named = {cron for cron in declared if _names(expr, cron)}
            answered |= named
            for phantom in _phantom_literals(expr, declared):
                found.append(
                    (
                        line,
                        f"job '{name}' compares `github.event.schedule` to "
                        f"'{phantom}', a cron this workflow does not declare — "
                        "the comparison can never be true, so the job never "
                        "fires on it. Declare that cron, or fix the "
                        "comparison to one of the declared crons.",
                    )
                )
            if not named and _BARE_SCHEDULE.search(expr):
                answered |= declared
                found.append(
                    (
                        line,
                        f"job '{name}' gates on `github.event_name == "
                        f"'schedule'` alone, but this workflow declares "
                        f"{len(declared)} crons and GitHub starts every "
                        "schedule-eligible job on EVERY cron fire — this job "
                        "runs for all of them. Name the cron(s) it answers to "
                        f"instead: `github.event.schedule == '{example}'`.",
                    )
                )
            continue
        if (expr is None or expr.lower() == "true") and cfg.get("needs"):
            # GitHub skips a job whose dependency was skipped, so the gates of
            # its `needs:` decide which crons reach it. `always()` breaks that.
            continue
        # This job starts on EVERY cron fire. The marker records that it is deliberate.
        answered |= declared
        present, detail = _marker_state(_classification_text(block[1]) if block else "")
        if detail:
            found.append(
                (
                    line,
                    f"`# {MARKER}:` on job '{name}' {detail}. The reason IS "
                    f"the marker — write `# {MARKER}: <why this job answers "
                    "to every cron>` so a reviewer can check the argument "
                    "instead of the annotation.",
                )
            )
        elif not present:
            found.append(
                (
                    line,
                    f"job '{name}' has no cron-distinguishing `if:` in a "
                    f"workflow with {len(declared)} crons, so every one of "
                    "them starts it. "
                    "Gate it on the cron(s) it answers to (`if: "
                    f"github.event.schedule == '{example}'`), or annotate "
                    f"`# {MARKER}: <reason>` on the job if it genuinely "
                    "answers to every schedule.",
                )
            )

    reported: set[str] = set()
    for cron, cron_line in crons:
        if cron in answered or cron in reported:
            continue
        reported.add(cron)
        found.append(
            (
                cron_line,
                f"cron '{cron}' is declared but no job's `if:` names it — "
                "it fires and starts none of the schedule-gated jobs, a "
                "schedule nobody answers to. Gate a job on "
                f"`github.event.schedule == '{cron}'`, or delete the cron.",
            )
        )
    return sorted(found)


def main() -> int:
    total = 0
    for path in workflow_files(WORKFLOWS_DIR):
        rel = path.relative_to(REPO_ROOT)
        for line, message in violations(path.read_text(encoding="utf-8")):
            print(f"::error file={rel},line={line}::{message}")
            total += 1
    if total:
        print(f"\nERROR: {total} multi-cron-gating violation(s) found.")
        print(
            "GitHub starts every schedule-eligible job on every cron fire — "
            "a job that cannot name its cron runs on all of them."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
