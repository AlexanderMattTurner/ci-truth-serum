"""Read the events that start a workflow's jobs and the concurrency groups that those jobs use."""

import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_workflow import _EXPR_SPAN, unwrap_expression, workflow_triggers  # noqa: E402,I001  # pylint: disable=wrong-import-position


# A group keyed by one of these is per-ref, per-PR, or per-run. Only a newer run
# of the same ref can cancel the run, and that run posts the check. A group with
# none of them is static: a run of another ref can cancel it with no report.
PER_REF_CONCURRENCY_KEYS = (
    "github.ref",
    "github.ref_name",
    "github.head_ref",
    "github.run_id",
    "github.run_number",
    "pull_request.number",
    "github.event.number",
)

# A single-quoted literal in an expression; a doubled quote escapes a quote.
# `${{ 'github.ref' }}` is fixed TEXT, so a key name in it names nothing.
_LITERAL_SPAN = re.compile(r"'(?:[^']|'')*'")

# On these events `github.ref` names the ref the run is for.
REF_VARYING_EVENTS = frozenset(
    {
        "push",
        "pull_request",  # refs/pull/<n>/merge — one per PR
        "create",
        "workflow_dispatch",  # the ref the caller chose
        "merge_group",
        "release",  # the release tag
    }
)

# On these events `github.ref` is ONE string for every run, usually the default
# branch. `pull_request_target` runs in the BASE repo, so every PR onto `main`
# gets `refs/heads/main`. Its only per-PR keys are `github.head_ref` and the PR number.
REF_CONSTANT_EVENTS = frozenset(
    {
        "pull_request_target",
        "issues",
        "issue_comment",
        "schedule",
        "workflow_run",
        "repository_dispatch",
        "check_run",
        "check_suite",
        "status",
        "label",
        "milestone",
        "discussion",
        "discussion_comment",
        "fork",
        "watch",
        "gollum",
        "public",
        "registry_package",
        "page_build",
        "branch_protection_rule",
        "member",
    }
)

# `github.head_ref` is EMPTY off these events.
HEAD_REF_EVENTS = frozenset({"pull_request", "pull_request_target"})

# The events whose payload sets `…pull_request.number`. Only the two
# pull-request events set `github.event.number`.
PR_PAYLOAD_EVENTS = HEAD_REF_EVENTS | {
    "pull_request_review",
    "pull_request_review_comment",
}

# The events this table models. Any other event, such as `workflow_call` or a
# `deployment` whose ref can be anything, leaves every key UNKNOWN and unflagged.
# The review events are here only for their PR number; their `github.ref` is UNKNOWN.
_KNOWN_EVENTS = REF_VARYING_EVENTS | REF_CONSTANT_EVENTS | PR_PAYLOAD_EVENTS

# Contexts with one value for the whole workflow. An unlisted context is UNKNOWN,
# which keeps the group unflagged.
_CONSTANT_CONTEXTS = frozenset(
    {
        "github.workflow",
        "github.workflow_ref",
        "github.repository",
        "github.repository_owner",
        "github.repository_id",
        "github.event_name",
        "github.job",
        "github.actor",
        "github.action",
    }
)

# VARYING gives each ref its own group; CONSTANT gives all runs one group; EMPTY
# drops out of an `||` chain; UNKNOWN means this code cannot tell.
_VARYING, _CONSTANT, _EMPTY, _UNKNOWN = "varying", "constant", "empty", "unknown"

# One `||` operand: a dotted context path, or a single-quoted literal.
_CONTEXT_ATOM = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_LITERAL_ATOM = re.compile(r"^'(?:[^']|'')*'$")


def declared_events(doc: object) -> frozenset[str]:
    """The event names a workflow's `on:` declares, in any spelling. Empty when
    the triggers cannot be read."""
    triggers = workflow_triggers(doc)
    if isinstance(triggers, str):
        return frozenset({triggers})
    if isinstance(triggers, (list, dict)):
        return frozenset(str(name) for name in triggers)
    return frozenset()


