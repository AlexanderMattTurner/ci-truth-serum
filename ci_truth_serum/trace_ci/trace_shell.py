"""Read the options of a step or recipe shell, and find each exit status that the shell loses."""

import re
import shlex
import sys
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_words,
    condition_parts,
    iter_nodes,
    node_text,
    parse,
    program_name,
    unquote,
)


# A pipeline stage or a statement that runs one of these commands has no failure
# worth a finding.
NO_FAILURE = frozenset({"echo", "printf", "true", ":", "yes"})
SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "ash"})


class ShellOptions(NamedTuple):
    """How a shell runs: its interpreter, the options for `set`, and whether a
    failed command stops it (errexit) or fails a pipeline (pipefail)."""

    interpreter: str
    options: list[str]
    errexit: bool
    pipefail: bool


def _shell_words(shell: str) -> list[str]:
    """The words of SHELL from its interpreter on. `env` and its options and
    assignments are skipped, so `/usr/bin/env bash` reads as bash."""
    words = shlex.split(shell)
    while len(words) > 1 and program_name(words[0]) == "env":
        words = words[1:]
        while len(words) > 1 and (words[0].startswith("-") or "=" in words[0]):
            words = words[1:]
    return words


def posix_shell(shell: str) -> bool:
    """Whether SHELL is a POSIX shell, which the bash grammar can read.
    PowerShell and `cmd.exe` are not."""
    return _shell_name(shell) in SHELLS


def _shell_name(shell: str) -> str:
    """The program name of the interpreter of SHELL: `bash` for `/bin/bash -e`."""
    return program_name(_shell_words(shell)[0]).removesuffix(".exe")


def shell_options(shell: str, flags: str) -> ShellOptions:
    """The options of the POSIX SHELL when it runs with FLAGS."""
    words = _shell_words(shell) + shlex.split(flags)
    interpreter = words[0]
    options: list[str] = []
    for word in words[1:]:
        if word in ("{0}", "-c"):
            continue
        if re.fullmatch(r"-[A-Za-z]+", word):
            word = word.replace("c", "")
            if word == "-":
                continue
        options.append(word)
    errexit = "errexit" in options or any(
        re.fullmatch(r"-[A-Za-z]*e[A-Za-z]*", o) for o in options
    )
    pipefail = "pipefail" in options and has_pipefail(interpreter)
    return ShellOptions(interpreter, options, errexit, pipefail)


def has_pipefail(interpreter: str) -> bool:
    """Whether INTERPRETER honours `pipefail`. dash, the usual `/bin/sh`, does not."""
    return program_name(interpreter) in ("bash", "zsh", "ksh")


def _cannot_fail(node) -> bool:
    """A statement that sets the shell state, or that runs a command in NO_FAILURE.

    `X=$(cmd)` takes the status of `cmd`, so it can fail. `export X=$(cmd)` takes
    the status of `export`, which is the separate defect that SC2155 names."""
    if node.type == "variable_assignment":
        return not any(True for _ in iter_nodes(node, "command_substitution"))
    if node.type == "declaration_command":
        return True
    if node.type != "command":
        return False
    words = command_words(node)
    if not words:
        # Only assignments and redirections: `X=1` as a whole statement.
        return True
    return program_name(words[0]) in NO_FAILURE | {"set"}


def _can_lose(node) -> bool:
    """Whether NODE, as a statement, can end with a failed status that a later
    statement hides. A compound statement ends with the status of the last
    statement of the branch or the pass that ran. A `||` list handles the
    failure of its left side: `a || rc=1`, `a || exit 1`. A failed condition
    only picks a branch, so it is not a lost status."""
    kind = node.type
    if kind == "list":
        return node.children[-2].type != "||" and any(
            _can_lose(c) for c in node.named_children
        )
    if kind == "redirected_statement":
        return _can_lose(node.named_children[0])
    if kind == "pipeline":
        return _can_lose(node.named_children[-1])
    if kind in ("if_statement", "case_statement", "compound_statement", "subshell"):
        branches = [node, *node.named_children] if kind == "if_statement" else [node]
        if kind == "case_statement":
            branches = [c for c in node.named_children if c.type == "case_item"]
        return any(
            _can_lose(body[-1])
            for b in branches
            if b.type in BODIES and (body := _body(b))
        )
    if kind in LOOPS:
        body = next((c for c in node.named_children if c.type == "do_group"), None)
        statements = _body(body) if body is not None else []
        return bool(statements) and _can_lose(statements[-1])
    if kind == "command":
        words = command_words(node)
        if words and program_name(words[0]) in ("exit", "return"):
            return False
    if kind in ("negated_command", "function_definition"):
        return False
    return not _cannot_fail(node)


# The nodes whose statements run one after another. A loop's body is its
# `do_group`. A function's body is a `compound_statement`.
BODIES = frozenset(
    {
        "program",
        "do_group",
        "compound_statement",
        "subshell",
        "if_statement",
        "elif_clause",
        "else_clause",
        "case_item",
    }
)
LOOPS = frozenset({"for_statement", "c_style_for_statement", "while_statement"})


