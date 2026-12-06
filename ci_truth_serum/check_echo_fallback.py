#!/usr/bin/env python3
"""Ban a `|| echo` fallback whose text the script captures as a value.

In `v=$(cmd || echo "error")`, a failure of `cmd` gives `v` a well-formed value.
The caller parses that value and continues as if `cmd` succeeded. In two real
incidents, the text of `|| echo "error"` and `|| echo "Unable to get diff"` went
into a release-version decision as input.

The check reads the bash grammar (``_cts_bash_ast``). The defect is a ``list``
node whose operator is ``||`` and whose right operand is a ``command`` named
``echo`` or ``printf``. The check flags that fallback only when its stdout
becomes the value of a capture. To find the capture, it walks the ancestors of
the ``list``, so the ``||`` must be inside the capture: ``$(a || echo 0)`` is
flagged, and ``$(a) || echo 0`` is not.

Flagged:

  * a fallback inside ``$(…)``, backticks, or ``<(…)``, whose value the script
    keeps, tests, runs, or reads as data: a ``variable_assignment``, a
    ``test_command``, an arithmetic expansion, a command name, or a redirect
    (``read v < <(cmd || echo x)``, ``jq . <<< "$(cmd || echo {})"``). The
    reader of ``<(…)`` gets the fallback text as data, as with ``$(…)``.
  * a fallback inside ``>(…)`` that is inside such a capture. The process of
    ``>(…)`` writes to the stdout of the shell that starts it, so ``>(…)``
    passes the output through to the capture around it.
  * an ``exit`` after the fallback, inside the capture. It stops only the
    subshell, and the capture still gets the fallback text.

NOT flagged:

  * a fallback at statement level, outside each capture
    (``stamp "$h" || printf '%s\\n' "$h" >>"$failed"``). Its output goes to the
    script's stdout or to a file, and no value of the script replaces it.
  * a fallback whose stdout a redirect sends away from the capture (``>&2``,
    ``>/dev/stderr``, ``>>file``, ``>/dev/null``, ``>&3``). The check replays
    the redirects of the fallback and of the blocks around it inside the
    capture, in the order that bash applies them (``apply_redirect``).
    ``2>&1`` and ``>/dev/stdout`` keep stdout on the capture, so they do not
    stop the finding.
  * a capture that becomes an ARGUMENT of a command
    (``gb_warn "now: $(cmd || echo unknown)"``, ``diff <(cmd || echo x) f``).
    That program decides what the text means. The check keeps no list of
    printing commands, because a project can name its own loggers.
  * the idiom as text: a quoted message (``string_content``), a body of a
    heredoc with a quoted delimiter (``heredoc_body``), or a ``comment``. An
    UNQUOTED delimiter expands its body, so a capture there is code.

Opt out with `# echo-fallback-ok: <reason>` on a physical line of the flagged
construct or on the line above it, for example for a sentinel value that the
caller tests.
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
    "`$(cmd || echo …)` captures the fallback text as the value of a failed "
    'command (a literal `"error"` fed a release-version decision this way). '
    "Let the failure propagate (`v=$(cmd) || exit 1`), or annotate "
    f"`# {OPT_OUT}: <reason>`."
)

# The commands whose whole job is to emit their arguments, so a `||` right
# operand naming one produces a VALUE rather than performing a recovery.
_FALLBACK_COMMANDS = frozenset({"echo", "printf"})

# The opening tokens of the nodes whose body's stdout becomes a value: `$(…)`,
# backticks, and `<(…)`, whose output a reader takes as data through a path.
_CAPTURE_OPENERS = frozenset({"$(", "`", "<("})

# Nodes that carry a value up without deciding anything about it, so the
# destination question is answered by what encloses THEM.
_TRANSPARENT = frozenset({"string", "raw_string", "concatenation"})

# Blocks whose trailing redirect applies to every command inside them.
_GROUPS = frozenset({"compound_statement", "subshell"})

# The enclosing nodes a redirect can reach back through to the fallback. A
# capture is absent: `$(…)` bounds what a redirect outside it can touch.
_REDIRECT_SCOPES = _GROUPS | {
    "list",
    "pipeline",
    "redirected_statement",
    "negated_command",
}

# Where the fallback's stdout starts, and the paths that name that same stream.
_STDOUT = "/dev/stdout"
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


def _applied_redirects(fallback) -> list:
    """The `file_redirect` nodes that act on FALLBACK, in the order bash applies
    them: a group's redirect first, then the fallback's own.

    The grammar hangs a redirect written after the fallback on an enclosing
    `redirected_statement` (`a || echo x >f` wraps the whole list), but bash
    binds it to the LAST command of that list. So it reaches the fallback only
    while the fallback is that last command (`a || echo x && b >f` redirects
    `b`), or while a group around the fallback is."""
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
    return [redirect for scope in reversed(outer) for redirect in scope] + own


def _stdout_reaches_capture(fallback) -> bool:
    """True when FALLBACK's stdout is still the capture's stream after every
    redirect that acts on it. A target that is not that stream (`>&3`, a file,
    a closed descriptor) sends the text away from the value."""
    streams = {"1": _STDOUT, "2": "/dev/stderr"}
    for redirect in _applied_redirects(fallback):
        apply_redirect(streams, redirect_parts(redirect))
    return streams["1"] in _STILL_CAPTURED


def _enclosing_capture(node):
    """The innermost capture NODE sits inside, or None when its output is not a
    value. A `>(…)` passes through: its process writes to the stdout of the
    shell that starts it."""
    while node is not None and not (
        node.type in {"command_substitution", "process_substitution"}
        and node.children[0].type in _CAPTURE_OPENERS
    ):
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


def violations(text: str) -> list[int]:
    """1-based line numbers whose `|| echo`/`|| printf` fallback becomes a
    captured value (stdout not redirected away, no annotation).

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
        capture = _enclosing_capture(node)
        if capture is None or _value_becomes_an_argument(capture):
            continue
        if not _stdout_reaches_capture(fallback):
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