def _atom_state(atom: str, event: str) -> str:
    """How one `||` operand behaves on EVENT."""
    if _LITERAL_ATOM.match(atom):
        return _EMPTY if atom == "''" else _CONSTANT
    if not _CONTEXT_ATOM.match(atom):
        return _UNKNOWN
    if atom in _CONSTANT_CONTEXTS:
        return _CONSTANT
    if atom in ("github.run_id", "github.run_number"):
        return _VARYING  # a fresh value per run, on every event
    if event not in _KNOWN_EVENTS:
        return _UNKNOWN  # an event this table does not model — judge nothing
    if atom in ("github.ref", "github.ref_name"):
        if event in REF_VARYING_EVENTS:
            return _VARYING
        # The review events model only the PR number, so their ref is unknown.
        return _CONSTANT if event in REF_CONSTANT_EVENTS else _UNKNOWN
    if atom == "github.head_ref":
        return _VARYING if event in HEAD_REF_EVENTS else _EMPTY
    if atom == "github.event.number":
        return _VARYING if event in HEAD_REF_EVENTS else _EMPTY
    if atom.endswith("pull_request.number"):
        return _VARYING if event in PR_PAYLOAD_EVENTS else _EMPTY
    return _UNKNOWN


def _or_atoms(expr: str) -> list[str] | None:
    """The operands of EXPR when it is a plain `||` chain, else None (UNKNOWN).

    This is a recognizer of one shape, not a parser of GitHub's expressions.
    """
    atoms: list[str] = []
    current: list[str] = []
    quoted = False
    index = 0
    while index < len(expr):
        char = expr[index]
        if char == "'":
            quoted = not quoted
        if not quoted and expr.startswith("||", index):
            atoms.append("".join(current))
            current = []
            index += 2
            continue
        current.append(char)
        index += 1
    if quoted:
        return None  # an unterminated literal — the shape is not what it seems
    atoms.append("".join(current))
    stripped = [atom.strip() for atom in atoms]
    if any(not atom for atom in stripped):
        return None
    return stripped


def _span_state(expr: str, event: str) -> str:
    """How one `${{ … }}` span behaves on EVENT. An `||` chain takes its first
    operand that is not empty."""
    atoms = _or_atoms(expr)
    if atoms is None:
        return _UNKNOWN
    for atom in atoms:
        state = _atom_state(atom, event)
        if state != _EMPTY:
            return state
    return _CONSTANT  # every operand is empty — the span contributes nothing


def _group_varies_on(group: str, event: str) -> bool:
    """True if GROUP still gives each ref its own value on EVENT."""
    return any(
        _span_state(span.group("expr"), event) in (_VARYING, _UNKNOWN)
        for span in _EXPR_SPAN.finditer(group)
    )


def group_has_per_ref_key(group: str) -> bool:
    """True if GROUP names a per-ref key INSIDE a `${{ … }}` span. Outside a span,
    `"github.ref-shared"` is one static string for every ref."""
    return any(
        key in _LITERAL_SPAN.sub(" ", span.group("expr"))
        for span in _EXPR_SPAN.finditer(group)
        for key in PER_REF_CONCURRENCY_KEYS
    )


def group_collapse_event(group: str, events: Iterable[str]) -> str | None:
    """The first declared event under which GROUP stops naming the ref, else None.

    `${{ github.head_ref || github.ref }}` holds `refs/heads/main` on every
    `workflow_run` run, so those runs share one slot. An unclassified operand,
    shape, or event counts as varying, so only a certain collapse is reported.
    """
    return next(iter(group_collapse_events(group, events)), None)


def group_collapse_events(group: str, events: Iterable[str]) -> list[str]:
    """Every declared event under which GROUP stops naming the ref, sorted.

    A caller intersects this set with the events a job's `if:` admits.
    """
    return [event for event in sorted(events) if not _group_varies_on(group, event)]


