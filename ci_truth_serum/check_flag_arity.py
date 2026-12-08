#!/usr/bin/env python3
"""Fail a shell script whose CLI flag parser consumes a value without first
proving the value exists.

A ``case "$1" in`` arm for a value flag reads ``$2`` or runs ``shift 2``. The loop
guard ``while [[ $# -gt 0 ]]`` proves only that ``$1`` exists. When ``--branch`` is
the last argument, ``set -u`` stops the parser with ``$2: unbound variable``. Each
value arm must guard the value before the read, and the guard must bail::

    [[ $# -ge 2 ]] || die "--branch needs a value"   # or -gt 1 / (( $# >= 2 ))
    BRANCH="${2:?--branch needs a value}"            # self-guarding read
    need_val "$@"                                     # an allowlisted helper

The check flags a test with no bail, a guard after the read, and an ``if`` body
that only warns. A guard can span lines. Only an arm whose label is a ``-x``,
``--xxx`` or ``--xxx=*`` option is in scope. The check parses the script with
tree-sitter-bash. A read can opt out with ``# flag-arity-ok: <reason>`` on its line
or the line above. Pre-commit passes the changed shell files. ``--all`` reads the
whole tracked shell surface.
"""

import re
import sys
from pathlib import Path

from tree_sitter import Node

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    node_text,
    parse,
)
from _cts_sources import tracked_shell_files  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import run_file_cli, run_message_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

# Helpers that assert `[[ $# -ge 2 ]]` themselves, so a call to one is a guard.
ALLOWLISTED_HELPERS = ("need_val", "need_arg")

_OPTOUT_RE = re.compile(r"#\s*flag-arity-ok:(?P<reason>.*)$")

# A case-arm label that is one `-x`, `--xxx` or `--xxx=*` option.
_FLAG_ALT_RE = re.compile(r"^-{1,2}[A-Za-z0-9][A-Za-z0-9_-]*(?:=\*)?$")

# Shell control transfers that always leave the arm, the loop or the script.
_BUILTIN_EXITS = frozenset({"exit", "return", "continue", "break"})

# Usual names of abort helpers. A name counts only when the file does not define
# the function. A defined function counts only when its body aborts.
_CONVENTIONAL_EXITS = frozenset(
    {"die", "usage", "fatal", "abort", "bail", "fail", "error", "err"}
)

# `$#`-vs-number comparison operators, `[[ ]]` (`-ge`) and `(( ))` (`>=`) spellings.
_ARITY_OPS = frozenset({"-ge", "-gt", "-eq", "-lt", "-le", ">=", ">", "==", "<", "<="})
_FLIP = {
    "-lt": "-gt",
    "-gt": "-lt",
    "-le": "-ge",
    "-ge": "-le",
    "<": ">",
    ">": "<",
    "<=": ">=",
    ">=": "<=",
}

_MSG_UNGUARDED = (
    "value flag consumes $2/shift without an arity guard — "
    "add '[[ $# -ge 2 ]] || die ...' or '${2:?...}'"
)
_MSG_EMPTY_OPTOUT = (
    "flag-arity-ok opt-out needs a non-empty reason (# flag-arity-ok: <why>)"
)


def _walk(node: Node, prune: tuple[str, ...] = ()):
    """Pre-order traversal, skipping any subtree whose root type is in PRUNE."""
    yield node
    for child in node.children:
        if child.type in prune:
            continue
        yield from _walk(child, prune)


def _first_child(node: Node, type_: str) -> Node | None:
    for child in node.children:
        if child.type == type_:
            return child
    return None


def _bound(op: str, n: int) -> tuple[str, int] | None:
    """("pos", b) when a true test proves $# >= b, or ("neg", b) when a true test
    means that fewer than b args remain. None when it is not an arity test."""
    if op in ("-ge", ">=", "-eq", "=="):
        return ("pos", n)
    if op in ("-gt", ">"):
        return ("pos", n + 1)
    if op in ("-lt", "<"):
        return ("neg", n)
    if op in ("-le", "<="):
        return ("neg", n + 1)
    return None


def _has_hash(nodes: list[Node]) -> bool:
    return any(
        x.type == "special_variable_name" and node_text(x) == "#"
        for n in nodes
        for x in _walk(n)
    )


def _first_number(nodes: list[Node]) -> int | None:
    for n in nodes:
        for x in _walk(n):
            if x.type == "number" and node_text(x).isdigit():
                return int(node_text(x))
    return None


