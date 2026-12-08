"""Find each `make` that a CI step or a recipe line starts, with its directory and its arguments."""

import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from .trace_make_args import parse_make_args
from .trace_model import CiStep, MakeCall
from .trace_readers import CI_PLACEHOLDER, ci_shell_text
from .trace_shell import SHELLS, _shell_name

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    command_words,
    iter_nodes,
    node_text,
    parse,
    program_name,
    unprefixed,
    unquote,
)


# Nodes whose value only the shell can compute. A `make` call that holds one
# cannot be traced, because trace-ci does not know the goal or the argument.
EXPANSIONS = (
    "command_substitution",
    "process_substitution",
    "arithmetic_expansion",
    "expansion",
    "simple_expansion",
)


# The nodes whose commands run in a subshell. A `cd` in one does not reach the
# commands after it.
SUBSHELL_SCOPES = frozenset(
    {"subshell", "command_substitution", "process_substitution", "pipeline"}
)
# The nodes whose commands run only on some paths, or only when called. A `cd`
# in one moves the directory for a later command in the same branch, and for
# no command in another branch. After the node, the directory is unknown.
GUARDS = frozenset(
    {
        "if_statement",
        "elif_clause",
        "else_clause",
        "case_item",
        "for_statement",
        "c_style_for_statement",
        "while_statement",
        "function_definition",
    }
)
BRANCH_CLAUSES = frozenset({"elif_clause", "else_clause", "case_item"})
BASH_DIR_COMMANDS = frozenset({"pushd", "popd"})
DIR_COMMANDS = BASH_DIR_COMMANDS | {"cd"}
# The shells that have `builtin`, `pushd` and `popd`. POSIX names none of them,
# and `sh` is bash on one runner and dash on another.
BASH_SHELLS = frozenset({"bash", "zsh"})
MAKE_PROGRAMS = frozenset({"make", "gmake"})


class Wrapper(NamedTuple):
    """A program that runs the command after its own arguments, and its options:
    - VALUES take a value, and FLAGS take none;
    - CHDIR change the directory, and each takes a value unless it is in FLAGS;
    - COMMAND take the command as their value (`env -S 'make check'`).
    FIRST are the words that come before the command, in order: a fixed
    subcommand, or None for any one word (the duration of `timeout`)."""

    values: frozenset[str] = frozenset()
    chdir: frozenset[str] = frozenset()
    first: tuple[str | None, ...] = ()
    flags: frozenset[str] = frozenset()
    command: frozenset[str] = frozenset()


