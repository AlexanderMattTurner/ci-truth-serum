#!/usr/bin/env python3
"""Flag `2>&1`-merged output that is then PARSED — stderr noise becomes data.

A `2>&1` capture is fine for diagnostics. When a parser reads the merged stream,
a warning becomes part of the value. An npm warning merged this way became "the
version", and every release aborted. The check reads the bash grammar and flags:

  (a) a substitution that merges (`2>&1` or `|&`), then pipes into a parser:
      `v=$(cmd 2>&1 | tail -1)`;
  (b) `var=$(cmd 2>&1)` when, within 10 lines, `$var` goes into a parser or a
      `[[ … ]]` comparison or `(( … ))` arithmetic.

The parsers are head, tail, grep, awk, cut, sed, jq, sort and wc. Redirects
apply left to right, so `cmd 2>&1 >/dev/null | tail` sends stderr alone. The
check skips a capture that the script branches on (`if ! v=$(cmd 2>&1)`), and
a `$(…)` spliced into a message string.

Opt out with `# stderr-merge-ok: <reason>` on the command's lines, the line
above, or (for rule b) the capture. A workflow path has each `run:` block
scanned.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_bash_ast import (  # noqa: E402,I001  # pylint: disable=wrong-import-position
    in_condition,
    iter_nodes,
    node_text,
    parse,
    redirect_parts,
    status_carrier,
)
from _cts_annotations import annotated, annotated_near  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_linecheck import per_run_script, run_file_cli, run_message_checks  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_sources import source_lines  # noqa: E402,I001  # pylint: disable=wrong-import-position
from _cts_comments import shell_comments  # noqa: E402,I001  # pylint: disable=wrong-import-position

OPT_OUT = "stderr-merge-ok"

# Commands that read a stream as structured data.
_PARSERS = frozenset({"head", "tail", "grep", "awk", "cut", "sed", "jq", "sort", "wc"})
# Bash defines `cmd |& parser` as `cmd 2>&1 | parser`. It is a pipe operator.
_MERGE_PIPE = "|&"
# Operators inside `[[ … ]]` that rank or match the value as data.
_COMPARE_OPS = frozenset(
    {"-eq", "-ne", "-lt", "-le", "-gt", "-ge", "=~", "==", "!=", "<", ">"}
)
# How many lines after the capture a read still counts.
_WINDOW = 10

MESSAGE_INLINE = (
    "`2>&1` merges stderr into a stream that is then piped into a parser — any "
    'warning on stderr becomes part of "the value" (an npm warning merged this '
    'way became "the version" and aborted every release). Parse stdout only, '
    f"or annotate `# {OPT_OUT}: <reason>`."
)
MESSAGE_LATER = (
    "this line parses/compares a variable captured with `2>&1` — any warning on "
    "stderr became part of the value. Capture stdout only (keep stderr for "
    f"diagnostics), or annotate `# {OPT_OUT}: <reason>`."
)

# Node types that OPEN a block of statements. The climb to a finding's own
# command stops below one, so an `if` body cannot hold its opt-out.
_BLOCKS = frozenset(
    {
        "program",
        "compound_statement",
        "subshell",
        "if_statement",
        "elif_clause",
        "else_clause",
        "while_statement",
        "for_statement",
        "c_style_for_statement",
        "case_statement",
        "case_item",
        "do_group",
        "function_definition",
        "heredoc_body",
    }
)
# The pipe operators between a `pipeline`'s stages.
_PIPE_TOKENS = frozenset({"|", "|&"})


def _statement_rows(node) -> tuple[int, int]:
    """(first row, last row) of the smallest complete statement containing NODE,
    both 0-based — a `\\`-continued or `|`-wrapped command included whole."""
    while node.parent is not None and node.parent.type not in _BLOCKS:
        node = node.parent
    return node.start_point[0], node.end_point[0]


def _is_whole_value(node) -> bool:
    """True when NODE's output IS the value at its position, not text spliced
    into a string (`gb_warn "v=$(…) parses noise"`)."""
    parent = node.parent
    if parent is None:
        return True
    if parent.type == "concatenation":
        return False
    if parent.type == "string":
        content = [child for child in parent.children if child.type != '"']
        return len(content) == 1 and _is_whole_value(parent)
    return True


def _owns(container, node) -> bool:
    """True when NODE sits inside CONTAINER with no nested substitution between."""
    parent = node.parent
    while parent is not None and parent.id != container.id:
        if parent.type == "command_substitution":
            return False
        parent = parent.parent
    return parent is not None


def _stage_pairs(pipeline) -> list:
    """(stage, merges) for a `pipeline`'s stages in order, nested pipelines
    flattened. MERGES is true when the next stage reads both streams."""
    pairs: list = []
    for child in pipeline.children:
        if child.type == "comment":
            continue
        if child.type in _PIPE_TOKENS:
            # `|&` merges the stage to its LEFT, the last one recorded.
            if child.type == _MERGE_PIPE and pairs:
                stage = pairs[-1][0]
                pairs[-1] = (stage, _stage_merges(stage, pipe_merges=True))
            continue
        if child.type == "pipeline":
            pairs.extend(_stage_pairs(child))
        else:
            pairs.append((child, _stage_merges(child)))
    return pairs


def _stages(pipeline):
    """A `pipeline`'s stages in order, nested pipelines flattened."""
    return [stage for stage, _merges in _stage_pairs(pipeline)]


