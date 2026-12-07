"""Read the shape of a GitHub Actions workflow: its triggers, jobs, steps, and local calls.

The workflow checks share these answers, so a fix to one answer reaches every check.
"""

import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import PathologicalInputError  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import LINE_KEY, annotated, yaml_comment_view  # noqa: E402,I001  # pylint: disable=wrong-import-position

PR_TRIGGERS = ("pull_request", "pull_request_target")


def trigger_names(triggers: object) -> set[str]:
    """The trigger names that an `on:` value declares.

    The value can be a scalar (`on: pull_request`), a list
    (`on: [pull_request, push]`), or a mapping (`on:\\n  pull_request:`).
    """
    if isinstance(triggers, str):
        return {triggers}
    if isinstance(triggers, list):
        return {t for t in triggers if isinstance(t, str)}
    if isinstance(triggers, dict):
        return {k for k in triggers if isinstance(k, str)}
    return set()


def is_pr_triggered(triggers: object) -> bool:
    """True when an `on:` value declares `pull_request` or `pull_request_target`."""
    return bool(trigger_names(triggers) & set(PR_TRIGGERS))


def locate_trigger(text: str, trigger: str, opt_out: str) -> tuple[int, bool]:
    """The 1-based line of the first TRIGGER key in TEXT, and whether that line opts out.

    The raw line finds the key. The opt-out is read from the line's real YAML
    comment only, so a `#` inside a quoted scalar is content and opts nobody out.
    A file with no TRIGGER key gives line 1 and no opt-out.
    """
    pairs = zip(text.splitlines(), yaml_comment_view(text))
    for num, (line, said) in enumerate(pairs, 1):
        if re.match(rf"^\s*{trigger}\s*:", line):
            return num, annotated(said, opt_out, require_reason=False)
    return 1, False


def step_mappings(container: object) -> list[dict]:
    """The mapping steps of a job, or of a composite action's `runs:` block."""
    found = container.get("steps") if isinstance(container, dict) else None
    if not isinstance(found, list):
        return []
    return [step for step in found if isinstance(step, dict)]


def drop_line_key(mapping: object) -> dict:
    """MAPPING without the line tag that LineLoader adds, or {} for a non-mapping."""
    if not isinstance(mapping, dict):
        return {}
    return {k: v for k, v in mapping.items() if k != LINE_KEY}


def local_callee(job: object) -> str | None:
    """The repo-relative workflow path that a job calls with `uses: ./…`, else None.

    A `uses:` that names another repository carries an `@ref`. That workflow is
    not in this tree, so the caller cannot read it and skips it.
    """
    if not isinstance(job, dict):
        return None
    uses = str(job.get("uses", "")).strip()
    if not uses.startswith("./") or not uses.endswith((".yaml", ".yml")):
        return None
    return uses.removeprefix("./")


def action_path(uses: str, repo_root: Path) -> Path | None:
    """The definition file of the local composite action that USES names, or None."""
    directory = repo_root / uses.removeprefix("./").rstrip("/")
    return next(
        (
            p
            for p in (directory / "action.yaml", directory / "action.yml")
            if p.is_file()
        ),
        None,
    )


def node_value(node: object, key: str) -> yaml.Node | None:
    """The value node under KEY when NODE is a composed YAML mapping, else None."""
    if not isinstance(node, yaml.MappingNode):
        return None
    for key_node, value in node.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == key:
            return value
    return None


class FindingsOf(Protocol):
    """The (line, message) findings of one workflow file."""

    def __call__(self, path: Path, /) -> Iterable[tuple[int, str]]: ...


def report_workflow_findings(
    files: Iterable[Path],
    repo_root: Path,
    findings_of: FindingsOf,
    *,
    summary: str = "violation(s) found",
    footer: str = "",
) -> int:
    """Print each finding as a GitHub `::error` annotation, and return the exit status.

    FINDINGS_OF gives the (line, message) findings of one file. Line 0 means the
    finding is about the whole file. A file that is too deep to parse is a
    finding too, so the run fails loudly on it. SUMMARY follows the count of
    findings. FOOTER, when given, follows the total and says why the findings matter.
    """
    total = 0
    for path in files:
        rel = path.relative_to(repo_root) if path.is_relative_to(repo_root) else path
        try:
            findings = list(findings_of(path))
        except PathologicalInputError as err:
            print(f"::error file={rel}::{err}")
            total += 1
            continue
        for line, message in findings:
            loc = f"file={rel},line={line}" if line else f"file={rel}"
            print(f"::error {loc}::{message}")
            total += 1

    if not total:
        return 0
    print(f"\nERROR: {total} {summary}.")
    if footer:
        print(footer)
    return 1
