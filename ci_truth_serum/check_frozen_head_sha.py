#!/usr/bin/env python3
"""
Flag `github.event.pull_request.head.sha` in a step's `run:` or `with:` value.

The event payload holds the head commit at trigger time. A force-push, such as an
autofix amend, moves the real head later. Then `git diff <frozen>...HEAD` spans the
whole branch, and `actions/checkout` with `ref: <frozen>` can fetch a lost commit.
Take the head from `git rev-parse HEAD` after `actions/checkout`.

The check reads the `run:` script and the `with:` values of each step. The base
SHA and the head ref pass.

An `env:` value that binds the frozen SHA counts only where a step spends it. That
is an end of a `git` revision range, or the checkout `ref:`.
The check parses the `run:` script with the bash grammar, so a range in a printed
message is text.

A step that needs the trigger-time head, such as a `--force-with-lease` pin, opts
out with `# frozen-head-ok: <reason>` in the step block. The reason is required.
The check reads every workflow and composite action, and ignores argv.
"""

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import command_name  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_bash_ast import command_words  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_bash_ast import iter_nodes  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_bash_ast import parse  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import LineLoader as _LineLoader, is_checkout_step  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import annotation_re  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import workflow_files as _workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import yaml_script_view  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import report_workflow_findings  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_bash_ast import PathologicalInputError  # noqa: E402,I001  # pylint: disable=wrong-import-position

REPO_ROOT = Path.cwd()
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
ALLOW = "frozen-head-ok"

# The frozen head-SHA context. The `\b` skips a name such as `head.sha_short`.
FROZEN = re.compile(r"github\.event\.pull_request\.head\.sha\b")
# The opt-out with a reason. The shared matcher keeps the reason on the marker line.
_ALLOW_RE = annotation_re(ALLOW)

_MESSAGE = (
    "step uses github.event.pull_request.head.sha in run:/with: — the event "
    "payload is frozen at trigger time, so a force-push / autofix-amend moves the "
    "real head and this mis-scopes the range (git diff <frozen>...HEAD spans the "
    "whole branch; checkout ref:<frozen> fetches a stale/absent commit). Derive "
    "the head from the checkout instead (git rev-parse HEAD after actions/checkout)."
    f" If comparing against the pre-trigger head is the point (e.g. a "
    f"--force-with-lease pin), annotate the step with '# {ALLOW}: <reason>'."
)


_ENV_MESSAGE = (
    "env var {name} binds the frozen event head SHA, and this step spends it "
    "{position}. The payload SHA is frozen at trigger time, so a force-push / "
    "autofix-amend moves the real head: the range spans the whole branch, and "
    "the checkout fetches a stale or absent commit. Derive the head from the "
    "checkout instead (git rev-parse HEAD after actions/checkout). If comparing "
    "against the pre-trigger head is the point, annotate the step with "
    f"'# {ALLOW}: <reason>'."
)

# The shells that are not bash. An exclusion list keeps a custom bash template in scope.
_NON_BASH_SHELLS = frozenset({"python", "pwsh", "powershell", "cmd"})


def _shell_ref(name: str) -> str:
    """The regex source for `$NAME` or `${NAME}`, so `$HEAD_SHA_BASE` is not `HEAD_SHA`."""
    escaped = re.escape(name)
    return rf"\$(?:{escaped}(?![A-Za-z0-9_])|\{{{escaped}\}})"


def _range_use(name: str) -> "re.Pattern[str]":
    """Matches NAME as an end of a git revision range, such as `$NAME...X`."""
    ref = _shell_ref(name)
    return re.compile(rf"{ref}\s*\.{{2,3}}|\.{{2,3}}\s*{ref}")


def _env_names_binding_frozen(scope: object) -> set[str]:
    """The names SCOPE's `env:` mapping binds to the frozen head SHA."""
    env = scope.get("env") if isinstance(scope, dict) else None
    if not isinstance(env, dict):
        return set()
    return {
        str(name)
        for name, value in env.items()
        if isinstance(value, str) and FROZEN.search(value)
    }


def _git_range_words(script: str) -> list[str]:
    """Every word of every `git` command in SCRIPT, without printed text."""
    words: list[str] = []
    for command in iter_nodes(parse(script), "command"):
        if command_name(command) == "git":
            words += command_words(command)
    return words


def _spends_in_range(step: dict, name: str) -> bool:
    """True when STEP's shell spends NAME as a git revision-range endpoint."""
    script = step.get("run")
    if not isinstance(script, str):
        return False
    interpreter = str(step.get("shell", "bash")).split()[:1]
    if interpreter and interpreter[0] in _NON_BASH_SHELLS:
        return False
    pattern = _range_use(name)
    return any(pattern.search(word) for word in _git_range_words(script))


