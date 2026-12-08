"""Answer for two checks: "does a failure of this workflow reach a person?".

check_cron_alert_coverage asks it of a scheduled workflow, and
check_failure_notifier_coverage asks it of a push or schedule workflow. A failure
reaches a person by one of four routes:

  1. SELF-NOTIFY: a notification step of its own that a failure can reach.
  2. WATCHED: a notifier lists its name in `on.workflow_run.workflows`.
  3. PR SURFACE: it also runs on a PR trigger, so a failure shows as a check.
  4. OPT-OUT: `# cron-alert: false  # <reason>` on the `schedule:` or `push:` key.

`unrouted_scheduled` ignores route 3, because a cron run has no PR.
`needs_tree_notifier` ignores route 2, because it decides what the notifier list
must hold.

A gate reaches the failure path when it holds `failure()`, `cancelled()` or
`always()`, or a status comparison such as `!= 'success'` or `== 'failure'`. A
gate with `success()`, or only `== 'success'` or `!= 'failure'`, blocks it. A
notification step counts only when its own gate or its job's gate reaches the failure
path. So a step with no `if:`, in a job with no `if:`, does not count. GitHub stops a
job at its first failed step, so that step never runs on the failure.
"""

import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import parse_optout_marker  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    LINE_KEY,
    PR_TRIGGERS,
    has_trigger,
    unwrap_expression,
    workflow_triggers,
)
from _cts_yaml_views import key_block_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position


# Both lints share one list, so a sink that one of them knows, the other knows.
NOTIFIER_PATTERNS = (
    r"notif",
    r"ntfy",
    r"slack",
    r"pagerduty",
    r"opsgenie",
    r"victorops",
    r"discord",
    r"telegram",
    r"mattermost",
    r"webhook",
    r"\bsms\b",
    r"smtp",
    r"send[-_]?e?mail",
    r"sendmail",
    r"gh\s+issue\s+create",
    # Any issue verb, because a house script such as
    # `manage-release-failure-issue.sh` also files an issue. The verb keeps a bare
    # mention out. The bounded gap of one class stops exponential backtracking.
    r"(?:create|open|file|manage|report)[\w.\- ]{0,40}?issues?\b",
    r"issue_write",
)


def notifier_matcher(extra_patterns: Iterable[str] = ()) -> "re.Pattern[str]":
    """The pattern for a notification sink. EXTRA_PATTERNS add to the defaults."""
    return re.compile(
        "|".join(f"(?:{p})" for p in (*NOTIFIER_PATTERNS, *extra_patterns)),
        re.IGNORECASE,
    )


def step_text(step: dict) -> str:
    """The fields of a workflow step that can name a notification sink."""
    return " ".join(str(step.get(key, "")) for key in ("uses", "name", "run"))


MARKER = "cron-alert"

# The covered triggers, which are also the keys that may hold an opt-out.
MONITORED_TRIGGERS = ("push", "schedule")

_REACHING_CALLS = re.compile(r"\b(?:failure|cancelled|always)\s*\(\s*\)")
_BLOCKING_CALLS = re.compile(r"\bsuccess\s*\(\s*\)")
# For example `needs.x.result == 'failure'`.
_STATUS_COMPARISON = re.compile(
    r"\.(?:result|conclusion|outcome)\s*(?P<op>==|!=)\s*['\"](?P<value>[\w-]+)['\"]"
)

REACHABLE, BLOCKED, NEUTRAL = "reachable", "blocked", "neutral"


def _points_at_failure(op: str, value: str) -> bool:
    """True when one status comparison can hold on a failure path."""
    return (value != "success") if op == "==" else (value == "success")


def gate_direction(gate: object) -> str:
    """REACHABLE, BLOCKED or NEUTRAL: where an `if:` points for the failure path."""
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
    """Every notification step. A job-level `uses:` is one step with job gates."""
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return []

    found: list[dict] = []
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        job_gate = job.get("if", "")
        job_line = job.get(LINE_KEY, 1)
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
                    "line": step.get(LINE_KEY, job_line),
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
    """True when no gate blocks the failure path and one points at it."""
    directions = _directions(notifier)
    return BLOCKED not in directions and REACHABLE in directions


def is_failure_blocked(notifier: dict) -> bool:
    """True when a gate on the path holds only on success."""
    return BLOCKED in _directions(notifier)


def names_a_sink(doc: dict, matcher: "re.Pattern[str]") -> bool:
    """True when the workflow names a sink anywhere. Gates do not matter here."""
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
    """True when DOC has `on.workflow_run` and names a notification sink."""
    if not isinstance(doc, dict) or not has_trigger(doc, "workflow_run"):
        return False
    return names_a_sink(doc, matcher)


def notifier_list(doc: object) -> list[str] | None:
    """The `on.workflow_run.workflows` list, or None when it is malformed."""
    triggers = workflow_triggers(doc)
    workflow_run = triggers.get("workflow_run") if isinstance(triggers, dict) else None
    workflows = (
        workflow_run.get("workflows") if isinstance(workflow_run, dict) else None
    )
    if isinstance(workflows, list) and all(isinstance(w, str) for w in workflows):
        return workflows
    return None


def watched_names(docs: list[dict], matcher: "re.Pattern[str]") -> set[str]:
    """The union of the names that the notifiers in DOCS watch."""
    watched: set[str] = set()
    for doc in docs:
        if not is_notifier(doc, matcher):
            continue
        watched |= set(notifier_list(doc) or [])
    return watched


def optout_marker(text: str) -> tuple[str | None, str | None]:
    """The opt-out marker as `(reason, error)`, read only from trigger keys."""
    lines = [line for key in MONITORED_TRIGGERS for line in key_block_lines(text, key)]
    return parse_optout_marker(lines, MARKER)


def has_pr_surface(doc: object) -> bool:
    """True when a failure shows as a check run on a pull request."""
    return has_trigger(doc, *PR_TRIGGERS)


def self_notifies(doc: dict, matcher: "re.Pattern[str]") -> bool:
    """True when a failure can reach a notification step of its own."""
    return any(is_failure_reachable(n) for n in notifier_steps(doc, matcher))


@dataclass(frozen=True)
class Routing:
    """The routes this workflow has. `marker_error` marks an opt-out with no reason."""

    self_notify: bool
    watched: bool
    pr_surface: bool
    opted_out: bool
    marker_error: str | None


def routing(
    doc: dict, text: str, matcher: "re.Pattern[str]", watched: set[str] | None = None
) -> Routing:
    """The routes. WATCHED matches `name:`, so an unnamed workflow is not watched."""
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
    """True when the failures of a scheduled workflow reach nobody."""
    return not (route.self_notify or route.watched or route.opted_out)


def needs_tree_notifier(route: Routing) -> bool:
    """True when the failures reach nobody unless a notifier watches the workflow."""
    return not (route.self_notify or route.pr_surface or route.opted_out)
