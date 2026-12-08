#!/usr/bin/env python3
"""Ban unjustified exit-status suppression (``|| true`` / ``|| :``).

``cmd || true`` discards the exit status, so a real failure becomes a silent success.
The check parses the script with the bash grammar. A ``|| true`` inside a quoted
message or a heredoc body is text, so it is not a finding. These shapes pass without
an annotation:

- a value capture: ``$(…)``, ``<(…)``, a backtick, or ``var=$(cmd) || true``;
- a command that sends its output to ``/dev/null``.

The ``/dev/null`` allowance does not cover a git verb that changes the worktree, the
index or history, such as ``merge``. Its status is the only proof that the change ran.
For example, ``git merge … >/dev/null || true`` fails with no committer identity, and
the next ``git diff`` then reports no conflicts. The capture allowance does not cover
a producer that reports failure through stdout: ``gh api``, ``gh graphql``, ``jq``,
``yq`` and ``curl -f``. The caller then reads an error body as data. The check also
judges the quoted script of ``bash -c``, when the text of that script is literal.

Any other suppression needs ``# allow-exit-suppress: <reason>`` on the same line or the
line above. The reason is required. ``--producer-only`` keeps only the producer rule.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ARGUMENT_TYPES,
    code_children,
    command_name,
    command_words,
    iter_nodes,
    node_text,
    own_redirects,
    parse,
    unquote,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-exit-suppress"

MESSAGE = (
    "exit status suppressed with `|| true`, and a real failure would leave no "
    "trace: either the command's own output is kept while its status is "
    "dropped; or a git command mutates the worktree/index/history and only its "
    "status proves the mutation ran; or a captured value comes from a producer "
    "(`gh api`/`gh graphql`, `jq`/`yq`, `curl -f`) that reports ITS OWN failure "
    "through that captured output, so the caller reads an error as data. Check "
    f"the status before trusting the output, or annotate `# {OPT_OUT}: <reason>`."
)

# The no-op suppressors, as command names, so `|| truelove` is a different command.
_NOOP_COMMANDS = frozenset({"true", ":"})

_OPERATORS = frozenset({"||", "&&", "|", "|&", ";", ";;", "&", "\n"})

_SUBSTITUTIONS = frozenset({"command_substitution", "process_substitution"})

_DEVNULL = "/dev/null"

# The git verbs that change the worktree, the index or history. A later command
# depends on them. Read-only verbs keep the `/dev/null` allowance.
_GIT_MUTATION_VERBS = frozenset(
    {
        "merge",
        "rebase",
        "cherry-pick",
        "revert",
        "am",
        "apply",
        "commit",
        "add",
        "reset",
        "restore",
        "checkout",
        "switch",
        "update-ref",
        "stash",
        "clean",
        "rm",
        "mv",
    }
)
# `git`, or a thin wrapper around it, such as `git_as_bot -C … merge …`.
_GIT_COMMAND = re.compile(r"^git(?:_\w+)?$")
# The git global flags that take the next token as a value, such as `-c user.name=b`.
_GIT_VALUE_FLAGS = frozenset({"-C", "-c"})

# A shell runs its `-c` argument as a script. The check judges that script by the
# same rules, with the same allowances.
_SHELLS = frozenset({"bash", "sh", "dash", "zsh", "ksh", "ash"})
# `-c`, or a short cluster that ends in it, such as `sh -ec '…'`.
_DASH_C = re.compile(r"^-[A-Za-z]*c$")

# The data readers whose non-zero exit means that the query or the input was wrong.
_READERS = frozenset({"jq", "yq"})

# The `gh` subcommands that return a server's error as ordinary stdout.
_GH_SUBCOMMANDS = frozenset({"api", "graphql"})

# The `gh` global flags that take the next token as a value, such as `-R owner/repo`.
_GH_VALUE_FLAGS = frozenset({"-R", "--repo", "--hostname"})

_CURL_FAIL_FLAGS = frozenset({"--fail", "--fail-with-body"})

# Wrappers that pass the output of the next program through unchanged.
_TRANSPARENT_PREFIXES = frozenset(
    {"time", "command", "builtin", "nohup", "sudo", "exec"}
)

# The `env` flags that take the next argument as a value, such as `-u NAME`.
_ENV_VALUE_FLAGS = frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _skip_env_prefix(words: tuple[str, ...]) -> tuple[str, ...]:
    """WORDS after the `env` flags, a bare `--` and `NAME=VALUE` operands."""
    i = 0
    while i < len(words):
        word = words[i]
        if word == "--":
            i += 1
            break
        if word in _ENV_VALUE_FLAGS:
            i += 2
            continue
        if word.startswith("-") and word != "-":
            i += 1
            continue
        if _ENV_ASSIGNMENT.match(word):
            i += 1
            continue
        break
    return words[i:]


_SUBSTITUTION_DELIMITERS = frozenset({"$(", ")", "`", "<(", ">("})
_STATEMENT_TERMINATORS = frozenset({";", "\n"})


def _first_operand(words: tuple[str, ...], value_opts: frozenset[str]) -> str | None:
    """The first non-option word in WORDS, or None. VALUE_OPTS take a value."""
    i = 0
    while i < len(words):
        word = words[i]
        if word in value_opts:
            i += 2
            continue
        if word.startswith("-"):
            i += 1
            continue
        return word
    return None


def _fails_hard(words: tuple[str, ...]) -> bool:
    """True when WORDS carry the curl `-f` flag, also in a cluster such as `-fsSL`."""
    return any(
        word in _CURL_FAIL_FLAGS
        or (
            word.startswith("-")
            and not word.startswith("--")
            and word[1:].isalpha()
            and "f" in word
        )
        for word in words
    )


def _is_producer(command) -> bool:
    """True when COMMAND is a producer that reports its failure through stdout."""
    words = tuple(command_words(command))
    if not words:
        return False
    name, rest = words[0], words[1:]
    while rest and (name in _TRANSPARENT_PREFIXES or name == "env"):
        if name == "env":
            rest = _skip_env_prefix(rest)
            if not rest:
                return False
        name, rest = rest[0], rest[1:]
    program = name.rsplit("/", 1)[-1]
    if program in _READERS:
        return True
    if program == "gh":
        return _first_operand(rest, _GH_VALUE_FLAGS) in _GH_SUBCOMMANDS
    return program == "curl" and _fails_hard(rest)


def _captured_status_source(node):
    """The one command whose exit status a value capture reports, or None.

    A pipeline reports its last stage, and a negated capture gives None."""
    while True:
        if node.type == "variable_assignment":
            node = node.children[-1]
            continue
        if node.type in ("string", "raw_string"):
            content = [c for c in node.children if c.type not in ('"', "'")]
            if len(content) != 1:
                return None
            node = content[0]
            continue
        if node.type in _SUBSTITUTIONS:
            stmts = [
                c
                for c in node.children
                if c.type not in _SUBSTITUTION_DELIMITERS
                and c.type not in _STATEMENT_TERMINATORS
            ]
            if not stmts:
                return None
            node = stmts[-1]
            continue
        if node.type == "negated_command":
            return None
        operands = _operands(node)
        if node.type in ("list", "pipeline") and operands:
            node = operands[-1]
            continue
        if node.type == "redirected_statement":
            body = next(
                (
                    c
                    for c in node.children
                    if c.type not in ("file_redirect", "heredoc_redirect")
                ),
                None,
            )
            if body is None:
                return None
            node = body
            continue
        return node


def _is_captured_producer(node) -> bool:
    """True when the value capture NODE reports the status of a producer."""
    command = _captured_status_source(node)
    return command is not None and command.type == "command" and _is_producer(command)


def _operands(node) -> list:
    """NODE's branches, with the operator tokens between them dropped."""
    return [child for child in code_children(node) if child.type not in _OPERATORS]


