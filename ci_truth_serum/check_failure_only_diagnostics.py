#!/usr/bin/env python3
"""Fail a diagnostics step that GitHub skips on the run it is there to explain.

A diagnostics step is often gated `if: failure()`. That gate is false on a
cancelled run, and a job that passes its `timeout-minutes` ends cancelled. For
example, a Playwright job with a 20-minute budget took 21 minutes. GitHub
cancelled it, so its `if: failure()` upload of `playwright-report/` did not run.
The `if:` of a diagnostics step, and of its job, must name cancellation:

    if: always()                    # runs on success, failure and cancel
    if: failure() || cancelled()    # the two red outcomes, no success upload

A negated mention such as `!cancelled()` does not count. A diagnostics step is:

- a step that uploads an artifact with `actions/upload-artifact` or a fork of it;
- a step that runs a script whose name says it collects evidence, like `dump-logs.sh`;
- a local action whose directory name says the same, or whose steps hold one of these.

The check reads a `run:` body with the bash grammar, so `rm collect-logs.sh` runs
no script. It reads an `if:` with a regex, because GitHub ships no grammar for it.
Opt out with `# failure-only-diagnostics-ok: <reason>` in a real YAML comment on
the step or directly above it. The reason is required.
"""

import re
import sys
from pathlib import Path, PurePosixPath

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    PathologicalInputError,
    command_words,
    iter_nodes,
    parse,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import MESSAGE_PREFIX  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    LINE_KEY,
    LineLoader,
    _job_blocks,
    action_path,
    container_block_end,
    step_mappings,
    step_span_ends,
)
from _cts_yaml_views import yaml_marker_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_fastyaml import safe_load  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
OPT_OUT = "failure-only-diagnostics-ok"

MESSAGE = (
    "{where} is gated on failure() and never names cancellation, and the step "
    "{what}. A job that passes its timeout-minutes ends 'cancelled', not "
    "'failed' — so does a job a concurrency group supersedes, and one a human "
    "stops. failure() is false on all three, the step reads 'skipped', and the "
    "evidence dies with the runner. Gate it on `always()`, or on "
    "`failure() || cancelled()` to keep the success runs quiet, or annotate "
    f"'# {OPT_OUT}: <reason>'."
)

# The status functions in an `if:` scalar. The lookbehind skips `steps.x.cancelled()`.
_FAILURE = re.compile(r"(?<![\w.])failure\s*\(\s*\)")
# Every character `str.splitlines()` treats as a line boundary. `comment_view`
# keeps them, so its line count matches the text it was built from.
_COVERING_CALL = re.compile(r"(?<![\w.])(?:cancelled|always)\s*\(\s*\)")


def _negated(prefix: str) -> bool:
    """True when PREFIX, the text before a status call, negates that call.

    A `!` reaches its call through opening parentheses, as in `!(cancelled())`.
    """
    trimmed = prefix.rstrip()
    while trimmed.endswith("("):
        trimmed = trimmed[:-1].rstrip()
    return trimmed.endswith("!")


# An artifact upload, matched on the action path without its ref, so a fork counts.
_UPLOAD_ACTION = re.compile(r"(?:^|/)upload-(?:pages-)?artifacts?(?:/|$)")

# A file name that says it collects evidence, read after `_normalize`.
_DIAGNOSTIC_NAME = re.compile(
    r"(?:^|-)(?:"
    r"diagnostics?"
    r"|post-?mortem"
    r"|triage"
    r"|(?:collect|dump|gather|capture|save|archive|upload)"
    r"-(?:logs?|artifacts?|traces?|diagnostics?|reports?)"
    r")(?:-|$)"
)

# A word that runs the next word as the real program.
_WRAPPERS = frozenset({"sudo", "command", "env", "nohup", "time", "exec", "retry"})
# A program whose first non-flag operand is the script it runs. Anything else is
# read as the program itself, so `rm x.sh` names a program called `rm`.
_INTERPRETERS = frozenset(
    {
        "bash",
        "sh",
        "dash",
        "ksh",
        "zsh",
        "python",
        "python2",
        "python3",
        "node",
        "deno",
        "bun",
        "ruby",
        "perl",
        "pwsh",
        "powershell",
    }
)


def covers_cancellation(condition: object) -> bool:
    """True when CONDITION mentions `always()` or `cancelled()` without a `!`.

    Known gap: `!(failure() || cancelled())` negates a group, so it passes.
    """
    text = str(condition)
    return any(
        not _negated(text[: match.start()]) for match in _COVERING_CALL.finditer(text)
    )


def gated_on_failure(condition: object) -> bool:
    """True when CONDITION calls `failure()` and cannot run on a cancel."""
    if condition is None:
        return False
    return bool(_FAILURE.search(str(condition))) and not covers_cancellation(condition)


def _normalize(token: str) -> str:
    """The base name of TOKEN without its extension, as lower-case words and hyphens."""
    name = PurePosixPath(token.strip()).name
    stem = name.split(".", 1)[0]
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")


def _invoked(words: list[str]) -> str | None:
    """The program that WORDS runs after its wrappers and interpreter, or None.

    The program is the command name, or the first operand of an interpreter.
    """
    rest = [word for word in words if word]
    while rest and PurePosixPath(rest[0]).name in _WRAPPERS:
        rest = rest[1:]
    if not rest:
        return None
    if PurePosixPath(rest[0]).name not in _INTERPRETERS:
        return rest[0]
    return next((word for word in rest[1:] if not word.startswith("-")), None)


