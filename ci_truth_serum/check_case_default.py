#!/usr/bin/env python3
"""Require a bare `*)` default arm on every shell `case … esac` block.

A `case` with no `*)` arm ignores any value it does not list, so what the arms
set stays unset.

Only a bare `*)` arm counts, or a bare `*` alternative such as `x|*)`. A glob such
as `*.txt)` matches a subset. The default arm may reject the value, as in
`*) die "unknown: $1" ;;`.

Opt out with `# case-default-ok: <reason>` on the `case` line or the line above.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import iter_nodes, parse  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_annotations import annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_line_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "case-default-ok"

# Tokens in a case_item before the `)` that are not pattern alternatives.
_LABEL_NOISE = frozenset({"(", "|"})


def _item_has_bare_star(case_item) -> bool:
    """True when one of the arm's `|`-separated label alternatives is a bare `*`."""
    for child in case_item.children:
        if child.type == ")":
            return False
        if child.type in _LABEL_NOISE:
            continue
        if child.text.decode("utf-8", "replace").strip() == "*":
            return True
    return False


def _has_default_arm(case_node) -> bool:
    """True when the case statement carries an arm whose label includes a bare `*`."""
    return any(
        _item_has_bare_star(child)
        for child in case_node.children
        if child.type == "case_item"
    )


def violations(text: str) -> list[int]:
    """1-based line numbers of unexempted `case` statements with no bare `*)` arm."""
    physical = source_lines(text)
    said = shell_comments(text)
    hits: list[int] = []
    for case_node in iter_nodes(parse(text), "case_statement"):
        if _has_default_arm(case_node):
            continue
        lineno = case_node.start_point[0] + 1
        if annotated_near(physical, lineno, OPT_OUT, comments=said):
            continue
        hits.append(lineno)
    return sorted(hits)


def main(argv: list[str]) -> int:
    return run_line_checks(
        argv,
        violations,
        "`case` block has no bare `*)` default arm — an unexpected value matches "
        "nothing, the block silently no-ops, and whatever the arms set stays "
        "unset (an unknown bump type left NEW_VERSION empty this way). Add a "
        f"`*)` arm (even just a `die`), or annotate `# {OPT_OUT}: <reason>` "
        "on the case line.",
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
