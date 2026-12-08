"""One SSOT for the question "is this workflow's failure routed to a human?".

`check_cron_alert_coverage` and `check_failure_notifier_coverage` both read this
answer, so the two lints cannot disagree. Each of four routes is enough:
  1. SELF-NOTIFY: the workflow has a notification step that a failure reaches.
  2. WATCHED: a notifier lists the workflow's name in `on.workflow_run.workflows`.
  3. PR SURFACE: a `pull_request` trigger shows the failure as a check on the PR.
  4. OPT-OUT: a `# cron-alert: false  # <reason>` on `schedule:` or `push:`.

A notifier counts only when its own gate or its job's gate points at failure:
`failure()`, `cancelled()` or `always()`, or a `.result`-style comparison such as
`!= 'success'` or `== 'failure'`. A gate with only `success()` or `== 'success'`
BLOCKS the failure path. An ungated step does not count either, because GitHub
stops a job at its first failed step.

`_cts_linecheck.NOTIFIER_PATTERNS` holds what counts as a notification, and each lint
extends it through `--notifier-pattern`.
"""

import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    has_trigger,
    key_block_lines,
    parse_optout_marker,
    step_text,
    unwrap_expression,
    workflow_triggers,
)
from _cts_workflow import PR_TRIGGERS  # noqa: E402,I001  # pylint: disable=wrong-import-position

MARKER = "cron-alert"

# The triggers that this module covers, and the keys that may hold an opt-out.
# `push` is here because a push-only workflow has no `schedule:` key.
MONITORED_TRIGGERS = ("push", "schedule")

# The status functions that put an expression on the failure path, and the one
# that takes it off.
_REACHING_CALLS = re.compile(r"\b(?:failure|cancelled|always)\s*\(\s*\)")
_BLOCKING_CALLS = re.compile(r"\bsuccess\s*\(\s*\)")
# A comparison against a job/step status: `needs.x.result == 'failure'`,
# `steps.y.outcome != 'success'`, `needs.z.result == "cancelled"`.
_STATUS_COMPARISON = re.compile(
    r"\.(?:result|conclusion|outcome)\s*(?P<op>==|!=)\s*['\"](?P<value>[\w-]+)['\"]"
)

REACHABLE, BLOCKED, NEUTRAL = "reachable", "blocked", "neutral"


def _points_at_failure(op: str, value: str) -> bool:
    """True when one `.result`-style comparison can hold on a failure path:
    `== '<anything but success>'`, or `!= 'success'`."""
    return (value != "success") if op == "==" else (value == "success")


def gate_direction(gate: object) -> str:
    """Which way an `if:` expression points relative to the failure path.

    REACHABLE: the gate can be true after a failure. BLOCKED: the gate is true
    only on success. NEUTRAL: the gate says nothing about status, or is absent.
    """
    text = unwrap_expression(gate)
    if not text:
        return NEUTRAL

    comparisons = [
        (m.group("op"), m.group("value").lower())
        for m in _STATUS_COMPARISON.finditer(text)
    ]
    if _REACHING_CALLS.search(text) or any(
        _points_at_failure(op, value) for op, value in comparisons
    ):
        return REACHABLE
    if _BLOCKING_CALLS.search(text) or comparisons:
        return BLOCKED
    return NEUTRAL


def notifier_steps(doc: dict, matcher: "re.Pattern[str]") -> list[dict]:
    """Every notification step in the workflow, each as
    `{"line", "job", "name", "step_gate", "job_gate"}`.

    A job-level `uses:` is one pseudo-step, and both of its gates are the job's.
    """
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return []

    found: list[dict] = []
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        job_gate = job.get("if", "")
        job_line = job.get("__line__", 1)
        if isinstance(job.get("uses"), str) and matcher.search(job["uses"]):
            found.append(
                {
                    "line": job_line,
                    "job": str(job_name),
                    "name": job["uses"],
                    "step_gate": job_gate,
                    "job_gate": job_gate,
                }
            )
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict) or not matcher.search(step_text(step)):
                continue
            found.append(
                {
                    "line": step.get("__line__", job_line),
                    "job": str(job_name),
                    "name": str(step.get("name") or step.get("uses") or "run step"),
                    "step_gate": step.get("if", ""),
                    "job_gate": job_gate,
                }
            )
    return found


def _directions(notifier: dict) -> tuple[str, str]:
    return gate_direction(notifier["step_gate"]), gate_direction(notifier["job_gate"])


def is_failure_reachable(notifier: dict) -> bool:
    """True when no gate on the notifier's path blocks failure and one points at it."""
    directions = _directions(notifier)
    return BLOCKED not in directions and REACHABLE in directions


