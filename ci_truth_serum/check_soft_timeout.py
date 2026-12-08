#!/usr/bin/env python3
"""Ban a `timeout` bound the bounded command can ignore.

`timeout 60 cmd` sends SIGTERM, which a command can catch or block, so the
command can outlive the bound. `--kill-after=N` (`-k N`) or `-s KILL` sends
SIGKILL, which no process can catch. The check reads the bash grammar, and a
`timeout` counts in these positions:

- the name of a `command` (``timeout 60 cmd``);
- a later word of a `command`, with a duration and a command word after it;
- the first element of an `array` (``run=(timeout 600)``).

Opt out with `# allow-soft-timeout: <reason>` on the command's lines or the line
above, when a SIGKILL would leave state half written.
"""

import re
import sys
from pathlib import Path
from typing import NamedTuple

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ARGUMENT_TYPES,
    iter_nodes,
    node_text,
    parse,
    program_name,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import MESSAGE_PREFIX, run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-soft-timeout"

MESSAGE = (
    "this `timeout` sends only SIGTERM, which the bounded command can catch, "
    "block, or never reach — so the command can outlive the bound, and the "
    "bound stops being a limit. Add `--kill-after=<grace>` (or `-s KILL` to go "
    f"straight to the signal nothing survives), or annotate `# {OPT_OUT}: "
    "<reason>` when the command must be asked to stop and never killed."
)

# macOS ships GNU coreutils under a `g` prefix.
_TIMEOUT_NAMES = frozenset({"timeout", "gtimeout"})

# timeout's duration argument: a number with an optional unit suffix.
_DURATION = re.compile(r"^[0-9]+(?:\.[0-9]+)?[smhd]?$")

# timeout's long options that take their value in the NEXT word without `=`.
_VALUE_LONG_OPTIONS = frozenset({"--kill-after", "--signal"})


class _Bound(NamedTuple):
    """One `timeout` call read off the words that follow its own name."""

    escalates: bool  # a SIGKILL is scheduled (`-k`) or sent outright (`-s KILL`)
    duration: str | None  # the deadline word, or None when these words are no call
    consumed: int  # words the call itself spans, up to and including the duration


def _names_sigkill(value: str) -> bool:
    """True when VALUE names SIGKILL."""
    return unquote(value).upper().removeprefix("SIG") in {"KILL", "9"}


def _is_duration(word: str) -> bool:
    """True when WORD can be timeout's deadline: a literal or a computed value."""
    return bool(_DURATION.match(unquote(word)) or "$" in word or "`" in word)


def _next_word(words: list[str], index: int) -> str:
    """The word after WORDS[INDEX], or empty."""
    return words[index + 1] if index + 1 < len(words) else ""


def _read_long_option(words: list[str], index: int) -> tuple[bool, int]:
    """Read WORDS[INDEX] as a `--long` option: (escalates, words used)."""
    name, joined, value = words[index].partition("=")
    signal = value if joined else _next_word(words, index)
    escalates = name == "--kill-after" or (
        name == "--signal" and _names_sigkill(signal)
    )
    takes_next = not joined and name in _VALUE_LONG_OPTIONS
    return escalates, 2 if takes_next else 1


def _read_short_options(words: list[str], index: int) -> tuple[bool, int]:
    """Read WORDS[INDEX] as a short-option cluster (`-k`, `-k10`, `-vk`):
    (it schedules a SIGKILL, words used)."""
    for position, letter in enumerate(words[index][1:], start=1):
        attached = words[index][position + 1 :]
        used = 1 if attached else 2
        if letter == "k":
            return True, used
        if letter == "s":
            return _names_sigkill(attached or _next_word(words, index)), used
    return False, 1


def _read_bound(words: list[str]) -> _Bound:
    """The `timeout` call WORDS spell, WORDS being the tokens after its name.
    Reading stops at the duration, as later words belong to the bounded command."""
    escalates = False
    index = 0
    while index < len(words):
        word = words[index]
        if word == "--":
            index += 1
            break
        if word.startswith("--"):
            found, used = _read_long_option(words, index)
        elif word.startswith("-") and len(word) > 1:
            found, used = _read_short_options(words, index)
        else:
            break
        escalates = escalates or found
        index += used
    if index >= len(words) or not _is_duration(words[index]):
        return _Bound(escalates, None, 0)
    return _Bound(escalates, words[index], index + 1)


def _word_nodes(node: Node) -> list[Node]:
    """The argument-carrying children of a `command` or an `array`, in order,
    with the name. Redirects stay out, so `>&2` is not a duration."""
    words: list[Node] = []
    for child in node.children:
        if child.type == "command_name":
            words.extend(child.children)
        elif child.type in ARGUMENT_TYPES:
            words.append(child)
    return words


def _soft_bounds(node: Node, needs_command: bool) -> list[Node]:
    """The `timeout` words in NODE whose call schedules no SIGKILL. NEEDS_COMMAND
    demands a command word past the duration when `timeout` is not first."""
    words = _word_nodes(node)
    texts = [node_text(word) for word in words]
    hits = []
    for index, text in enumerate(texts):
        if program_name(text) not in _TIMEOUT_NAMES:
            continue
        rest = texts[index + 1 :]
        bound = _read_bound(rest)
        if bound.duration is None:
            continue
        if needs_command and index > 0 and bound.consumed >= len(rest):
            continue
        if not bound.escalates:
            hits.append(words[index])
    return hits


def violations(text: str, root: Node | None = None) -> list[int]:
    """1-based lines in TEXT of each `timeout` word whose bound sends no SIGKILL."""
    root = parse(text) if root is None else root
    lines = source_lines(text)
    said = shell_comments(text)
    hits = set()
    for command in iter_nodes(root, "command"):
        names = [node_text(word) for word in _word_nodes(command)]
        # The arguments of a command that only PRINTS are text.
        if names and MESSAGE_PREFIX.match(program_name(names[0])):
            continue
        hits.update(word.start_point[0] + 1 for word in _soft_bounds(command, True))
    for array in iter_nodes(root, "array"):
        hits.update(word.start_point[0] + 1 for word in _soft_bounds(array, False))
    return sorted(
        line for line in hits if not annotated_near(lines, line, OPT_OUT, comments=said)
    )


def main(argv: list[str]) -> int:
    """Run the detector over ARGV, refusing by name a file it cannot read."""
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
