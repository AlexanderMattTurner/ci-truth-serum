#!/usr/bin/env python3
"""Fail a scheduled workflow whose failures reach nobody.

A workflow that `on.schedule:` starts has no PR, no check run and no reviewer. Its
failure shows only in the Actions tab, so a guard that fails for six weeks looks
the same as a guard that passes. Each scheduled workflow must send its failures to
a person, or carry an opt-out marker that states why nobody needs to know.

`_cts_failure_routing` decides "sends its failures to a person", so this check and
check_failure_notifier_coverage cannot ask for opposite things. A scheduled
workflow passes when one of these is true:

  * It has its own notification step that a failure can REACH. A step that
    `if: success()` gates, or a step in a job that `needs.build.result ==
    'success'` gates, never runs on a failure. `_cts_failure_routing.gate_direction`
    decides, and its docstring gives the full gate grammar.
  * A failure-notifier workflow lists its `name:` in `on.workflow_run.workflows`.
  * It carries a `# cron-alert: false  # <reason>` marker on the `schedule:` (or
    `push:`) key line or on a direct child line. A missing reason, or a reason that
    says nothing ("n/a", "none", "not needed"), is a failure.

A run on a pull request does not count here. A cron run has no pull request, so a
green check on a PR says nothing about the run that failed at 3am.

A notification step is a step whose `uses:`, `name:` or `run:` matches one of
`_cts_failure_routing.NOTIFIER_PATTERNS`, case-insensitive:

    notif  ntfy  slack  pagerduty  opsgenie  victorops  discord  telegram
    mattermost  webhook  sms  smtp  send[-_]?e?mail  sendmail
    gh issue create  <verb>-<...>-issue  issue_write

Each `--notifier-pattern REGEX` (repeatable) adds a pattern to these defaults.

The check fails closed. A repository that sends its cron failures nowhere by
decision says so with `--allow-unrouted`. That flag only stops the finding for a
scheduled workflow with no route at all. A malformed `# cron-alert:` marker, and a
notifier that a success-only gate blocks, are still findings.

The check reads every workflow, like the other workflow checks, and ignores the
file list that it gets.
"""

import argparse
import re
import sys
from collections.abc import Collection
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_failure_routing import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    MARKER,
    is_failure_blocked,
    notifier_matcher,
    notifier_steps,
    routing,
    unrouted_scheduled,
    watched_names,
)
from _cts_files import workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import LineLoader, has_trigger  # noqa: E402,I001  # pylint: disable=wrong-import-position

# The workflow lints anchor discovery at the repo being scanned. pre-commit runs
# the hook from the consumer repo root, so cwd is that root; tests override these.
# Composite actions are NOT scanned: only a workflow can carry `on.schedule:`.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def violations(
    text: str,
    matcher: "re.Pattern[str]",
    require_alert: bool,
    watched: Collection[str] = (),
) -> list[tuple[int, str]]:
    """(1-based line, message) for every cron-alert-coverage violation in one
    workflow's source. An empty list means the workflow is either unscheduled or
    covered.

    WATCHED is the set of workflow display names the tree's failure notifiers
    list; a workflow in it is already paged for by the notifier and needs no
    notification of its own. `main` fills it in from the tree — the default
    empty set means a caller that passes one workflow in isolation simply gets
    no credit for that route, never a wrong verdict about the other three.
    """
    try:
        doc = yaml.load(text, Loader=LineLoader)
    except yaml.YAMLError as err:
        return [
            (
                1,
                "could not parse as YAML "
                f"({str(err).partition(chr(10))[0]}); cannot verify that this "
                "workflow's scheduled failures reach anyone — fix the syntax (or "
                "run actionlint) and re-check.",
            )
        ]
    if not isinstance(doc, dict) or not has_trigger(doc, "schedule"):
        return []

    anchor = _schedule_line(text)
    route = routing(doc, text, matcher, set(watched))
    if route.marker_error:
        return [(anchor, route.marker_error)]
    if not unrouted_scheduled(route):
        return []

    # Past this point nothing routes this workflow's failures anywhere. What is
    # left is to say WHY the notification it does have (if any) does not count.
    notifiers = notifier_steps(doc, matcher)

    blocked = [n for n in notifiers if is_failure_blocked(n)]
    if blocked:
        return [
            (
                blocked[0]["line"],
                "this scheduled workflow's notification step(s) sit behind a "
                f"success-only gate, so no failure can reach them — {_detail(blocked)}"
                ". That reads as coverage in review and fires exactly never on the "
                "path it exists for. Gate the notifier `if: failure()` (or on a "
                f"`.result != 'success'`), or annotate `# {MARKER}: false  "
                "# <reason>` on the `schedule:` key.",
            )
        ]
    if not require_alert:
        return []
    if notifiers:
        return [
            (
                notifiers[0]["line"],
                "this scheduled workflow's notification step(s) are gated on "
                "something other than status, so a failed run notifies nobody — "
                f"{_detail(notifiers)}. An ungated step does not help either: "
                "GitHub abandons a job at its first failed step. Add `if: "
                f"failure()`, or annotate `# {MARKER}: false  # <reason>` on the "
                "`schedule:` key.",
            )
        ]
    return [
        (
            anchor,
            "this scheduled workflow routes its failures nowhere: a cron has no "
            "PR surface, so its red is visible only to whoever opens the Actions "
            "tab. Add a notification step gated `if: failure()`, list this "
            "workflow's `name:` in a failure notifier's "
            f"`on.workflow_run.workflows`, or annotate `# {MARKER}: false  "
            "# <reason>` on the `schedule:` key.",
        )
    ]