def _body(node) -> list:
    """The statements of NODE, one of BODIES, in order. The condition of an
    `if` or an `elif`, its other clauses, and the patterns of a `case` item
    are left out."""
    children = node.children
    if node.type == "case_item":
        close = next((i for i, c in enumerate(children) if c.type == ")"), -1)
        children = children[close + 1 :]
    skip = {c.id for c in condition_parts(node)}
    return [
        c
        for c in children
        if c.is_named
        and c.id not in skip
        and c.type not in ("comment", "elif_clause", "else_clause")
    ]


def _set_changes(statement) -> dict[str, bool]:
    """The `errexit` and `pipefail` changes that a top-level `set` STATEMENT
    makes: `-e` and `-o NAME` turn an option on, `+e` and `+o NAME` turn it off."""
    if statement.type != "command":
        return {}
    words = [unquote(w) for w in command_words(statement)]
    if not words or words[0] != "set":
        return {}
    changes: dict[str, bool] = {}
    for word, after in zip(words[1:], [*words[2:], ""]):
        if re.fullmatch(r"[-+][A-Za-z]*e[A-Za-z]*", word):
            changes["errexit"] = word[0] == "-"
        if re.fullmatch(r"[-+][A-Za-z]*o", word) and after in ("errexit", "pipefail"):
            changes[after] = word[0] == "-"
    return changes


# A `$?` read inside one of these nodes acts on the status of the statement before.
STATUS_READERS = frozenset(
    {"test_command", "binary_expression", "case_statement", "variable_assignment"}
)


def _reads_status(statement) -> bool:
    """Whether STATEMENT acts on `$?`: tests it, compares it, branches on it,
    saves it, or exits with it. `echo "done $?"` only prints it, and so does a
    `$?` in the body of an `if`, so neither counts."""
    for expansion in iter_nodes(statement, "simple_expansion"):
        if node_text(expansion) != "$?":
            continue
        child, node = expansion, expansion.parent
        while node is not None:
            if node.type in STATUS_READERS:
                return True
            if node.type == "command":
                words = command_words(node)
                if words and program_name(words[0]) in ("test", "[", "exit", "return"):
                    return True
            if any(part.id == child.id for part in condition_parts(node)):
                return True
            if node.id == statement.id:
                break
            child, node = node, node.parent
    return False


class LostStatus(NamedTuple):
    """A command whose failure the shell does not report: its row in the
    command, whether a `;`, a `|` or a loop loses it, and its text."""

    row: int
    kind: str
    text: str


def dropped_statuses(
    command: str, errexit: bool, pipefail: bool, interpreter: str = "bash"
) -> list[LostStatus]:
    """Each command whose failure COMMAND does not report.

    Without errexit, `a; b` reports only `b`, in any body: the top level, a
    loop, a branch, a group or a function. A loop reports only its last pass,
    so the last statement of its body is reported too. Without pipefail,
    `a | b` reports only `b`. A statement whose status the next one acts on
    through `$?`, or whose failure a `||` handles, is not reported. A top-level
    `set` changes an option for the code after it: `-e` and `-o NAME` turn it
    on, and `+e` and `+o NAME` turn it off. INTERPRETER says whether the
    shell honours `pipefail`."""
    root = parse(command)
    top = _body(root)
    # The state of each option as each top-level statement starts.
    state = {"errexit": errexit, "pipefail": pipefail}
    states: list[dict[str, bool]] = []
    for statement in top:
        states.append(dict(state))
        for option, on in _set_changes(statement).items():
            if option == "errexit" or has_pipefail(interpreter):
                state[option] = on

    def option(node, name: str) -> bool:
        """NAME's state for NODE: the state of the top-level statement it is in."""
        return next(
            states[i][name]
            for i, s in enumerate(top)
            if s.start_byte <= node.start_byte < s.end_byte
        )

    found: list[LostStatus] = []
    for body in [root, *iter_nodes(root, *(BODIES - {"program"}))]:
        statements = _body(body)
        for statement, after in zip(statements, statements[1:]):
            if option(statement, "errexit") or _reads_status(after):
                continue
            if _can_lose(statement):
                found.append(
                    LostStatus(
                        statement.start_point[0], "sequence", node_text(statement)
                    )
                )
    for loop in iter_nodes(root, *LOOPS):
        body = next((c for c in loop.named_children if c.type == "do_group"), None)
        statements = _body(body) if body is not None else []
        if statements and not option(loop, "errexit") and _can_lose(statements[-1]):
            last = statements[-1]
            found.append(LostStatus(last.start_point[0], "loop", node_text(last)))
    for pipeline in iter_nodes(root, "pipeline"):
        if option(pipeline, "pipefail"):
            continue
        stages = [c for c in pipeline.named_children if c.type != "comment"]
        for stage in stages[:-1]:
            if not _cannot_fail(stage):
                found.append(LostStatus(stage.start_point[0], "pipe", node_text(stage)))
    return found
