#!/usr/bin/env python3
"""Ban ``flock <number>`` — a lock taken on a hardcoded file descriptor.

Given a NUMBER, ``flock`` locks a descriptor that the caller already opened. The
check flags such a call when its file never opens that number::

    flock -x 200                   # who opened 200? not this script

When fd 200 is not open, ``flock`` exits non-zero, and ``set -e`` stops the script.
When another file holds fd 200, ``flock`` locks that file, and two runs both
proceed. Open the descriptor in the same file, and let bash 4.1 pick the number::

    exec {lock_fd}>/var/lock/deploy
    flock -x "$lock_fd"

An ``exec 9>FILE`` in the same file also passes, unless you give
``--no-exec-exemption``. A computed descriptor and a PATH operand pass. The check
reads a ``flock`` that a prefix runs, such as ``sudo flock 9``. ``--wrapper NAME``
adds a wrapper function of the repo to the prefixes, and you can repeat it.
``sudo`` and ``doas`` close every descriptor above 2, so the exec exemption does
not apply behind them. The check parses the bash grammar, so a message or a heredoc
body is text. A file that takes the descriptor from its caller by contract opts
out with ``# allow-fixed-fd: <reason>`` on the line or the comment block above it.
The reason is required.
"""

import argparse
import re
import sys
from pathlib import Path

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ARGUMENT_TYPES,
    is_lookup,
    iter_nodes,
    node_text,
    parse,
    program_name,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-fixed-fd"

MESSAGE = (
    "this `flock` locks a hardcoded file descriptor, and nothing in this file "
    "makes that number safe to lock. Behind `sudo` or `doas`, an `exec 9>FILE` "
    "here cannot make it safe, because both close the descriptor first. "
    "When nothing opened it, `flock` exits non-zero at a line that reads like a "
    "lock acquisition; when something else holds that number, the lock guards a "
    "different file and both runs still report success. Open it here — "
    '`exec {lock_fd}>FILE` then `flock -x "$lock_fd"` — '
    f"or annotate `# {OPT_OUT}: <reason>`"
)

# The program names that ARE util-linux flock. A script may spell either the bare
# name or an absolute path.
_FLOCK_NAMES = frozenset({"flock"})

