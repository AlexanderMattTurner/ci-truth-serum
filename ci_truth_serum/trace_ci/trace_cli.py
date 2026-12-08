"""Trace the commands that CI really runs, and find where CI can pass over a failure.

A CircleCI job can run `make check`, and the real work is in the `Makefile`
recipes that it reaches. No lint of this pack reads those recipes as CI. This
tool starts from the CI files and follows what they run::

    trace-ci [--repo DIR] [--select SELECTOR] [--goal GOAL] [--format json]

1. It runs `make --dry-run --trace` for each `make` that a CircleCI or GitHub
   Actions step calls. The content lints read each printed command, and each
   finding points back to its source line.
2. It makes each `$(shell …)` call fail, and reports a call when make still
   exits 0 but runs fewer commands or arguments.
3. It reports a status that the recipe shell loses in `a; b`, in `a | b`, or
   in a loop, and a recipe line that starts with `-`.
4. It reports a directory whose `Makefile` has a `check` goal that no CI step
   reaches.

Trust the tree as you trust `make`: a dry run still runs each `$(shell …)`
call and each `+` or `$(MAKE)` recipe line. A `# trace-ci-ok: <reason>`
comment on a finding's line, or on the line above it, accepts the finding.
Exit status: 0 for no finding, 1 for findings, 2 when the tool cannot trace.
"""

import argparse
import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from .trace_faults import _inject_faults
from .trace_findings import _coverage, _recipe_findings, _step_findings
from .trace_lints import SourceLine, Synthetic, _content_checks, _kept, _slug, run_lints
from .trace_make import gnu_make, make_trace
from .trace_make_args import _makefile_dirs
from .trace_make_calls import ELSEWHERE_TEXT, make_calls
from .trace_model import CiStep, Image, MakeCall, Trace, TraceError, TraceFinding
from .trace_readers import FOLLOWED, READERS, discover
from .trace_shell import posix_shell

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from run_selection import SelectorError  # noqa: E402,I001  # pylint: disable=wrong-import-position


