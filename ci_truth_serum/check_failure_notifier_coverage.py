#!/usr/bin/env python3
"""Keep a failure notifier's workflow_run list covering what nothing else covers.

A failure notifier lists workflow display names under `on.workflow_run.workflows:`.
`workflow_run` has no wildcard, so this lint checks that copied list:

- FRESHNESS: every listed name names a workflow that exists.
- EXHAUSTIVENESS: the list holds each push or schedule workflow with no other route.

A workflow has another route when it notifies itself, runs on a pull request, or
carries `# cron-alert: false` with a reason. A repo can watch more than this set.
The check finds each notifier by its shape: a `workflow_run` trigger and a
notification sink. Coverage is the union of all notifier lists. When the check
finds no notifier, it fails. It flags a required workflow without a `name:`, and on
a mismatch it prints the correct `workflows:` block. The flags:

- `--notifier-pattern REGEX` adds a sink pattern. You can repeat it.
- `--notifier FILENAME` names the expected notifier in the failure message.
- `--allow-no-notifier` passes a repo that routes failures nowhere.
- `--require-alert-priority` asks each call of a local composite action that
  sets a default `priority:` to pass a value. The default is often the maximum.

The check reads every workflow and ignores the file list from pre-commit.
"""

import argparse
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_failure_routing import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    MONITORED_TRIGGERS,
    is_notifier,
    needs_tree_notifier,
    notifier_list,
    notifier_matcher,
    routing,
)
from _cts_files import workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import LINE_KEY, LineLoader, has_trigger  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position

# The workflow lints anchor discovery at the repo being scanned. pre-commit runs
# the hook from the consumer repo root, so cwd is that root; tests override these.
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

# The notifier filename that the error message names. It is not a filter.
DEFAULT_NOTIFIER = "ci-failure-notify.yaml"

# The ntfy priority sets phone behaviour, and 5 bypasses Do Not Disturb. The
# cosmetic `tags:` input stays optional.
ALERT_PRIORITY_INPUT = "priority"


def has_monitored_trigger(doc: dict) -> bool:
    """True when the workflow fires on push or schedule, in any `on:` shape."""
    return has_trigger(doc, *MONITORED_TRIGGERS)


def display_name(path: Path, doc: dict) -> tuple[str, bool]:
    """(the name GitHub shows for this workflow, whether it is an explicit `name:`).

    Without a `name:`, GitHub shows the repo-relative path of the file."""
    name = doc.get("name")
    if isinstance(name, str) and name:
        return name, True
    return str(path.relative_to(REPO_ROOT)), False


class WorkflowDoc(NamedTuple):
    """One readable workflow: its path, parsed mapping, and source text."""

    path: Path
    doc: dict
    text: str


class StaleEntry(NamedTuple):
    """One notifier file with stale names or duplicates in its `workflows:` list."""

    path: Path
    stale: list[str]
    duplicated: bool


def residual_names(
    docs: list[WorkflowDoc], matcher: "re.Pattern[str]"
) -> tuple[set[str], list[str]]:
    """(display names the notifier must list, unnamed-workflow warnings) over DOCS.

    A `# cron-alert: false` marker with no reason is not an opt-out.
    """
    names: set[str] = set()
    warnings: list[str] = []
    for path, doc, text in docs:
        if not has_monitored_trigger(doc):
            continue
        if not needs_tree_notifier(routing(doc, text, matcher)):
            continue
        name, explicit = display_name(path, doc)
        names.add(name)
        if not explicit:
            warnings.append(
                f"{name}: has a push/schedule trigger, routes its failures "
                "nowhere else, and has no `name:` — GitHub falls back to the file "
                "path as its display name, which the notifier list must then "
                "carry verbatim. Add an explicit `name:`."
            )
    return names, warnings


def corrected_block(names: set[str]) -> str:
    """The sorted `workflows:` YAML block that the notifier should carry."""
    lines = ["    workflows:"] + [f'      - "{name}"' for name in sorted(names)]
    return "\n".join(lines)