def _binexpr_bound(binexpr: Node) -> tuple[str, int] | None:
    """Polarity and bound of a `$# <op> <number>` comparison in either order, or None."""
    kids = binexpr.children
    op_idx = next((i for i, c in enumerate(kids) if node_text(c) in _ARITY_OPS), None)
    if op_idx is None:
        return None
    op = node_text(kids[op_idx])
    left, right = kids[:op_idx], kids[op_idx + 1 :]
    if _has_hash(left):
        n = _first_number(right)
    elif _has_hash(right):
        n, op = _first_number(left), _FLIP.get(op, op)
    else:
        return None
    return _bound(op, n) if n is not None else None


def _arity_bound(node: Node) -> tuple[str, int] | None:
    """Polarity/bound of the first `$#`-vs-number comparison under NODE, or None."""
    for n in _walk(node):
        if n.type == "binary_expression":
            found = _binexpr_bound(n)
            if found is not None:
                return found
    return None


def _function_bodies(root: Node) -> dict[str, Node]:
    """Map each function DEFINED in the file to its body node."""
    out: dict[str, Node] = {}
    for node in _walk(root):
        if node.type != "function_definition" or not node.children:
            continue
        name = _first_child(node, "word")
        if name is not None:
            out[node_text(name)] = node.children[-1]
    return out


def exit_names(root: Node) -> frozenset[str]:
    """The command names that abort when run, resolved against the file itself.

    A defined function counts when its body aborts, to a fixed point. An undefined
    helper with a usual name, such as `die`, counts."""
    bodies = _function_bodies(root)
    known = set(_BUILTIN_EXITS) | (_CONVENTIONAL_EXITS - bodies.keys())
    changed = True
    while changed:
        changed = False
        for name, body in bodies.items():
            if name in known:
                continue
            if any(
                c.type == "command_name" and node_text(c) in known for c in _walk(body)
            ):
                known.add(name)
                changed = True
    return frozenset(known)


def _has_exit(node: Node, exits: frozenset[str]) -> bool:
    """True if NODE runs a command in EXITS, the `exit_names` of the file."""
    return any(c.type == "command_name" and node_text(c) in exits for c in _walk(node))


def _list_guards(node: Node, exits: frozenset[str]) -> int | None:
    """The bound that `[[ $# -ge N ]] || die` or `[[ $# -lt N ]] && die` proves, or None."""
    found = _arity_bound(node)
    if found is None or not _has_exit(node, exits):
        return None
    pol, bound = found
    ops = {c.type for c in node.children}
    if (pol == "pos" and "||" in ops) or (pol == "neg" and "&&" in ops):
        return bound
    return None


def _then_body_has_exit(if_node: Node, exits: frozenset[str]) -> bool:
    in_then = False
    for c in if_node.children:
        if c.type == "then":
            in_then = True
            continue
        if c.type in ("else_clause", "elif_clause", "fi"):
            break
        if in_then and _has_exit(c, exits):
            return True
    return False


def _else_has_exit(if_node: Node, exits: frozenset[str]) -> bool:
    return any(
        c.type in ("else_clause", "elif_clause") and _has_exit(c, exits)
        for c in if_node.children
    )


def _if_guards(node: Node, exits: frozenset[str]) -> int | None:
    """The bound that `if [[ $# -lt N ]]; then die; fi` proves, or None.

    A positive test with the bail in the `else` also counts."""
    cond = next(
        (
            c
            for c in node.children
            if c.type in ("test_command", "command", "compound_statement", "list")
        ),
        None,
    )
    found = _arity_bound(cond) if cond is not None else None
    if found is None:
        return None
    pol, bound = found
    if pol == "neg" and _then_body_has_exit(node, exits):
        return bound
    if pol == "pos" and _else_has_exit(node, exits):
        return bound
    return None


def _self_guard_bound(node: Node) -> int:
    """The highest positional that a `${N:?…}` read under NODE proves, or 0.

    A `${N:-…}` read is safe itself, but it proves nothing about a later `$N`."""
    best = 0
    for n in _walk(node):
        if n.type != "expansion":
            continue
        var = _first_child(n, "variable_name")
        if var is None or not node_text(var).isdigit():
            continue
        if any(c.type == ":?" for c in n.children):
            best = max(best, int(node_text(var)))
    return best


def _is_helper(node: Node) -> bool:
    if node.type != "command":
        return False
    name = _first_child(node, "command_name")
    return name is not None and node_text(name) in ALLOWLISTED_HELPERS


def _statement_guard_bound(stmt: Node, exits: frozenset[str]) -> int | None:
    """The arg count that a bailing list or `if` in STMT proves, or None.

    The caller credits `${N:?}` reads and allowlisted helpers."""
    if stmt.type == "list":
        return _list_guards(stmt, exits)
    if stmt.type == "if_statement":
        return _if_guards(stmt, exits)
    return None


