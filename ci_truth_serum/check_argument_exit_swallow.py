#!/usr/bin/env python3
"""Ban a command substitution passed as an ARGUMENT to a local function under
``set -e``, or to an ``eval`` that a ``||`` handler follows.

SC2155 flags ``local x="$(cmd)"``. This is the same defect without a shellcheck rule::

    my_helper "$(risky_listing)"     # risky_listing exits 3 → my_helper still runs

``set -e`` acts on the status of the outer command, which succeeds on empty
input. Assign first: ``listing="$(risky_listing)"; my_helper "$listing"``.

The check judges a call to a function that the file defines or sources, in a
file with errexit on. ``echo "$(date)"`` stays out, because its author did not
mean a failure to stop the script. An ``eval`` with a ``||`` is in scope in every
file, because ``eval ""`` exits 0.

Opt out on the flagged line, or the line above it, with
``# allow-argument-exit: <reason>``. The reason is required.
"""

import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_annotations import annotated_near  # pylint: disable=wrong-import-position
from _cts_bash_ast import (  # pylint: disable=wrong-import-position
    PathologicalInputError,
    command_name,
    command_words,
    iter_nodes,
    node_text,
    parse,
    status_carrier,
    unquote,
)
from _cts_comments import (
    shell_comments,  # noqa: E402,I001  # pylint: disable=wrong-import-position
)
from _cts_files import read_text_or_none  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli  # pylint: disable=wrong-import-position
from _cts_sources import (  # pylint: disable=wrong-import-position
    source_lines,
    tracked_shell_files,
)

OPT_OUT = "allow-argument-exit"

MESSAGE = (
    "this substitution runs as an argument, so the shell discards its exit "
    "status: neither `set -e` nor a `||` on the call sees the failure, and the "
    'callee runs on empty output (`eval ""` exits 0). Assign it on its own '
    'line first (`out="$(cmd)" || …`, which does propagate) and pass `"$out"`, '
    "or annotate "
    f"`# {OPT_OUT}: <reason>`"
)

# The node types between a `command` and a substitution in one of its arguments.
# `command_name` is absent, so a computed program (`"$(get_tool)" --flag`) stays out.
_VALUE_WRAPPERS = frozenset({"string", "concatenation", "expansion"})

# The builtin that runs its argument as a program.
_EVAL = "eval"

# The commands that read another file into the current shell.
_SOURCE_COMMANDS = frozenset({"source", "."})

# A short-flag cluster that turns errexit on: `-e`, `-eu`, `-euo`.
_ERREXIT_CLUSTER = re.compile(r"^-[a-zA-Z]*e")


def _enables_errexit(words: list[str]) -> bool:
    """True when WORDS, a `set` command's or a shebang's arguments, turn errexit on."""
    for index, word in enumerate(words):
        if _ERREXIT_CLUSTER.match(word):
            return True
        if word == "-o" and index + 1 < len(words) and words[index + 1] == "errexit":
            return True
    return False


def sets_errexit(text: str, root: Node | None = None) -> bool:
    """True when a `set` command or a shebang flag in TEXT turns on ``set -e``."""
    first_line = text.split("\n", 1)[0]
    if first_line.startswith("#!") and _enables_errexit(first_line.split()[1:]):
        return True
    root = parse(text) if root is None else root
    for command in iter_nodes(root, "command"):
        words = command_words(command)
        if (
            words
            and words[0].rsplit("/", 1)[-1] == "set"
            and _enables_errexit(words[1:])
        ):
            return True
    return False


def defined_functions(text: str, root: Node | None = None) -> set[str]:
    """Every function name that TEXT defines, in either definition form."""
    root = parse(text) if root is None else root
    names = set()
    for node in iter_nodes(root, "function_definition"):
        name = next((child for child in node.children if child.type == "word"), None)
        if name is not None:
            names.add(node_text(name))
    return names


def source_targets(text: str, root: Node | None = None) -> list[str]:
    """The path argument of every `source`/`.` command in TEXT, as written."""
    root = parse(text) if root is None else root
    targets = []
    for command in iter_nodes(root, "command"):
        words = command_words(command)
        if len(words) >= 2 and words[0] in _SOURCE_COMMANDS:
            targets.append(unquote(words[1]))
    return targets


def resolve_source(target: str, origin: str, tracked: list[str]) -> str | None:
    """The tracked shell file TARGET names when sourced from ORIGIN, or None.

    A literal TARGET resolves against ORIGIN's directory, then the working
    directory. A computed TARGET resolves by its trailing literal name: as a
    sibling of ORIGIN, then as a unique basename in TRACKED. An ambiguous name is
    None, because a wrong guess adds functions that the script never sourced.
    """
    if "$" not in target and "`" not in target:
        for candidate in (Path(origin).parent / target, Path(target)):
            resolved = str(candidate)
            if resolved in tracked or candidate.is_file():
                return resolved
        return None
    name = target.rsplit("/", 1)[-1]
    if "$" in name or "`" in name or not name:
        return None
    sibling = Path(origin).parent / name
    if sibling.is_file():
        return str(sibling)
    matches = [path for path in tracked if path.rsplit("/", 1)[-1] == name]
    return matches[0] if len(matches) == 1 else None