def _redirects(stage) -> list:
    """STAGE's own `file_redirect`s, before and after the command name, in the
    order bash applies them."""
    owners = [stage]
    command = _stage_command(stage)
    if command is not None and command is not stage:
        owners.append(command)
    found = [
        child
        for owner in owners
        for child in owner.children
        if child.type == "file_redirect"
    ]
    return sorted(found, key=lambda node: node.start_byte)


def _fd_key(digits: str) -> str:
    """The table key for a numeric descriptor, kept a string."""
    return digits.lstrip("0") or "0"


def _apply(fds: dict, redirect) -> None:
    """Point FDS's entries where REDIRECT sends them. An unknown target becomes
    a fresh object."""
    descriptor, op, target = redirect_parts(redirect)
    if not op:
        return
    if descriptor is None:
        fd = "0" if op.startswith("<") else "1"
    else:
        fd = _fd_key(descriptor) if descriptor.isdigit() else descriptor
    dup = op in (">&", "<&")
    if op in ("&>", "&>>") or (
        op == ">&"
        and descriptor is None
        and target
        and not target.rstrip("-").isdigit()
        and target != "-"
    ):
        # `&>f`, and `>&f` with a non-numeric target, send BOTH streams to f.
        fds["1"] = fds["2"] = object()
    elif op in (">&-", "<&-") or (dup and target == "-"):
        fds.pop(fd, None)
    elif dup and target.isdigit():
        source = fds.get(_fd_key(target))
        if source is None:
            fds.pop(fd, None)
        else:
            fds[fd] = source
    elif dup and target[:-1].isdigit() and target.endswith("-"):
        # `2>&1-` MOVES fd 1 onto fd 2: the copy above, then fd 1 is closed.
        source = fds.pop(_fd_key(target[:-1]), None)
        if source is None:
            fds.pop(fd, None)
        else:
            fds[fd] = source
    else:
        fds[fd] = object()


def _stage_fds(stage, pipe_merges: bool = False) -> tuple[dict, object]:
    """Where each of STAGE's descriptors points once its redirects apply, and
    the stream STAGE writes to. PIPE_MERGES adds the `2>&1` of a `|&`."""
    stream = object()
    fds = {"1": stream, "2": object()}
    for redirect in _redirects(stage):
        _apply(fds, redirect)
    if pipe_merges:
        if "1" in fds:
            fds["2"] = fds["1"]
        else:
            fds.pop("2", None)
    return fds, stream


def _stage_merges(stage, pipe_merges: bool = False) -> bool:
    """True when STAGE's stdout and stderr BOTH reach the stream it writes to."""
    fds, stream = _stage_fds(stage, pipe_merges)
    return fds.get("1") is stream and fds.get("2") is stream


def _passes_stdout(stage) -> bool:
    """True when STAGE's stdout still reaches the stream it writes to."""
    fds, stream = _stage_fds(stage)
    return fds.get("1") is stream


def _stage_command(stage):
    """The `command` a pipeline STAGE runs, or None when the stage is a compound."""
    if stage.type == "command":
        return stage
    if stage.type in ("redirected_statement", "negated_command"):
        return next((c for c in stage.children if c.type == "command"), None)
    return None


def _parses(stage) -> bool:
    """True when pipeline STAGE runs one of the parsing commands."""
    command = _stage_command(stage)
    name = None if command is None else command.child_by_field_name("name")
    return name is not None and node_text(name).rsplit("/", 1)[-1] in _PARSERS


def _merged_then_parsed(subst) -> bool:
    """True when SUBST merges stderr, then pipes the stream into a parser."""
    for pipeline in iter_nodes(subst, "pipeline"):
        if not _owns(subst, pipeline):
            continue
        merged = False
        for stage, stage_merges in _stage_pairs(pipeline):
            if merged and _parses(stage):
                return True
            merged = merged or stage_merges
    return False


def _merges(subst) -> bool:
    """True when a command inside SUBST merges both streams, and every later
    pipeline stage passes the stream on."""
    for pipeline in iter_nodes(subst, "pipeline"):
        pairs = _stage_pairs(pipeline)
        later = [stage for stage, _merges in pairs]
        # A redirect after the last stage belongs to the whole pipeline.
        if (
            pipeline.parent is not None
            and pipeline.parent.type == "redirected_statement"
        ):
            later.append(pipeline.parent)
        for index, (_stage, merges) in enumerate(pairs):
            if merges and all(_passes_stdout(node) for node in later[index + 1 :]):
                return True
    # A `redirected_statement` replays its command's redirects with its own.
    return any(
        _stage_merges(node)
        for kind in ("redirected_statement", "command")
        for node in iter_nodes(subst, kind)
        if node.parent is None
        or node.parent.type not in ("redirected_statement", "pipeline")
    )


