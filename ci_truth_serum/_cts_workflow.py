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
from _cts_annotations import annotated  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_fastyaml import SafeLoader  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import shell_program, yaml_comment_view  # noqa: E402,I001  # pylint: disable=wrong-import-position


# The key LineLoader adds to each mapping to record its 1-based source line.
LINE_KEY = "__line__"


class LineLoader(SafeLoader):
    """SafeLoader that tags every mapping with `__line__` (the 1-based source line
    of its first key) so a flagged step can be reported with a navigable
    file/line annotation instead of a bare, unclickable `::error::`. Shared by the
    workflow lints that want line-anchored findings (check_inline_run_length,
    check_externalized_markers)."""


def _mapping_with_line(loader: LineLoader, node: yaml.MappingNode) -> dict:
    mapping = loader.construct_mapping(node, deep=True)
    mapping[LINE_KEY] = node.start_mark.line + 1
    return mapping


LineLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping_with_line
)

# A whole-value `${{ … }}` expression wrapper around a job `if:`. GitHub evaluates
# `if: always()` and `if: ${{ always() }}` identically, so the reporter probe must
# see through the wrapper. Only a wrapper spanning the ENTIRE value is stripped — a
# compound like `always() && cond` (wrapped or not) is left intact so it stays a
# non-reporter (it does not unconditionally run).
_IF_WRAPPER = re.compile(r"^\$\{\{\s*(?P<inner>.*?)\s*\}\}$", re.DOTALL)


def unwrap_expression(value: object) -> str:
    """A workflow `if:` value as the bare expression GitHub evaluates: a whole-
    value `${{ … }}` wrapper is stripped (the two forms are identical to GitHub),
    a partial one is left intact so a compound stays compound."""
    text = str(value if value is not None else "").strip()
    wrapped = _IF_WRAPPER.match(text)
    return wrapped.group("inner").strip() if wrapped else text


def workflow_triggers(doc: object) -> object:
    """A workflow's `on:` value, whatever key spelling reached the parser.

    PyYAML resolves the bareword key `on:` to the boolean True (YAML 1.1), so a
    lint reading `doc["on"]` alone silently sees no triggers on most real
    workflows. One SSOT for every lint that dispatches on trigger type.
    """
    if not isinstance(doc, dict):
        return None
    return doc.get("on", doc.get(True))


# `actions/checkout`, pinned (`@<sha>`), on a branch, or a sub-path of it. A
# local action whose path merely CONTAINS the name (`./.github/actions/
# checkout-cache`) is another action.
_CHECKOUT_ACTION = re.compile(r"^actions/checkout(?:[@/]|$)")


def is_checkout_uses(uses: object) -> bool:
    """True when a step's `uses:` value USES names `actions/checkout`.

    PROBLEM CLASS — five checks asked "is this step the checkout action" five
    ways, and one substring test also matched `./.github/actions/checkout-cache`.
    One definition, so every check agrees on which step fetched the code.
    """
    return isinstance(uses, str) and bool(_CHECKOUT_ACTION.match(uses.strip()))


def is_checkout_step(step: object) -> bool:
    """True when STEP, a parsed workflow step, runs `actions/checkout`."""
    return isinstance(step, dict) and is_checkout_uses(step.get("uses"))


def has_trigger(doc: object, *names: str) -> bool:
    """True when the workflow fires on any of NAMES, for any shape `on:` takes:
    a scalar (`on: push`), a list (`on: [push, schedule]`), or the usual mapping.
    """
    triggers = workflow_triggers(doc)
    if isinstance(triggers, str):
        return triggers in names
    if isinstance(triggers, list):
        return any(t in names for t in triggers)
    if isinstance(triggers, dict):
        return any(t in triggers for t in names)
    return False


def resolved_shell(job_cfg: dict, step: dict, workflow: dict) -> str:
    """The `shell:` value that applies to STEP, at whichever scope sets it.

    `default_run_shell` owns the precedence: the step's own `shell:`, then the
    job's `defaults.run.shell`, then the workflow's. GitHub's default on a runner
    is bash, which is what an absent key means here.
    """
    return str(
        step.get("shell") or default_run_shell(job_cfg, workflow) or "bash"
    ).strip()


def step_shell(job_cfg: dict, step: dict, workflow: dict) -> str | None:
    """Which shell runs STEP, named by its program alone, or None when a
    `${{ }}` expression hides that program."""
    return shell_program(resolved_shell(job_cfg, step, workflow))


# A `${{ … }}` expression span. Non-greedy: each span ends at its own `}}`.
_EXPR_SPAN = re.compile(r"\$\{\{(?P<expr>.*?)\}\}", re.DOTALL)


