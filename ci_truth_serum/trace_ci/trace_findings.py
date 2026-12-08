"""Report the defects of each CI step and each traced recipe: lost statuses, untraced makes, uncovered goals."""

import os
import re
import subprocess
import sys
from pathlib import Path

from .trace_lints import BodyLine, Synthetic, _shell_file, _slug
from .trace_make import MakeShell, _make_env, make_shell, recipe_lines
from .trace_make_args import parse_make_args
from .trace_make_calls import ELSEWHERE_TEXT, UNTRACED, _launches
from .trace_model import CiStep, MakeCall, RecipeLine, Trace, Traced, TraceFinding
from .trace_readers import ci_shell_text
from .trace_shell import dropped_statuses, shell_options

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _cts_bash_ast import unquote  # noqa: E402,I001  # pylint: disable=wrong-import-position


def _step_findings(
    step: CiStep, path: str, synthetics: list[Synthetic]
) -> list[TraceFinding]:
    """Write STEP out for the content lints, and return the statuses it loses."""
    command = ci_shell_text(step.command)
    body = [
        BodyLine(t, step.source, step.lines[min(i, len(step.lines) - 1)])
        for i, t in enumerate(command.splitlines())
    ]
    synthetics.append(
        _shell_file(path, step.shell, "", body, (step.source, step.lines[0]))
    )
    options = shell_options(step.shell, "")
    return [
        _drop_finding(
            step.source,
            step.lines[min(row, len(step.lines) - 1)],
            kind,
            text,
            step.shell,
        )
        for row, kind, text in dropped_statuses(
            command, options.errexit, options.pipefail, options.interpreter
        )
    ]


def _recipe_findings(
    repo: Path,
    make: str,
    baselines: dict[MakeCall, Trace],
    synthetics: list[Synthetic],
    notes: list[str],
) -> list[TraceFinding]:
    """Write each traced recipe command out for the content lints, and return
    the statuses that the recipe shell loses and the failures that make ignores.

    A command maps to a recipe line by its place in the rule. When a rule run
    printed more or fewer commands than the recipe has lines (a line that
    expands to nothing, or a `define` that expands to several), the places do
    not match, so its commands are reported at the first recipe line. A dry run
    runs a `+` or `$(MAKE)` line, so its output mixes with the printed
    commands: a rule with one is not checked when the counts do not match.
    Make prints the `$(info …)` text of a recipe before it names the rule, so
    that text mixes with the commands of the rule before it, and that rule is
    not checked. trace-ci finds `$(info` only in the recipe text, so an `info`
    that a variable or a `$(call …)` holds is read as a command of the rule
    before it. Under `.ONESHELL` one shell runs the whole recipe, so the rule
    is checked as one script."""
    findings: list[TraceFinding] = []
    shells: dict[tuple, MakeShell] = {}
    rules: dict[tuple[Path, int], str] = {}
    seen: set[tuple] = set()
    for call, result in baselines.items():
        runs: dict[int, list[Traced]] = {}
        for command in result.commands:
            runs.setdefault(command.run, []).append(command)
        follows = {f.run: f for f in result.follows}
        for run, group in runs.items():
            first = group[0]
            key = (first.cwd, first.options, first.goals, call.env)
            if key not in shells:
                shells[key] = make_shell(make, *key)
            shell = shells[key]
            if (tuple(group), shell) in seen:
                continue
            seen.add((tuple(group), shell))
            path = os.path.relpath(first.makefile, repo)
            source = first.makefile.read_text(encoding="utf-8", errors="replace")
            recipe = recipe_lines(source, first.first_line, shell.prefix)
            rules[first.makefile, first.first_line] = shell.prefix
            if run in follows and _prints_info(
                follows[run].makefile, follows[run].line, shell.prefix
            ):
                after = follows[run]
                findings.append(
                    TraceFinding(
                        path,
                        first.first_line,
                        "untraced",
                        f"make expands the recipe at {os.path.relpath(after.makefile, repo)}:{after.line} before it names that rule, so the `$(info …)` text of that recipe comes out among this rule's commands; trace-ci cannot tell them apart and does not check this rule; use `@echo` in that recipe instead",
                    )
                )
                continue
            entries = recipe
            if len(group) != len(recipe):
                if any(e.runs for e in recipe):
                    findings.append(
                        TraceFinding(
                            path,
                            first.first_line,
                            "untraced",
                            "this rule has a `+` or `$(MAKE)` line, which a dry run runs, and the output of that line mixes with the commands that make prints, so trace-ci cannot tell them apart and does not check this rule",
                        )
                    )
                    continue
                notes.append(
                    f"{path}:{first.first_line}: make printed {len(group)} "
                    f"commands for a recipe of {len(recipe)} lines, so trace-ci "
                    "reports this rule's findings at its first recipe line"
                )
                entries = [RecipeLine(first.first_line, 1, "")] * len(group)
            findings += [
                TraceFinding(path, entry.start, "untraced", why)
                for command, entry in zip(group, entries)
                if not entry.runs and (why := _unfollowed_make(command.text))
            ]
            units = [
                [
                    BodyLine(t, path, entry.start + min(i, entry.count - 1))
                    for i, t in enumerate(command.text.splitlines())
                ]
                for command, entry in zip(group, entries)
            ]
            if shell.oneshell:
                units = [[line for unit in units for line in unit]]
            for unit in units:
                findings += _unit_findings(path, shell, unit, synthetics)
    for (makefile, first_line), recipe_prefix in sorted(rules.items()):
        text = makefile.read_text(encoding="utf-8", errors="replace")
        path = os.path.relpath(makefile, repo)
        for entry in recipe_lines(text, first_line, recipe_prefix):
            if "-" in entry.prefix:
                findings.append(
                    TraceFinding(
                        path,
                        entry.start,
                        "ignored-error",
                        "this recipe line starts with `-`, so make ignores its exit status and CI passes when it fails; remove the `-`, or handle the failure in the command",
                    )
                )
    return findings


