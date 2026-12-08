"""Answer one question for two checks: "does a failure of this workflow reach a person?".

check_cron_alert_coverage asks it of a scheduled workflow.
check_failure_notifier_coverage asks it of each push or schedule workflow, to find
the workflows that the tree notifier must still watch. With two answers, a
repository can hear that a workflow it opted out must be watched, or that a
workflow that already pages on its own must page twice.

A failure reaches a person by one of four routes:

  1. SELF-NOTIFY: the workflow has its own notification step that a failure can
     reach (`is_failure_reachable`).
  2. WATCHED: a failure-notifier workflow lists the display name of this workflow
     in `on.workflow_run.workflows`.
  3. PR SURFACE: the workflow also runs on `pull_request` or `pull_request_target`,
     so a failure shows as a check on the PR that caused it.
  4. OPT-OUT: a `# cron-alert: false  # <reason>` marker on the `schedule:` or
     `push:` key states why nobody needs to know.

The two callers credit routes 2 and 3 differently, so each one has its own
predicate:

  * `unrouted_scheduled` (check_cron_alert_coverage) does not credit the PR
    surface. A cron run has no PR, so a check on a different PR says nothing about
    the run that failed.
  * `needs_tree_notifier` (check_failure_notifier_coverage) does not credit route 2.
    That caller finds the workflows that the notifier list must hold, so a credit
    for the current list would make each list cover itself.

Route 1 counts only when a failure can reach the step. A gate counts as
failure-directed when one of these is true:

  * The expression holds `failure()`, `cancelled()` or `always()`.
  * A `.result`, `.conclusion` or `.outcome` comparison points AT failure: `!=
    'success'`, `== 'failure'`, `== 'cancelled'` or `== 'timed_out'`.

A gate that calls `success()`, or whose only such comparison is `== 'success'` or
`!= 'failure'`, BLOCKS the failure path, so the step does not count. A last step
with no `if:` does not count either: GitHub stops a job at its first failed step,
so that step never runs on the failure.

The notification patterns are in `NOTIFIER_PATTERNS` below, and both checks add to
them with `--notifier-pattern`.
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


# What counts as routing a failure to a human. One SSOT because two lints ask the
# same question from opposite ends: check_cron_alert_coverage asks "does this
# scheduled workflow contain a sink?", check_failure_notifier_coverage asks "is
# this workflow_run workflow the failure notifier?". A sink taught to one is a
# sink to the other, so separate lists would let a repo's house sink be
# recognized on one side and invisible on the other.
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
    # Any issue-management verb, not `create` alone: a tracker issue opened,
    # filed, or reopened on failure routes to a human exactly the same way, and
    # repos wrap the call in a house script whose name never carries the literal
    # `gh issue create` (`manage-release-failure-issue.sh open`). The leading verb
    # is what keeps this from matching every step that merely mentions an issue;
    # the gap is a bounded lazy run of one token class (no nested quantifier), so
    # a long non-matching identifier cannot backtrack exponentially.
    r"(?:create|open|file|manage|report)[\w.\- ]{0,40}?issues?\b",
    r"issue_write",
)


def notifier_matcher(extra_patterns: Iterable[str] = ()) -> "re.Pattern[str]":
    """The compiled alternation recognizing a notification sink. EXTRA_PATTERNS
    are added to (never substituted for) the defaults, so naming a house sink can
    never silently un-recognize the sinks already matched."""
    return re.compile(
        "|".join(f"(?:{p})" for p in (*NOTIFIER_PATTERNS, *extra_patterns)),
        re.IGNORECASE,
    )


def step_text(step: dict) -> str:
    """The fields of a workflow step that can name a notification sink."""
    return " ".join(str(step.get(key, "")) for key in ("uses", "name", "run"))


MARKER = "cron-alert"

# The triggers whose failures this doctrine covers, and the keys an opt-out
# marker may be attached to. `schedule:` is where the marker normally sits; a
# push-only workflow has no schedule key, and would otherwise have no way to say
# "this failure deliberately goes nowhere" at all.
MONITORED_TRIGGERS = ("push", "schedule")

# The status functions that put an expression on the failure path (`always()`
# runs the step whatever happened, so it covers failure too) and the one that
# takes it off.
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

    REACHABLE — the gate can be true when something failed. BLOCKED — the gate
    is true only on success, so nothing behind it ever reports a failure.
    NEUTRAL — the gate says nothing about status (an inputs/event/outputs test,
    or no gate at all); on its own that is not coverage, because an ungated step
    in a failed job is skipped.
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

    A job-level `uses:` (a reusable notifier workflow) is reported as a single
    pseudo-step whose two gates are both the job's own — it has no inner step to
    carry a second one.
    """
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
    """True when a notifier actually fires on the failure path: neither its own
    gate nor its job's blocks failure, and at least one of the two points at it.
    """
    directions = _directions(notifier)
    return BLOCKED not in directions and REACHABLE in directions


def is_failure_blocked(notifier: dict) -> bool:
    """True when a gate on the notifier's own path holds ONLY on success — the
    inert-notifier defect, as opposed to a notifier merely gated on something
    unrelated to status (an output, an event name), which is NEUTRAL."""
    return BLOCKED in _directions(notifier)


def names_a_sink(doc: dict, matcher: "re.Pattern[str]") -> bool:
    """True when any text in the workflow that can name a notification sink does.

    Scans the workflow's own `name:`, then each job's `name:`/`uses:` and each of
    its steps — gate-blind on purpose, because this answers "what kind of
    workflow is this?" (notifier discovery), not "does a failure reach it?".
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

    Both halves are required. Without the trigger test, an ordinary CI workflow
    with a Slack step is mistaken for the notifier; without the sink test, an
    unrelated `workflow_run` consumer (an artifact collector, a coverage
    uploader) is held to the notifier's coverage invariant.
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
    """Every workflow display name any notifier in DOCS watches — the UNION,
    since two notifiers may legitimately split the tree between them."""
    watched: set[str] = set()
    for doc in docs:
        if not is_notifier(doc, matcher):
            continue
        watched |= set(notifier_list(doc) or [])
    return watched


def optout_marker(text: str) -> tuple[str | None, str | None]:
    """The `# cron-alert: false  # <reason>` opt-out on this workflow's monitored
    trigger keys, as `(reason, error)` — see `_cts_annotations.parse_optout_marker`.

    The marker is read from the `schedule:` and `push:` key blocks, so one
    marker means the same thing to both lints: this workflow's failures are
    deliberately routed nowhere. A marker buried in a job or a step is not a
    classification of the trigger and does not count.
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

    `marker_error` is set when an opt-out marker is present but states no usable
    reason; `opted_out` is then False, because a marker nobody can check is not
    a decision anyone made.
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

    WATCHED is the set of names the tree's notifiers list (`watched_names`);
    membership is judged on the workflow's `name:`, so an unnamed workflow is
    never credited — which is correct, since the notifier list would have to
    carry GitHub's file-path fallback instead, and that is separately flagged.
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

    The PR surface is deliberately not a route here: a cron fire has no pull
    request, so a check run on some unrelated PR reports nothing about the run
    that failed at 3am.
    """
    return not (route.self_notify or route.watched or route.opted_out)


def needs_tree_notifier(route: Routing) -> bool:
    """True when this workflow's failures reach nobody unless a notifier watches
    it — the residual the notifier's `workflows:` list has to cover.

    Being watched is deliberately not a route here: this is the predicate that
    decides what the list must contain, and crediting the list's current
    contents would make it assert only that it covers itself.
    """
    return not (route.self_notify or route.pr_surface or route.opted_out)