# Modelled events whose payload has no `action`. `merge_group` is absent: its
# payload carries `checks_requested`, and a merge-queue run has no PR number.
_ACTIONLESS_EVENTS = frozenset(
    {
        "push",
        "create",
        "schedule",
        "workflow_dispatch",
        "fork",
        "gollum",
        "page_build",
        "public",
        "status",
    }
)

# A called workflow reads the CALLER's `github` context.
CALLED_EVENT = "workflow_call"

# A payload path, and the events whose payload carries it. A demand for a value
# at the path is false on every other event.
_PAYLOAD_EVENTS = (
    ("github.event.pull_request.", PR_PAYLOAD_EVENTS),
    ("github.event.workflow_run.", frozenset({"workflow_run"})),
    ("github.event.action", _KNOWN_EVENTS - _ACTIONLESS_EVENTS),
)

# `github.event_name` compared with a literal, either order. GitHub ignores case
# in both the path and the string.
_EVENT_NAME_CMP = re.compile(
    r"^(?:github\.event_name\s*(?P<op1>==|!=)\s*'(?P<lit1>[^']*)'"
    r"|'(?P<lit2>[^']*)'\s*(?P<op2>==|!=)\s*github\.event_name)$",
    re.IGNORECASE,
)

# `contains(fromJSON('["a", "b"]'), <term>)` — the list membership form.
_CONTAINS_FROMJSON = re.compile(
    r"^contains\s*\(\s*fromJSON\s*\(\s*'(?P<json>[^']*)'\s*\)\s*,"
    r"\s*(?P<term>[^,()]+?)\s*\)$",
    re.IGNORECASE,
)

# `github.event.action` compared with a literal, either order.
_ACTION_CMP = re.compile(
    r"^(?:github\.event\.action\s*(?P<op1>==|!=)\s*'(?P<lit1>[^']*)'"
    r"|'(?P<lit2>[^']*)'\s*(?P<op2>==|!=)\s*github\.event\.action)$",
    re.IGNORECASE,
)

# `<path> == '<non-empty>'` or `<path> == true`. Only the positive form proves
# presence: an absent path is null, and `null != 'Bot'` is true.
_PAYLOAD_DEMAND = re.compile(
    r"^(?P<path>github\.event\.[A-Za-z0-9_.-]+)\s*==\s*"
    r"(?:'(?P<lit>[^']+)'|(?P<true>true))$",
    re.IGNORECASE,
)


def _split_top_level(expr: str, operator: str) -> list[str]:
    """EXPR split on OPERATOR, ignoring occurrences inside quotes or parentheses."""
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    depth = 0
    index = 0
    while index < len(expr):
        char = expr[index]
        if char == "'":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
        if not quoted and depth == 0 and expr.startswith(operator, index):
            parts.append("".join(current))
            current = []
            index += len(operator)
            continue
        current.append(char)
        index += 1
    parts.append("".join(current))
    return [part.strip() for part in parts]


def _strip_parens(term: str) -> str:
    """TERM with each wrapping pair of parentheses removed. `(a) && (b)` keeps
    its parentheses: its first `(` does not close on the last character."""
    while term.startswith("(") and term.endswith(")"):
        quoted = False
        depth = 0
        for index, char in enumerate(term):
            if char == "'":
                quoted = not quoted
            elif not quoted and char == "(":
                depth += 1
            elif not quoted and char == ")":
                depth -= 1
                if depth == 0 and index != len(term) - 1:
                    return term  # the opening parenthesis closes early
        if depth != 0:
            return term  # unbalanced — not a shape to strip
        term = term[1:-1].strip()
    return term


def _named_match(literals: Iterable[str], value: str | None) -> bool | None:
    """Whether VALUE is one of LITERALS, ignoring case. None when VALUE is unknown."""
    if value is None:
        return None
    return value.casefold() in {literal.casefold() for literal in literals}