def _parse_sourced(text: str, resolved: str) -> Node:
    """TEXT parsed as bash, with a refusal re-raised under the SOURCED file's name.

    The refusal propagates, because a smaller callee set loses findings in silence.
    """
    try:
        return parse(text)
    except PathologicalInputError as err:
        raise PathologicalInputError(f"sourced file {resolved}: {err}") from err


class _Library(NamedTuple):
    """What one sourced file contributes: the functions it defines, and the
    tracked files it sources in turn, already resolved against its own path."""

    functions: frozenset[str]
    sources: tuple[str, ...]


def _library(resolved: str, tracked: list[str]) -> _Library | None:
    """RESOLVED's contribution, or None when it cannot be read."""
    text = read_text_or_none(resolved)
    if text is None:
        return None
    root = _parse_sourced(text, resolved)
    sources = (resolve_source(t, resolved, tracked) for t in source_targets(text, root))
    return _Library(
        frozenset(defined_functions(text, root)),
        tuple(source for source in sources if source is not None),
    )


def sourced_functions(
    text: str,
    path: str,
    tracked: list[str],
    root: Node | None = None,
    libraries: dict[str, _Library | None] | None = None,
) -> set[str]:
    """Every function name reachable from PATH through `source`, transitively.

    Each file is visited once, so a source cycle terminates. LIBRARIES caches each
    sourced file's contribution across calls.
    """
    libraries = {} if libraries is None else libraries
    root = parse(text) if root is None else root
    names: set[str] = set()
    seen = {path}
    pending: list[_Library] = []

    def reach(sources: Iterable[str | None]) -> None:
        # Parse in source order, so a refused file is named where a reader finds it.
        for resolved in sources:
            if resolved is None or resolved in seen:
                continue
            seen.add(resolved)
            if resolved not in libraries:
                libraries[resolved] = _library(resolved, tracked)
            if libraries[resolved] is not None:
                pending.append(libraries[resolved])

    reach(resolve_source(t, path, tracked) for t in source_targets(text, root))
    while pending:
        library = pending.pop()
        names |= library.functions
        reach(library.sources)
    return names


def _callee(substitution: Node) -> Node | None:
    """The `command` NODE is an argument of, or None when it is not an argument.

    The walk climbs only value wrappers. It stops at a `variable_assignment`
    (`local x="$(cmd)"`) and at a `command_name` (`"$(get_tool)" --flag`).
    """
    node, parent = substitution, substitution.parent
    while parent is not None and parent.type in _VALUE_WRAPPERS:
        node, parent = parent, parent.parent
    if parent is None or parent.type != "command" or node.type == "command_name":
        return None
    return parent


def _literal_name(command: Node) -> str | None:
    """COMMAND's program name when it is one literal word, else None."""
    name_node = next(
        (child for child in command.children if child.type == "command_name"), None
    )
    if name_node is None or len(name_node.children) != 1:
        return None
    if name_node.children[0].type != "word":
        return None
    return command_name(command)


def _or_handled(command: Node) -> bool:
    """True when a `||` follows the statement that carries COMMAND's status, as in
    `eval "$(x)" >/dev/null || return`: a redirect or a `{ …; }` passes it through."""
    carrier = status_carrier(command)
    after = carrier.next_sibling
    return carrier.parent.type == "list" and after is not None and after.type == "||"


def violations(
    text: str,
    functions: frozenset[str] | set[str] = frozenset(),
    root: Node | None = None,
) -> list[int]:
    """1-based lines in TEXT where a substitution is an argument that loses its status.

    FUNCTIONS names the functions reachable through `source`. TEXT's own functions
    are always added.
    """
    root = parse(text) if root is None else root
    known = set()
    if sets_errexit(text, root):
        known = set(functions) | defined_functions(text, root)
    found = set()
    for substitution in iter_nodes(root, "command_substitution"):
        callee = _callee(substitution)
        if callee is None:
            continue
        name = _literal_name(callee)
        if name in known or (name == _EVAL and _or_handled(callee)):
            found.add(substitution.start_point[0] + 1)
    if not found:
        return []
    lines = source_lines(text)
    said = shell_comments(text)
    return sorted(
        lineno
        for lineno in found
        if not annotated_near(lines, lineno, OPT_OUT, comments=said)
    )


def main(argv: list[str]) -> int:
    """Run the detector over ARGV. A file that the grammar refuses fails loudly."""
    tracked = tracked_shell_files()
    libraries: dict[str, _Library | None] = {}
    status = 0
    for path in argv:
        text = read_text_or_none(path)
        if text is None:
            continue
        try:
            root = parse(text)
            reachable = sourced_functions(text, path, tracked, root, libraries)
            found = violations(text, reachable, root)
        except PathologicalInputError as err:
            print(f"{path}: {err}", file=sys.stderr)
            status = 1
            continue
        for lineno in found:
            print(f"{path}:{lineno}: {MESSAGE}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
