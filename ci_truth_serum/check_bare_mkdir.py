#!/usr/bin/env python3
"""Flag a bare `mkdir -p` in shell code, because its exit status alone proves nothing.

On macOS/BSD, `mkdir -p "$X"` exits 0 when `$X` is a dangling symlink, so a
later write fails far from the cause. Verify `[[ -d "$X" ]]` instead.

A violation is a `mkdir` command with a flag word that carries `p` (`-p`, `-pm`,
`--parents`), also under a wrapper such as `sudo`. A `-d` test of the same operand
in the same statement or the next one clears it.

The check misses a `mkdir -p` inside a string for a nested shell
(`bash -c "mkdir -p x"`).

Opt out with `# bare-mkdir-ok: <reason>` on the `mkdir` line or the line above.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_words,
    iter_nodes,
    node_text,
    parse,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "bare-mkdir-ok"

# A whole flag word that carries `p`: `-p`, `-pm`, `--parents`.
_P_FLAG_RE = re.compile(r"^(?:-[A-Za-z]*p[A-Za-z]*|--parents)$")

# The `mkdir` flags that take the next word as a value (`-m 700`).
_MKDIR_VALUE_FLAGS = frozenset({"-m", "--mode"})

# The nodes whose children are a statement sequence.
_BLOCK_TYPES = frozenset({"program", "compound_statement", "subshell", "do_group"})

# Statements past the create's own to search. A wider window credits a check that guards another use.
_LOOKAHEAD = 1

MESSAGE = (
    "bare `mkdir -p` — on macOS/BSD its exit status is 0 even over a dangling "
    "symlink, so a later write dies cryptically. Verify the post-condition "
    f'(`[[ -d "$X" ]]`), or annotate `# {OPT_OUT}: <reason>`.'
)


def _is_bare_mkdir_p(command_node) -> bool:
    """True when COMMAND_NODE's words carry `mkdir` and then a flag that carries `p`."""
    words = [unquote(word) for word in command_words(command_node)]
    try:
        start = words.index("mkdir")
    except ValueError:
        return False
    return any(_P_FLAG_RE.match(word) for word in words[start + 1 :])


def _mkdir_targets(command_node) -> list[str]:
    """The directory operands of COMMAND_NODE's `mkdir`, with flags and their values skipped."""
    words = [unquote(word) for word in command_words(command_node)]
    try:
        start = words.index("mkdir")
    except ValueError:
        return []
    targets: list[str] = []
    skip_value = False
    for word in words[start + 1 :]:
        if skip_value:
            skip_value = False
            continue
        if word in _MKDIR_VALUE_FLAGS:
            skip_value = True
            continue
        if word.startswith("-"):
            continue
        targets.append(word)
    return targets


def _dir_test_targets(node) -> list[str]:
    """The directory operand that NODE tests with `-d`, in `[[ ]]`, `[ ]`, or `test`.

    A negated test (`[[ ! -d "$X" ]]`) does not match."""
    if node.type == "test_command":
        for child in node.children:
            if (
                child.type == "unary_expression"
                and len(child.children) >= 2
                and node_text(child.children[0]) == "-d"
            ):
                return [unquote(node_text(child.children[1]))]
        return []
    if node.type == "command":
        words = [unquote(word) for word in command_words(node)]
        head = words[0].rsplit("/", 1)[-1] if words else ""
        if head == "test" and len(words) >= 3 and words[1] == "-d":
            return [words[2]]
    return []


def _statement(node):
    """The statement that holds NODE, as a direct child of its nearest `_BLOCK_TYPES` node."""
    while node.parent is not None and node.parent.type not in _BLOCK_TYPES:
        node = node.parent
    return node


def _window(create):
    """CREATE's own statement and the next `_LOOKAHEAD` in its block."""
    statement = _statement(create)
    block = statement.parent
    if block is None:
        return [statement]
    siblings = [child for child in block.children if child.is_named]
    index = next(
        (i for i, node in enumerate(siblings) if node.id == statement.id), None
    )
    return [] if index is None else siblings[index : index + 1 + _LOOKAHEAD]


def _verified_nearby(create, targets: set[str]) -> bool:
    """True when a `-d` test on one of CREATE's TARGETS follows CREATE in its window."""
    return any(
        node.start_byte > create.start_byte and set(_dir_test_targets(node)) & targets
        for statement in _window(create)
        for node in iter_nodes(statement, "test_command", "command")
    )


def violations(text: str) -> list[int]:
    """1-based line numbers of each bare `mkdir -p` that no test or opt-out clears."""
    physical = source_lines(text)
    said = shell_comments(text)
    hits: set[int] = set()
    for command_node in iter_nodes(parse(text), "command"):
        if not _is_bare_mkdir_p(command_node):
            continue
        targets = set(_mkdir_targets(command_node))
        if targets and _verified_nearby(command_node, targets):
            continue
        lineno = command_node.start_point[0] + 1
        end_line = command_node.end_point[0] + 1
        if annotated_near(physical, lineno, OPT_OUT, span_end=end_line, comments=said):
            continue
        hits.add(lineno)
    return sorted(hits)


def main(argv: list[str]) -> int:
    """Run the detector over ARGV."""
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