def _term_truth(term: str, trigger: "Trigger") -> bool | None:
    """Whether TERM is true on TRIGGER, or None when this reader cannot tell.

    It reads an event-name or action comparison, `contains(fromJSON(…), …)`, and
    a payload demand. A payload demand proves only FALSE: a match is a runtime fact.
    """
    match = _EVENT_NAME_CMP.match(term)
    if match:
        if trigger.event == CALLED_EVENT:
            return None  # a called workflow reads its CALLER's event name
        literal = match.group("lit1") or match.group("lit2") or ""
        equal = _named_match([literal], trigger.event)
        return (
            equal if (match.group("op1") or match.group("op2")) == "==" else not equal
        )

    match = _ACTION_CMP.match(term)
    if match:
        literal = match.group("lit1") or match.group("lit2") or ""
        if trigger.event.casefold() in _ACTIONLESS_EVENTS:
            return (match.group("op1") or match.group("op2")) != "=="
        equal = _named_match([literal], trigger.action)
        if equal is None:
            return None
        return (
            equal if (match.group("op1") or match.group("op2")) == "==" else not equal
        )

    match = _CONTAINS_FROMJSON.match(term)
    if match:
        try:
            members = json.loads(match.group("json"))
        except ValueError:
            return None
        if not isinstance(members, list) or not all(
            isinstance(item, str) and item for item in members
        ):
            return None
        inner = match.group("term").strip().casefold()
        if inner == "github.event_name":
            if trigger.event == CALLED_EVENT:
                return None
            return _named_match(members, trigger.event)
        if inner == "github.event.action":
            if trigger.event.casefold() in _ACTIONLESS_EVENTS:
                return False
            return _named_match(members, trigger.action)
        return _payload_truth(inner, trigger)

    match = _PAYLOAD_DEMAND.match(term)
    if match:
        return _payload_truth(match.group("path").casefold(), trigger)
    return None


def _payload_truth(path: str, trigger: "Trigger") -> bool | None:
    """False when TRIGGER's payload cannot hold PATH, else None. Never True."""
    if trigger.event == CALLED_EVENT:
        return None  # a called workflow reads its CALLER's payload
    for prefix, events in _PAYLOAD_EVENTS:
        if path == prefix or path.startswith(prefix):
            return None if trigger.event in events else False
    return None


def _expression_truth(expr: str, trigger: "Trigger") -> bool | None:
    """Whether EXPR is true on TRIGGER, in three-valued logic.

    One false arm makes `&&` false and one true arm makes `||` true, whatever the
    unreadable arms say. A caller that asks "does this job SKIP" needs that.
    """
    expr = _strip_parens(expr.strip())
    for operator, decisive in (("||", True), ("&&", False)):
        arms = _split_top_level(expr, operator)
        if len(arms) > 1:
            values = [_expression_truth(arm, trigger) for arm in arms]
            if decisive in values:
                return decisive
            return None if None in values else not decisive
    return _term_truth(expr, trigger)


class Trigger(NamedTuple):
    """One way a workflow can start: an event and its activity type. `action` is
    None when the event has no types."""

    event: str
    action: str | None = None


# GitHub's default pull-request activity types when `types:` is absent.
DEFAULT_PR_ACTIONS = ("opened", "synchronize", "reopened")


def declared_triggers(doc: object) -> list[Trigger]:
    """Every (event, activity type) pair a workflow's `on:` block admits.

    Only a pull-request event expands per type: a job's `if:` often gates on it.
    """
    triggers = workflow_triggers(doc)
    if isinstance(triggers, str):
        names: dict[str, object] = {triggers: None}
    elif isinstance(triggers, list):
        names = {str(name): None for name in triggers}
    elif isinstance(triggers, dict):
        names = {str(name): value for name, value in triggers.items()}
    else:
        return []

    out: list[Trigger] = []
    for event, config in names.items():
        if event not in HEAD_REF_EVENTS:
            out.append(Trigger(event))
            continue
        types = config.get("types") if isinstance(config, dict) else None
        if isinstance(types, str):
            types = [types]  # GitHub normalizes a scalar filter to a one-item list
        if not isinstance(types, list) or not types:
            types = list(DEFAULT_PR_ACTIONS)
        out.extend(Trigger(event, str(action)) for action in types)
    return out