def load_workflows() -> tuple[list[WorkflowDoc], list[str]]:
    """(path, parsed mapping, source text) for every readable workflow, plus one
    message per file that the parser rejected.

    The source text keeps the opt-out comments that the parser drops.
    """
    docs: list[WorkflowDoc] = []
    errors: list[str] = []
    for path in workflow_files(WORKFLOWS_DIR):
        rel = path.relative_to(REPO_ROOT)
        text = path.read_text(encoding="utf-8")
        try:
            doc = yaml.load(text, Loader=LineLoader)
        except yaml.YAMLError as err:
            first_line = str(err).partition("\n")[0]
            errors.append(
                f"::error file={rel}::could not parse as YAML ({first_line}); "
                "cannot verify failure-notifier coverage — fix the syntax (or run "
                "actionlint) and re-check."
            )
            continue
        if isinstance(doc, dict):
            docs.append(WorkflowDoc(path, doc, text))
    return docs, errors


def local_action_dir(uses: object) -> Path | None:
    """The `.github/actions/<name>` directory of a local action step, or None."""
    if not isinstance(uses, str):
        return None
    prefix = "./.github/actions/"
    if not uses.startswith(prefix):
        return None
    name = uses[len(prefix) :].strip("/")
    return ACTIONS_DIR / name if name else None


def defaults_an_input(action_dir: Path, input_name: str) -> bool:
    """True when the composite action in ACTION_DIR declares INPUT_NAME as optional."""
    for filename in ("action.yaml", "action.yml"):
        path = action_dir / filename
        if not path.exists():
            continue
        try:
            doc = safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            return False
        inputs = doc.get("inputs") if isinstance(doc, dict) else None
        spec = inputs.get(input_name) if isinstance(inputs, dict) else None
        if not isinstance(spec, dict):
            return False
        return spec.get("required") is not True
    return False


def unprioritized_alert_steps(doc: dict) -> list[tuple[int, str]]:
    """(line, step label) for every local composite call that omits a defaulted `priority:`.

    The check reads the declared inputs of the action, never its name.
    """
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return []
    found: list[tuple[int, str]] = []
    for job in jobs.values():
        steps = job.get("steps") if isinstance(job, dict) else None
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            action_dir = local_action_dir(step.get("uses"))
            if action_dir is None or not defaults_an_input(
                action_dir, ALERT_PRIORITY_INPUT
            ):
                continue
            with_block = step.get("with")
            if isinstance(with_block, dict) and ALERT_PRIORITY_INPUT in with_block:
                continue
            found.append(
                (
                    step.get(LINE_KEY, job.get(LINE_KEY, 1)),
                    str(step.get("name") or step["uses"]),
                )
            )
    return found


