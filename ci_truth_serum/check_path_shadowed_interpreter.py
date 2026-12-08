#!/usr/bin/env python3
"""No workflow step downstream of an agent step reaches Python by bare name.

An `--agent-action` writes `/usr/bin` (or another system directory) to
`$GITHUB_PATH`. Each later step PREPENDS every `$GITHUB_PATH` line written so
far onto `$PATH`. A bare `python3` then resolves to the system interpreter
instead of the venv. The step dies on `ModuleNotFoundError`, and the failure
does not name the action. Name the interpreter by path instead
(`"$REPO_ROOT/.venv/bin/python3"`).

The check reads the bash grammar's command words, so `gb_warn "run python3"`
and `.venv/bin/python3` do not match. It does not read the steps of a local
composite action, or a `.github/scripts/*.sh` file that a step runs.

Opt out on the line, or in the comment block above it, with
`# allow-path-shadowed-interpreter: <reason>`. The check ignores the passed
file list and reads every workflow.
"""

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_words,
    iter_nodes,
    parse,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_files import workflow_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_workflow import LINE_KEY, LineLoader  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

# One decoded JSON/YAML object whose keys this module does not model.
JsonObject = dict[str, Any]

OPT_OUT = "allow-path-shadowed-interpreter"
DEFAULT_AGENT_ACTIONS = ("anthropics/claude-code-action",)
_BARE_NAMES = frozenset({"python", "python3"})
# A `${VAR:-python3}` default that names a bare interpreter, in one command word.
_BARE_DEFAULT = re.compile(r":-\s*python3?(?![\w.-])")


def _is_agent_step(step: JsonObject, agent_actions: tuple[str, ...]) -> bool:
    uses = str(step.get("uses") or "")
    return any(action in uses for action in agent_actions)


def _bare_default(word: str) -> bool:
    return bool(_BARE_DEFAULT.search(word))


def bare_python_words(run: str) -> list[tuple[int, str]]:
    """(1-based line, its source text) for every command word in RUN that is
    exactly `python`/`python3`, or a `${VAR:-python3}` default naming one."""
    hits: list[tuple[int, str]] = []
    lines = run.split("\n")
    for node in iter_nodes(parse(run), "command"):
        words = command_words(node)
        if not any(word in _BARE_NAMES or _bare_default(word) for word in words):
            continue
        lineno = node.start_point[0] + 1
        hits.append((lineno, lines[lineno - 1].strip()))
    return hits


def violations(text: str, agent_actions: tuple[str, ...]) -> list[tuple[int, str]]:
    """(step's 1-based line, message) for every bare-interpreter site
    downstream of an agent step in one workflow's TEXT. A file that PyYAML
    cannot parse is a finding at line 1.

    A finding lands on the STEP's line. A word's line inside the `run:` block
    only places the opt-out.
    """
    try:
        doc = yaml.load(text, Loader=LineLoader)
    except yaml.YAMLError as err:
        first_line = str(err).partition("\n")[0]
        return [
            (
                1,
                f"could not parse as YAML ({first_line}); cannot verify no step "
                "downstream of an agent step reaches Python by bare name — fix "
                "the syntax (or run actionlint) and re-check.",
            )
        ]
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
        return []

    found: list[tuple[int, str]] = []
    for job in doc["jobs"].values():
        if not isinstance(job, dict):
            continue
        downstream = False
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            run = step.get("run")
            if downstream and isinstance(run, str):
                run_lines = source_lines(run)
                said = shell_comments(run)
                step_line = step.get(LINE_KEY, 1)
                for lineno, code in bare_python_words(run):
                    if annotated_near(run_lines, lineno, OPT_OUT, comments=said):
                        continue
                    found.append(
                        (
                            step_line,
                            f"`{code}` reaches Python by bare name after an "
                            "agent step already rewrote $GITHUB_PATH — it "
                            "resolves to the system interpreter, not this "
                            "repository's venv. Name the interpreter by path, "
                            f"or annotate `# {OPT_OUT}: <reason>`.",
                        )
                    )
            downstream = downstream or _is_agent_step(step, agent_actions)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--agent-action",
        action="append",
        default=list(DEFAULT_AGENT_ACTIONS),
        metavar="NAME",
        help="a `uses:` substring naming an action whose $GITHUB_PATH write "
        "moves the interpreter (repeatable); extends the default "
        f"({DEFAULT_AGENT_ACTIONS[0]}) rather than replacing it",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="the repository root to scan (default: the current directory)",
    )
    args = parser.parse_args(argv)
    agent_actions = tuple(args.agent_action)

    total = 0
    for workflow in workflow_files(args.repo_root / ".github" / "workflows"):
        rel = workflow.relative_to(args.repo_root)
        text = workflow.read_text(encoding="utf-8")
        for line, message in violations(text, agent_actions):
            print(f"::error file={rel},line={line}::{message}")
            total += 1
    if total:
        print(f"\nERROR: {total} path-shadowed-interpreter violation(s) found.")
        print(
            "A runner rebuilds $PATH each step by prepending every "
            "$GITHUB_PATH line written so far, so the agent action's write "
            "shadows every later step's bare `python`/`python3`."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
