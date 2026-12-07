#!/usr/bin/env python3
"""Ban an `|| echo` or `|| printf` fallback that turns a failure into a value.

In `v=$(cmd || echo "error")`, a failure of `cmd` gives `v` a well-formed value,
and the caller continues as if `cmd` succeeded. Two real fallbacks of this kind
fed a decision about a release version.

The check reads the bash grammar (``_cts_bash_ast``). It flags a fallback in
two places:

  * Inside a capture (``$(…)``, backticks, ``<(…)``) that the script keeps,
    tests, runs or reads, while stdout stays on the capture. A ``>(…)`` passes
    its output to the capture around it. An ``exit`` there stops only the
    subshell.
  * As a statement outside each substitution, unless the statement or its line
    aborts, or stdout goes to stderr or appends to a file. An append records the
    failure, as in ``stamp "$h" || printf '%s\\n' "$h" >>"$failed"``.

A capture that becomes an argument of a command passes, because that program
decides what the text means. The idiom as text also passes: a quoted string, a
heredoc body with a quoted delimiter, or a comment. Opt out with
`# echo-fallback-ok: <reason>` on a line of the construct or the line above it.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    apply_redirect,
    code_children,
    command_name,
    iter_nodes,
    own_redirects,
    parse,
    redirect_parts,
)
from _cts_linecheck import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    annotated_near,
    run_file_cli,
    run_line_checks,
    source_lines,
)
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "echo-fallback-ok"

MESSAGE = (
    "`|| echo`/`|| printf` converts a failure into a benign parseable string "
    '(a literal `"error"` fed a release-version decision this way). Let the '
    "failure propagate, send the message to stderr or `>>` a record file, or "
    f"annotate `# {OPT_OUT}: <reason>`."
)

# The commands whose whole job is to emit their arguments, so a `||` right
# operand naming one produces a VALUE rather than performing a recovery.
_FALLBACK_COMMANDS = frozenset({"echo", "printf"})

# The substitution nodes, and the openers of those that capture output as a
# value: `$(…)`/backticks, and `<(…)`, whose value is a path fed to a reader.
_CAPTURES = frozenset({"command_substitution", "process_substitution"})
_CAPTURE_OPENERS = frozenset({"$(", "`", "<("})

# Nodes that carry a value up without deciding anything about it, so the
# destination question is answered by what encloses THEM.
_TRANSPARENT = frozenset({"string", "raw_string", "concatenation"})

# Node types that join commands into ONE statement, so an `exit`/`return`
# anywhere further along them aborts this same statement.
_JOINED_STATEMENT = frozenset(
    {"list", "pipeline", "redirected_statement", "negated_command"}
)

# The enclosing nodes a trailing redirect reaches back through to the fallback:
# the statement-joining ones, plus a block or subshell whose own redirect
# (`{ cmd || echo x; } >&2`) redirects everything inside it. A capture is
# deliberately absent — `$(…)` bounds what a redirect outside it can touch.
_GROUPS = frozenset({"compound_statement", "subshell"})
_REDIRECT_SCOPES = _JOINED_STATEMENT | _GROUPS

_ABORTS = frozenset({"exit", "return"})

# The fallback's stdout, its other names, and the mark of a `>>` target.
_STDOUT, _STDERR, _APPEND = "/dev/stdout", "/dev/stderr", ">>"
_STILL_CAPTURED = frozenset({_STDOUT, "/dev/fd/1"})


def _fallbacks(root):
    """(list node, fallback command) for every `cmd || echo/printf …` under ROOT.

    A chain (`a || b || echo x`) nests one `list` per operator, so the node
    yielded is the innermost one whose own right operand is the printer."""
    for node in iter_nodes(root, "list"):
        children = code_children(node)
        for operator, right in zip(children, children[1:], strict=False):
            if (
                operator.type == "||"
                and right.type == "command"
                and command_name(right) in _FALLBACK_COMMANDS
            ):
                yield node, right


def _stdout_target(fallback) -> str:
    """Where FALLBACK's stdout points after the redirects on it, replayed in the
    order of bash (a group's first) with a `>>` target marked `_APPEND`. A redirect
    on an enclosing `redirected_statement` binds to the LAST command of its list,
    so it reaches the fallback only while the fallback or a group around it is
    that command (`a || echo x && b >f` redirects `b`)."""
    own = own_redirects(fallback)
    outer: list[list] = []
    node, binds, grouped = fallback, True, False
    while node.parent is not None and node.parent.type in _REDIRECT_SCOPES:
        parent = node.parent
        if parent.type == "redirected_statement" and binds:
            found = own_redirects(parent)
            if grouped:
                outer.append(found)
            else:
                own += found
        if parent.type in _GROUPS:
            binds = grouped = True
        elif parent.type == "list":
            binds = binds and code_children(parent)[-1] == node
        node = parent
    streams = {"1": _STDOUT, "2": _STDERR}
    for redirect in [redirect for scope in reversed(outer) for redirect in scope] + own:
        parts = redirect_parts(redirect)
        if parts.operator in (">>", "&>>"):
            parts = parts._replace(destination=_APPEND + parts.destination)
        apply_redirect(streams, parts)
    return streams["1"]


def _enclosing_capture(node):
    """The innermost substitution NODE sits inside, or None when it stands at
    statement level."""
    while node is not None and node.type not in _CAPTURES:
        node = node.parent
    return node


def _value_becomes_an_argument(capture) -> bool:
    """True when CAPTURE's value ends up in another command's argv, so what is
    made of the text belongs to that program.

    Everywhere else the script itself takes the value — an assignment keeps it, a
    test branches on it, a command name runs it, a redirect funnels it as data —
    and a fake value there is the vice this lint exists for."""
    node = capture
    while node.parent is not None and node.parent.type in _TRANSPARENT:
        node = node.parent
    return node.parent is not None and node.parent.type == "command"


def _aborts_after(fallback) -> bool:
    """True when an `exit`/`return` follows FALLBACK closely enough to be its
    recovery: anywhere further along the same statement (`&&`, `|`, a wrapping
    redirect), or in a following statement on the same physical line
    (`cmd || echo x; exit 1`)."""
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
    """1-based line numbers whose `|| echo`/`|| printf` converts a failure into
    a parseable value (no stderr redirect, no abort, no annotation).

    A fallback is reported at the first line of its own `||` list, so a
    `\\`-continued or multi-line construct is one finding at the line it starts
    on. The raw physical lines are kept for the `# echo-fallback-ok:` opt-out,
    which by definition lives in a comment (accepted on any physical line of the
    flagged construct, or the line directly above it)."""
    raw = source_lines(text)
    said = shell_comments(text)
    # One finding per line, carrying the WIDEST span that starts there: two
    # fallbacks can begin on the same row, and a line reported twice would be a
    # duplicate finding — plus the wider span gives the opt-out lookup every
    # physical line a reader would put the annotation on.
    widest: dict[int, int] = {}
    for node, fallback in _fallbacks(parse(text)):
        substitution = capture = _enclosing_capture(node)
        while capture is not None and capture.children[0].type not in _CAPTURE_OPENERS:
            capture = _enclosing_capture(capture.parent)
        stdout = _stdout_target(fallback)
        if capture is not None:
            faked = not _value_becomes_an_argument(capture) and (
                stdout.removeprefix(_APPEND) in _STILL_CAPTURED
            )
        else:
            faked = not (
                substitution is not None
                or stdout == _STDERR
                or stdout.startswith(_APPEND)
                or _aborts_after(fallback)
            )
        if not faked:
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
