"""Read a GitHub Actions workflow's shape: its triggers, jobs, steps, and local calls.

The workflow checks share these answers, so one fix reaches all.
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


# The key that holds a mapping's 1-based line.
LINE_KEY = "__line__"


class LineLoader(SafeLoader):
    """SafeLoader that tags every mapping with its line, so a finding can name it."""


def _mapping_with_line(loader: LineLoader, node: yaml.MappingNode) -> dict:
    mapping = loader.construct_mapping(node, deep=True)
    mapping[LINE_KEY] = node.start_mark.line + 1
    return mapping


LineLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping_with_line
)

# A `${{ … }}` wrapper around a whole `if:` value, which GitHub ignores.
_IF_WRAPPER = re.compile(r"^\$\{\{\s*(?P<inner>.*?)\s*\}\}$", re.DOTALL)


def unwrap_expression(value: object) -> str:
    """A workflow `if:` value without a whole-value wrapper. A partial one stays."""
    text = str(value if value is not None else "").strip()
    wrapped = _IF_WRAPPER.match(text)
    return wrapped.group("inner").strip() if wrapped else text


def workflow_triggers(doc: object) -> object:
    """A workflow's `on:` value, in either key spelling.

    PyYAML reads the bare key `on:` as the boolean True (YAML 1.1).
    """
    if not isinstance(doc, dict):
        return None
    return doc.get("on", doc.get(True))


_CHECKOUT_ACTION = re.compile(r"^actions/checkout(?:[@/]|$)")


def is_checkout_uses(uses: object) -> bool:
    """True when USES names `actions/checkout`, at any ref or sub-path.

    PROBLEM CLASS — which step fetched the code? Not `./…/checkout-cache`.
    """
    return isinstance(uses, str) and bool(_CHECKOUT_ACTION.match(uses.strip()))


def is_checkout_step(step: object) -> bool:
    """True when STEP runs `actions/checkout`."""
    return isinstance(step, dict) and is_checkout_uses(step.get("uses"))


def has_trigger(doc: object, *names: str) -> bool:
    """True when the workflow fires on any of NAMES, for each shape of `on:`."""
    triggers = workflow_triggers(doc)
    if isinstance(triggers, str):
        return triggers in names
    if isinstance(triggers, list):
        return any(t in names for t in triggers)
    if isinstance(triggers, dict):
        return any(t in triggers for t in names)
    return False


def resolved_shell(job_cfg: dict, step: dict, workflow: dict) -> str:
    """The `shell:` value that applies to STEP.

    The step's own `shell:` comes first, then `default_run_shell`. An absent
    key means bash, as on a GitHub runner.
    """
    return str(
        step.get("shell") or default_run_shell(job_cfg, workflow) or "bash"
    ).strip()


def step_shell(job_cfg: dict, step: dict, workflow: dict) -> str | None:
    """The shell program of STEP, or None when an expression hides it."""
    return shell_program(resolved_shell(job_cfg, step, workflow))


# A `${{ … }}` span, which ends at its own `}}`.
_EXPR_SPAN = re.compile(r"\$\{\{(?P<expr>.*?)\}\}", re.DOTALL)


def _job_blocks(text: str) -> dict[str, tuple[int, str]]:
    """Map each top-level job name to (1-based key line, its source block).

    A block is the key line plus each later line indented deeper than the key.
    A blank line does not end it. The question is indentation, so a line scan is
    exact; `yaml_comment_view` then decides what a line says.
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
        name = match.group(1).strip("'\"")  # as PyYAML unquotes it
        blocks[name] = (i + 1, "\n".join(lines[i:end]))
        i = end
    return blocks


def default_run_shell(*scopes: object) -> str | None:
    """The first `defaults.run.shell` in SCOPES, or None.

    Pass the job, then the workflow: GitHub's order after the step's `shell:`.
    A null or non-mapping `defaults:` is actionlint's finding, so it is skipped.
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

    A step ends where the next one starts; the final step ends at LAST_LINE.
    LAST_LINE ends the job or the action file, never the document. Else an
    opt-out for the next job's step suppresses this job's last step.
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
    """The last line of job NAME, or LAST_LINE for a composite action's `runs:`."""
    key_line, block = blocks.get(name, (0, ""))
    return key_line + len(block.splitlines()) - 1 if block else last_line


PR_TRIGGERS = ("pull_request", "pull_request_target")


def trigger_names(triggers: object) -> set[str]:
    """The trigger names that an `on:` scalar, list, or mapping declares."""
    if isinstance(triggers, str):
        return {triggers}
    if isinstance(triggers, list):
        return {t for t in triggers if isinstance(t, str)}
    if isinstance(triggers, dict):
        return {k for k in triggers if isinstance(k, str)}
    return set()


def is_pr_triggered(triggers: object) -> bool:
    """True when an `on:` value declares a PR trigger."""
    return bool(trigger_names(triggers) & set(PR_TRIGGERS))


def locate_trigger(text: str, trigger: str, opt_out: str) -> tuple[int, bool]:
    """The line of the first TRIGGER key in TEXT, and whether it opts out.

    The opt-out counts only in a real YAML comment, not in a quoted scalar.
    A file with no TRIGGER key gives line 1 and no opt-out.
    """
    pairs = zip(text.splitlines(), yaml_comment_view(text))
    for num, (line, said) in enumerate(pairs, 1):
        if re.match(rf"^\s*{trigger}\s*:", line):
            return num, annotated(said, opt_out, require_reason=False)
    return 1, False


def step_mappings(container: object) -> list[dict]:
    """The mapping steps of a job or a composite action's `runs:`."""
    found = container.get("steps") if isinstance(container, dict) else None
    if not isinstance(found, list):
        return []
    return [step for step in found if isinstance(step, dict)]


def drop_line_key(mapping: object) -> dict:
    """MAPPING without its line tag, or {} for a non-mapping."""
    if not isinstance(mapping, dict):
        return {}
    return {k: v for k, v in mapping.items() if k != LINE_KEY}


def local_callee(job: object) -> str | None:
    """The workflow path that a job calls with `uses: ./…`, else None.

    A workflow in another repository is not in this tree, so it gives None.
    """
    if not isinstance(job, dict):
        return None
    uses = str(job.get("uses", "")).strip()
    if not uses.startswith("./") or not uses.endswith((".yaml", ".yml")):
        return None
    return uses.removeprefix("./")


def action_path(uses: str, repo_root: Path) -> Path | None:
    """The file of the local action that USES names, or None."""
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
    """The value node under KEY in a YAML mapping NODE, else None."""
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
    """Print each finding as an `::error` annotation; return the exit status.

    Line 0 means the whole file. An UNPARSEABLE error is a finding too.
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