def _script_names(script: str) -> list[str]:
    """The evidence scripts that SCRIPT runs. A printing command runs nothing."""
    found: list[str] = []
    # `command_words` keeps the command's NAME one word, which `_invoked` reads
    # off the head; `command_arguments` would hand back `bin/foo` in pieces.
    for command in iter_nodes(parse(script), "command"):
        words = [unquote(word) for word in command_words(command)]
        if not words or MESSAGE_PREFIX.match(words[0]):
            continue
        program = _invoked(words)
        if program and _DIAGNOSTIC_NAME.search(_normalize(program)):
            found.append(PurePosixPath(program).name)
    return found


def _action_work(uses: str, seen: frozenset) -> str | None:
    """What the local composite action USES collects, or None.

    SEEN stops a cycle between two actions that use each other.
    """
    target = action_path(uses, REPO_ROOT)
    if target is None or target in seen:
        return None
    doc = safe_load(target.read_text(encoding="utf-8"))
    runs = doc.get("runs") if isinstance(doc, dict) else None
    return next(
        (
            work
            for step in step_mappings(runs)
            if (work := diagnostic_work(step, seen | {target})) is not None
        ),
        None,
    )


def diagnostic_work(step: dict, seen: frozenset = frozenset()) -> str | None:
    """What STEP does with the evidence of a run, for the message, or None."""
    uses = step.get("uses")
    if isinstance(uses, str):
        action = uses.split("@", 1)[0].strip().rstrip("/")
        if _UPLOAD_ACTION.search(action):
            return f"uploads an artifact through {action}"
        if action.startswith("."):
            if _DIAGNOSTIC_NAME.search(_normalize(action)):
                return f"runs the diagnostics action {action}"
            nested = _action_work(action, seen)
            if nested is not None:
                return f"runs {action}, which {nested}"
    script = step.get("run")
    if isinstance(script, str):
        names = _script_names(script)
        if names:
            return f"runs {', '.join(sorted(set(names))[:3])}"
    return None


def _containers(doc: dict) -> list[tuple[str, dict]]:
    """The (name, mapping) pairs that hold steps: every job of a workflow, or
    the `runs:` block of a composite action."""
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        return [(str(name), job) for name, job in jobs.items() if isinstance(job, dict)]
    runs = doc.get("runs")
    return [("runs", runs)] if isinstance(runs, dict) else []


def check_file(path: Path) -> list[tuple[int, str]]:
    """(line, message) for every diagnostics step that skips on a cancelled run.

    A file that the check cannot parse is itself a violation."""
    try:
        return _check_parsed(path)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                1,
                f"could not parse this workflow or an action it uses as YAML "
                f"({first_line}); cannot check whether its diagnostics steps survive "
                "a cancelled run — fix the syntax (or run actionlint) and re-check.",
            )
        ]


def _check_parsed(path: Path) -> list[tuple[int, str]]:
    text = path.read_text(encoding="utf-8")
    doc = yaml.load(text, Loader=LineLoader)
    if not isinstance(doc, dict):
        return []

    lines = source_lines(text)
    said = yaml_marker_comments(text)
    blocks = _job_blocks(text)
    violations: list[tuple[int, str]] = []
    for name, container in _containers(doc):
        steps = step_mappings(container)
        if not steps:
            continue
        key_line = blocks.get(name, (1, ""))[0]
        block_end = container_block_end(blocks, name, max(len(lines), 1))
        ends = step_span_ends(steps, block_end)
        violations += _check_steps(steps, container, name, lines, said, ends, key_line)
    return violations


def _check_steps(
    steps: list[dict],
    container: dict,
    name: str,
    lines: list[str],
    said: dict[int, str],
    ends: dict[int, int],
    key_line: int,
) -> list[tuple[int, str]]:
    """The findings of one job or composite `runs:` block."""
    job_if = container.get("if")
    found: list[tuple[int, str]] = []
    for step in steps:
        work = diagnostic_work(step)
        if work is None:
            continue
        line = step.get(LINE_KEY)
        line = line if isinstance(line, int) else key_line
        label = step.get("name")
        # Both gates must let the step run. The message names the step gate first.
        gates = (
            (
                step.get("if"),
                f"step '{label}'" if isinstance(label, str) else "this step",
            ),
            (job_if, f"the '{name}' job, which holds this step,"),
        )
        gate = next(((c, w) for c, w in gates if gated_on_failure(c)), None)
        if gate is None:
            continue
        if annotated_near(lines, line, OPT_OUT, span_end=ends.get(line), comments=said):
            continue
        found.append((line, MESSAGE.format(where=gate[1], what=work)))
    return found


def main() -> int:
    total = 0
    for path in workflow_files(WORKFLOWS_DIR, ACTIONS_DIR):
        rel = path.relative_to(REPO_ROOT)
        try:
            findings = check_file(path)
        except PathologicalInputError as err:
            # A shape that the grammar cannot parse fails loudly.
            print(f"::error file={rel}::{err}")
            total += 1
            continue
        for line, message in findings:
            print(f"::error file={rel},line={line}::{message}")
            total += 1

    if total:
        print(f"\nERROR: {total} violation(s) found.")
        print(
            "A diagnostics step gated on failure() alone is skipped when the run "
            "is cancelled, which is how a timeout ends."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