# Commands that run the next program, each with its options that take the next word.
_PREFIXES: dict[str, frozenset[str]] = {
    "command": frozenset(),
    "doas": frozenset({"-C", "-u"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "exec": frozenset({"-a"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "nohup": frozenset(),
    "sudo": frozenset(
        {
            "-C",
            "--close-from",
            "-D",
            "--chdir",
            "-g",
            "--group",
            "-h",
            "--host",
            "-p",
            "--prompt",
            "-R",
            "--chroot",
            "-r",
            "--role",
            "-T",
            "--command-timeout",
            "-t",
            "--type",
            "-U",
            "--other-user",
            "-u",
            "--user",
        }
    ),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
}

# The prefixes that close every descriptor above 2 before they run the program.
_CLOSING_PREFIXES = frozenset({"sudo", "doas"})

# An `env` or `sudo` operand that sets a variable rather than naming the program.
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# A file descriptor operand: a bare non-negative integer, quoted or not.
_FD = re.compile(r"^[0-9]+$")

# The long options of flock that take the next word as a value when written without `=`.
_VALUE_LONG_OPTIONS = frozenset(
    {"--wait", "--timeout", "--conflict-exit-code", "--command"}
)

# The short options of flock that take a value: a timeout, an exit code, a command.
_VALUE_SHORT_OPTIONS = frozenset("wEc")


def _word_nodes(command: Node) -> list[Node]:
    """The argument children of COMMAND in order, its name first, without redirects."""
    words: list[Node] = []
    for child in command.children:
        if child.type == "command_name":
            words.extend(child.children)
        elif child.type in ARGUMENT_TYPES:
            words.append(child)
    return words


def _operand(words: list[str]) -> str | None:
    """The first non-option word in WORDS, the tokens after `flock`, or None.

    A `--` ends the options."""
    resume = 0
    for index, word in enumerate(words):
        if index < resume:
            continue
        if word == "--":
            return words[index + 1] if index + 1 < len(words) else None
        if word.startswith("--"):
            name, joined, _ = word.partition("=")
            resume = index + (1 if joined or name not in _VALUE_LONG_OPTIONS else 2)
        elif word.startswith("-") and len(word) > 1:
            resume = index + _short_cluster_width(word)
        else:
            return word
    return None


def _short_cluster_width(word: str) -> int:
    """The number of words that a short-option cluster spans, WORD included.

    A letter that takes a value ends the cluster, as in `-w5` or `-w 5`."""
    for position, letter in enumerate(word[1:], start=1):
        if letter in _VALUE_SHORT_OPTIONS:
            return 1 if word[position + 1 :] else 2
    return 1


# The `sudo` options that run no program, such as a listing or an edit.
_NON_RUNNING_SUDO_OPTIONS = frozenset(
    {"-e", "--edit", "-K", "--remove-timestamp", "-l", "--list", "-v", "--validate"}
)

# The prefixes whose `NAME=VALUE` operands set a variable for the program.
_ASSIGNING_PREFIXES = frozenset({"env", "sudo"})


def _skip_prefix_options(words: list[str], index: int, prefix: str) -> int:
    """The index of the first word at or after INDEX that is not an option of PREFIX.

    The walk also skips a `NAME=VALUE` operand. A `sudo` option that runs no
    program gives `len(words)`."""
    value_options = _PREFIXES[prefix]
    skip_next = False
    for position in range(index, len(words)):
        word = unquote(words[position])
        if skip_next:
            skip_next = False
        elif word == "--":
            return position + 1
        elif prefix == "sudo" and word in _NON_RUNNING_SUDO_OPTIONS:
            return len(words)
        elif prefix in _ASSIGNING_PREFIXES and _ASSIGNMENT.match(word):
            continue
        elif word.startswith("-") and len(word) > 1:
            skip_next = word in value_options
        else:
            return position
    return len(words)


def _flock_position(words: list[str], wrappers: frozenset[str]) -> tuple[int, bool]:
    """The index of the `flock` word that WORDS run, or -1, and whether a prefix
    closed the inherited descriptors first."""
    closed = False
    resume = 0
    for index, word in enumerate(words):
        if index < resume:
            continue
        name = program_name(word)
        if name in _FLOCK_NAMES:
            return index, closed
        if name in wrappers:
            continue
        if name not in _PREFIXES or is_lookup(words[index:]):
            break
        closed = closed or name in _CLOSING_PREFIXES
        resume = _skip_prefix_options(words, index + 1, name)
    return -1, closed


def _exec_descriptors(root: Node) -> set[str]:
    """The literal descriptors that an `exec` in this file binds.

    A redirect on any other command lasts only for that command."""
    opened: set[str] = set()
    for statement in iter_nodes(root, "redirected_statement"):
        command = statement.child_by_field_name("body")
        if command is None or command.type != "command":
            continue
        words = _word_nodes(command)
        if not words or program_name(node_text(words[0])) != "exec":
            continue
        for redirect in iter_nodes(statement, "file_redirect"):
            descriptor = redirect.child_by_field_name("descriptor")
            if descriptor is not None:
                opened.add(node_text(descriptor))
    return opened


def violations(
    text: str,
    root: Node | None = None,
    wrappers: frozenset[str] = frozenset(),
    exec_exempts: bool = True,
) -> list[int]:
    """1-based lines in TEXT where `flock` locks a literal descriptor that TEXT
    never opens.

    WRAPPERS names wrapper functions. EXEC_EXEMPTS False also reports a descriptor
    that an `exec` opens. The finding sits on the line of the `flock` word.
    """
    root = parse(text) if root is None else root
    lines = source_lines(text)
    said = shell_comments(text)
    opened = _exec_descriptors(root) if exec_exempts else set()
    hits = set()
    for command in iter_nodes(root, "command"):
        words = _word_nodes(command)
        texts = [node_text(word) for word in words]
        position, closed = _flock_position(texts, wrappers)
        if position < 0:
            continue
        operand = _operand(texts[position + 1 :])
        if operand is None:
            continue
        descriptor = unquote(operand)
        if not _FD.match(descriptor) or (descriptor in opened and not closed):
            continue
        hits.add(words[position].start_point[0] + 1)
    return sorted(
        line for line in hits if not annotated_near(lines, line, OPT_OUT, comments=said)
    )


def main(argv: list[str]) -> int:
    """Run the detector over the files in ARGV.

    A file that the grammar refuses fails by name. An empty file list exits 2.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wrapper",
        action="append",
        default=[],
        metavar="NAME",
        help="a function that runs its first argument as the program, as "
        "`sudo` does (repeatable)",
    )
    parser.add_argument(
        "--no-exec-exemption",
        action="store_true",
        help="also report a descriptor that an `exec N>FILE` in the file opens",
    )
    parser.add_argument("files", nargs="*")
    args = parser.parse_args(argv)
    if not args.files:
        parser.error(
            "no files to scan. This check reads only the paths you give it, so "
            "an empty run would report a clean pass over nothing."
        )
    wrappers = frozenset(args.wrapper)

    def find(text: str) -> list[int]:
        return violations(
            text, wrappers=wrappers, exec_exempts=not args.no_exec_exemption
        )

    return run_line_checks(args.files, find, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
