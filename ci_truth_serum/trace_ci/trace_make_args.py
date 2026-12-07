"""Parse the arguments of a `make` call, and find the makefile directories that the call reads."""

import re
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

# The options of GNU make 4.3, from the `switches` table in its src/main.c.
# Each name maps to its long name and how it takes a value:
# - "value": the rest of the word, or else the next word;
# - "optional": only the rest of the word (`-Oline`, `--debug=b`);
# - "number": the rest of the word, or else the next word when it is a number;
# - "" (None for a short option): no value.
MAKE_SHORT_OPTIONS = {
    **dict.fromkeys("bBdehikLmnpqrRsStvw"),
    "C": ("directory", "value"),
    "E": ("eval", "value"),
    "f": ("file", "value"),
    "I": ("include-dir", "value"),
    "j": ("jobs", "number"),
    "l": ("load-average", "number"),
    "o": ("old-file", "value"),
    "O": ("output-sync", "optional"),
    "W": ("what-if", "value"),
}
MAKE_LONG_OPTIONS = {
    "always-make": "",
    "assume-new": "value",
    "assume-old": "value",
    "check-symlink-times": "",
    "debug": "optional",
    "directory": "value",
    "dry-run": "",
    "environment-overrides": "",
    "eval": "value",
    "file": "value",
    "help": "",
    "ignore-errors": "",
    "include-dir": "value",
    "jobs": "number",
    "jobserver-auth": "value",
    "jobserver-fds": "value",
    "just-print": "",
    "keep-going": "",
    "load-average": "number",
    "makefile": "value",
    "max-load": "number",
    "new-file": "value",
    "no-builtin-rules": "",
    "no-builtin-variables": "",
    "no-keep-going": "",
    "no-print-directory": "",
    "no-silent": "",
    "old-file": "value",
    "output-sync": "optional",
    "print-data-base": "",
    "print-directory": "",
    "question": "",
    "quiet": "",
    "recon": "",
    "silent": "",
    "stop": "",
    "touch": "",
    "trace": "",
    "version": "",
    "warn-undefined-variables": "",
    "what-if": "value",
}
MAKE_FILE_OPTIONS = frozenset({"file", "makefile"})


class MakeArgs(NamedTuple):
    """The arguments of one make call. DIRECTORIES are its `-C` values, in
    order, and FILES its `-f` values. OPTIONS are its other options, one word
    each, and its `VAR=value` words. GOALS are the rest."""

    directories: tuple[str, ...]
    files: tuple[str, ...]
    options: tuple[str, ...]
    goals: tuple[str, ...]

    @property
    def args(self) -> tuple[str, ...]:
        """Every argument but the `-C` values, as words that make reads back."""
        dashed = any(g.startswith("-") for g in self.goals)
        return (*self.options, *(("--",) if dashed else ()), *self.goals)


def parse_make_args(args: Sequence[str]) -> MakeArgs:
    """ARGS read as GNU make reads them: grouped short options (`-sC dir`),
    a value in the same word or the next, a unique prefix of a long option, and
    options after the goals. An option that make does not know is kept as an
    option word, so make itself rejects it when trace-ci runs it."""
    directories: list[str] = []
    files: list[str] = []
    options: list[str] = []
    goals: list[str] = []
    words = list(args)
    i = 0

    def take(name: str, how: str, attached: str | None) -> None:
        nonlocal i
        value = attached
        if value is None and i < len(words):
            following = words[i]
            if how == "value" or (
                how == "number" and re.fullmatch(r"\d+(?:\.\d*)?|\.\d+", following)
            ):
                value, i = following, i + 1
        if name == "directory":
            directories.append(value or "")
        elif name in MAKE_FILE_OPTIONS:
            files.append(value or "")
            options.append(f"--file={value or ''}")
        else:
            options.append(f"--{name}" if value is None else f"--{name}={value}")

    while i < len(words):
        word = words[i]
        i += 1
        if word == "--":
            for rest in words[i:]:
                (options if "=" in rest else goals).append(rest)
            break
        if word.startswith("--"):
            name, eq, attached = word[2:].partition("=")
            known = (
                [name]
                if name in MAKE_LONG_OPTIONS
                else [n for n in MAKE_LONG_OPTIONS if n.startswith(name)]
            )
            if len(known) != 1:
                options.append(word)
                continue
            if MAKE_LONG_OPTIONS[known[0]]:
                take(known[0], MAKE_LONG_OPTIONS[known[0]], attached if eq else None)
            else:
                options.append(f"--{known[0]}")
            continue
        if word.startswith("-") and len(word) > 1:
            for n, letter in enumerate(word[1:], 2):
                spec = MAKE_SHORT_OPTIONS.get(letter)
                if not spec:
                    options.append(f"-{letter}")
                    continue
                name, how = spec
                rest = word[n:]
                take(name, how, rest or None)
                break
            continue
        (options if "=" in word else goals).append(word)
    return MakeArgs(tuple(directories), tuple(files), tuple(options), tuple(goals))


def _makefile_dirs(cwd: Path, args: Sequence[str]) -> list[Path]:
    """The directories of the makefiles that a make in CWD with ARGS reads:
    each `-f FILE`, or CWD when it names none. A `-f -` reads standard input,
    which is in no directory, and make rejects a `-f ''`."""
    files = parse_make_args(args).files
    if not files:
        return [cwd]
    return [(cwd / f).resolve().parent for f in files if f not in ("", "-")]