def _is_noop(node) -> bool:
    """True when NODE, the right operand of ``||``, is ``true`` or ``:``.

    A trailing pipe makes the operand a pipeline, so its first stage counts."""
    while node.type == "pipeline" and _operands(node):
        node = _operands(node)[0]
    return command_name(node) in _NOOP_COMMANDS


def _inside_substitution(node) -> bool:
    """True when NODE sits inside a ``$(…)`` / ``<(…)`` / backtick capture."""
    parent = node.parent
    while parent is not None:
        if parent.type in _SUBSTITUTIONS:
            return True
        parent = parent.parent
    return False


def _is_capture_assignment(node) -> bool:
    """True when NODE is an assignment whose whole value is a substitution.

    A partial value such as `var="pre$(cmd)"` does not count."""
    if node.type != "variable_assignment":
        return False
    value = node.children[-1]
    if value.type in _SUBSTITUTIONS:
        return True
    if value.type not in ("string", "raw_string"):
        return False
    content = [child for child in value.children if child.type not in ('"', "'")]
    return len(content) == 1 and content[0].type in _SUBSTITUTIONS


def _suppressed_command(node) -> tuple[object, list]:
    """(the simple command whose exit status NODE reports, its output redirects).

    In `a >/dev/null && b || true`, the redirect belongs to `a`, not to `b`."""
    redirects: list = []
    while True:
        children = node.children
        operands = _operands(node)
        if node.type in ("list", "pipeline") and operands:
            node = operands[-1]
            continue
        if node.type == "negated_command" and children:
            node = children[-1]
            continue
        # Only direct children count, because a deeper redirect belongs to another
        # command. A `heredoc_redirect` holds the trailing `>f` of `cat <<EOF >f`.
        redirects += own_redirects(node)
        body = next(
            (
                c
                for c in children
                if c.type not in ("file_redirect", "heredoc_redirect")
            ),
            None,
        )
        if node.type != "redirected_statement" or body is None:
            return node, redirects
        node = body