def _detail(notifiers: list[dict]) -> str:
    """The gate pair of each named notifier, so the finding says which gate to fix."""
    return "; ".join(
        f"{n['job']} → {n['name']!r} (step if: {str(n['step_gate']) or '<none>'}, "
        f"job if: {str(n['job_gate']) or '<none>'})"
        for n in notifiers
    )


def _schedule_line(text: str) -> int:
    """The 1-based line of the `schedule:` key, the anchor for a workflow-level
    finding; 1 when the key cannot be located."""
    for num, line in enumerate(text.splitlines(), 1):
        if re.match(r"^[ \t]*schedule\s*:", line):
            return num
    return 1


def tree_watched_names(matcher: "re.Pattern[str]") -> set[str]:
    """Every workflow display name the tree's failure notifiers already watch.

    A workflow the notifier pages for needs no notification of its own, so this
    check must see the same tree check_failure_notifier_coverage does — the two
    lints reading different inputs is what let them demand opposite things of
    one workflow. A file the parser rejects is skipped here and reported by
    `violations` on its own line.
    """
    docs = []
    for path in workflow_files(WORKFLOWS_DIR):
        try:
            doc = yaml.load(path.read_text(encoding="utf-8"), Loader=LineLoader)
        except yaml.YAMLError:
            continue
        if isinstance(doc, dict):
            docs.append(doc)
    return watched_names(docs, matcher)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--notifier-pattern",
        action="append",
        default=[],
        metavar="REGEX",
        help="an additional regex recognizing a notification step (repeatable); "
        "extends the built-in patterns rather than replacing them",
    )
    parser.add_argument(
        "--allow-unrouted",
        action="store_true",
        help="pass a scheduled workflow that routes its failures nowhere at all; "
        "without it an unrouted cron is a failure, because a check that verifies "
        "nothing must not report success. A malformed marker and a notifier "
        "blocked by a success-only gate remain findings either way",
    )
    args = parser.parse_args(argv)
    require_alert = not args.allow_unrouted
    matcher = notifier_matcher(args.notifier_pattern)
    watched = tree_watched_names(matcher)

    total = 0
    for path in workflow_files(WORKFLOWS_DIR):
        rel = path.relative_to(REPO_ROOT)
        found = violations(
            path.read_text(encoding="utf-8"), matcher, require_alert, watched
        )
        for line, message in found:
            print(f"::error file={rel},line={line}::{message}")
            total += 1
    if total:
        print(f"\nERROR: {total} cron-alert-coverage violation(s) found.")
        print(
            "A scheduled workflow has no PR surface — a red nobody is told about "
            "is indistinguishable from a green."
        )
        if require_alert:
            print(
                "A repo that deliberately routes its scheduled failures nowhere "
                "passes --allow-unrouted; it keeps failing on a malformed marker "
                "and on a notifier a success-only gate blocks."
            )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
