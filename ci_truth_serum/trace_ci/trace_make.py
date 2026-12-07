"""Run `make --dry-run --trace`, and read the commands, rules and recipe lines that make prints."""

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from .trace_make_args import _makefile_dirs, parse_make_args
from .trace_make_calls import (
    DIR_COMMANDS,
    UNTRACED,
    _bash_only,
    _fold_directory,
    _launch,
    _launches,
)
from .trace_model import Follow, RecipeLine, Trace, Traced, TraceError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_words,
    iter_nodes,
    parse,
    program_name,
    unprefixed,
    unquote,
)


# A rule from make's built-in rules is named `<builtin>`, with no line.
TRACE_RULE = re.compile(
    r"^(?P<file>.+?)(?::(?P<line>\d+))?: (?:target '.*' does not exist|update target '.*' due to: .*)$"
)
MAKE_MESSAGE = re.compile(r"^\S*make(?:\[\d+\])?: ")
ENTER = re.compile(
    r"^\S*make(?:\[(?P<level>\d+)\])?: Entering directory '(?P<dir>.*)'$"
)
LEAVE = re.compile(r"^\S*make(?:\[\d+\])?: Leaving directory '(?P<dir>.*)'$")


def gnu_make() -> str:
    """The path of a GNU make that has `--trace` (GNU make 4.0 or later)."""
    for name in ("gmake", "make"):
        path = shutil.which(name)
        if path is None:
            continue
        version = subprocess.run(
            [path, "--version"], capture_output=True, text=True, check=False
        ).stdout
        match = re.match(r"GNU Make (?P<major>\d+)\.", version)
        if match and int(match.group("major")) >= 4:
            return path
    raise TraceError("trace-ci needs GNU make 4.0 or later on PATH (for --trace)")