def _job_blocks(text: str) -> dict[str, tuple[int, str]]:
    """Map each top-level job name to (1-based key line, its source block).

    A block is the job's key line plus every following body line indented deeper
    than the key — it stops at the next line dedented to the job-key indent or
    shallower (a sibling job, an inter-job comment, or the end of `jobs:`). Blank
    lines never terminate a block. Comments thus count as classification only
    when trailing the key line or living inside the indented body.

    Shared by the required-check lint and the apply step so both read the marker
    from byte-identical scoping. A line scanner draws the block because the
    question is indentation, which a line scanner reads exactly. It does not
    decide what a line SAYS: `_classification_text` reads the block's comments
    through `yaml_comment_view`, so a `#` inside a quoted value marks nothing.
    """
    lines = text.splitlines()
    jobs_idx = next(
        (i for i, line in enumerate(lines) if re.match(r"^jobs\s*:", line)), None
    )
    if jobs_idx is None:
        return {}

    job_indent = next(
        (
            len(line) - len(line.lstrip())
            for line in lines[jobs_idx + 1 :]
            if line.strip() and not line.lstrip().startswith("#")
        ),
        None,
    )
    if job_indent is None:
        return {}

    blocks: dict[str, tuple[int, str]] = {}
    key = re.compile(rf"^\s{{{job_indent}}}([^\s:#][^:]*?)\s*:")
    i = jobs_idx + 1
    while i < len(lines):
        stripped = lines[i].strip()
        indent = len(lines[i]) - len(lines[i].lstrip())
        if stripped and not stripped.startswith("#") and indent < job_indent:
            break
        match = key.match(lines[i])
        if not (match and indent == job_indent and not stripped.startswith("#")):
            i += 1
            continue
        end = i + 1
        while end < len(lines):
            body = lines[end]
            if body.strip() and len(body) - len(body.lstrip()) <= job_indent:
                break
            end += 1
        name = match.group(1).strip("'\"")  # align with PyYAML's unquoted key
        blocks[name] = (i + 1, "\n".join(lines[i:end]))
        i = end
    return blocks


def default_run_shell(*scopes: object) -> str | None:
    """The first `defaults.run.shell` in SCOPES, or None when none sets one.

    GitHub resolves a step's shell in one order: the step's own `shell:`, then
    the job's `defaults.run.shell`, then the workflow's. The caller owns the
    step, and passes the remaining scopes here in that order. One definition,
    because two lints ask this and a second encoding of the precedence would
    drift. Tolerant of a null or non-mapping `defaults:`, which a workflow can
    hold and which is actionlint's finding, not this pack's.
    """
    for scope in scopes:
        if not isinstance(scope, dict):
            continue
        defaults = scope.get("defaults")
        run = defaults.get("run") if isinstance(defaults, dict) else None
        shell = run.get("shell") if isinstance(run, dict) else None
        if isinstance(shell, str):
            return shell
    return None


def step_span_ends(steps: list[dict], last_line: int) -> dict[int, int]:
    """The last line of each step's block, keyed by the step's own line.

    A step ends where the next one starts, and the final step ends at LAST_LINE.
    The caller supplies LAST_LINE as the end of the CONTAINER — the job's block
    in a workflow, the file in a composite action — never the end of the
    document. A span that ran to the next JOB's first step would swallow that
    job's header, so an opt-out written for one job's step would suppress the
    previous job's last step, which is a false green.

    The span is what an opt-out may be written inside (see ``annotation_window``).
    """
    starts = sorted(
        line for step in steps if isinstance(line := step.get(LINE_KEY), int)
    )
    ends = {start: nxt - 1 for start, nxt in zip(starts, starts[1:])}
    if starts:
        ends[starts[-1]] = last_line
    return ends


def container_block_end(
    blocks: dict[str, tuple[int, str]], name: str, last_line: int
) -> int:
    """The last source line of the job named NAME, or LAST_LINE when BLOCKS has
    no entry for it — a composite action's `runs:` block, which is not a job."""
    key_line, block = blocks.get(name, (0, ""))
    return key_line + len(block.splitlines()) - 1 if block else last_line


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
    unparseable: tuple[type[Exception], ...] = (),
) -> int:
    """Print each finding as a GitHub `::error` annotation, and return the exit status.

    FINDINGS_OF gives the (line, message) findings of one file. Line 0 means the
    finding is about the whole file. An UNPARSEABLE error from one file is a
    finding too, so the run fails loudly on it and goes on to the next file.
    SUMMARY follows the count of findings. FOOTER, when given, follows the total
    and says why the findings matter.
    """
    total = 0
    for path in files:
        rel = path.relative_to(repo_root) if path.is_relative_to(repo_root) else path
        try:
            findings = list(findings_of(path))
        except unparseable as err:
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