def job_skipped_triggers(
    if_value: object, triggers: Iterable[Trigger]
) -> list[Trigger]:
    """The TRIGGERS on which a job's `if:` is DEFINITELY false, so GitHub skips
    the job. An unclassified condition yields no entry, so this under-estimates.
    """
    expression = unwrap_expression(str(if_value or "")).strip()
    if not expression:
        return []  # no condition — the job runs on every trigger
    return [
        trigger
        for trigger in triggers
        if _expression_truth(expression, trigger) is False
    ]


def job_admitted_events(if_value: object, declared: Iterable[str]) -> frozenset[str]:
    """The DECLARED events on which a job's `if:` can still let the job run.

    This over-estimates: a job gated on `needs.<gate>.outputs` admits every event.
    """
    events = frozenset(str(name) for name in declared)
    triggers = [
        trigger
        for trigger in declared_triggers({"on": {event: None for event in events}})
        if trigger.event in events
    ]
    skipped = set(job_skipped_triggers(if_value, triggers))
    return frozenset(
        event
        for event in events
        if any(t.event == event and t not in skipped for t in triggers)
    )


def group_separates_triggers(group: str, first: Trigger, second: Trigger) -> bool:
    """True when GROUP is certain to hold different values on the two triggers.

    False means "can share": a `synchronize` run and a `labeled` run of one PR
    put the same branch in a `${{ github.head_ref }}` group.
    """
    for span in _EXPR_SPAN.finditer(group):
        expr = _LITERAL_SPAN.sub(" ", span.group("expr")).casefold()
        if any(key in expr for key in ("github.run_id", "github.run_number")):
            return True
        if "github.event_name" in expr and first.event != second.event:
            return True
        if "github.event.action" in expr and first.action != second.action:
            return True
        states = (
            _span_state(span.group("expr"), first.event),
            _span_state(span.group("expr"), second.event),
        )
        if _UNKNOWN not in states and states[0] != states[1]:
            return True
    return False


# Contexts with one value for every run of one event. The actor differs between
# two deliveries, and the action id belongs to a step.
_EVENT_CONSTANT_CONTEXTS = _CONSTANT_CONTEXTS - {"github.actor", "github.action"}

# A read of the delivery that varies between two runs of any trigger. `Trigger`
# already splits by action, and `repository` and `organization` are fixed.
_DELIVERY_READ = re.compile(
    r"\bgithub\.(?:event\.(?!action\b|repository\b|organization\b)[A-Za-z_]"
    r"|(?:actor|triggering_actor|sha)\b)",
    re.IGNORECASE,
)

# Reads that vary only on the events that `_event_reads_vary` names.
_REF_READ = re.compile(
    r"\bgithub\.(?:ref|ref_name|ref_type|ref_protected)\b", re.IGNORECASE
)
_PR_REF_READ = re.compile(r"\bgithub\.(?:head_ref|base_ref)\b", re.IGNORECASE)
_INPUT_READ = re.compile(r"(?<![\w.])inputs(?:\.|\[)", re.IGNORECASE)

_INPUT_EVENTS = frozenset({"workflow_dispatch", CALLED_EVENT})

# A term that only tests if a payload object exists. The trigger fixes that.
_PRESENCE_TERM = re.compile(
    r"^!?\s*github\.event\.[A-Za-z_]\w*(?:\s*[!=]=\s*null)?$", re.IGNORECASE
)

_RUN_ID_READ = re.compile(r"\bgithub\.run_(?:id|number)\b", re.IGNORECASE)
_RUN_ID_ATOM = re.compile(r"^github\.run_(?:id|number)$", re.IGNORECASE)


def group_is_event_constant(group: str, called: bool = False) -> bool:
    """True when GROUP holds one value for every run of one event.

    Each span must be an `||` chain of literals and event-constant contexts.
    CALLED drops the event name, which differs between two callers.
    """
    constants = (
        _EVENT_CONSTANT_CONTEXTS - {"github.event_name"}
        if called
        else _EVENT_CONSTANT_CONTEXTS
    )
    for span in _EXPR_SPAN.finditer(group):
        atoms = _or_atoms(span.group("expr"))
        if atoms is None:
            return False
        if not all(
            _LITERAL_ATOM.match(atom) or atom.casefold() in constants for atom in atoms
        ):
            return False
    return True