def _prints_info(makefile: Path, first_line: int, recipe_prefix: str) -> bool:
    """Whether the recipe at FIRST_LINE of MAKEFILE calls make's `info`, which
    prints to the same output as the commands of a dry run. A `$$` is a `$` for
    the shell, so `$$(info x)` is no call."""
    text = makefile.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    return any(
        re.search(
            r"(?<!\$)(?:\$\$)*\$[({]info\s",
            "\n".join(lines[entry.start - 1 : entry.start - 1 + entry.count]),
        )
        for entry in recipe_lines(text, first_line, recipe_prefix)
    )


def _unfollowed_make(text: str) -> str:
    """Why trace-ci does not follow a make that the printed recipe command TEXT
    runs, or "" when TEXT runs no make. A dry run runs only a line that is
    written with `+` or `$(MAKE)`, so it printed this one and did not run it."""
    found = _launches(text)
    if any(
        isinstance(f, tuple)
        and not {"--version", "--help", "-v", "-h"}
        & set(parse_make_args([unquote(w) for w in f[0][1:]]).options)
        for f in found
    ):
        return "this recipe line runs make, but the line does not say `$(MAKE)`, so a dry run prints it and does not run it, and trace-ci does not follow that make; write `$(MAKE)`, which a dry run runs, and which passes the make flags on"
    if UNTRACED in found:
        return f"this recipe line runs make {ELSEWHERE_TEXT}, so trace-ci does not follow that make and does not check its commands"
    return ""


def _unit_findings(
    path: str, shell: MakeShell, body: list[BodyLine], synthetics: list[Synthetic]
) -> list[TraceFinding]:
    """Write BODY, the script that one recipe shell runs, out for the content
    lints, and return the statuses that the shell loses in it."""
    start = body[0].line
    synthetics.append(
        _shell_file(
            f"make/{len(synthetics)}-{_slug(path)}-L{start}.sh",
            shell.shell,
            shell.flags,
            body,
            (path, start),
        )
    )
    options = shell_options(shell.shell, shell.flags)
    return [
        _drop_finding(
            path,
            body[min(row, len(body) - 1)].line,
            kind,
            part,
            f"{shell.shell} {shell.flags}",
        )
        for row, kind, part in dropped_statuses(
            "\n".join(line.text for line in body),
            options.errexit,
            options.pipefail,
            options.interpreter,
        )
    ]


def _drop_finding(
    path: str, line: int, kind: str, text: str, shell: str
) -> TraceFinding:
    snippet = " ".join(text.split())[:80]
    if kind == "pipe":
        why = f"this pipe stage can fail and CI does not see it, because `{shell}` has no pipefail: `{snippet}`"
    elif kind == "loop":
        why = f"this command can fail in a pass of the loop and CI does not see it, because `{shell}` has no errexit and the loop reports only its last pass: `{snippet}`"
    else:
        why = f"this command can fail and CI does not see it, because `{shell}` has no errexit and the next command sets the status: `{snippet}`"
    return TraceFinding(path, line, f"lost-status-{kind}", why)


def _coverage(
    repo: Path,
    make: str,
    makefiles: list[str],
    reached: set[Path],
    goal: str,
    untraced: int,
) -> list[TraceFinding]:
    """An `uncovered` finding for each makefile with GOAL in a directory that
    no traced make reached. UNTRACED counts the `untraced` findings that the
    user sees: one of them can run make there, so the finding then says so."""
    findings: list[TraceFinding] = []
    why = (
        f"this makefile has a `{goal}` goal, but no CI step runs make in this directory, so its checks never run in CI"
        if not untraced
        else f"this makefile has a `{goal}` goal, but no make that trace-ci traced runs in this directory, and {untraced} `untraced` {'finding shows' if untraced == 1 else 'findings show'} make work that trace-ci could not follow; if none of it runs here, its checks never run in CI"
    )
    if not goal:
        return findings
    for makefile in makefiles:
        # An included `.mk` fragment has no goal of its own to run.
        if makefile.endswith(".mk"):
            continue
        directory = (repo / makefile).parent.resolve()
        if directory in reached:
            continue
        if _has_goal(make, directory, goal):
            findings.append(TraceFinding(makefile, 1, "uncovered", why))
    return findings


def _has_goal(make: str, directory: Path, goal: str) -> bool:
    """Whether the makefile in DIRECTORY has a rule for GOAL that a dry run can
    reach. A file named GOAL lets make exit 0 with no rule, so the database
    that `-p` prints must name GOAL as a target."""
    probe = subprocess.run(
        [make, "-p", "--dry-run", "-C", str(directory), goal],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=_make_env(),
        check=False,
    )
    lines = probe.stdout.splitlines()
    return probe.returncode == 0 and any(
        re.match(rf"{re.escape(goal)}::?(?:\s|$)", line)
        and (i == 0 or lines[i - 1] != "# Not a target:")
        for i, line in enumerate(lines)
    )