def _positional_reads(stmt: Node) -> list[tuple[Node, int]]:
    """(node, required $#) for each `$N`, `${N}` or `shift N` in STMT, in source order.

    The walk skips a nested `case`, so this arm never owns its reads."""
    reads: list[tuple[Node, int]] = []
    for n in _walk(stmt, prune=("case_statement",)):
        if n.type == "simple_expansion":
            var = _first_child(n, "variable_name")
            if var is not None and node_text(var).isdigit():
                reads.append((n, int(node_text(var))))
        elif n.type == "expansion":
            # A plain `${N}` is exactly `${`, the name, and `}` — anything else
            # (an operator, a substring, an array index) is not a bare read.
            if [c.type for c in n.children] == ["${", "variable_name", "}"]:
                var = _first_child(n, "variable_name")
                if node_text(var).isdigit():
                    reads.append((n, int(node_text(var))))
        elif n.type == "command":
            name = _first_child(n, "command_name")
            if name is not None and node_text(name) == "shift":
                num = _first_child(n, "number")
                amount = (
                    int(node_text(num))
                    if num is not None and node_text(num).isdigit()
                    else 1
                )
                reads.append((n, amount))
    reads.sort(key=lambda pair: pair[0].start_byte)
    return reads


def _shift_amount(stmt: Node) -> int:
    """Total positions that the statement shifts away: 1 for `shift`, N for `shift N`."""
    total = 0
    for n in _walk(stmt, prune=("case_statement",)):
        if n.type == "command":
            name = _first_child(n, "command_name")
            if name is not None and node_text(name) == "shift":
                num = _first_child(n, "number")
                total += (
                    int(node_text(num))
                    if num is not None and node_text(num).isdigit()
                    else 1
                )
    return total


def _label_is_flag(case_item: Node) -> bool:
    """True if every label before the `)` is a flag option, so `*)` is skipped."""
    alts: list[str] = []
    for child in case_item.children:
        if child.type == ")":
            break
        if child.type == "|":
            continue
        alts.append(node_text(child).strip())
    return bool(alts) and all(_FLAG_ALT_RE.match(a) for a in alts)


def _body_statements(case_item: Node):
    """The body statements of the arm in source order, without comments."""
    seen_paren = False
    skip = {")", ";;", ";&", ";;&", "comment"}
    for child in case_item.children:
        if not seen_paren:
            seen_paren = child.type == ")"
            continue
        if child.type in skip:
            continue
        yield child


def _optout(said: dict[int, str], lineno: int) -> "re.Match[str] | None":
    """A `# flag-arity-ok:` marker in a real comment on the read line or above it."""
    return _OPTOUT_RE.search(said.get(lineno, "")) or _OPTOUT_RE.search(
        said.get(lineno - 1, "")
    )


def _scan_arm(
    case_item: Node,
    said: dict[int, str],
    exits: frozenset[str],
    found: list[tuple[int, str]],
) -> None:
    """Record the first read in a flag arm that needs more than the guards prove.

    The bound starts at 1 and each guard raises it. So `[[ $# -ge 2 ]] || die`
    does not clear a later `$3`. A `shift N` lowers the bound by N."""
    if not _label_is_flag(case_item):
        return
    proven = 1
    for stmt in _body_statements(case_item):
        if stmt.type == "case_statement":
            continue  # a nested case is scanned as its own arms
        proven = max(proven, _self_guard_bound(stmt))
        if _is_helper(stmt):
            proven = max(proven, 2)
            continue
        guard = _statement_guard_bound(stmt, exits)
        if guard is not None:
            proven = max(proven, guard)
            continue
        for read, required in _positional_reads(stmt):
            if required <= proven:
                continue
            lineno = read.start_point[0] + 1
            marker = _optout(said, lineno)
            if marker is not None:
                if not marker.group("reason").strip():
                    found.append((lineno, _MSG_EMPTY_OPTOUT))
                return  # a marker resolves the arm either way
            found.append((lineno, _MSG_UNGUARDED))
            return
        proven = max(1, proven - _shift_amount(stmt))


def violations(text: str) -> list[tuple[int, str]]:
    """(1-based line, message) for each flag arm in TEXT that reads past its guards."""
    root = parse(text)
    said = shell_comments(text)
    exits = exit_names(root)
    found: list[tuple[int, str]] = []
    for node in _walk(root):
        if node.type == "case_item":
            _scan_arm(node, said, exits, found)
    found.sort()
    return found


def main(argv: list[str]) -> int:
    files = (
        tracked_shell_files()
        if "--all" in argv
        else [a for a in argv if not a.startswith("--")]
    )
    return run_message_checks(files, lambda text, _path: violations(text))


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