# Caller reads that differ between two callers; `Trigger` cannot split them.
_CALLER_READ = re.compile(r"\bgithub\.event(?:_name\b|\.action\b)", re.IGNORECASE)


def _event_reads_vary(expr: str, event: str) -> bool:
    """Whether EXPR reads a ref or an input that can differ between two runs of
    EVENT."""
    called = event == CALLED_EVENT
    return (
        (bool(_REF_READ.search(expr)) and (called or event in REF_VARYING_EVENTS))
        or (bool(_PR_REF_READ.search(expr)) and (called or event in HEAD_REF_EVENTS))
        or (bool(_INPUT_READ.search(expr)) and event in _INPUT_EVENTS)
    )


def _reads_varying_delivery(expr: str, event: str) -> bool:
    """Whether EXPR reads delivery data that can differ between two runs of one
    trigger of EVENT."""
    expr = _strip_parens(expr.strip())
    for operator in ("||", "&&"):
        arms = _split_top_level(expr, operator)
        if len(arms) > 1:
            return any(_reads_varying_delivery(arm, event) for arm in arms)
    if _PRESENCE_TERM.match(expr):
        return False
    return (
        bool(_DELIVERY_READ.search(expr))
        or _event_reads_vary(expr, event)
        or (event == CALLED_EVENT and bool(_CALLER_READ.search(expr)))
    )


def job_delivery_split_triggers(
    if_value: object, triggers: Iterable[Trigger]
) -> list[Trigger]:
    """The TRIGGERS on which a job's `if:` reads the delivery and stays undecided.

    `if: github.event.label.name == 'go'` runs the job for the label `go` and
    skips it for `wip`, on the same trigger.
    """
    expression = unwrap_expression(str(if_value or "")).strip()
    text = _LITERAL_SPAN.sub(" ", expression)
    return [
        trigger
        for trigger in triggers
        if _reads_varying_delivery(text, trigger.event)
        and _expression_truth(expression, trigger) is None
    ]


def _operand_truth(operand: str) -> bool | None:
    """Whether an `&&` operand is truthy, or None when this reader cannot tell.
    A `format()` with text outside its slots is never empty."""
    operand = _strip_parens(operand.strip())
    if _LITERAL_ATOM.match(operand):
        return operand != "''"
    if _RUN_ID_ATOM.match(operand):
        return True
    template = re.match(
        r"^format\s*\(\s*'(?P<template>(?:[^']|'')*)'", operand, re.IGNORECASE
    )
    if template and re.sub(r"\{\d+\}", "", template.group("template")):
        return True
    return None


class RunIdEscape(NamedTuple):
    """`condition && first || second`, split at its top-level operators."""

    condition: str
    first: str
    second: str


def _run_id_escape(expr: str) -> RunIdEscape | None:
    """The parts of `cond && first || second` when exactly one of FIRST and
    SECOND reads the run id, else None."""
    arms = _split_top_level(_strip_parens(expr.strip()), "||")
    if len(arms) != 2:
        return None
    parts = _split_top_level(_strip_parens(arms[0]), "&&")
    if len(parts) < 2:
        return None
    first, second = parts[-1], arms[1]
    reads = [
        bool(_RUN_ID_READ.search(_LITERAL_SPAN.sub(" ", operand)))
        for operand in (first, second)
    ]
    if reads[0] == reads[1]:
        return None
    return RunIdEscape(" && ".join(parts[:-1]), first, second)


def group_has_run_id_escape(group: str) -> bool:
    """True when a span of GROUP chooses between the run id and a shared value,
    as in `cond && 'shared' || format('inert-{0}', github.run_id)`."""
    return any(
        _run_id_escape(span.group("expr")) for span in _EXPR_SPAN.finditer(group)
    )