def _discards_output(redirect) -> bool:
    """True when REDIRECT sends a stream to /dev/null with a `>` operator.

    The grammar can fold a later argument into the `file_redirect`."""
    children = redirect.children
    operator = next(
        (
            index
            for index, child in enumerate(children)
            if ">" in child.type and not child.type.startswith("<")
        ),
        None,
    )
    if operator is None or operator + 1 >= len(children):
        return False
    return unquote(node_text(children[operator + 1])) == _DEVNULL


def _mutates_git(command) -> bool:
    """True when COMMAND is a git verb that changes the worktree, index or history."""
    name = command_name(command)
    if name is None or not _GIT_COMMAND.match(name.rsplit("/", 1)[-1]):
        return False
    skip_next = False
    for child in command.children:
        if child.type not in ARGUMENT_TYPES:
            continue
        arg = node_text(child)
        if skip_next:
            skip_next = False
            continue
        if arg.startswith("-"):
            skip_next = arg in _GIT_VALUE_FLAGS
            continue
        return arg in _GIT_MUTATION_VERBS  # the first positional IS the subcommand
    return False


def _literal_script(node) -> str | None:
    """The exact script that a quoted `-c` argument runs, or None.

    A double-quoted body is literal only when it holds no backslash escape."""
    raw = node_text(node)
    if node.type == "raw_string":
        return raw[1:-1]
    if node.type == "string" and "\\" not in raw:
        return raw[1:-1]
    return None


def _shell_scripts(root) -> list[tuple[int, str]]:
    """(0-based row of the body, script) for every `sh -c '<script>'` under ROOT.

    A call inside a substitution is skipped, because the capture allowance applies."""
    scripts: list[tuple[int, str]] = []
    for command in iter_nodes(root, "command"):
        name = command_name(command)
        if name is None or name.rsplit("/", 1)[-1] not in _SHELLS:
            continue
        if _inside_substitution(command):
            continue
        arguments = [c for c in command.children if c.type in ARGUMENT_TYPES]
        flag = next(
            (i for i, arg in enumerate(arguments) if _DASH_C.match(node_text(arg))),
            None,
        )
        if flag is None:
            continue
        # The script is the argument IMMEDIATELY after `-c`; a later one is
        # `$0`/`$1…` for the body, not the body itself.
        body = arguments[flag + 1] if flag + 1 < len(arguments) else None
        script = None if body is None else _literal_script(body)
        if script is not None:
            scripts.append((body.start_point[0], script))
    return scripts


def _suppression_spans(
    root, row_offset: int = 0, producer_only: bool = False
) -> list[tuple[int, int]]:
    """(first line, last line) of every unjustified suppression under ROOT.

    Both are 1-based and shifted by ROW_OFFSET, so a `sh -c` finding lands on the
    line of the enclosing file. PRODUCER_ONLY skips every uncaptured suppression."""
    spans: list[tuple[int, int]] = []
    for node in iter_nodes(root, "list"):
        # A `list` carries exactly one operator between two operands (a chain nests),
        # so this is the `||` whose right operand may be the suppressor.
        if not any(child.type == "||" for child in node.children):
            continue
        operands = _operands(node)
        if len(operands) != 2 or not _is_noop(operands[1]):
            continue
        left = operands[0]
        captured = _inside_substitution(node) or _is_capture_assignment(left)
        if captured:
            if not _is_captured_producer(left):
                continue  # value capture — empty-on-failure, handled by the caller
        else:
            if producer_only:
                continue  # the uncaptured rule is out of scope for this caller
            command, redirects = _suppressed_command(left)
            if any(_discards_output(r) for r in redirects) and not _mutates_git(
                command
            ):
                continue  # output already discarded — nothing left to surface
        spans.append(
            (node.start_point[0] + 1 + row_offset, node.end_point[0] + 1 + row_offset)
        )
    for row, script in _shell_scripts(root):
        spans += _suppression_spans(parse(script), row_offset + row, producer_only)
    return spans


def violations(text: str, producer_only: bool = False) -> list[int]:
    """1-based line numbers that suppress an exit status without an allowance.

    A suppression that spans lines is reported at its first line. The opt-out can
    sit on any of its lines, or on the line above it."""
    raw = source_lines(text)
    said = shell_comments(text)
    # One finding per line, with the widest span that starts there. The opt-out
    # lookup then sees every line of `a || true; b || true`.
    widest: dict[int, int] = {}
    for start, end in _suppression_spans(parse(text), producer_only=producer_only):
        widest[start] = max(widest.get(start, end), end)
    hits = []
    for start, end in sorted(widest.items()):
        if annotated_near(raw, start, OPT_OUT, span_end=end, comments=said):
            continue
        hits.append(start)
    return hits


def main(argv: list[str]) -> int:
    """Run the detector over ARGV, and refuse by name a file it cannot read."""
    producer_only = "--producer-only" in argv
    paths = [a for a in argv if a != "--producer-only"]
    return run_line_checks(paths, lambda text: violations(text, producer_only), MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
