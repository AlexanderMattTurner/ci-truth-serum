#!/usr/bin/env python3
"""Cap the length of a program written as a shell string.

No linter reads a python, node, perl, ruby or shell program that the shell passes
as a string, so it ships unchecked. Shellcheck reads `sh -c '…'` text as one word. The check finds three shapes:

  - ``python3 -c '<program>'``;
  - ``python3 - <<'PY' … PY``, unless ``-m`` or a FILE operand makes it input data;
  - ``read -r -d '' VAR <<'PY'`` or ``VAR='…'``, then ``python3 -c "$VAR"``.

An interpreter word counts wherever it sits in a command or an array, as in
``setsid bash -c '…'`` or ``cmd=(sh -c "$VAR")``. It reads a quoted heredoc that
starts with a shebang one level deep. A workflow
or composite action passes as its YAML path, and the check reads each `run:`
value that `check-inline-run-length` does not already report. Tune `--max-lines`
and `--max-chars`. Opt out with `# allow-inline-program: <reason>` on the call
or above it.
"""

import argparse
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ARGUMENT_TYPES,
    command_name,
    command_words,
    iter_nodes,
    node_text,
    parse,
    program_name,
    unquote,
)
from _cts_comments import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    shell_comments,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_source_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import is_workflow_path, is_yaml_source, source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_yaml_views import yaml_marker_comments, yaml_run_scalars, yaml_run_script  # noqa: E402,I001  # pylint: disable=wrong-import-position
from check_inline_run_length import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    _check_script as _inline_run_report,
)

OPT_OUT = "allow-inline-program"

# A probe at or below these sizes costs more as a file than inline.
DEFAULT_MAX_LINES = 5
DEFAULT_MAX_CHARS = 200

# Interpreters whose language has a linter, type checker or coverage tool. A shell
# is one: shellcheck reads a script file, but not the text of `sh -c '…'`.
INTERPRETERS = frozenset(
    {"python", "python3", "node", "perl", "ruby", "deno", "bun"}
    | {"sh", "bash", "dash", "ksh", "zsh"}
)

# Options whose VALUE is the program.
PROGRAM_OPTIONS = frozenset({"-c", "-e", "--eval", "-ne", "-pe"})

# An option that NAMES the program file, so a heredoc beside it is input.
MODULE_OPTIONS = frozenset({"-m"})

# Preload options that consume the next word without naming the program.
VALUE_OPTIONS = frozenset({"-r", "--require"})

# Command words that run the next command unchanged. `--wrapper` adds more.
TRANSPARENT_PREFIXES = frozenset(
    {"env", "sudo", "exec", "command", "time", "nohup", "builtin"}
)