# The options of each wrapper, from its manual. An option that no set lists
# can take the next word as its value, so `_launch` cannot tell whether that
# word is the command.
WRAPPERS = {
    "timeout": Wrapper(
        frozenset({"-s", "--signal", "-k", "--kill-after"}),
        first=(None,),
        flags=frozenset({"--foreground", "--preserve-status", "-v", "--verbose"}),
    ),
    "env": Wrapper(
        frozenset({"-u", "--unset"}),
        frozenset({"-C", "--chdir"}),
        flags=frozenset(
            {"-", "-i", "--ignore-environment", "-0", "--null", "-v", "--debug"}
        ),
        command=frozenset({"-S", "--split-string"}),
    ),
    "sudo": Wrapper(
        frozenset(
            {"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt"}
            | {"-C", "--close-from", "-r", "--role", "-t", "--type"}
            | {"-T", "--command-timeout", "-U", "--other-user"}
        ),
        # A login shell starts in the home directory of the target user.
        frozenset({"-D", "--chdir", "-i", "--login"}),
        flags=frozenset(
            {"-i", "--login", "-A", "--askpass", "-b", "--background"}
            | {"-E", "--preserve-env", "-H", "--set-home", "-K", "-k"}
            | {"--reset-timestamp", "-n", "--non-interactive", "-P"}
            | {"--preserve-groups", "-S", "--stdin", "-s", "--shell"}
        ),
    ),
    "nice": Wrapper(frozenset({"-n", "--adjustment"})),
    "time": Wrapper(
        frozenset({"-f", "--format", "-o", "--output"}),
        flags=frozenset(
            {"-p", "--portability", "-v", "--verbose", "-a", "--append"}
            | {"-q", "--quiet"}
        ),
    ),
    "nohup": Wrapper(),
    "exec": Wrapper(frozenset({"-a"}), flags=frozenset({"-c", "-l"})),
    "stdbuf": Wrapper(frozenset({"-i", "--input", "-o", "--output", "-e", "--error"})),
    "ionice": Wrapper(
        frozenset(
            {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid"}
            | {"-u", "--uid"}
        ),
        flags=frozenset({"-t", "--ignore"}),
    ),
    "xvfb-run": Wrapper(
        frozenset(
            {"-n", "--server-num", "-e", "--error-file", "-f", "--auth-file"}
            | {"-p", "--xauth-protocol", "-s", "--server-args", "-w", "--wait"}
        ),
        flags=frozenset({"-a", "--auto-servernum", "-l", "--listen-tcp"}),
    ),
    "uv": Wrapper(
        frozenset(
            {"--with", "--with-requirements", "--with-editable", "--python", "-p"}
            | {"--extra", "--no-extra", "--group", "--no-group", "--only-group"}
            | {"--package", "--project", "--env-file", "--cache-dir"}
            | {"--index", "--default-index", "--index-url", "-i", "--config-file"}
            | {"--extra-index-url", "--find-links", "-f", "--index-strategy"}
            | {"--keyring-provider", "--allow-insecure-host", "--resolution"}
            | {"--prerelease", "--fork-strategy", "--exclude-newer"}
            | {"--exclude-newer-package", "--config-setting", "-C"}
            | {"--config-settings-package", "--no-build-isolation-package"}
            | {"--upgrade-package", "-P", "--reinstall-package"}
            | {"--refresh-package", "--no-build-package", "--no-binary-package"}
            | {"--link-mode", "--python-platform", "--python-preference"}
            | {"--color"}
        ),
        frozenset({"--directory"}),
        ("run",),
        frozenset(
            {"--frozen", "--locked", "--no-sync", "--isolated", "--all-extras"}
            | {"--no-dev", "--dev", "--all-groups", "--no-default-groups"}
            | {"--no-project", "--active", "--offline", "-q", "--quiet", "-v"}
            | {"--verbose", "--no-cache", "-n", "--refresh", "-U", "--upgrade"}
            | {"--reinstall", "--no-env-file", "--no-progress", "--native-tls"}
        ),
    ),
    "poetry": Wrapper(
        frozenset({"-P", "--project"}),
        frozenset({"-C", "--directory"}),
        ("run",),
        frozenset(
            {"-q", "--quiet", "-v", "--verbose", "-n", "--no-interaction"}
            | {"--no-ansi"}
        ),
    ),
    "pipenv": Wrapper(first=("run",)),
    "pdm": Wrapper(
        frozenset({"-p", "--project"}),
        first=("run",),
        flags=frozenset({"-v", "--verbose", "-q", "--quiet"}),
    ),
    "hatch": Wrapper(
        frozenset({"-e", "--env"}),
        first=("run",),
        flags=frozenset({"-v", "--verbose", "-q", "--quiet"}),
    ),
    "bundle": Wrapper(frozenset({"--gemfile"}), first=("exec",)),
}
# Programs that run a `make` where trace-ci cannot follow it: a shell on a
# script, a container, another host, or a development shell.
ELSEWHERE = SHELLS | {
    "docker",
    "podman",
    "ssh",
    "kubectl",
    "vagrant",
    "nix",
    "nix-shell",
    "devbox",
}
ELSEWHERE_TEXT = (
    "in a shell script, a command string, a container, another host or a "
    "development shell, in a directory that a wrapper option moves to, or "
    "after a wrapper option that trace-ci does not know"
)


class Move(NamedTuple):
    """A `cd`, `pushd` or `popd`. SCOPE is the subshell that it moves, or None
    for the step's own shell. CONDITIONAL is the node below SCOPE that runs it
    only on some paths, or None, and BRANCH is the id of its branch there."""

    scope: object
    conditional: object
    branch: int | None
    name: str
    words: list[str]


def _move_of(node, name: str, words: list[str]) -> Move:
    background = node.next_sibling is not None and node.next_sibling.type == "&"
    if background or node.parent.type == "pipeline":
        return Move(node, None, None, name, words)
    conditional = branch = None
    parent = node.parent
    while parent is not None and parent.type not in SUBSHELL_SCOPES:
        if conditional is None and parent.type in GUARDS:
            branch = parent.id
            conditional = parent.parent if parent.type in BRANCH_CLAUSES else parent
        parent = parent.parent
    return Move(parent, conditional, branch, name, words)


def _branch(conditional, node) -> int:
    """The id of the branch of CONDITIONAL that NODE is in. The `then` branch of
    an `if`, and the body of a loop or a function, is CONDITIONAL itself."""
    for child in conditional.named_children:
        if child.type in BRANCH_CLAUSES and _contains(child, node):
            return child.id
    return conditional.id


def _contains(scope, node) -> bool:
    return scope is None or (
        scope.start_byte <= node.start_byte and node.end_byte <= scope.end_byte
    )


def _apply(stack: list[Path | None], move: Move, node) -> None:
    """Apply MOVE to STACK, whose last entry is the directory of NODE. A target
    that this tool cannot follow, or a move that runs only on some paths to NODE,
    makes the directory None. A move in another branch than NODE's does not
    run on NODE's path."""
    if move.conditional is not None:
        if not _contains(move.conditional, node):
            stack[-1] = None
            return
        if _branch(move.conditional, node) != move.branch:
            return
    if move.name == "popd":
        if len(stack) > 1:
            stack.pop()
        else:
            stack[-1] = None
        return
    args = [unquote(w) for w in move.words[1:]]
    plain = (
        len(args) == 1
        and not args[0].startswith(("~", "-"))
        and "$" not in move.words[1]
    )
    here = stack[-1]
    target = (here / args[0]).resolve() if plain and here is not None else None
    if move.name == "pushd":
        stack.append(target)
    else:
        stack[-1] = target


def _fold_directory(cwd: Path, directories: Sequence[str]) -> Path | None:
    """CWD moved by each `-C DIR` of a make call, in order. The trace then
    starts in the directory whose makefile make reads. None when a DIR is not
    plain."""
    here: Path | None = cwd
    for target in directories:
        if here is not None:
            here = None if not target or "$" in target else (here / target).resolve()
    return here


def _prefix_env(node) -> tuple[tuple[str, str], ...]:
    """The `VAR=value` words written before the command NODE's name."""
    env: list[tuple[str, str]] = []
    for child in node.named_children:
        if child.type != "variable_assignment":
            continue
        value = child.child_by_field_name("value")
        env.append(
            (
                node_text(child.child_by_field_name("name")),
                "" if value is None else unquote(node_text(value)),
            )
        )
    return tuple(env)


UNTRACED = "untraced"


def _bash_only(raw: list[str], words: list[str]) -> bool:
    """Whether a shell that is not in BASH_SHELLS can fail the command RAW,
    which runs WORDS: a `builtin` word comes before WORDS, or WORDS is a
    `pushd` or a `popd`."""
    prefix = raw[: len(raw) - len(words)]
    builtin = "builtin" in map(unquote, prefix)
    return builtin or program_name(words[0]) in BASH_DIR_COMMANDS


def _launch(words: list[str]) -> tuple[list[str], list[str]] | str | None:
    """How the command WORDS runs make. The result is one of these:
    - the words from `make` on, and the `VAR=value` words of the wrappers
      before it, for a make that runs by itself or behind WRAPPERS programs;
    - UNTRACED, for a make that runs where trace-ci cannot follow it (see
      ELSEWHERE_TEXT);
    - None, when WORDS runs no make.

    An option that the WRAPPERS table does not list is read as a flag. That
    option can take the next word as its value, so when the words after that
    word launch a make, the make is UNTRACED and not lost. A `--` ends the
    options."""
    name = program_name(words[0])
    if name in MAKE_PROGRAMS:
        return words, []
    if name in ELSEWHERE:
        return UNTRACED if _mentions_make(words[1:]) else None
    if name not in WRAPPERS:
        return None
    spec = WRAPPERS[name]
    first = list(spec.first)
    env: list[str] = []
    moved = unlisted = ended = False
    i = 1
    while i < len(words):
        text = unquote(words[i])
        options = [] if ended else _wrapper_options(text)
        # Whether the word before is an unlisted option that can take this word.
        after_unlisted, unlisted = unlisted, False
        if text == "--" and not ended:
            ended = True
        elif options:
            for option, value in options:
                if option in spec.command:
                    rest = words[i + 1 :] if value is None else [value, *words[i + 1 :]]
                    return UNTRACED if _mentions_make(rest) else None
                moved |= option in spec.chdir
                if option in spec.values | spec.chdir - spec.flags:
                    i += 0 if value is not None else 1
                    break
                unlisted = value is None and option not in spec.flags
        elif re.fullmatch(r"\w+=.*", text):
            env.append(words[i])
        elif first:
            expected = first.pop(0)
            if expected is not None and text != expected:
                return None
        else:
            found = _launch(words[i:])
            if found is None and after_unlisted and words[i + 1 :]:
                found = None if _launch(words[i + 1 :]) is None else UNTRACED
            if found is None:
                return None
            if moved or found == UNTRACED:
                return UNTRACED
            return found[0], env + found[1]
        i += 1
    return None


def _wrapper_options(text: str) -> list[tuple[str, str | None]]:
    """The options in the word TEXT, each with the value that TEXT holds for
    it, or None. `-iu` holds `-i` and `-u`, and `--user=ci` holds `--user` with
    the value `ci`. A short option that takes a value takes the rest of its
    group, so the value of each letter is the letters after it, and the last
    letter has None. A `-` alone is an option too (`env -` empties the
    environment)."""
    if text == "-":
        return [("-", None)]
    if text.startswith("--") and len(text) > 2:
        name, eq, value = text.partition("=")
        return [(name, value if eq else None)]
    if text.startswith("-") and len(text) > 1:
        letters = text[1:]
        return [(f"-{c}", letters[n + 1 :] or None) for n, c in enumerate(letters)]
    return []


def _mentions_make(words: list[str]) -> bool:
    """Whether a word of WORDS is `make`, or a shell script that runs make."""
    return any(
        _launch(command) is not None
        for word in words
        for command in map(
            unprefixed,
            map(command_words, iter_nodes(parse(unquote(word)), "command")),
        )
        if command
    )


def make_calls(step: CiStep, repo: Path) -> tuple[list[MakeCall], list[int]]:
    """The `make` calls in STEP, and the lines of the calls that cannot be traced.

    A `cd` or `pushd` with one plain argument moves the directory for the
    commands after it in the same shell, and `popd` moves it back. A move that
    runs only on some paths (in a branch, a loop, a function or the background)
    makes the directory unknown after it. A shell outside BASH_SHELLS can fail
    a `pushd`, a `popd` or a `builtin` command, so the directory after one is
    unknown too, and a make after `builtin` cannot be traced. A `make` is
    returned as a line that cannot be traced when its directory is unknown or
    outside the checkout, when it has an expansion or a CI template expression,
    or when `_launch` finds that trace-ci cannot follow it."""
    start = (
        None
        if step.working_directory is None
        else (repo / step.working_directory).resolve()
    )
    bash = _shell_name(step.shell) in BASH_SHELLS
    moves: list[Move] = []
    calls: list[MakeCall] = []
    untraced: list[int] = []
    for node in iter_nodes(parse(ci_shell_text(step.command)), "command"):
        raw = command_words(node)
        words = unprefixed(raw)
        if not words:
            continue
        name = program_name(words[0])
        line = step.lines[min(node.start_point[0], len(step.lines) - 1)]
        unknown = not bash and _bash_only(raw, words)
        if name in DIR_COMMANDS:
            # A bare `cd` moves to a directory that trace-ci cannot tell.
            moves.append(
                _move_of(node, "cd", ["cd"]) if unknown else _move_of(node, name, words)
            )
            continue
        found = _launch(words)
        if found is None:
            continue
        if found == UNTRACED or unknown:
            untraced.append(line)
            continue
        make_words, env_words = found
        stack: list[Path | None] = [start]
        for move in moves:
            if _contains(move.scope, node):
                _apply(stack, move, node)
        args = parse_make_args([unquote(w) for w in make_words[1:]])
        cwd = (
            None if stack[-1] is None else _fold_directory(stack[-1], args.directories)
        )
        if (
            cwd is None
            or not cwd.is_relative_to(repo.resolve())
            or any(True for _ in iter_nodes(node, *EXPANSIONS))
            or CI_PLACEHOLDER in node_text(node)
            or "-" in args.files
        ):
            untraced.append(line)
            continue
        env = step.env + _prefix_env(node)
        env += tuple(tuple(unquote(w).split("=", 1)) for w in env_words)
        calls.append(MakeCall(step, cwd, args.args, line, env))
    return calls, untraced


def _launches(text: str) -> list[tuple[list[str], list[str]] | str | None]:
    """How each command in the shell TEXT runs make, as `_launch` says."""
    return [
        _launch(words)
        for words in map(
            unprefixed, map(command_words, iter_nodes(parse(text), "command"))
        )
        if words
    ]