def _captured_substitution(assign):
    """The command substitution an assignment's value IS, or None."""
    value = assign.child_by_field_name("value")
    if value is None:
        return None
    if value.type == "command_substitution":
        return value
    if value.type == "string":
        content = [child for child in value.children if child.type != '"']
        if len(content) == 1 and content[0].type == "command_substitution":
            return content[0]
    return None


def _exit_status_tested(assign) -> bool:
    """True when the script branches on the CAPTURE's exit status, so the merge
    keeps error text for the failure path."""
    node = assign
    while node.parent is not None:
        parent = node.parent
        if parent.type in ("negated_command", "list") or in_condition(node):
            return True
        if parent.type in _BLOCKS:
            carrier = status_carrier(node)
            if carrier.id == node.id:
                return False
            node = carrier
            continue
        node = parent
    return False


def _arithmetic_nodes(root):
    """Every `$(( … ))` and `(( … ))` arithmetic context under ROOT."""
    yield from iter_nodes(root, "arithmetic_expansion")
    for node in iter_nodes(root, "compound_statement"):
        if node.children and node.children[0].type == "((":
            yield node


def _reads(node):
    """Every variable READ inside NODE, as (node, name)."""
    for name in iter_nodes(node, "variable_name"):
        if name.parent is not None and name.parent.type == "variable_assignment":
            continue
        yield name, node_text(name)


def _data_reads(root):
    """Every place a variable's value is read as DATA, as (node, name)."""
    for pipeline in iter_nodes(root, "pipeline"):
        stages = list(_stages(pipeline))
        for index, stage in enumerate(stages):
            if any(_parses(later) for later in stages[index + 1 :]):
                yield from _reads(stage)
    for test in iter_nodes(root, "test_command"):
        for expression in iter_nodes(test, "binary_expression"):
            if any(node_text(child) in _COMPARE_OPS for child in expression.children):
                yield from _reads(expression)
    for arithmetic in _arithmetic_nodes(root):
        yield from _reads(arithmetic)


def _governing_assignment(assignments: list, read):
    """The assignment whose value READ sees: the last one that begins before it
    and does not CONTAIN it."""
    governing = None
    for assign in assignments:
        if assign.start_byte >= read.start_byte:
            break  # document order: everything past here is later still
        if assign.end_byte >= read.end_byte:
            continue  # the read is inside this assignment's own value
        governing = assign
    return governing


def _opted_out(
    physical: list[str], said: dict[int, str], rows: tuple[int, int]
) -> bool:
    """Opt-out marker on the flagged statement (ROWS, 0-based and inclusive),
    placed where ``annotation_window`` allows."""
    first, last = rows
    return annotated_near(
        physical, first + 1, OPT_OUT, span_end=last + 1, comments=said
    )


def violations(text: str) -> list[tuple[int, str]]:
    """(1-based line, message) for every merged-then-parsed capture in TEXT."""
    physical = source_lines(text)
    said = shell_comments(text)
    root = parse(text)

    # Rule (a): the substitution's own value is merged and then parsed.
    flagged: set[int] = set()
    inline: dict[int, bool] = {}
    for subst in iter_nodes(root, "command_substitution"):
        if not (_is_whole_value(subst) and _merged_then_parsed(subst)):
            continue
        flagged.add(subst.id)
        row = subst.start_point[0]
        # One finding per line.
        inline[row] = inline.get(row, False) or not _opted_out(
            physical, said, _statement_rows(subst)
        )

    # Rule (b): a merged capture whose value is later read as data.
    captures: dict[str, list] = {}
    merged_capture: set[int] = set()
    for assign in iter_nodes(root, "variable_assignment"):
        target = assign.child_by_field_name("name")
        if target is None:
            continue
        subst = _captured_substitution(assign)
        # Rule (a) already reports its own substitutions.
        if (
            subst is not None
            and _merges(subst)
            and subst.id not in flagged
            and not _exit_status_tested(assign)
        ):
            merged_capture.add(assign.id)
        captures.setdefault(node_text(target), []).append(assign)

    later: dict[tuple[int, str], bool] = {}
    for node, name in _data_reads(root):
        row = node.start_point[0]
        governing = _governing_assignment(captures.get(name, []), node)
        if governing is None or governing.id not in merged_capture:
            continue
        assigned_at = governing.start_point[0]
        if row - assigned_at > _WINDOW:
            continue
        opted = _opted_out(physical, said, _statement_rows(node)) or annotated(
            said.get(assigned_at + 1, ""), OPT_OUT
        )
        later[(row, name)] = later.get((row, name), False) or not opted

    found = [(row + 1, MESSAGE_INLINE) for row, hit in inline.items() if hit]
    found += [(row + 1, MESSAGE_LATER) for (row, _name), hit in later.items() if hit]
    return sorted(found, key=lambda entry: entry[0])


def main(argv: list[str]) -> int:
    return run_message_checks(
        argv, per_run_script(lambda text, _path: violations(text))
    )


if __name__ == "__main__":
    raise SystemExit(run_file_cli(main))