# The options of a wrapper that take their value as the NEXT word (`sudo -u root`).
WRAPPER_VALUE_OPTIONS = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "sudo": frozenset(
        {"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt"}
        | {"-C", "--close-from", "-r", "--role", "-t", "--type", "-D", "--chdir"}
        | {"-T", "--command-timeout", "-U", "--other-user"}
    ),
    "exec": frozenset({"-a"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
}

# The `NAME=value` shape of an `env` binding, which the grammar reads as a word.
_ENV_BINDING = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")

# The paths whose YAML holds `run:` values that GitHub hands to a shell.
# How deep to read a generated shell script inside a heredoc body.
_MAX_SHELL_DEPTH = 1


class Limits(NamedTuple):
    """The thresholds and the extra wrapper words for one run."""

    lines: int = DEFAULT_MAX_LINES
    chars: int = DEFAULT_MAX_CHARS
    wrappers: frozenset[str] = TRANSPARENT_PREFIXES


def significant_lines(program: str) -> int:
    """Lines of PROGRAM that carry code, without blank lines or comment lines."""
    return sum(
        1
        for line in (raw.strip() for raw in program.splitlines())
        if line and not line.startswith(("#", "//"))
    )


def _is_long(program: str, limits: Limits) -> bool:
    """True when PROGRAM is past either threshold."""
    return significant_lines(program) > limits.lines or len(program) > limits.chars


def _arguments(command: Node, limits: Limits) -> list[Node] | None:
    """COMMAND's argument nodes when it runs an interpreter, else None.

    The scan steps over a transparent wrapper (`env -i PATH=… python3`) with its
    options and `NAME=value` words.
    """
    words = [
        child
        for child in command.children
        if child.type == "command_name" or child.type in ARGUMENT_TYPES
    ]
    while words:
        text = unquote(node_text(words[0]))
        if _ENV_BINDING.match(text):
            words = words[1:]
        elif (wrapper := program_name(text)) in limits.wrappers:
            words = words[1:]
            takes_value = WRAPPER_VALUE_OPTIONS.get(wrapper, frozenset())
            while words and node_text(words[0]).startswith("-"):
                skip = 2 if unquote(node_text(words[0])) in takes_value else 1
                words = words[skip:]
        else:
            break
    if not words or program_name(node_text(words[0])) not in INTERPRETERS:
        return None
    return words[1:]


def _heredoc_body(command: Node) -> Node | None:
    """The heredoc body COMMAND reads, from its enclosing `redirected_statement`."""
    parent = command.parent
    if parent is None or parent.type != "redirected_statement":
        return None
    if parent.children[0] != command:
        return None
    for redirect in parent.children:
        if redirect.type != "heredoc_redirect":
            continue
        for child in redirect.children:
            if child.type == "heredoc_body":
                return child
    return None


def _reads_stdin_program(args: list[str]) -> bool:
    """True when the interpreter reads its PROGRAM from stdin, not a file or `-m`.

    A bare `-` names stdin. The grammar drops a trailing `-`, so no `-` also means stdin.
    """
    skip = False
    for word in args:
        if skip:
            skip = False
        elif word == "-":
            return True
        elif word in MODULE_OPTIONS:
            return False
        elif word.startswith("-"):
            skip = word in VALUE_OPTIONS
        else:
            return False
    return True


def _referenced_names(node: Node) -> set[str]:
    """The variable names NODE expands."""
    return {
        node_text(name)
        for expansion in iter_nodes(node, "simple_expansion", "expansion")
        for name in expansion.children
        if name.type == "variable_name"
    }


def _long_bindings(root: Node, limits: Limits) -> set[str]:
    """Names bound to a long program, through `read … NAME <<'PY'` or `NAME='…'`."""
    bound: set[str] = set()
    for command in iter_nodes(root, "command"):
        body = _heredoc_body(command)
        if program_name(command_name(command) or "") != "read" or body is None:
            continue
        if _is_long(node_text(body), limits):
            words = [unquote(word) for word in command_words(command)[1:]]
            bound.update(word for word in words if word.isidentifier())
    for assignment in iter_nodes(root, "variable_assignment"):
        name = assignment.child_by_field_name("name")
        value = assignment.child_by_field_name("value")
        if name is None or value is None:
            continue
        # A `$(…)` value binds a command's OUTPUT, not the text written here.
        if next(iter_nodes(value, "command_substitution"), None) is not None:
            continue
        if _is_long(unquote(node_text(value)), limits):
            bound.add(node_text(name))
    return bound


def _program(args: list[Node], command: Node) -> Node | None:
    """The node that holds COMMAND's program: an option's value, or the heredoc
    body when the interpreter reads stdin. None when it runs a file."""
    texts = [node_text(arg) for arg in args]
    for index, text in enumerate(texts[:-1]):
        if text in PROGRAM_OPTIONS:
            return args[index + 1]
    if _reads_stdin_program(texts):
        return _heredoc_body(command)
    return None


def _inner_programs(words: list[Node]) -> Iterator[Node]:
    """The value of each program option that follows an interpreter word in WORDS.

    The interpreter can sit anywhere: after `setsid` or `setpriv`, after a remote
    command's `--`, or inside an array that a later line runs.
    """
    for index, word in enumerate(words):
        if program_name(unquote(node_text(word))) not in INTERPRETERS:
            continue
        rest = words[index + 1 :]
        for position, option in enumerate(rest[:-1]):
            text = unquote(node_text(option))
            if text in PROGRAM_OPTIONS:
                yield rest[position + 1]
            if not text.startswith("-") or text in PROGRAM_OPTIONS:
                break


def _word_lists(root: Node) -> Iterator[tuple[Node, list[Node]]]:
    """Each command and array in ROOT, with its words."""
    for node in iter_nodes(root, "command", "array"):
        words = [
            child
            for child in node.children
            if child.type == "command_name" or child.type in ARGUMENT_TYPES
        ]
        yield node, words


def _is_long_program(program: Node, limits: Limits, bound: set[str]) -> bool:
    """True when PROGRAM's text is long, or it expands a name bound to a long program."""
    text = node_text(program)
    if program.type != "heredoc_body":
        text = unquote(text)
    return _is_long(text, limits) or bool(_referenced_names(program) & bound)


def _sites(script: str, limits: Limits, depth: int) -> Iterator[tuple[int, int]]:
    """(first line, last line) for each long program in SCRIPT."""
    root = parse(script)
    bound = _long_bindings(root, limits)
    for node, words in _word_lists(root):
        span = (node.start_point[0] + 1, node.end_point[0] + 1)
        args = _arguments(node, limits) if node.type == "command" else None
        head = _program(args, node) if args is not None else None
        if head is not None and _is_long_program(head, limits, bound):
            yield span
            continue
        inner = [
            program
            for program in _inner_programs(words)
            if program != head and _is_long_program(program, limits, bound)
        ]
        if inner:
            yield span
            continue
        if args is None and node.type == "command" and depth < _MAX_SHELL_DEPTH:
            body = _heredoc_body(node)
            if body is not None and node_text(body).lstrip().startswith("#!"):
                nested = _violations(node_text(body), limits, depth + 1)
                yield from [span] * len(nested)


def _violations(text: str, limits: Limits, depth: int) -> list[int]:
    """1-based lines of TEXT that run a long program with no opt-out.

    Only a real shell comment opts out.
    """
    lines = source_lines(text)
    view = shell_comments(text)
    return sorted(
        start
        for start, end in _sites(text, limits, depth)
        if not annotated_near(lines, start, OPT_OUT, span_end=end, comments=view)
    )


def violations(text: str, limits: Limits = Limits()) -> list[int]:
    """1-based lines of shell TEXT that run a program past LIMITS."""
    return _violations(text, limits, 0)


def workflow_violations(text: str, limits: Limits = Limits()) -> list[int]:
    """1-based lines of workflow TEXT whose `run:` values run a long program.

    A `run:` value that `check-inline-run-length` reports is skipped.
    """
    lines = source_lines(text)
    # Every `run:` value, and the markers read from the same scripts.
    scalars = yaml_run_scalars(text)
    view = yaml_marker_comments(text, scalars)
    hits: list[int] = []
    for scalar in scalars:
        if _inline_run_report(scalar.value, ""):
            continue
        offset = text.count("\n", 0, scalar.start)
        for start, end in _sites(yaml_run_script(text, scalar), limits, 0):
            line, last = offset + start, offset + end
            if not annotated_near(lines, line, OPT_OUT, span_end=last, comments=view):
                hits.append(line)
    return sorted(hits)


def main(argv: list[str]) -> int:
    """Check each path in ARGV. An unparseable file fails loudly, and the rest still run."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument(
        "--wrapper",
        action="append",
        default=[],
        metavar="NAME",
        help="a command word that runs the next command unchanged (repeatable)",
    )
    parser.add_argument("files", nargs="+")
    args = parser.parse_args(argv)
    limits = Limits(
        args.max_lines, args.max_chars, TRANSPARENT_PREFIXES | set(args.wrapper)
    )
    message = (
        f"a program of more than {limits.lines} significant lines or "
        f"{limits.chars} characters is written as a shell string. Linters, type "
        "checkers and coverage tools read past a string, so the program ships "
        "unchecked. Move it to its own file and run that file. Or annotate "
        f"`# {OPT_OUT}: <reason>`."
    )

    def find(text: str, path: str) -> list[int]:
        if is_workflow_path(path):
            return workflow_violations(text, limits)
        if is_yaml_source(path):
            return []  # YAML that holds no `run:` GitHub executes
        return violations(text, limits)

    return run_source_checks(args.files, find, message)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
