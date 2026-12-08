#!/usr/bin/env python3
"""Forbid a concurrency group whose eviction kills a CURRENT sibling's work rather
than a superseded run's. The check reports two shapes.

SHAPE 1: a job that SKIPS still claims the slot. GitHub claims a job's slot when
it CREATES the job, BEFORE it reads the job's `if:`. So a run that skips the job
evicts the member queued there, with any `cancel-in-progress`. The victim
reports `cancelled` with every step a success. The check reports three arms:

- the group holds one value on a trigger the job serves and one it skips;
- a FIXED group sits behind an `if:` that reads the delivery (a label, the ref,
  an input), so two runs of one trigger can split;
- a run-id escape picks the run id on EVERY trigger the job serves, so the job
  is never serialized. A workflow-level group gets the same reading.

Fix: end the group `-shared` where the job serves and
`-inert-${{ github.run_id }}` where it skips. `cond && '' || …` is always inert,
because GitHub reads '' as false. Opt out with `# inert-group-ok: <reason>` per job.

SHAPE 2: a per-ref group on a required-check workflow whose `pull_request.types`
go past opened/synchronize/reopened. Those types queue several runs on ONE
commit, and GitHub keeps one running and one pending run per group. So a third
run cancels a current sibling, and its `always()` reporter goes red. Drop the
group or key it on `github.run_id`. Opt out with the file-wide `# pending-cancel-ok`.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated, annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_concurrency import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    CALLED_EVENT,
    concurrency_line,
    declared_triggers,
    group_has_run_id_escape,
    group_is_event_constant,
    group_is_per_run_on,
    group_of,
    group_separates_triggers,
    job_concurrency_line,
    job_delivery_split_triggers,
    job_skipped_triggers,
)
from _cts_files import workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_required_checks import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ALWAYS_REPORTER_SHAPE,
    TWIN_SHAPE,
    decide_gate_names,
    gating_jobs,
    mergify_check_names,
    required_check_shape,
    valid_twin_names,
)
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import _job_blocks, report_workflow_findings  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import opted_out, yaml_comment_view, yaml_marker_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_bash_ast import PathologicalInputError  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "pending-cancel-ok"
INERT_OPT_OUT = "inert-group-ok"
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

# The pull_request activity types that only fire alongside a new head SHA.
DEFAULT_PR_TYPES = frozenset({"opened", "synchronize", "reopened"})

# Substrings that key a group per-ref or per-PR. `github.ref` also covers
# `github.ref_name`, and `pull_request.number` covers the event's long form.
PER_REF_KEYS = (
    "github.ref",
    "github.head_ref",
    "pull_request.number",
    "github.event.number",
)

# A group keyed per-run is a group of one. `run_attempt` is not one, because
# concurrent runs share attempt 1.
PER_RUN_KEYS = ("github.run_id", "github.run_number")


def _storm_types(doc: dict) -> set[str]:
    """The declared pull_request(_target) activity types that fire a run WITHOUT
    a new head SHA. The shorthand `pull_request:` means the default types."""
    # PyYAML parses the bareword key `on:` as the boolean True (YAML 1.1).
    triggers = doc.get("on", doc.get(True))
    if not isinstance(triggers, dict):
        return set()  # `on: [push, pull_request]` list/scalar form → default types
    extra: set[str] = set()
    for trigger in ("pull_request", "pull_request_target"):
        cfg = triggers.get(trigger)
        if not isinstance(cfg, dict):
            continue  # `pull_request:` / `~` / `true` shorthand → default types
        types = cfg.get("types")
        if isinstance(types, str):
            types = [types]  # GitHub normalizes a scalar filter to a one-item list
        if not isinstance(types, list):
            continue
        extra |= {str(t) for t in types} - DEFAULT_PR_TYPES
    return extra


def _ref_keyed(group: object) -> bool:
    """True when a concurrency group is keyed per-ref or per-PR and NOT per-run."""
    if group is None:
        return False
    text = str(group)
    if any(key in text for key in PER_RUN_KEYS):
        return False
    return any(key in text for key in PER_REF_KEYS)


def _message(storm: set[str], basis: str) -> str:
    types = ", ".join(sorted(storm))
    return (
        "concurrency.group is keyed per-ref/per-PR on a workflow that "
        f"backs a required check ({basis}) AND declares "
        f"pull_request types beyond opened/synchronize/reopened ({types}). Those "
        "types fire extra runs on the SAME head SHA; GitHub holds at most one "
        "running + one pending run per group, so a same-SHA sibling gets "
        "cancelled — its always() reporter resolves 'cancelled' and the required "
        "check goes red on the current commit with no real failure "
        "(cancel-in-progress true or false only picks WHICH current-SHA run "
        "dies). Drop the group, or key it on github.run_id (a group of one "
        f"cannot cancel a sibling), or add '# {OPT_OUT}' if this workflow is "
        "never a required check."
    )


_INERT_MESSAGE = (
    "job '{name}' skips on a {skipped} run and runs on a {served} run, and its "
    "concurrency group '{group}' holds the same value on both. GitHub claims a "
    "job's group slot when it CREATES the job, BEFORE it reads the `if:`. So the "
    "run that skips this job still takes the slot, and GitHub evicts the member "
    "already queued there — a live run's real work, on a commit nobody "
    "superseded. cancel-in-progress does not change this; it only picks which "
    "member dies. The victim is hard to recognise, because its jobs report "
    "'cancelled' with every step completed and successful, so no log names a "
    "failure. Vary the group by the same condition the `if:` reads — end it "
    "'-shared' on the triggers the job serves and "
    "'-inert-${{{{ github.run_id }}}}' on the triggers it skips — or add "
    "'# " + INERT_OPT_OUT + ": <reason>'."
)


_DELIVERY_MESSAGE = (
    "job '{name}' holds the fixed concurrency group '{group}', and its `if:` "
    "reads the event payload, the ref or an input. So on a {trigger} run the "
    "job can run or skip, by what that one delivery carries. GitHub claims a "
    "job's group slot when it "
    "CREATES the job, BEFORE it reads the `if:`. A run that skips this job "
    "therefore evicts the run queued in that slot to do the work. Read the same "
    "condition in the group: end it '-shared' when the `if:` holds and "
    "'-inert-${{{{ github.run_id }}}}' when it does not. Or add "
    "'# " + INERT_OPT_OUT + ": <reason>'."
)

_MISFIRE_MESSAGE = (
    "{subject} chooses its concurrency group between a shared value and the "
    "run id, but it picks the run id on every trigger {scope} runs on. So the "
    "group '{group}' never holds two runs, and {scope} is never serialized. "
    "Either the condition is inverted, or the shared operand is ''. GitHub "
    "reads '' as false, so `cond && '' || <run id>` picks the run id even when "
    "cond holds. Make the condition true where {scope} runs, and give the "
    "shared operand a non-empty value such as 'shared'. Or add "
    "'# " + INERT_OPT_OUT + ": <reason>'."
)


def _shape_one_message(name: str, group: str, if_value: object, triggers) -> str | None:
    """The shape-1 finding for one job, or None.

    The arms run in the order of the module docstring. Each one answers only
    from definite readings, so it under-reports.
    """
    skipped = job_skipped_triggers(if_value, triggers)
    served = [trigger for trigger in triggers if trigger not in skipped]
    if not served:
        return None  # the job runs on no trigger
    pair = next(
        (
            (skip, serve)
            for skip in skipped
            for serve in served
            if not group_separates_triggers(group, skip, serve)
        ),
        None,
    )
    if pair is not None:
        return _INERT_MESSAGE.format(
            name=name,
            skipped=_trigger_name(pair[0]),
            served=_trigger_name(pair[1]),
            group=group,
        )
    split = [
        trigger
        for trigger in job_delivery_split_triggers(if_value, served)
        if group_is_event_constant(group, trigger.event == CALLED_EVENT)
    ]
    if split:
        return _DELIVERY_MESSAGE.format(
            name=name, group=group, trigger=_trigger_name(split[0])
        )
    if group_has_run_id_escape(group) and all(
        group_is_per_run_on(group, trigger) for trigger in served
    ):
        return _MISFIRE_MESSAGE.format(
            subject=f"job '{name}'", scope="the job", group=group
        )
    return None


def _inert_slot_violations(
    doc: dict, jobs: dict, blocks: dict, comment_lines: list[str]
) -> list[tuple[int | None, str]]:
    """Every job whose group lets a skipping run take a working run's slot, or
    whose run-id escape never shares a slot at all."""
    triggers = declared_triggers(doc)
    violations: list[tuple[int | None, str]] = []
    for name, cfg in jobs.items():
        if not isinstance(cfg, dict):
            continue
        group = group_of(cfg.get("concurrency"))
        if not isinstance(group, str) or not group:
            continue
        message = _shape_one_message(str(name), group, cfg.get("if"), triggers)
        if message is None:
            continue
        block = blocks.get(str(name))
        if block and _block_opted_out(comment_lines, block):
            continue
        violations.append(
            (job_concurrency_line(block, block[0] if block else 1), message)
        )
    return violations


def _workflow_misfire_violations(text: str, doc: dict) -> list[tuple[int | None, str]]:
    """The finding for a workflow-level group whose run-id escape picks the run
    id on every trigger the workflow declares, or an empty list.

    No job `if:` narrows the triggers it serves. An opt-out in the
    `concurrency:` block clears it.
    """
    group = group_of(doc.get("concurrency"))
    if not isinstance(group, str) or not group_has_run_id_escape(group):
        return []
    triggers = declared_triggers(doc)
    if not triggers or not all(group_is_per_run_on(group, t) for t in triggers):
        return []
    line = concurrency_line(text)
    lines = source_lines(text)
    window = _top_level_block(lines, line)
    if annotated_near(
        lines,
        line,
        INERT_OPT_OUT,
        span_end=window.stop,
        comments=yaml_marker_comments(text),
    ):
        return []
    message = _MISFIRE_MESSAGE.format(
        subject="the workflow", scope="the workflow", group=group
    )
    return [(line, message)]


def _top_level_block(lines: list[str], start: int) -> range:
    """The 0-based line indexes of the top-level key on 1-based line START and
    its body: every following line that is blank or indented."""
    end = start
    while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t"):
        end += 1
    return range(start - 1, end)


def _trigger_name(trigger) -> str:
    """A trigger written the way a workflow author reads it."""
    return (
        f"'{trigger.event}' / '{trigger.action}'"
        if trigger.action
        else f"'{trigger.event}'"
    )


def _block_opted_out(comment_lines: list[str], block: tuple[int, str]) -> bool:
    """True if a reason-bearing `# inert-group-ok:` sits in a real YAML comment
    inside the job's block. COMMENT_LINES is the file's comment view."""
    start = block[0] - 1
    window = comment_lines[start : start + len(block[1].splitlines())]
    return any(annotated(line, INERT_OPT_OUT) for line in window)


def check_file(
    path: Path, mergify: frozenset[str] = frozenset()
) -> list[tuple[int | None, str]]:
    """Return (line, message) for every violation of either shape in PATH.

    MERGIFY holds the check names a Mergify config gates on. A file that PyYAML
    cannot parse is a finding at line ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = safe_load(text)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify "
                "concurrency-group safety against same-SHA pending-cancellation — "
                "fix the syntax (or run actionlint) and re-check.",
            )
        ]
    if not isinstance(doc, dict) or opted_out(text, OPT_OUT):
        return []

    jobs = doc.get("jobs", {})
    if not isinstance(jobs, dict):
        return []
    blocks = _job_blocks(text)
    comment_lines = yaml_comment_view(text)
    violations = _inert_slot_violations(doc, jobs, blocks, comment_lines)
    violations += _workflow_misfire_violations(text, doc)

    storm = _storm_types(doc)
    if not storm:
        return (
            violations  # one run per SHA — a ref-keyed group only supersedes older SHAs
        )

    heuristic = required_check_shape(jobs, doc)
    marked = gating_jobs(blocks, jobs, mergify)
    if not (heuristic or marked):
        return (
            violations  # not a required-check shape — a reddened cancel self-describes
        )
    basis = heuristic or "the '# required-check: true' marker or Mergify"

    if _ref_keyed(group_of(doc.get("concurrency"))):
        violations.append(
            (concurrency_line(text), f"workflow-level {_message(storm, basis)}")
        )

    # An always() reporter reads every job's result, so it judges every job. A
    # twin reads only its gates, so it judges the gates, the twins and the marked jobs.
    if heuristic == ALWAYS_REPORTER_SHAPE:
        judged = jobs
    else:
        names = set(marked)
        if heuristic == TWIN_SHAPE:
            names |= decide_gate_names(jobs) | set(valid_twin_names(jobs, doc))
        judged = {name: jobs[name] for name in names if name in jobs}
    for name, cfg in judged.items():
        if not isinstance(cfg, dict):
            continue
        if _ref_keyed(group_of(cfg.get("concurrency"))):
            block = blocks.get(str(name))
            fallback = block[0] if block else concurrency_line(text)
            line = job_concurrency_line(block, fallback)
            violations.append((line, f"job '{name}': {_message(storm, basis)}"))
    return violations


def main() -> int:
    mergify = mergify_check_names(REPO_ROOT)
    return report_workflow_findings(
        workflow_files(WORKFLOWS_DIR, ACTIONS_DIR),
        REPO_ROOT,
        lambda path: check_file(path, mergify),
        unparseable=(PathologicalInputError,),
    )


if __name__ == "__main__":
    sys.exit(main())