def _spends_as_checkout_ref(step: dict, name: str) -> bool:
    """True when STEP checks out the commit NAME names."""
    if not is_checkout_step(step):
        return False
    inputs = step.get("with")
    ref = inputs.get("ref") if isinstance(inputs, dict) else None
    if not isinstance(ref, str):
        return False
    # A `with:` value reaches the variable only as `${{ env.NAME }}`.
    return bool(re.search(rf"env\.{re.escape(name)}(?![A-Za-z0-9_])", ref))


def _env_scopes(doc: dict) -> list[tuple[object, list[dict]]]:
    """(scope, steps that its `env:` reaches) for each level that can declare one."""
    scopes: list[tuple[object, list[dict]]] = []
    all_steps = _all_steps(doc)
    scopes.append((doc, all_steps))
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job in jobs.values():
            if isinstance(job, dict):
                scopes.append((job, _iter_steps(job)))
    runs = doc.get("runs")
    if isinstance(runs, dict):
        scopes.append((runs, _iter_steps(runs)))
    scopes += [(step, [step]) for step in all_steps]
    return scopes


def _step_candidates(step: dict) -> list[str]:
    """The inline `run:` script of a step and each scalar value under `with:`."""
    candidates: list[str] = []
    run = step.get("run")
    if isinstance(run, str):
        candidates.append(run)
    with_inputs = step.get("with")
    if isinstance(with_inputs, dict):
        candidates += [v for v in with_inputs.values() if isinstance(v, str)]
    return candidates


def _step_block(lines: list[str], start_1based: int) -> str:
    """The source lines of the step that starts at START_1BASED.

    The block ends at the next line with the same or a smaller indent."""
    i = start_1based - 1
    if i < 0 or i >= len(lines):
        return ""
    base_indent = len(lines[i]) - len(lines[i].lstrip())
    block = [lines[i]]
    j = i + 1
    while j < len(lines):
        line = lines[j]
        if line.strip() and (len(line) - len(line.lstrip())) <= base_indent:
            break
        block.append(line)
        j += 1
    return "\n".join(block)


def _step_opted_out(block: str) -> bool:
    """True when a `# frozen-head-ok:` with a reason marks this step.

    The marker sits in a YAML comment or in a `run:` value of any style. A `#`
    inside a quoted `name:` value marks nothing.
    """
    return any(_ALLOW_RE.search(shown) for shown in yaml_script_view(block))


def _iter_steps(container: object) -> list[dict]:
    """The step dicts of a `steps:` list."""
    steps = container.get("steps") if isinstance(container, dict) else None
    if not isinstance(steps, list):
        return []
    return [s for s in steps if isinstance(s, dict)]


def _all_steps(doc: dict) -> list[dict]:
    """Every step across all jobs plus a composite action's `runs.steps`."""
    steps: list[dict] = []
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job in jobs.values():
            steps += _iter_steps(job)
    steps += _iter_steps(doc.get("runs"))
    return steps


def find_violations(text: str) -> list[tuple[int | None, str]]:
    """(line, message) for every step that uses the frozen head SHA without an opt-out.

    A workflow that will not parse is a violation with line None."""
    try:
        doc = yaml.load(text, Loader=_LineLoader)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                None,
                f"could not parse as YAML ({first_line}); cannot verify frozen "
                "head-SHA usage — fix the syntax (or run actionlint) and re-check.",
            )
        ]
    if not isinstance(doc, dict):
        return []

    lines = text.splitlines()
    violations: list[tuple[int | None, str]] = []
    flagged: set[int | None] = set()

    def report(step: dict, message: str) -> None:
        """Record one finding for STEP, unless it opts out or has a finding."""
        line = step.get("__line__")
        block = _step_block(lines, line) if isinstance(line, int) else ""
        if _step_opted_out(block) or line in flagged:
            return
        flagged.add(line)
        violations.append((line, message))

    for step in _all_steps(doc):
        if any(FROZEN.search(c) for c in _step_candidates(step)):
            report(step, _MESSAGE)

    for scope, steps in _env_scopes(doc):
        for name in sorted(_env_names_binding_frozen(scope)):
            for step in steps:
                if _spends_in_range(step, name):
                    report(
                        step, _ENV_MESSAGE.format(name=name, position="in a git range")
                    )
                elif _spends_as_checkout_ref(step, name):
                    report(
                        step,
                        _ENV_MESSAGE.format(name=name, position="as a checkout ref"),
                    )
    return violations


def check_file(path: Path) -> list[tuple[int | None, str]]:
    """(line, message) for every frozen-head-SHA violation in PATH."""
    return find_violations(path.read_text(encoding="utf-8"))


def workflow_files() -> list[Path]:
    return _workflow_files(WORKFLOWS_DIR, ACTIONS_DIR)


def main() -> int:
    return report_workflow_findings(
        workflow_files(),
        REPO_ROOT,
        check_file,
        summary="frozen head-SHA usage(s) found",
        footer="The frozen event SHA mis-scopes diff ranges after a force-push; "
        "derive the head from the checkout (git rev-parse HEAD).",
        unparseable=(PathologicalInputError,),
    )


if __name__ == "__main__":
    sys.exit(main())
