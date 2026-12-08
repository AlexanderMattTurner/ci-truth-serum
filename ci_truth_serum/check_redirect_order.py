#!/usr/bin/env python3
"""Refuse an input redirect written before the stderr redirect that should silence it.

Bash applies redirects from left to right. In `cmd <"$path" 2>/dev/null`, a
failed open of `$path` prints on the old stderr, because `2>/dev/null` is not in
effect yet. The check replays each redirect list, so it flags
`cmd <f >/dev/null 2>&1` and passes `cmd <f 2>&1 >/dev/null`.

An input redirect is a `<` or `<&` redirect, or a redirect of descriptor 0.
`<&-`, `</dev/null`, `<&2`, a heredoc and a process substitution print nothing.
Opt out with `# allow-redirect-order: <reason>` on the line or the line above.
"""

import sys
from collections.abc import Iterator
from pathlib import Path

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    RedirectParts,
    apply_redirect,
    iter_nodes,
    own_redirects,
    parse,
    redirect_parts,
)
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "allow-redirect-order"

MESSAGE = (
    "an input redirect comes before the stderr redirect, so a failed open prints "
    "its error before `2>/dev/null` takes effect (bash applies redirects left to right). "
    "Write the stderr redirect first (`cmd 2>/dev/null <f`), or group the command "
    f"(`{{ cmd <f; }} 2>/dev/null`), or annotate `# {OPT_OUT}: <reason>`."
)

_NULL = "/dev/null"
# Where `apply_redirect` leaves a silenced stderr: the null device, or closed.
SILENT = frozenset({_NULL, "-"})


def is_input(node: Node, redirect: RedirectParts) -> bool:
    """Whether the redirect NODE, read as REDIRECT, opens a path whose failure prints."""
    destination = node.child_by_field_name("destination")
    if destination is not None and destination.type == "process_substitution":
        return False
    if redirect.destination in ("", _NULL):
        return False
    if redirect.operator in ("<&", ">&") and redirect.destination == "2":
        return False
    return redirect.operator in ("<", "<&") or redirect.descriptor == "0"


def _redirect_lists(root: Node) -> Iterator[list[Node]]:
    """One list per command or compound command: the redirects bash applies together.

    A redirect after the arguments is a child of the enclosing `redirected_statement`.
    """
    for node in iter_nodes(root, "command", "redirected_statement"):
        if node.type == "command":
            scopes = [node]
            if node.parent is not None and node.parent.type == "redirected_statement":
                scopes.append(node.parent)
            yield [r for scope in scopes for r in own_redirects(scope)]
            continue
        body = node.child_by_field_name("body")
        if body is None or body.type != "command":
            yield own_redirects(node)


def _exposed_open(nodes: list[Node]) -> Node | None:
    """The first input redirect in NODES (in source order) that prints before
    the list silences stderr, or None."""
    streams = {"1": "", "2": ""}
    exposed = None
    for node in nodes:
        redirect = redirect_parts(node)
        if exposed is None and streams["2"] == "" and is_input(node, redirect):
            exposed = node
        apply_redirect(streams, redirect)
    return exposed if streams["2"] in SILENT else None


def violations(text: str) -> list[int]:
    """1-based lines of each input redirect that prints before its list silences stderr."""
    lines = source_lines(text)
    said = shell_comments(text)
    hits: set[int] = set()
    for nodes in _redirect_lists(parse(text)):
        exposed = _exposed_open(sorted(nodes, key=lambda n: n.start_byte))
        if exposed is not None:
            hits.add(exposed.start_point[0] + 1)
    return sorted(
        line for line in hits if not annotated_near(lines, line, OPT_OUT, comments=said)
    )


def main(argv: list[str]) -> int:
    """Run the detector over ARGV."""
    return run_line_checks(argv, violations, MESSAGE)


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
