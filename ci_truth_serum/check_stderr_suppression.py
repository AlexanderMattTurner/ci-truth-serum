#!/usr/bin/env python3
"""Ban stderr suppression (``2>/dev/null``, ``&>/dev/null``, or the canonical
``>/dev/null 2>&1``) on container launch/build commands.

When such a command fails, the log shows only the exit code. The check fires on:

- ``devcontainer up`` and ``devcontainer build``;
- ``docker compose … up`` and ``build``, and ``docker-compose``;
- ``docker build`` and ``docker buildx … build``;
- a launcher held in an array (``DC=(docker compose …)``, then ``"${DC[@]}" up``).

The bash grammar replays the redirects in order, so ``2>&1 >/dev/null`` keeps
stderr. The verb is a positional word, so ``run --build`` is not a build. Opt
out with ``# allow-stderr-suppress: <reason>`` on any line of the command.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    ARGUMENT_TYPES,
    command_words,
    iter_nodes,
    node_text,
    parse,
    apply_redirect,
    own_redirects,
    redirect_parts,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-stderr-suppress"

MESSAGE = (
    "stderr suppressed on a launch/build command — capture and surface it, or "
    f"annotate `# {OPT_OUT}: <reason>`"
)

_DEVNULL = "/dev/null"

# The launch/build subcommands. A verb here counts only in POSITIONAL position,
# which is what separates the `build` subcommand from the `--build` flag.
_VERBS = frozenset({"up", "build"})

# Prefixes that run the following word as the command.
_WRAPPERS = frozenset({"sudo", "doas", "command", "env", "exec", "nice", "time"})

# The launchers' flags whose VALUE is the next token (`-f build.yml`).
_VALUE_FLAGS = frozenset(
    {
        "-f",
        "--file",
        "-p",
        "--project-name",
        "--project-directory",
        "--profile",
        "--env-file",
        "--progress",
        "--ansi",
        "--parallel",
        "-c",
        "--context",
        "-H",
        "--host",
        "--config",
        "-l",
        "--log-level",
    }
)


def _suppresses_stderr(redirects: list) -> bool:
    """True when REDIRECTS, replayed left to right, leave descriptor 2 pointing
    at /dev/null."""
    streams = {"1": "", "2": ""}
    for redirect in sorted(redirects, key=lambda node: node.start_byte):
        apply_redirect(streams, redirect_parts(redirect))
    return streams["2"] == _DEVNULL


def _redirects(command) -> list:
    """Every redirect that applies to COMMAND, from each ancestor
    ``redirected_statement`` too (``{ docker build .; } >/dev/null 2>&1``)."""
    found: list = []
    node = command
    while node is not None:
        if node is command or node.type == "redirected_statement":
            found += own_redirects(node)
        node = node.parent
    return found


def _positionals(words: list[str]) -> list[str]:
    """WORDS without wrappers, assignments, flags and flag values."""
    while words and (words[0] in _WRAPPERS or "=" in words[0]):
        words = words[1:]
    out: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
            continue
        if word.startswith("-"):
            skip = word in _VALUE_FLAGS
            continue
        out.append(word)
    return out


def _is_launch(positionals: list[str]) -> bool:
    """True when POSITIONALS name a container launch or image build."""
    if not positionals:
        return False
    head, rest = positionals[0].rsplit("/", 1)[-1], positionals[1:]
    if head in ("devcontainer", "docker-compose"):
        return bool(rest) and rest[0] in _VERBS
    if head != "docker" or not rest:
        return False
    if rest[0] in ("compose", "buildx"):
        return len(rest) > 1 and rest[1] in _VERBS
    return rest[0] == "build"


def _array_values(root) -> dict[str, list[str]]:
    """Every array variable in ROOT mapped to its elements."""
    arrays: dict[str, list[str]] = {}
    for assignment in iter_nodes(root, "variable_assignment"):
        name = next(
            (node_text(c) for c in assignment.children if c.type == "variable_name"),
            None,
        )
        array = next((c for c in assignment.children if c.type == "array"), None)
        if name is not None and array is not None:
            arrays[name] = [
                node_text(c) for c in array.children if c.type in ARGUMENT_TYPES
            ]
    return arrays


def _command_words(command, arrays: dict[str, list[str]]) -> list[str]:
    """COMMAND's words, with an array's elements expanded in place of the
    ``"${DC[@]}"`` that names it."""
    words = command_words(command)
    if not words:
        return words
    expanded = next(
        (elements for name, elements in arrays.items() if f"${{{name}[" in words[0]),
        None,
    )
    return words if expanded is None else expanded + words[1:]


def violations(text: str) -> list[int]:
    """1-based line numbers in TEXT that suppress stderr on a launch/build."""
    lines = source_lines(text)
    said = shell_comments(text)
    root = parse(text)
    arrays = _array_values(root)  # collected file-wide (two-pass)
    hits = set()
    for command in iter_nodes(root, "command"):
        if not _is_launch(_positionals(_command_words(command, arrays))):
            continue
        redirects = _redirects(command)
        if not _suppresses_stderr(redirects):
            continue
        lineno = command.start_point[0] + 1
        # The opt-out window includes the lines of the redirects.
        last = max(node.end_point[0] + 1 for node in (command, *redirects))
        if not annotated_near(lines, lineno, OPT_OUT, span_end=last, comments=said):
            hits.add(lineno)
    return sorted(hits)


def main(argv: list[str]) -> int:
    """Run the detector over ARGV, refusing by name a file it cannot read."""
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