def check_repo(
    allow_no_notifier: bool = False,
    extra_patterns: Iterable[str] = (),
    notifier_name: str = DEFAULT_NOTIFIER,
    require_alert_priority: bool = False,
) -> list[str]:
    """Every coverage violation for the repo, as printable messages."""
    matcher = notifier_matcher(extra_patterns)
    docs, found = load_workflows()

    if require_alert_priority:
        for path, doc, _ in docs:
            rel = path.relative_to(REPO_ROOT)
            found += [
                f"::error file={rel},line={line}::step {label!r} calls an alert "
                f"action without an explicit `{ALERT_PRIORITY_INPUT}:`, so it "
                "silently inherits the action's default — the maximum. Every alert "
                "at max urgency trains the owner to ignore the one that matters. "
                f"State the `{ALERT_PRIORITY_INPUT}:` you mean."
                for line, label in unprioritized_alert_steps(doc)
            ]

    notifiers = [(path, doc) for path, doc, _ in docs if is_notifier(doc, matcher)]
    if not notifiers:
        # Fail closed: with no notifier, the check verified nothing. This refusal
        # catches a notifier that was deleted or renamed.
        if allow_no_notifier:
            return found
        detail = (
            f"`{notifier_name}` exists but is not a notifier — a notifier must be "
            "triggered `on.workflow_run` AND name a notification sink (ntfy, "
            "Slack, an issue-opening step, …); as written it observes nothing."
            if (WORKFLOWS_DIR / notifier_name).exists()
            else f"expected `{notifier_name}`, or any workflow triggered "
            "`on.workflow_run` that names a notification sink."
        )
        found.append(
            "::error::no failure-notifier workflow found under .github/workflows/: "
            f"{detail} Add one, point this check at yours with --notifier / "
            "--notifier-pattern, or pass --allow-no-notifier if this repo "
            "deliberately routes failures nowhere."
        )
        return found

    notifier_paths = {path for path, _ in notifiers}
    required, warnings = residual_names(
        [
            WorkflowDoc(path, doc, text)
            for path, doc, text in docs
            if path not in notifier_paths
        ],
        matcher,
    )
    found += [f"::error::{w}" for w in warnings]
    # A listed name is stale only when it names no workflow in the tree.
    real = {display_name(path, doc)[0] for path, doc, _ in docs}

    covered: set[str] = set()
    stale_by_file: list[StaleEntry] = []
    for path, doc in notifiers:
        rel = path.relative_to(REPO_ROOT)
        listed = notifier_list(doc)
        if listed is None:
            found.append(
                f"::error file={rel}::has no `on.workflow_run.workflows` list of "
                "workflow names — the notifier cannot observe anything."
            )
            continue
        covered |= set(listed)
        stale = sorted(set(listed) - real)
        duplicated = len(listed) != len(set(listed))
        if stale or duplicated:
            stale_by_file.append(StaleEntry(path, stale, duplicated))

    missing = sorted(required - covered)
    # The list keeps every name that exists and adds each missing name.
    suggested = (covered & real) | required

    for path, stale, duplicated in stale_by_file:
        detail = "; ".join(
            part
            for part in (
                f"stale (matches nothing): {stale}" if stale else "",
                "duplicates present" if duplicated else "",
            )
            if part
        )
        found.append(
            f"::error file={path.relative_to(REPO_ROOT)}::"
            f"`on.workflow_run.workflows` is out of date — {detail}. Replace the "
            f"list with:\n{corrected_block(suggested)}"
        )

    if missing:
        rel = notifiers[0][0].relative_to(REPO_ROOT)
        found.append(
            f"::error file={rel}::`on.workflow_run.workflows` does not cover the "
            "workflows whose failures reach nobody else — missing (fails "
            f"silently): {missing}. Each one has a push/schedule trigger, no "
            "reachable notification of its own, no pull-request surface, and no "
            "reasoned `# cron-alert: false`, so its red is seen only by whoever "
            f"opens the Actions tab. Replace the list with:\n"
            f"{corrected_block(suggested)}"
        )
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--notifier-pattern",
        action="append",
        default=[],
        metavar="REGEX",
        help="an additional regex recognizing a notification sink when "
        "discovering the notifier workflow (repeatable); extends the built-in "
        "patterns rather than replacing them",
    )
    parser.add_argument(
        "--notifier",
        default=DEFAULT_NOTIFIER,
        metavar="FILENAME",
        help="the filename this repo expects its notifier to carry, named in the "
        f"fail-closed message when none is discoverable (default: {DEFAULT_NOTIFIER})",
    )
    parser.add_argument(
        "--allow-no-notifier",
        action="store_true",
        help="pass when no notifier workflow can be discovered at all; without it "
        "an undiscoverable notifier is a failure, because a check that verifies "
        "nothing must not report success",
    )
    parser.add_argument(
        "--require-alert-priority",
        action="store_true",
        help="also fail a step that invokes a local composite action defaulting "
        "`priority:` without stating one — an omitted priority silently means the "
        "action's maximum",
    )
    # pre-commit is configured `pass_filenames: false`, but a consumer wiring the
    # module by hand may still hand it paths; discovery globs the tree either way.
    parser.add_argument("files", nargs="*", help=argparse.SUPPRESS)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    violations = check_repo(
        args.allow_no_notifier,
        args.notifier_pattern,
        args.notifier,
        args.require_alert_priority,
    )
    for message in violations:
        print(message)
    if violations:
        print(f"\nERROR: {len(violations)} notifier-coverage violation(s) found.")
        print(
            "The workflow_run list is a derived copy of the tree's push/schedule "
            "workflows; a stale copy silently drops failure notifications."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