def _make_env(
    path_prefix: Path | None = None, ci_env: Sequence[tuple[str, str]] = ()
) -> dict[str, str]:
    """The environment for a dry run: the CI variables CI_ENV, no make flags from
    a parent make, and C messages, which the trace parser reads."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEFILES", "GNUMAKEFLAGS")
    }
    env.update(ci_env)
    env["LC_ALL"] = "C"
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}{os.pathsep}{env.get('PATH', '')}"
    return env


# `--eval` reaches every sub-make through MAKEFLAGS, so each make prints this
# line with its level as it starts, whether or not it prints its directory.
LEVEL_MARK = "__cts_make_level__="
# Why `parse_trace` cannot tell which make printed a command.
HIDDEN_DIRECTORY = "a sub-make with `--no-print-directory`, so trace-ci cannot tell which makefile each command comes from; remove `--no-print-directory` to trace it"
HIDDEN_SYNC = "a sub-make that syncs its output (`-O`) over more than one job, and a `$(MAKE)` or `+` line comes out between its jobs, so trace-ci cannot tell which make each command comes from; `-O` in a `MAKEFLAGS` reaches every sub-make, so remove it there to trace this call"


def make_trace(
    make: str,
    cwd: Path,
    args: Sequence[str],
    path_prefix: Path | None = None,
    ci_env: Sequence[tuple[str, str]] = (),
) -> Trace:
    parsed = parse_make_args(args)
    proc = subprocess.run(
        [
            make,
            "--dry-run",
            "--trace",
            # `-s` hides the directory lines of a sub-make, and `-w` shows them.
            "--print-directory",
            "-C",
            str(cwd),
            "--eval",
            f"$(info {LEVEL_MARK}$(MAKELEVEL))",
            # Parallel sub-makes mix their directory lines. `.NOTPARALLEL`
            # reaches each sub-make, as the line above does, and it runs
            # each make one job at a time, even a `$(MAKE) -j4`.
            "--eval",
            ".NOTPARALLEL:",
            *parsed.args,
            # With one job, make does not sync output (`-O`) in job chunks.
            # The last `-j` wins, so this one goes after the call's own.
            "--jobs=1",
        ],
        # A `$(MAKE) -f -` or a `$(shell cat)` reads the input. With the input
        # of trace-ci, that make can wait at a terminal.
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=_make_env(path_prefix, ci_env),
        check=False,
    )
    commands, hidden, follows, sub_make_dirs = parse_trace(
        proc.stdout, cwd, parsed.options, parsed.goals
    )
    return Trace(
        proc.returncode, tuple(commands), proc.stderr, hidden, follows, sub_make_dirs
    )


def parse_trace(
    output: str,
    cwd: Path,
    options: tuple[str, ...] = (),
    goals: tuple[str, ...] = (),
) -> "ParsedTrace":
    """The commands in the stdout of `make --dry-run --trace`, HIDDEN, and
    FOLLOWS: for each rule run, the makefile and first recipe line of the rule
    that the same make ran next. HIDDEN says why trace-ci cannot tell which
    make printed a command, or is "". SUB_MAKE_DIRS has the directories in
    which a sub-make read a makefile, also when that sub-make printed no
    command.

    GNU make names the FIRST RECIPE LINE of each rule that it runs, not the rule
    header. A command that ends in `\\` goes on to the next line. A sub-make
    prints its rules between `Entering directory` and `Leaving directory`, and
    the parent's rule goes on after it, so each sub-make keeps its own frame.
    The parent's last command is the one that started the sub-make, so it gives
    the sub-make's arguments. Each make prints its level mark once, as it
    starts, so the mark tells a new sub-make from the same make again.

    Output sync (`-O`) puts the mark of a make that syncs from its start in a
    pair of directory lines of its own. With one job, the rest of its output
    is in one more pair. With more jobs, the output of each job is in its own
    pair, and a `$(MAKE)` or `+` line is outside every pair, so a line between
    two of its pairs can be its own or its parent's, and that hides it. A
    sub-make with `--no-print-directory` prints its level mark but no
    `Entering directory` line, and that hides it too."""
    frames = [_Frame(cwd, 0, options, goals)]
    found: list[Traced] = []
    follows: list[Follow] = []
    sub_make_dirs: set[Path] = set()
    runs = 0
    hidden = ""
    pending: list[str] = []
    # The frame that each make level and directory left last, the makes whose
    # mark is in a pair of its own, the make whose mark is the line before,
    # and such a sub-make whose pair ended on the line before.
    left: dict[tuple[int, Path], _Frame] = {}
    synced: list[_Frame] = []
    marked: _Frame | None = None
    after_pair: _Frame | None = None

    def emit(text: str) -> None:
        top = frames[-1]
        found.append(
            Traced(
                *top.where,
                top.index,
                text,
                top.cwd,
                top.run,
                top.level,
                top.options,
                top.goals,
            )
        )
        top.index += 1
        top.last, top.started = text, 0

    for raw in output.splitlines():
        was_marked, marked = marked, None
        was_after_pair, after_pair = after_pair, None
        if pending:
            pending.append(raw)
            if not raw.endswith("\\"):
                emit("\n".join(pending))
                pending = []
            continue
        if m := ENTER.match(raw):
            parent, level = frames[-1], int(m.group("level") or 0)
            directory = Path(m.group("dir"))
            if level == parent.level and directory == parent.cwd:
                frames.append(parent)
            else:
                # The make that left this directory last, entering again; a
                # level mark on the next line names a new make instead.
                frame = left.get(
                    (level, directory),
                    _Frame(directory, level, parent.options, parent.goals),
                )
                frame.pairs += 1
                frames.append(frame)
            continue
        if raw.startswith(LEVEL_MARK):
            top, level = frames[-1], int(raw[len(LEVEL_MARK) :])
            parent = frames[-2] if len(frames) > 1 else top
            if level == top.level and parent.level < level:
                # A new make, so the frame it entered as was not entered.
                top.pairs -= 1
                frames[-1] = _Frame(
                    top.cwd,
                    level,
                    *_sub_make_args(parent.last, parent.started, parent.options),
                )
                parent.started += 1
                marked = frames[-1]
                sub_make_dirs |= _sub_make_dirs(parent.last, parent.cwd, top.cwd)
            if level != top.level:
                hidden = hidden or HIDDEN_DIRECTORY
            continue
        if LEAVE.match(raw):
            if len(frames) > 1:
                top = frames.pop()
                left[top.level, top.cwd] = top
                if top is was_marked:
                    synced.append(top)
                if top in synced and top.level > 0:
                    after_pair = top
            continue
        if MAKE_MESSAGE.match(raw):
            continue
        if m := TRACE_RULE.match(raw):
            top = frames[-1]
            path = Path(m.group("file"))
            # The commands of a built-in rule are in no file of the repository.
            where = (
                None
                if m.group("line") is None
                else (
                    (path if path.is_absolute() else top.cwd / path).resolve(),
                    int(m.group("line")),
                )
            )
            if top.where is not None and where is not None:
                follows.append(Follow(top.run, *where))
            top.where = where
            top.index, top.run, runs = 0, runs, runs + 1
            continue
        if was_after_pair is not None:
            was_after_pair.bare_after = True
        if frames[-1].where is None:
            continue
        if raw.endswith("\\"):
            pending = [raw]
        else:
            emit(raw)
    if pending:
        # The output ended inside a continued command. Keep what it printed.
        emit("\n".join(pending))
    if any(f.pairs > 1 and f.bare_after for f in synced):
        hidden = hidden or HIDDEN_SYNC
    return ParsedTrace(found, hidden, tuple(follows), frozenset(sub_make_dirs))


class ParsedTrace(NamedTuple):
    """What `parse_trace` reads from the output of a dry run."""

    commands: list[Traced]
    hidden: str
    follows: tuple[Follow, ...]
    sub_make_dirs: frozenset[Path]


@dataclass(eq=False)
class _Frame:
    """The state of one make level while `parse_trace` reads its output."""

    cwd: Path
    level: int
    options: tuple[str, ...]
    goals: tuple[str, ...]
    where: tuple[Path, int] | None = None
    index: int = 0
    run: int = 0
    # The last command, and how many sub-makes it started so far.
    last: str = ""
    started: int = 0
    # How many pairs of directory lines it entered, and, for a make that
    # syncs its output, whether a line followed one of its pairs.
    pairs: int = 0
    bare_after: bool = False


def _sub_make_args(
    text: str, n: int, inherited: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The options and goals of the Nth sub-make that the command TEXT starts,
    from 0. A loop starts one make word more than once, so N past the last
    make word reads the last. Make passes its command-line variables down, so
    the sub-make also gets the `VAR=value` words of INHERITED. The frame holds
    the directory, so the options leave out the `-C`. N can name a make word
    that a shell branch skips, so the options can be those of another make."""
    variables = tuple(o for o in inherited if "=" in o and not o.startswith("-"))
    # A wrapper such as `env FOO=1 $(MAKE) -f x.mk` hides the make word, and
    # its `-f` decides which shell the sub-make runs.
    makes = [found[0] for found in _launches(text) if isinstance(found, tuple)]
    if not makes:
        return variables, ()
    words = makes[min(n, len(makes) - 1)]
    args = parse_make_args([unquote(w) for w in words[1:]])
    return variables + args.options, args.goals