def is_failure_blocked(notifier: dict) -> bool:
    """True when a gate on the notifier's own path holds ONLY on success."""
    return BLOCKED in _directions(notifier)


def names_a_sink(doc: dict, matcher: "re.Pattern[str]") -> bool:
    """True when any text in the workflow that can name a notification sink does.

    The scan ignores gates, because it finds notifiers, not reachable steps.
    """
    if matcher.search(str(doc.get("name", ""))):
        return True
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return False
    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        if matcher.search(step_text(job)):
            return True
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        if any(
            isinstance(step, dict) and matcher.search(step_text(step)) for step in steps
        ):
            return True
    return False


def is_notifier(doc: object, matcher: "re.Pattern[str]") -> bool:
    """True when DOC is a failure-notifier workflow: it observes other workflows
    (`on.workflow_run`) AND names a notification sink.

    The trigger test excludes a CI workflow with a Slack step. The sink test
    excludes a `workflow_run` consumer such as an artifact collector.
    """
    if not isinstance(doc, dict) or not has_trigger(doc, "workflow_run"):
        return False
    return names_a_sink(doc, matcher)


def notifier_list(doc: object) -> list[str] | None:
    """The notifier's `on.workflow_run.workflows` list, or None when the
    document doesn't carry one (a malformed notifier is a finding)."""
    triggers = workflow_triggers(doc)
    workflow_run = triggers.get("workflow_run") if isinstance(triggers, dict) else None
    workflows = (
        workflow_run.get("workflows") if isinstance(workflow_run, dict) else None
    )
    if isinstance(workflows, list) and all(isinstance(w, str) for w in workflows):
        return workflows
    return None


def watched_names(docs: list[dict], matcher: "re.Pattern[str]") -> set[str]:
    """The UNION of the workflow names that the notifiers in DOCS watch."""
    watched: set[str] = set()
    for doc in docs:
        if not is_notifier(doc, matcher):
            continue
        watched |= set(notifier_list(doc) or [])
    return watched


def optout_marker(text: str) -> tuple[str | None, str | None]:
    """The `# cron-alert: false  # <reason>` opt-out on this workflow's monitored
    trigger keys, as `(reason, error)` — see `_cts_linecheck.parse_optout_marker`.

    Only the `schedule:` and `push:` key blocks hold the marker, so it means the
    same to both lints. A marker in a job or a step does not count.
    """
    lines = [line for key in MONITORED_TRIGGERS for line in key_block_lines(text, key)]
    return parse_optout_marker(lines, MARKER)


def has_pr_surface(doc: object) -> bool:
    """True when a failure of this workflow lands as a check run on a pull
    request, which is a human-visible surface needing no notification."""
    return has_trigger(doc, *PR_TRIGGERS)


def self_notifies(doc: dict, matcher: "re.Pattern[str]") -> bool:
    """True when the workflow carries its own notification step a failure can
    actually reach."""
    return any(is_failure_reachable(n) for n in notifier_steps(doc, matcher))


@dataclass(frozen=True)
class Routing:
    """Which of the four routes to a human this one workflow has.

    `marker_error` is set when an opt-out marker states no usable reason. Then
    `opted_out` is False.
    """

    self_notify: bool
    watched: bool
    pr_surface: bool
    opted_out: bool
    marker_error: str | None


def routing(
    doc: dict, text: str, matcher: "re.Pattern[str]", watched: set[str] | None = None
) -> Routing:
    """How this workflow's failures reach a human, if they do.

    WATCHED is the set from `watched_names`, matched on the workflow's `name:`.
    So an unnamed workflow is never watched.
    """
    reason, marker_error = optout_marker(text)
    name = doc.get("name")
    return Routing(
        self_notify=self_notifies(doc, matcher),
        watched=isinstance(name, str) and name in (watched or set()),
        pr_surface=has_pr_surface(doc),
        opted_out=bool(reason),
        marker_error=marker_error,
    )


def unrouted_scheduled(route: Routing) -> bool:
    """True when a SCHEDULED workflow's failures reach nobody.

    The PR surface is no route here, because a cron run has no pull request.
    """
    return not (route.self_notify or route.watched or route.opted_out)


def needs_tree_notifier(route: Routing) -> bool:
    """True when this workflow's failures reach nobody unless a notifier watches it.

    WATCHED is no route here, because this predicate decides what the notifier's
    list must hold. Credit for the list's current contents would make it vacuous.
    """
    return not (route.self_notify or route.pr_surface or route.opted_out)
