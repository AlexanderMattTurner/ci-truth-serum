"""Hold the records that the trace-ci modules pass to each other, and the error that stops a trace."""

from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple


class TraceError(RuntimeError):
    """The trace cannot continue. The message names what is missing."""


@dataclass(frozen=True)
class CiStep:
    """One `run:` step of a CI file."""

    source: str
    job: str
    shell: str
    command: str
    lines: tuple[int, ...]
    # Relative to the checkout. None when trace-ci cannot find it there.
    working_directory: str | None
    lint: bool
    # The environment variables that CI sets to a literal value for the step.
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Image:
    """One container image that a CI job runs in."""

    source: str
    job: str
    image: str
    line: int


@dataclass(frozen=True)
class MakeCall:
    """One `make` that a CI step runs."""

    step: CiStep
    cwd: Path
    args: tuple[str, ...]
    line: int
    # The step's environment, and each `VAR=value` written before `make`.
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Traced:
    """One command that a dry run of make prints.

    RUN numbers the rule runs of one trace, so the commands of one run can be
    counted. LEVEL is 0 for the make that CI calls and N for a `make[N]`.
    OPTIONS and GOALS are the arguments of the make that printed the command."""

    makefile: Path
    first_line: int
    index: int
    text: str
    cwd: Path
    run: int = 0
    level: int = 0
    options: tuple[str, ...] = ()
    goals: tuple[str, ...] = ()


class Follow(NamedTuple):
    """The rule that a make ran after rule run RUN: its MAKEFILE, and LINE, its
    first recipe line."""

    run: int
    makefile: Path
    line: int


@dataclass(frozen=True)
class Trace:
    """The result of one dry run. HIDDEN, FOLLOWS and SUB_MAKE_DIRS are as
    `parse_trace` returns them."""

    returncode: int
    commands: tuple[Traced, ...]
    stderr: str
    hidden: str
    follows: tuple[Follow, ...]
    sub_make_dirs: frozenset[Path]


@dataclass(frozen=True)
class RecipeLine:
    """A logical recipe line: its first line, its line count, its `@+-` prefix,
    and whether a dry run still runs it (a `+` line, or a `$(MAKE)` line)."""

    start: int
    count: int
    prefix: str
    runs: bool = False


@dataclass(frozen=True)
class ShellCall:
    """One `$(shell …)` call in a makefile: its line and the shell text in it."""

    line: int
    body: str


@dataclass(frozen=True)
class TraceFinding:
    path: str
    line: int
    kind: str
    message: str
