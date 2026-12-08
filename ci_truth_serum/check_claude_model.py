#!/usr/bin/env python3
"""
Enforce an explicit model on every anthropics/claude-code-action step.

A step without a `--model` flag in `claude_args` runs the default model of the
action. That default is Opus, the most expensive tier, and the YAML does not show
it. Pin the model that the job needs::

    claude_args: "--model claude-sonnet-4-6 …"

Opt out with a "# allow-default-model" comment on the `uses:` line.
"""

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    annotated,
    LineLoader,
    workflow_files as _workflow_files,
    yaml_comment_view,
)

ACTION = "anthropics/claude-code-action"
OPT_OUT = "allow-default-model"
REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

# A raw line whose `uses:` key names the action exactly. A commented-out `# uses:`
# never matches. The `@` split excludes `claude-code-base-action`.
USES_LINE = re.compile(rf"^\s*-?\s*uses:\s*{re.escape(ACTION)}(?:@|\s|$)")

MESSAGE = (
    f"{ACTION} step has no explicit model; the action defaults to Opus (~5x the "
    "Sonnet cost). Add '--model <id>' to claude_args (or a 'model:' input), or "
    f"'# {OPT_OUT}' on the uses: line to ride the default deliberately."
)


def uses_action(step: dict) -> bool:
    """True if a step invokes claude-code-action (ignoring any @ref suffix)."""
    return (
        isinstance(step, dict)
        and str(step.get("uses", "")).split("@", 1)[0].strip() == ACTION
    )


def has_model(step: dict) -> bool:
    """True if the step names a model — via `--model` in claude_args or a `model:` input."""
    with_ = step.get("with") or {}
    if not isinstance(with_, dict):
        return False
    return "--model" in str(with_.get("claude_args", "")) or "model" in with_


def action_steps(doc: dict) -> list[dict]:
    """Every step (workflow jobs.*.steps and composite-action runs.steps), in document order."""
    steps: list[dict] = []
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job in jobs.values():
            if isinstance(job, dict) and isinstance(job.get("steps"), list):
                steps += [s for s in job["steps"] if isinstance(s, dict)]
    runs = doc.get("runs")
    if isinstance(runs, dict) and isinstance(runs.get("steps"), list):
        steps += [s for s in runs["steps"] if isinstance(s, dict)]
    return steps


def _uses_line(source_lines: list[str], start: int) -> int:
    """The 1-based line of this step's `uses: <action>` key, from the step's start line."""
    for i in range(start - 1, len(source_lines)):
        if USES_LINE.match(source_lines[i]):
            return i + 1
    return start


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """Return (line, message) for every claude-code-action step missing an explicit model.

    A file that is not valid YAML is a violation with line ``None``."""
    text = path.read_text(encoding="utf-8")
    try:
        doc = yaml.load(text, Loader=LineLoader)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify "
                "claude-code-action model pinning — fix the syntax (or run "
                "actionlint) and re-check.",
            )
        ]
    if not isinstance(doc, dict):
        return []

    # LineLoader tags each step mapping with `__line__`, its first key's line.
    source_lines = text.splitlines()
    # Only a real comment opts out, so a `#` inside a quoted scalar does not.
    comments = yaml_comment_view(text)
    violations: list[tuple[int | None, str]] = []
    for step in action_steps(doc):
        if not uses_action(step):
            continue
        line = _uses_line(source_lines, step.get("__line__", 1))
        said = comments[line - 1] if 1 <= line <= len(comments) else ""
        opted_out = annotated(said, OPT_OUT, require_reason=False)
        if not has_model(step) and not opted_out:
            violations.append((line, MESSAGE))
    return violations


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    total = 0
    for path in workflow_files():
        rel = path.relative_to(REPO_ROOT)
        for line, message in check_file(path):
            loc = f"file={rel},line={line}" if line else f"file={rel}"
            print(f"::error {loc}::{message}")
            total += 1

    if total:
        print(f"\nERROR: {total} violation(s) found.")
        print(
            "A claude-code-action step without an explicit --model silently runs "
            "on the action's default (Opus) tier."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