def trace(
    repo: Path,
    selects: list[str],
    ignores: list[str],
    goal: str,
    inject: bool,
    notes: list[str],
) -> list[TraceFinding]:
    """The findings for the repository at REPO. Notes for stderr go into NOTES,
    which keeps them when the trace stops with an error."""
    make = gnu_make()
    checks = _content_checks(selects, ignores)
    files = subprocess.run(
        ["git", "-C", str(repo), "ls-files"], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    surfaces = discover(files)
    untracked = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--others", "--directory"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    if untracked:
        notes.append(
            f"{len(untracked)} paths are not tracked by git "
            f"({', '.join(untracked[:3])}). make skips a rule whose target file "
            "is up to date, and CI starts from a clean checkout, so a rule that "
            "CI runs can be missing from this trace; trace a clean checkout to "
            "see every rule"
        )
    other = sorted(set(surfaces) - FOLLOWED - {"make", "dockerfile"})
    if other:
        listed = "; ".join(f"{k} ({', '.join(surfaces[k][:3])})" for k in other)
        notes.append(f"trace-ci does not read these CI systems yet: {listed}")
    if not FOLLOWED & set(surfaces):
        raise TraceError(
            "no CI file that trace-ci follows (CircleCI or GitHub Actions); "
            "it has nothing to trace"
        )

    findings: list[TraceFinding] = []
    synthetics: list[Synthetic] = []
    steps: list[CiStep] = []
    images: list[Image] = []
    for system, read in READERS.items():
        for source in surfaces.get(system, []):
            found_steps, found_images = read(
                (repo / source).read_text(encoding="utf-8"), source, repo, notes
            )
            steps += found_steps
            images += found_images

    if images:
        synthetics.append(
            Synthetic(
                "ci-images/Dockerfile",
                tuple(f"FROM {i.image}" for i in images),
                tuple(SourceLine(i.source, i.line, False) for i in images),
            )
        )

    calls: list[MakeCall] = []
    other_shells = sorted(
        {s.shell for s in steps if s.shell and not posix_shell(s.shell)}
    )
    if other_shells:
        notes.append(
            "the content lints read only POSIX shell, so they do not read the "
            f"steps that run in {', '.join(other_shells)}; trace-ci still "
            "follows the make calls of those steps"
        )
    for n, step in enumerate(steps):
        if step.lint:
            findings += _step_findings(
                step, f"ci-steps/{n}-{_slug(step.job)}.sh", synthetics
            )
        found, untraced = make_calls(step, repo)
        calls += found
        for line in untraced:
            findings.append(
                TraceFinding(
                    step.source,
                    line,
                    "untraced",
                    f"this `make` call has an expansion or a CI template expression, reads its makefile from its input (`-f -`), runs in a directory outside the checkout, follows a `cd` that trace-ci cannot resolve, or runs {ELSEWHERE_TEXT}, so its commands are not checked",
                )
            )

    baselines: dict[MakeCall, Trace] = {}
    reached_dirs: set[Path] = set()
    for call in calls:
        result = make_trace(make, call.cwd, call.args, ci_env=call.env)
        reached_dirs.update(_makefile_dirs(call.cwd, call.args))
        if result.hidden:
            findings.append(
                TraceFinding(
                    call.step.source,
                    call.line,
                    "untraced",
                    f"`make {' '.join(call.args)}` runs {result.hidden}; its commands are not checked",
                )
            )
            continue
        baselines[call] = result
        reached_dirs.update(c.makefile.parent for c in result.commands)
        # A sub-make reads its makefiles also when it prints no command, or
        # when its recipes come from an included file such as `mk/common.mk`.
        reached_dirs |= result.sub_make_dirs
        if result.returncode != 0:
            last = (result.stderr.strip().splitlines() or [""])[-1]
            findings.append(
                TraceFinding(
                    call.step.source,
                    call.line,
                    "untraced",
                    f"`make {' '.join(call.args)}` fails as a dry run (exit {result.returncode}: {last}), so trace-ci cannot see what it runs",
                )
            )

    findings += _recipe_findings(repo, make, baselines, synthetics, notes)
    findings += run_lints(synthetics, checks)
    if inject:
        findings += _inject_faults(
            repo, make, surfaces.get("make", []), baselines, notes
        )
    kept = _kept(repo, findings)
    untraced = sum(f.kind == "untraced" for f in kept)
    return _kept(
        repo,
        kept
        + _coverage(repo, make, surfaces.get("make", []), reached_dirs, goal, untraced),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="trace-ci", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument(
        "--repo", default=".", help="the repository to trace (default: .)"
    )
    parser.add_argument(
        "--select",
        action="append",
        default=[],
        help="the content lints to run, as in run_selection (default: tier:1)",
    )
    parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        help="lints to remove from the selection",
    )
    parser.add_argument(
        "--goal",
        default="check",
        help="the make goal that the coverage check looks for; '' turns the check off",
    )
    parser.add_argument(
        "--no-fault-injection",
        action="store_true",
        help="do not make each $(shell …) call fail",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    notes: list[str] = []
    try:
        findings = trace(
            repo,
            args.select or ["tier:1"],
            args.ignore,
            args.goal,
            not args.no_fault_injection,
            notes,
        )
    except (TraceError, SelectorError) as exc:
        for note in notes:
            print(f"trace-ci: note: {note}", file=sys.stderr)
        print(f"trace-ci: error: {exc}", file=sys.stderr)
        return 2
    for note in notes:
        print(f"trace-ci: note: {note}", file=sys.stderr)
    if args.format == "json":
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        for f in findings:
            print(f"{f.path}:{f.line}: [{f.kind}] {f.message}")
        print(f"trace-ci: {len(findings)} finding(s)", file=sys.stderr)
    return 1 if findings else 0