def _sub_make_dirs(text: str, cwd: Path, entered: Path) -> set[Path]:
    """The directories in which a sub-make reads a makefile. The command TEXT
    started it in CWD, and it entered ENTERED.

    The N that `_sub_make_args` takes cannot tell which make word started the
    sub-make. A shell branch can skip a make word, and `$(MAKE) --version`
    starts no sub-make. Each make word whose `-C` leads to ENTERED can be the
    one, so only the directories that all of them read count. None count when
    TEXT has a make word that trace-ci cannot follow, or whose start directory
    or makefile it cannot tell. That make word can be the one too."""
    candidates = []
    for node in iter_nodes(parse(text), "command"):
        raw = command_words(node)
        words = unprefixed(raw)
        if not words:
            continue
        # A `cd` moves the start of the make words after it.
        if program_name(words[0]) in DIR_COMMANDS:
            return set()
        found = _launch(words)
        # The recipe shell is the SHELL of the makefile, often `/bin/sh`, and a
        # make after `builtin` can fail there.
        if found == UNTRACED or (found is not None and _bash_only(raw, words)):
            return set()
        if found is None:
            continue
        args = parse_make_args([unquote(w) for w in found[0][1:]])
        start = _fold_directory(cwd, args.directories)
        if start is None or any("$" in f for f in args.files):
            return set()
        if start.resolve() == entered.resolve():
            candidates.append(set(_makefile_dirs(entered, args.options)))
    return set.intersection(*candidates) if candidates else set()