def _format_arguments(operand: str) -> list[str] | None:
    """The template and arguments of a `format(...)` OPERAND, else None."""
    match = re.match(r"^format\s*\((?P<args>.*)\)$", operand, re.IGNORECASE | re.DOTALL)
    if match is None:
        return None
    return _split_top_level(match.group("args"), ",")


def _operand_is_per_run(operand: str) -> bool:
    """Whether OPERAND evaluates to a value that is new on every run.

    `github.run_id && 'constant'` reads the run id but returns the constant.
    An unsettled shape answers False, so the check under-reports.
    """
    operand = _strip_parens(operand.strip())
    if _RUN_ID_ATOM.match(operand):
        return True
    for operator in ("||", "&&"):
        arms = _split_top_level(operand, operator)
        if len(arms) > 1:
            for arm in arms[:-1]:
                truth = _operand_truth(arm)
                if truth is None:
                    return False
                if truth == (operator == "||"):
                    return _operand_is_per_run(arm)
            return _operand_is_per_run(arms[-1])
    pieces = _format_arguments(operand)
    if not pieces:
        return False
    template = re.match(r"^'(?P<text>(?:[^']|'')*)'$", pieces[0])
    if template is None:
        return False
    slots = {
        int(slot.group("index"))
        for slot in re.finditer(r"\{(?P<index>\d+)\}", template.group("text"))
    }
    return any(
        _operand_is_per_run(pieces[index + 1])
        for index in slots
        if index + 1 < len(pieces)
    )


def group_is_per_run_on(group: str, trigger: Trigger) -> bool:
    """True when a run-id escape in GROUP certainly picks its run-id operand on
    TRIGGER. `cond && '' || <run id>` always picks the run id."""
    for span in _EXPR_SPAN.finditer(group):
        escape = _run_id_escape(span.group("expr"))
        if escape is None:
            continue
        truth = _expression_truth(escape.condition, trigger)
        if truth is None:
            continue
        chosen = escape.second
        if truth:
            first_truth = _operand_truth(escape.first)
            if first_truth is None:
                continue
            chosen = escape.first if first_truth else escape.second
        if _operand_is_per_run(chosen):
            return True
    return False


def group_is_per_ref(group: str, events: Iterable[str] = ()) -> bool:
    """True if a `group:` expression names the ref on every event in EVENTS, so
    it cannot strand a required check. With no EVENTS, only the key is judged."""
    if not group_has_per_ref_key(group):
        return False
    return group_collapse_event(group, events) is None


def static_group_reason(group: str, events: Iterable[str]) -> str:
    """The opening sentence a concurrency lint reports for a static GROUP."""
    collapsed = (
        group_collapse_event(group, events) if group_has_per_ref_key(group) else None
    )
    if collapsed is None:
        return (
            "workflow-level concurrency.group is static (no github.ref / "
            "github.head_ref key)."
        )
    return (
        "workflow-level concurrency.group collapses to one static string on a "
        f"'{collapsed}' run. Its per-ref key is empty or fixed on that event, so "
        f"every '{collapsed}' run of this workflow shares one slot."
    )


def group_of(conc: object) -> object:
    """The group expression of a `concurrency:` mapping or scalar shorthand."""
    if isinstance(conc, dict):
        return conc.get("group")
    return conc


def concurrency_line(text: str) -> int:
    """The 1-based line of the top-level `concurrency:` key, plain or quoted,
    else 1."""
    for num, line in enumerate(text.splitlines(), 1):
        if re.match(r"""^(?P<q>["']?)concurrency(?P=q)\s*:""", line):
            return num
    return 1


def job_concurrency_line(block: tuple[int, str] | None, fallback: int) -> int:
    """The 1-based line of a job's `concurrency:` key in its BLOCK (from
    `_job_blocks`), else FALLBACK."""
    if block is None:
        return fallback
    start, body = block
    for offset, line in enumerate(body.splitlines()):
        if re.match(r"^\s+concurrency\s*:", line):
            return start + offset
    return fallback
