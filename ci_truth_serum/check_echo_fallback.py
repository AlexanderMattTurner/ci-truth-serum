#!/usr/bin/env python3
"""Ban `|| echo "fallback"`, which turns a failure into a parseable string.

`$(cmd || echo fallback)` hands the caller a well-formed value, as if the
command succeeded. The check flags a `||` that `echo` or
`printf` follows:
- when a substitution captures the fallback and the script keeps it, tests it,
  runs it, or reads it as data;
- as a bare statement, `cmd || echo oops`, where the echo is the whole recovery.

It skips a fallback that writes to stderr, or whose statement then aborts. An
abort inside a substitution exits only the subshell, so it does not count.

Opt out with `# echo-fallback-ok: <reason>` on any line of the flagged command or
the line above.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    code_children,
    command_name,
    iter_nodes,
    node_text,
    parse,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "echo-fallback-ok"

MESSAGE = (
    "`|| echo`/`|| printf` converts a failure into a benign parseable string "
    '(a literal `"error"` fed a release-version decision this way). Let the '
    "failure propagate, redirect the message to stderr and abort, or "
    f"annotate `# {OPT_OUT}: <reason>`."
)

# The commands that emit their arguments as a VALUE.
_FALLBACK_COMMANDS = frozenset({"echo", "printf"})

# The nodes that capture a command's output as a value.
_CAPTURES = frozenset({"command_substitution", "process_substitution"})

# Nodes that carry a value up.
_TRANSPARENT = frozenset({"string", "raw_string", "concatenation"})

# Node types that join commands into ONE statement.
_JOINED_STATEMENT = frozenset(
    {"list", "pipeline", "redirected_statement", "negated_command"}
)

# The enclosing nodes that a trailing redirect reaches through, as in
# `{ cmd || echo x; } >&2`. A redirect outside `$(…)` cannot reach inside it.
_REDIRECT_SCOPES = _JOINED_STATEMENT | {"compound_statement", "subshell"}

_ABORTS = frozenset({"exit", "return"})


def _fallbacks(root):
    """(list node, fallback command) for every `cmd || echo/printf …` under ROOT."""
    for node in iter_nodes(root, "list"):
        children = code_children(node)
        for operator, right in zip(children, children[1:], strict=False):
            if (
                operator.type == "||"
                and right.type == "command"
                and command_name(right) in _FALLBACK_COMMANDS
            ):
                yield node, right


def _applied_redirects(fallback) -> list:
    """The `file_redirect` nodes that redirect FALLBACK's output.

    The grammar hangs a trailing redirect on the enclosing statement, so the walk
    climbs and keeps only redirects after the fallback ends."""
    redirects = [c for c in fallback.children if c.type == "file_redirect"]
    node = fallback
    while node.parent is not None and node.parent.type in _REDIRECT_SCOPES:
        node = node.parent
        redirects += [
            child
            for child in node.children
            if child.type == "file_redirect" and child.start_byte >= fallback.end_byte
        ]
    return redirects


def _writes_to_stderr(fallback) -> bool:
    """True when FALLBACK's output goes to stderr, by `>&2` or `/dev/stderr`."""
    for redirect in _applied_redirects(fallback):
        parts = [node_text(child).strip() for child in redirect.children]
        if ">&" in parts and parts[-1] == "2":
            return True
        if "/dev/stderr" in parts:
            return True
    return False


def _enclosing_capture(node):
    """The innermost `$(…)` or `<(…)` that holds NODE, or None."""
    while node is not None and node.type not in _CAPTURES:
        node = node.parent
    return node


def _value_becomes_an_argument(capture) -> bool:
    """True when CAPTURE's value ends up in another command's argv."""
    node = capture
    while node.parent is not None and node.parent.type in _TRANSPARENT:
        node = node.parent
    return node.parent is not None and node.parent.type == "command"


def _aborts_after(fallback) -> bool:
    """True when an `exit` or `return` follows FALLBACK in its statement or on its line."""
    line = fallback.start_point[0]
    node = fallback
    while node.parent is not None:
        parent = node.parent
        one_statement = parent.type in _JOINED_STATEMENT
        for sibling in parent.children:
            if sibling.start_byte < node.end_byte:
                continue
            if not one_statement and sibling.start_point[0] != line:
                continue
            for command in iter_nodes(sibling, "command"):
                if command_name(command) in _ABORTS and (
                    one_statement or command.start_point[0] == line
                ):
                    return True
        node = parent
    return False


def violations(text: str) -> list[int]:
    """1-based first lines of each `|| echo` or `|| printf` that turns a failure into a value."""
    raw = source_lines(text)
    said = shell_comments(text)
    # One finding per line, with the WIDEST span that starts there for the opt-out.
    widest: dict[int, int] = {}
    for node, fallback in _fallbacks(parse(text)):
        if _writes_to_stderr(fallback):
            continue
        capture = _enclosing_capture(node)
        if capture is None and _aborts_after(fallback):
            continue
        if capture is not None and _value_becomes_an_argument(capture):
            continue
        start, end = node.start_point[0] + 1, node.end_point[0] + 1
        widest[start] = max(widest.get(start, end), end)

    hits = []
    for start, end in sorted(widest.items()):
        if annotated_near(raw, start, OPT_OUT, span_end=end, comments=said):
            continue
        hits.append(start)
    return hits


def main(argv: list[str]) -> int:
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