# A conditional directive can sit between the lines of one recipe.
CONDITIONAL = re.compile(r" *(?:ifdef|ifndef|ifeq|ifneq|else|endif)\b")


def recipe_lines(
    text: str, first_line: int, recipe_prefix: str = "\t"
) -> list[RecipeLine]:
    """The logical recipe lines of the rule whose first recipe line is FIRST_LINE.
    A recipe line starts with RECIPE_PREFIX. Each branch of a conditional
    counts, so a branch that make skips makes the count larger than what make
    prints."""
    lines = text.splitlines()
    out: list[RecipeLine] = []
    i = first_line - 1
    while i < len(lines):
        line = lines[i]
        if line.startswith(recipe_prefix):
            start = i
            while lines[i].endswith("\\") and i + 1 < len(lines):
                i += 1
            prefix = (
                re.match(r"[@+\-\s]*", line[len(recipe_prefix) :])
                .group(0)
                .replace(" ", "")
                .replace("\t", "")
            )
            source = "\n".join(lines[start : i + 1])
            # Make runs nothing for an empty line, and prints nothing for it.
            if not re.sub(r"[@+\-\s]", "", source[len(recipe_prefix) :]):
                i += 1
                continue
            runs = "+" in prefix or "$(MAKE)" in source or "${MAKE}" in source
            out.append(RecipeLine(start + 1, i - start + 1, prefix, runs))
        elif line.strip() and not line.startswith("#") and not CONDITIONAL.match(line):
            break
        i += 1
    return out


@dataclass(frozen=True)
class MakeShell:
    """The shell that a make runs its recipe lines with, and the character
    that starts a recipe line (`.RECIPEPREFIX`, a tab by default)."""

    shell: str
    flags: str
    oneshell: bool
    prefix: str = "\t"


PROBE_GOAL = ".cts-trace-probe"
PROBE_SHELL, PROBE_FLAGS, PROBE_PREFIX = (
    "__cts_shell__=",
    "__cts_shellflags__=",
    "__cts_recipeprefix__=",
)


def make_shell(
    make: str,
    cwd: Path,
    options: Sequence[str] = (),
    goals: Sequence[str] = (),
    ci_env: Sequence[tuple[str, str]] = (),
) -> MakeShell:
    """SHELL, .SHELLFLAGS and .ONESHELL as make in CWD, with OPTIONS and the
    environment CI_ENV, sets them for GOALS.

    The rule that `--eval` adds prints the values when make expands its recipe,
    which is after every makefile is read. So the values are the ones that a
    recipe really gets, with each `=` reference expanded. MAKECMDGOALS is set to
    GOALS, because a makefile can test it, and the probe is not the real goal.
    `.ONESHELL` is a special target, and the database that `-p` prints names it."""
    proc = subprocess.run(
        [
            make,
            "-p",
            "--dry-run",
            "-C",
            str(cwd),
            *options,
            f"MAKECMDGOALS={' '.join(goals)}",
            "--eval",
            f"{PROBE_GOAL}: ; @:$(info {PROBE_SHELL}$(SHELL))"
            f"$(info {PROBE_FLAGS}$(.SHELLFLAGS))"
            f"$(info {PROBE_PREFIX}$(.RECIPEPREFIX))",
            PROBE_GOAL,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=_make_env(ci_env=ci_env),
        check=False,
    )
    values: dict[str, str] = {}
    oneshell = False
    for line in proc.stdout.splitlines():
        for name in (PROBE_SHELL, PROBE_FLAGS, PROBE_PREFIX):
            if line.startswith(name):
                values[name] = line[len(name) :]
        oneshell = oneshell or line == ".ONESHELL:"
    if proc.returncode != 0 or PROBE_SHELL not in values:
        raise TraceError(
            f"make in {cwd} did not print its SHELL value:\n{proc.stderr.strip()}"
        )
    return MakeShell(
        values[PROBE_SHELL],
        values.get(PROBE_FLAGS) or "-c",
        oneshell,
        values.get(PROBE_PREFIX) or "\t",
    )
